# 32 条开盘价格差异待审包

语言：中文 | [English](README_EN.md)

本包仅整理数据来源与复核证据，不包含人工裁决。全部 32 条保持 `UNREVIEWED`，审核人、
裁决和证据引用字段为空。原始快照、成交、供应商资料和策略参数不变。

## 范围和选择

从快照 7 的原待审 CSV 选取 `SUPPLIER_PRICE_RECONCILIATION_REQUIRED` 分类、
`CROSS_SOURCE_OPEN_MISMATCH`，且次源原始 Open 精确等于当日 Close 的记录。
本专案排除 XLF 历史价格口径问题，不能将不同原因并成一批。

| 会话 | 数量 | 标的 |
|---|---:|---|
| 2008-12-16 | 16 | DBC, HYG, IEF, LQD, MDY, SHY, TLT, VNQ, XLB, XLE, XLI, XLK, XLP, XLU, XLV, XLY |
| 2010-03-19 | 16 | DBC, EEM, EFA, GLD, HYG, IWM, MDY, VNQ, XLB, XLE, XLI, XLK, XLP, XLU, XLV, XLY |

两日合计 20 个不同 ticker。`split_normalized_difference_bps` 来自原 QA 结果，
已经过系统现有拆股口径归一，不能直接用原始价格比再次复权。

## 已完成的来源核对

- [逐条完整证据](baseline_cases.json)：双源原始 OHLCV、前一行情行、除权日及拆股上下文、问题指纹。
- [逐条待审 CSV](baseline_cases.csv)：保留原待审字段并增加原 library Open/Close 及一致性结果。
- [可复现的只读导出](collect_baseline.py)：使用 SQLite `mode=ro`，调用现有原始快照和采集记录验签。

32 条均逐项验证三层一致：保存的 `yf.download` 原始 library result → provider 解析后资料 →
快照 7 行情。快照原始哈希及采集记录 1 的记录/压缩 payload 哈希均通过验证。
因此，这些 Open=Close 现象不是快照入库时才出现；仍未区分 Yahoo 上游数据与 yfinance
返回行为，也没有证明主源值就是实际交易所开盘。

保存的是供应商库返回值，不能称作原始交易所逐笔数据或原始 Yahoo HTTP 响应。
历史采集资料未记录当时运行进程的 library 版本，不据当前版本反填历史元数据。

## 新采集复核结果

本轮复用了主任务的唯一全 Universe 刷新：新采集记录 2、新快照 8。
新原始快照及采集记录哈希均通过验证。此子任务没有追加 Yahoo 或 Tiingo 请求。

| 结果 | 数量 |
|---|---:|
| 原 32 条仍有次源 Open=Close | 32 |
| 次源 OHLCV 任一字段较旧采集改变 | 0 |
| 主源 OHLCV 任一字段较旧采集改变 | 0 |
| 新 QA 仍列为 BLOCK | 32 |

[逐条新旧对照 JSON](refresh_comparison.json)记录新捕获原值、拆股上下文、当前问题和版本信息；
[逐条新旧对照 CSV](refresh_comparison.csv)便于人工复核。重复取得相同库返回值不能证明真实
交易所开盘；32 条全部保留待审。也不能用其他问题数量的减少来声称本专案已修复。

## 尚需核验

1. 对代表记录取得独立的常规交易时段开盘事实及字段定义，确认 Open 是开盘竞价、首笔合格交易或其他口径。
2. 核对 Yahoo/yfinance 是否存在字段替代、历史修订或特定日期处理；若主源被证明错误，需修订重采。
3. 人工将有完整证据的处理绑定到问题指纹和适用范围；未证实的记录继续阻断。

本包没有独立验证真实历史开盘，没有接受任何异常。`issue_exception` 只接受差异，不能改正错误 OHLC。
需要供应商回答的问题：这两日所列 ETF 的 Open 为何与 Close 完全相同？适用的开盘定义是什么？
是否有历史纠正记录？能否提供该日独立报价与修订依据？询证只能由用户另行发送，本任务未发送任何消息。

原始 CSV 路径：`reports/round4_evidence/snapshot_7_pending_review.csv`。
本目录生成物不修改数据库，不授予策略、前瞻或实盘准入。
