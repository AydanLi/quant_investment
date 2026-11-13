# XLF 证券分配：待审证据包

[English](README_EN.md)

本包于 2026-09-30 采集。所有材料均待人工核验，没有任何真实材料被自动标为 VERIFIED，也没有自动接受数据异常。原文件摘要和实际下载时间见 `retrieval_manifest.json`。

| 材料 | 下载结果 | 可核对内容 | 仍不能证明 |
|---|---|---|---|
| [发行人 SEC 年报](https://www.sec.gov/Archives/edgar/data/1064641/000119312516786454/d235287dncsr.htm) | 原 HTML 返回 HTTP 403；失败响应已保存；网页阅读器可读 | XLF 持有人获每股 0.139146 股 XLRE，登记 2016-09-21，支付 09-22 | 本地原文件摘要、碎股与现金替代细则 |
| [SSGA Form 8937](https://www.ssga.com/library-content/products/fund-docs/etfs/us/tax-documents/US-Form-8937-XLF-Signed-New.pdf) | 已保存 PDF，逐页核对 | 附件列明除权 09-19、登记 09-21、支付 09-22；税务分类资料；签署 11-15 | 不能将税务金额直接记为现金或推导通用经济成本分配；发布时间未知 |
| [BOX Memo 203915](https://boxoptions.com/assets/BOXOnnMemo203915.pdf) | 已保存 PDF，核对第 1 页 | 09-16 公告相同日期，期权交割数量当时仍待定 | 期权可交割物不能代替本项目现金账户的碎股交付事实 |
| [Tiingo EOD 字段定义](https://www.tiingo.com/documentation/end-of-day) | 已保存 HTML | 原始/调整价格、divCash、splitFactor 的通用说明 | XLF 该次事件为何记为 divCash、具体字段转换与历史适用范围 |
| [Yahoo adjusted close](https://help.yahoo.com/kb/finance-for-web/adjusted-close-sln28256.html) | 已保存 HTML | 调整收盘价纳入拆股与分配的通用说明 | XLF 的 synthetic split 是否影响 Open/High/Low/Close/Volume/Dividend，以及准确转换规则 |

SSGA 原附件标题出现 “September 31, 2016”，这是文件原文；未擅自更正原文件。记录日、除权日、支付日取附件实际事件行，仍需人工核验。三个草稿的 `published_at` 保持空值，实际入库时间由系统生成。

`xlf_distribution_draft.json` 保留完整证券应收，交付规则为 UNCONFIRMED，成本分配待确认。发行人约定日期不自动证明碎股全部交付。SEC 比例来源可在线核对，但原 HTML 抓取失败在草稿中明确记录。两份 `xlf_*_basis_draft.json` 的转换因子及范围保持未知，不用价格比拟合。供应商证据各有独立 `event_id` 修订链；其 `terms.event_id` 指向同一发行人事件。

`snapshot_6_issues.json` 包含 7,491 条 BLOCK 的指纹、原始双源 OHLCV、前序记录、当日行动、来源和已有裁决状态；这是只读导出，不是重新 QA 或原始哈希验签。`pending_issue_review.csv` 提供逐项待审入口，`baseline_summary.json` 保留分类、证券和日期段汇总。主源 2,761、次源 2,757 条股息记录均缺付款证据，两源数量不能相加当作独立权益事件。导出时最近完整会话为 2026-09-29，快照最新会话为 2026-07-17。

迁移成功后，仅导入草稿的命令示例：

```powershell
.\.venv\Scripts\python.exe -m scripts.import_economic_evidence --manifest reports/round4_evidence/xlf_distribution_draft.json --recorded-by evidence-collector
.\.venv\Scripts\python.exe -m scripts.export_snapshot_issues --snapshot-id 6 --output reports/round4_evidence/snapshot_6_issues_new_export.json
```

核验后需要新经济视图和受影响事件前的研究/影子重放。待核验资料不解除阻断，不沿用旧批准，不构成前瞻或券商成交证据。

## 本轮重采

本轮重采已产生快照 7，旧基线文件保持不变。新 QA 为原始 7,463 项、证据解释 0 项、剩余
7,465 项；全部待审，尚未批准。主源 HYG 和两路 VIX 只到 09-29，其余 ETF 覆盖至 09-30。
付款证据覆盖为零。不同日期及 QA 版本不能直接以问题数差额认定修复数量。

- [新采集与覆盖汇总](snapshot_7_summary.json)
- [7,465 项待审清单](snapshot_7_pending_review.csv)
- [导出文件摘要](snapshot_7_manifest.json)与[原始哈希检查](snapshot_7_raw_hash_checks.json)
- [迁移旧内容核对](migration_preservation.json)、[解析性能实测](tiingo_actions_parse_benchmark.json)
- [只读就绪报告](readiness_after_round4.json)与[最终源码身份](final_source_identity.json)
- [828 项全量验收](validation_summary.json)与[完整日志](final_validation.log)

第一次采集的[本地中断记录](local_parse_interrupted_2026-09-30.json)明确没有持久化响应，不能
记作供应商失败。后续采集在保守的一小时窗口自然结束后成功保存，仍因质量门阻断。
