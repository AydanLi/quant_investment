# Quant System v3

Language: [中文](README.md) | English

An ETF momentum-rotation platform for personal research. The project's priority
is not to produce an attractive historical equity curve, but to make every
research conclusion traceable to a code commit, immutable data snapshot, ETF
universe version, preregistered parameters, cost assumptions, and execution
records. If any critical evidence is missing, the system fails closed.

> The fourth remediation starts from `f97eb8d` / database `9e5c7b3d1a20`. Snapshot 6's
> 7,491 unresolved baseline issues have been exported read-only; this is not a count
> after fresh collection. Work adds security-distribution evidence, an economic view
> and security receivables. See the [fourth record](docs/remediation_round4_en.md)
> for collection, migration and validation progress. `DRAFT` files cannot resolve blocks,
> and restated history cannot become prospective evidence. Engineering fixes grant no
> strategy admission, broker-paper verification or live eligibility.
> Collection on September 30 produced snapshot 7: 7,463 raw, 0 explained and 7,465 remaining
> blocks; common coverage still ends September 29 and payment evidence is missing.
> The working database is now at `b18e7c9f3a42`.
> November 13 evidence collection created snapshot 8: 7,457 raw, 0 explained and 7,459 remaining
> blocks. ETFs reach November 13; both VIX sources end November 12. All 1,084 issuer payment
> candidates remain unconfirmed and unimported. See the [reconciliation package](reports/data_reconciliation_2026-11-13/README_EN.md).
>
> On December 12, 2026 the isolated window reproduced seven two-source conflicts
> and one BIL entitlement dispute. Scoring stopped. Historical research, formal
> admission and paper execution remain blocked. See the [fifth record](docs/remediation_round5_en.md).

## Documentation

| Document | Purpose |
|---|---|
| [Project overview](PROJECT_OVERVIEW_EN.md) | Positioning, strategy outline, maturity, and current conclusion |
| [Economic workflow remediation](docs/remediation_status_en.md) | Finding/change/test mapping, migration, and external gates |
| [Architecture](quant_system_architecture_overview_en.md) | Data flow, governance state machines, storage model, and execution boundaries |
| [Operations runbook](docs/upgrade_v3_runbook.md) | Data incidents, admission, local replay, halts, and recovery |
| [Second remediation](docs/remediation_round2_en.md) | 48 dispositions, payment evidence, policy versions, account liquidation and regressions |
| [Third remediation](docs/remediation_round3_en.md) | Safe reductions, input evidence, shared experiments and migration regressions |
| [Fourth snapshot and security-distribution remediation](docs/remediation_round4_en.md) | XLF evidence, economic views, security receivables, migrations and review gates |
| [Fifth engineering and acceptance record](docs/remediation_round5_en.md) | Risk, paper execution, isolated windows, evidence queues and resumption criteria |
| `docs/personal_research_operating_profile.md` (local only, Git-ignored) | Account, tax, data-source, alerting, and historical-universe constraints |
| [ETF Universe Lab delivery](docs/universe_lab_delivery_en.md) | Exploration features, migration, validation, and limitations |

Historical audit reports are retained locally; they are neither repository
documentation entry points nor current admission evidence.

## Core Capabilities

- Tiingo raw ETF daily bars and corporate actions as the primary source, with
  Yahoo as an ETF cross-check; VIX uses the CBOE/FRED path.
- Traceable, immutable snapshots of raw data, corporate actions, provider
  revisions, and the exact data used by each result.
- Raw verification is separate from the versioned economic view. Distributions,
  provider conventions and support prices bind evidence; security receivables remain
  separate from cash and sellable positions.
- Data-quality decisions bound to a specific snapshot, issue fingerprint, raw
  data hash, ticker, date, evidence, and operator. Whole-ticker or whole-history
  wildcard approval is prohibited.
- Monthly ETF momentum rotation, market regimes, volatility scaling, and a
  sample-covariance risk model.
- A share-and-cash ledger with T+1 raw-open execution, natural weight drift,
  T+1 settlement, and cost/impact modeling.
- Nested expanding-window admission over a fixed set of 135 candidates, with
  every candidate and failed result persisted.
- SQLite-backed local `REPLAY_OPEN` for signals, manual approval, idempotent
  fills, settlement, reconciliation, risk incidents, and Pushover retry.
- Read-only factor attribution, Monte Carlo analysis, and a Robinhood mirror;
  the formal Streamlit Dashboard supports explicit execution and persistence
  of research experiments and ETF universe exploration.

## Capability Boundaries

| Capability | Current state | What it does not prove |
|---|---|---|
| Dual-source data and adjudication | Implemented; current snapshots remain `BLOCKED` | Data is admissible for research |
| Backtest and 135-candidate admission engine | Implemented and resumable | A trustworthy strategy conclusion exists |
| Local `REPLAY_OPEN` | Implemented and restart-idempotency tested | Real bid/ask execution, limit fills, or a real 7 bp cost |
| Pushover | Incidents are committed before sending; failed sends can retry | An incident has been reconciled or recovered |
| IBKR adapter boundary | Disconnected by default and protected by two switches | Broker paper or live trading is available |
| Tax and historical ETF universe | Constraints are documented only | After-tax performance or freedom from survivorship bias |
| Real-time news and market data | Not implemented | Intraday event-driven trading capability |

All historical ETF results must be labeled `CURRENT_UNIVERSE_BACKCAST`, with
`historical_universe_integrity=false`. Current performance reporting is pre-tax.

## Installation

The validated environment is Windows with CPython 3.14.3; see
`.python-version`.

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -c constraints.lock
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt -c constraints.lock
.\.venv\Scripts\python.exe -m scripts.check_environment
```

`requirements.txt` pins nine direct runtime dependencies, while
`constraints.lock` pins the 68 runtime and test dependencies in the validated
environment. Any dependency upgrade must update both the direct requirements
and the full constraint set, followed by the complete validation suite.

## Database and Credentials

The default runtime database is `sqlite:///quant_research.db`. It is managed by
Alembic and excluded from Git. SQLite is currently the only backend for which
migrations, integrity checks, foreign keys, and restart recovery have all been
validated. Other database URLs are unvalidated extensions and must not be used
in production merely by changing configuration.

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic current
```

Real credentials must exist only in environment variables, an ignored local
`.env`, or operating-system secret storage. The application does not automatically
load `.env` or operating-system secrets: securely inject `TIINGO_API_TOKEN` through
the launch environment when needed, plus `PUSHOVER_APP_TOKEN` and `PUSHOVER_USER_KEY`
for optional notifications. Both data CLIs
prompt interactively when the Tiingo environment variable is absent. Credential
fields in `.env.example` must remain empty; non-sensitive defaults are allowed.
Before enabling unattended jobs, rotate any credential previously exposed in chat,
screenshots, or command arguments.

Validate data-source access and build a complete snapshot with:

```powershell
.\.venv\Scripts\python.exe -m scripts.validate_data_sources
.\.venv\Scripts\python.exe -m scripts.build_trusted_snapshot --universe-version UV-001
```

An HTTP 429 and provider failures never silently promote a secondary source. The build
command returns code 3 for provider failures and code 2 for quality blocks. Normally
representable but invalid data retains a BLOCKED snapshot. Duplicate, NaT or nonfinite
inputs that cannot be stored losslessly retain immutable ingestion quarantine records
and diagnostics instead of fake snapshots. Output includes ingestion_attempt_id and
dataset_snapshot_id (possibly null); verify those actual records. Universe members must
come from the selected stored version; draft collection does not authorize research.
See the [operations runbook](docs/upgrade_v3_runbook.md) for adjudication and derivation.

### Read-only window, payment evidence and collection preflight

Run from the repository root. Use fresh output directories for the first two commands.
They only write reports. Payment preflight also needs local original issuer files and
manifests as described in the [fifth record](docs/remediation_round5_en.md).

```powershell
.\.venv\Scripts\python.exe -B -m scripts.diagnose_research_window --output-dir .runtime\my_window
.\.venv\Scripts\python.exe -B -m scripts.preflight_payment_evidence --snapshot-id 8 --review-dir .runtime\review_20261212 --ssga-dir reports\data_reconciliation_2026-11-13\payments --output-dir .runtime\my_review
.\.venv\Scripts\python.exe -B -m scripts.probe_vix --log .runtime\vix.jsonl
```

Diagnostics default to snapshot 8, retaining Q1 2018 for warm-up and studying April 1, 2018
through November 12, 2026. Inspect `report.json`, `issues.csv` and `parent_daily.csv`.
Exit 2 indicates blockers and 1 an input or runtime error. Diagnostics can disclose WARNING.
Admission and execution keep strict QA. Payment preflight exit 0 means a review queue was produced.

The VIX probe contacts two public sources. Exit 0 permits further collection, 2 skips the cycle
and 3 indicates a provider error. `build_trusted_snapshot` checks joint coverage before credentials
and rechecks the deadline before ETF collection. A failed preflight creates no snapshot.
The command rejects `--as-of` overrides of actual observation time. Use `--end` for earlier
historical coverage. All existing downstream quality checks still apply.

### Security-Distribution Evidence and Issue Export

Export a snapshot's issues, fingerprints, raw values, adjudication states and groups read-only:

```powershell
.\.venv\Scripts\python.exe -m scripts.export_snapshot_issues `
  --snapshot-id 6 --output .runtime\snapshot_6_issues.json
```

Import a security-distribution or provider-convention manifest from the local review package:

```powershell
.\.venv\Scripts\python.exe -m scripts.import_economic_evidence `
  --manifest reports\round4_evidence\xlf_distribution_draft.json `
  --recorded-by <collector>
```

The default status is `DRAFT`. The command checks actual local source-file hashes;
the database records actual receipt time. Downloading a public document is not verification.
`VERIFIED` requires explicit submission after human review, and revisions preserve old records.
The evidence package and source files are local; when absent from a checkout, first prepare a
manifest of the same structure and its actual documents. Fields, separate provider revision
chains, new QA and payment evidence are described in the [fourth record](docs/remediation_round4_en.md).
The tools neither fit conversion factors from price ratios nor relax data tolerances.

## Entry Points

### Formal Dashboard

Double-click:

```text
Open Quant Dashboard.cmd
```

The formal entry point is
`streamlit_dashboard_db_v1_1_save_experiment.py`. Its defaults are sample
covariance and a 35% cap per risky asset. `dynamic_factor` appears only when
the database contains a formal risk-model admission record bound to a frozen
strategy. Daily and weekly experiments are always marked `exploratory_only`.

Use **Language / 语言** at the top of the sidebar to switch between **中文**
(the default) and **English**. Labels, messages, diagnostic tables, and charts
follow the selection while entered parameters and the selected experiment stay
unchanged. The URL retains `?lang=zh` or `?lang=en` for refreshes and shared links.
The Raw data tab keeps database field names; user input, stored values, and
underlying exception details remain unchanged.

Data diagnostics distinguish raw, evidence-explained and remaining blocks; absent economic
assessment is shown as not evaluated. Account panels distinguish security receivables, completion
of the current sell batch and a fully cash account. Unknown sell cost basis leaves win rate and
profit factor insufficient, with counts of known and unknown P/L coverage.

`streamlit_dashboard_db.py`, `main.py`, `main_with_db.py`, and `DNU/` exist only
for historical compatibility or audit and are not formal admission entry
points.

### Read-only Robinhood Mirror

Double-click:

```text
Open Robinhood Mirror.cmd
```

The mirror displays imported position snapshots and diagnostic walk-forward
results only. It does not connect to the order path or authorize position
changes.

## Research Admission

Prepare this workflow only after an actionable snapshot and a manually approved
universe exist. A template cannot authorize research: independently review and
approve the concrete policy, then bind a new protocol to it:

```powershell
.\.venv\Scripts\python.exe -m scripts.approve_universe `
  --version <universe-version> --approved-by <operator>

$commit = git rev-parse HEAD
.\.venv\Scripts\python.exe -m scripts.create_research_protocol `
  --version <protocol-version> `
  --code-commit $commit `
  --dataset-snapshot-id <snapshot-id> `
  --universe-version <universe-version> `
  --output .runtime\core_protocol.json

.\.venv\Scripts\python.exe -m scripts.research_policy create `
  --version <policy-version> --protocol .runtime\core_protocol.json
.\.venv\Scripts\python.exe -m scripts.research_policy approve `
  --version <policy-version> --approved-by <operator>
.\.venv\Scripts\python.exe -m scripts.create_research_protocol `
  --version <protocol-version> --code-commit $commit `
  --dataset-snapshot-id <snapshot-id> --universe-version <universe-version> `
  --policy-version <policy-version> --output .runtime\core_protocol_approved.json

.\.venv\Scripts\python.exe -m scripts.run_core_admission `
  --protocol .runtime\core_protocol_approved.json `
  --strategy-version <strategy-version>
```

An assessment that completes must persist exactly 135 final candidate summaries.
Failed or interrupted attempts may contain only completed stage results and do
not count as a finished assessment. It is a valid research conclusion for every
candidate to be rejected; the parameter grid must not be expanded after reviewing
results. The current database has no actionable snapshot, so formal admission
should not be run yet. Passing research
only records a result awaiting human approval; it never freezes or starts a clock.
After reviewing the complete evidence, explicitly approve the version:

```powershell
.\.venv\Scripts\python.exe -m scripts.approve_strategy_version `
  --version <strategy-version> --admission-run-id <run-id> --approved-by <operator>
```

Approval records the operator, timestamp and frozen version.

## Local Replay

Local replay requires an admitted version explicitly approved by a human.
Account initialization starts the actual validation stage; approval does not.
Inspect the commands, then initialize when prerequisites are satisfied:

```powershell
.\.venv\Scripts\python.exe -m scripts.paper_cycle `
  --strategy-version <strategy-version> --help

.\.venv\Scripts\python.exe -m scripts.paper_cycle `
  --strategy-version <strategy-version> --account-ref <account> init-account --cash 10000 --execution-snapshot-id <snapshot-id>
```

A restated admission snapshot requires a separate eligible execution snapshot. Omitting the
option still checks the original snapshot for execution eligibility. Decisions are regenerated
from the frozen strategy, account revision and trusted prices. Draft `--prices` and `--adv`
are cross-checks. Dollar volume is rebuilt over 60 complete sessions through the signal.
External files cannot extend the approval deadline.

This initialization defaults to `HISTORICAL_REPLAY`; retrospective fills do not
count as forward-observation evidence. To start forward observation, explicitly
append `--observation-mode PROSPECTIVE` when initializing a new account. An active
validation record's observation mode cannot change, and evidence must still pass
timestamp and provenance checks.

It deterministically replays T+1 raw-open prices plus preregistered costs and
persists decisions, orders, fills, three cash balances, settlements,
reconciliations, and risk incidents. It is not broker paper trading and cannot
validate 09:35 limit orders, order-book liquidity, real market impact, or
fractional-share routing.

## Validation

The common validation command uses new temporary databases and a network-disabled test
working directory without touching the business database:

```powershell
.\.venv\Scripts\python.exe -m scripts.validate_project
```

Individual diagnostics:

```powershell
.\.venv\Scripts\python.exe -m scripts.check_environment
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m compileall -q backtest config data execution report research risk scripts services storage strategy tests utils
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m alembic current
.\.venv\Scripts\python.exe -m alembic check
.\.venv\Scripts\python.exe -m scripts.check_readiness
```

Historical test results apply to their respective versions; see the
[third remediation record](docs/remediation_round3_en.md) for that round. See the
[fifth record](docs/remediation_round5_en.md) for current tests. Readiness `stages` distinguishes
historical research, formal admission and paper execution. Success grants no permissions.
The migration chain is
`9e5c7b3d1a20 → af6d8c4e2b31 → b18e7c9f3a42`; use `alembic current` for the actual database
revision. Persistent application startup checks migrations without create_all.
See [operations](docs/round3_recovery_en.md) for daily 03:00 ET backups, health checks and
recovery drills. Task registration was denied by Windows permissions on this host and
requires the installer in an administrator terminal; off-device copies remain unverified.

## ETF Universe Lab

After migrating the database, select **ETF Universe Lab** in the main dashboard workspace selector.
Search by ticker or fund name, inspect the issuer, description, expense ratio, latest available quote
and fund assets, then save a named simulation draft. A new instrument needs an issuer link and an
explicit non-leveraged/non-inverse declaration before exploration; this is not verified classification.
Cash instruments are protected. SPY may leave the risk universe while remaining a benchmark.

**Run universe and individual comparisons** uses one dataset snapshot, scoring window, initial cash
and fixed strategy parameters for the baseline, complete candidate, and each separate addition or
removal. Results retain NAV, metric differences, holdings and exclusion reasons. A later ETF inception
does not shorten the baseline window. Failed/interrupted attempts remain visible; rerunning creates
a new batch without automatic resume or parameter selection.

Discovery uses the installed yfinance package. Free quotes are not guaranteed real-time; absent fields
remain unavailable and market capitalization never substitutes for AUM. Search/profile/quote caches
last 15 minutes/24 hours/60 seconds, with explicit refresh. Historical simulation still requires Tiingo
as-traded prices and existing corporate-action evidence. Missing access or coverage blocks calculation
instead of using Yahoo-adjusted prices as executions. Unknown dividend payment dates remain receivables;
incomplete data, RF or benchmark coverage retain their metric limitations.

**Create formal draft** creates a new, unapproved version for a future quarter. New instruments require
independently reviewed issuer classification evidence at approval. Generate the new protocol from the
approved members, approve a matching policy and repeat research; the current frozen strategy is unchanged.

```powershell
.\.venv\Scripts\python.exe -m scripts.approve_universe --version UV-NEW --approved-by reviewer --classification-evidence classification.json
```

The JSON is keyed by new ticker. Each record contains `ticker`, `instrument_type: ETF`, U.S. `exchange`, `issuer_url`, actual
document `document_sha256`, `leveraged_or_inverse: false`, `status: VERIFIED`, `reviewed_by`, and the
actual timezone-aware `reviewed_at`. Supply these only after reviewing the evidence; exploratory
declarations cannot substitute. An expired lab draft requires a new future-quarter version.

Migration `8d4b6a2c9e10` follows the consistent-backup and incremental-upgrade workflow. Legacy purpose
and classification evidence remain unknown. Once drafts, comparisons or approval evidence exist,
downgrade cannot delete them. Simulation results cannot enter formal admission, executable signals,
Paper or OMS. See the [delivery record](docs/universe_lab_delivery_en.md) for validation and limitations.

## Repository Layout

| Path | Responsibility |
|---|---|
| `config/` | Strategy, risk, execution-mode, and ETF-universe defaults |
| `data/` | Providers, trading calendar, adjustments, quality checks, and trusted loading |
| `strategy/` | Momentum rotation and market regimes |
| `risk/` | Covariance, position constraints, risk controls, and exposures |
| `backtest/` | T+1 backtest engine and share/cash ledger |
| `research/` | Protocol, nested walk-forward, admission, and diagnostics |
| `services/` | Signals, Dashboard views, local replay, and Pushover |
| `execution/` | Pre-trade checks, OMS, and broker isolation boundary |
| `storage/` | SQLAlchemy schema and repositories |
| `scripts/` | The auditable operations and research CLI surface |
| `tests/` | Unit, integration, migration, look-ahead, governance, and restart tests |

This project is for research and software-engineering validation only. It is
not investment, tax, or legal advice.
