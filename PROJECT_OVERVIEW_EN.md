# Quant System v3 Project Overview

Language: [中文](PROJECT_OVERVIEW.md) | English

Last updated: 2026-12-12

See the [second remediation record](docs/remediation_round2_en.md) for economic and execution fixes,
and the [ETF Universe Lab delivery record](docs/universe_lab_delivery_en.md) for universe features
and validation results. Tests do not grant strategy admission.

See the [third remediation record](docs/remediation_round3_en.md) for safe execution, input evidence and maintenance boundaries.
The fourth round addresses XLF distributions, snapshot evidence and safe exits; see the
[fourth record](docs/remediation_round4_en.md) for progress and external gates.

[Round five](docs/remediation_round5_en.md) supports read-only historical diagnostics that
rebuild windows and isolate blockers. Snapshot 8 retains 7,459 unresolved full-history issues.
Seven two-source blocks and one BIL entitlement dispute stop real scoring from 2018 onward.
Formal research still requires qualified data, payment evidence and human approval.
Paper execution also needs a frozen version and qualifying current evidence.
Independent forward observation remains outstanding.

## Project Positioning

Quant System v3 is a single-user ETF asset-rotation research platform. It puts
data quality, backtesting, parameter admission, risk control, and simulated
execution into one auditable chain designed to answer four questions:

1. Which code, data, and ETF-universe versions support a strategy conclusion?
2. Within which training and validation boundaries were parameters selected,
   and was future data ever visible?
3. Do returns include realistic costs, cash, settlement, and risk constraints?
4. Does the system refuse to proceed when data, account, or execution evidence
   is incomplete?

The project is currently a personal research tool. It is not an automated
trading bot and has not been admitted for live trading.

## Strategy Outline

- Research universe: 24 risky ETFs plus the cash ETF `BIL`; internal cash is
  represented by `CASH_USD`.
- `XLRE` received through the XLF distribution is a support security. It does not
  automatically join the candidate universe or move the historical research start.
- Asset coverage: US large-, mid-, and small-cap equities; international
  equities; government and credit bonds; gold, commodities, REITs, and sector
  ETFs.
- Core signal: 20/60/120-day momentum and low-volatility ranking, with weighted
  raw momentum required to be positive.
- Rebalancing: formal candidates are monthly. Signals are calculated after the
  close on T and executed at the raw open on T+1.
- Portfolio: select at most three, four, or five ETFs according to the candidate parameters,
  with at most two in the `bear_high_vol` regime; target 8%, 10%, or 12% volatility.
  The 10% floor applies only to raw normalized risk weights; defensive allocation
  precedes the 35% cap and downward volatility scaling. Scaled weights may be below 10%.
  Residual capital goes to available `BIL` or `CASH_USD`.
- Regime: VIX and long-term trend determine defensive, baseline, or slow-risk
  allocation.
- Baseline risk model: sample covariance. The dynamic-factor model requires a
  separate admission after the core strategy is frozen.
- Research costs: 2/7/20 bp scenarios, continuous `10bp × sqrt(notional/ADV/0.001)` impact, and a
  hard block above 1% ADV.

These dimensions form a fixed grid of 135 core candidates. The system does not
permit unlimited searches for the “optimal parameters” after results are known.

## Problems the Platform Addresses

### 1. Trusted Data

The system stores raw provider OHLCV, dividends, splits, security metadata, and
revision history, then reconstructs total-return prices locally with a fixed
algorithm. Tiingo/Yahoo ETF differences and CBOE/FRED VIX differences pass
through a unified quality gate.

Security distributions and provider price conventions require separate evidence.
Raw sources retain their old hashes; formal economic inputs use a view bound to evidence
revisions, support prices and a knowledge cutoff. Public-document drafts cannot become
adjudications automatically, and price ratios cannot justify conversion rules. Later evidence
produces `RESTATED_RESEARCH`, without acquiring earlier prospective status.

A data-quality decision may address only one exact issue fingerprint and must
bind the raw snapshot and hash. Source snapshots are never modified; a new
derived snapshot is created after adjudication. Any unresolved blocking issue
continues to prevent admission and orders.

### 2. Trustworthy Backtesting

The backtest uses a share-and-cash ledger and does not assume free daily
rebalancing. Signals and fills are separated by at least one market session.
The engine fails closed when a T+1 Open, an active holding's price, or the BIL
benchmark is missing. Trading costs, slippage, impact, operating cash, and T+1
settlement all enter the ledger.

### 3. Research Governance

The research policy must be manually approved first. The formal protocol binds its version and hash,
then locks the code commit, data snapshot, universe version,
candidate parameters, cost scenarios, fold dates, benchmarks, and selection
rules. Admission uses at least five years of training history and 12-month
outer test windows. Results for all 135 candidates must be retained. A
`StrategyVersion` can be frozen only after its `AdmissionRun` passes every gate
and a human explicitly approves it. Passing research does not start observation.

### 4. Simulated Execution and Risk Control

Local `REPLAY_OPEN` stores immutable signals, manual approvals, orders, fills,
accounts, settlements, reconciliations, and incident state in SQLite. Stable
cycle, order, and execution IDs prevent duplicate fills after restart.

A 15% drawdown from formal-close high water can trigger at any trusted valuation
and creates an account-level draft for the next session. Recovery requires the
earliest allowed month-end formal close, independent reconciliation and human
authorization, then a signal for next-session execution. Daily-loss/drift halts
cancel all buys while permitting trusted reduction sells. Daily-loss recovery is
no earlier than the next session and remains manual.

Security receivables enter NAV and risk exposure, but cannot be spent or sold. Delivery
transfers only evidenced quantities to holdings. Halts first reduce trusted sellable positions;
later deliveries require newly approved exit orders. A completed sell batch does not mean the
account is entirely cash. Pending corporate-action cost allocation allows trusted cash, quantities
and valuation to continue, while affected P/L and complete win-rate/profit-factor statistics
remain insufficient.

## Current Maturity

| Stage | Objective | Current state |
|---|---|---|
| Trusted data | A reproducible actionable snapshot | **Blocked**: all six baseline snapshots were `BLOCKED`; new collection and pending evidence do not automatically authorize admission |
| Trustworthy backtest | T+1, cash, cost, and look-ahead tests pass | Implemented; historical validation is recorded in delivery records, while the trusted-data gate remains blocked |
| Historical admission | Complete the fixed 135-candidate run | Not started |
| Prospective local replay | Post-freeze out-of-sample records | Clock not started |
| Broker paper | Real quotes, orders, fills, and implementation shortfall | Not integrated |
| Small live account | USD 10,000 cash account with per-order manual approval | Not admitted; date cannot be determined |

Earlier remediation separates total-return signals from raw-price accounting and
adds dividend receivables, official closing baselines, and frozen runtime identity.
Continuous outer accounts validate the selection procedure, not an equivalent
independent holdout return for the final fixed strategy. See the
[remediation record](docs/remediation_status_en.md). External data, historical
universe, new samples, and broker evidence remain separate gates;
`CURRENT_UNIVERSE_BACKCAST` remains in effect.

Pre-round baseline: local `quant_research.db` verified on 2026-09-29 ET (not current additions or other deployments):

- Working database and migration head both equal `9e5c7b3d1a20`; every old table retains its old-column content and row count after upgrade.
- Old snapshots 1–5 remain BLOCKED. Raw-hash verification fails for 1–3, so they cannot be reissued as trusted results.
- New assessment 6 of source 4 binds actual UV-001 inputs and QA v4 but is BLOCKED: 7,491 unresolved/unreviewed issues, zero accepted and zero rejected. It inherits no old adjudication.
- Derived snapshot 5 and its historical 706-issue report remain preserved, outside current verified adjudication statistics. Unknown legacy contracts cannot be supplemented with defaults.
- Market data still ends on 2026-07-17; the expected session is 2026-09-29.
- UV-001 is draft and historical-universe integrity remains false. Policies, payment evidence, frozen strategies, admission runs, replay accounts and fills remain absent.
- Eleven invalid old experiments and 16,166 legacy orders remain preserved; they cannot represent v3 order_intents or actual execution.

September 30 collection produced snapshot 7: 7,463 raw, 0 explained and 7,465 remaining blocks;
common coverage ends September 29 and payment coverage is zero. The database is at
`b18e7c9f3a42`, and read-only readiness remains `ready_for_live=false`. See the [fourth record](docs/remediation_round4_en.md)
for current migrations, real collection and validation. Adding evidence or passing software tests
does not automatically change live eligibility.

The [November 13 reconciliation package](reports/data_reconciliation_2026-11-13/README_EN.md) records snapshot 8:
7,457 raw, 0 explained and 7,459 remaining blocks. ETFs reach November 13; both VIX sources end November 12.
All 32 opening-price cases remain blocked. The official workbook matches 1,084 payment candidates, but actual
payment evidence remains zero. Event-specific supplier rules and human review are outstanding. No strategy,
trading rule or admission threshold changed.

## Intended and Unsupported Uses

Suitable uses:

- Researching the financial rationale and robustness of ETF rotation.
- Validating data, backtest, admission, and risk-control engineering.
- Accumulating single-user local replay records after strategy freeze.
- Preserving auditable boundaries for future broker paper and manually
  approved live trading.

Unsupported or not yet implemented:

- Automatically connecting to a broker and submitting real orders.
- Intraday real-time market-data or news-event trading.
- Demonstrating real limit-order execution quality or a real 7 bp cost.
- Full after-tax return, wash-sale, or product-tax-feature simulation.
- Claiming a completely survivorship-bias-free ETF universe since 2006.

## Admission Roadmap

```text
Requalify data under current rules, resolve blocks, and verify payment evidence
  -> produce an actionable DatasetSnapshot
  -> manually approve the UniverseVersion
  -> manually approve a research policy and bind its version/hash in the protocol
  -> freeze the research protocol and run all 135 candidates
  -> AdmissionRun: ADMITTED or REJECTED
  -> explicitly approve and freeze an ADMITTED StrategyVersion
  -> explicitly start the PROSPECTIVE local replay clock
  -> at least 365 days / 12 rebalances / 30 broker-paper fills
  -> then evaluate a USD 10,000 manually approved live account
```

The default `HISTORICAL_REPLAY` does not start a prospective observation clock.
Local raw-open replay does not count toward the broker-paper fill threshold. A
live-money date must be determined by future evidence and cannot be inferred
from the engineering completion date.

## Project Principles

- Evidence before equity curves.
- Data and governance fail closed by default.
- Previously inspected history is never presented as genuinely unseen.
- Every parameter trial, including failed results, is retained.
- Simulation, broker paper, and live trading are three different evidence
  levels.
- Manual approval is an operating constraint and is not bypassed for
  automation convenience.
- Current historical results are pre-tax and labeled
  `CURRENT_UNIVERSE_BACKCAST`.

## ETF Candidate-Universe Exploration

The ETF Universe Lab supports fund discovery, saved simulation drafts, whole-universe and individual
addition/removal comparisons, and creation of unapproved formal drafts. It evaluates fixed strategy
parameters under changed membership without automatically selecting parameters or changing a runtime.
Free latest quotes are separate from historical execution prices. Results retain current-universe
backcast and evidence-limit labels; they are not independent out-of-sample, prospective-validation or
broker-fill evidence. New formal members still require classification review, new policy/protocol
research and human approval.

## Further Reading

- Usage and validation: [README](README_EN.md)
- Technical design: [Architecture](quant_system_architecture_overview_en.md)
- Operations: [upgrade and operations runbook](docs/upgrade_v3_runbook.md)
- Confirmed constraints:
  local `docs/personal_research_operating_profile.md` (Git-ignored)

This project is not investment, tax, or legal advice.
