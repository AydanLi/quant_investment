# Review Package for 32 Opening-Price Discrepancies

Language: [中文](README.md) | English

This package organizes source and reconciliation evidence without adjudicating it. All 32 rows
remain `UNREVIEWED`; reviewer, disposition and evidence-reference fields are empty. Original snapshots,
fills, supplier publications and strategy parameters remain unchanged.

## Scope and Selection

Select snapshot 7's original pending rows with classification
`SUPPLIER_PRICE_RECONCILIATION_REQUIRED`, issue code `CROSS_SOURCE_OPEN_MISMATCH`, and secondary
raw Open exactly equal to that day's Close. XLF historical price-basis cases are excluded;
different causes cannot be combined merely because their values look similar.

| Session | Count | Tickers |
|---|---:|---|
| 2008-12-16 | 16 | DBC, HYG, IEF, LQD, MDY, SHY, TLT, VNQ, XLB, XLE, XLI, XLK, XLP, XLU, XLV, XLY |
| 2010-03-19 | 16 | DBC, EEM, EFA, GLD, HYG, IWM, MDY, VNQ, XLB, XLE, XLI, XLK, XLP, XLU, XLV, XLY |

The two sessions contain 20 distinct tickers. `split_normalized_difference_bps` comes from the
original QA result and already includes existing split-basis normalization. Raw price ratios
must not be used to apply the same adjustment again.

## Completed Source Checks

- [Full case evidence](baseline_cases.json): raw OHLCV from both roles, preceding bar, ex-date and split context, and issue fingerprint.
- [Pending CSV](baseline_cases.csv): original review fields plus captured library Open/Close and equality results.
- [Reproducible read-only export](collect_baseline.py): SQLite `mode=ro` and existing snapshot/capture verification.

Each of the 32 cases matches across three layers: saved `yf.download` library result → provider-parsed
publication → snapshot 7 bar. The raw snapshot hash and ingestion attempt 1's record/compressed-payload
hashes pass verification. Open=Close therefore did not first arise during snapshot persistence.
This does not distinguish Yahoo upstream data from yfinance behavior or establish that the primary
value is the actual exchange opening price.

The source is a library return value, not original exchange ticks or an original Yahoo HTTP response.
The historical capture does not record the running process's library version; the current version
cannot be used to backfill that metadata.

## Fresh Capture Comparison

This comparison reuses the main task's single full-universe refresh: ingestion attempt 2 and
snapshot 8. Both the new raw snapshot and capture hashes pass verification. This subtask made
no additional Yahoo or Tiingo requests.

| Result | Count |
|---|---:|
| Original cases still have secondary Open=Close | 32 |
| Cases with any changed secondary OHLCV field | 0 |
| Cases with any changed primary OHLCV field | 0 |
| Cases still listed as BLOCK by new QA | 32 |

The [JSON comparison](refresh_comparison.json) retains fresh captured values, split context,
current issues and environment information; the [CSV comparison](refresh_comparison.csv) supports
manual review. Repeated identical library returns do not establish the actual exchange open.
All 32 cases remain unreviewed; reductions in unrelated issue counts cannot establish a fix here.

## Remaining Review

1. Obtain independent regular-session opening facts and field definitions for representative cases: auction, first eligible trade or another convention.
2. Check supplier/library field replacement, historical corrections and date-specific behavior. Proven primary errors require correction and recapture.
3. Bind any human-reviewed resolution to exact issue fingerprints and scope. Unproven records continue to block.

No independent market opening price has been verified and no exception has been accepted.
`issue_exception` accepts a discrepancy; it does not correct OHLC. Questions for the supplier:
why do these ETFs have identical Open and Close on these sessions, what is the opening definition,
were corrections issued, and what independent quotations or revision records support the data?
Any inquiry must be sent separately by the user; this task sent no messages.

Original CSV: `reports/round4_evidence/snapshot_7_pending_review.csv`.
These outputs do not change the database or grant strategy, prospective or live-trading admission.
