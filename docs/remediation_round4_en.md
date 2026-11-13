# Fourth Remediation: Snapshot Blocks and Security Distributions

Language: [中文](remediation_round4.md) | English

Updated: 2026-09-30. This is an implementation and validation record, not a strategy approval.
Full software validation and real collection are complete. Data remains blocked; engineering
acceptance is not strategy or live-trading admission.

## 1. Scope and Baseline

This round starts from code `f97eb8d` and database `9e5c7b3d1a20`, addressing the economics of XLF
distributing XLRE, provider conventions, immutable evidence and safe exits. The strategy universe,
US ETF long-only cash account, cost scenarios, manual approvals and broker isolation remain unchanged.
XLRE is a support security, not an automatic candidate or a reason to move early research windows.

The read-only export of snapshot 6 preserves 7,491 unresolved baseline BLOCK issues:

| Issue | Count |
|---|---:|
| Cross-source open difference | 4,142 |
| Cross-source close difference | 3,226 |
| Corporate-action value difference | 85 |
| Missing/mismatched corporate action | 11 |
| Unconfirmed extreme return | 26 |
| Missing cross-source session | 1 |

XLF accounts for 5,449 issues; this does not establish that one conversion explains all of them.
The export retains fingerprints, tickers, date ranges, both sources' raw and prior-close values,
actions, provenance and adjudication states. Exporting neither revalidates raw hashes nor adjudicates.
Primary/secondary dividend records were 2,761 / 2,757, respectively, all without payment evidence;
they cannot be added as independent entitlements. Baseline data ends on 2026-07-17. At the
2026-09-30T19:49Z check, the latest completed session was 2026-09-29.

Local baseline artifacts in `reports/round4_evidence/` are `snapshot_6_issues.json`,
`baseline_summary.json` and `pending_issue_review.csv`. These are not post-collection residual counts.

## 2. Behavior Changes and Regression Entry Points

| Defect or boundary | Resulting behavior | Main regression files |
|---|---|---|
| Distribution misclassified as cash/split | Preserve raw records; normalize only through verified evidence separately bound to both providers | `tests/test_economic_view.py` |
| Later evidence and mutable identity | Immutable revisions, actual receipt clock and knowledge cutoff; no automatic renewal of approval | `tests/test_economic_evidence_store.py`, `tests/test_economic_view.py` |
| Entitlement, delivery and fractions | 100 XLF shares give 13.9146 XLRE rights; retained entitlement, close delivery and next-session availability remain separate | `tests/test_security_distribution_accounting.py` |
| Safe exits, restarts and account conflicts | Reduce sellable holdings before delivery, require new approval after receipt; account and related journals share transactions | `tests/test_security_distribution_paper.py`, `tests/test_economic_chain_stress.py` |
| Unknown allocation basis | Cash/quantities remain computable; later buys cannot overwrite unknown basis; affected P/L and complete trade statistics remain insufficient | `tests/test_security_distribution_accounting.py`, `tests/test_economic_evidence_tools.py` |
| Default CLI configuration and display | Restore the actual snapshot contract; display raw/explained/remaining issues, security receivables and trade P/L coverage | `tests/test_economic_evidence_tools.py`, `tests/test_dashboard_language.py` |

`load_economic_view` supplies shared economic inputs; raw verification preserves its original
algorithm. Economic views, QA, input contracts, accounting and frozen identity have separate versions.
Changed sources, conversions, terms or support prices create new identity. Ex-date total-return
signals use only that day's known source close and entitlement value; future recipient quotes
cannot rewrite earlier signals.

Security receivables use trusted recipient prices for NAV and risk, but are neither cash, buying
power nor sellable quantities. Date-only delivery happens at the close; non-session dates map to
the next NYSE close and become sellable the following session. Unevidenced fractions remain
receivable. Cash substitution must bind specific account claims, quantities, amounts and dates;
theoretical shares cannot establish receipt. Further recipient actions while delivery is pending
explicitly block and identify the dependency.

`CORPORATE_ACTION_ALLOCATION_PENDING` permits trustworthy cash, quantities, NAV and risk to continue;
ordinary unsupported missing cost basis retains its original guards. Historical costs and fills
are not rewritten. Unknown sell P/L cannot be dropped to display complete win-rate or profit-factor
statistics. Completion of a sell batch is separate from an entirely cash account; security
receivables prevent premature drawdown recovery.

## 3. Public Documents and Pending Review Package

| Source | What was actually obtained | Limitation |
|---|---|---|
| [Issuer SEC annual report](https://www.sec.gov/Archives/edgar/data/1064641/000119312516786454/d235287dncsr.htm) | Web reader shows 0.139146 XLRE shares per XLF share | Original HTML download returned HTTP 403; failed response and hash retained, not represented as the original file |
| [SSGA Form 8937](https://www.ssga.com/library-content/products/fund-docs/etfs/us/tax-documents/US-Form-8937-XLF-Signed-New.pdf) | PDF saved; ex-date 09-19, record date 09-21, distribution 09-22 and tax characterization | Tax classification is not generic economic cost allocation; actual publication time is unknown |
| [BOX 2016 adjustment notice](https://boxoptions.com/assets/BOXOnnMemo203915.pdf) | PDF saved; event dates and option deliverables | Option deliverables do not establish fractional delivery or cash substitution for a cash account |
| [Tiingo fields](https://www.tiingo.com/documentation/end-of-day), [Yahoo adjustment explanation](https://help.yahoo.com/kb/finance-for-web/adjusted-close-sln28256.html) | General documentation pages saved | No event-specific, per-field XLF conversion evidence; price-ratio fitting is prohibited |

`retrieval_manifest.json` records source, actual collection time, HTTP result, filename and SHA-256.
All material remains pending human verification. The anomalous date heading in the Form 8937
attachment is retained without correction. Import drafts are `xlf_distribution_draft.json`,
`xlf_tiingo_basis_draft.json` and `xlf_yahoo_basis_draft.json`. The distribution retains
`delivery_rule=UNCONFIRMED` and `published_at=null`; provider conversion remains unknown.

## 4. Tools and Controlled Reassessment

Rehearse migration on a consistent backup and check the database revision before import. The
read-only export supports `--severity ALL`; an explicit `--as-of` must include a timezone.

```powershell
.\.venv\Scripts\python.exe -m scripts.export_snapshot_issues `
  --database quant_research.db --snapshot-id 6 `
  --output .runtime\snapshot_6_issues.json

.\.venv\Scripts\python.exe -m scripts.import_economic_evidence `
  --database quant_research.db `
  --manifest reports\round4_evidence\xlf_distribution_draft.json `
  --recorded-by <collector>
```

A manifest contains `kind`, stable `event_id`, `terms`, nonempty `documents`, and optional
`published_at` and `supersedes_id`. Each document has an actual local `path` and HTTP(S)
`source_uri`, with optional `sha256` and `locator`. Relative paths resolve from the manifest's
directory; declared hashes must match actual files. A manifest cannot set `status` or
`recorded_at` to verify itself or backdate receipt.

Supported kinds are `SECURITY_DISTRIBUTION`, `PRICE_BASIS`, and `SECURITY_CASH_SUBSTITUTION` with
account-claim evidence. Import defaults to `DRAFT`. Only actual human review permits explicit
`--status VERIFIED`; revocation uses a preserving `--status REVOKED` revision. Revisions reference
`supersedes_id` instead of mutating records. Each provider-basis `event_id` identifies its own
primary/secondary revision chain, while `terms.event_id` references the common distribution.

Real collection continues to use the configured primary source and stored universe. Support-data
requests do not authorize candidate membership. HTTP 429, invalid data and provider failures retain
raw responses and quarantine diagnostics without silently promoting another source. Once economic
and payment evidence is verified, create a new assessment instead of overwriting old snapshots:

```powershell
.\.venv\Scripts\python.exe -m scripts.requalify_snapshot `
  --source-snapshot-id <source-id> --include-economic-evidence `
  --include-payment-evidence --evidence-known-at <actual-time-with-offset>
```

An explicit later cutoff produces `RESTATED_RESEARCH`. Missing support prices require collection;
reassessment cannot fabricate them. Decision and inheritance tools restore `snapshot_contract`
configuration instead of back-signing issues with default thresholds. New QA shows raw, explained
and remaining counts separately; not evaluated is not zero. Remaining anomalies still block.
After a verified revision, restart research or shadow replay before the earliest affected event;
existing fills and experiments remain unchanged.

## 5. Migrations and Validation Record

Incremental chain: `9e5c7b3d1a20 → af6d8c4e2b31 → b18e7c9f3a42`. The first migration adds economic
evidence and snapshot bindings; the second seals actual evidence receipt time. Older records
without `record_hash` remain unknown and are not back-signed as prospectively verified evidence.

| Check | Confirmed result / pending record |
|---|---|
| Relevant pre-change baseline | 40 freshly run tests passed; not the final full-suite result |
| Consistent-copy migration rehearsal | At `b18e7c9f3a42`, old-column hashes and row counts of all 38 old tables preserved; integrity and foreign keys passed |
| Old raw hashes | Snapshots 1–3 still fail and 4–6 still pass; migration neither “fixes” nor replaces old hashes |
| Working database | Upgraded to `b18e7c9f3a42`; pre-migration consistent backups retained, with no back-signing of old drafts' receipt times |
| New regressions and integration | Final suite: 828 passed, 1 existing pandas FutureWarning; 448.02-second validation, including dependencies, new-database migration, schema drift and document links |
| Real collection / new QA | Attempt 1 is `CAPTURED`; new snapshot 7 is `BLOCKED`; requested through September 30, with 7,463 raw / 0 explained / 7,465 remaining blocks |

Independent review added regressions for revocation or replacement invalidating an old prospective
binding immediately, including unpublished revocations without fallback to an older verified record.
Historical replay retains its binding. An explicit evidence cutoff cannot become forward evidence
even when events are unchanged. Cash-substitution availability dates participate in independent
reconciliation; equal monetary balances with different availability dates still block. No dependency was added.

The first full run had 785 passes and 22 failures in replay clocks, payment overlays and display
compatibility; it was not accepted as passing. The repaired integration group passed 163 tests.
Replay retains the selected view's knowledge cutoff and constrains simulated execution time separately;
prospective use follows actual receipt time. Restated contracts reach features and displays,
adjudication preserves economic bindings, and shadow accounts use the same economic inputs.
The 16-test shadow CLI group includes security-journal reconciliation and unchanged source database
bytes. Final validation used isolated databases with networking disabled and unchanged economic
source identity; tests did not use the working database. The sole warning concerns pandas empty-value
concatenation in an existing research test. See `final_validation.log` and `validation_summary.json`
in the delivery package for the actual validation record.

Real collection requested January 1, 2006 through September 30, 2026 and passed raw-hash verification.
Primary HYG and both VIX sources end on September 29; the other 25 primary ETFs and all 26 secondary
ETFs reach September 30, including support-only XLRE. Required common coverage therefore ends on
September 29, with `stale_sessions=1`. Primary/secondary dividend counts are 2,832 / 2,828, both with
zero payment-evidence coverage. The 96 action discrepancies and 26 extreme returns remain unreviewed.
Two added economic blocks identify draft XLF evidence and an unverified noncash event. Counts from
different dates and QA versions cannot directly establish how many defects this round resolved.

An earlier collection was interrupted by local parsing cost, with no durable responses or snapshot;
it is not a provider failure. Tiingo previously copied a full error response for every valid row,
causing quadratic work. Error evidence is now constructed only on failure. On the same 400-row warm
cache, three-run median parsing fell from 1.938 seconds to 0.00141 seconds with identical action hashes.
This measures parsing only, not network or whole-collection speed. The new request started after a
conservative one-hour quota window naturally elapsed; no provider budget was reset.

The review package in `reports/round4_evidence/` includes issue JSON, the 7,465-row
`snapshot_7_pending_review.csv`, raw-hash checks, migration preservation, parsing measurements and
`readiness_after_round4.json`. Actual research replay has not run: missing verified evidence and
blocked data cannot create an approved strategy or turn offline regressions into new research results.

Relevant regression entry points:

```powershell
.\.venv\Scripts\python.exe -m pytest -q `
  tests/test_economic_view.py tests/test_economic_evidence_store.py `
  tests/test_security_distribution_accounting.py tests/test_security_distribution_paper.py `
  tests/test_economic_evidence_tools.py tests/test_dashboard_language.py
.\.venv\Scripts\python.exe -m scripts.validate_project
.\.venv\Scripts\python.exe -m alembic current
```

Offline evidence fixtures do not prove actual provider terms or broker delivery. After new events
exist, repair forward. Recovery requires a matching consistent backup and replay of facts; do not
delete new fields and continue with old accounting logic.

## 6. Remaining Gates and Completion Standard

Human evidence/review is still required for XLF provider-field conventions, delivery/fractions/cash
substitution and cost allocation; universe-wide payment documents and remaining raw discrepancies;
historical ETF candidates, liquidations and mergers; genuinely unused post-freeze samples; and
target-broker quotes, partial fills, rejections, fees, fractions and independent reconciliations.

Historical universe results retain `CURRENT_UNIVERSE_BACKCAST` with integrity false.
`RESTATED_RESEARCH`, reassessment of snapshot 6's old data and local replay cannot substitute for
prospective or broker-paper evidence. The existing 365-day, 12-rebalance and 30-fill thresholds
remain unchanged, timed from the actual start of each stage and its persisted events.

Software completion means correct economics, reviewable evidence and explicit remaining blocks,
not forced removal of all 7,491 issues or guaranteed profits/live readiness. See
[README](../README_EN.md) for usage, [Project overview](../PROJECT_OVERVIEW_EN.md) for maturity and
[Architecture](../quant_system_architecture_overview_en.md) for interfaces.
