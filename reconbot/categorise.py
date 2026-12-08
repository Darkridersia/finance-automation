"""Rules first, model second, never a guess.

Order of precedence, highest first:

  manual  a category typed into the ledger
  rule    a keyword match (deterministic, free, auditable)
  ai      one batched model call for whatever is left
  none    UNCLASSIFIED

Only merchant names are ever sent to the model. Never amounts, never balances,
never account numbers, never the counterparty of a transfer.

With no ANTHROPIC_API_KEY the model step is skipped and the run still completes;
those rows end as UNCLASSIFIED / none.
"""

import json
import os
import re
from pathlib import Path

from .models import CATEGORIES, Txn

PROMPT_FILE = Path(__file__).parent / "prompts" / "categorise_v1.txt"
MODEL = "claude-haiku-5-5"

#: Keyword -> category. Deterministic and auditable: a reviewer can check every
#: one of these by eye, which is the point of doing them before the model.
RULES: tuple[tuple[str, str], ...] = (
    # Transport
    ("GRAB", "TRANSPORT"),
    ("TOLL", "TRANSPORT"),
    ("PLUS HIGHWAY", "TRANSPORT"),
    ("LDP", "TRANSPORT"),
    ("SHELL", "TRANSPORT"),
    ("BHPETROL", "TRANSPORT"),
    ("PETRON", "TRANSPORT"),
    ("PARKING", "TRANSPORT"),
    ("MRT", "TRANSPORT"),
    # Food
    ("99 SPEEDMART", "FOOD"),
    ("KK MART", "FOOD"),
    ("7-ELEVEN", "FOOD"),
    ("NSK", "FOOD"),
    ("KOPITIAM", "FOOD"),
    ("MAMAK", "FOOD"),
    ("KITCHEN", "FOOD"),
    ("BISTRO", "FOOD"),
    ("VEGETARIAN", "FOOD"),
    # Bills
    ("SPOTIFY", "BILLS"),
    ("ANTHROPIC", "BILLS"),
    ("CELCOMDIGI", "BILLS"),
    ("TNB", "BILLS"),
    ("INSURANCE", "BILLS"),
    # Personal
    ("BARBER", "PERSONAL"),
    ("WATSON", "PERSONAL"),
    ("PHARMA", "PERSONAL"),
    ("MR DIY", "PERSONAL"),
)

#: Descriptions that carry no information about the counterparty. On these
#: statements a transfer's Description is the note the sender typed, so a row can
#: read "lunch money" with no indication of who received it. There is no correct
#: label, which is why UNCLASSIFIED exists.
OPAQUE = ("FUND TRANSFER",)


def apply_rules(txns: list[Txn]) -> None:
    """Label what the keyword list can reach. Leaves the rest untouched."""
    for txn in txns:
        if txn.category:  # manual, from the ledger
            continue
        upper = txn.description.upper()
        if any(marker in upper for marker in OPAQUE):
            txn.category = "UNCLASSIFIED"
            txn.category_by = "none"
            continue
        for keyword, category in RULES:
            if keyword in upper:
                txn.category = category
                txn.category_by = "rule"
                break


def _validate(answer: dict, merchants: list[str]) -> dict[str, str]:
    """Keep only categories that are on the fixed list. Everything else is dropped,
    not corrected — a model that returns something unexpected does not get to
    decide what a row means."""
    clean = {}
    for merchant in merchants:
        category = str(answer.get(merchant, "")).strip().upper()
        if category in CATEGORIES and category != "UNCLASSIFIED":
            clean[merchant] = category
    return clean


def categorise_with_ai(txns: list[Txn]) -> tuple[int, dict]:
    """One batched call for every merchant no rule matched.

    Returns (rows labelled, usage dict). Usage is empty when the step is skipped.
    """
    pending = [t for t in txns if not t.category]
    if not pending:
        return 0, {}

    if not os.environ.get("ANTHROPIC_API_KEY"):
        for txn in pending:
            txn.category = "UNCLASSIFIED"
            txn.category_by = "none"
        return 0, {}

    merchants = sorted({t.description for t in pending if t.description})
    prompt = PROMPT_FILE.read_text(encoding="utf-8").format(
        categories=" ".join(CATEGORIES),
        merchants="\n".join(f"- {m}" for m in merchants),
    )

    try:
        from anthropic import Anthropic

        response = Anthropic().messages.create(
            model=MODEL,
            max_tokens=2000,
            messages=[{"role": "user", "content": prompt}],
        )
        text = response.content[0].text
        usage = {
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "model": MODEL,
        }
    except Exception as error:  # the run must survive any API failure
        print(f"  AI step failed ({type(error).__name__}), rows stay UNCLASSIFIED")
        for txn in pending:
            txn.category = "UNCLASSIFIED"
            txn.category_by = "none"
        return 0, {}

    match = re.search(r"\{.*\}", text, re.DOTALL)
    answer = json.loads(match.group()) if match else {}
    valid = _validate(answer, merchants)

    labelled = 0
    for txn in pending:
        if txn.description in valid:
            txn.category = valid[txn.description]
            txn.category_by = "ai"
            labelled += 1
        else:
            txn.category = "UNCLASSIFIED"
            txn.category_by = "none"
    return labelled, usage


def detect_own_transfers(txns: list[Txn], holder_name: str) -> None:
    """A transaction carrying the account holder's own name is their own money
    moving between their own accounts.

    BOTH directions. An inflow counted as income is the well-known version of
    this bug, and it inflates every figure that matters. The outflow is the same
    mistake pointing the other way and is just as wrong: money sent to your own
    account is not spending, and counting it overstates what you spent. On a
    statement whose only two debits are a RM100 transfer to yourself and a RM8
    payment, treating the transfer as spend reports RM108 of spending where RM8
    is the truth.

    A category typed by hand in the ledger wins, because it was entered by
    someone who knew which account the money went to.
    """
    if not holder_name:
        return
    needle = holder_name.strip().upper()
    for txn in txns:
        if txn.category_by == "manual":
            continue
        if needle and needle in txn.description.upper():
            txn.category = "OWN_TRANSFER"
            txn.category_by = "rule"


def counts(txns: list[Txn]) -> dict[str, int]:
    tally: dict[str, int] = {}
    for txn in txns:
        tally[txn.category_by or "none"] = tally.get(txn.category_by or "none", 0) + 1
    return tally
