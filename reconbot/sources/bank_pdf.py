"""Parse a bank statement PDF whose cents survive the export badly.

One defect drives this whole module. The renderer puts a line break inside money
values, so `3,305.48` is extracted as `3,305.` followed by `48` — sometimes a
space apart, sometimes a newline apart, sometimes several tokens apart. A plain
`\\d+\\.\\d{2}` match finds nothing, and a tolerant match sometimes grabs the
wrong two digits.

The repair uses the running balance as the authority:

    amount = this row's balance - the previous row's balance

That is exact whenever both balances parsed, and it also settles the sign, which
a flattened debit/credit pair no longer carries.

The repair is deliberately limited to the CENTS. If the parsed ringgit figure and
the chain disagree by a whole ringgit or more, that is not a rendering defect —
it is a missing or corrupt row, which is exactly what `BALANCE_MISMATCH` exists
to report. Overwriting the amount wholesale from the chain would make that check
tautological: amounts derived from balances can never disagree with balances.
"""

import re
from datetime import datetime
from decimal import Decimal

from ..models import Txn, money

ROW_START = re.compile(r"(?=\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b)")

_DATE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b")

#: Money, tolerating the break the renderer inserts before the cents. The `\s*`
#: after the decimal point is the entire point of this pattern.
_MONEY = re.compile(r"(?P<whole>\d[\d,]*)\.\s*(?P<cents>\d{2})\b")

#: Some rows mark direction explicitly. Used only for the first row, where there
#: is no previous balance to derive the sign from.
_DEBIT_MARK = re.compile(r"\b(DR|DEBIT|WITHDRAWAL)\b", re.I)
_CREDIT_MARK = re.compile(r"\b(CR|CREDIT|DEPOSIT)\b", re.I)

ONE_RINGGIT = Decimal("1.00")


def _value(match: re.Match) -> Decimal:
    return money(f"{match.group('whole')}.{match.group('cents')}")


def parse(text: str, source: str = "BANK") -> tuple[list[Txn], list[str]]:
    """Statement text in, (rows, unparsed chunks) out.

    Rows come back in statement order with `seq` set, because the balance chain
    is only meaningful in order and the dates alone do not establish it: several
    transactions share one date.
    """
    chunks = [c.strip() for c in ROW_START.split(text) if _DATE.search(c)]

    rows: list[Txn] = []
    unparsed: list[str] = []
    previous_balance: Decimal | None = None

    for position, chunk in enumerate(chunks):
        date_match = _DATE.search(chunk)
        amounts = list(_MONEY.finditer(chunk))
        if not date_match or not amounts:
            unparsed.append(chunk)
            continue

        day, month, year = (int(part) for part in date_match.groups())
        if year < 100:
            year += 2000
        try:
            when = datetime(year, month, day).date()
        except ValueError:
            unparsed.append(chunk)
            continue

        # Last token is the closing balance; the one before it is the amount.
        balance = _value(amounts[-1])
        parsed = _value(amounts[-2]) if len(amounts) >= 2 else None

        amount, note = _settle_amount(chunk, parsed, balance, previous_balance)
        if amount is None:
            unparsed.append(chunk)
            continue

        spans = [date_match.span(), amounts[-1].span()]
        if len(amounts) >= 2:
            spans.append(amounts[-2].span())
        remaining = chunk
        for span in sorted(spans, key=lambda s: -s[0]):
            remaining = remaining[: span[0]] + " " + remaining[span[1] :]
        description = " ".join(remaining.split())

        rows.append(
            Txn(
                date=when,
                description=description or "(no description)",
                amount=amount,
                source=source,
                balance=balance,
                note=note,
                seq=position,
            )
        )
        previous_balance = balance

    return rows, unparsed


def _settle_amount(
    chunk: str,
    parsed: Decimal | None,
    balance: Decimal,
    previous_balance: Decimal | None,
) -> tuple[Decimal | None, str]:
    """Decide the row's amount, and say so when the cents were repaired.

    Returns (amount, note). `None` means the row could not be settled at all and
    belongs in the unparsed list rather than in the totals.
    """
    if previous_balance is None:
        # First row of the statement: no chain yet, so the explicit direction
        # marker is all there is. Without one, assume money out, which is the
        # safe default for the same reason as in the e-wallet parser.
        if parsed is None:
            return None, ""
        if _CREDIT_MARK.search(chunk) and not _DEBIT_MARK.search(chunk):
            return parsed, ""
        return -parsed, ""

    derived = balance - previous_balance

    if parsed is None:
        # Only one money token on the row: the amount never made it out of the
        # renderer. The chain is the only source, so take it and say so.
        return derived, "amount taken from the balance chain"

    if abs(derived) == parsed:
        # The figure parsed cleanly; the chain only supplied the sign.
        return derived, ""

    if abs(abs(derived) - parsed) < ONE_RINGGIT:
        # Same ringgit, different cents: the rendering defect this module exists
        # for. Repair the cents from the chain.
        return derived, f"cents repaired from the balance chain (read as {parsed})"

    # A whole ringgit or more apart. Not a rendering defect. Keep what the
    # statement said and let BALANCE_MISMATCH report the break.
    direction = -1 if derived < 0 else 1
    return direction * parsed, f"disagrees with the balance chain by {abs(derived) - parsed}"


def looks_like_bank_pdf(text: str) -> bool:
    """Routing fingerprint: dated rows with a running balance and no wallet types."""
    head = text[:6000]
    squashed = re.sub(r"[^a-z]", "", head.lower())
    has_balance_column = "balance" in squashed or "penyata" in squashed
    return bool(ROW_START.split(head)[1:]) and has_balance_column
