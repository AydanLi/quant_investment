# XLF 2016 Security-Distribution Evidence Package

Language: [中文](README.md) | English

Updated November 13, 2026. Every item is `PENDING_HUMAN_REVIEW`. No draft was imported into the database, adjudicated, approved or marked `VERIFIED`. This package changes no original prices, snapshots, fills or prior evidence.

## Material obtained

| Material | Actual result | Review support | Not established |
|---|---|---|---|
| [Issuer historical-distribution workbook](../payments/spdr-etf-historical-distributions.xlsx) | The payments package downloaded HTTP 200; this package independently read the original XML cells and checked SHA-256 | `dividend!B11831=XLF`; D/E/F are September 19/21/22, 2016; G is `0.139146`, corroborating event ratio and dates | G1 is the generic `DIVIDEND ($)` heading. This known noncash event must not become a cash payment. No fractional delivery, cash in lieu or account receipt is established |
| [SSGA Form 8937](ssga_xlf_form8937.pdf) | HTTP 200, identical digest to the September 30 capture; all three rendered pages viewed | Attachment dates and tax characterization; signature dated November 15, 2016 | Tax amounts are not cash receipts or a general economic-cost allocation; signature date is not verified public availability |
| [Issuer SEC annual report](https://www.sec.gov/Archives/edgar/data/1064641/000119312516786454/d235287dncsr.htm) | Original HTML still returns HTTP 403, saved as a failed response; official web reader is readable | Printed page 94 describes 0.139146 XLRE shares per XLF, September 21 record date and September 22 payment | The [reader summary](sec_reader_summary.json) is not original HTML or a successful original-file download |
| [Daiwa September 2016 customer notice](daiwa_20160923_notice.pdf) | Newly found, HTTP 200; one rendered page viewed | General notice lists ratio `0.139146`, September 19 local ex-date and September 22 distribution start as corroboration | Not an ETF issuer document or this account's receipt. Japanese-account terms cannot be transferred to this US cash account |
| [BOX notice](box_2016_xlf_adjustment.pdf) | HTTP 200, same digest as the earlier file; only relevant page 1 reviewed | Security distribution and dates; options ratio was still undetermined | Options deliverables do not establish ordinary cash-account delivery |
| [Tiingo field documentation](tiingo_eod_documentation.html), [Yahoo adjustment help](yahoo_adjusted_close_help.html) | Both HTTP 200 and saved | Generic definitions | No event-specific field transformation, factor or applicable interval was obtained |

Actual UTC request times, HTTP results, URLs and SHA-256 are in [retrieval_manifest.json](retrieval_manifest.json). Default sandbox requests first failed to connect; the authorized network attempt is retained separately. No primary-source change or fabricated identity was used after HTTP 403.

## Conclusions and remaining gaps

The downloadable issuer workbook adds original ratio/date material for review; the original SEC HTML remains unavailable. Public availability times for the workbook and tax form are unknown, so draft `published_at` remains null. The attachment's “September 31, 2016” is preserved as an original error.

Review still requires:

1. The precise meaning, valuation date and units of Tiingo `divCash=4.44014886` for this noncash event, including whether any ordinary cash distribution is combined.
2. The meaning of Yahoo `splitFactor=1.231`, affected OHLCV/dividend fields, exact interval and documented conversion. It is not proof of additional actual XLF shares.
3. The separate September 19 open discrepancy: primary 19.35, secondary 19.1800003, with both closes near 19.31. A pre-event conversion cannot automatically resolve it.
4. Actual delivery, fractional handling, cash in lieu, account availability and cost allocation. Unconfirmed portions remain receivable or have unknown basis; unknown basis alone does not prohibit trustworthy NAV or safe reductions.

`1.231` is a stored Yahoo action value. No conversion was fitted from price ratios, and unknown `operation`, `factor` and date bounds remain blank.

## Review files and next step

- [Raw price samples](xlf_raw_samples_snapshot7.csv): 40 snapshot-7 XLF/XLRE rows from both roles, September 12–23, 2016; no inferred converted values.
- [Sample identity and original actions](xlf_source_context_snapshot7.json): exact snapshot and raw hash.
- [Workbook-cell check](issuer_distribution_row.json): original digest, cell locators and noncash restriction.
- [New issuer-event draft](xlf_distribution_draft.json): references the new workbook; delivery remains `UNCONFIRMED`.
- [New Tiingo draft](xlf_tiingo_basis_draft.json) and [new Yahoo draft](xlf_yahoo_basis_draft.json): snapshot 7 and exact original action revisions; conversion terms remain unknown.
- [中文询证草稿](vendor_inquiries.md) | [English inquiry drafts](vendor_inquiries_en.md): saved only, not sent.
- [Visual review](visual_review.json) and [package digests](package_manifest.json).

The three drafts reference the latest existing DRAFT chain records as `supersedes_id` but were not stored. Before use, recheck the target snapshot's action revisions and scope; an old verification identity cannot be copied forward.

Human review must precede new revisions, economic-view reassessment and QA. Independently investigate remaining open discrepancies and adjudicate exact fingerprints. Preserve old snapshots and fills. Retrospective material remains research restatement and cannot back-sign prospective evidence.
