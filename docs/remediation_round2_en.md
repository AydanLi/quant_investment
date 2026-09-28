# Second remediation and acceptance record (2026-09-23)

Language: [中文](remediation_round2.md) | English

Baseline: `f98d2a3`; original database revision: `6b2e1d9a4f30`; incremental migration:
`7c3f2a0b5e41`. The baseline was measured again: **368 passed / 114.28 s**.
This document records software behavior, issue dispositions and validation. The
[first remediation record](remediation_status_en.md) remains a historical record.

## Economic and authorization boundaries

- US ETFs, long-only cash accounts and human approval remain mandatory. No broker was connected. `REPLAY_OPEN`, shadow restatements and automatic research recovery are not broker fills or prospective human approvals.
- Normalize raw risk scores once; remove weights below 10% without replacement or renormalization; apply defensive cash; cap each risk asset at 35%; estimate the actual capped portfolio's volatility and scale down only. Residual funds go to BIL only with valid price and 60-session ADV, otherwise `CASH_USD`.
- Sample covariance uses common valid observations within the latest 60 sessions, with at least 20 observations. Invalid estimates cannot return unscaled risk positions. Eligibility still requires observed history and quarterly freezing; listing dates cannot manufacture missing history.
- NAV remains positions plus settled cash plus net trade settlements plus dividend receivables. Date-only issuer payment evidence posts at the payment-date close and becomes available next session. Unknown payment dates remain receivables. Entitlements precede opening fills; payment follows at close.
- Impact is `10 bp × sqrt(notional / ADV / 0.001)`, with the existing 1% ADV cap. Commission is separate; slippage and impact enter execution price. The existing T+1 net settlement buying-power policy remains; broker-specific restrictions on individually settled funds have not been validated. BIL keeps the approved cost policy.
- High water updates only from funding and formal closes; intraday valuation still checks risk. Daily-loss/drift halts cancel all buys while retaining trusted sells. Drawdown liquidation sells every ETF, including BIL, to USD cash.
- Fixed-quantity paper approval and historical sizing after the opening price becomes known are different execution models. Shared accounting does not imply equal quantities after a gap.

## Disposition of all 48 findings

Every ID has the prefix `2026-09-23/`, distinct from prior audits. The report body
contains 8 S findings, 26 M findings and 14 suggestions: 48 total. Its introductory
“22 medium findings” is a counting error. A confirmed defect does not mean every
proposed remedy was accepted. External evidence remains a blocking requirement;
synthetic fixtures cannot satisfy it.

Test key: D=`test_round2_data.py`; E=`test_round2_execution.py`;
R=`test_round2_research.py`; A=`test_round2_accounting.py`;
S=`test_round2_signals.py` and `test_round2_signal_revisions.py`;
P=`test_round2_reporting.py`. All are in [tests](../tests).

| ID | Disposition | Implementation, rationale and acceptance evidence |
|---|---|---|
| S01 | Confirmed defect + external evidence | `data/payment_evidence.py` imports, revises and revokes issuer evidence; close posting in `execution/accounting.py`; D/A/shadow tests. No assumed T+5 date. Real documents remain outstanding. |
| S02 | Confirmed defect | `decision_dependencies.py` and `trusted_data.py` bind explicitly reusable decisions to dependencies and parents. Unrelated new bars preserve validity; relevant previous closes/actions/documents/QA/policy changes invalidate it; D. Legacy decisions are never retroactively signed. |
| S03 | Confirmed defect + retained rule | Shared eligibility and separate warmup/study boundaries in `features.py`, `universe_policy.py`, `core_evaluator.py` and `nested_walk_forward.py`; D/R. The 756 actual-observation requirement remains; listing dates do not replace bars. |
| S04 | Confirmed defect | `momentum_rotation.py` and `risk/engine.py` implement the ordered allocation pipeline and reject invalid covariance; R/dynamic-risk tests. |
| S05 | Confirmed defect | `policy.py` and governance bind approved immutable policies, derived research families/roles, attempts and holdout consumption; R. No policy was automatically approved. |
| S06 | Confirmed defect | Account-level liquidation, transactional formal close and sell-only exits in execution repository/paper service, independent of monthly signals; E. Halts cannot buy BIL. |
| S07 | Confirmed defect | Whole-basket preflight, terminal budget rejection, preserved partial fills and cancel/expire/redraft operations; E. Approved quantities remain immutable. |
| S08 | Confirmed defect | QA/adjustments reject illegal ex-dates, NaT and missing in-sample action bars; D. |
| M01 | Confirmed defect | Backtester initializes only the valid preceding month-end T+1 signal, uses cash for midmonth starts, and carries accounts/pending orders across windows; R/continuous-ledger tests. |
| M02 | Retained rule + confirmed defect | No new DSR, SPY excess-return or bootstrap numerical admission gate. Statistical diagnostics remain; risk neighborhoods and attempt records are corrected; risk/model admission and R. |
| M03 | Confirmed defect | CLI/service share complete gates; all candidates retain terminal states and failed denominators; all-cash candidates cannot win; R/admission CLI tests. Winner-only checking was rejected. |
| M04 | Confirmed defect | Formal signals bind account version, timestamp and NAV. Unknown accounts produce diagnostics with null amounts/costs; S. |
| M05 | Confirmed defect | Continuous month-end cutoff through next-session 09:25 window; centralized deadline belongs to runtime identity; S/execution tests. |
| M06 | Confirmed defect | Model-comparison windows are conditional diagnostics; independent risk admission requires data untouched by core selection; R/risk admission tests. |
| M07 | Confirmed defect | Missing BIL price/ADV routes to cash without moving the scoring start or inventing benchmark returns; R/backtest boundary tests. |
| M08 | Confirmed defect + retained rule | `ExecutionBlocked` records predictable capacity rejection and retains positions. Invalid data still stops the run; no default next-day chase; economic stress tests. |
| M09 | Confirmed defect | Drift halts allow trusted reductions and cancel every buy. Clearing one reason preserves the others; E/R. |
| M10 | Confirmed defect + retained rule | Continuous impact, signed shortfall and capacity-valid budget-search endpoints; A/stress tests. BIL cost policy remains; calibration never edits a frozen strategy automatically. |
| M11 | Retained rule | T+1 net buying power remains, with its limits stated here. Actual broker cash restrictions remain external evidence. |
| M12 | External evidence | Broker fractions, minimum orders, order types and fees remain unverified. No unapproved rebalance band or integer-lot economic rule was introduced. |
| M13 | Confirmed defect | Prospective deadlines use actual receipt time; historical replay is separate. Old unknown receipt times stay unknown; E. |
| M14 | Confirmed defect | Production calls shared pretrade verification. Local replay labels spreads unobserved and cannot establish execution quality; E/pretrade tests. |
| M15 | Confirmed defect | Reconciliation repair explanation, latest independent match and human recovery; independent locks coexist. Automatic historical recovery is explicitly a research proxy; E/R. |
| M16 | Confirmed defect + retained rule | Formal-close high water and basis, risk epochs, stressed liquidation costs and actual known ADV; E. Liquidating BIL to cash remains. No unapproved lifetime-drawdown gate was added. |
| M17 | Confirmed defect | Financial transactions only persist notifications. Independent delivery has bounded retries, backoff and claim leases; E. A crash after sending can still cause duplicate notification; network exactly-once is not promised. |
| M18 | Confirmed defect | Atomic cancel/expire/redraft, timezone-aware public timestamps and preserved missed opportunities; E. |
| M19 | Confirmed defect + external evidence | Include capital-gain distributions; corporate actions must mechanically explain extreme returns; D. No claim that most differences are false positives and no relaxed tolerances. |
| M20 | Confirmed defect | Closed provider intervals, action-fetch failure distinct from no actions, bounded retries and quota accounting; D. |
| M21 | Confirmed defect + rejected suggestions | Required NYSE VIX sessions, freshness at use time and versioned ns/us canonical hashing; D/S. No default secondary lag or rounding that conceals revisions. |
| M22 | Confirmed defect + retained rule | Shared eligibility and immutable metadata; D. Full-history review remains; this round does not introduce incremental retrieval that could miss vendor revisions. |
| M23 | Confirmed defect | Dashboard recomputes periods, retains restatement labels and attempts, removes performance ranking from recent experiments, and binds factor monitoring to trusted snapshots; P/bilingual tests. |
| M24 | Confirmed defect + retained rule | Mirror output separates rolling selector winners, final candidate development performance and holdout. The rolling gate uses actual per-window winners; mirror tests. It remains read-only and cannot authorize trades. |
| M25 | Confirmed defect + retained rule | Conditional historical bootstrap labels, source dates/block length/seed and sensitivity excluding the main sample's own contribution; P/Monte Carlo tests. Admission thresholds are unchanged. |
| M26 | Confirmed defect | Unavailable Git becomes an explanatory block. Commit, source hash and dirty status are distinct; R/readiness. Dirty status is diagnostic, not economic identity. |
| O01 | Confirmed defect + retained rule | Geometric RF conversion, at least two observations and rejection of invalid equity; P. Sharpe sample variance and Sortino lower partial moment retain their distinct definitions. |
| O02 | Confirmed defect + retained rule | Sell-order win rate, annualized two-sided turnover, approximate gross returns and frictionless benchmarks are explicit; reporter/P. Legacy query aliases remain; beta/IR additions are not substitutes for these fixes. |
| O03 | Confirmed defect | Generate benchmark month-end dates once. For 753 sessions and three runs each, median 11.776 s became 0.0888 s; every benchmark return was exactly equal. This applies only to benchmark calculation. |
| O04 | Confirmed defect | Cache identity includes economics, data and attributes, intervals and initial state. Independent windows reuse complete content; continuous accounts always replay and every trial remains recorded. R/protocol tests; measurements below. |
| O05 | Confirmed defect | Deterministic ticker tie-breaking and explicit missing eligibility/feature errors; R/strategy tests. |
| O06 | Confirmed defect + rejected suggestion | Finite economic values, weight and VIX constraints; A/config tests. No post-defensive 10% floor contradicting approved small scaled positions. |
| O07 | Confirmed defect | Database location is excluded from policy/protocol economic identity; policies bind actual weight rules; R. |
| O08 | Confirmed defect + retained rule | Missing regime features and NaN/Inf return structured errors; regime tests. Required data remains fail-closed without ignoring or filling missing VIX. |
| O09 | Confirmed defect + rejected suggestion | Replay spreads are explicitly unobserved. Daily ranges or identical bid/ask prices cannot masquerade as verified spreads; E. |
| O10 | Confirmed defect + external evidence | All fill states/quantities/account CAS and unique incident idempotency; E/real two-connection stress. Broker duplicate-message timestamp tolerance still requires broker protocol evidence. |
| O11 | Confirmed defect | Explicit NaT blocks, reachable accept/reject CLI and document hashes for reusable decisions; D. |
| O12 | Retained rule | Keep materialized snapshot storage. Batch decision transactions reuse source verification rather than rehashing a whole snapshot per issue. Storage redesign is outside this round. |
| O13 | Confirmed defect + external evidence | Legacy loader is explicitly deprecated; formal factors no longer use its cache. Eligibility metadata belongs to evidence. Unknown security characteristics still require evidence, not inference from vendor type alone. |
| O14 | Confirmed defect + retained rule | MC seed binds experiment content. Actual fills and daily drawdown support shock inspection. Log scales, extra charts and removal of compatibility parameters are not admission requirements. |

## Operating order

1. Obtain actual issuer documents. `python -m scripts.import_payment_evidence --help` lists evidence fields, including entitlement/document hashes, source, verifier and actual recording time. Revisions reference the predecessor; revocation preserves it.
2. `scripts.record_data_quality_decision` supports `--disposition REJECTED`. Only explicitly authorized new decisions with `--reusable --evidence-document` are inheritable. Run `scripts.inherit_data_quality_decisions`, then materialize a new snapshot. Changed dependencies still require review.
3. `scripts.requalify_snapshot --include-payment-evidence --evidence-known-at <aware-time>` creates `RESTATED_RESEARCH` with the new evidence knowledge time. Evidence actually imported or revised after the original snapshot is labeled automatically even without this argument, including historical-as-of loading. Original market as-of, document hash, publication/recording/selection times and revision provenance remain. It cannot enter ordinary paper or prospective admission. Actual issuer evidence can support new historical research, whose results remain selection-procedure evidence, not independent fixed-version performance.
4. Rerun historical research, or use `python -m scripts.replay_shadow_account --database <copy> --account-ref <account> --snapshot-id <new-snapshot> --end-session YYYY-MM-DD --output <new-file>`. Shadow replay uses actual filled quantities/prices/fees, reconciles order totals and the complete original journal to account checkpoints, and checks buying power after each fill. It never writes the source database or creates orders, and refuses to overwrite an output file.
5. `scripts.create_research_protocol` without a policy creates only a non-executable template. `scripts.research_policy create` registers a concrete policy; an independent human review precedes `approve`. Generate a new protocol with `--policy-version`. Register purposes and intervals before formal runs; renamed protocols, failures and retries do not reset family attempts or recycle holdout.
6. `python -m scripts.paper_cycle --help` exposes account-level liquidation approval/redraft/execution, cancellation, expiry and reconciliation. Budget failure ends the opportunity. Preserve partial fills, cancel remainders, then redraft actual residual positions. Never backfill an expired execution session.
7. Recovery order is the earliest allowed month-end formal close, latest independent matched reconciliation, human recovery, new signal, and next-session approval/execution. Unknown legacy high-water basis cannot be signed automatically. `retry-notifications` delivers separately without blocking financial state.

Public operation times must include a timezone. `HISTORICAL_REPLAY` and `PROSPECTIVE`
are counted separately; `--at` cannot override actual receipt time. The existing
365-day, 12-rebalance and 30-fill gates remain, measured from real start events.
Signal generation, publication, order consumption and prospective evidence aggregation
each enforce research-only scope. A clean execution snapshot cannot replace the signal's
information set. Cycles with late approvals or invalid evidence do not count as completed
rebalance months; genuine no-order months retain the existing reconciliation/completion
rules. Historical fill facts remain rather than being deleted to repair admission evidence.

## Migration and validation

The consistent backup is `.runtime/round2-before-upgrade-20260923.db`; the rehearsal
copy is `.runtime/round2-migration-rehearsal.db`. Rehearsal compared sorted content
hashes for every historical column and row count, foreign keys, integrity, old hash
fields and Alembic schema drift. Unused downgrade/re-upgrade was executed and passed.
Evidence is recorded in `.runtime/round2-migration-evidence.json`. Unknown historical
approval receipts, costs, high-water basis and policy references remain unknown.

After rehearsal, the working database was upgraded to `7c3f2a0b5e41`, preceded by a
fresh consistent backup at `.runtime/round2-working-before-upgrade-20260923.db`.
All historical columns and row counts, foreign keys, integrity and schema drift
were checked again and passed; evidence is in `.runtime/round2-working-migration-evidence.json`.
Migration created no actual payment evidence, research approvals, paper accounts or fills.

Once new events/evidence exist, downgrade refuses to discard their fields. Use a
forward fix or restore the matching consistent backup and replay recorded facts.
Do not connect the old application directly to a database with new ledger events.

Regressions reproduced failures before repairs; logs are in `.runtime/round2-*.log`.
Fixtures cover payment open/close timing, first and continuous windows, future data,
capacity rejection, weight ordering, account liquidation, partial fills, real receipt
time, independent locks, notification claiming, evidence inheritance/revocation, old
hashes, unchanged shadow source databases and fail-closed displays. After production
and test sources stopped changing, the final full suite passed **497 tests / 307.38 s**;
the log is `.runtime/round2-accepted.log`, compared with the 368-test baseline.
One pandas `FutureWarning` concerns future dtype inference for empty/all-null columns
concatenated inside a continuous-window regression fixture; no tests failed.
Independent review closed shadow-journal completeness, per-fill buying power, evidence
recording-time provenance and research-only scope at signal, paper, persistent OMS and
prospective aggregation boundaries. Late approvals cannot increase completed months.

Dependency checks passed: Python 3.14.3 and all 68 locked packages match; `pip check`
found no conflicts and working-database `alembic check` found no drift. All 54 local
links in eight bilingual documents, eight operational tools' help entry points and
diff whitespace checks passed; see `.runtime/round2-delivery-checks.log`.

Performance measurements distinguish three tasks. Benchmark timing uses the 753-session,
three-run exact-output comparison above. With the same 135-candidate fixture, research
evaluation calls fell from `3418 to 983`, retaining all 3418 trial records and exactly
equal economic outputs before/after caching in the current implementation. The old/new
schedulers took median times of 3.672 s and 6.676 s with the simple evaluator. Complete-input
hashing adds overhead, so this measures reduced
duplicate work, not a claimed real research runtime speedup. Snapshot reading at about
1.75 s and in-memory writing at about 4.86 s are single observations, not disk-writing
performance or speedup ratios. Raw evidence is in `.runtime/round2-performance.json`,
`.runtime/nested_cache_measurement.json` and `.runtime/round2-storage-performance.json`.
The storage architecture was retained.

## Outstanding real evidence

Actual payment documents, remaining market-data adjudications, historical ETF pools
(including closures/mergers), untouched post-freeze observations and broker order,
fraction, fee, partial-fill, rejection and reconciliation records remain separate
gates. `CURRENT_UNIVERSE_BACKCAST` and `historical_universe_integrity=false` remain.
Run `python -m scripts.check_readiness` for the current read-only list. Software
remediation grants neither a profitability conclusion nor live admission.
The final working-database check still reports five `BLOCKED` snapshots and 706
unadjudicated blocking issues in the latest snapshot. Repairs created no payment
evidence, approved policies, admission runs or paper fills. The current report is
`.runtime/round2-readiness-final.json`, with `ready_for_live=false`.
