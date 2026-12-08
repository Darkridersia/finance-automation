"""End to end over a real encrypted PDF.

The parser tests work on text, which leaves the decrypt-and-extract step
untested — and that step holds the quietest failure in the project: `pypdf`
returns `0` from a failed decrypt instead of raising, and an undecrypted PDF
yields no text, so a wrong password reads exactly like a month with no
transactions.

So these tests build a real PDF, encrypt it, and read it back. The PDF is
assembled from raw syntax rather than committed as a binary fixture: a
statement-shaped PDF in a public repository invites the assumption that it came
from a real statement, and a reviewer cannot diff a binary.
"""

import io

import pytest

from reconbot.models import money
from reconbot.sources import pdfs, route

PASSWORD = "0123456789"

STATEMENT_LINES = [
    "Transaction History",
    "01/11/2026 Successful DuitNow QR 202611011234567890 HVK VEGETARIAN - RM58.33 RM127.53",
    "02/11/2026 Successful CARDISSUANCE_ PAYMENT 202611029876543210 GRAB RIDE - RM12.40 RM115.13",
]


def build_pdf(lines: list[str]) -> bytes:
    """A one-page PDF containing each line as text, built from raw PDF syntax."""
    content = "BT /F1 9 Tf 40 740 Td 12 TL\n"
    for line in lines:
        escaped = line.replace("\\", "\\\\").replace("(", r"\(").replace(")", r"\)")
        content += f"({escaped}) Tj T*\n"
    content += "ET"
    stream = content.encode("latin-1")

    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]"
        b"/Resources<</Font<</F1 4 0 R>>>>/Contents 5 0 R>>",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        b"<</Length " + str(len(stream)).encode() + b">>stream\n" + stream + b"\nendstream",
    ]

    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj".encode() + body + b"endobj\n")
    xref_at = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n".encode())
    out.write(b"0000000000 65535 f \n")
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(
        f"trailer<</Size {len(objects) + 1}/Root 1 0 R>>\nstartxref\n{xref_at}\n%%EOF\n".encode()
    )
    return out.getvalue()


@pytest.fixture
def locked_pdf(tmp_path):
    from pypdf import PdfWriter

    plain = tmp_path / "plain.pdf"
    plain.write_bytes(build_pdf(STATEMENT_LINES))

    writer = PdfWriter(clone_from=str(plain))
    writer.encrypt(PASSWORD)
    locked = tmp_path / "ewallet_statement.pdf"
    writer.write(str(locked))
    return locked


def test_the_right_password_reads_the_statement(locked_pdf):
    text = pdfs.extract_text(locked_pdf, PASSWORD)
    assert "HVK VEGETARIAN" in text


def test_a_wrong_password_raises_rather_than_reading_an_empty_month(locked_pdf):
    """The failure this test exists for: pypdf returns 0 from a failed decrypt
    instead of raising, and the resulting PDF yields no text. Read naively, that
    is indistinguishable from a statement with no transactions."""
    with pytest.raises(pdfs.PdfUnreadable, match="password was rejected"):
        pdfs.extract_text(locked_pdf, "9999999999")


def test_no_password_at_all_raises(locked_pdf):
    with pytest.raises(pdfs.PdfUnreadable, match="password-protected"):
        pdfs.extract_text(locked_pdf, "")


def test_the_router_takes_the_pdf_through_to_rows(locked_pdf, monkeypatch):
    monkeypatch.setenv("TNG_PDF_PASSWORD", PASSWORD)
    rows, unparsed = route.read_pdf(locked_pdf)

    assert unparsed == []
    assert [r.amount for r in rows] == [money("-58.33"), money("-12.40")]
    assert rows[0].source == "EWALLET"
    assert rows[0].id, "every row needs the de-duplication hash set"


def test_an_unrecognised_layout_is_refused_not_guessed(tmp_path):
    """Better to stop than to file a report over rows a parser misread."""
    odd = tmp_path / "something_else.pdf"
    odd.write_bytes(build_pdf(["Dear customer", "Your policy renews soon."]))
    with pytest.raises(route.Unrecognised):
        route.read_pdf(odd)


def test_a_statement_that_parses_to_nothing_is_refused(tmp_path):
    """The quietest failure available: a PDF that routes to a parser which finds
    no rows and reports no problems. The run then reconciles zero rows, finds
    zero exceptions, and files a report saying nothing is wrong.
    """
    pdf = tmp_path / "ewallet_statement.pdf"
    # Carries an e-wallet marker and a dated row, so it routes — but the row has
    # no amount, so the parser yields nothing usable.
    pdf.write_bytes(build_pdf(["tngdigital.com.my", "01/11/2026 DuitNow QR with no amount"]))

    with pytest.raises(route.Unrecognised, match="NO rows"):
        route.read_pdf(pdf)
