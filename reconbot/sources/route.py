"""Pick the right parser for a PDF and report what it could not read.

Routing is on the text's own fingerprint, not on the filename, because a file
dropped into a Drive folder by hand can be called anything.
"""

from pathlib import Path

from ..ingest import _is_internal, _row_id
from ..models import Txn
from . import bank_pdf, pdfs, tng


class Unrecognised(Exception):
    """The text came out of the PDF, but no parser claims this layout."""


def read_pdf(path: Path) -> tuple[list[Txn], list[str]]:
    """One PDF in, (rows, unparsed chunks) out.

    The password is looked up per source, so an e-wallet export and a bank
    statement in the same folder can carry different passwords.
    """
    for source in ("EWALLET", "BANK", ""):
        try:
            text = pdfs.extract_text(path, pdfs.password_for(source) if source else "")
            break
        except pdfs.PdfUnreadable as error:
            if "password was rejected" in str(error) or "no password was supplied" in str(error):
                last = error
                continue
            raise
    else:
        raise last

    # Order matters, and neither parser may simply go first.
    #
    # The footer block of deferred cents is unambiguous: nothing else produces
    # it, so it decides immediately.
    #
    # Otherwise the e-wallet's marker words decide, because the bank's remaining
    # fingerprint is a "Balance" column — which the e-wallet export also has, so
    # checking the bank next would let it take e-wallet statements.
    if bank_pdf.has_deferred_cents(text):
        rows, unparsed = bank_pdf.parse(text, source="BANK")
    elif tng.looks_like_tng(text):
        rows, unparsed = tng.parse(text, source="EWALLET")
    elif bank_pdf.looks_like_bank_pdf(text):
        rows, unparsed = bank_pdf.parse(text, source="BANK")
    else:
        raise Unrecognised(
            f"{path.name}: no parser recognised this layout. Run with --dump-text "
            f"to see what came out of the PDF."
        )

    if not rows:
        # A statement that parses to nothing is a routing or layout failure, not
        # a quiet month. Left to return an empty list, it reconciles zero rows,
        # finds zero exceptions and files a report saying all is well.
        raise Unrecognised(
            f"{path.name}: the layout was recognised but produced NO rows"
            + (f" ({len(unparsed)} chunks unparsed)" if unparsed else "")
            + ". Run with --dump-text to see what came out of the PDF."
        )

    for txn in rows:
        txn.id = _row_id(txn)
    return rows, unparsed


def load_pdfs(paths: list[Path]) -> tuple[list[Txn], list[Txn], list[Txn], list[str]]:
    """Several PDFs in, the same shape `ingest.load_statements` returns, plus the
    unparsed chunks.

    Internal-row filtering and cross-file de-duplication are applied here exactly
    as they are for CSVs, and for the same reasons: see `reconbot.ingest`.
    """
    per_file: list[list[Txn]] = []
    unparsed: list[str] = []
    for path in paths:
        rows, bad = read_pdf(path)
        per_file.append(rows)
        unparsed += [f"{path.name}: {chunk}" for chunk in bad]

    kept: list[Txn] = []
    internal: list[Txn] = []
    duplicates: list[Txn] = []
    seen: set[str] = set()

    for rows in per_file:
        seen_here: set[str] = set()
        for txn in rows:
            if _is_internal(txn.txn_type):
                internal.append(txn)
                continue
            if txn.id in seen and txn.id not in seen_here:
                duplicates.append(txn)
                continue
            seen_here.add(txn.id)
            kept.append(txn)
        seen |= seen_here

    return kept, internal, duplicates, unparsed
