# XLF Event Inquiry Drafts

Language: [中文](vendor_inquiries.md) | English

Status: `DRAFT_NOT_SENT`. The user must choose recipients and a delivery route. No email, support ticket or other message has been sent.

## To Tiingo Data Support

Subject: XLF September 19, 2016 noncash distribution — EOD encoding and historical raw-price basis

We are reconciling XLF's distribution of XLRE securities. The issuer's historical workbook `dividend!B11831:G11831` contains XLF, September 19/21/22, 2016 and 0.139146. Its generic dollar-dividend heading alone is not evidence of a cash payment. We need event-specific definitions rather than a conversion fitted from price ratios.

Our preserved Tiingo observations, from snapshot 7, are:

| Date | Open | Close | divCash | splitFactor |
|---|---:|---:|---:|---:|
| 2016-09-16 | 23.75 | 23.62 | 0.114386 | 1.0 |
| 2016-09-19 | 19.35 | 19.31 | 4.44014886 | 1.0 |

Please provide an archiveable explanation or original event record:

1. Does `divCash=4.44014886` represent a cash dividend, a monetary valuation of distributed securities, or a combined amount? Please specify event classification, formula, price/share units and valuation date.
2. Do `open/high/low/close/volume` around the event retain the shares and prices actually traded at the time? Please distinguish raw from adjusted fields.
3. How is the ordinary quarterly dividend separated from this special distribution? Is the September 16 dividend restated into a different historical share unit?
4. Is an event-specific price conversion applied? If so, provide affected fields, exact bounds, formula and published factor authority. If not, please explicitly confirm the as-traded basis of the raw fields.
5. Please confirm the opening-price definition, session/market and source behind September 19 Open 19.35. Another publication reports about 19.18; we have not adjudicated either value.
6. Has this event or related price history been revised? Please provide correction notices, versions and links between original and revised records.
7. If payment/delivery information is available, distinguish issuer schedules from customer-account receipts, fractional treatment and cash in lieu.

Please include accessible source URLs or original files and actual publication times, stating unknowns explicitly. No customer-account information or credential keys are requested.

## To Yahoo Finance / Historical Data Support

Subject: XLF September 19, 2016 `splitFactor=1.231` — noncash distribution encoding and historical OHLCV

The historical data returned through `yfinance` records a 1.231 split event for XLF, while issuer material describes an XLRE security distribution. Preserved supplier/library observations are below; they are not values inferred by us:

| Date | Open | Close | Event field |
|---|---:|---:|---|
| 2016-09-16 | 19.293258666992188 | 19.187652587890625 | dividend 0.092608 |
| 2016-09-19 | 19.18000030517578 | 19.309999465942383 | splitFactor 1.231 |

Please provide a verifiable explanation:

1. Is 1.231 a data-adjustment representation or an actual change in XLF shares? How does it map to the XLRE distribution and the original event classification?
2. Which historical `Open/High/Low/Close/Volume/Dividends/Adjusted Close` fields are affected? Do ordinary splits, security distributions and dividends follow different rules?
3. Specify exact bounds, share units and the published conversion formula/factor authority for each affected field. We will not infer a rule solely from observed ratios.
4. What share basis applies to the September 16 dividend value 0.092608? Was it restated for a later action, and under what rule?
5. Confirm the definition, market/session and source of September 19 Open near 19.18. Another publication reports 19.35, while both closes are about 19.31.
6. Distinguish Yahoo's upstream record from client-library processing. If a known issue or correction exists, provide the original record, correction time and version notice.

Generic adjustment documentation alone cannot authorize this event-specific transformation. Please provide event-specific material, an original download or an archiveable reply, retaining unknown fields as unknown.

## Optional Follow-Up for Issuer Document Support

The issuer workbook and tax form provide reviewable ratio/date material. We still need final event terms, fractional delivery or cash-in-lieu rules for ordinary cash accounts, and clarification of the tax-form amounts. Please distinguish scheduled terms from a particular broker's actual receipt and provide original notices with revision links. This follow-up is a saved draft only.
