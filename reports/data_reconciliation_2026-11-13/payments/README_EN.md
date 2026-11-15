# Payment candidates and coverage

[中文](README.md)

Collected on November 13, 2026 UTC. Current candidates use new snapshot 8; snapshot 7 outputs
remain in `snapshot_7/` without combining counts. No database writes or imports of
`CONFIRMED`, `VERIFIED` or broker receipts were performed. Every candidate remains
`PENDING_HUMAN_REVIEW`, with blank reviewer and disposition fields.

## Official originals obtained

The [State Street distribution page](https://www.ssga.com/us/en/individual/resources/documents/etf-dividend-distributions)
directly links the saved [original historical workbook](spdr-etf-historical-distributions.xlsx). Its HTML,
the workbook and [Tiingo's distribution documentation](https://www.tiingo.com/documentation/corporate-actions/dividends)
returned HTTP 200. The [retrieval manifest](retrieval_manifest.json) records URLs, actual timestamps,
byte counts and SHA-256 digests. The workbook is unchanged.

Original cell values were read from `dividend`, without evaluating formulas or inferring dates.
The date columns are `EX-DATE`, `RECORD DATE` and `PAYABLE DATE`. The published dividend,
short-term and long-term capital-gain components remain separate. `published_component_sum` sums
only the published components; blank cells remain visible and create no additional distributions.
Amount comparison uses exact Decimal equality, without rounding or changing system QA tolerances.

## Baseline coverage and candidates

| Measure | Count or result |
|---|---:|
| Raw dividend rows, primary / secondary | 2,845 / 2,841 |
| Raw events deduplicated by ticker + ex-date | 2,848 |
| Events after excluding the known XLF noncash distribution | 2,847 |
| Events matched to the official table | 1,084, with no duplicate issuer rows |
| Valid date order and exact primary-amount match | 967 |
| Amount or share-basis review required | 116 |
| Invalid date order in the original issuer table | 1 |
| Events with no row in the downloaded SSGA table | 1,763 |
| Actual database payment evidence | **0, unchanged** |

See [coverage by issuer and year](snapshot_8/coverage_by_issuer_year.csv). Issuer routing organizes collection;
it does not verify legal entities or historical security identity. The SSGA group has 1,085 baseline
cash-candidate events, with 1,084 matches. The missing event is `MDY|2020-03-20|dividend`.
Other groups contain iShares / BlackRock 1,583, Invesco 96 and Vanguard 83 events. Originals from
those issuers were not downloaded in this task. Support-security XLRE remains outside the strategy universe.

- [Pending candidate CSV](snapshot_8/issuer_payment_candidates.csv) and [JSON with both raw source records](snapshot_8/issuer_payment_candidates.json)
- [Unmatched events](snapshot_8/missing_payment_events.json)
- [Coverage summary and executed checks](snapshot_8/payment_coverage_summary.json)
- [Excluded noncash event](snapshot_8/excluded_non_cash_events.json)

## Three representative candidates

| Security | Ex-date | Issuer-published payable date | Published component sum | Original cells |
|---|---|---|---:|---|
| SPY | 2026-09-18 | 2026-10-30 | 1.888834 | `dividend!B9191:I9191` |
| BIL | 2026-11-02 | 2026-11-05 | 0.308493 | `dividend!B3:I3` |
| XLF | 2026-09-21 | 2026-09-23 | 0.196537 | `dividend!B11791:I11791` |

All three amounts match snapshot 8's primary source. BIL's October and November rows are new
issuer candidates relative to snapshot 7; the original 1,082 are not double-counted. Historical publication time is unverified;
today's download does not establish past prospective knowledge. An issuer schedule does not prove
receipt by a specific broker account. These examples remain unapproved and unimported.

## Exceptions that must remain visible

1. XLF's September 19, 2016 row at `dividend!B11831:I11831` contains `0.139146`, but the known event
   distributes XLRE securities. The generic `DIVIDEND ($)` heading cannot make it cash. The whole
   event is excluded from cash-payment candidates, with no inferred fractional delivery.
2. BIL at `dividend!D227:F227` has ex-date March 3, 2008 and payable date February 11, 2008.
   Values remain unchanged under `INVALID_PUBLISHED_DATE_ORDER`. A corrected issuer record is
   required; no T+N date is guessed.
3. BIL on March 1, 2022 has `0.000000` in `dividend!G59`, versus `0.0215` in the primary source.
   Finding a date does not resolve the amount. This row remains among the 116 nonexact candidates.
4. Some differences are small and may concern published precision. No rounding rule, share conversion
   or accepted exception is inferred from their size.

## API access and next work

Tiingo documents `paymentDate`, `recordDate`, `declarationDate` and `distribution`, with both
Beta/enterprise access notes and an earlier EOD-entitlement statement. Documentation does not prove
account access. The parent's single [SPY capability probe](../acquisition/payment_capability_probe.json)
returned HTTP 403 and an empty body. Its cause remains unknown; it is not automatically attributed to
plan tier, Beta access or quota. This task made no authenticated API request and retried no token.

Review issuer event identity and amounts in batches. Only actual human review permits existing
`scripts/import_payment_evidence.py` to record issuer-schedule evidence. Noncash rows, invalid dates,
zero conflicts, nonexact amounts and missing rows continue to block their cash-flow acceptance.
New evidence requires a new snapshot and replay from before the affected ex-date, preserving old fills.
Broker cash receipts still require separate account records. `extract_candidates.py --snapshot-id 8`
defaults to a separate `snapshot_8/` directory and refuses to overwrite an existing directory.
For reproduction, specify a directory that does not yet exist:

```powershell
.\.venv\Scripts\python.exe reports/data_reconciliation_2026-11-13/payments/extract_candidates.py `
  --snapshot-id 8 --output-dir .runtime/payment-candidates-review-new
```

The extractor includes runnable digest, header, formula-absence, event-partition, noncash-exclusion
and three-example assertions.

This task analyzes the issuer workbook and an explicitly selected snapshot. It does not verify every entitlement or change trading permissions.
