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
    A[Statement CSVs] --> B[Filter internal rows]
    L[ledger.csv] --> D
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

**`OWN_TRANSFER`** is the one most tools get wrong. An inflow carrying the account
holder's own name is their own money moving between their own accounts — not
income. Counting it as income inflates every figure that matters.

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
| Google Drive | `GDRIVE_SA_JSON` and `GDRIVE_FOLDER_ID` secrets |

`output/` is git-ignored and never committed — a weekly no-op commit is noise.

Two things about GitHub's scheduler, so neither looks like a bug:

- Scheduled runs **may be delayed or dropped** under load. GitHub publishes no
  guaranteed figure.
- Scheduled workflows are **disabled after 60 days** of repository inactivity.

Because `output/` is never committed, the weekly run creates no activity of its
own. Push something, or re-enable the schedule, to keep it alive.

## Configuration

Copy `.env.example` to `.env`. Every value is optional; with none set the bot
still runs end to end.

| Variable | Unset means |
|---|---|
| `ANTHROPIC_API_KEY` | the model step is skipped |
| `ACCOUNT_HOLDER_NAME` | `OWN_TRANSFER` is never detected |
| `GDRIVE_SA_JSON` | no Drive upload |
| `GDRIVE_FOLDER_ID` | no Drive upload |

`GDRIVE_SA_JSON` must be **one line**. GitHub masks braces in multi-line secrets,
which corrupts the value. Google also recommends Workload Identity Federation
over long-lived service-account keys; this project uses a key for simplicity.

## Layout

```
reconbot/
  models.py      Txn and Exception_, Decimal money, the category list
  ingest.py      CSV readers, internal-row filter, cross-file de-duplication
  categorise.py  rules, then one batched model call, then validation
  reconcile.py   matching and the six exception kinds
  report.py      HTML and CSV output
  upload.py      optional Google Drive upload, isolated here on purpose
  cli.py         entry point
  prompts/       versioned prompt text
data/sample/     invented statements and ledger
tests/           one test per exception kind, plus the quiet-failure cases
```

Standard library throughout, plus `anthropic`, `pytest`, and three Google
packages used only by `upload.py`.

## Tests

```bash
pytest -q
```

One test per exception kind, one asserting the sample data produces all six, and
two covering the failures that would otherwise pass silently: de-duplication
eating a real duplicate, and a single balance error being reported twice.

## Licence

MIT.
