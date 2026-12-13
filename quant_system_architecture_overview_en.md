# Quant System v3 Architecture

Language: [中文](quant_system_architecture_overview.md) | English

Last updated: 2026-12-12

See the [second remediation record](docs/remediation_round2_en.md) for interfaces, migration and the complete issue mapping.

See the [third remediation record](docs/remediation_round3_en.md) for safe execution, input evidence and maintenance boundaries.
See the [fourth record](docs/remediation_round4_en.md) for security distributions, economic views and evidence-validation progress.

### Round five data and execution boundaries

- `research.snapshot` reconstructs the economic view from the original contract and database URL.
  `data.usage` combines source identities. Restated inputs are restricted to historical research.
  Both VIX feeds are checked before ETF collection. Payment preflight only writes external review files.
- `scripts.diagnose_research_window` reads two raw feeds from a read-only parent,
  rebuilds the interval and its bound evidence in memory and repeats QA. Earlier prices warm up
  features. Complete NYSE months determine scoring windows. WARNING is diagnostic only.
  Both open and close are checked for overshoot. Only official closing valuations update high water.
  Diagnostics supply no admission or account records.
- `services.paper_cycle` initializes funding, observation clock and validation records atomically.
  Publication recomputes decisions from the original account revision, frozen strategy and trusted
  snapshot. The cycle's `SIGNAL` binds the decision and price and turnover evidence for draft
  and open replay. Security distributions and safe liquidation retain separate paths.
- `scripts.check_readiness` reports prerequisites by stage. Runtime checks remain independent.
  See the [fifth record](docs/remediation_round5_en.md).

## 1. Architecture Goals

Quant System v3 is a single-user, long-only ETF rotation research system for a
cash account. Its architecture prioritizes traceability and fail-closed
behavior before performance computation.

Core invariants:

1. Every research result must bind a code commit, immutable data snapshot, ETF
   universe, and research protocol.
2. `BLOCKED` data cannot enter formal backtests, admission, strategy freeze, or
   orders.
3. A signal calculated after the close on T can execute only on T+1 or later.
4. Backtests and local replay use shares, cash, and settlement ledgers without
   implicit free rebalancing.
5. Only a complete `ADMITTED` run plus explicit human approval can freeze a strategy; Dashboard experiments
   cannot substitute for admission.
6. Local `REPLAY_OPEN`, broker paper, and live trading are three distinct
   evidence levels.
7. External broker connectivity and real order submission are disabled by
   default and protected by two independent switches.

## 2. System Context

```mermaid
flowchart TD
    subgraph EXT["External data"]
        T["Tiingo raw ETF daily bars and corporate actions"]
        Y["Yahoo ETF cross-check"]
        V["CBOE VIX / FRED VIXCLS"]
        C["NYSE trading calendar"]
    end

    subgraph DATA["Trusted data layer"]
        RAW["Raw bars, corporate actions, metadata, revisions"]
        SRC["Source DatasetSnapshot"]
        EVID["EconomicEvidence\nhuman verification + immutable revisions"]
        VIEW["EconomicDataView\nraw identity + evidence + support prices + knowledge cutoff"]
        Q{"Dual-source quality gate"}
        BLOCK["BLOCKED"]
        DEC["DataQualityDecision\nissue fingerprint + raw hash + evidence"]
        DER["Derived DatasetSnapshot"]
        ACT["TRUSTED / TRUSTED_WITH_EXCEPTIONS"]
    end

    subgraph GOV["Research governance layer"]
        U["UniverseVersion\ndraft -> approved"]
        RP["ResearchPolicy\nprior human approval"]
        P["Immutable ResearchProtocol\nfixed 135 core candidates"]
        A["AdmissionRun + ParameterTrials"]
        S["StrategyVersion\ndraft -> frozen"]
    end

    subgraph RES["Strategy and backtest layer"]
        F["Point-in-time features and market regime"]
        B["T+1 share/cash backtest"]
        R["Costs, benchmarks, risk, and performance"]
    end

    subgraph EXEC["Signal and local replay layer"]
        SD["SignalDecision"]
        PC["PaperCycle"]
        OI["OrderIntent"]
        EF["ExecutionFill"]
        PA["PaperAccount + cash/security receivables"]
        RC["Reconciliation + RiskIncident"]
        PO["Pushover"]
    end

    subgraph FUTURE["Future external execution"]
        IB["IBKR adapter boundary"]
        BP["Broker paper"]
        LIVE["Per-order manually approved live trading"]
    end

    T --> RAW
    Y --> RAW
    V --> RAW
    C --> Q
    RAW --> SRC --> VIEW --> Q
    EVID --> VIEW
    Q -- "No blocking issues" --> ACT
    Q -- "Blocking issues" --> BLOCK
    BLOCK --> DEC --> DER --> Q

    ACT --> U --> P --> A
    RP --> P
    ACT --> F
    F --> B --> R --> A
    A -- "ADMITTED + explicit human approval" --> S
    A -- "REJECTED / FAILED" --> STOP["Do not freeze strategy"]

    S --> SD --> PC --> OI --> EF --> PA --> RC
    ACT --> SD
    RC --> PO
    RC -. "Separate future admission" .-> IB --> BP --> LIVE
```

The formal Dashboard, factor monitoring, Monte Carlo analysis, and Robinhood
mirror are research or diagnostic entry points. They cannot bypass this
governance chain to call a broker or submit real orders.

## 3. Layers and Module Responsibilities

| Layer | Primary modules | Responsibility |
|---|---|---|
| Configuration | `config/settings.py`, `config/universe.py` | Strategy, risk, execution mode, initial ETF pool, and eligibility rules |
| Data | `data/providers.py`, `data/trusted_loader.py`, `data/economic_view.py`, `data/quality.py` | Acquisition, economic views, adjustments, dual-source checks, snapshots, and narrow adjudication |
| Strategy | `strategy/momentum_rotation.py`, `strategy/regime.py` | Momentum ranking, positive-momentum gate, and market regime |
| Risk | `risk/engine.py`, `risk/covariance.py`, `risk/controls.py` | Volatility scaling, weight constraints, halts, and exposure checks |
| Backtest | `backtest/engine.py`, `backtest/ledger.py` | T+1 event ordering, share/cash ledger, settlement, and costs |
| Research | `research/protocol.py`, `research/nested_walk_forward.py` | 135-candidate protocol, nested expanding windows, and admission gates |
| Services | `services/signal_service.py`, `services/paper_cycle.py` | Versioned signals, local replay, recovery, and notifications |
| Execution | `execution/pretrade.py`, `execution/oms.py`, `execution/adapters.py` | Pre-trade checks, OMS state machine, and broker isolation boundary |
| Storage | `storage/schema.py`, `storage/repositories/` | SQLite/SQLAlchemy tables, foreign keys, idempotency, and lifecycle validation |
| Entry points | `scripts/`, formal Streamlit Dashboard | Auditable CLI, research interface, and operations surface |

## 4. Trusted Data Architecture

### 4.1 Data Sources

- ETF primary source: Tiingo raw OHLCV, dividends, and splits.
- ETF validation source: Yahoo. A primary-source failure never silently promotes
  Yahoo to the primary source.
- VIX: CBOE historical data as the primary path and FRED `VIXCLS` as the
  official republication cross-check.
- Portfolio trading calendar: NYSE. VIX-only dates cannot enter ETF returns or
  execution calendars.

The Tiingo token is read only from process memory or the environment and sent
in request headers. Provider request quotas are checked before batch execution.
HTTP 429 is recorded as `provider_rate_limit` and does not trigger silent
degradation.

### 4.2 Raw, Source, and Derived Snapshots

`TrustedMarketDataLoader` stores:

- `raw_market_data`: raw provider bars;
- `corporate_actions`: dividends and splits;
- `security_master`: security metadata;
- `data_revisions`: provider revisions;
- `dataset_snapshot_bars/actions`: immutable copies actually used by a research
  run;
- `dataset_snapshots`: content hash, raw-data hash, quality report, and lineage.

`data/adjustments.py` produces local total-return prices with one deterministic
algorithm. The system does not incrementally splice provider-adjusted history.

Total-return prices serve signals only; execution and valuation require explicit
raw Open/Close. `execution/accounting.py` shares corporate actions, NAV and fill
accounting; `execution/budget.py` shares basket budgets including costs. Unpaid
dividends enter NAV, not buying power. Date-only payments transfer to cash at the payment-date close and are usable next session.
Immutable evidence/revisions bind entitlement and source-document hashes; restatements belong only to new research or read-only shadow accounts.
Unknown cost basis remains unknown. Memory and database repositories persist
separately with account version checks and transactions. Official prior closes
live in `paper_account_closes`; independent halt reasons project to legacy `risk_state`.

`FrozenRuntimeManifest` binds complete economic configuration, source content,
installed dependencies, protocol and research data identity. New trusted market
data can advance without back-signing old identities or experiments.
`validation_runs` starts at actual phase commencement; event and database receipt
timestamps both gate evidence. `summary_json` preserves complete versioned metrics;
whole experiments commit atomically. Missing coverage, admission or current runtime
identity excludes results from valid comparisons while preserving history.
See the [remediation record](docs/remediation_status_en.md) for interfaces and verification.

#### 4.2.1 Security Distributions and Versioned Economic Inputs

Raw verification continues to handle only original provider evidence. `load_economic_view`
provides common economic inputs for research, signals, backtests, paper, recovery and the mirror.
`EconomicDataView` binds raw sources, immutable evidence revisions, normalized actions, support
prices and a knowledge cutoff. Unknown view versions or missing required support prices block use.

`economic_evidence` separately stores `SECURITY_DISTRIBUTION`, `PRICE_BASIS` and account-claim-bound
`SECURITY_CASH_SUBSTITUTION`. Distribution
event identity excludes mutable amounts. Each provider convention has its own revision identity,
while `terms.event_id` references the common distribution. Actual `recorded_at` comes from the
system clock and is bound by `record_hash`; older unsealed records are not back-signed. A `DRAFT`
can request support data but cannot normalize an action or resolve a QA block. Later evidence
produces `RESTATED_RESEARCH` and cannot enter an earlier prospective information set. Provider
conversion rules must bind specific raw records and documents, never fitted price ratios.
QA retains separate counts of raw, explained and remaining blocks.

The XLF ex-date signal uses only that day's known XLF close and XLRE entitlement value, never
future opens or delivery prices. XLRE support covers the entitlement, holdings and necessary ADV
windows; it does not participate in rankings or determine the global research start. Dividend
payment evidence also binds to the economic view, preventing a provider alias from creating both
a security entitlement and fictitious cash.

#### 4.2.2 Security Receivables, Delivery and Cost Basis

Shared accounting retains `SecurityReceivable`, `SecurityDelivery`, sellable quantities and cost-basis states:

```text
NAV = holdings value + settled cash + net trade settlements + dividend receivables + security receivables value
```

Pre-ex-date holdings determine entitlement. Ex-date sellers keep their rights; new buyers receive
none. Security receivables use trusted recipient prices for valuation and risk, but add neither
buying power nor sellable quantity. Delivery at the same price preserves NAV. Date-only delivery
occurs at the delivery-date close and becomes sellable next NYSE session; non-session dates map
to the next NYSE close. Existing sellable shares are unaffected by a new receipt. Unconfirmed
fractions remain receivable. Cash substitution requires explicit amounts, dates and account-claim
evidence. Further recipient corporate actions while delivery is pending explicitly block as dependencies.

`CORPORATE_ACTION_ALLOCATION_PENDING` is separate from ordinary missing cost basis. Buying more
cannot overwrite the unknown basis; a new purchase after selling completely flat can establish
known cost. Actual cash, quantities and fees remain recorded. Unknown-basis sell P/L stays null;
complete win-rate and profit-factor statistics disclose insufficient coverage instead of dropping
unknown trades. Actions, delivery, valuation, risk and liquidation drafts share account version
checks and transactions.

### 4.3 Quality Gate

An actionable snapshot must satisfy all of the following:

- Staleness is zero relative to the latest completed NYSE session. One stale
  session permits diagnostics only; two or more sessions block.
- After split normalization, cross-source close differences above 5 bp warn and
  differences above 20 bp block.
- Missing or conflicting dividends and splits block.
- An ETF daily absolute return above 10% requires confirmation from a second
  source or a corporate action.
- Raw, content, adjudication hashes, and quality status must be mutually
  consistent.

`TrustedMarketDataLoader.load(require_actionable=True)` fails closed by
default. Only data-quality diagnostics may explicitly pass
`require_actionable=False`.

### 4.4 Data Adjudication

`DataQualityDecision` is immutable and binds at least:

- source snapshot ID and raw-data SHA-256;
- exact issue fingerprint, issue code, ticker, and date range;
- normalization rule, official evidence URI, rationale, operator, and time.

Adjudication never modifies the source snapshot. The system creates a new
derived snapshot and incorporates `decision_set_hash` into its content identity.
A provider-value or raw-hash change automatically invalidates an old decision.
Whole-ticker, all-history, or global 20 bp threshold exemptions are unsupported.

Adjudication and inheritance CLIs restore actual configuration from the snapshot input contract,
instead of replacing historical thresholds with default `Config`. New evidence and decisions create
new economic/derived identities; old raw hashes, approvals and experiments are not silently rewritten or renewed.

## 5. ETF Universe, Strategy, and Backtest

### 5.1 ETF Universe

The initial candidate pool contains 25 ETFs: 24 risky ETFs plus the cash ETF
`BIL`. Risky ETFs span US equities, international equities, bonds, physical and
alternative assets, and sectors.

At each historical point, a risky ETF must have:

- at least 756 trading sessions;
- 60-day median dollar volume of at least USD 25 million;
- a price of at least USD 5;
- at least 98% data completeness;
- confirmed non-leveraged and non-inverse status.

A `UniverseVersion` is created as a `draft` and approved manually through a
separate command. Quarterly changes affect the future only and are never
backfilled. Because `historical_universe_integrity=false`, historical results
may be described only as `CURRENT_UNIVERSE_BACKCAST`.

### 5.2 Core Strategy

The formal strategy is a monthly long-only rotation:

- 20/60/120-day momentum and low-volatility factors rank assets;
- weighted raw momentum must be positive;
- select up to the top three, four, or five risky ETFs according to the candidate parameters; `bear_high_vol` further limits selection to two;
- target volatility is 8%, 10%, or 12%;
- normalize raw scores once and remove weights below 10%, without replacement or renormalization;
- apply defensive cash, cap each risky asset at 35%, then scale the actual portfolio down for volatility;
- scaled weights may be below 10%. Residual funds go to BIL with valid price and 60-session ADV, otherwise `CASH_USD`;
- sample covariance is the default risk model.

Daily and weekly frequencies may be explored but must remain
`exploratory_only` and cannot enter formal admission rankings.

### 5.3 Backtest Event Order

```text
After the close on T: compute features, regime, and target weights
Open on T+1: fill at raw Open plus costs
Close on T+1: value shares and allow weights to drift naturally
Next NYSE session after the fill: complete US-equity T+1 settlement and update the three cash balances
```

A missing T+1 Open, active-holding price, or BIL return in a validation window
blocks the run. The engine does not fall back to Close or fill missing returns
with zero. The ledger retains fractional shares, dollar cash, unsettled
proceeds, trading costs, and order-level audit evidence.

Research costs use 2/7/20 bp scenarios. Impact is continuous: `10bp × sqrt(notional/ADV/0.001)`,
and orders above 1% ADV are blocked. Risk-off transactions use at least the
20 bp cost scenario.

### 5.4 Risk Controls

The following recovery requirements apply to persisted local accounts, using default thresholds:

- 15% drawdown from formal-close high water: account-level T+1 liquidation. Recovery requires the earliest allowed month-end formal close, independent reconciliation and human authorization before a new signal.
- 5% daily-loss and drift halts cancel every buy while retaining trusted sells. Daily-loss recovery is manual and no earlier than the next session.
- Risky-position drift above 35% warns; above 40% requires manual review.
- Negative cash, margin, shorts, unknown positions, account discrepancies,
  stale data, and orders above ADV limits all fail closed.

The 15% level is a trigger, not a loss guarantee. Gaps and slippage may produce
a larger realized drawdown.
Historical backtests use a protocol-defined month-end recovery proxy, and a daily-loss halt
allows signals prepared after that session's close for the next session. These research
assumptions do not establish reconciliation or human recovery evidence for a real account.

## 6. Research Governance and Admission

`ResearchPolicy` separately fixes economic rules, admission thresholds and the research
family, and requires prior human approval. `ResearchProtocol` binds the approved policy
version and hash, plus the code commit, snapshot, universe, parameter grid, costs, fold
dates, benchmarks and selection rules. An unbound protocol template cannot start formal
admission or freeze a strategy. The core grid is fixed:

```text
5 factor-weight sets x 3 top_n values x 3 target-volatility values x 3 regimes = 135 candidates
```

Nested expanding windows require at least five years of training history and a
12-month outer test window. Every fold recomputes features, parameters,
portfolio, and risk model. Final candidate results, failures, and interrupted
states are persisted to `AdmissionRun` and `ParameterTrial`.

The core-strategy lifecycle follows; admission start and freezing both revalidate the approved research policy:

```mermaid
stateDiagram-v2
    [*] --> DraftUniverse
    DraftUniverse --> ApprovedUniverse: Manual approval
    ApprovedUniverse --> DraftStrategy: Bind snapshot and protocol
    DraftStrategy --> RunningAdmission: Run the fixed 135 candidates
    RunningAdmission --> Rejected: Gate failure
    RunningAdmission --> Failed: Runtime failure
    RunningAdmission --> Admitted: Every gate passes
    Admitted --> FrozenStrategy: Explicit human approval and freeze
    FrozenStrategy --> LocalSimulation: Initialize account and start actual validation stage
```

Before a strategy can be frozen, the database must contain:

- an actionable immutable snapshot;
- an approved universe;
- an immutable research policy approved in advance and matching the protocol;
- a complete terminal `AdmissionRun`;
- the complete unique final candidate set specified by the protocol: 135 for the core strategy;
- every admission gate explicitly true, plus a `FrozenRuntimeManifest` verified against current code and dependency identity.

Dynamic-factor risk extensions use a separate protocol: a frozen sample-covariance core
parent, six fixed candidates and an independent holdout after the core research cutoff.
The core's 135-candidate result cannot substitute for risk-extension admission.

Callers cannot supply a trusted `admissible=True` flag and cannot backdate the
local replay start time.

## 7. Signals, OMS, and Local Replay

### 7.1 SignalDecision

`SignalService` emits strategy, universe, and snapshot versions; signal and
data dates; generation time; next execution session; target and current
weights; dollar differences; estimated costs; data issues; and risk state.
An executable signal also binds the real account snapshot's identity, version, capture
time and NAV. Without an account snapshot, dollar differences and cost estimates remain unavailable.

Possible states:

- `DIAGNOSTIC`: an informal point in time, a display-only result or a missing account snapshot;
- `ACTIONABLE`: by default, from 20:30 ET on month-end T until strictly before 09:25 ET
  on T+1, with account checks and every governance gate passed;
- `BLOCKED`: data or governance evidence is incomplete;
- `HALTED`: the account risk state prohibits execution.

An unapproved cycle at or after the T+1 approval deadline becomes `MISSED` when the
relevant operation or expiry handler runs; orders cannot be fabricated afterward.
The window comes from frozen configuration; the times above are defaults.

Signals cannot be overwritten. An explicit successor revision for the same account,
strategy and session must reference the preceding revision, require unfinished orders
to be canceled and reject sessions with persisted fills. Superseded signals cannot execute.

### 7.2 Local REPLAY_OPEN

`PaperCycle` treats SQLite as its single source of truth. Its main state paths are:

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> DRAFTED
    DRAFTED --> APPROVED: Manual approval
    APPROVED --> FILLED: Raw T+1 Open replay
    FILLED --> RECONCILED
    RECONCILED --> COMPLETED
    PENDING --> MISSED: Approval deadline passes
    DRAFTED --> MISSED: Approval deadline passes
    APPROVED --> MISSED: Expiry handling after execution-session close
    PENDING --> CANCELED: Batch cancellation
    DRAFTED --> CANCELED: Batch cancellation
    APPROVED --> CANCELED: Cancellation or sell-only completion
    PENDING --> HALTED: Risk or reconciliation failure
    DRAFTED --> HALTED: Risk or reconciliation failure
    APPROVED --> HALTED: Risk or reconciliation failure
    FILLED --> HALTED: Risk or reconciliation failure
```

`OrderIntent` uses a stable client ID, while `ExecutionFill` uses an idempotent
broker execution ID. `PARTIAL` and `FILLED` depend only on cumulative persisted
fill quantities. Sells execute before buys; buys cannot exceed available cash;
margin, leverage, and shorts are prohibited.

The local fill price is the raw T+1 Open plus preregistered costs, not an
exchange match. Arrival quotes at 09:35, limit orders, five-minute cancellation,
real partial fills, and fractional-share routing require future broker-paper
validation.

Received support securities have a zero target at the next manually approved monthly rebalance;
risk halts can reduce them earlier. Before delivery, only trusted sellable holdings are reduced and
approved quantities remain fixed. Later receipts create a new batch requiring new approval.
Completion of the current sell batch and an entirely cash account are separate states; remaining
security receivables prevent premature drawdown recovery.

### 7.3 Reconciliation, Incidents, and Alerts

Reconciliation covers position quantities; settled, unsettled, and available
cash; the NAV identity; fills; commissions; unknown positions; and open orders.

The financial transaction only persists a `RiskIncident`; an independent retry entry calls
Pushover with claim leases, at most five recorded attempts and bounded backoff. Failed
notifications stop automatic retries at the attempt limit. Notifications do not block
financial commits; a crash after sending may still cause duplicate notifications.
Receiving a notification does not mean the incident has been reconciled or recovered.

## 8. Storage Model

| Domain | Key entities | Identity and constraints |
|---|---|---|
| Data | `DatasetSnapshot`, `DataQualityDecision` | Content, raw-data, and decision-set hashes |
| Economic evidence | `economic_evidence` | Separate event/provider revision chains, documents, human status and actual-receipt digest |
| Economic view | `DatasetSnapshot.economic_evidence_json` | Raw identity, evidence revisions, support prices, knowledge cutoff and view hash |
| Universe | `UniverseVersion` | Immutable version; draft and manual approval are separate |
| Research | `StrategyVersion`, `AdmissionRun`, `ParameterTrial` | Foreign keys, terminal state and complete protocol candidate set: 135 core, six risk-extension candidates |
| Signal | `SignalDecision`, `PaperCycle` | Signal unique by environment + strategy + session + account + revision; cycle unique by signal_decision_id |
| Execution | `OrderIntent`, `ExecutionFill` | Idempotent client-order and execution IDs |
| Account | `PaperAccount`, `PaperCashMovement` | Optimistic version and T+1 settlement key |
| Control | `Reconciliation`, `RiskIncident` | Bound account, cycle, order, and recovery authorization |
| Payment evidence | `payment_evidence` | Entitlement/document hashes, actual receipt time and revision/revocation lineage |
| Research policy | `research_policies` | Immutable economics, separate approval, families and cross-protocol attempts |
| Account exits | `risk_liquidation_batches`, `execution_batch_events` | Account/risk-event identity, atomic batch operations and actual residual positions |

The incremental migration chain is `9e5c7b3d1a20 → af6d8c4e2b31 → b18e7c9f3a42`.
See the [fourth record](docs/remediation_round4_en.md) for actual database upgrades; code head cannot
substitute for `alembic current`. Legacy `market_data` and experiment
tables remain for audit, but old experiments without a trusted snapshot
reference are marked `invalid_data_v1`. SQLite is the only database backend for
which the full migration and recovery path has been validated.

## 9. Entry Points and Deployment Boundaries

| Entry point | Role |
|---|---|
| `Open Quant Dashboard.cmd` | Formal Streamlit research entry point |
| `streamlit_dashboard_db_v1_1_save_experiment.py` | Formal Dashboard implementation |
| `scripts.build_trusted_snapshot` | Build a dual-source snapshot |
| `scripts.record_data_quality_decision` | Record a narrow data-quality decision |
| `scripts.export_snapshot_issues` | Read-only export of issues, raw context and grouped counts |
| `scripts.import_economic_evidence` | Check document hashes and import immutable evidence, defaulting to draft |
| `scripts.requalify_snapshot` | Bind economic/payment evidence at a knowledge cutoff and create a new assessment |
| `scripts.run_core_admission` | Sole core-admission entry point |
| `scripts.paper_cycle` | Idempotent local replay CLI |
| `Open Robinhood Mirror.cmd` | Independent read-only position mirror |

`main.py`, `main_with_db.py`, `streamlit_dashboard_db.py`, and `DNU/` are legacy
compatibility paths. They cannot serve as admission or order entry points.

Runtime modes:

| Mode | Broker connection | Real submission | Current availability |
|---|---:|---:|---|
| `PERSONAL_RESEARCH` | No | No | Default mode |
| `BROKER_PAPER` | Yes | No | Not integrated or validated |
| `MANUAL_LIVE` | Yes | Yes | Not admitted; requires per-order manual approval |

## 10. ETF Universe Lab Boundaries

The separate workspace reads latest information through `search/get_profile/get_quote`, initially
implemented by yfinance. An isolated exploration loader reuses raw bars, corporate actions, QA and
immutable snapshots without registering formal universes. `simulation_universe_drafts` stores
revisioned editing state; `universe_comparisons` stores immutable inputs, the shared snapshot, full
scenario plan, execution token and terminal states. Details reuse experiment/NAV/trade tables. An
experiment and its scenario completion commit in one version-checked transaction; there is no second
ledger or task queue.

Exploratory purpose is bound into dataset identity and experiment storage. Repositories enforce
non-admissibility; formal research, signals and execution share purpose guards. Restated research
retains its existing specific rules and is not automatically reclassified as exploration. Simulation
declarations do not update formal security classification. Universe approval stores independently
reviewed classification evidence. Formal protocols resolve actual approved members, rules and dates;
registration and freezing check them again. Migration `8d4b6a2c9e10` requires forward repair after new evidence exists.

## 11. Remediation Baseline and Operating Boundaries

Pre-round baseline: local `quant_research.db` verified on 2026-09-29 ET (not current additions or other deployments):

- Working database and migration head both equal `9e5c7b3d1a20`; every old table retains its old-column content and row count after upgrade.
- Old snapshots 1–5 remain BLOCKED. Raw-hash verification fails for 1–3, so they cannot be reissued as trusted results.
- New assessment 6 of source 4 binds actual UV-001 inputs and QA v4 but is BLOCKED: 7,491 unresolved/unreviewed issues, zero accepted and zero rejected. It inherits no old adjudication.
- Derived snapshot 5 and its historical 706-issue report remain preserved, outside current verified adjudication statistics. Unknown legacy contracts cannot be supplemented with defaults.
- Market data still ends on 2026-07-17; the expected session is 2026-09-29.
- UV-001 is draft and historical-universe integrity remains false. Policies, payment evidence, frozen strategies, admission runs, replay accounts and fills remain absent.
- Eleven invalid old experiments and 16,166 legacy orders remain preserved; they cannot represent v3 order_intents or actual execution.

The baseline reported `ready_for_live=false`. Current collection, migrations, regressions and
unmet acceptance conditions belong in the [fourth record](docs/remediation_round4_en.md).
Pending evidence and local replay cannot be promoted to live admission.

### Third-Round Input and Execution Boundaries

`data_ingestion_attempts` retains compressed typed invalid responses, request contracts, digests and diagnostics; snapshots reference complete contracts and capture IDs. Unknown legacy fields remain NULL. Normal snapshots and quarantine captures remain separate; rejected rows cannot enter research by weakened keys.

Account baselines share one versioned encoder. New fill entry points share atomic accounting and NYSE/T+1 checks. Missing prior close blocks added risk while verified high-water evidence permits drawdown reductions; independent hard locks remain. Approved SELL quantities stay fixed and account liquidation follows completion/cancellation of monthly residual sells. `execution_restriction_reason` denotes sell-only limits, while `execution_skip_reason` denotes actual rejection.

Dashboard/CLI share an experiment service and one loader. Notification claims recheck backoff, limits and scope; independent dispatch needs no successful manifest load. See [third remediation](docs/remediation_round3_en.md) and [operations](docs/round3_recovery_en.md) for migrations and recovery.
