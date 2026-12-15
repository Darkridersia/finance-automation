"""One test per exception kind, plus the two cases most likely to break quietly.

The tests gate the scheduled run, so a broken matcher fails the build instead of
publishing a wrong report.
"""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from reconbot import reconcile
from reconbot.ingest import load_statements, read_ledger
from reconbot.models import Txn, money

SAMPLE = Path(__file__).parent.parent / "data" / "sample"


def txn(day, description, amount, source="EWALLET", balance=None, seq=0, **kw):
    return Txn(
        date=date(2026, 11, day),
        description=description,
        amount=money(amount),
        source=source,
        balance=money(balance) if balance is not None else None,
        seq=seq,
        **kw,
    )


# --- money -----------------------------------------------------------------


def test_money_is_decimal_not_float():
    """The whole point of Decimal: this is False for floats."""
    assert money("0.10") + money("0.20") == money("0.30")


@pytest.mark.parametrize(
    "raw,expected",
    [("1,234.50", "1234.50"), ("RM43.20", "43.20"), ("(12.00)", "-12.00"), ("", "0.00")],
)
def test_money_parses_statement_formats(raw, expected):
    assert money(raw) == Decimal(expected)


# --- one test per exception kind -------------------------------------------


def test_duplicate():
    rows = [
        txn(24, "HVK VEGETARIAN", "-58.33", seq=0),
        txn(24, "HVK VEGETARIAN", "-58.33", seq=1),
    ]
    found = reconcile.find_duplicates(rows)
    assert [e.kind for e in found] == ["DUPLICATE"]
    assert found[0].severity == "HIGH"


def test_amount_mismatch():
    statement = [txn(30, "STINKY TOFU SS15", "-11.00")]
    ledger = [txn(30, "Stinky tofu supper", "-12.00", source="LEDGER")]
    found = reconcile.reconcile(statement, ledger)
    assert [e.kind for e in found] == ["AMOUNT_MISMATCH"]
    assert found[0].severity == "HIGH"


def test_unrecorded_is_high_above_the_threshold():
    statement = [txn(10, "SHOPEE MY", "-620.00")]
    found = reconcile.reconcile(statement, [])
    assert [e.kind for e in found] == ["UNRECORDED"]
    assert found[0].severity == "HIGH"


def test_unrecorded_is_medium_below_the_threshold():
    found = reconcile.reconcile([txn(10, "KK MART", "-9.90")], [])
    assert found[0].severity == "MEDIUM"


def test_missing_from_statement():
    ledger = [txn(18, "Cash lunch with team", "-32.00", source="LEDGER")]
    found = reconcile.reconcile([], ledger)
    assert [e.kind for e in found] == ["MISSING_FROM_STATEMENT"]


def test_balance_mismatch():
    rows = [
        txn(15, "Transfer in", "600.00", balance="727.53", seq=0),
        txn(16, "ORIENTAL KOPI SL", "-26.40", balance="721.13", seq=1),  # should be 701.13
    ]
    found = reconcile.find_balance_mismatch(rows)
    assert [e.kind for e in found] == ["BALANCE_MISMATCH"]


def test_reload_unmatched():
    internal = []  # nothing arrived in the wallet
    statement = [txn(23, "DUITNOW TRF TO EWALLET", "-180.00", source="BANK")]
    found = reconcile.find_unmatched_reloads(internal, statement)
    assert [e.kind for e in found] == ["RELOAD_UNMATCHED"]


def test_reload_that_arrived_is_not_an_exception():
    internal = [txn(23, "Reload from bank", "180.00", source="EWALLET")]
    statement = [txn(23, "DUITNOW TRF TO EWALLET", "-180.00", source="BANK")]
    assert reconcile.find_unmatched_reloads(internal, statement) == []


# --- the two quiet failures ------------------------------------------------


def test_balance_mismatch_reports_only_the_first_break():
    """One wrong balance breaks the chain twice. Reporting both would double-count
    a single problem and bury the real one."""
    rows = [
        txn(1, "a", "-10.00", balance="90.00", seq=0),
        txn(2, "b", "-10.00", balance="100.00", seq=1),  # wrong
        txn(3, "c", "-10.00", balance="70.00", seq=2),  # correct from the real chain
    ]
    assert len(reconcile.find_balance_mismatch(rows)) == 1


def test_cross_file_dedupe_does_not_eat_a_genuine_duplicate(tmp_path):
    """De-duplication drops repeats BETWEEN exports. A real double charge is the
    same row twice WITHIN one export, and must survive ingest — otherwise the
    DUPLICATE check has nothing to find and the run looks clean while being wrong.
    """
    header = "Date,Status,Transaction Type,Reference,Description,Details,Amount,Balance\n"
    row = "24/11/2026,Successful,DuitNow QR,{ref},HVK VEGETARIAN,Split,-58.33,100.00\n"

    one = tmp_path / "a_statement.csv"
    one.write_text(header + row.format(ref="R1") + row.format(ref="R2"), encoding="utf-8")

    kept, _, dupes = load_statements([one])
    assert len(kept) == 2, "a genuine double charge must survive ingest"
    assert dupes == []
    assert len(reconcile.find_duplicates(kept)) == 1


def test_overlapping_exports_are_deduplicated(tmp_path):
    header = "Date,Status,Transaction Type,Reference,Description,Details,Amount,Balance\n"
    row = "24/11/2026,Successful,DuitNow QR,R1,HVK VEGETARIAN,Split,-58.33,100.00\n"

    first = tmp_path / "a_statement.csv"
    second = tmp_path / "b_statement.csv"
    first.write_text(header + row, encoding="utf-8")
    second.write_text(header + row, encoding="utf-8")

    kept, _, dupes = load_statements([first, second])
    assert len(kept) == 1
    assert len(dupes) == 1


# --- claims ----------------------------------------------------------------


def test_a_claim_is_never_closed_automatically():
    """A matching inflow is a suggestion. Only a human closes a claim."""
    ledger = [txn(11, "Lent FRIEND_A", "-25.00", source="LEDGER", category="CLAIM")]
    statement = [txn(20, "FRIEND_A", "25.00")]
    claims = reconcile.open_claims(ledger, statement)

    assert len(claims) == 1
    claim, suggestion = claims[0]
    assert suggestion is not None, "the repayment should be suggested"
    assert claim.claim_status != "settled", "but the claim must stay open"


# --- ingest filters --------------------------------------------------------


def test_internal_rows_are_filtered_out_of_spending():
    kept, internal, _ = load_statements([SAMPLE / "ewallet_statement.csv"])
    types = {t.txn_type for t in internal}
    assert types, "the sample must contain internal rows for the filter to show"
    assert not any("Reload" in t.txn_type for t in kept)


def test_sample_data_produces_every_exception_kind():
    """End to end over the committed sample, with no API key. This is the claim
    the README makes, so it is asserted rather than trusted."""
    statements = sorted(SAMPLE.glob("*_statement.csv"))
    kept, internal, _ = load_statements(statements)
    ledger = read_ledger(SAMPLE / "ledger.csv")

    found = (
        reconcile.find_duplicates(kept)
        + reconcile.find_balance_mismatch(kept + internal)
        + reconcile.find_unmatched_reloads(internal, kept)
        + reconcile.reconcile(kept, ledger)
    )

    assert {e.kind for e in found} == {
        "UNRECORDED",
        "MISSING_FROM_STATEMENT",
        "AMOUNT_MISMATCH",
        "DUPLICATE",
        "RELOAD_UNMATCHED",
        "BALANCE_MISMATCH",
    }


def test_matched_statement_rows_inherit_the_ledger_category():
    """The ledger knows the counterparty; a merchant name cannot. Without this
    inheritance every 'not my spending' total reads zero."""
    statement = [txn(6, "CELCOMDIGI PREPAID", "-48.00", category="BILLS", category_by="rule")]
    ledger = [
        txn(6, "CelcomDigi PARENT_1 line", "-48.00", source="LEDGER",
            category="PASS_THROUGH", category_by="manual")
    ]
    assert reconcile.reconcile(statement, ledger) == []
    assert statement[0].category == "PASS_THROUGH"
    assert statement[0].is_spend is False, "a pass-through is not the holder's spend"


def test_fuzzy_merchant_matching():
    assert reconcile.same_merchant("GRAB* RIDE MY", "Grab ride to office")
    assert reconcile.same_merchant("SHOP_C BARBER", "Barber")
    assert not reconcile.same_merchant("SHOPEE MY", "Shell Select petrol")


# --- own transfers ---------------------------------------------------------


def test_an_outbound_transfer_to_yourself_is_not_spending():
    """The direction that was missed. Money sent to your own account is not
    spend, and counting it overstates what you spent — here RM108 against a
    true RM8."""
    from reconbot import categorise

    rows = [
        txn(5, "DUITNOW TO ACCOUNT 900000001 ACCOUNT_OWNER Fund Transfer", "-100.00"),
        txn(5, "SHOP_C BARBER", "-8.00"),
    ]
    categorise.detect_own_transfers(rows, "ACCOUNT_OWNER")

    assert rows[0].category == "OWN_TRANSFER"
    assert rows[0].is_spend is False
    assert sum(r.amount for r in rows if r.is_spend) == money("-8.00")


def test_an_inbound_transfer_from_yourself_is_not_income():
    from reconbot import categorise

    rows = [txn(5, "DUITNOW FROM ACCOUNT ACCOUNT_OWNER", "600.00")]
    categorise.detect_own_transfers(rows, "ACCOUNT_OWNER")
    assert rows[0].category == "OWN_TRANSFER"


def test_a_hand_typed_category_beats_the_name_match():
    """The ledger was written by someone who knew which account it went to."""
    from reconbot import categorise

    rows = [
        txn(5, "ACCOUNT_OWNER rent share", "-900.00", category="BILLS", category_by="manual")
    ]
    categorise.detect_own_transfers(rows, "ACCOUNT_OWNER")
    assert rows[0].category == "BILLS"


def test_a_figure_that_cannot_be_read_says_which_one():
    """It still stops the run — a money figure nobody can read must not be
    guessed at or silently zeroed. It just names the value instead of raising
    InvalidOperation from inside Decimal with no sign of the offending row."""
    with pytest.raises(ValueError, match="not an amount"):
        money("1.2.3")


# --- what leaves the machine -----------------------------------------------


def test_the_model_never_sees_an_account_number():
    """The README promises merchant names only. The bank parser deliberately
    keeps the counterparty account number in the description, so the strip has
    to happen at the point of departure."""
    from reconbot import categorise

    assert categorise.for_model("DUITNOW 900000001 KOPITIAM") == "DUITNOW KOPITIAM"
    assert categorise.for_model("7-ELEVEN") == "7-ELEVEN", "short digits are part of names"


def test_a_transfer_is_settled_before_the_model_is_asked():
    """A transfer row carries the counterparty's NAME, which the model is
    promised it will never see. OPAQUE settles those rows first, so the promise
    holds by construction rather than by filtering afterwards."""
    from reconbot import categorise

    rows = [txn(5, "DUITNOW TO ACCOUNT 900000001 FRIEND_A SALARY NOV'26", "600.00")]
    categorise.apply_rules(rows)

    assert rows[0].category == "UNCLASSIFIED"
    assert rows[0].category_by == "none"
    pending = [t for t in rows if not t.category]
    assert pending == [], "a settled row is never put in the model's batch"


def test_unreadable_json_from_the_model_does_not_kill_the_run(monkeypatch):
    """This parse sat outside the try that exists so the run survives any API
    failure. A truncated reply killed it after the statements had been read, so
    no report was written at all."""
    import sys
    import types

    from reconbot import categorise

    class _Response:
        content = [types.SimpleNamespace(text="{ not json at all")]
        usage = types.SimpleNamespace(input_tokens=1, output_tokens=1)

    fake = types.ModuleType("anthropic")
    fake.Anthropic = lambda: types.SimpleNamespace(
        messages=types.SimpleNamespace(create=lambda **kw: _Response())
    )
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-a-real-one")

    rows = [txn(5, "SOME NEW CAFE", "-12.00")]
    labelled, _ = categorise.categorise_with_ai(rows)

    assert labelled == 0
    assert rows[0].category == "UNCLASSIFIED"
    assert rows[0].category_by == "none"


# --- own transfers, name matching ------------------------------------------


def test_a_short_holder_name_does_not_match_inside_a_longer_word():
    """NG is among the commonest surnames in Malaysia. As a plain substring it
    sits inside NGON KEE RESTAURANT, and that row would leave the spending
    total with nothing said — the direction of error nobody queries."""
    from reconbot import categorise

    rows = [
        txn(5, "NGON KEE RESTAURANT", "-45.00"),
        txn(5, "DUITNOW TO ACCOUNT 900000001 NG Fund Transfer", "-300.00"),
    ]
    categorise.detect_own_transfers(rows, "NG")

    assert rows[0].category != "OWN_TRANSFER"
    assert rows[0].is_spend is True
    assert rows[1].category == "OWN_TRANSFER"
    assert sum(r.amount for r in rows if r.is_spend) == money("-45.00")


def test_a_keyword_rule_beats_the_name_match():
    """A rule matched a real merchant, and a merchant is not an account of
    yours."""
    from reconbot import categorise

    rows = [txn(5, "SHELL SIA KIANG", "-80.00")]
    categorise.apply_rules(rows)
    categorise.detect_own_transfers(rows, "SIA")

    assert rows[0].category == "TRANSPORT"
    assert rows[0].is_spend is True


def test_a_double_charge_in_a_later_export_survives(tmp_path):
    """The case the cross-file filter gets wrong.

    A bank statement carries no reference, so a genuine double charge is two
    rows with the same identity. An earlier export caught only the first charge;
    the later export covers the same day and holds both. Dropping every id the
    earlier file already held deletes BOTH copies from the later one, so the
    charge leaves the totals and DUPLICATE has nothing left to find.
    """
    header = "Date,Description,Debit,Credit,Balance\n"
    charge = "24/11/2026,HVK VEGETARIAN,58.33,,100.00\n"

    earlier = tmp_path / "a_bank.csv"
    earlier.write_text(header + charge, encoding="utf-8")

    later = tmp_path / "b_bank.csv"
    later.write_text(header + charge + charge, encoding="utf-8")

    kept, _, dropped = load_statements([earlier, later])

    assert len(kept) == 2, "one copy of the charge, twice, must reach the checks"
    assert len(dropped) == 1, "only the overlapping copy is a cross-file repeat"
    assert len(reconcile.find_duplicates(kept)) == 1


def test_two_exports_of_one_day_chain_in_the_right_order(tmp_path):
    """`seq` orders rows that share a date, because nothing else can.

    Numbered from zero in every file, two exports covering the same day
    interleave as 0,0,1,1 and the balance chain compares rows that never
    followed each other — a HIGH exception on correct data.
    """
    header = "Date,Description,Debit,Credit,Balance\n"
    earlier = tmp_path / "a_bank.csv"
    earlier.write_text(
        header
        + "24/11/2026,SHOP A,10.00,,90.00\n"
        + "24/11/2026,SHOP B,10.00,,80.00\n",
        encoding="utf-8",
    )
    later = tmp_path / "b_bank.csv"
    later.write_text(
        header
        + "24/11/2026,SHOP C,10.00,,70.00\n"
        + "24/11/2026,SHOP D,10.00,,60.00\n",
        encoding="utf-8",
    )

    kept, _, _ = load_statements([earlier, later])

    assert [t.seq for t in kept] == [0, 1, 2, 3]
    assert reconcile.find_balance_mismatch(kept) == []


def test_a_keyword_does_not_match_inside_a_longer_word():
    from reconbot import categorise

    """`LDP` is a highway. `WORLDPAY` is a payment processor that contains those
    three letters, and a plain substring test files it under TRANSPORT."""
    rows = [txn(1, "WORLDPAY SUBSCRIPTION", "-30.00")]
    categorise.apply_rules(rows)
    assert rows[0].category != "TRANSPORT"


def test_a_keyword_still_matches_a_longer_form_of_itself():
    from reconbot import categorise

    """The boundary is required at the START of the keyword only. `WATSON` must
    still reach `WATSONS` and `PHARMA` must still reach `PHARMACY`, which is
    what those entries were written for."""
    rows = [
        txn(1, "WATSONS MIDVALLEY", "-18.00"),
        txn(2, "GUARDIAN PHARMACY KL", "-25.00"),
    ]
    categorise.apply_rules(rows)
    assert [r.category for r in rows] == ["PERSONAL", "PERSONAL"]


def test_an_internal_row_in_two_exports_is_also_de_duplicated(tmp_path):
    """Internal rows are filtered from spending, not from the balance chain.

    They are classified BEFORE being counted, so an overlapping export used to
    contribute a second copy of every reload and cash-out. The chain then met
    the same top-up twice and reported a HIGH mismatch on correct statements —
    found by reconciling two real exports that overlapped by three weeks.
    """
    header = "Date,Status,Transaction Type,Reference,Description,Details,Amount,Balance\n"
    spend = "21/11/2026,Successful,DuitNow QR,R1,99 SPEEDMART,Groceries,-1.20,3.30\n"
    reload_row = "22/11/2026,Successful,Reload,R2,Reload from bank,Top up,16.80,20.10\n"
    after = "22/11/2026,Successful,DuitNow QR,R3,CHAGEE,Drink,-16.80,3.30\n"

    earlier = tmp_path / "a_wallet.csv"
    earlier.write_text(header + spend + reload_row + after, encoding="utf-8")
    later = tmp_path / "b_wallet.csv"
    later.write_text(header + reload_row + after, encoding="utf-8")

    kept, internal, dropped = load_statements([earlier, later])

    assert len(internal) == 1, "the reload is one transaction, printed in two files"
    assert len(dropped) == 2, "the later export repeats the reload and the spend after it"
    assert reconcile.find_balance_mismatch(kept + internal) == []
