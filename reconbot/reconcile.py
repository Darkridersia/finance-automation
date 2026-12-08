"""Find what does not add up.

Six exception kinds. Three need a ledger, three work on statements alone — which
matters, because a system that only pulls statements out of email has no ledger
to compare against and would otherwise get nothing.

Matching is fuzzy on purpose. A bank writes "GRAB* RIDE MY" where the ledger says
"Grab ride to office", so exact string equality finds nothing.
"""

from datetime import timedelta
from decimal import Decimal
from difflib import SequenceMatcher

from .models import Exception_, SEVERITY_ORDER, Txn

#: Two descriptions are the same merchant above this similarity. Tuned against
#: the sample data: "GRAB* RIDE MY" vs "Grab ride to office" scores ~0.62, while
#: unrelated merchants sit well below 0.5.
SIMILARITY = 0.55

#: A statement row may post a day or two from when it was written down.
DATE_WINDOW = timedelta(days=2)

#: An unrecorded transaction at or above this is HIGH rather than MEDIUM.
HIGH_VALUE = Decimal("500.00")

#: Words that appear in every other merchant string and so carry no signal.
NOISE = {"sdn", "bhd", "my", "payment", "pay", "the", "to", "at", "for"}


def _tokens(text: str) -> str:
    words = [w for w in "".join(c if c.isalnum() else " " for c in text.lower()).split()]
    return " ".join(w for w in words if w not in NOISE)


def same_merchant(left: str, right: str) -> bool:
    a, b = _tokens(left), _tokens(right)
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    return SequenceMatcher(None, a, b).ratio() >= SIMILARITY


def _matches(statement: Txn, ledger: Txn) -> bool:
    return (
        statement.amount == ledger.amount
        and abs(statement.date - ledger.date) <= DATE_WINDOW
        and same_merchant(statement.description, ledger.description)
    )


def find_duplicates(statement: list[Txn]) -> list[Exception_]:
    """Same date, merchant and amount twice within one statement.

    Deliberately separate from ingest's cross-file de-duplication: that drops
    repeats BETWEEN exports, this reports repeats WITHIN one. Collapsing the two
    would delete the thing we are trying to find.
    """
    found: list[Exception_] = []
    seen: dict[tuple, Txn] = {}
    for txn in statement:
        key = (txn.source, txn.date, _tokens(txn.description), txn.amount)
        if key in seen:
            found.append(
                Exception_(
                    kind="DUPLICATE",
                    severity="HIGH",
                    detail=(
                        f"{txn.description} RM{abs(txn.amount)} charged twice "
                        f"on {txn.date}"
                    ),
                    statement_txn=txn,
                )
            )
        else:
            seen[key] = txn
    return found


def find_balance_mismatch(all_rows: list[Txn]) -> list[Exception_]:
    """Each row's balance should be the previous balance plus this row's amount.

    Catches a row that was dropped or corrupted in export, which no amount of
    merchant matching would reveal.

    Takes EVERY row, internal ones included. The balance column reflects reloads
    and interest too, so checking the chain against spending rows alone reports a
    break at every filtered row.
    """
    found: list[Exception_] = []
    by_source: dict[str, list[Txn]] = {}
    for txn in all_rows:
        if txn.balance is not None:
            by_source.setdefault(txn.source, []).append(txn)

    for source, rows in by_source.items():
        rows.sort(key=lambda t: (t.date, t.seq))
        for previous, current in zip(rows, rows[1:]):
            expected = previous.balance + current.amount
            if expected != current.balance:
                # Report the FIRST break per statement and stop. One wrong
                # balance breaks the chain twice — at the bad row and again at
                # the next one — and every later comparison is downstream noise.
                found.append(
                    Exception_(
                        kind="BALANCE_MISMATCH",
                        severity="HIGH",
                        detail=(
                            f"{source} {current.date}: balance is "
                            f"RM{current.balance}, expected RM{expected} "
                            f"(previous RM{previous.balance} + RM{current.amount}). "
                            f"A row is probably missing."
                        ),
                        statement_txn=current,
                    )
                )
                break
    return found


def find_unmatched_reloads(internal: list[Txn], statement: list[Txn]) -> list[Exception_]:
    """Money that left the bank to top up the wallet but never arrived.

    The reload rows are filtered out of spending by ingest, but they are still
    the only evidence the transfer landed, so they are passed back in here.
    """
    arrivals = [t for t in internal if t.source == "EWALLET" and t.amount > 0]
    departures = [
        t
        for t in statement
        if t.source == "BANK" and t.amount < 0 and "EWALLET" in t.description.upper()
    ]

    found: list[Exception_] = []
    unclaimed = list(arrivals)
    for out in departures:
        hit = next(
            (
                a
                for a in unclaimed
                if a.amount == -out.amount and abs(a.date - out.date) <= DATE_WINDOW
            ),
            None,
        )
        if hit:
            unclaimed.remove(hit)
        else:
            found.append(
                Exception_(
                    kind="RELOAD_UNMATCHED",
                    severity="HIGH",
                    detail=(
                        f"RM{abs(out.amount)} left the bank on {out.date} to top up "
                        f"the wallet, but no matching reload arrived"
                    ),
                    statement_txn=out,
                )
            )
    return found


def reconcile(statement: list[Txn], ledger: list[Txn]) -> list[Exception_]:
    """Statement against ledger: the three checks that need both sides."""
    found: list[Exception_] = []
    unmatched_ledger = list(ledger)

    for txn in statement:
        hit = next((l for l in unmatched_ledger if _matches(txn, l)), None)
        if hit:
            unmatched_ledger.remove(hit)
            # The ledger is the authoritative label: it knows who the
            # counterparty was, which a merchant name cannot show. Without this
            # inheritance PASS_THROUGH, CLAIM and OWN_TRANSFER never reach the
            # statement rows the totals are built from, and every "not my
            # spending" figure reads zero.
            if hit.category:
                txn.category = hit.category
                txn.category_by = hit.category_by or "manual"
            continue

        # Same merchant, same date, different amount is a mismatch rather than
        # two separate problems. Check that before calling it unrecorded.
        near = next(
            (
                l
                for l in unmatched_ledger
                if abs(txn.date - l.date) <= DATE_WINDOW
                and same_merchant(txn.description, l.description)
            ),
            None,
        )
        if near:
            unmatched_ledger.remove(near)
            found.append(
                Exception_(
                    kind="AMOUNT_MISMATCH",
                    severity="HIGH",
                    detail=(
                        f"{txn.description} on {txn.date}: statement says "
                        f"RM{abs(txn.amount)}, ledger says RM{abs(near.amount)}"
                    ),
                    statement_txn=txn,
                    ledger_txn=near,
                )
            )
            continue

        found.append(
            Exception_(
                kind="UNRECORDED",
                severity="HIGH" if abs(txn.amount) >= HIGH_VALUE else "MEDIUM",
                detail=(
                    f"{txn.description} RM{abs(txn.amount)} on {txn.date} is on the "
                    f"{txn.source} statement but not in the ledger"
                ),
                statement_txn=txn,
            )
        )

    for leftover in unmatched_ledger:
        found.append(
            Exception_(
                kind="MISSING_FROM_STATEMENT",
                severity="MEDIUM",
                detail=(
                    f"{leftover.description} RM{abs(leftover.amount)} on "
                    f"{leftover.date} is in the ledger but on no statement"
                ),
                ledger_txn=leftover,
            )
        )

    return found


def open_claims(ledger: list[Txn], statement: list[Txn]) -> list[tuple[Txn, Txn | None]]:
    """Every CLAIM row, with a possible repayment alongside it.

    The inflow is a SUGGESTION. A claim stays open until a human confirms it,
    because a coincidental inflow of the right size is not proof of repayment.
    Nothing here closes anything.
    """
    inflows = [t for t in statement if t.amount > 0]
    result = []
    for claim in (t for t in ledger if t.category == "CLAIM"):
        maybe = next(
            (i for i in inflows if i.amount == -claim.amount and i.date >= claim.date),
            None,
        )
        result.append((claim, maybe))
    return result


def sort_by_severity(exceptions: list[Exception_]) -> list[Exception_]:
    return sorted(exceptions, key=lambda e: (SEVERITY_ORDER[e.severity], e.kind))
