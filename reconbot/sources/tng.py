"""Parse an e-wallet "Transaction History" PDF.

The export is a table flattened into text, so the column boundaries are gone.
What survives is the field ORDER, which the parser relies on instead:

    Date · Status · Transaction Type · Reference · Description · Details · Amount · Balance

Two properties of this export shape the whole module.

**Rows begin with a date and nothing else does.** That makes a lookahead on the
date pattern the only reliable row splitter; blank lines and page breaks fall
wherever the renderer put them.

**The renderer breaks long type names mid-word**, so `CARDISSUANCE_PAYMENT`
arrives as `CARDISSUANCE_ PAYMENT` and `DUITNOW_RECEIVEFROM` as
`DUITNOW_RECEI VEFROM`. Type matching therefore strips whitespace and
underscores from both sides of the comparison rather than trying to guess where
the breaks will land.

A row that does not parse is returned in the `unparsed` list, never dropped.
"""

import re
from datetime import datetime

from ..models import Txn, money

#: Rows start with d/m/yyyy. Used as a lookahead so the date stays on its row.
ROW_START = re.compile(r"(?=\b\d{1,2}/\d{1,2}/\d{4}\b)")

_DATE = re.compile(r"\b(\d{1,2}/\d{1,2}/\d{4})\b")

#: `- RM 58.33`, `+RM1,234.50`, `RM58.33`. The sign is optional: some rows carry
#: the direction only in the transaction type.
#:
#: Up to four decimals, because daily interest is printed at full precision:
#: `RM0.0591`. Stopping at two read that as `RM0.05` and left the `91` behind,
#: where it became part of the description and so part of what the model is
#: shown as a merchant name.
_MONEY = re.compile(r"(?P<sign>[-+])?\s*RM\s*(?P<value>\d[\d,]*\.\d{2,4})")

#: The export prints one table per pot — the spending wallet and the GO+
#: savings fund — one after the other, with identical columns and identical date
#: format. The ONLY thing that says which pot a row belongs to is the last
#: column's heading. Without reading it, both pots' balances chain as one and
#: the first row of the second table looks like several hundred ringgit
#: appearing out of nowhere.
_SECTION = re.compile(r"^Date\s+Status\s+.*?(Wallet|GO\+)\s+Balance\s*$", re.M)

#: Suffixed onto the source so the savings pot gets its own balance chain, and
#: so a transfer between the two pots is not mistaken for a bank reload.
GOPLUS_SUFFIX = "_GOPLUS"

#: A line holding nothing but capitals and digits, at least one of them a digit.
#: That is the shape of a reference the renderer had to wrap: it ran out of
#: column width and continued the same token on the next line, with no hyphen
#: and no marker. The digit is what keeps a merchant name out: `CHAGEE` sits on
#: a line of its own and would otherwise be glued onto the reference above it.
_WRAPPED_PIECE = re.compile(r"^(?=[A-Z0-9]*\d)[A-Z0-9]+$")

#: True when a line ends mid-token, so the next line may be its continuation.
_ENDS_MID_TOKEN = re.compile(r"[A-Z0-9]$")

_STATUS = re.compile(r"\b(Successful|Success|Failed|Pending|Reversed)\b", re.I)

#: A reference is a long unbroken run of digits and letters. Short runs are part
#: of merchant names, so the length floor matters.
_REFERENCE = re.compile(r"\b[A-Z0-9]{12,}\b")

#: Every transaction type the export is known to emit, longest first so that
#: "DuitNow QR TNGD" wins over "DuitNow QR".
TYPES = (
    "Quick Reload Payment (via GO+ Balance)",
    "Quick Reload Payment",
    "CARDISSUANCE_PAYMENT",
    "DUITNOW_RECEIVEFROM",
    "DUITNOW_TRANSFERTO",
    "DuitNow QR TNGD",
    "DuitNow QR",
    "Transfer to Wallet",
    "Receive from Wallet",
    "GO+ Daily Earnings",
    "eWallet Cash Out",
    "GO+ Cash In",
    "Cash Out",
    "Cash In",
    "Cashback",
    "Reload",
    "Refund",
    "Payment",
)

#: Types that are money arriving. Everything else that carries no explicit sign
#: is treated as money leaving, which is the safe default: an inflow wrongly
#: called a spend inflates the spend total and gets noticed, while a spend
#: wrongly called an inflow quietly understates it.
INFLOW_TYPES = {
    "cashback",
    "duitnowreceivefrom",
    "receivefromwallet",
    "refund",
    "reload",
    "quickreloadpayment",
    "quickreloadpaymentviagobalance",
    "godailyearnings",
    "gocashin",
    "cashin",
}


def _squash(text: str) -> str:
    """Lowercase, with whitespace, underscores and punctuation removed.

    Used only for comparing type names, so that a name the renderer split across
    a line break still matches the name this module knows.
    """
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _find_type(chunk: str) -> tuple[str, int, int]:
    """The transaction type, and the span it occupied, or ("", -1, -1).

    Matches on the squashed form, then walks the original text to recover the
    span, because the span is what lets the description be found by elimination.
    """
    squashed_chunk = _squash(chunk)
    # Map each character of the squashed text back to its index in the original.
    positions = [i for i, char in enumerate(chunk) if re.match(r"[a-z0-9]", char.lower())]

    for name in TYPES:
        needle = _squash(name)
        at = squashed_chunk.find(needle)
        if at != -1:
            return name, positions[at], positions[at + len(needle) - 1] + 1
    return "", -1, -1


def _rejoin_wrapped(chunk: str) -> str:
    """The chunk with wrapped reference pieces glued back onto their own line.

    Used ONLY to read the reference's value. The reference is what
    `ingest._row_id` identifies a row by, and its opening characters are a date
    and a terminal number that every transaction of that day shares — so a
    reference cut at the first line break names the day, not the transaction,
    and de-duplication then treats a day's rows as copies of one another.

    The description is still taken from the original text. Gluing is a guess
    about where the renderer broke a token, and a wrong guess here would cost a
    merchant name, which is worth more than the few reference digits it leaves
    behind.
    """
    lines: list[str] = []
    for line in chunk.split("\n"):
        piece = line.strip()
        if lines and _WRAPPED_PIECE.match(piece) and _ENDS_MID_TOKEN.search(lines[-1]):
            lines[-1] += piece
        else:
            lines.append(line)
    return "\n".join(lines)


def _sections(text: str, source: str) -> list[tuple[str, str]]:
    """(source, text) for each pot's table, in document order.

    Text before the first heading keeps the plain source: a covering page
    carries no rows, and an export with no heading at all is still worth
    parsing as one pot rather than as nothing.
    """
    headings = list(_SECTION.finditer(text))
    if not headings:
        return [(source, text)]

    parts: list[tuple[str, str]] = []
    if headings[0].start():
        parts.append((source, text[: headings[0].start()]))
    for position, heading in enumerate(headings):
        end = headings[position + 1].start() if position + 1 < len(headings) else len(text)
        pot = source + GOPLUS_SUFFIX if heading.group(1) == "GO+" else source
        parts.append((pot, text[heading.end() : end]))
    return parts


def parse(text: str, source: str = "EWALLET") -> tuple[list[Txn], list[str]]:
    """Statement text in, (rows, unparsed chunks) out."""
    chunks = [
        (pot, chunk.strip())
        for pot, part in _sections(text, source)
        for chunk in ROW_START.split(part)
        if _DATE.search(chunk)
    ]

    rows: list[Txn] = []
    unparsed: list[str] = []

    for position, (pot, chunk) in enumerate(chunks):
        date_match = _DATE.search(chunk)
        amounts = list(_MONEY.finditer(chunk))
        if not date_match or not amounts:
            unparsed.append(chunk)
            continue

        try:
            when = datetime.strptime(date_match.group(1), "%d/%m/%Y").date()
        except ValueError:
            unparsed.append(chunk)
            continue

        # The last two money tokens are the amount and the closing balance. With
        # only one token present the export omitted the balance for that row.
        amount_match = amounts[-2] if len(amounts) >= 2 else amounts[-1]
        balance = money(amounts[-1].group("value")) if len(amounts) >= 2 else None

        txn_type, type_start, type_end = _find_type(chunk)
        value = money(amount_match.group("value"))
        sign = amount_match.group("sign")
        if sign == "-":
            value = -value
        elif sign is None and _squash(txn_type) not in INFLOW_TYPES:
            value = -value

        status_match = _STATUS.search(chunk)
        # Two reads of the same field. The span of the first is what gets cut
        # out of the description; the second is the value, read from text whose
        # wrapped pieces have been glued back together. See `_rejoin_wrapped`.
        reference_match = _REFERENCE.search(chunk)
        whole_reference = _REFERENCE.search(_rejoin_wrapped(chunk))

        # The description is what is left once every field with a known shape has
        # been cut out. Parsing it positionally would break the moment a merchant
        # name contained a digit.
        spans = [
            date_match.span(),
            amount_match.span(),
            amounts[-1].span(),
            status_match.span() if status_match else None,
            reference_match.span() if reference_match else None,
            (type_start, type_end) if type_start != -1 else None,
        ]
        remaining = chunk
        for span in sorted((s for s in spans if s), key=lambda s: -s[0]):
            remaining = remaining[: span[0]] + " " + remaining[span[1] :]
        description = " ".join(remaining.split())

        if not description and not txn_type:
            unparsed.append(chunk)
            continue

        rows.append(
            Txn(
                date=when,
                description=description or txn_type,
                amount=value,
                source=pot,
                txn_type=txn_type,
                reference=whole_reference.group(0) if whole_reference else "",
                # The savings pot's balance is recorded as unknown, which keeps
                # it out of the balance chain. Its column moves for rows printed
                # in the WALLET table: a reload "via GO+ Balance" takes money
                # out of the pot and is listed over there, so the pot's own rows
                # can never add up. Storing the figure and checking it would
                # report a HIGH exception on every single run, which is how a
                # real exception comes to be ignored.
                balance=None if pot.endswith(GOPLUS_SUFFIX) else balance,
                seq=position,
            )
        )

    return rows, unparsed


#: Markers only this export carries. "Transaction History" is NOT among them:
#: a bank statement headed "Account Details and Transaction History" contains it,
#: and matching on it routed that statement here, where it produced zero rows
#: and zero complaints.
_FINGERPRINTS = ("tngdigital", "gobalance", "godailyearnings", "ewalletcashout", "duitnowqr")


def looks_like_tng(text: str) -> bool:
    """Enough of a fingerprint to route a PDF to this parser.

    Needs BOTH a marker unique to this export and at least one row in its date
    format. Either alone is too weak: the markers can appear in a covering
    letter, and `d/m/yyyy` rows are not unique to anyone.
    """
    squashed = _squash(text[:8000])
    if not any(mark in squashed for mark in _FINGERPRINTS):
        return False
    return bool(ROW_START.split(text)[1:])
