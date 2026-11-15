# Data Reconciliation Evidence and Collection Record

Language: [中文](README.md) | English

Execution date: November 13, 2026, New York. Code baseline `6b3cfc7`, database `b18e7c9f3a42`.
Real collection and review preparation are complete. No verification, adjudication, payment import or strategy approval was automated.

## Current Results

| Item | Actual result |
|---|---|
| Consistent backup | `.runtime/data_reconciliation_20261113_before.db` and manifest; table contents compared during creation |
| Collection | Attempt 2 is `CAPTURED`, creating snapshot 8 while retaining old snapshots |
| Requested interval | January 1, 2006 through November 13, 2026; actual collection at UTC 22:09–22:10 |
| Coverage | All 26 ETFs in both sources reach November 13; CBOE/FRED VIX ends November 12, so common coverage is one session stale |
| New QA | 7,457 raw blocks, 0 economically explained, 7,459 remaining; two additional blocks are XLF economic-evidence gates |
| Request budget | One Tiingo object reserved 27 requests including one payment probe, within 50; the counter was not reset |
| Payment probe | HTTP 403 with an empty body; cause unconfirmed, with no retry or token change |
| Raw evidence | Snapshots 4–8 pass raw hashes; 1–3 retain their prior unverifiable state without back-signing |
| Actual approvals/payments | No new decisions or trading records; `payment_evidence=0`, and all six economic records remain DRAFT |

[Collection summary](acquisition/status_summary.json), [snapshot classification and coverage](acquisition/snapshot_8_summary.json),
[7,459 pending items](acquisition/snapshot_8_pending_review.csv), and [read-only readiness](acquisition/readiness.json).
These are captured inputs and QA outcomes, not independent proof of market prices.

## Review Batches

1. **XLF event material:** The [evidence package](xlf/README_EN.md) adds a downloadable official historical workbook.
   Its `dividend!B11831:G11831` numeric ratio `0.139146` and dates were independently checked. The generic dollar-dividend
   heading cannot turn this security distribution into cash. Three new drafts retain unknown conversion, publication time,
   fractional delivery and basis; none was imported. [Vendor inquiries](xlf/vendor_inquiries_en.md) are prepared but unsent.
   Event-specific price-conversion proof is still missing.
2. **32 opening-price cases:** The [fresh comparison](open_prices/README_EN.md) reuses attempt 2 with no extra provider calls.
   Library results, parsed data and snapshot rows agree. Both sources' old/new OHLCV is unchanged; all 32 secondary opens
   still equal closes and remain BLOCK. Yahoo upstream versus yfinance behavior is unresolved, and primary opens are not independently proven.
3. **Payment candidates:** The [payment package](payments/README_EN.md) matches 1,084 unique snapshot-8 events to the official workbook:
   967 have valid date ordering and exact primary amounts, 116 require amount/share-basis review, and one has reversed published dates.
   The XLF 2016 noncash row is excluded. All remain pending; snapshot-7 outputs are preserved separately.

## Changes and Remaining Boundaries

Comparing date, field, issue code and context, seven old blocking cases disappear, one appears and one changes magnitude;
the net count moves from 7,465 to 7,459. Primary historical EFA, TIP and SPY results changed, and HYG's September 30 gap was filled.
These are provider-return and QA changes, not accepted decisions or proven market corrections.
[Semantic changes and raw rows](acquisition/semantic_issue_changes.json) and [strict fingerprint changes](acquisition/snapshot_7_to_8_diff.json)
are separate: a changed magnitude changes its fingerprint and cannot inherit an old decision automatically.

Human review still requires written XLF field/conversion/range evidence; independent opening facts for the 32 cases;
the original text and applicable entitlements for 967 matching candidates; the 116 amount differences, reversed BIL dates
and other issuers' missing records. A matched candidate is not a confirmed payment, and an issuer schedule is not a broker receipt.
Missing evidence continues to block. Unknown basis alone should not prevent credible NAV or safe reductions. Subsequent steps
use existing import, reassessment, materialization and shadow replay tools without rewriting raw inputs or past fills.

## Validation and Delivery

No production source or database structure changed, and the 828-test suite was not rerun. Checks covered existing backup,
collection and QA tools, raw/capture hashes, candidate assertions, 32 three-layer comparisons, independent XML/amount samples,
review fields and file digests. [Preservation checks](acquisition/snapshot_hash_preservation.json) confirm no new approvals,
payment evidence or trading records. See `validation.json` and `manifest.json` for delivery checks. External gaps remain explicit;
this package grants no live-trading admission.
