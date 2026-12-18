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
from reconbot import reconcile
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


# --- bank, with the cents deferred to a block at the foot of the page -------

#: The layout a real export produces: every figure's ringgit appears in the
#: transaction rows, and all of the CENTS are collected at the bottom as
#: `MYR nn MYR nn` lines, paired positionally with the ringgit above.
#:
#: Invented figures throughout, in the real layout's shape. The chain below is
#: internally consistent, oldest first: 49.95 + 0.05 = 50.00,
#: 50.00 + 1650.25 = 1700.25, 1700.25 - 200.00 = 1500.25.
DEFERRED_CENTS_TEXT = """Account Details and Transaction History
Date Transaction Details Money In Money Out Balance
05 Dec 2026
DUITNOW TO ACCOUNT
900000001
ACCOUNT_OWNER
Fund Transfer
    200.   1,500.
05 Dec 2026
DUITNOW TO ACCOUNT
900000002
EMPLOYER_X SDN. BHD.
SALARY NOV'26
  1,650.     1,700.
30 Nov 2026 CREDIT INTEREST   0.     50.
30 Nov 2026
DUITNOW TO ACCOUNT
900000003
FRIEND_A
Fund transfer
  9.     49.
SA STATEMENT
Protected by PIDM up to RM250,000 for each depositor
Current Balance
  1,500.MYR 25
Available Balance
  1,500.MYR 25
Account Holder
ACCOUNT_OWNER
MYR 00 MYR 25
MYR 25 MYR 25
MYR 05 MYR 00
MYR 00 MYR 95
"""


def test_cents_deferred_to_the_footer_are_paired_positionally():
    rows, unparsed = bank_pdf.parse(DEFERRED_CENTS_TEXT)
    assert unparsed == []
    assert [r.balance for r in rows] == [
        money("49.95"),
        money("50.00"),
        money("1700.25"),
        money("1500.25"),
    ]


def test_rows_are_reversed_to_oldest_first():
    """Statements print newest first. The balance chain is only meaningful the
    other way round, and `seq` has to agree with it."""
    rows, _ = bank_pdf.parse(DEFERRED_CENTS_TEXT)
    assert [r.date for r in rows] == [
        date(2026, 11, 30),
        date(2026, 11, 30),
        date(2026, 12, 5),
        date(2026, 12, 5),
    ]
    assert [r.seq for r in rows] == [0, 1, 2, 3]


def test_signs_come_from_the_chain_in_the_deferred_layout():
    """Money in and money out are separate columns, and flattening the table
    loses which one a figure sat in."""
    rows, _ = bank_pdf.parse(DEFERRED_CENTS_TEXT)
    assert [r.amount for r in rows] == [
        money("-9.00"),
        money("0.05"),
        money("1650.25"),
        money("-200.00"),
    ]


def test_the_footers_repeated_balances_are_not_counted_as_figures():
    """The footer reprints the balance twice ("Current Balance 1,500.MYR 25").
    Counted as transaction figures, those shift every pairing by one and every
    amount on the statement comes out wrong while looking entirely plausible.
    """
    rows, unparsed = bank_pdf.parse(DEFERRED_CENTS_TEXT)
    assert unparsed == []
    assert len(rows) == 4
    assert rows[-1].amount == money("-200.00")


def test_a_cents_count_that_does_not_match_is_refused_not_guessed():
    broken = DEFERRED_CENTS_TEXT.replace("MYR 00 MYR 95\n", "MYR 00\n")
    rows, unparsed = bank_pdf.parse(broken)
    assert rows == []
    assert any("refused" in chunk for chunk in unparsed)


def test_the_counterparty_name_survives_into_the_description():
    """An inflow carrying the account holder's own name is their own money, not
    income. The name is the only evidence of that, so it must not be stripped."""
    rows, _ = bank_pdf.parse(DEFERRED_CENTS_TEXT)
    assert "ACCOUNT_OWNER" in rows[-1].description
    assert "EMPLOYER_X" in rows[2].description
    assert "1,500." not in rows[-1].description, "figures must not leak into the description"


def test_a_deferred_cents_row_with_no_figures_left_is_clean():
    rows, _ = bank_pdf.parse(DEFERRED_CENTS_TEXT)
    assert rows[1].description == "CREDIT INTEREST", "no stray punctuation from the figures"


def test_day_month_year_text_dates_parse():
    rows, _ = bank_pdf.parse(DEFERRED_CENTS_TEXT)
    assert rows[0].date == date(2026, 11, 30)


# --- routing ---------------------------------------------------------------


def test_a_bank_statement_is_not_taken_by_the_ewallet_parser():
    """It was. A bank statement headed "Account Details and Transaction History"
    matched a fingerprint of "transaction history", went to the e-wallet parser,
    and came back with zero rows AND zero complaints — so the run reconciled
    nothing, found no exceptions and filed a report saying all was well.
    """
    assert not tng.looks_like_tng(DEFERRED_CENTS_TEXT)
    assert bank_pdf.has_deferred_cents(DEFERRED_CENTS_TEXT)


def test_an_ewallet_statement_is_not_taken_by_the_bank_parser():
    """The mirror image: the bank's remaining fingerprint is a Balance column,
    which the e-wallet export also has."""
    assert tng.looks_like_tng(EWALLET_TEXT)
    assert not bank_pdf.has_deferred_cents(EWALLET_TEXT)


def test_the_ewallet_fingerprint_needs_a_marker_and_a_dated_row():
    """Either alone is too weak to route on."""
    assert not tng.looks_like_tng("DuitNow QR mentioned in a covering letter")
    assert not tng.looks_like_tng("01/11/2026 some other statement entirely")


# --- the same layout, across two pages --------------------------------------

#: Every page of the real export carries its OWN footer and its own cents block.
#: Cutting at the first summary heading drops page two's transactions entirely,
#: so this is the shape that has to work.
#:
#: Invented figures, chain consistent oldest first: 68.95 - 10.00 = 58.95,
#: - 9.00 = 49.95, + 0.05 = 50.00, + 1,650.25 = 1,700.25, - 200.00 = 1,500.25.
TWO_PAGE_TEXT = """Account Details and Transaction History
Date Transaction Details Money In Money Out Balance
05 Dec 2026
DUITNOW TO ACCOUNT
900000001
ACCOUNT_OWNER
Fund Transfer
    200.   1,500.
05 Dec 2026
DUITNOW TO ACCOUNT
900000002
EMPLOYER_X SDN. BHD.
SALARY NOV'26
  1,650.     1,700.
30 Nov 2026 CREDIT INTEREST   0.     50.
30 Nov 2026
DUITNOW TO ACCOUNT
900000003
FRIEND_A
Fund transfer
  9.     49.
SA STATEMENT
Protected by PIDM up to RM250,000 for each depositor
Current Balance
  1,500.MYR 25
Available Balance
  1,500.MYR 25
Account Holder
ACCOUNT_OWNER
MYR 00 MYR 25
MYR 25 MYR 25
MYR 05 MYR 00
MYR 00 MYR 95
Account Details and Transaction History
Date Transaction Details Money In Money Out Balance
30 Oct 2026
DUITNOW TO ACCOUNT
900000004
MERCHANT_B
Purchase
   10.      58.
29 Oct 2026 OPENING DEPOSIT   20.     68.
SA STATEMENT
Protected by PIDM up to RM250,000 for each depositor
Current Balance
  1,500.MYR 25
Account Holder
ACCOUNT_OWNER
MYR 00 MYR 95
MYR 00 MYR 95
"""


def test_page_twos_transactions_are_not_dropped():
    """They were. The footer heading that ends the table is reprinted on every
    page, so cutting at the first one threw page two away and the cents counts
    then disagreed, refusing the whole statement."""
    rows, unparsed = bank_pdf.parse(TWO_PAGE_TEXT)
    assert unparsed == []
    assert len(rows) == 6


def test_cents_pair_within_their_own_page():
    """Each page contributes its own ringgit and its own cents, in the same
    order, so positional pairing still lines up across the join."""
    rows, _ = bank_pdf.parse(TWO_PAGE_TEXT)
    assert [r.balance for r in rows] == [
        money("68.95"),
        money("58.95"),
        money("49.95"),
        money("50.00"),
        money("1700.25"),
        money("1500.25"),
    ]


def test_the_chain_reconciles_across_the_page_join():
    """The oldest row has no chain behind it, so its direction comes from the
    marker in its own text — DEPOSIT, here. Every row after it is signed by the
    chain, the page join included."""
    rows, _ = bank_pdf.parse(TWO_PAGE_TEXT)
    assert [r.amount for r in rows] == [
        money("20.00"),
        money("-10.00"),
        money("-9.00"),
        money("0.05"),
        money("1650.25"),
        money("-200.00"),
    ]


def test_every_pages_footer_balances_stay_out_of_the_figures():
    """Two pages means the repeated "Current Balance 1,500.MYR 25" appears
    twice. Counted as transaction figures, either copy shifts every later
    pairing by one and every amount comes out wrong while looking plausible."""
    _, cents = bank_pdf._split_body_and_cents(TWO_PAGE_TEXT)
    assert len(cents) == 12, "8 from page one, 4 from page two"
    assert bank_pdf.has_deferred_cents(TWO_PAGE_TEXT)


def test_a_timestamp_in_the_footer_is_not_the_next_page():
    """The real footer prints "Account Details as at" above a timestamp of its
    own. Read as the start of another page, it puts the cents block into the
    body, and the statement then parses to no rows at all — which is how this
    broke once already."""
    with_timestamp = DEFERRED_CENTS_TEXT.replace(
        "Account Holder\nACCOUNT_OWNER\n",
        "Account Holder\nACCOUNT_OWNER\nAccount Details as at\n05 Dec 2026 11:24:51 pm\n",
    )
    assert "Account Details as at" in with_timestamp, "fixture edit must apply"

    rows, unparsed = bank_pdf.parse(with_timestamp)
    assert unparsed == []
    assert len(rows) == 4
    assert rows[-1].balance == money("1500.25")


# --- e-wallet: two pots in one export --------------------------------------

#: The export prints the spending wallet and the GO+ savings fund as two tables
#: with identical columns, distinguished only by the last column's heading.
#: Invented figures in the documented shape.
TWO_POT_TEXT = """TNG WALLET TRANSACTION
Date Status Transaction Type Reference Description Details Amount (RM) Wallet Balance
06/11/2026 Success Reload 202611061111111111
Quick Reload Payment (via GO+
Balance)
202611069999999999 RM5.30 RM5.30
06/11/2026 Success DuitNow QR 202611062222222222
KEDAI MAKAN SDN BHD 202611068888888888 RM5.30 RM0.00
Date Status Transaction Type Reference Description Details Amount (RM) GO+ Balance
06/11/2026 Success GO+ Daily Earnings MMF202611063333333333
Daily Interest 202611067777777777 RM0.0591 RM644.94
07/11/2026 Success GO+ Daily Earnings MMF202611074444444444
Daily Interest 202611076666666666 RM0.0545 RM621.10
"""


def test_the_savings_pot_gets_its_own_source():
    """Both tables use d/m/yyyy rows and the same columns. Only the heading says
    which pot a row belongs to, so without reading it the two balance columns
    are chained as one."""
    rows, unparsed = tng.parse(TWO_POT_TEXT)
    assert unparsed == []
    assert [r.source for r in rows] == [
        "EWALLET",
        "EWALLET",
        "EWALLET_GOPLUS",
        "EWALLET_GOPLUS",
    ]


def test_the_wallet_keeps_its_balance_and_the_savings_pot_does_not():
    rows, _ = tng.parse(TWO_POT_TEXT)
    assert rows[0].balance == money("5.30")
    assert rows[1].balance == money("0.00")
    # Unknown on purpose: the pot's balance moves for rows printed in the wallet
    # table, so its own rows can never add up.
    assert rows[2].balance is None
    assert rows[3].balance is None


def test_two_pots_in_one_export_raise_no_balance_exception():
    """The regression this guards: RM644.94 of savings appearing out of nowhere
    in the middle of a wallet whose balance was RM0.00."""
    from reconbot import reconcile

    rows, _ = tng.parse(TWO_POT_TEXT)
    assert reconcile.find_balance_mismatch(rows) == []


def test_interest_printed_to_four_decimals_stays_out_of_the_description():
    rows, _ = tng.parse(TWO_POT_TEXT)
    assert rows[2].amount == money("0.06"), "RM0.0591 read as RM0.05 loses the rest"
    # Reading only two decimals left the `91` behind as text, where it became
    # part of the merchant name. The reference digits that remain are a separate,
    # older matter: `categorise.for_model` strips long digit runs before the
    # description is ever sent to the model.
    assert rows[2].description.startswith("Daily Interest")
    assert "91" not in rows[2].description.replace("202611067777777777", "")


# --- e-wallet: a reference the renderer wrapped --------------------------------

#: The renderer breaks a long id across lines wherever the column runs out, with
#: no hyphen and no marker. Its opening portion is a date and a terminal number,
#: so EVERY transaction on one day begins the same way and the two ids below are
#: identical for their first 28 characters. Read only as far as the first line
#: break, a reference identifies the day rather than the transaction.
#: Invented figures in the shape of a real export.
WRAPPED_REFERENCE_TEXT = """TNG WALLET TRANSACTION
Date Status Transaction Type Reference Description Details Amount (RM) Wallet Balance
06/11/2026 Success Transfer to Wallet 20261106111
21700010100
17104037853
2405
KEDAI MAKAN SDN BHD 2026110610110000010000TNGOW3
MY171040360932334
RM15.00 RM15.00
06/11/2026 Success DuitNow QR 20261106112
21700010100
17104037853
9119
99 SPEEDMART 2841 2026110610110000010000TNGOW3
MY171040360999888
RM5.00 RM10.00
"""


def test_a_wrapped_reference_is_read_whole():
    """The columns run Reference then Details, so the FIRST long id on a row is
    the reference. It wraps across four lines here; read only as far as the
    first break it would be `20261106111`, eleven characters of date."""
    rows, unparsed = tng.parse(WRAPPED_REFERENCE_TEXT)
    assert unparsed == []
    assert rows[0].reference == "2026110611121700010100171040378532405"
    assert rows[1].reference == "2026110611221700010100171040378539119"


def test_two_transactions_on_one_day_do_not_share_a_reference():
    """The reference is what `ingest._row_id` identifies a row by. Two rows
    sharing one are the same row as far as de-duplication is concerned, so the
    second is dropped from every total when a later export repeats it."""
    rows, _ = tng.parse(WRAPPED_REFERENCE_TEXT)
    assert rows[0].reference != rows[1].reference


# --- bank: a gap in the chain -------------------------------------------------

#: A row the parser cannot read sits between two it can. Invented figures.
#: The middle row carries a date and no money at all, which is how a row that
#: rendered badly arrives.
CHAIN_GAP_TEXT = """Account Details and Transaction History
Date Transaction Details Money In Money Out Balance
01/11/2026 PURCHASE SHOP A 10.00 100.00
02/11/2026 ROW THAT CARRIES NO FIGURES AT ALL
03/11/2026 PURCHASE SHOP C 5.00 94.50
"""


def test_an_unreadable_row_does_not_bridge_the_balance_chain():
    """The amount of a row is rebuilt as `this balance - the previous balance`.
    Carrying the previous balance across a row that could not be read makes that
    subtraction span TWO transactions, so the next row's amount silently becomes
    the sum of both. Here the chain would say RM5.50 where the statement says
    RM5.00, and the half-ringgit gap is small enough to be accepted as a cents
    repair rather than reported.
    """
    rows, unparsed = bank_pdf.parse(CHAIN_GAP_TEXT)
    assert len(unparsed) == 1, "the figure-less row must still be reported"
    last = rows[-1]
    assert last.amount == money("-5.00"), "the statement's own figure, not the chain's"
    assert "cents repaired" not in last.note


CASHBACK_TEXT = """Date Status Transaction Type Reference Details Amount (RM) Wallet Balance
14/12/2026 Success DuitNow QR R0000000001
SHOP_D GROCER RM35.60 RM0.05
14/12/2026 Success Cashback R0000000002
In-store Cashback Voucher RM0.10 RM0.15
"""


def test_a_cashback_is_money_arriving(tmp_path):
    """TNG prints no sign on any row, so the type decides.

    A cashback credits the wallet. Signed as a spend it both understates the
    balance and breaks the chain: RM0.05 + RM0.10 is the printed RM0.15, while
    RM0.05 - RM0.10 is less than nothing. Found on a real statement.
    """
    rows, unparsed = tng.parse(CASHBACK_TEXT)

    assert unparsed == []
    cashback = next(r for r in rows if r.txn_type == "Cashback")
    assert cashback.amount == Decimal("0.10")
    assert cashback.balance == Decimal("0.15")
    assert reconcile.find_balance_mismatch(rows) == []


#: Later pages print their cents block straight into the table, with no summary
#: heading above it, and the last row of a page can carry its cents glued onto
#: its own line. The blank Money In / Money Out cell survives as \xa0.
HEADLESS_CENTS_TEXT = """Account Details and Transaction History
Date Transaction Details Money In Money Out Balance
10 Dec 2026
DUITNOW TO ACCOUNT
900000011
FRIEND_B
Fund transfer
  49.\xa0   150.
MYR 75 MYR 00
09 Dec 2026
DUITNOW TO ACCOUNT
900000012
SHOP_C
Payment
\xa0   20.   100.
MYR 25 MYR 25
08 Dec 2026
DUITNOW TO ACCOUNT
900000013
EMPLOYER_X SDN. BHD.
SALARY NOV'26
  120.\xa0   120.MYR 50 MYR 50
"""


def test_cents_are_found_without_a_footer_heading_above_them():
    """The cents block is the marker, not the heading that usually precedes it.

    A real three-month statement printed its later blocks inside the table. The
    footer state machine saw only the first one: 14 of the 90 cents values were
    collected, the count no longer matched the ringgit figures, pairing was
    refused, and a 45-row statement parsed to nothing at all.
    """
    rows, unparsed = bank_pdf.parse(HEADLESS_CENTS_TEXT)

    assert unparsed == []
    assert [r.amount for r in rows] == [
        Decimal("120.50"),
        Decimal("-20.25"),
        Decimal("49.75"),
    ]
    assert [r.balance for r in rows] == [
        Decimal("120.50"),
        Decimal("100.25"),
        Decimal("150.00"),
    ]
    assert reconcile.find_balance_mismatch(rows) == []


ONE_ROW_TEXT = """Account Details and Transaction History
Date Transaction Details Money In Money Out Balance
30 Nov 2026
DUITNOW TO ACCOUNT
900000021
FRIEND_A
Fund transfer
  8.\xa0   29.
MYR 00 MYR 00
"""


def test_the_opening_row_takes_its_sign_from_the_blank_column():
    """With no chain yet, the empty Money Out cell is the only evidence.

    Assuming money out got this row backwards on a real statement. Worse, the
    amount is part of a row's identity, so the same transaction read from a
    second, overlapping statement did not match itself: both copies survived
    de-duplication and the pair was reported as a balance mismatch.
    """
    rows, unparsed = bank_pdf.parse(ONE_ROW_TEXT)

    assert unparsed == []
    assert [r.amount for r in rows] == [Decimal("8.00")]
