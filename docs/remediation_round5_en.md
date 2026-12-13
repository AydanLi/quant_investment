# Quant System v3 round five engineering and acceptance record

[中文](remediation_round5.md) · English · [Usage](../README_EN.md) · [Architecture](../quant_system_architecture_overview_en.md)

December 12, 2026, New York time. The starting points were local audit
`reports/quant_system_audit_2026-12-12.md`, commit `a174dff` and Alembic `b18e7c9f3a42`.
The work is uncommitted. Use the report's commit, source digest and dependency versions together to identify the build.

## Outcome and resumption order

The [readiness report](../reports/data_reconciliation_2026-12-12/readiness.json) checks prerequisites.
All three stages remain blocked.

| Stage | Current evidence | Next step |
|---|---|---|
| Historical research | Windows and eligibility reproduced. Seven two-source blocks and one entitlement dispute prevent scoring | Establish BIL entitlement, review individual source differences and payable dates, then qualify a new snapshot and repeat the single window |
| Formal admission | UV-001 is draft. Approved policy, qualified data and payment evidence are missing | Validate continuous outer accounts, 0/3/6 month offsets and protocol costs. Run the unchanged 135 candidates only under a human-approved universe and research policy |
| Paper execution | No verified frozen version, cycles, fills or observation runs | Independently validate the frozen runtime and current execution snapshot and select the observation mode. Historical replay provides no forward time credit |

No business data writes, strategy approvals, vendor contacts, purchases or broker connections occurred.
Candidate choices, costs, risk thresholds and human approval rules remain unchanged.

## Defects and regression coverage

| Work | Behavior and evidence |
|---|---|
| M0 | Validation restores only its own environment fields and preserves inherited empty Git values. Readiness separates raw, explained, additional, adjudicated and remaining counts and checks secondary-source restrictions. See [Windows validation](../tests/test_round3_operations.py) and [readiness tests](../tests/test_readiness_report.py) |
| M1 · P0-1, P0-3, P1-1 | The [shared loader](../research/snapshot.py) supplies the database URL and checks the contract, raw inputs, economic evidence and decision identities. Restatements are historical only. Independent risk evaluation rejects them before holdout access. WARNING is diagnostic only. Retain codes, provenance and versions for review and requalification |
| M1 · P0-2, P1-3 | [Research tests](../tests/test_round5_research.py) reproduce a 100 close, 77 open and 100 recovery. Overshoot beyond the 15% stop is about 7.943 percentage points. Only official closes update high water. Missing reliable marks prevent evaluation. A carried stop counts once with its worst excursion. The NYSE calendar excludes partial folds. Sixty complete months permit one stop |
| M2 · P0-4, P0-5 | [Signal tests](../tests/test_paper_signal_binding.py) cover self-consistently rehashed tampering, outside targets, stale accounts, deadlines and inflated liquidity. Frozen configuration sets the deadline. The closing price and volume over 60 consecutive sessions determine median dollar volume. Signal and cycle publish atomically. Draft and replay share evidence. Delivery and safe liquidation remain distinct |
| M2 · P1-2, mirror | [Initialization tests](../tests/test_round5_initialization.py) cover distinct execution data, current-session checks and rollback. Funding, clock and validation records commit together. [Mirror tests](../tests/test_mirror_optimization_result.py) preserve cash and small weights, reject future signals and incomplete authorizations and keep the mirror read-only |
| M3, M5 | [Window tests](../tests/test_research_window.py) complete one synthetic fixed baseline. A missing payment date produces `PROVISIONAL_CASH_FLOWS`. Warm-up, evidence scope, historical cutoffs, tampering and read-only behavior are covered. Real scoring has not started |
| M4 | [Payment tests](../tests/test_payment_preflight.py) and [VIX tests](../tests/test_vix_preflight.py) cover digests, identity, dates, revisions, duplicates, late data and provider errors. Every candidate awaits review |

## Real-data diagnostics

The [report](../reports/data_reconciliation_2026-12-12/window/report.json) and
[issue list](../reports/data_reconciliation_2026-12-12/window/issues.csv) use snapshot 8.
The read-only path verifies the original contract, raw inputs and economic view. It clips both feeds in memory
without inheriting adjudications. Parent publication time, evidence knowledge time and parent quality results
are retained. Window coverage uses the official NYSE close on the chosen through date. Earlier cutoffs never
backdate knowledge. Only previously bound payments with identical entitlements inside the window carry over.

Prices start January 1, 2018 for warm-up. Research runs April 1, 2018 through November 12, 2026.
The scope is 24 risk ETFs plus BIL, monthly signals, T+1 open and a 7 bp fixed baseline.
The table reports calendar and feature checks.

| Offset in months | First signal | Eligible risk ETFs | First inner period | Sessions | Complete outer folds |
|---:|---|---:|---|---:|---:|
| 0 | 2021-03-31 | 23 | 2021-04-01 to 2022-03-31 | 253 | 3 |
| 3 | 2021-06-30 | 24 | 2021-07-01 to 2022-06-30 | 252 | 3 |
| 6 | 2021-09-30 | 24 | 2021-10-01 to 2022-09-30 | 252 | 3 |

Diagnostics exit 2 with `diagnostic_only=true`, `admitted=false`, `actionable=false` and `baseline=null`.
The parent is one session stale at publication. The window reaches its requested cutoff with zero missing
sessions at the end, 50 extreme-return warnings and 11 opening-price warnings.
Only the boundaries were computed for the three outer sequences. After the evidence gates clear,
repeat the real fixed baseline with outstanding receivables, then check continuous accounts, risk carry and costs.

## Evidence and human review

Start with the [consolidated 66-row ledger](../reports/data_reconciliation_2026-12-12/review_ledger.csv).
Filter `first_fold=True` for the first 12. Each row keeps the snapshot, entitlement digest, original issue,
sources and next review action. The categories describe document coverage. No item has human approval.

| Evidence status | First fold | All validation | Next step |
|---|---:|---:|---|
| Amount and date documents | 5 | 40 | Check original shares, revisions, knowledge time and permitted use |
| Partial fields or no archived original | 3 | 9 | Obtain 2021 VNQ dates and archive the 2026 US QQQ and VNQ notices |
| Amount or entitlement dispute | 4 | 17 | Check BIL first, then original precision, currency, split basis and components |

The following batches preserve the classifications at the time of each review.

1. The [eight priority cases](../reports/data_reconciliation_2026-12-12/supplement/priority.csv) include
   BIL on March 1, 2022. The two feeds show USD 0.0215 and 0.022. The
   [State Street distribution file](https://www.ssga.com/library-content/products/fund-data/etfs/us/spdr-etf-historical-distributions.xlsx)
   shows zero at `dividend!B59:I59`. Existence of the entitlement remains unresolved. Seek the original notice,
   cancellations and vendor corrections. If an error is proven and cannot be corrected upstream, separately
   review a research-only correction bound to original revisions, evidence versions and effective times.
   No correction has been applied.
2. QQQ on September 21, 2020 was located in the [Invesco tax center](https://www.invesco.com/us/en/accounts/tax-center/etf-tax-center.html)
   workbook at `Primary ICI Report!A1820:J1820`, CUSIP 46090E103, USD 0.38824, record September 22,
   payable October 30. Retain the use limitations and the September 18, 2023 revision flag.
   QQQ and the other six cases (XLV, two MDY, SPY, BIL on September 1, 2022 and HYG) have issuer
   evidence supporting the primary amount. Individual adjudication remains outstanding.
3. Of [12 first-fold questions](../reports/data_reconciliation_2026-12-12/supplement/first_fold.csv),
   four QQQ ex-dates and primary amounts match. For four VNQ records only record dates and amounts
   were checked against item 14 of the [2021](https://investor.vanguard.com/content/dam/retail/us/en/pdfs/taxes/form8937-real-estate-index-fund-etf-shares-012022.pdf)
   and [2022](https://investor.vanguard.com/content/dam/retail/us/en/pdfs/taxes/form8937-real-estate-index-fund-etf-shares-012023.pdf)
   Forms 8937. A later batch supplies the March 2022 schedule. Original ex-date and payable-date
   documents remain missing for the other three. Three November 1, 2021 amounts
   for HYG, LQD and TIP differ in precision. BIL is the last case. No rounding waiver was applied.
4. The [66 validation questions](../reports/data_reconciliation_2026-12-12/supplement/validation_gaps.csv)
   cover April 2021 to September 2026 including the first fold. Twenty QQQ rows have matching ex-dates
   and amounts. Four VNQ rows have partial leads. The remaining 42 comprise three 2026 QQQ, 18 VNQ,
   four DBC and 17 amount or basis differences. The [supplement](../reports/data_reconciliation_2026-12-12/supplement/summary.json)
   preserves the original columns separately. Tables overlap. Confirmations, imports and broker receipts are all zero.
   A [second review of seven](../reports/data_reconciliation_2026-12-12/additional_issuer_checks.csv) examines four DBC and
   three QQQ events from those 42. DBC notices for
   [2022](https://www.invesco.com/us-rest/contentdetail?contentId=d80df7ad-d488-415b-9d1b-5400a558b976&dnsName=us),
   [2023](https://www.invesco.com/us-rest/contentdetail?contentId=5cf5cf18-89ef-4343-94e2-2e6d926ca93c&dnsName=us),
   [2024](https://www.invesco.com/us-rest/contentdetail?contentId=083ba7fa-a1de-4f70-9b8e-e77ff1228dac&dnsName=us)
   and [2025](https://www.invesco.com/content/dam/invesco/us/en/documents/tax-centre/Distribution-Qualified-Notices-25.12.09.pdf)
   match CUSIP 46138B103, ex-dates and amounts and list record and payable dates. The
   [QQQ composition report](https://www.invesco.com/content/dam/invesco/hk/en/pdf/INV-Composition-of-dividend-payments-Invesco-QQQ-ETF.pdf)
   corroborates amounts only. Dates indexed from the [US product page](https://www.invesco.com/us/en/financial-products/etfs/invesco-qqq-trust-series-1.html)
   still lack archived rows. See [digests and limitations](../reports/data_reconciliation_2026-12-12/sources/notices.json).
   Across both rounds, 24 events have ex-date and amount documents, seven have partial leads,
   and the remaining 35 consist of 18 VNQ events and 17 amount or basis disputes.
   A third review paired [Vanguard share-class tax forms](https://investor.vanguard.com/investor-resources-education/taxes/form-8937)
   by CUSIP 922908553 and record date with schedules for
   [2022](https://personal1.vanguard.com/pdf/RTDIVDAT-082022-RETAIL-8-31-22.pdf#page=27),
   [2023](https://personal1.vanguard.com/pdf/PIDIVDAT_2023.pdf#page=26),
   [2024](https://personal1.vanguard.com/pdf/PIDIVDAT_2024.pdf#page=28) and
   [2025](https://investor.vanguard.com/content/dam/retail/publicsite/en/documents/taxes/DIVDAT_012025.pdf#page=30).
   Sixteen VNQ rows matched, including March 23, 2022 in the first fold. Three 2026 leads come only from
   [indexed product data](https://advisors.vanguard.com/investments/products/vnq/vanguard-real-estate-etf?holding=true).
   See [transcriptions, pages and digests](../reports/data_reconciliation_2026-12-12/sources/vnq_notices.json).
5. The [original batch](../reports/data_reconciliation_2026-12-12/sources/issuer_preflight.json)
   compared 2,847 events. Amount and date order matched for 2,529. The
   [other 318](../reports/data_reconciliation_2026-12-12/full_history_gaps.csv) include 135 amount or basis issues,
   two date-order issues and 181 missing matches. These counts predate the Invesco and Vanguard supplements.
   A schedule does not prove receipt. Keep the original record, reviewer, publication and receipt times distinct.
   Only after review may `scripts.import_payment_evidence` register individual records or revisions.
   Requalify a new snapshot and replay from before the affected ex-date.
6. The [full historical queue](../reports/data_reconciliation_2026-11-13/acquisition/snapshot_8_pending_review.csv)
   retains history from 2006. There are 7,457 raw blocks, zero explained and two additional.
   Acceptances and rejections are both zero. Unreviewed and unresolved counts are both 7,459.
   The [session breakdown](../reports/data_reconciliation_2026-12-12/window/parent_daily.csv) has price disputes
   on 2,720 sessions, with 4,131 open and 3,204 close differences. Start with 22 opens and one close
   on December 19, 2008. Separate XLF distribution terms, adjustment conventions and opening prints.
   [Draft inquiries and third-party requirements](../reports/data_reconciliation_2026-12-12/vendor_inquiries.md)
   remain unsent. No fitting, majority vote or blanket waiver.

## Reproduction and timing

- The [README commands](../README_EN.md) require fresh directories for diagnostics and preflight.
  Supply nine HTML originals in `.runtime/review_20261212/issuer/` matching the
  [iShares manifest](../reports/data_reconciliation_2026-12-12/sources/ishares.json) and the previous State Street files.
  Default mode also checks `windows.json` and `candidate_comparison.csv`. The `--issuer-only` option skips those
  derived files while still requiring the originals and manifests. Both modes produced identical digests for all four CSVs.
  The complete local file is `.runtime/round5_evidence/payments/all_events.csv`.
- Offline `python -B reports/data_reconciliation_2026-12-12/supplement.py` requires the original queues,
  [workbook manifest](../reports/data_reconciliation_2026-12-12/sources/invesco.json),
  [tax form manifest](../reports/data_reconciliation_2026-12-12/sources/vanguard.json) and corresponding originals
  under `.runtime/round5_evidence/{payments,invesco,vanguard}`. Digest mismatches stop processing.
  The originals are not redistributed.
- Without local originals, run `python -B reports/data_reconciliation_2026-12-12/assemble_review.py` to
  recompute the ledger and compare bytes. It checks packaged joins, dates, amounts and counts.
  Original document review remains necessary.
- The [VIX log](../reports/data_reconciliation_2026-12-12/sources/vix.jsonl) covers one post-weekend execution cycle.
  Three observations include one connection error. At 19:34 New York time on December 12, Cboe reached
  December 11 and FRED reached December 10. Collection was skipped. First observation cannot establish
  publication time. Availability by December 14 at 09:25 remains unknown. Continue deduplicated counts for
  ordinary, month-end and post-weekend cycles. If deadlines are repeatedly missed, separately review an
  independently timestamped feed and delayed execution for coverage, cost, information timing and T+1 impact.
  No feed or cutoff changed.

## Acceptance and compatibility

- Initial failures reproduced empty Git configuration loss, partial initialization, mirror weights and readiness counts.
  Independent review also reproduced secondary-source restrictions being lost and deliberate historical truncation being marked stale.
- Admission reconstructs protocol windows and checks sequence numbers and training and validation dates to reject repeated years.
  Sealed results use the manifest cutoff. Unsealed results can only be checked through their last reported fold.
  Signal recording, drafting and approval follow event time. Receivables need marks and sellable deliveries also need turnover evidence.
- The first full run had 920 passes and eight shadow fixture errors. Read-only shadow replay now discloses WARNING and its codes,
  has no execution authority and rejects stale data, unresolved blocks and journal tampering.
  The [shadow regressions](../tests/test_shadow_economic_view.py) and related integration checks passed 24 tests.
- All five P0s, three P1s and the mirror defect in the audit baseline were fixed and covered by regression tests.
  This applies to reproduced engineering defects. Data and approval gates remain in force.
- Final `scripts.validate_project` passed 954 tests, up 126 from 828. Python 3.14.3, 68 locked packages,
  `pip check`, empty database upgrade, Alembic comparison and documentation links passed without a Git override.
  The one existing pandas FutureWarning is in `tests/test_round2_research.py:235`.
  The [full validation transcript](../reports/data_reconciliation_2026-12-12/validation.txt) omits the local checkout prefix.
  The original is at `.runtime/round5_final.log`. See the [manifest](../reports/data_reconciliation_2026-12-12/package_manifest.json)
  for SHA-256 digests of the original log and delivered data.
- `scripts.check_readiness` exited 0 with `ready=false` for all stages. Read-only inspection found the working
  database at `b18e7c9f3a42`, eight snapshots and the same parent content digest. Payment evidence, accounts,
  orders, fills, validation records and strategy versions were empty. `git diff --check` exited 0 with Windows
  line-ending notices only. New-file whitespace, bilingual links and source digests were checked separately.
  A clean temporary rebuild reproduced the ledger and rejected bad digests, edited amounts, reversed dates,
  duplicate records and overwrites.
- No new migration. Frozen versions remain code-bound and require review after code changes.
  Reconcile old cycles lacking a `SIGNAL` binding before any new action to prevent duplicate fills.
  For rollback restore matching code and dependencies, retain original snapshots, decisions, accounts and cycles,
  and never manually rewrite hashes.
