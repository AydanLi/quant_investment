# XLF security distribution: evidence awaiting review

[中文](README.md)

Collected on 2026-09-30. Every document awaits human review. No actual document was automatically marked VERIFIED and no data exception was accepted. Original-file hashes and actual retrieval times are in `retrieval_manifest.json`.

| Material | Retrieval | Supported review points | Still unproven |
|---|---|---|---|
| [Issuer SEC annual report](https://www.sec.gov/Archives/edgar/data/1064641/000119312516786454/d235287dncsr.htm) | Original HTML returned HTTP 403; failure response saved; web reader could read it | Eligible holders received 0.139146 XLRE shares per XLF share; record date 2016-09-21, payment 09-22 | Locally captured original file, fractional delivery and cash-in-lieu details |
| [SSGA Form 8937](https://www.ssga.com/library-content/products/fund-docs/etfs/us/tax-documents/US-Form-8937-XLF-Signed-New.pdf) | PDF saved and all pages visually checked | Attachment gives ex-date 09-19, record date 09-21 and payable date 09-22; tax characterization; signed 11-15 | Tax amounts are not cash receipts or a generic economic cost-allocation rule; publication time unknown |
| [BOX Memo 203915](https://boxoptions.com/assets/BOXOnnMemo203915.pdf) | PDF saved; page 1 checked | Announcement dated 09-16 gives the same event dates; option deliverable ratio was still pending | Option deliverables do not prove fractional delivery for this cash-account model |
| [Tiingo EOD definitions](https://www.tiingo.com/documentation/end-of-day) | HTML saved | Generic raw/adjusted price, divCash and splitFactor definitions | Event-specific classification, affected fields and historical conversion scope |
| [Yahoo adjusted close](https://help.yahoo.com/kb/finance-for-web/adjusted-close-sln28256.html) | HTML saved | Generic adjustment of closing prices for splits and distributions | Whether this XLF synthetic split affects Open/High/Low/Close/Volume/Dividend and the exact conversion rule |

The SSGA attachment heading says “September 31, 2016”; this is in the original file and was not corrected. Event dates come from its event row and still require human verification. All three draft manifests leave `published_at` unknown. The system supplies actual recording time.

`xlf_distribution_draft.json` retains the complete security receivable, an UNCONFIRMED delivery rule and pending cost allocation. An issuer payment date does not prove complete fractional delivery. Its ratio source is available online, while the failed original SEC HTML capture is explicitly recorded. The two `xlf_*_basis_draft.json` files leave conversion factors and ranges unknown; no factor was fitted from prices. Each provider has a separate `event_id` revision chain; `terms.event_id` links to the same issuer event.

`snapshot_6_issues.json` includes all 7,491 BLOCK fingerprints, original dual-source OHLCV, previous records, same-day actions, sources and adjudication state. It is a read-only export, not new QA or raw-hash verification. `pending_issue_review.csv` is the itemized review worksheet and `baseline_summary.json` contains category, ticker and date-range summaries. All 2,761 primary and 2,757 secondary dividend records lack payment evidence; counts from the two providers must not be added as independent entitlements. At export, the latest completed session was 2026-09-29 and the snapshot ended on 2026-07-17.

After migration, these commands import only a draft and produce a new read-only export:

```powershell
.\.venv\Scripts\python.exe -m scripts.import_economic_evidence --manifest reports/round4_evidence/xlf_distribution_draft.json --recorded-by evidence-collector
.\.venv\Scripts\python.exe -m scripts.export_snapshot_issues --snapshot-id 6 --output reports/round4_evidence/snapshot_6_issues_new_export.json
```

Verified evidence requires a new economic view and research/shadow replay starting before the affected event. Pending documents do not resolve blockers, inherit prior approvals, or provide prospective or broker-fill evidence.

## Fresh collection

Snapshot 7 now preserves the new collection without changing baseline exports. QA reports 7,463 raw,
0 explained and 7,465 remaining blocks, all unreviewed. Primary HYG and both VIX sources end on
September 29; other ETFs reach September 30. Payment-evidence coverage remains zero. Counts from
different dates and QA versions cannot establish a number of repaired defects by subtraction.

- [Collection and coverage summary](snapshot_7_summary.json)
- [7,465 pending review items](snapshot_7_pending_review.csv)
- [Export digests](snapshot_7_manifest.json) and [raw-hash checks](snapshot_7_raw_hash_checks.json)
- [Migration preservation](migration_preservation.json) and [parsing benchmark](tiingo_actions_parse_benchmark.json)
- [Read-only readiness](readiness_after_round4.json) and [final source identity](final_source_identity.json)
- [828-test final validation](validation_summary.json) and [complete log](final_validation.log)

The first request's [local interruption record](local_parse_interrupted_2026-09-30.json) explicitly
states that no responses were durably captured; it is not a provider failure. The subsequent request
saved its capture after a conservative one-hour window naturally elapsed, but QA still blocks use.
