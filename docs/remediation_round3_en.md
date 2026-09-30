# Third Remediation and Acceptance

Language: [中文](remediation_round3.md) | English

The baseline is `a53672a`, with pre-change migration `8d4b6a2c9e10`. A fresh baseline run passed 609 tests in 318.66 seconds; this count describes pre-change code only. No commit, retrospective approval or historical-result overwrite was performed.

## Finding–Change–Regression Mapping

| ID | Confirmed defect and resulting behavior | Main locations | Regression evidence |
|---|---|---|---|
| R3-01 | Missing exact prior close blocks added risk while verified high-water evidence still permits drawdown detection and safe reductions. Reconciliation/execution locks remain; approved sells finish or are canceled before residual liquidation. | `risk/controls.py`, `storage/repositories/execution.py`, `services/paper_cycle.py` | `test_round3_storage.py`, `test_round3_execution.py` |
| R3-02 | Daily-loss/drift/valuation halts cancel every buy including BIL. Sell-only budgets inspect actual reductions, ignore buy-only price/ADV gaps and never add sales merely to fund a cash reserve. | `execution/budget.py`, `execution/pretrade.py`, `execution/oms.py`, `backtest/engine.py` | Actual paper/backtest workflows in `test_round3_execution.py` |
| R3-03 | New fills require aware timestamps, NYSE sessions and actual T+1. Settlement rejects future sessions and reversed processing; prospective clocks reject future events. Duplicate old fills verify existing facts without rebooking. | `execution/validation.py`, `execution/accounting.py`, `storage/repositories/execution.py`, `backtest/ledger.py` | Both real repository entry points and settlement in `test_round3_storage.py`; `test_round3_execution.py` |
| R3-04 | Missing/null/nonfinite/invalid Tiingo action fields cannot mean no event; nonfinite Yahoo actions fail explicitly. Earlier ETF responses remain captured after a later VIX failure. | `data/providers.py`, `data/trusted_loader.py` | `test_round3_data.py` |
| R3-05 | Formal data CLI resolves actual Universe members/rules. Drafts permit collection/diagnostics only. Input contracts bind coverage, eligibility, QA, hashing and purpose; labels cannot substitute for members. | `scripts/build_trusted_snapshot.py`, `data/quality.py`, `storage/repositories/governance.py` | `test_round3_data.py` |
| R3-06 | Structurally invalid duplicate/NaT/nonfinite input retains ordered typed raw responses, immutable compressed captures and diagnostics. It never creates fake normal snapshots or weakens primary keys. | `data/models.py`, `data/trusted_loader.py`, `data/universe_exploration.py`, `storage/repositories/trusted_data.py` | `test_round3_data.py`, `test_round3_schema_evidence.py` |
| R3-07 | Restored exact prior-close and high-water evidence resolves only VALUATION incidents in the account transaction and records the basis. Other locks/incidents remain. | `storage/repositories/execution.py` | `test_round3_storage.py` |
| R3-08 | Notification CAS claims recheck backoff, five-attempt cap, lease and account/strategy scope. Stale reads cannot bypass policy. Independent retries run before manifest loading and cannot block financial commits. | `storage/repositories/execution.py`, `services/pushover.py`, `scripts/paper_cycle.py` | `test_round3_storage.py`, `test_round3_execution_notifications.py` |
| R3-09 | Score ties use deterministic ticker order; Universe input order cannot select a different winner. | `strategy/momentum_rotation.py` | `test_round3_research.py` |
| R3-10 | Persistent application entry points inspect Alembic versions and complete structures, without create_all. Explicit complete in-memory fixtures remain supported. | `storage/db.py`, `storage/store.py`, `data/trusted_loader.py` | `test_round3_schema_evidence.py`, `test_round3_data.py` |

## Required Debt Remediation

- `account_baseline_payload` is the single versioned encoder for cash, holdings, receivables, payment restrictions, high-water basis, risk epoch, settlement queues and account identity.
- Dashboard and CLI share `services/experiment_runner.py`: one trusted loader, the same database, complete economic-config checks and atomic persistence without partial completed runs.
- Continuous-outer failures retain window/candidate/cost/input-account context before the entire research run fails. Failed windows cannot be dropped while successful results are concatenated.
- Readiness counts use the actual adjudication rules: accepted, rejected, unreviewed and unresolved are separate. Rejected remains unresolved. Legacy unbound contracts cannot be interpreted with default configuration or reported as zero unresolved.
- Payment evidence distinguishes `ISSUER_SCHEDULE` from `BROKER_RECEIPT`: historical research/local replay use issuer dates; future broker receipts must bind actual accounts. No broker implementation or receipt evidence exists.
- `scripts.validate_project` and Windows CI share locked-environment checks, dependency checks, network-disabled temporary-directory tests, temporary-database migrations and local-document-link checks, without touching the business database.
- Daily 03:00 ET installation and 24-hour RPO health checks are available; the task is not installed on this host. Database restore and verification use a 7,200-second timing target, without claiming complete business RTO. See [backup/recovery operations](round3_recovery_en.md). Off-device copies remain a separate gate; backups are never automatically deleted.
- Strict frozen source/dependency checks remain. Economic version is `round3_safe_execution_v4`, accounting version `raw_shares_settlement_clock_v4`, and QA `raw_ohlcv_actions_v4`. Source or economic changes require new research and approval.

## Migration and Historical Protection

Incremental migration `9e5c7b3d1a20` adds `data_ingestion_attempts`, snapshot input contracts and capture references. Legacy added fields stay NULL; old raw hashes retain their original verification rules. Old experiments, approvals and adjudications are never back-signed.

A consistent copy of `.runtime/backups/round3-before-change.db` completed upgrade → schema check → downgrade → upgrade. Row counts and row-content hashes using old columns match every old table; integrity is ok and foreign keys have no violations. The initial comparison incorrectly included new empty columns; comparison of old columns confirmed preservation. Evidence: `.runtime/round3-migration-rehearsal.json`.

After capture/contract evidence exists, downgrade refuses to erase it. Repair forward, or restore a consistent backup with matching identities and replay facts. Never drop fields and run old economic logic against new facts.

`requalify_snapshot --source-snapshot-id ... --universe-version ...` creates a new `LEGACY_UNBOUND_REASSESSMENT` ID for old unbound snapshots, after verifying raw hashes. It inherits no old approval and claims no historical forward evidence. Actual member changes require a new download.

## Independent Review Corrections

Independent reviews exercised real loader, repository and paper workflows. Each correction below first received a failing regression, followed by a shared-entry-point fix:

- Trusted sell-only budgets never add sales merely to fund a cash reserve.
- New fills cannot precede market open, order creation or approval. Prospective fills additionally require actual submission time and cannot precede it. Historical logical clocks remain separate from real system receipt times.
- Account-bound `save_fill` routes through the account/order/cash transaction. Existing fills without matching cash movements return `ACCOUNTING_INCOMPLETE`, without guessed repairs.
- Metadata/VIX parsing failures retain received safe raw responses and accurate failure phases. Binary responses use Base64; reflected known tokens and credential fields are redacted with explicit markers.
- Mirror source identities resolve from the project path, independent of the calling directory. Page queries release their own database connections without closing shared engines.
- Backup-task installation reports success only after registration and a successful task readback. Windows permission failures retain their real failed status.

## Migration, Requalification and Operations Measurements

The working database migrated from `8d4b6a2c9e10` to `9e5c7b3d1a20` after a separate consistent backup. All old-column contents and row counts match every old table; integrity is ok and foreign keys have no violations. Evidence: `.runtime/round3-working-migration.json`.

Old snapshots 1–3 fail their original raw-content hash checks and remain blocked from reassessment; their hashes were not changed. Snapshot 4 passed raw verification and produced only new snapshot 6 with purpose `LEGACY_UNBOUND_REASSESSMENT`. Current QA reports 7,491 unreviewed/unresolved issues and BLOCKED status. Derived snapshot 5 keeps its original source and decisions. The new snapshot inherits no decisions or forward qualification. The 7,491 count describes a newly assessed raw source, and cannot be compared directly with the old derived snapshot's 706 after adjudication. Evidence: `.runtime/round3-requalification.json`.

A consistent post-reassessment backup was actually restored to a new path. All table hashes, counts, schema, integrity and foreign keys match; restore and verification took 34.949 seconds. This measures database recovery only: off-device copying, full environment reconstruction, later-fact replay and business recovery remain incomplete. A downgrade of the copy containing new contract evidence was rejected without evidence loss. Evidence: `.runtime/round3-restored-drill.db.restore.json` and `.runtime/round3-downgrade-guard.json`.

The host uses Eastern time and the 03:00 ET DryRun passed. Actual registration returned Access is denied; readback found no matching task. Automatic backups are not active. The latest manual backup passed its health check, but the 24-hour RPO remains a target rather than a continuously demonstrated result. Administrator installation and recovery instructions are in [operations documentation](round3_recovery_en.md).

## Performance Measurements

This round measured performance only; it added no cache or economic-computation optimization. On synthetic input spanning 1,305 sessions, three benchmark runs had a 0.142-second median with exactly equal results. Features took 0.0104 seconds; repeated identical research evaluations took 1.039 seconds with identical net returns. The complete stress workflow including profiler took 3.400 seconds; calendar calculations dominated cumulative time. A single real snapshot-6 load and verification took 3.155 seconds without controlled operating-system cache conditions. Evidence: `.runtime/round3-performance.json`. These figures do not represent the formal candidate grid or production throughput, and cannot establish speedup against an older benchmark using different inputs.

## Final Validation and Acceptance Boundary

Final `scripts.validate_project` completed with 728 passed tests in 537.89 seconds, 543.10 seconds for the entire entry point, and exit code 0. Locked-environment checks, `pip check`, network-disabled isolated tests, new temporary-database Alembic upgrade/schema checks and local-document links all passed; tests did not use the business database. One existing pandas FutureWarning remains in the test concatenation at `test_round2_research.py:235`. Affected-module compileall and `git diff --check` also passed. Log: `.runtime/round3-project-validation-accepted.log`.

The earlier integration run recorded 697 passes and 10 failures; corresponding implementations/old fixtures were corrected with regression coverage. Another run was stopped for the final fill-guard correction and is not counted as a pass. Both logs remain; previous-stage counts never substitute for this acceptance. Three independent agents reviewed data evidence, financial persistence and delivery documentation. Their findings were repaired by designated owners. The final two prospective-submission-time regressions failed before the fix, passed afterward, and are included in the final full validation.

A post-validation read-only check still reports all six snapshots BLOCKED and the Universe draft. Payment evidence, research policies, frozen strategies, admission, paper accounts and fill evidence have not been established. `check_readiness` returns `ready_for_live=false`; see `.runtime/round3-readiness-final.json`, with software acceptance summarized in `.runtime/round3-final-acceptance.json`. Trusted data, payment documents, historical universes, new post-freeze samples and broker fills remain independent gates. The 365-day, 12-rebalance and 30-fill thresholds remain. Offline verification proves software behavior, not profitability or live admission. Remote Windows CI has not run, and no code was committed in this round.
