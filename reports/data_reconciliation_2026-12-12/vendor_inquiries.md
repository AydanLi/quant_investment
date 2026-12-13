# 第五轮询证草稿 / Round five inquiry drafts

[中文记录](../../docs/remediation_round5.md) · [English record](../../docs/remediation_round5_en.md)

**草稿，未发送。** 分别发给相关机构前需经人工确认。只提供本机构对应的证券、日期与争议字段。
不转发其他供应商原始文件、工作簿、账户或密钥。回复应保留原文、接收时间、文件摘要、记录编号和修订链。

**Unsent drafts.** Review each recipient and disclose only the relevant symbol, date and disputed fields.
Do not forward provider files, workbooks, account data or credentials. Retain responses, receipt times,
checksums, event identifiers and supersession history. The following English drafts are for the respective desks.

## 1 · BIL 权益性质 / Issuer and separate vendor tickets

Subject — BIL, CUSIP 78468R663, March 1, 2022 distribution

Please confirm whether any cash entitlement arose for the March 1 ex-date, March 2 record date and
March 7 payable date. The historical State Street distribution table shows zero, while our two
price feeds show USD 0.0215 and USD 0.022 per share. Was this a scheduled placeholder, cancellation,
revision, duplicate or actual distribution? Please provide the original declaration, any cancellation,
final amount and type per original share, event identifier and each publication timestamp with time zone.

For each vendor separately, please identify the source field and event revision used in your historical
series, explain its impact on adjusted returns, and provide a corrected version with the original
record preserved if the event was erroneous. Please distinguish an absent event from a zero cash amount.

## 2 · 除息差异 / Corporate-action vendors

Subject — Missing distributions and differences in original-share terms

Please check whether QQQ (CUSIP 46090E103) on September 21, 2020 and MDY on June 18, 2021 were
omitted, mapped to another session or subsequently revised. For QQQ the 2020 Invesco Primary ICI Report,
row 1820, lists USD 0.38824, record date September 22 and payable date October 30. Please identify the
contemporaneous notice and any revision. We cannot treat the tax worksheet as approval.

Please also provide original unrounded cash per share, units, split basis, type, ex/record/payable dates
and correction history for XLV (March 22, 2021), MDY and SPY (December 17, 2021), BIL (September 1, 2022)
and HYG (December 14, 2023). For HYG, LQD and TIP on November 1, 2021, please document your rounding
rules and raw precision. We need the underlying values before comparing precision.

## 3 · 付款依据 / Distribution teams, separate requests by fund

Subject — Dated issuer notices for distributions in the validation interval

Please provide the original declaration and final distribution schedule per original share for
the indicated fund and dates, including the security identifier, ex-date, record date, payable date,
currency, cash components, revision identifiers and publication timestamps. For VNQ (CUSIP 922908553),
the outstanding first-fold record dates are June 25, September 27 and December 28, 2021.
We need independent ex-date and payable-date evidence. A tax form stating a record date alone leaves
both questions open. Please identify any schedule cancelled before payment.

Internal routing — Filter [66 review rows](review_ledger.csv) by issuer. Consult the
[second review](additional_issuer_checks.csv) before requesting original US notices for the three 2026 QQQ
records, any post-notice DBC revisions, remaining VNQ records and exact terms for disputed amounts.
Evidence of a scheduled date does not establish broker receipt.

## 4 · XLF 与 XLRE / Security distribution and price fields

Subject — XLF distribution of XLRE, September 2016

Please address the [prior field-level questions](../data_reconciliation_2026-11-13/xlf/vendor_inquiries.md)
and distinguish the share ratio, valuation substitute, adjusted historical price and executed trade.
For September 19, please explain whether the displayed open represents a reference price, listing-market
opening auction or first eligible consolidated trade. Please supply primary trade identifiers and
corrections. A separate custodian response should establish delivery, fractional entitlements and any
cash in lieu. Do not infer tradability from the reference value.

## 5 · 第三方历史行情 / Historical market-data desk, coverage request only

Subject — Historical opening and closing field definitions and sample coverage

Please confirm availability, venue coverage, permitted research use and sample terms before quoting
historical data. We have not authorized a purchase. Our first sample is December 19, 2008
(22 opening and one closing differences), followed by June 9, 2006, June 20 and December 16, 2008,
March 19, 2010, September 19, 2016, October 30 and December 4–7, 2017.
Please separate the primary listing auction, first eligible regular-session consolidated trade,
official close and last eligible trade. We need exchange and tape identifiers, session and time zone,
sale-condition eligibility, adjustment basis, raw OHLC, late prints, cancellations, corrections and
historical symbol mapping. Please identify unavailable fields and dates explicitly.

内部核验先按[父快照逐日清单](window/parent_daily.csv)定位集中争议日，再回查原始证券及字段。
先比较定义与修订时点，再逐条判断。禁止以第三源多数票、拟合因子或批量豁免替代裁决。

Internal review starts with the [session queue](window/parent_daily.csv) and then the original ticker
and field. Compare definitions and revision times before case-by-case review. No majority vote,
fitted adjustment or bulk waiver is authorized.
