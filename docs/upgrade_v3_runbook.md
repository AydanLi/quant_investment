# Quant System v3 runbook

Operational instructions checked against the implementation on 2026-09-28.
For the current economic model and research-policy workflow, see the
[second remediation record](remediation_round2_en.md) ([中文](remediation_round2.md));
the [first remediation record](remediation_status_en.md) ([中文](remediation_status.md))
retains its 2026-09-22 migration and acceptance evidence. The subsequent
[Universe Lab delivery](universe_lab_delivery_en.md) records migration `8d4b6a2c9e10`.

## 1. Security and setup

Examples using `python` assume the project's `.venv` is activated. Otherwise,
use `.\.venv\Scripts\python.exe` so commands use the validated dependencies.

- Never place Tiingo or broker credentials in source, `.env.example`, command
  arguments, screenshots, logs, or research JSON.
- Run `.\.venv\Scripts\python.exe -m alembic upgrade head` before building a
  trusted snapshot.
- Use `.\.venv\Scripts\python.exe -m scripts.validate_data_sources` for a
  non-persistent entitlement smoke test. It reads the token with a hidden prompt
  when the environment variable is absent.
- Use `.\.venv\Scripts\python.exe -m scripts.build_trusted_snapshot` only after
  the smoke test. For VIX delivery checks run `python -m scripts.probe_vix --log .runtime/vix.jsonl`.
  The builder checks coverage before credentials and checks the deadline again before ETF
  collection. A failed preflight creates no snapshot. Use `--end` for historical coverage.
  External acquisition rejects clock overrides. A blocked snapshot is retained for audit
  but cannot generate an order. See the [fifth record](remediation_round5_en.md).
- A provider HTTP 429 exits with `provider_rate_limit`; wait for the documented
  provider quota reset and rerun. Do not rotate credentials, silently switch to
  Yahoo, or treat an incomplete fetch as a trusted snapshot.
- Tiingo's [pricing page](https://www.tiingo.com/about/pricing), checked on
  2026-09-28, lists 50 requests per hour for the free plan. The default
  25-symbol snapshot needs 25 authenticated history requests before retries;
  metadata comes from the daily `supported_tickers.zip` bulk catalog instead
  of per-symbol API calls. The local provider counts authenticated attempts,
  including retries, against a 50-request budget per provider instance. It
  neither shares usage across processes nor resets its counter hourly; this
  preflight is not an account-wide quota tracker. Observe the provider's
  [published reset rules](https://www.tiingo.com/documentation/general) and 429
  responses, including usage by the smoke test and other processes.

## 2. Data incident workflow

1. Stop signal/order generation when the snapshot is blocked.
2. Record provider, ticker, date, raw values, retrieval time and issue code.
3. Check the primary authoritative source and an independent source. Normalize
   each vendor's documented split basis before comparing historical prices or
   per-share distributions; retain the original rows unchanged. Do not
   overwrite the original provider row.
4. Wait for a provider correction or record a narrow, immutable decision with
   `scripts.record_data_quality_decision`. A decision must bind the exact issue
   fingerprint, source snapshot, raw-data hash, ticker/date range, official
   evidence, reason, operator, and timestamp. Whole-ticker and whole-history
   exemptions are prohibited.
5. Run `scripts.materialize_adjudicated_snapshot` to create a derived immutable
   snapshot. The source snapshot is never changed. If raw values or hashes
   change, the old decision does not apply. Any unresolved blocking issue keeps
   the derived snapshot `BLOCKED`; only a fully reproducible result may become
   `TRUSTED_WITH_EXCEPTIONS`.

The 2026-07-17 smoke test found a real discrepancy: official CBOE VIX close was
17.76 for 2026-02-06 while Yahoo reported 20.37. From 2026-07-19 onward, VIX is
validated against FRED `VIXCLS`, whose documented underlying source is CBOE.
This gives a separate official publication path but not an independently
calculated index. Yahoo remains the ETF validation source and is no longer used
as the blocking VIX source. CBOE/FRED differences still use the same 5 bp
warning and 20 bp blocking thresholds; no discrepancy is silently suppressed.

## 3. Research sequence

1. Build an actionable dataset snapshot and approve its universe version.
2. Create the immutable 135-candidate protocol template with
   `scripts.create_research_protocol`, supplying `--version`, `--code-commit`,
   `--dataset-snapshot-id`, `--universe-version` and a new `--output` path
   (`.\.venv\Scripts\python.exe -m scripts.create_research_protocol --help`).
   Without `--policy-version`, this is only a non-executable template. Register
   it with `python -m scripts.research_policy create --version <policy-version>
   --protocol <template.json>`. After independent human review, approve it with
   `python -m scripts.research_policy approve --version <policy-version>
   --approved-by <operator>`. Generate a new protocol file with the same
   research inputs and `--policy-version <policy-version>`; existing protocol
   files cannot be overwritten. Use the same database throughout.
3. Run the single core-admission entry point:

   `.\.venv\Scripts\python.exe -m scripts.run_core_admission`
   `--protocol <protocol.json> --strategy-version <version>`

   Treat the run as incomplete unless it reaches a terminal `AdmissionRun` and
   persists all 135 unique final candidate outcomes, including failures.
4. A passing run records research evidence without automatically granting human
   approval or freezing the runtime. Review it, then explicitly run
   `python -m scripts.approve_strategy_version --version <version>`
   `--admission-run-id <id> --approved-by <operator>`. This records human approval
   and freezes the runtime, but does not start observation.
5. Register and approve a separate risk policy before evaluating the six
   risk-model candidates on data untouched by core selection. First run the
   following command with an additional `--write-protocol <risk-template.json>`
   instead of `--policy-version`; it writes the template without evaluating
   the holdout. Register that template with `scripts.research_policy create`
   and obtain its separate human `approve` step as above. Then run:

   `.\.venv\Scripts\python.exe -m scripts.validate_dynamic_factor_model`
   `--snapshot-id <id> --strategy-version <frozen-parent-version>`
   `--candidate-version <new-child-version> --holdout-start <YYYY-MM-DD>`
   `--policy-version <approved-risk-policy-version>`

   This requires three complete post-core outer windows and a reserved final
   252-session holdout. It persists candidate and failure outcomes; only a
   passing child can be frozen. `--diagnostic-only` never grants admission.
   Insufficient untouched data retains sample covariance. The core continuous
   walk-forward result validates its selection procedure, not independent
   fixed-parameter performance for the final winner.
6. Keep sample covariance unless a selected candidate is persisted as admitted
   for the frozen strategy version.
7. Initialize the local paper account using the verified frozen runtime with
   `python -m scripts.paper_cycle --strategy-version <version>
   --account-ref <account> init-account --observation-mode <mode> --execution-snapshot-id <id>`.
   Provide an independent execution snapshot when research uses restated data.
   A missing execution binding, mismatched account revision or a legacy cycle lacking a
   verified signal must halt for reconciliation. Do not edit records to resume a cycle.
   Choose `HISTORICAL_REPLAY` (the default) for retrospective replay, or
   `PROSPECTIVE` for forward observation; an active validation run's mode
   cannot be changed. Historical replay does not count toward prospective
   admission, and prospective evidence still checks actual receipt times.
   Initialization starts a persisted validation stage at the actual current
   time, separately for each account. Freezing a strategy does not start this
   clock. Local replay does not count as broker-paper validation.

Any change to the seed pool, filter rules, parameter grid, signal, cost formula,
or execution method requires a new strategy version and a new 12-month paper
period. Economic coefficients are also frozen: changing them requires new
research, acceptance and human approval. Source and dependency identity changes
invalidate the old runtime; ordinary new trusted daily data does not.

## 4. Local simulation operating flow

The local `REPLAY_OPEN` simulator is a persistent research replay, not broker
paper. It intentionally uses the trusted T+1 raw open plus preregistered costs;
it does not claim that a real 09:35 limit order would fill there.

- Non-month-end allocation signals are diagnostic only. Daily accounting,
  formal closes, risk checks, reconciliation and governed liquidation remain
  available outside the monthly allocation cycle.
- Month-end from 20:30 ET until strictly before T+1 09:25 ET: require zero staleness, an
  actionable snapshot, approved compatible universe, admitted/frozen strategy,
  started local clock, and normal/reviewable account state. The catch-up window
  exists for a workstation that was off overnight.
- Before T+1 09:25 ET: persist the immutable decision and draft; a human must
  approve every order. At or after 09:25, a relevant execution or expiry
  operation marks an unapproved cycle `MISSED`; it must never be backdated.
- After the T+1 raw open is published: replay each approved order once, derive
  `PARTIAL/FILLED` only from persisted fills, update quantities, cash and
  non-spendable dividend receivables, and create T+1 settlement entries.
- Reconcile positions, settled/unsettled/available cash, NAV, fees, fills and
  unfinished orders. A restart reuses the same cycle and execution IDs and
  cannot duplicate a fill.
- Run the idempotent CLI with `python -m scripts.paper_cycle --help`; use Windows
  Task Scheduler for invocation. No always-on scheduler service is required.

`replay-open`, `replay-liquidation-open`, `replay-account-liquidation`,
`process-actions`, `value-account`, `record-close`, `reconcile-account` and
`reconcile-halt` require `--snapshot-id`. Raw prices must
match that snapshot. Process ex-date ownership before opening trades; unknown
payment evidence leaves dividends receivable. If execution-day actions change
the approved baseline, book the real entitlement, cancel the remaining old
orders, and obtain a new governed decision and approval. Do not rescale approved
quantities. Preflight the whole basket before its first fill; a restart retains
already completed fills and checks only the remainder.

Record each official close with its source and receipt time. Missing the exact
previous session's close blocks added risk; an older close is not a substitute.
Keep computable drawdown checks and trusted risk-reducing sales available.
Post-close daily snapshots can support local open replay, but their fills are
excluded from prospective evidence when that information arrived after the fill.

A future broker-paper implementation will separately enforce arrival
bid/ask/mid capture, 09:35 limits, five-minute cancellation, second approval for
20-to-40 bp repricing, and ten-minute partial-fill review. Those controls are
not validated by local raw-open replay.

## 5. Halt and recovery

| Trigger | Immediate action | Earliest recovery |
|---|---|---|
| Drawdown at least 15% | cancel buys, freeze risk orders, draft liquidation to `CASH_USD` | next monthly rebalance after reconciliation, incident report and human authorization |
| Daily loss at least 5% | temporary halt, no automatic liquidation | next NYSE session after dual-source confirmation and full account reconciliation |
| Stale/conflicting data | block signal and orders | new consistent immutable snapshot |
| Account mismatch over `max($5, 5 bp NAV)`, negative cash, leverage, short or unknown holding | cancel new orders and lock account | zero difference, no open orders, incident confirmation |
| Spread over 20 bp, order over 1% ADV, reject/duplicate, stale partial fill | stop affected orders | human quote/order review and new approved draft |
| Non-finite/negative targets, weights not summing to 100%, or a risk-asset target above 35% | block | valid target after full pre-trade checks |
| Live drift above 40% | block new buys; permit reviewed risk-reducing sells | reviewed target and account reconciliation |

Every incident must retain trigger value, realized outcome, snapshots, operator,
timestamps and recovery authorization.

The 10% minimum filters normalized risk scores before defensive allocation and
volatility scaling. Final risk positions may validly be below 10%; BIL and
`CASH_USD` are exempt from the 35% risk-asset cap. Broker quote/spread and
order-message controls in the table require evidence unavailable to local
raw-open replay.

Halt reasons coexist. `authorize-recovery --clear-reason` explicitly chooses
daily-loss, drawdown or reconciliation recovery after the corresponding
evidence checks; clearing one reason never clears another restriction.
Account-level `approve-account-liquidation`, `redraft-account-liquidation`
and `replay-account-liquidation` use `--liquidation-batch-id` and do not require
a monthly signal. Complete and reconcile that batch before governed recovery.

## 6. Simulation and future broker gates

The active configuration is `PERSONAL_RESEARCH`: external broker connectivity
and live submission are both disabled. The local coordinator persists linked
decision, cycle, order, fill, account, settlement, reconciliation and incident
records and has restart-idempotency tests. Its clock still cannot start until
the current database has an actionable snapshot, complete admitted run and
frozen strategy. An external paper adapter requires the separate
`BROKER_PAPER` mode and an explicit connectivity switch.
Future live use requires `MANUAL_LIVE` plus both connectivity and
live-submission switches; every order still needs individual human approval.

Do not enable any IBKR method until the missing account, permission, market
data, commission, fractional-order, and TWS/Gateway inputs are supplied and
tested in broker paper. Broker-paper admission requires 12 months, 12 completed
rebalances and at least 30 fills. The first live review is for a $10,000 cash
account, fractional orders only when explicitly supported, no margin, leverage,
shorting, or automatic order approval.

The local Pushover sender reads `PUSHOVER_APP_TOKEN` and
`PUSHOVER_USER_KEY` from the process environment; secrets must remain outside
version control. These CLIs do not automatically load `.env`. Financial
operations persist `RiskIncident` and its pending notification without making
a network request. Invoke or schedule the separate
`python -m scripts.paper_cycle --strategy-version <version> retry-notifications`
command for initial delivery and retries. It requires a valid frozen runtime,
claims pending notifications, and applies backoff with at most five attempts.
Incident records are idempotent, but a crash after network delivery can still
produce a duplicate alert. Dashboard state, structured logs, and database
records remain mandatory even when an alert is delivered.

Research reports remain pre-tax and must retain
`historical_universe_integrity=false`. IBKR, real-time market data, and news
analysis remain deferred in this operating phase.
