"""Command line entry point.

    python -m reconbot.cli --statements data/sample/*.csv --ledger data/sample/ledger.csv

Every optional piece degrades rather than failing: no ledger, no API key and no
Drive credentials all still produce a report and exit 0.
"""

import argparse
import sys
from pathlib import Path

from . import categorise, reconcile, report, upload
from .ingest import EmptyStatement, load_statements, read_ledger
from .models import Txn


#: Exit code for "the run worked and found HIGH-severity exceptions". Its own
#: code, not 1, because "your accounts need looking at" and "this program
#: broke" are different news and a caller has to be able to tell them apart.
#: The public demo reconciles sample data that contains deliberate exceptions,
#: so it tolerates exactly this code and still publishes its page; any other
#: non-zero code fails that build, as it should.
EXCEPTIONS_FOUND = 3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reconbot",
        description="Reconcile statements against a ledger and report exceptions.",
    )
    parser.add_argument(
        "--statements",
        nargs="+",
        type=Path,
        default=None,
        help="statement CSVs (default: the sample data, unless --pdf or --from-drive)",
    )
    parser.add_argument(
        "--ledger",
        type=Path,
        default=None,
        help="hand-kept ledger CSV (default: the sample ledger, unless --pdf or --from-drive)",
    )
    parser.add_argument(
        "--no-ledger",
        action="store_true",
        help="statement-only mode: skip the three checks that need a ledger",
    )
    parser.add_argument(
        "--pdf",
        nargs="+",
        type=Path,
        default=[],
        help="statement PDFs; the layout is detected, passwords come from the environment",
    )
    parser.add_argument(
        "--from-drive",
        action="store_true",
        help="download the PDFs in $GDRIVE_INBOX_FOLDER_ID and reconcile those",
    )
    parser.add_argument(
        "--show-unparsed",
        action="store_true",
        help="print the rows no parser could read (statement text; local use only)",
    )
    parser.add_argument(
        "--dump-text",
        type=Path,
        help="write each PDF's extracted text here and stop, for tuning a parser",
    )
    parser.add_argument("--out", type=Path, default=Path("output"))
    parser.add_argument(
        "--holder",
        default="",
        help="account holder name for OWN_TRANSFER (default: $ACCOUNT_HOLDER_NAME)",
    )
    return parser


def _collect_files(args) -> list[Path]:
    """Every statement file this run should read: the ones named, plus Drive."""
    paths = list(args.pdf)
    if args.from_drive:
        from .sources import drive

        # Downloads land outside `output/`, which is rewritten every run, and
        # outside the repository tree, which is public. Real statements must not
        # end up anywhere `git add` can reach them.
        inbox = args.out.parent / "inbox"
        try:
            pulled = drive.pull(inbox)
        except drive.DriveUnavailable as error:
            # A missing credential is a setup mistake, not a crash. Say which
            # piece is missing and stop: reconciling nothing and calling it a
            # clean month is the one outcome worth avoiding.
            raise SystemExit(f"  ERROR: Drive is not configured. {error}")
        print(f"  {len(pulled)} files downloaded from Drive into {inbox}")
        if not pulled:
            raise SystemExit(
                "  ERROR: the Drive inbox folder holds no statements. Nothing was "
                "reconciled. Check that the folder is shared with the service "
                "account: an unshared folder lists as empty rather than failing."
            )
        paths += pulled
    return paths


def _dump_text(paths: list[Path], target: Path) -> int:
    """Write what came out of each PDF, so a parser can be tuned against it.

    The output contains real statement text. It is written where the caller
    asked and nowhere else, and is never uploaded or committed.
    """
    from .sources import pdfs

    target.mkdir(parents=True, exist_ok=True)
    for path in paths:
        try:
            text = pdfs.read_any(path)
        except pdfs.PdfUnreadable as error:
            print(f"  {path.name}: {error}")
            continue
        # `.pdf.txt`, not `.txt`: .gitignore ignores `*.pdf.txt`, and this file
        # holds real statement text. Named `{stem}.txt` it matched no ignore
        # rule, so `--dump-text .` put real names and amounts where `git add .`
        # would commit them to a public repository.
        written = target / f"{path.name}.txt"
        written.write_text(text, encoding="utf-8")
        print(f"  {path.name} -> {written} ({len(text)} characters)")
    return 0


def run(args) -> int:
    import os

    from .config import load_env, use_system_certificates

    # Before anything reads os.environ. Real environment variables win, so this
    # is a convenience for local runs and a no-op in CI.
    load_env()

    # Before any network call. A no-op unless truststore is installed.
    use_system_certificates()

    collected = _collect_files(args)
    pdf_paths = [path for path in collected if path.suffix.lower() == ".pdf"]
    drive_csvs = [path for path in collected if path.suffix.lower() == ".csv"]

    # Drive lists spreadsheets too. Handing one to the PDF reader produces a
    # parser error about a layout, which hides what actually happened, so the
    # file is named plainly and SKIPPED, not treated as fatal.
    #
    # Skipping matters as much as the wording. Failing took every readable statement
    # down with the one unreadable file: a folder of two PDFs and one
    # spreadsheet reconciled nothing at all. The file goes into `unparsed`
    # instead, which is the channel that already exists for "not read and
    # therefore not in any total" — printed here, counted in the report, and
    # shown in red on the page. Silence is the only outcome worth avoiding.
    skipped = [p for p in collected if p not in pdf_paths and p not in drive_csvs]
    skipped_notes = [
        f"{path.name}: no reader for this file type, it was NOT read. "
        f"Export it as CSV, or take it out of the folder."
        for path in skipped
    ]
    for note in skipped_notes:
        # By name, and not behind --show-unparsed. That flag hides row TEXT,
        # which is a person's transactions; a file name is neither sensitive nor
        # optional, and "1 file was not read" without saying which one leaves
        # the reader nothing to act on.
        print(f"  WARNING: {note}")

    if args.dump_text:
        if not pdf_paths:
            print("  --dump-text needs --pdf or --from-drive")
            return 2
        return _dump_text(pdf_paths, args.dump_text)

    csv_paths = args.statements
    if csv_paths is None:
        # The sample data is the default only when nothing else was supplied.
        # Mixing it into a real run would plant invented rows in real totals.
        csv_paths = [] if collected else sorted(Path("data/sample").glob("*_statement.csv"))
    csv_paths = list(csv_paths) + drive_csvs

    try:
        statement, internal, cross_file_dupes = load_statements(csv_paths)
    except EmptyStatement as error:
        # Exit non-zero rather than reconciling whatever else read, for the same
        # reason the PDF path does: a partial statement produces a confident
        # report over an incomplete month.
        print(f"  ERROR: {error}")
        return 1

    unparsed: list[str] = list(skipped_notes)
    if pdf_paths:
        from .sources import route

        try:
            pdf_kept, pdf_internal, pdf_dupes, pdf_unparsed = route.load_pdfs(pdf_paths)
        except (route.Unrecognised, route.pdfs.PdfUnreadable) as error:
            # Exit non-zero rather than reconciling whatever did read. A partial
            # statement produces a confident report over an incomplete month,
            # which is worse than no report.
            print(f"  ERROR: {error}")
            return 1
        statement += pdf_kept
        internal += pdf_internal
        cross_file_dupes += pdf_dupes
        # `+=`, never `=`. Assigning here threw away the files skipped above, so
        # a Drive folder of PDFs plus one spreadsheet reported the spreadsheet in
        # the console and NOWHERE else: not in the count, not on the report.
        unparsed += pdf_unparsed
        print(f"  {len(pdf_paths)} PDFs read")

    if unparsed:
        # Loud on purpose. An unparsed row is a transaction missing from every
        # total, and a quiet count here is how a reconciliation tool comes to
        # report a clean month it never actually read.
        print(f"  WARNING: {len(unparsed)} rows or files could not be read and are NOT in the totals")
        if args.show_unparsed:
            # Behind a flag because this prints statement text verbatim, and a
            # scheduled run's log is readable by anyone who can read the
            # repository. The count above is safe to print anywhere; the rows
            # are not.
            for chunk in unparsed:
                print(f"    ? {' '.join(chunk.split())[:120]}")
        else:
            print("    (re-run locally with --show-unparsed to see which ones)")

    if collected and not statement and not internal:
        # Every file supplied was skipped or read to nothing. Skipping an
        # unreadable file keeps the readable ones alive, but when there are no
        # readable ones left there is nothing to reconcile, and exiting 0 here
        # would file the clean month that refusing a single empty CSV exists to
        # prevent.
        print("  ERROR: none of the files supplied could be read. Nothing was reconciled.")
        return 1

    print(f"  {len(statement)} statement rows")
    print(f"  {len(internal)} internal rows filtered (reloads, cash in/out, interest)")
    print(f"  {len(cross_file_dupes)} rows repeated across exports, dropped")

    ledger_path = args.ledger
    if ledger_path is None:
        ledger_path = None if pdf_paths else Path("data/sample/ledger.csv")

    ledger: list[Txn] = []
    has_ledger = not args.no_ledger and ledger_path is not None and ledger_path.exists()
    if has_ledger:
        ledger = read_ledger(ledger_path)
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
        unparsed_count=len(unparsed),
        real_data=bool(collected),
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

    # A scheduled run is read by its exit code and nothing else. Returning 0
    # whatever was found makes the weekly job green forever, so the only way to
    # learn the accounts are wrong is to open the report — the manual step this
    # removes. The report is written and uploaded first, because the exit code
    # says come and look and must not be the reason there is nothing to see.
    #
    # HIGH only. MEDIUM is mostly "on the statement, not in the ledger", which
    # happens on every row when no ledger is kept; failing on those would make
    # a red cross as meaningless as the green tick it replaces.
    # `unparsed` counts too. A scheduled run is read by its exit code and
    # nothing else, so a statement that was never read has to reach that code:
    # exiting 0 because the rows that DID read happened to be clean is the
    # green-forever weekly job this exit code exists to prevent.
    return (
        EXCEPTIONS_FOUND
        if unparsed or any(exc.severity == "HIGH" for exc in exceptions)
        else 0
    )


def main(argv=None) -> int:
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
