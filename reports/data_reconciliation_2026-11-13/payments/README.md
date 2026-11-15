# 付款证据候选与覆盖

[English](README_EN.md)

实际取得时间：2026-11-13 UTC。当前候选基线为新快照 8；原快照 7 的派生结果保留在
`snapshot_7/`，两者不合并计数。本包没有修改数据库，也没有导入
`CONFIRMED`、`VERIFIED` 或券商到账记录。所有候选均为 `PENDING_HUMAN_REVIEW`，审核人和裁决字段为空。

## 已取得的官方原件

[State Street 分配资料页面](https://www.ssga.com/us/en/individual/resources/documents/etf-dividend-distributions)
直接链接了本包保存的 [历史分配原始工作簿](spdr-etf-historical-distributions.xlsx)。原 HTML、工作簿和
[Tiingo 分配接口说明](https://www.tiingo.com/documentation/corporate-actions/dividends)均取得 HTTP 200，
URL、实际下载时间、字节数、SHA-256 见 [采集清单](retrieval_manifest.json)。工作簿未修改。

读取 `dividend` 工作表的原始单元格值，不执行公式，不推定缺失日期。日期列为 `EX-DATE`、
`RECORD DATE`、`PAYABLE DATE`；金额原列分别保留现金分配、短期及长期资本收益值。
`published_component_sum` 只是已公布金额分量的合计，空单元格仍单列保留，不填造额外分配。
金额比较采用 Decimal 精确相等，不四舍五入，不更改系统 QA 容差。

## 基线覆盖与候选

| 项目 | 数量或结果 |
|---|---:|
| 原始股息行：主源 / 次源 | 2,845 / 2,841 |
| 按 ticker + ex-date 去重的原始事件 | 2,848 |
| 排除 XLF 已知非现金分配后待核对事件 | 2,847 |
| 官方历史表匹配候选 | 1,084，均为独立事件，无重复发行人行 |
| 日期有效且金额与主源精确相等 | 967 |
| 金额或份额口径需核对 | 116 |
| 发行人原表日期顺序非法 | 1 |
| 在所下载 SSGA 表中没有对应事件行 | 1,763 |
| 数据库实际付款证据 | **0，保持不变** |

发行人路由及年度计数见 [逐年覆盖表](snapshot_8/coverage_by_issuer_year.csv)；路由用于安排取证，不能替代
发行人法律实体或历史证券身份核验。SSGA 组有 1,085 个基线现金候选事件，匹配 1,084 个；未匹配的是
`MDY|2020-03-20|dividend`。其余为 iShares / BlackRock 1,583、Invesco 96、Vanguard 83 个事件，
这次未下载这些发行人的付款原件。支持证券 XLRE 的事件单独计入覆盖，不加入策略 Universe。

- [逐项待审候选 CSV](snapshot_8/issuer_payment_candidates.csv)及[含原始双源记录的 JSON](snapshot_8/issuer_payment_candidates.json)
- [未匹配事件](snapshot_8/missing_payment_events.json)
- [完整覆盖摘要及实际检查](snapshot_8/payment_coverage_summary.json)
- [排除的非现金事件](snapshot_8/excluded_non_cash_events.json)

## 三个代表候选

| 证券 | 除息日 | 发行人公布支付日 | 公布金额分量合计 | 原单元格范围 |
|---|---|---|---:|---|
| SPY | 2026-09-18 | 2026-10-30 | 1.888834 | `dividend!B9191:I9191` |
| BIL | 2026-11-02 | 2026-11-05 | 0.308493 | `dividend!B3:I3` |
| XLF | 2026-09-21 | 2026-09-23 | 0.196537 | `dividend!B11791:I11791` |

这些金额均与快照 8 主源相等。BIL 10 月、11 月两条是相对于快照 7 新增的发行人候选；原先 1,082 条未混算。
尚未核验历史发表时间；当前下载不能成为过去已经拥有的前瞻证据。
发行人公布支付日也不证明具体券商账户已经到账。代表候选仍未批准或导入。

## 必须保留的异常

1. `dividend!B11831:I11831` 的 XLF 2016-09-19 行写有 `0.139146`，但已知事件是分配 XLRE 证券。
   通用 `DIVIDEND ($)` 列标题不能将该值解释成现金。完整排除该事件，不创建现金支付候选，不推定碎股到账。
2. `dividend!D227:F227` 的 BIL 行是除息 2008-03-03、支付 2008-02-11，支付日早于除息日。
   原值不改，状态为 `INVALID_PUBLISHED_DATE_ORDER`，须另取发行人修正或公告；不得猜成 T+N。
3. BIL 2022-03-01：`dividend!G59` 为 `0.000000`，主源却为 `0.0215`。
   不能因找到了日期就批准金额；该行在 116 个非精确金额候选中保留。
4. 部分金额差异很小，可能涉及公布精度；本包不由差额推定取整规则、调整份额或接受异常。

## 接口权限与后续工作

Tiingo 公开文档列出 `paymentDate`、`recordDate`、`declarationDate`、`distribution`，同时包含
Beta/企业访问和较早的 EOD entitlement 说明，文档本身不能证明账号权限。
主线程唯一的 [SPY 权限探测](../acquisition/payment_capability_probe.json)返回 HTTP 403、空 body；
具体原因未知，不能自动归因为套餐、Beta 或配额。本任务未调用任何认证 API，未重试或切换 token。

优先按官方原表的事件身份和金额逐批核验；只有人实际审查后，才通过现有
`scripts/import_payment_evidence.py` 形成发行人日程证据。非现金行、非法日期、零值冲突、金额不一致和缺行
继续阻断对应现金流验收。新证据要生成新快照并从受影响除息日前重放，不改写旧成交；券商现金到账仍需
单独账户流水。`extract_candidates.py --snapshot-id 8` 默认输出到独立 `snapshot_8/`；若目录已存在则拒绝覆盖。
复现时显式指定一个尚不存在的目录，例如：

```powershell
.\.venv\Scripts\python.exe reports/data_reconciliation_2026-11-13/payments/extract_candidates.py `
  --snapshot-id 8 --output-dir .runtime/payment-candidates-review-new
```

提取器内含哈希、表头、无公式、事件分区、非现金排除和
三个代表值的可运行断言。

本次只分析发行人原表与明确指定的快照，没有证明每项现金权益均准确，也没有更改交易许可。
