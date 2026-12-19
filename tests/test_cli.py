"""What the run tells the world when it finishes.

A scheduled job reads the exit code and nothing else. These tests are the only
thing standing between "the script ran" and "your accounts are fine", which are
not the same statement and were reported with the same number.

Every test here clears the API key and the Drive credentials, so a machine that
has them configured still runs the tests offline and touches nobody's Drive.
"""

import csv
from pathlib import Path

import pytest

from reconbot import cli

HEADER = "Date,Description,Debit,Credit,Balance\n"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for name in (
        "ANTHROPIC_API_KEY",
        "GDRIVE_SA_JSON",
        "GDRIVE_SA_JSON_FILE",
        "GDRIVE_FOLDER_ID",
        "ACCOUNT_HOLDER_NAME",
    ):
        monkeypatch.delenv(name, raising=False)


def run(statement, out):
    return cli.main(["--statements", str(statement), "--no-ledger", "--out", str(out)])


def test_a_high_exception_makes_the_run_exit_non_zero(tmp_path):
    """Two identical charges on one statement is a DUPLICATE, severity HIGH.

    Its own code, not 1: a caller has to tell "needs looking at" from "broke".
    """
    charge = "24/11/2026,HVK VEGETARIAN,58.33,,100.00\n"
    statement = tmp_path / "bank.csv"
    statement.write_text(HEADER + charge + charge, encoding="utf-8")

    assert run(statement, tmp_path / "out") == cli.EXCEPTIONS_FOUND


def test_a_clean_statement_exits_zero(tmp_path):
    statement = tmp_path / "bank.csv"
    statement.write_text(
        HEADER
        + "24/11/2026,SHOP A,10.00,,90.00\n"
        + "25/11/2026,SHOP B,10.00,,80.00\n",
        encoding="utf-8",
    )

    assert run(statement, tmp_path / "out") == 0


def test_the_report_is_written_even_when_the_run_fails(tmp_path):
    """The exit code says come and look. It must not be the reason there is
    nothing to look at."""
    charge = "24/11/2026,HVK VEGETARIAN,58.33,,100.00\n"
    statement = tmp_path / "bank.csv"
    statement.write_text(HEADER + charge + charge, encoding="utf-8")
    out = tmp_path / "out"

    assert run(statement, out) == cli.EXCEPTIONS_FOUND
    assert (out / "report.html").exists()
    assert (out / "exceptions.csv").exists()


def test_a_description_cannot_become_a_spreadsheet_formula(tmp_path):
    """A transfer description is typed by whoever sent the money. Excel and
    Sheets execute a cell that starts with =, +, - or @, so a sender could put a
    live formula into the reconciliation output."""
    # Charged twice, so the description reaches exceptions.csv as a DUPLICATE.
    charge = '24/11/2026,"=HYPERLINK(""http://example.invalid"",""click"")",10.00,,90.00\n'
    statement = tmp_path / "bank.csv"
    statement.write_text(HEADER + charge + charge, encoding="utf-8")
    out = tmp_path / "out"
    run(statement, out)

    with open(out / "exceptions.csv", newline="", encoding="utf-8") as handle:
        cells = [cell for row in csv.reader(handle) for cell in row]
    formula_like = [
        cell
        for cell in cells
        if cell[:1] in ("=", "+", "-", "@") and not _is_number(cell)
    ]
    assert formula_like == [], formula_like


def _is_number(text):
    from decimal import Decimal, InvalidOperation

    try:
        Decimal(text)
    except InvalidOperation:
        return False
    return True


def test_a_negative_amount_stays_a_number(tmp_path):
    """Quoting every cell that starts with a minus would turn the amount column
    into text, which a spreadsheet will not sum or sort."""
    charge = "24/11/2026,SHOP A,58.33,,100.00\n"
    statement = tmp_path / "bank.csv"
    statement.write_text(HEADER + charge + charge, encoding="utf-8")
    out = tmp_path / "out"
    run(statement, out)

    amounts = [row[4] for row in _read(out / "exceptions.csv")[1:]]
    assert set(amounts) == {"-58.33"}, amounts


def _read(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.reader(handle))


def test_a_spreadsheet_is_named_rather_than_sent_to_the_pdf_reader(tmp_path, capsys):
    """Drive lists spreadsheets now, so one can arrive beside the statements.

    Handing it to the PDF reader reports an unrecognised layout, which reads
    like a parser bug and sends you looking in the wrong file.
    """
    book = tmp_path / "statement_dec.xlsx"
    book.write_bytes(b"PK\x03\x04 not really a workbook")

    code = cli.main(["--pdf", str(book), "--no-ledger", "--out", str(tmp_path / "out")])

    # Nothing else was supplied, so nothing could be reconciled.
    assert code == 1
    message = capsys.readouterr().out
    assert "statement_dec.xlsx" in message
    assert "no reader" in message
    assert "layout" not in message, "that wording belongs to the PDF parser"


def test_a_spreadsheet_does_not_take_the_readable_statements_down_with_it(
    tmp_path, capsys
):
    """The failure this fix exists for.

    A Drive folder holding a good statement and one spreadsheet reconciled
    NOTHING: the unreadable file returned 1 before the readable ones were ever
    opened, so a forwarded Excel export turned the whole weekly run red and
    emptied the report.
    """
    book = tmp_path / "statement_dec.xlsx"
    book.write_bytes(b"PK not really a workbook")
    csv_path = tmp_path / "bank_statement.csv"
    csv_path.write_text(
        "Date,Description,Debit,Credit,Balance\n"
        "01/12/2026,KOPITIAM,12.00,,988.00\n",
        encoding="utf-8",
    )

    code = cli.main(
        [
            "--pdf",
            str(book),
            "--statements",
            str(csv_path),
            "--no-ledger",
            "--out",
            str(tmp_path / "out"),
        ]
    )

    printed = capsys.readouterr().out
    # Reconciled, but NOT green: a scheduled run is read by its exit code, so a
    # file that was never read has to reach it. See the next test.
    assert code == cli.EXCEPTIONS_FOUND
    assert "1 statement rows" in printed, "the readable statement is still read"
    # ...and the skipped file is reported, never silent: a statement that was
    # not read is a transaction missing from every total on the page.
    assert "statement_dec.xlsx" in printed
    assert "could not be read and are NOT in the totals" in printed
    assert "1 rows or files" in printed


def test_a_skipped_file_survives_beside_real_pdfs(tmp_path, capsys):
    """Both bugs the first version of this fix shipped with.

    `route.load_pdfs` returns its own unparsed list, and assigning it threw the
    skipped files away: a Drive folder of PDFs plus one forwarded spreadsheet
    named the spreadsheet in the console and NOWHERE else — not in the count,
    not on the report. And the run exited 0, so the weekly job went green over
    a month it had only half read.

    The earlier test missed both because its only "PDF" was the spreadsheet, so
    the branch that overwrites the list never ran.
    """
    import sys

    sys.path.insert(0, str(Path(__file__).parent))
    from test_pdf_roundtrip import STATEMENT_LINES, build_pdf

    statement = tmp_path / "tng_statement.pdf"
    statement.write_bytes(build_pdf(STATEMENT_LINES))
    book = tmp_path / "statement_dec.xlsx"
    book.write_bytes(b"PK not really a workbook")
    out = tmp_path / "out"

    code = cli.main(
        ["--pdf", str(statement), str(book), "--no-ledger", "--out", str(out)]
    )

    printed = capsys.readouterr().out
    assert "2 statement rows" in printed, "the real PDF is still read"
    assert "statement_dec.xlsx" in printed
    assert "1 rows or files could not be read" in printed, "the count kept it"

    report = (out / "report.html").read_text(encoding="utf-8")
    assert "not included in any total above" in report, "the report kept it too"

    assert code == cli.EXCEPTIONS_FOUND, "a half-read month is not a green run"


def test_a_statement_that_reads_to_no_rows_is_refused(tmp_path, capsys):
    """A truncated download is not a quiet month.

    A CSV holding only its header reconciled zero rows, found zero exceptions
    and exited 0 with a report reading "no rows" - a confident clean month over
    a statement nobody read. The PDF path already refused exactly this.
    """
    csv_path = tmp_path / "bank_statement.csv"
    csv_path.write_text("Date,Description,Debit,Credit,Balance\n", encoding="utf-8")

    code = cli.main(
        ["--statements", str(csv_path), "--no-ledger", "--out", str(tmp_path / "out")]
    )

    assert code == 1
    printed = capsys.readouterr().out
    assert "bank_statement.csv" in printed
    assert "NO rows" in printed
    assert "0 exceptions" not in printed, "it must not reconcile and report at all"


def test_dumped_statement_text_lands_where_git_ignores_it(tmp_path, monkeypatch):
    """`--dump-text` writes real names and amounts to disk.

    `.gitignore` ignores `*.pdf.txt`. Written as `{stem}.txt` the file matched
    no ignore rule at all, so `--dump-text .` inside the repo put real
    statement text where `git add .` would commit it to a public repository.
    """
    ignore_rules = Path(".gitignore").read_text(encoding="utf-8").split()
    assert "*.pdf.txt" in ignore_rules, "the rule this naming depends on"

    from reconbot.sources import pdfs

    monkeypatch.setattr(pdfs, "read_any", lambda path, *a, **k: "statement text")
    statement = tmp_path / "statement_nov.pdf"
    statement.write_bytes(b"%PDF-1.4")
    target = tmp_path / "dumped"

    cli._dump_text([statement], target)

    # The name, not the stem: `statement_nov.txt` matched no ignore rule.
    assert (target / "statement_nov.pdf.txt").read_text(encoding="utf-8") == (
        "statement text"
    )
    assert not (target / "statement_nov.txt").exists()


def test_a_csv_beside_the_pdfs_is_read_as_a_statement(tmp_path, capsys):
    """Routing is by file type, so a CSV export reconciles like any statement.

    The sample data must stay out of it: a real run that quietly reconciled
    invented rows would report a clean month nobody has.
    """
    statement = tmp_path / "bank_dec.csv"
    statement.write_text(
        HEADER + "01/12/2026,99 SPEEDMART 2841,20.00,,80.00\n", encoding="utf-8"
    )

    code = cli.main(["--pdf", str(statement), "--no-ledger", "--out", str(tmp_path / "out")])

    assert code == 0
    printed = capsys.readouterr().out
    assert "1 statement rows" in printed, printed
    assert "Sample period" not in printed
