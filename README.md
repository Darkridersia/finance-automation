# finance-automation

**Reconciles bank and e-wallet statements against a hand-kept ledger, flags what
doesn't match, and publishes a report every week without anyone running it.**

Rules do the deterministic work. A model is asked only about merchants no rule
matched, its answer is validated against a fixed list, and every row carries the
source of its label. Tests gate the scheduled run, so a broken matcher fails the
build instead of publishing a wrong report.

Sample data is invented. No real statements, balances or account numbers.

---

## The pipeline

```mermaid
flowchart LR
    P[Drive folder: statement PDFs] --> A
    A[Parse: decrypt, extract, repair cents] --> B[Filter internal rows]
    C0[Statement CSVs] --> B
    L[ledger.csv optional] --> D
    B --> C[De-duplicate across exports]
    C --> D[Categorise: rules, then one batched model call]
    D --> E[Reconcile]
    E --> F[report.html · exceptions.csv · open_claims.csv]
    F --> G[GitHub Pages · build artifact · Google Drive]
```

## The report

![Reconciliation report: 9 exceptions across six kinds, open claims, and spend split between the account holder's own spending and money that only passed through their account](docs/report.png)

Published to GitHub Pages on every run:
**[darkridersia.github.io/finance-automation](https://darkridersia.github.io/finance-automation/)**

## Run it

```bash
pip install -r requirements.txt
python -m reconbot.cli
```

That reconciles the committed sample data and writes `output/`. No API key, no
credentials, no configuration needed.

```bash
# your own files
python -m reconbot.cli --statements path/to/*.csv --ledger path/to/ledger.csv

# statements only, no ledger
python -m reconbot.cli --statements path/to/*.csv --no-ledger
```

### What the exit code means

A scheduled run is read by its exit code, so the codes distinguish *"your
accounts need looking at"* from *"this program broke"*. Returning 0 either way
would make a weekly job green forever.

| Code | Meaning |
|------|---------|
| `0`  | ran, read everything, nothing HIGH found |
| `3`  | ran, but found HIGH-severity exceptions **or** could not read part of what it was given — the report is still written and uploaded |
| `1`  | could not finish: no parser recognised a statement, or everything it was given was unreadable |
| `2`  | wrong arguments |

Only HIGH counts for `3`. MEDIUM is mostly "on the statement, not in the
ledger", which fires on every row when no ledger is kept.

Rows and files that could not be read count for `3` as well, even when every
row that *did* read is clean. One unreadable file no longer stops the run — the
readable statements are still reconciled — so the exit code is the only thing
left to say the report covers less than it was asked to. Exiting 0 there would
make a weekly job green over a month it half read.

## Statements go in as PDFs, nothing is typed

A CSV only exists because someone converted a statement by hand. The readers in
`reconbot/sources/` remove that step: drop a statement into a Google Drive folder
and a scheduled run reads it.

```bash
# a file on disk
python -m reconbot.cli --pdf path/to/statement.pdf --no-ledger

# everything in the Drive inbox folder
python -m reconbot.cli --from-drive --no-ledger
```

The layout is detected from the text, not the filename, because a file dropped
into a folder by hand can be called anything. Passwords come from the
environment (`TNG_PDF_PASSWORD`, `BANK_PDF_PASSWORD`) and never from the command
line, which reaches shell history and CI logs.

Three details are the actual work:

**A password-protected PDF with no password is an error, not an empty month.**
`pypdf` returns `0` from a failed decrypt rather than raising, and an
undecrypted PDF yields no text. Read naively, a wrong password looks exactly
like a statement with no transactions, and the run files a clean report over a
month it never read.

**Type names arrive broken mid-word.** The renderer emits
`CARDISSUANCE_ PAYMENT` and `DUITNOW_RECEI VEFROM`. Matching strips whitespace
and punctuation from both sides rather than guessing where the break lands —
and the type is what supplies the direction on rows that carry no sign, so
getting it wrong turns a top-up into a spend.

**Bank cents arrive split from their ringgit.** `3,305.50` is extracted as
`3,305.` and `50`, sometimes a newline apart. The running balance repairs it:
`amount = this balance - the previous balance`. That repair is limited to the
**cents** on purpose. A disagreement of a whole ringgit or more is not a
rendering defect, it is a missing row — so the statement's own figure is kept and
`BALANCE_MISMATCH` reports the break. Deriving amounts from balances wholesale
would make that check unable to ever fire.

A row no parser can read is **counted and shown in the report**, never dropped,
and the run exits `3`. A file no reader handles at all — a spreadsheet dropped
in the Drive folder, say — is treated the same way: named in the log, counted,
shown on the report, and the other statements are still reconciled. Failing the
whole run on it took every readable statement down with the one unreadable file.

Row text is printed only behind `--show-unparsed`, since a scheduled run's log
is readable by anyone who can read the repository. A FILE name is printed
unconditionally: it is not a person's transactions, and "one file was not read"
without saying which one leaves the reader nothing to act on.

Stuck on a layout? `--dump-text DIR` writes what came out of the PDF so the
patterns can be tuned against it.

### Why Drive and not email

Statements arrive by email, so reading the inbox looks like the obvious route. It
is the wrong one here, for two reasons that are properties of Google rather than
of this project:

- A **service account cannot read a personal `@gmail.com` mailbox.** Domain-wide
  delegation needs a Workspace domain and a super-administrator account that
  does not end in `@gmail.com`.
- The alternative, per-user OAuth, issues **refresh tokens that expire after 7
  days** while an external app's consent screen is still in *Testing*. A weekly
  job would break roughly every other run.

Saving an attachment to Drive is two taps, needs no second auth system, and the
service account the report already uploads through is most of the credential.

A note on scopes, because the obvious choice is wrong. Reading uses
`drive.readonly` and writing uses `drive`. Both sound broad and neither is: a
service account has its own empty Drive, so it reaches exactly what has been
shared with it. The narrow-looking `drive.file` does **not** work here — it
grants access only to files the application itself created, so a folder made by
hand in the Drive UI returns 404 even when the service account holds Editor on
it, and the upload fails with no obvious cause.

## What it finds

| Kind | Meaning | Severity | Needs a ledger |
|---|---|---|---|
| `UNRECORDED` | on a statement, not in the ledger | MEDIUM, HIGH at ≥ RM500 | yes |
| `MISSING_FROM_STATEMENT` | in the ledger, on no statement | MEDIUM | yes |
| `AMOUNT_MISMATCH` | same merchant and date, different amount | HIGH | yes |
| `DUPLICATE` | same date, merchant and amount twice in one export | HIGH | no |
| `RELOAD_UNMATCHED` | money left the bank to top up the wallet and never arrived | HIGH | no |
| `BALANCE_MISMATCH` | the running balance disagrees with the sum of rows | HIGH | no |

The last three work on statements alone. That matters: a system that only pulls
statements out of email has no ledger to compare against, and would otherwise
get nothing from a reconciliation tool.

Matching is **equal amounts, dates within ±2 days, fuzzy merchant name**. A bank
writes `GRAB* RIDE MY` where a ledger says `Grab ride to office`, so exact string
equality finds nothing.

## How AI is used safely

- **Rules first.** A keyword list handles the clear cases. It is deterministic,
  free, and a reviewer can check every entry by eye.
- **The model sees merchant names only.** Never amounts, never balances, never
  account numbers, never the counterparty of a transfer.
- **One batched call** for every unmatched merchant, not one call per row.
- **Every answer is validated** against a fixed category list. Anything else is
  discarded, not corrected.
- **It never guesses.** No rule match and no valid model answer means
  `UNCLASSIFIED`. A wrong label is worse than no label in a reconciliation tool.
- **Provenance on every row** — `manual`, `rule`, `ai` or `none` — and the counts
  are printed in the report.
- **It is optional.** With no `ANTHROPIC_API_KEY` the step is skipped and the run
  still completes successfully. CI goes green without a key.
- **The prompt is a versioned file**, `reconbot/prompts/categorise_v1.txt`, not a
  string buried in code.

## Claims are never closed automatically

Money fronted for someone else becomes a `CLAIM` and lands in
`output/open_claims.csv`. When an inflow of the right size arrives, the report
*suggests* it might be the repayment — and leaves the claim open. Only a human
closes a claim. A coincidental inflow is not proof of payment.

`PASS_THROUGH` is the neighbouring idea: the standing set of bills paid for
someone who reliably repays. It is kept off spend totals but not tracked
individually, because the arrangement is standing rather than one-off.

## Two details worth a reviewer's time

**Money is `Decimal`, never `float`.** Reconciliation matches on exact amounts,
and `0.1 + 0.2 != 0.3` in binary floating point. Float equality on money is the
classic bug in this exact domain. There is a test for it.

**De-duplication and duplicate detection are deliberately scoped apart.**
Overlapping exports are de-duplicated *between* files; a genuine double charge is
the same row twice *within* one file. They have identical signatures, so a naive
row hash would silently delete the thing the tool exists to find — and the run
would look clean while being wrong. There is a test for that too.

## Categories

```
FOOD · BILLS · TRANSPORT · PERSONAL · LIFESTYLE · BIG_PLANNED
PASS_THROUGH · CLAIM · OWN_TRANSFER · UNCLASSIFIED
```

**`OWN_TRANSFER`** is the one most tools get wrong, in both directions. A
transaction carrying the account holder's own name is their own money moving
between their own accounts.

The inflow is the known half: counted as income, it inflates every figure that
matters. The outflow is the same mistake pointing the other way and is just as
wrong — money sent to your own account is not spending. On a statement whose
only two debits are a RM100 transfer to yourself and a RM8 payment, treating the
transfer as spend reports RM108 of spending where RM8 is the truth.

Set `ACCOUNT_HOLDER_NAME` to enable the check. It is configuration, never data,
so no real name lives in this repository.

## Internal rows are filtered before anything else

Wallet reloads, cash moved between a wallet and its savings pocket, and interest
credits in cents are not spending. Left in, every total is wrong and the
exception list fills with phantoms. The report shows how many were removed.

One more real-world trap is built into the sample data: on these statements a
transfer's `Description` is **the note the sender typed**, not the recipient. A
row can read `lunch money` with no indication of who received it. There is no
correct label for it, which is exactly why `UNCLASSIFIED` exists.

## Automation

`.github/workflows/weekly.yml` runs Sundays on a cron, on every push to `main`,
and on demand. Sequence: checkout → install → **pytest** → reconcile → publish.

The report is published three ways, and the last two are optional:

| Where | Setup |
|---|---|
| GitHub Pages | set Pages source to **GitHub Actions** |
| Build artifact | nothing |
| Google Drive | the two secrets below, plus one empty file per report |

The Drive upload has a constraint worth knowing before you wire it up. A service
account owns no storage, so **creating** a file in a personal Google account's
Drive fails:

```
403 Service Accounts do not have storage quota. Leverage shared drives,
or use OAuth delegation instead.
```

Both of Google's suggestions require Workspace. **Updating** a file the user
already owns works, because the bytes are charged to that file's owner and the
owner does not change. So create an empty `report.html`, `exceptions.csv` and
`open_claims.csv` in the folder once, by hand, and every run updates them in
place — which also keeps each report at a stable link rather than stacking a new
file beside last week's.

`output/` is git-ignored and never committed — a weekly no-op commit is noise.

There is a second workflow, `.github/workflows/drive.yml`, for reconciling real
statements out of Drive. It is **not** on a schedule here, and it uploads no
artifact and deploys no Pages, because this repository is public: an Actions log
and a build artifact are both readable by anyone who can read the repo. Its
report goes to Drive only. A scheduled real run belongs in a private copy, where
the `schedule` block can be uncommented safely.

Two things about GitHub's scheduler, so neither looks like a bug:

- Scheduled runs **may be delayed or dropped** under load. GitHub publishes no
  guaranteed figure.
- Scheduled workflows are **disabled after 60 days** of repository inactivity.

Because `output/` is never committed, the weekly run creates no activity of its
own. Push something, or re-enable the schedule, to keep it alive.

## Configuration

Copy `.env.example` to `.env`. Every value is optional; with none set the bot
still runs end to end.

`.env` is read by `reconbot/config.py`, twelve lines of standard library rather
than a dependency for `KEY=VALUE`. Real environment variables **win** over the
file, so a `.env` committed by accident cannot override a CI secret.

| Variable | Unset means |
|---|---|
| `ANTHROPIC_API_KEY` | the model step is skipped |
| `ACCOUNT_HOLDER_NAME` | `OWN_TRANSFER` is never detected |
| `GDRIVE_SA_JSON` | the key file path is used instead |
| `GDRIVE_SA_JSON_FILE` | with neither set, no Drive upload and no Drive pull |
| `GDRIVE_FOLDER_ID` | no Drive upload |
| `GDRIVE_INBOX_FOLDER_ID` | `--from-drive` has nowhere to read from |
| `TNG_PDF_PASSWORD` | a protected e-wallet PDF is reported unreadable |
| `BANK_PDF_PASSWORD` | a protected bank PDF is reported unreadable |

`GDRIVE_SA_JSON` must be **one line**. GitHub masks braces in multi-line secrets,
which corrupts the value. Google also recommends Workload Identity Federation
over long-lived service-account keys; this project uses a key for simplicity.

## Layout

```
reconbot/
  models.py      Txn and Exception_, Decimal money, the category list
  ingest.py      CSV readers, internal-row filter, cross-file de-duplication
  sources/       statements in the formats they actually arrive in
    pdfs.py        open and decrypt a PDF, hand back its text
    tng.py         e-wallet export: field order, broken type names
    bank_pdf.py    bank statement: cents repaired from the balance chain
    drive.py       download the inbox folder (drive.readonly)
    route.py       detect the layout from the text, not the filename
  categorise.py  rules, then one batched model call, then validation
  reconcile.py   matching and the six exception kinds
  report.py      HTML and CSV output
  upload.py      optional Google Drive upload, isolated here on purpose
  config.py      reads .env, without a dependency
  cli.py         entry point
  prompts/       versioned prompt text
data/sample/     invented statements and ledger
tests/           one test per exception kind, plus the quiet-failure cases
```

Standard library throughout, plus `anthropic`, `pytest`, `pypdf` with
`cryptography` for the PDF readers, and three Google packages used by
`upload.py` and `sources/drive.py`.

## Tests

```bash
pytest -q
```

One test per exception kind, one asserting the sample data produces all six, and
the failures that would otherwise pass silently: de-duplication eating a real
duplicate, a single balance error reported twice, a type name broken mid-word,
cents repaired from the balance chain, and a whole-ringgit disagreement
deliberately *not* repaired.

The PDF parsers are tested against statement **text**, which is why extracting
text lives in its own module: one job with one dependency, separate from the job
with all the logic in it. The fixtures reproduce the two rendering defects in
their documented shape. No real statement text is committed anywhere here.

## Licence

MIT.
