"""CSV in, Txn out.

Three readers, because the three sources look nothing alike:

  e-wallet  Date Status "Transaction Type" Reference Description Details Amount Balance
  bank      Date Description Debit Credit Balance
  ledger    date description amount category note

Two jobs beyond parsing, and both change the totals:

  * drop internal rows (reloads, cash in/out, interest) — see INTERNAL_TYPES
  * de-duplicate rows that appear in more than one export

De-duplication is deliberately scoped ACROSS files only. A genuine double charge
is the same date, merchant and amount twice in ONE file, which is exactly what a
naive row hash would delete. Collapsing it would hide the DUPLICATE exception and
the run would look clean while being wrong.
"""

import csv
import hashlib
from collections import Counter
from datetime import date, datetime
from pathlib import Path

from .models import Txn, money


class EmptyStatement(Exception):
    """A statement file was read but produced no rows."""


#: Transaction types that are not spending. A wallet top-up is money arriving in
#: the wallet from the account holder's own bank; counting it as either income or
#: spend makes every total wrong and fills the exception list with phantoms.
INTERNAL_TYPES = {
    "reload",
    "quick reload payment",
    "ewallet cash out",
    "cash out",
    "cash in",
    "daily earnings",
}

#: Types that mean "a top-up arrived in the wallet". Paired against bank debits
#: to find reloads that left the bank and never landed.
RELOAD_TYPES = {"reload", "quick reload payment"}

_EWALLET_DATE = "%d/%m/%Y"
_LEDGER_DATE = "%Y-%m-%d"


def _parse_date(text: str, fmt: str) -> date:
    return datetime.strptime(text.strip(), fmt).date()


def _row_id(txn: Txn) -> str:
    """Stable hash of a row's meaning.

    The source filename is deliberately NOT part of the hash: two exports of the
    same transaction must collide so cross-file de-duplication can drop one.
    A reference, where the statement supplies one, identifies the transaction
    better than its text does.
    """
    if txn.reference:
        key = f"{txn.source}|{txn.reference}"
    else:
        normalised = " ".join(txn.description.lower().split())
        key = f"{txn.source}|{txn.date}|{normalised}|{txn.amount}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _is_internal(txn_type: str) -> bool:
    lowered = " ".join(txn_type.lower().replace("_", " ").split())
    return any(marker in lowered for marker in INTERNAL_TYPES)


def read_ewallet(path: Path) -> list[Txn]:
    """E-wallet export. Amount is signed; negative is money out."""
    rows = []
    with open(path, newline="", encoding="utf-8") as handle:
        for position, raw in enumerate(csv.DictReader(handle)):
            if (raw.get("Status") or "").strip().lower() not in ("", "successful"):
                continue
            txn = Txn(
                date=_parse_date(raw["Date"], _EWALLET_DATE),
                description=(raw.get("Description") or "").strip(),
                amount=money(raw.get("Amount")),
                source="EWALLET",
                txn_type=(raw.get("Transaction Type") or "").strip(),
                reference=(raw.get("Reference") or "").strip(),
                balance=money(raw["Balance"]) if raw.get("Balance") else None,
                note=(raw.get("Details") or "").strip(),
                seq=position,
            )
            txn.id = _row_id(txn)
            rows.append(txn)
    return rows


def read_bank(path: Path) -> list[Txn]:
    """Bank export. Separate Debit and Credit columns, no signed amount."""
    rows = []
    with open(path, newline="", encoding="utf-8") as handle:
        for position, raw in enumerate(csv.DictReader(handle)):
            debit = money(raw.get("Debit"))
            credit = money(raw.get("Credit"))
            txn = Txn(
                date=_parse_date(raw["Date"], _EWALLET_DATE),
                description=(raw.get("Description") or "").strip(),
                amount=credit - debit,
                source="BANK",
                balance=money(raw["Balance"]) if raw.get("Balance") else None,
                seq=position,
            )
            txn.id = _row_id(txn)
            rows.append(txn)
    return rows


def read_ledger(path: Path) -> list[Txn]:
    """Hand-kept record. A category typed here beats both rules and the model."""
    rows = []
    with open(path, newline="", encoding="utf-8") as handle:
        for position, raw in enumerate(csv.DictReader(handle)):
            category = (raw.get("category") or "").strip().upper()
            txn = Txn(
                date=_parse_date(raw["date"], _LEDGER_DATE),
                description=(raw.get("description") or "").strip(),
                amount=money(raw.get("amount")),
                source="LEDGER",
                note=(raw.get("note") or "").strip(),
                category=category,
                category_by="manual" if category else "",
                seq=position,
            )
            txn.id = _row_id(txn)
            rows.append(txn)
    return rows


def dedupe_across_files(per_file: list[list[Txn]]) -> tuple[list[Txn], list[Txn], list[Txn]]:
    """Split every file's rows into (kept, internal, cross-file repeats).

    Shared by the CSV and PDF paths, which must agree: two copies of this loop
    drifting apart would mean a charge dropped by one source and kept by the
    other, with nothing to say which total is right.

    HOW MANY TIMES a row appears is what matters, not whether it has been seen.
    A bank statement carries no reference, so a genuine double charge is two
    rows of identical identity. Asking only "was this id in an earlier file"
    drops BOTH copies out of a later export the moment an earlier one held one
    of them — the charge leaves every total and `find_duplicates` has nothing
    left to find. Comparing counts keeps the second copy, which is the evidence.
    """
    kept: list[Txn] = []
    internal: list[Txn] = []
    duplicates: list[Txn] = []
    seen: Counter[str] = Counter()
    position = 0

    for rows in per_file:
        # `seq` is the only thing that orders rows sharing a date, and every
        # parser numbers its own file from zero. Two exports covering one day
        # would interleave as 0,0,1,1 and the balance chain would compare rows
        # that never followed each other. Renumbered across the whole run, in
        # the order the files were given.
        for txn in rows:
            txn.seq = position
            position += 1

        here: Counter[str] = Counter()
        for txn in rows:
            # Counted BEFORE being classified. An internal row is filtered out
            # of spending, not out of the balance chain, which is handed every
            # row including these. Classifying first left reloads and cash-outs
            # out of the de-duplication entirely, so an overlapping export
            # contributed a second copy of each: the chain then met the same
            # top-up twice and reported a HIGH mismatch on correct statements.
            here[txn.id] += 1
            if here[txn.id] <= seen[txn.id]:
                duplicates.append(txn)
                continue
            if _is_internal(txn.txn_type):
                internal.append(txn)
                continue
            kept.append(txn)
        # `|=` on a Counter keeps the larger count per key, so a file holding a
        # charge twice raises the bar for every file after it.
        seen |= here

    return kept, internal, duplicates


def load_statements(paths: list[Path]) -> tuple[list[Txn], list[Txn], list[Txn]]:
    """Read every statement.

    Returns (spending rows, internal rows, rows dropped as cross-file duplicates).
    The last two are returned rather than discarded so the report can show the
    filters did something.
    """
    per_file: list[list[Txn]] = []
    for path in paths:
        with open(path, newline="", encoding="utf-8") as handle:
            header = handle.readline()
        reader = read_ewallet if "Transaction Type" in header else read_bank
        rows = reader(path)
        if not rows:
            # The same rule the PDF path applies in `sources.route.read_pdf`: a
            # statement that reads to nothing is a truncated download or a
            # changed export format, not a quiet month. Left to return an empty
            # list it reconciled zero rows, found zero exceptions and exited 0
            # with a report reading "no rows" — a confident clean month that
            # was never read.
            # shortcut: a real empty month is indistinguishable from a
            # truncated file here, so both are refused. Upgrade when an account
            # that can legitimately have no rows in a period is added.
            raise EmptyStatement(
                f"{path.name}: read as a statement but produced NO rows. "
                f"Check the file is a complete export in the expected format."
            )
        per_file.append(rows)

    return dedupe_across_files(per_file)
