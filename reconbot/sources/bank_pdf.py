"""Parse a bank statement PDF whose cents do not sit next to their ringgit.

Two layouts, because one bank's export does something genuinely strange.

**Deferred cents.** The renderer emits the ringgit of every figure in the
transaction rows, then collects all the CENTS together in a block of
`MYR nn MYR nn` lines at the foot of the page:

    05 Dec 2026
    DUITNOW TO ACCOUNT
    EMPLOYER_X
    SALARY
        3,276.   3,305.
    ...
    MYR 45 MYR 48

`3,276.` and `3,305.` are the amount and the balance; their cents, `45` and
`48`, are forty lines further down. Pairing is positional: the nth cents value
belongs to the nth ringgit value in document order. Verified against a real
statement, where every balance in the chain then reconciles exactly.

**Inline cents.** The simpler defect, where `3,305.48` merely breaks across a
line as `3,305.` and `48`. Handled by the fallback path.

Three further properties of the real export matter as much as the cents:

* **Rows are newest first.** The balance chain only means anything oldest-first,
  so rows are reversed before any of it is used.
* **Money in and money out are separate columns**, and flattening the table
  destroys which one a figure sat in. The sign therefore comes from the chain:
  `amount = this balance - the previous balance`.
* **The page footer repeats balances** ("Current Balance 3,205.MYR 48"). Those
  figures sit between the last row and the cents block, and counting them as
  transaction figures shifts every later pairing by one. The footer is cut off.

Nothing is guessed. If the ringgit and cents counts disagree, the rows are
returned unparsed rather than paired up hopefully, because a silent off-by-one
here would misstate every amount on the statement.
"""

import re
from datetime import date, datetime
from decimal import Decimal

from ..models import Txn, money

#: `05 Dec 2026` and `01/11/2026`, at the start of a row.
_DATE_TEXT = re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{4})\b")
_DATE_SLASH = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b")

ROW_START = re.compile(
    r"(?=\b\d{1,2}\s+[A-Za-z]{3}[a-z]*\s+\d{4}\b|\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b)"
)

#: A ringgit figure with its decimal point but no cents: `3,276.`
_RINGGIT = re.compile(r"\b(\d[\d,]*)\.(?!\d)")

#: Money, with the cents attached or a line break away. The `\s*` is the point.
_MONEY_INLINE = re.compile(r"(?P<whole>\d[\d,]*)\.\s*(?P<cents>\d{2})\b")

#: The block of deferred cents at the foot of the page.
_CENTS_BLOCK = re.compile(r"^(?:MYR\s+\d{2}\s*)+$")
_CENTS_VALUE = re.compile(r"MYR\s+(\d{2})")
# The last row of a page can have its cents printed onto the end of its own
# ringgit line instead of into the block: "1,518.  2,295.MYR 83 MYR 02".
_CENTS_TAIL = re.compile(r"(?:MYR\s+\d{2}\s*)+$")

#: Where the transaction table stops and the account summary begins. Figures
#: below this line are repeated balances, not transactions.
_FOOTER = re.compile(
    r"^\s*(SA STATEMENT|Protected by PIDM|Current Balance|Available Balance"
    r"|Account Type|Account Status|Account Holder|Account Details as at)",
    re.I,
)

_DEBIT_MARK = re.compile(r"\b(DR|DEBIT|WITHDRAWAL)\b", re.I)
_CREDIT_MARK = re.compile(r"\b(CR|CREDIT|DEPOSIT)\b", re.I)

# Money In and Money Out are separate columns, and exactly one of them is empty
# on every row. The empty one survives extraction as a non-breaking space, so
# its position relative to the figure says which column the figure sits in:
#   "  8. \xa0   29."      figure, blank, balance -> Money In
#   "\xa0   200.   25."    blank, figure, balance -> Money Out
_BLANK_CELL = "\xa0"
_RINGGIT_FIGURE = re.compile(r"\d[\d,]*\.")

ONE_RINGGIT = Decimal("1.00")

_MONTHS = {
    m: i
    for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1
    )
}


def _read_date(chunk: str) -> date | None:
    match = _DATE_TEXT.search(chunk)
    if match:
        day, month, year = match.group(1), match.group(2).lower(), match.group(3)
        if month in _MONTHS:
            try:
                return date(int(year), _MONTHS[month], int(day))
            except ValueError:
                return None
    match = _DATE_SLASH.search(chunk)
    if match:
        day, month, year = (int(part) for part in match.groups())
        if year < 100:
            year += 2000
        try:
            return date(year, month, day)
        except ValueError:
            return None
    return None


def _split_body_and_cents(text: str) -> tuple[str, list[str]]:
    """Separate the transaction table from the deferred cents block.

    Returns (body text, cents values). An empty cents list means this statement
    uses the inline layout.

    EVERY page carries its own footer and its own cents block, so this cannot
    simply cut at the first summary heading and keep the rest: on a two-page
    statement that drops page two's transactions entirely. It walks the whole
    text instead, switching between table and footer and back again, and
    collects the cents from each footer in document order. Pairing stays correct
    across pages because each page contributes its own ringgit and its own cents
    in the same order.
    """
    lines = text.splitlines()

    first_row = next((i for i, line in enumerate(lines) if _read_date(line)), None)
    if first_row is None:
        return text, []

    body: list[str] = []
    cents: list[str] = []
    in_footer = False
    after_heading = False

    for position, line in enumerate(lines):
        # A summary heading closes the table; a dated row opens the one on the
        # following page. Headings above the first row are page furniture, not a
        # footer.
        is_heading = position > first_row and bool(_FOOTER.match(line))
        if is_heading:
            in_footer = True
        elif in_footer and not after_heading and _read_date(line):
            # ...but not the line straight after a heading. The footer prints
            # "Account Details as at" above a timestamp of its own, and reading
            # that date as the start of another page puts the cents block into
            # the body, where it is worth nothing and the whole statement
            # parses to no rows at all.
            in_footer = False
        after_heading = is_heading

        # Cents are taken wherever they appear, footer or not. Later pages
        # print their block inside the table with no heading above it, and
        # relying on the footer state dropped every one of those: 14 of the 90
        # cents this statement needs were found, and it parsed to no rows.
        if _CENTS_BLOCK.match(line.strip()):
            cents += _CENTS_VALUE.findall(line)
            continue

        if in_footer:
            # Summary figures ("Current Balance 197.MYR 05") carry cents too,
            # and they belong to no row. Inside the footer the whole line goes,
            # tail and all, or every amount after it shifts by one.
            continue

        tail = _CENTS_TAIL.search(line)
        if tail and line[: tail.start()].strip():
            cents += _CENTS_VALUE.findall(tail.group(0))
            body.append(line[: tail.start()])
            continue

        body.append(line)

    return "\n".join(body), cents


def parse(text: str, source: str = "BANK") -> tuple[list[Txn], list[str]]:
    """Statement text in, (rows, unparsed chunks) out, oldest first."""
    body, cents = _split_body_and_cents(text)
    chunks = [c.strip() for c in ROW_START.split(body) if _read_date(c)]
    if not chunks:
        return [], [c for c in ROW_START.split(body) if c.strip()]

    if cents:
        figures, problem = _pair_deferred_cents(chunks, cents)
        if problem:
            return [], [problem] + chunks
    else:
        figures = [
            [money(f"{m.group('whole')}.{m.group('cents')}") for m in _MONEY_INLINE.finditer(c)]
            for c in chunks
        ]

    return _build(chunks, figures, source)


def _pair_deferred_cents(
    chunks: list[str], cents: list[str]
) -> tuple[list[list[Decimal]], str]:
    """Attach the footer's cents to the rows' ringgit, positionally.

    Returns (figures per row, "") or ([], why it was refused). Refusing is the
    whole point: pairing mismatched counts would shift every figure on the
    statement by one and the report would look entirely plausible.
    """
    per_chunk = [_RINGGIT.findall(chunk) for chunk in chunks]
    total = sum(len(group) for group in per_chunk)
    if total != len(cents):
        return [], (
            f"refused: {total} ringgit figures in the rows but {len(cents)} cents "
            f"in the footer block. Pairing them would misstate every amount."
        )

    supply = iter(cents)
    figures: list[list[Decimal]] = []
    for group in per_chunk:
        figures.append([money(f"{whole}.{next(supply)}") for whole in group])
    return figures, ""


def _build(
    chunks: list[str], figures: list[list[Decimal]], source: str
) -> tuple[list[Txn], list[str]]:
    """Turn paired figures into rows, oldest first, signs from the chain."""
    # Statements print newest first. The balance chain is only meaningful in the
    # other direction, and `seq` has to agree with it.
    order = list(range(len(chunks)))
    dates = [_read_date(chunks[i]) for i in order]
    if len(dates) > 1 and dates[0] and dates[-1] and dates[0] > dates[-1]:
        order.reverse()

    rows: list[Txn] = []
    unparsed: list[str] = []
    previous_balance: Decimal | None = None

    for position, index in enumerate(order):
        chunk = chunks[index]
        values = figures[index]
        when = _read_date(chunk)
        if when is None or not values:
            unparsed.append(chunk)
            # The chain breaks here. Keeping the last good balance would make
            # the NEXT row's `balance - previous_balance` span two
            # transactions, so its amount silently becomes the sum of both —
            # and a gap of less than a ringgit is accepted as a cents repair
            # rather than reported. A restart costs the next row its sign
            # evidence, which is a known limit; a wrong amount is not.
            previous_balance = None
            continue

        balance = values[-1]
        stated = values[-2] if len(values) >= 2 else None
        amount, note = _settle_amount(chunk, stated, balance, previous_balance)
        if amount is None:
            unparsed.append(chunk)
            previous_balance = None
            continue

        rows.append(
            Txn(
                date=when,
                description=_describe(chunk),
                amount=amount,
                source=source,
                balance=balance,
                note=note,
                seq=position,
            )
        )
        previous_balance = balance

    return rows, unparsed


def _describe(chunk: str) -> str:
    """Whatever is left once the date and every figure is cut out.

    On this export that leaves the transaction type, the counterparty account
    number and the counterparty NAME — which is what makes OWN_TRANSFER
    detection possible at all, since a name is the only evidence that an inflow
    is the account holder's own money.
    """
    text = _DATE_TEXT.sub(" ", chunk)
    text = _DATE_SLASH.sub(" ", text)
    # Ringgit-only figures FIRST. Run the other way round, the inline pattern
    # reads a deferred-cents pair like "0.     29." as the single figure
    # "0.29" and leaves the trailing dot behind in the description.
    text = _RINGGIT.sub(" ", text)
    text = _MONEY_INLINE.sub(" ", text)
    # Any lone punctuation the figures left behind.
    text = re.sub(r"(?<!\w)[.,](?!\w)", " ", text)
    return " ".join(text.split()) or "(no description)"


def _direction_from_columns(chunk: str) -> int | None:
    """+1 for money in, -1 for money out, None when there is no blank cell."""
    for line in reversed(chunk.splitlines()):
        figure = _RINGGIT_FIGURE.search(line)
        if figure and _BLANK_CELL in line:
            return -1 if line.index(_BLANK_CELL) < figure.start() else 1
    return None


def _settle_amount(
    chunk: str,
    stated: Decimal | None,
    balance: Decimal,
    previous_balance: Decimal | None,
) -> tuple[Decimal | None, str]:
    """Decide the row's amount, and say so when the chain had to supply it."""
    if previous_balance is None:
        # Opening row: no chain yet. The blank column is better evidence than
        # any word in the description, and it is what makes the first row of a
        # statement right. Getting it wrong is not only a wrong sign: the amount
        # is part of a row's identity, so the same transaction read from two
        # overlapping statements no longer matches itself, survives
        # de-duplication twice, and is reported as a balance mismatch.
        if stated is None:
            return None, ""
        direction = _direction_from_columns(chunk)
        if direction is not None:
            return direction * stated, ""
        # Without one, assume money out — a spend wrongly called an inflow
        # quietly understates the total, which is the failure that hides.
        if _CREDIT_MARK.search(chunk) and not _DEBIT_MARK.search(chunk):
            return stated, ""
        return -stated, ""

    derived = balance - previous_balance

    if stated is None:
        return derived, "amount taken from the balance chain"

    if abs(derived) == stated:
        # Figure read cleanly; the chain supplied only the sign.
        return derived, ""

    if abs(abs(derived) - stated) < ONE_RINGGIT:
        return derived, f"cents repaired from the balance chain (read as {stated})"

    # A whole ringgit or more apart is a missing row, not a rendering defect.
    # Keep the statement's own figure so BALANCE_MISMATCH reports the break;
    # taking the chain's figure instead would leave that check unable to fire.
    direction = -1 if derived < 0 else 1
    return direction * stated, f"disagrees with the balance chain by {abs(derived) - stated}"


def has_deferred_cents(text: str) -> bool:
    """True when the page carries the footer block of `MYR nn` cents values.

    The single unambiguous fingerprint available to the router: no other layout
    here produces it. A "Balance" column is not unambiguous — the e-wallet
    export has one too.
    """
    return bool(_split_body_and_cents(text)[1])


def looks_like_bank_pdf(text: str) -> bool:
    """Routing fingerprint: dated rows, and either a balance column or the
    deferred cents block that only this layout produces."""
    body, cents = _split_body_and_cents(text)
    if not any(_read_date(c) for c in ROW_START.split(body)):
        return False
    if cents:
        return True
    squashed = re.sub(r"[^a-z]", "", text[:6000].lower())
    return "balance" in squashed or "penyata" in squashed
