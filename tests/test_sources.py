"""Parser tests for the PDF sources.

These run against statement TEXT, not against PDF files, which is why
`reconbot.sources.pdfs` is a separate module: extracting text is one job with one
dependency, and parsing the text is the job with all the logic in it.

The fixtures below reproduce the two rendering defects these parsers exist to
survive — type names broken mid-word, and money values broken before the cents.
Both are invented examples in the documented shape; no real statement text is
committed anywhere in this repository.
"""

from datetime import date
from decimal import Decimal

from reconbot.models import money
from reconbot.sources import bank_pdf, tng

# --- e-wallet --------------------------------------------------------------

EWALLET_TEXT = """Transaction History
01/11/2026 Successful DuitNow QR 202611011234567890
HVK VEGETARIAN Split bill - RM58.33 RM127.53
02/11/2026 Successful CARDISSUANCE_ PAYMENT 202611029876543210
GRAB* RIDE MY - RM12.40 RM115.13
03/11/2026 Successful DUITNOW_RECEI VEFROM 202611031111111111
ACCOUNT OWNER transfer in + RM600.00 RM715.13
04/11/2026 Successful Reload 202611042222222222
Reload from bank RM180.00 RM895.13
"""


def test_a_type_name_broken_mid_word_still_matches():
    rows, unparsed = tng.parse(EWALLET_TEXT)
    assert unparsed == []
    assert [r.txn_type for r in rows] == [
        "DuitNow QR",
        "CARDISSUANCE_PAYMENT",
        "DUITNOW_RECEIVEFROM",
        "Reload",
    ]


def test_signs_come_from_the_statement_then_from_the_type():
    rows, _ = tng.parse(EWALLET_TEXT)
    amounts = [r.amount for r in rows]
    assert amounts[0] == money("-58.33"), "an explicit minus is a spend"
    assert amounts[2] == money("600.00"), "an explicit plus is an inflow"
    # The reload row carries no sign at all. Its type is the only evidence that
    # money arrived, and getting this wrong would turn a top-up into a spend.
    assert amounts[3] == money("180.00")


def test_the_last_two_money_tokens_are_amount_then_balance():
    rows, _ = tng.parse(EWALLET_TEXT)
    assert rows[0].amount == money("-58.33")
    assert rows[0].balance == money("127.53")


def test_description_survives_field_removal():
    rows, _ = tng.parse(EWALLET_TEXT)
    assert "HVK VEGETARIAN" in rows[0].description
    assert "RM" not in rows[0].description, "money must not leak into the merchant name"
    assert "202611011234567890" not in rows[0].description


def test_reference_is_captured_for_de_duplication():
    rows, _ = tng.parse(EWALLET_TEXT)
    assert rows[0].reference == "202611011234567890"


def test_a_row_that_cannot_be_parsed_is_reported_not_dropped():
    """The whole point: a silently dropped row corrupts every total while the run
    still looks clean."""
    broken = "05/11/2026 Successful DuitNow QR no amount on this row at all\n"
    rows, unparsed = tng.parse(broken)
    assert rows == []
    assert len(unparsed) == 1


# --- bank, with the garbled cents ------------------------------------------

#: `48` sits a newline away from `3,305.`, which is how the renderer emits it.
BANK_TEXT = """Statement Date Description Amount Balance
01/11/2026 SALARY EMPLOYER_X CR 4,000.
00 4,021.
00
05/11/2026 TNB BILL PAYMENT 215.
50 3,805.
50
09/11/2026 DUITNOW TRF TO EWALLET 500.
00 3,305.
50
"""


def test_cents_split_across_a_line_break_are_read():
    rows, unparsed = bank_pdf.parse(BANK_TEXT)
    assert unparsed == []
    assert [r.balance for r in rows] == [
        money("4021.00"),
        money("3805.50"),
        money("3305.50"),
    ]


def test_the_sign_comes_from_the_balance_chain():
    """A flattened debit/credit pair carries no sign. The chain does."""
    rows, _ = bank_pdf.parse(BANK_TEXT)
    assert rows[0].amount == money("4000.00"), "first row, marked CR"
    assert rows[1].amount == money("-215.50")
    assert rows[2].amount == money("-500.00")


def test_only_the_cents_are_repaired_from_the_chain():
    """Same ringgit, wrong cents is a rendering defect and is repaired."""
    text = (
        "01/11/2026 OPENING CR 100.\n00 100.\n00\n"
        "02/11/2026 ORIENTAL KOPI 26.\n99 73.\n60\n"
    )
    rows, unparsed = bank_pdf.parse(text)
    assert unparsed == []
    assert rows[1].amount == money("-26.40"), "the chain supplies the true cents"
    assert "cents repaired" in rows[1].note


def test_a_whole_ringgit_disagreement_is_not_repaired():
    """A ringgit or more apart is a missing row, not a rendering defect.
    Repairing it would make BALANCE_MISMATCH unable to ever fire.
    """
    text = (
        "01/11/2026 OPENING CR 100.\n00 100.\n00\n"
        "02/11/2026 ORIENTAL KOPI 26.\n40 53.\n60\n"  # chain says 46.40
    )
    rows, _ = bank_pdf.parse(text)
    assert rows[1].amount == money("-26.40"), "the statement's own figure is kept"
    assert "disagrees with the balance chain" in rows[1].note
    assert abs(rows[1].amount) != abs(rows[1].balance - money("100.00"))


def test_rows_keep_statement_order_for_the_balance_chain():
    rows, _ = bank_pdf.parse(BANK_TEXT)
    assert [r.seq for r in rows] == [0, 1, 2]
    assert rows[0].date == date(2026, 11, 1)


def test_money_stays_decimal_through_the_pdf_path():
    rows, _ = bank_pdf.parse(BANK_TEXT)
    assert all(isinstance(r.amount, Decimal) for r in rows)
