"""Core types.

Money is Decimal, never float. Reconciliation matches on exact amounts, and
float equality on money is the classic bug in this domain: 0.1 + 0.2 != 0.3.
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

# Every category a transaction may carry. The AI step may return nothing else;
# anything off this list becomes UNCLASSIFIED rather than a guess.
CATEGORIES = (
    "FOOD",
    "BILLS",
    "TRANSPORT",
    "PERSONAL",
    "LIFESTYLE",
    "BIG_PLANNED",
    "PASS_THROUGH",
    "CLAIM",
    "OWN_TRANSFER",
    "UNCLASSIFIED",
)

# Where a category came from. Visible on every row so a reviewer can tell
# a rule's answer from a model's.
PROVENANCE = ("manual", "rule", "ai", "none")

#: Spend totals exclude these. PASS_THROUGH is a standing arrangement where
#: someone else repays; CLAIM is money fronted and tracked; OWN_TRANSFER is the
#: account holder's own money moving between their own accounts.
NOT_OWN_SPEND = ("PASS_THROUGH", "CLAIM", "OWN_TRANSFER")

TWO_PLACES = Decimal("0.01")


def money(value) -> Decimal:
    """Parse anything money-shaped into a 2 dp Decimal.

    Accepts "1,234.50", "RM1,234.50", "(12.00)" for negatives, and "".
    """
    if isinstance(value, Decimal):
        return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

    text = str(value or "").strip()
    if not text:
        return Decimal("0.00")

    negative = text.startswith("(") and text.endswith(")")
    for junk in ("RM", "MYR", ",", "(", ")", " "):
        text = text.replace(junk, "")
    if not text or text == "-":
        return Decimal("0.00")

    try:
        amount = Decimal(text).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        # Still stops the run — a figure nobody can read must not be guessed at
        # or silently zeroed. It just says which value, instead of surfacing as
        # a traceback pointing here with no sign of the row that caused it.
        raise ValueError(f"not an amount: {value!r}") from None
    return -amount if negative else amount


@dataclass
class Txn:
    """One line of money moving. Negative amount = out, positive = in."""

    date: date
    description: str
    amount: Decimal
    source: str  # "EWALLET" | "EWALLET_GOPLUS" | "BANK" | "LEDGER"

    txn_type: str = ""  # statement's own Transaction Type; "" for bank and ledger
    reference: str = ""  # statement's reference, where it has one
    balance: Decimal | None = None  # running balance, for BALANCE_MISMATCH
    note: str = ""

    category: str = ""
    category_by: str = ""  # one of PROVENANCE
    claim_status: str = ""  # "open" | "settled", CLAIM rows only

    id: str = ""  # dedupe hash, set by ingest
    seq: int = 0  # position in its source file; same-day rows have no other order

    @property
    def is_spend(self) -> bool:
        """Money out that counts as the account holder's own spending."""
        return self.amount < 0 and self.category not in NOT_OWN_SPEND


@dataclass
class Exception_:
    """Something that does not reconcile. Named with a trailing underscore
    because `Exception` is a builtin."""

    kind: str  # see KINDS
    severity: str  # "HIGH" | "MEDIUM" | "LOW"
    detail: str
    statement_txn: Txn | None = None
    ledger_txn: Txn | None = None


# Exception kinds. The first three need a ledger; the rest work on statements alone,
# which is what makes the bot useful against a system that keeps no ledger.
KINDS = {
    "UNRECORDED": "On a statement, not in the ledger",
    "MISSING_FROM_STATEMENT": "In the ledger, on no statement",
    "AMOUNT_MISMATCH": "Same merchant and date, different amount",
    "DUPLICATE": "Same date, merchant and amount twice on one statement",
    "RELOAD_UNMATCHED": "A reload left the bank but never arrived in the wallet",
    "BALANCE_MISMATCH": "Running balance disagrees with the sum of rows",
}

NEEDS_LEDGER = ("UNRECORDED", "MISSING_FROM_STATEMENT", "AMOUNT_MISMATCH")

SEVERITY_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
