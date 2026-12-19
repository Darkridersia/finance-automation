"""Write exceptions.csv, open_claims.csv and report.html.

HTML is built with str.join and html.escape rather than a template engine: the
page is small, and a reviewer should be able to read the whole output path
without learning a library.
"""

import csv
from datetime import datetime
from decimal import Decimal, InvalidOperation
from html import escape
from pathlib import Path

from .models import Exception_, NOT_OWN_SPEND, Txn

STYLE = """
body{font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;margin:0;
padding:2rem;max-width:60rem;color:#1a1a1a;background:#fff}
h1{font-size:1.5rem;margin:0 0 .25rem}
.sub{color:#666;margin:0 0 2rem}
.cards{display:flex;gap:1rem;flex-wrap:wrap;margin-bottom:2rem}
.card{border:1px solid #e3e3e3;border-radius:8px;padding:1rem 1.25rem;min-width:9rem}
.card b{display:block;font-size:1.6rem;line-height:1.2}
.card span{color:#666;font-size:.8rem;text-transform:uppercase;letter-spacing:.04em}
table{border-collapse:collapse;width:100%;margin-bottom:2rem;font-size:.9rem}
th,td{text-align:left;padding:.5rem .6rem;border-bottom:1px solid #eee;
vertical-align:top}
th{background:#fafafa;font-weight:600;white-space:nowrap}
td.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.HIGH{color:#b00020;font-weight:600}
.MEDIUM{color:#9a6700;font-weight:600}
.LOW{color:#666}
h2{font-size:1.1rem;margin:2rem 0 .75rem}
.note{background:#fff8e1;border-left:3px solid #f0ad4e;padding:.75rem 1rem;
margin-bottom:2rem;font-size:.9rem}
footer{color:#888;font-size:.8rem;border-top:1px solid #eee;padding-top:1rem}
@media print{body{padding:0}}
"""


#: Characters that make Excel and Google Sheets treat a cell as a formula
#: rather than as text.
_FORMULA_LEAD = ("=", "+", "-", "@")


def _cell(value) -> str:
    """A CSV cell that a spreadsheet will show rather than execute.

    A transfer description is typed by whoever sent the money, so a sender can
    put `=HYPERLINK(...)` into a statement and have it run when this file is
    opened. A leading apostrophe is how a spreadsheet is told the rest is text;
    it is not shown in the cell.

    A value that is simply a number is left alone. Negative amounts start with
    `-`, and quoting those would turn the amount column into text, which a
    spreadsheet will not sum or sort — a cure worse than the disease. `-1+1` is
    not a number, so it is still quoted.
    """
    text = "" if value is None else str(value)
    if text[:1] not in _FORMULA_LEAD:
        return text
    try:
        Decimal(text)
    except InvalidOperation:
        return f"'{text}"
    return text


def _rows(cells: list[list[str]], headers: list[str]) -> str:
    """A table. Headers are plain text; CELLS ARRIVE AS ESCAPED `<td>` HTML.

    Every caller below builds them with `escape()`. Said out loud because
    nothing enforces it, and a cell added without it would put a statement
    description into the page as live markup.
    """
    head = "".join(f"<th>{escape(h)}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(c for c in row) + "</tr>" for row in cells
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def write_exceptions_csv(exceptions: list[Exception_], path: Path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["kind", "severity", "date", "description", "amount", "detail"])
        for exc in exceptions:
            txn = exc.statement_txn or exc.ledger_txn
            writer.writerow(
                [
                    _cell(exc.kind),
                    _cell(exc.severity),
                    _cell(txn.date if txn else ""),
                    _cell(txn.description if txn else ""),
                    _cell(txn.amount if txn else ""),
                    _cell(exc.detail),
                ]
            )


def write_claims_csv(claims: list[tuple[Txn, Txn | None]], path: Path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["date", "description", "amount", "status", "possible_repayment", "note"]
        )
        for claim, maybe in claims:
            writer.writerow(
                [
                    _cell(claim.date),
                    _cell(claim.description),
                    _cell(abs(claim.amount)),
                    _cell(claim.claim_status or "open"),
                    _cell(f"{maybe.date} {maybe.description}" if maybe else ""),
                    _cell(claim.note),
                ]
            )


def _spend_by_category(txns: list[Txn]) -> list[tuple[str, Decimal]]:
    totals: dict[str, Decimal] = {}
    for txn in txns:
        if txn.amount < 0:
            totals[txn.category or "UNCLASSIFIED"] = (
                totals.get(txn.category or "UNCLASSIFIED", Decimal("0.00"))
                + abs(txn.amount)
            )
    return sorted(totals.items(), key=lambda kv: kv[1], reverse=True)


def _unparsed_warning(count: int) -> str:
    """Say it in the report, not only in the log.

    An unparsed row is a transaction missing from every figure above it. Leaving
    that in console output means the weekly reader never sees it, and the report
    quietly understates the month.
    """
    if not count:
        return ""
    return (
        f'<p class="HIGH"><strong>{count} rows or files could not be read and are '
        f"not included in any total above.</strong> The figures on this page are "
        f"incomplete until those rows are read.</p>"
    )


def write_html(
    path: Path,
    statement: list[Txn],
    exceptions: list[Exception_],
    claims: list[tuple[Txn, Txn | None]],
    provenance: dict[str, int],
    internal_count: int,
    duplicate_count: int,
    usage: dict,
    ai_summary: str = "",
    has_ledger: bool = True,
    unparsed_count: int = 0,
    real_data: bool = False,
) -> None:
    own_spend = sum((abs(t.amount) for t in statement if t.is_spend), Decimal("0.00"))
    not_spend = sum(
        (abs(t.amount) for t in statement if t.amount < 0 and t.category in NOT_OWN_SPEND),
        Decimal("0.00"),
    )
    high = sum(1 for e in exceptions if e.severity == "HIGH")
    dates = [t.date for t in statement]
    period = f"{min(dates)} to {max(dates)}" if dates else "no rows"

    cards = [
        ("Exceptions", str(len(exceptions))),
        ("High severity", str(high)),
        ("Own spend", f"RM{own_spend}"),
        ("Not own spend", f"RM{not_spend}"),
        ("Open claims", str(len(claims))),
    ]
    cards_html = "".join(
        f'<div class="card"><b>{escape(v)}</b><span>{escape(k)}</span></div>'
        for k, v in cards
    )

    exc_rows = [
        [
            f"<td>{escape(e.kind)}</td>",
            f'<td class="{e.severity}">{e.severity}</td>',
            f"<td>{escape(e.detail)}</td>",
        ]
        for e in exceptions
    ]

    cat_rows = [
        [f"<td>{escape(name)}</td>", f'<td class="num">RM{total}</td>']
        for name, total in _spend_by_category(statement)
    ]

    prov_rows = [
        [f"<td>{escape(source)}</td>", f'<td class="num">{count}</td>']
        for source, count in sorted(provenance.items())
    ]

    claim_rows = [
        [
            f"<td>{claim.date}</td>",
            f"<td>{escape(claim.description)}</td>",
            f'<td class="num">RM{abs(claim.amount)}</td>',
            f"<td>{escape(f'{maybe.date} {maybe.description}') if maybe else '—'}</td>",
        ]
        for claim, maybe in claims
    ]

    ledger_note = (
        ""
        if has_ledger
        else '<div class="note">No ledger supplied. The three checks that compare '
        "a statement against a hand-kept record were skipped; only the "
        "statement-only checks ran.</div>"
    )

    summary_block = (
        f'<div class="note"><b>AI-generated, verify before acting.</b><br>'
        f"{escape(ai_summary)}</div>"
        if ai_summary
        else ""
    )

    cost_line = (
        f"Model {escape(usage.get('model', ''))} · "
        f"{usage.get('input_tokens', 0)} in / {usage.get('output_tokens', 0)} out tokens"
        if usage
        else "AI step skipped (no API key)"
    )

    claims_section = (
        "<h2>Open claims</h2>"
        "<p>A claim stays open until a human confirms repayment. A matching inflow "
        "is a suggestion, never an automatic closure.</p>"
        + _rows(claim_rows, ["Date", "What", "Amount", "Possible repayment"])
        if claim_rows
        else ""
    )

    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Reconciliation report</title><style>{STYLE}</style></head><body>
<h1>Reconciliation report</h1>
<p class="sub">{"Period" if real_data else "Sample period"} {escape(period)} ·
generated {datetime.now():%Y-%m-%d %H:%M}</p>
{ledger_note}{summary_block}
<div class="cards">{cards_html}</div>

<h2>Exceptions</h2>
{_rows(exc_rows, ["Kind", "Severity", "Detail"]) if exc_rows else "<p>None found.</p>"}

{claims_section}

<h2>Spend by category</h2>
{_rows(cat_rows, ["Category", "Total"])}

<h2>How each row was categorised</h2>
{_rows(prov_rows, ["Source", "Rows"])}
<p>Rules run first and are free. The model is asked only about merchants no rule
matched, and its answer is checked against a fixed list; anything else becomes
UNCLASSIFIED rather than a guess.</p>

<h2>Filtered before reconciling</h2>
<p>{internal_count} internal rows (reloads, cash in/out, interest) and
{duplicate_count} rows repeated across overlapping exports. Without this every
total is wrong and the exception list fills with phantoms.</p>
{_unparsed_warning(unparsed_count)}

<footer>{cost_line}<br>
{"Real statement data." if real_data else
 "Fake data. No real statements, balances or account numbers."}</footer>
</body></html>
"""
    path.write_text(html, encoding="utf-8")
