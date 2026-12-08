"""Command line entry point.

    python -m reconbot.cli --statements data/sample/*.csv --ledger data/sample/ledger.csv

Every optional piece degrades rather than failing: no ledger, no API key and no
Drive credentials all still produce a report and exit 0.
"""

import argparse
import sys
from pathlib import Path

from . import categorise, reconcile, report, upload
from .ingest import load_statements, read_ledger
from .models import Txn


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reconbot",
        description="Reconcile statements against a ledger and report exceptions.",
    )
    parser.add_argument(
        "--statements",
        nargs="+",
        type=Path,
        default=sorted(Path("data/sample").glob("*_statement.csv")),
        help="statement CSVs (default: the sample data)",
    )
    parser.add_argument(
        "--ledger",
        type=Path,
        default=Path("data/sample/ledger.csv"),
        help="hand-kept ledger CSV",
    )
    parser.add_argument(
        "--no-ledger",
        action="store_true",
        help="statement-only mode: skip the three checks that need a ledger",
    )
    parser.add_argument("--out", type=Path, default=Path("output"))
    parser.add_argument(
        "--holder",
        default="",
        help="account holder name for OWN_TRANSFER (default: $ACCOUNT_HOLDER_NAME)",
    )
    return parser


def run(args) -> int:
    import os

    statement, internal, cross_file_dupes = load_statements(args.statements)
    print(f"  {len(statement)} statement rows")
    print(f"  {len(internal)} internal rows filtered (reloads, cash in/out, interest)")
    print(f"  {len(cross_file_dupes)} rows repeated across exports, dropped")

    ledger: list[Txn] = []
    has_ledger = not args.no_ledger and args.ledger and args.ledger.exists()
    if has_ledger:
        ledger = read_ledger(args.ledger)
        print(f"  {len(ledger)} ledger rows")
    else:
        print("  no ledger: statement-only checks")

    everything = statement + ledger
    categorise.apply_rules(everything)
    categorise.detect_own_transfers(
        everything, args.holder or os.environ.get("ACCOUNT_HOLDER_NAME", "")
    )
    labelled, usage = categorise.categorise_with_ai(everything)
    print(f"  {labelled} merchants categorised by model" if labelled else "  model step skipped")

    exceptions = reconcile.find_duplicates(statement)
    exceptions += reconcile.find_balance_mismatch(statement + internal)
    exceptions += reconcile.find_unmatched_reloads(internal, statement)
    if has_ledger:
        exceptions += reconcile.reconcile(statement, ledger)
    exceptions = reconcile.sort_by_severity(exceptions)

    claims = reconcile.open_claims(ledger, statement) if has_ledger else []

    args.out.mkdir(parents=True, exist_ok=True)
    exceptions_csv = args.out / "exceptions.csv"
    claims_csv = args.out / "open_claims.csv"
    html = args.out / "report.html"

    report.write_exceptions_csv(exceptions, exceptions_csv)
    report.write_claims_csv(claims, claims_csv)
    report.write_html(
        html,
        statement=statement,
        exceptions=exceptions,
        claims=claims,
        provenance=categorise.counts(everything),
        internal_count=len(internal),
        duplicate_count=len(cross_file_dupes),
        usage=usage,
        has_ledger=has_ledger,
    )

    by_kind: dict[str, int] = {}
    for exc in exceptions:
        by_kind[exc.kind] = by_kind.get(exc.kind, 0) + 1
    print(f"\n  {len(exceptions)} exceptions:")
    for kind, count in sorted(by_kind.items()):
        print(f"    {kind:<24} {count}")

    sent = upload.upload([html, exceptions_csv, claims_csv])
    print(f"  {sent} files uploaded to Drive" if sent else "  Drive upload skipped")
    print(f"\n  Report: {html}")
    return 0


def main(argv=None) -> int:
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
