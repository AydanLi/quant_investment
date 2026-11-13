# 第四轮：快照阻断与证券分配修复记录

语言：中文 | [English](remediation_round4_en.md)

更新日期：2026-09-30。本文记录实施与验证进度，不是策略批准文件。
软件全量验收和真实重采已完成；数据仍阻断，不能将工程通过写成策略或实盘准入。

## 1. 范围和基线

本轮从代码 `f97eb8d`、数据库 `9e5c7b3d1a20` 开始，处理 XLF 分配 XLRE 的经济模型、
供应商口径、不可变证据和安全退出。策略 Universe、美国 ETF 多头现金账户、成本场景、
人工批准和券商隔离保持不变。XLRE 是支持证券，不自动成为候选，也不移动早期研究窗口。

对快照 6 的只读基线导出保留了 7,491 个未解决 BLOCK，包括：

| 问题 | 数量 |
|---|---:|
| 跨源开盘差异 | 4,142 |
| 跨源收盘差异 | 3,226 |
| 公司行动数值差异 | 85 |
| 公司行动缺失/不匹配 | 11 |
| 未确认极端收益 | 26 |
| 跨源会话缺失 | 1 |

其中 XLF 有 5,449 项，但不能据此推定它们都可由同一转换解释。导出包含问题指纹、ticker、
日期段、双方原始值及前收、公司行动、来源和裁决状态；导出本身不会重新验签或裁决。
当时主/次源股息记录分别为 2,761 / 2,757 条，均无付款证据；两者不能相加作为独立权益数。
基线行情截至 2026-07-17；2026-09-30T19:49Z 检查时最近完整会话为 2026-09-29。

基线文件位于本地 `reports/round4_evidence/`：`snapshot_6_issues.json`、`baseline_summary.json`、
`pending_issue_review.csv`。这些数字不是新采集后的剩余阻断统计。

## 2. 行为变化与回归入口

| 缺陷或边界 | 修改后的行为 | 主要回归文件 |
|---|---|---|
| 分配错记现金/拆股 | 原始记录不动，经济视图按核验证据规范化；供应商两侧分别绑定来源 | `tests/test_economic_view.py` |
| 事后证据及可变身份 | 不可变修订、实际入库时钟和知识截止；旧批准不自动延续 | `tests/test_economic_evidence_store.py`、`tests/test_economic_view.py` |
| 权益、交付与碎股 | 100 股 XLF 对应 13.9146 股 XLRE 权益；权益保留、收盘交付和下一会话可卖分开 | `tests/test_security_distribution_accounting.py` |
| 安全退出、重启及账户冲突 | 未到账先减可卖持仓，到账后新批次审批；账户更新和相关流水共用事务 | `tests/test_security_distribution_paper.py`、`tests/test_economic_chain_stress.py` |
| 未知分配成本 | 现金/数量可计算；加买不覆盖未知基础，相关 P/L 及完整交易统计保持不足 | `tests/test_security_distribution_accounting.py`、`tests/test_economic_evidence_tools.py` |
| CLI 默认配置与展示 | 恢复真实快照契约；显示原始/解释/剩余问题、证券应收及交易 P/L 覆盖 | `tests/test_economic_evidence_tools.py`、`tests/test_dashboard_language.py` |

共享经济输入由 `load_economic_view` 加载；原始验签接口保留原算法。经济视图、QA、输入契约、
账本和冻结身份独立版本化。来源、转换、条款或支持行情变化产生新身份。总收益信号在除权日
只使用当日已知的源证券收盘和分配权益价值，未来接收证券报价不能改写过去信号。

证券应收按可信接收证券行情计入净值和风险，不能作为现金、购买力或可卖数量。
日期级交付在当日收盘处理；非交易日映射至其后首个 NYSE 收盘，下一会话可卖。碎股交付证据
不足的部分保留应收；现金替代必须绑定具体账户权益、数量、金额和日期，不能由理论份额推算。
待交付期间接收证券发生其他公司行动时明确阻断并报告依赖。

`CORPORATE_ACTION_ALLOCATION_PENDING` 允许可信的现金、数量、净值和风险继续计算，普通无依据
缺失成本仍受原守卫约束。历史成本和成交不重写。卖单 P/L 未知时不得删除该笔交易后展示完整
胜率或盈亏比。当前卖单批次完成与账户全部转现金分开；证券应收仍存在时不提前恢复回撤停机。

## 3. 公开资料与待核验工作包

| 来源 | 实际取得内容 | 限制 |
|---|---|---|
| [发行人 SEC 年报](https://www.sec.gov/Archives/edgar/data/1064641/000119312516786454/d235287dncsr.htm) | 网页读取到每股 XLF 对应 0.139146 股 XLRE | 原始 HTML 下载 HTTP 403；保存失败响应及摘要，不假装已有原文件 |
| [SSGA Form 8937](https://www.ssga.com/library-content/products/fund-docs/etfs/us/tax-documents/US-Form-8937-XLF-Signed-New.pdf) | PDF 成功保存；除权 09-19、登记 09-21、分配 09-22 及税务说明 | 税务分类不能直接替代通用经济成本分配；实际发布时间未知 |
| [BOX 2016 调整通知](https://boxoptions.com/assets/BOXOnnMemo203915.pdf) | PDF 成功保存；事件日期和期权合约交割说明 | 期权交割条款不能证明现金账户收到碎股或现金替代 |
| [Tiingo 字段说明](https://www.tiingo.com/documentation/end-of-day)、[Yahoo 复权说明](https://help.yahoo.com/kb/finance-for-web/adjusted-close-sln28256.html) | 通用字段定义网页已保存 | 没有证明 XLF 这次事件的逐字段转换规则；禁止用价格比拟合 |

`retrieval_manifest.json` 保存来源、实际采集时间、HTTP 结果、文件名和 SHA-256；全部材料保持
待人工核验。Form 8937 附件中的日期标题原文异常也保留，未擅自更正。三个导入草稿为
`xlf_distribution_draft.json`、`xlf_tiingo_basis_draft.json` 和 `xlf_yahoo_basis_draft.json`。
其中分配的 `delivery_rule=UNCONFIRMED`，`published_at=null`；供应商转换仍未知。

## 4. 工具使用和受控重评估

先使用一致备份完成迁移演练，确认数据库版本后再导入。只读导出支持 `--severity ALL`；
如显式传 `--as-of`，必须带时区。

```powershell
.\.venv\Scripts\python.exe -m scripts.export_snapshot_issues `
  --database quant_research.db --snapshot-id 6 `
  --output .runtime\snapshot_6_issues.json

.\.venv\Scripts\python.exe -m scripts.import_economic_evidence `
  --database quant_research.db `
  --manifest reports\round4_evidence\xlf_distribution_draft.json `
  --recorded-by <collector>
```

Manifest 顶层为 `kind`、稳定 `event_id`、`terms`、非空 `documents`，可选 `published_at`、
`supersedes_id`。文档项包含实际本地 `path` 和 HTTP(S) `source_uri`，可附 `sha256`、`locator`。
相对路径以 manifest 所在目录为根；声明的摘要必须匹配真实文件。不能在文件内填写 `status`
或 `recorded_at` 来自证核验或回填时间。

支持 `SECURITY_DISTRIBUTION`、`PRICE_BASIS`，以及有账户权益证据的 `SECURITY_CASH_SUBSTITUTION`。
默认导入 `DRAFT`。只有人工实际核验后才能显式选择 `--status VERIFIED`；撤销使用保留旧记录的
`--status REVOKED` 修订。修订需要引用 `supersedes_id`，不得原地修改记录。供应商口径记录的
`event_id` 分别标识主源和次源修订链；其 `terms.event_id` 引用同一分配事件，避免互相替代。

真实重采仍使用已配置主源和实际存储 Universe。支持证券的采集请求不等于正式候选资格。
HTTP 429、非法数据或供应商失败保留原响应及隔离诊断，不静默更换主源。取得核验后的经济和
付款证据时，创建新评估，而不是覆盖旧快照：

```powershell
.\.venv\Scripts\python.exe -m scripts.requalify_snapshot `
  --source-snapshot-id <source-id> --include-economic-evidence `
  --include-payment-evidence --evidence-known-at <actual-time-with-offset>
```

显式事后截止形成 `RESTATED_RESEARCH`；缺支持行情需要重新下载，不能靠重评估补造数据。
裁决及继承工具从 `snapshot_contract` 恢复配置，不能使用默认阈值给旧问题补签。
新 QA 同时展示原始问题数、证据解释数和剩余阻断数；未评估不是零。转换后仍异常的记录保持阻断。
核验修订后从最早受影响事件之前重新研究或影子回放，既有成交和实验保持原样。

## 5. 迁移与验证记录

增量链：`9e5c7b3d1a20 → af6d8c4e2b31 → b18e7c9f3a42`。
第一项增加经济证据及快照绑定；第二项绑定实际证据接收时间。旧无 `record_hash` 的记录保持
未知，不自动补签为可用于前瞻的已验证记录。

| 检查 | 本轮已确认结果 / 尚待记录 |
|---|---|
| 修改前相关基线 | 重新运行 40 项通过；不是本轮最终全量结果 |
| 一致副本迁移演练 | 升至 `b18e7c9f3a42` 后，38 张旧表的旧列哈希和记录数保持一致；完整性和外键检查通过 |
| 旧原始哈希 | 快照 1–3 原失败、4–6 原通过均保持；迁移未“修好”或覆盖旧哈希 |
| 工作库升级 | 已升至 `b18e7c9f3a42`；迁移前一致备份保留，旧草稿的接收时间不补签 |
| 新回归及联调 | 最终全量 828 通过、1 项既有 pandas FutureWarning；总验收 448.02 秒，依赖、新库迁移、迁移差异和文档链接检查通过 |
| 真实重采 / 新 QA | 采集记录 1 为 `CAPTURED`，新快照 7 为 `BLOCKED`；请求截至 09-30，原始 7,463 / 解释 0 / 剩余 7,465 |

独立审查补充的回归覆盖了：证据撤销或替代立即使旧前瞻绑定失效，无发布时间的撤销不回退到
旧核验版本；旧绑定仍可用于历史重放。显式证据截止即使没有改变事件，也不能标成前瞻证据。
现金替代的可用日期参与独立对账；账户经济金额相同但可用日期不同仍会阻断。上述修复未新增依赖。

首轮全量为 785 通过、22 失败；失败集中于回放时钟、付款叠加和展示兼容问题，未作为验收通过。
修复后的集中联调 163 项通过。回放保留所选视图的知识截止，模拟执行时间单独约束；前瞻入口
使用实际接收时钟。重述契约向特征和页面传播，裁决物化保留原经济绑定，影子账户使用同一经济输入。
影子 CLI 的 16 项专项验证包括证券流水核对及原数据库字节不变。最终全量使用隔离数据库并禁用网络，
运行期间经济源码身份保持不变；没有使用工作数据库执行测试。唯一警告来自既有研究测试的 pandas
空值拼接行为，不影响本次测试结果。完整记录见交付包的 `final_validation.log` 和 `validation_summary.json`。

本次真实采集请求为 2006-01-01 至 2026-09-30，原始哈希验签通过。主源 HYG 和两路 VIX
仍截至 09-29；其余 25 只 ETF 的主源及全部 26 只 ETF 的次源覆盖至 09-30，XLRE 包含在其中，
仍是支持证券。必需数据的共同覆盖为 09-29，`stale_sessions=1`。主/次源股息分别 2,832 / 2,828 条，
付款证据覆盖均为零。96 项行动差异和 26 项极端收益仍待审；新增两项经济阻断明确指出 XLF
证据为草稿及非现金事件尚未核验。不同日期和 QA 版本的计数不能直接当作本轮消除了多少缺陷。

较早一次采集因本地解析性能中断，未持久化响应、未生成快照，不能记作供应商失败。Tiingo
原实现对每条正常记录重复复制完整错误响应，产生平方级解析成本；现在只在实际失败时构造错误证据。
同一暖缓存 400 行、三次中位耗时从 1.938 秒变为 0.00141 秒，行动输出摘要一致。这仅衡量解析环节，
不代表网络或整次采集加速。新采集在中断后保守的一小时额度窗口自然结束后进行，没有重置供应商预算。

待审交付位于 `reports/round4_evidence/`：新问题 JSON、7,465 行 `snapshot_7_pending_review.csv`、
原始哈希检查、迁移旧内容核对、解析测量和 `readiness_after_round4.json`。真实研究重放尚未运行；
缺少核验证据且快照仍阻断，不能创建获批策略或把离线回归称为新历史研究结果。

相关回归入口：

```powershell
.\.venv\Scripts\python.exe -m pytest -q `
  tests/test_economic_view.py tests/test_economic_evidence_store.py `
  tests/test_security_distribution_accounting.py tests/test_security_distribution_paper.py `
  tests/test_economic_evidence_tools.py tests/test_dashboard_language.py
.\.venv\Scripts\python.exe -m scripts.validate_project
.\.venv\Scripts\python.exe -m alembic current
```

测试使用离线证据夹具不能证明真实供应商条款或券商交付。新事件产生后采用前向修复；需要
恢复时使用配套一致备份并重放已发生事实，不直接删除新字段后用旧账本继续运行。

## 6. 剩余关卡和完成标准

仍需人工逐项取得、核验或批准：XLF 供应商字段口径、交付/碎股/现金替代和成本分配证据；
全池付款资料和剩余原始数据差异；真实历史 ETF 候选、清盘及合并记录；冻结后未参与选优的
新样本；目标券商报价、部分成交、拒单、费用、碎股及独立对账记录。

历史投资池仍标 `CURRENT_UNIVERSE_BACKCAST` 且完整性为 false。`RESTATED_RESEARCH`、快照 6
旧数据重评估、本地模拟都不能冒充前瞻或 broker paper。365 天、12 次调仓、30 笔成交等既定
门槛保持不变，时间从对应阶段实际启动及持久化事件计起。

软件完成标准是经济链路正确、证据可审阅、剩余阻断有明确原因；不是强行清零 7,491 项，
也不保证盈利或实盘可用。使用入口见 [README](../README.md)，成熟度见
[项目简介](../PROJECT_OVERVIEW.md)，接口边界见[架构说明](../quant_system_architecture_overview.md)。
