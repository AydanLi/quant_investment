# Quant System v3 第五轮工程与验收记录

中文 · [English](remediation_round5_en.md) · [使用方法](../README.md) · [架构](../quant_system_architecture_overview.md)

2026-12-12，纽约时间。基线为本地审查报告 `reports/quant_system_audit_2026-12-12.md`、
提交 `a174dff` 和 Alembic `b18e7c9f3a42`。本轮代码尚未提交，复核时以报告中的提交、源码摘要和依赖清单共同识别版本。

## 结论及恢复顺序

[就绪报告](../reports/data_reconciliation_2026-12-12/readiness.json)只检查前置条件。三阶段均未就绪。

| 阶段 | 当前结果 | 下一步 |
|---|---|---|
| 历史研究 | 已复现窗口及合格池，7 项双源阻断和 1 项权益冲突挡住真实评分 | 先确认 BIL 权益，再逐条确认来源差异和应付日，重建新快照后复跑单窗口 |
| 正式准入 | UV-001 为草稿，缺批准政策、合格快照及付款证据 | 完成连续外层账户、0/3/6 月偏移及原协议成本场景后，按人工批准的投资池和研究政策运行原有 135 个候选 |
| 模拟执行 | 无已验证冻结版本、账户周期、成交或观察记录 | 独立验证冻结运行时和当前执行快照，明确观察模式后才可启动。历史回放不能抵扣前瞻期 |

没有写入业务库、批准策略、联络供应商、购买数据或连接券商。未改变策略候选、成本、风险门限或人工批准规则。

## 缺陷与回归

| 工作 | 行为和验证入口 |
|---|---|
| M0 | 验收仅恢复自身改动的环境字段，保留继承的空 Git 配置值。就绪报告分别计算原始、解释、新增、裁决和剩余量。次源的用途限制也有效。见 [Windows 验收](../tests/test_round3_operations.py)、[就绪测试](../tests/test_readiness_report.py) |
| M1 · P0-1、P0-3、P1-1 | [共用加载器](../research/snapshot.py)传入数据库地址，核对契约、原始数据、经济证据和裁决身份。重述只可作历史研究，独立风险验证在读取留出数据前拒绝。WARNING 仅作显式诊断，保留警告代码、来源和版本，需重新质检才能进入正式路径 |
| M1 · P0-2、P1-3 | [研究回归](../tests/test_round5_research.py)覆盖前收 100、开盘 77、收盘 100 的跳空，15% 止损超限约 7.943 个百分点。高水位只在正式收盘更新。开收盘缺少可信估值时拒评，同一次停机跨窗只计一次且保留最严重超限。NYSE 日历排除残窗，完整 60 个月允许一次停机 |
| M2 · P0-4、P0-5 | [信号回归](../tests/test_paper_signal_binding.py)覆盖自洽重算哈希的篡改、池外目标、旧账户、批准时限和伪造流动性。冻结配置决定截止时间。按受信收盘和成交量重建最近 60 个连续交易日成交额中位数，信号与周期原子发布。草案和重放复用同一证据，合法交付与清算单独处理 |
| M2 · P1-2、镜像 | [初始化回归](../tests/test_round5_initialization.py)覆盖重述快照分离、当期检查与失败回滚。账户、时钟和验证记录同一事务。[镜像回归](../tests/test_mirror_optimization_result.py)保留现金与小权重，拒绝未来信号和不完整授权，镜像只读 |
| M3、M5 | [窗口回归](../tests/test_research_window.py)在合成行情上完成固定单窗口。缺应付日返回 `PROVISIONAL_CASH_FLOWS`。另测预热、证据隔离、历史截止日、篡改和写保护。真实数据评分尚未开始 |
| M4 | [付款预检](../tests/test_payment_preflight.py)与 [VIX 预检](../tests/test_vix_preflight.py)覆盖摘要、身份、日期、修订、重复、迟到和供应商错误。所有候选保持人工待审 |

## 真实诊断

[结构化报告](../reports/data_reconciliation_2026-12-12/window/report.json)和[逐项问题](../reports/data_reconciliation_2026-12-12/window/issues.csv)
来自快照 8。只读验证父契约、原始行情及经济视图，在内存切出双源数据，不继承父快照的裁决。
保留父快照发布时钟、证据已知时钟和父级质量结果。窗口完整性按指定截止日的 NYSE 正式收盘判断，
较早的历史截断不会把证据可知时间提前。付款只继承父快照已绑定且权益相同的区间内事件。

2018-01-01 起的行情用于预热，研究从 2018-04-01 开始，截止 2026-11-12。
24 只风险 ETF 加 BIL，月度信号，T+1 开盘，固定基线 7 bp。下表是日历与特征检查结果。

| 偏移月数 | 首个信号日 | 合格风险 ETF | 首内层起止 | 交易日 | 完整外层 |
|---:|---|---:|---|---:|---:|
| 0 | 2021-03-31 | 23 | 2021-04-01 至 2022-03-31 | 253 | 3 |
| 3 | 2021-06-30 | 24 | 2021-07-01 至 2022-06-30 | 252 | 3 |
| 6 | 2021-09-30 | 24 | 2021-10-01 至 2022-09-30 | 252 | 3 |

诊断返回 2，`diagnostic_only=true`、`admitted=false`、`actionable=false`、`baseline=null`。
父快照相对发布时钟滞后 1 个交易日。窗口相对指定截止日滞后 0 日，另有 50 条极端收益提示及 11 条开盘差异警告。
三组外层窗口仅完成切分。后续先复跑真实固定基线，保留未到期应收，再验证连续账户、跨窗风险及不同成本。

## 数据取证与人工复核

以[合并后的 66 项待审清单](../reports/data_reconciliation_2026-12-12/review_ledger.csv)为当前入口。
筛选 `first_fold=True` 可直接查看首窗口的 12 笔。每行保留父快照、权益摘要、原始争议、来源及下一项核查。
这些类别描述原件覆盖情况，尚无一项得到人工批准。

| 证据状态 | 首窗口 | 全验证区间 | 待办 |
|---|---:|---:|---|
| 有金额和日期原件 | 5 | 40 | 比对原始份额、修订、可知时间和适用范围 |
| 仅部分字段或缺静态原件 | 3 | 9 | 补 VNQ 2021 年日程，归档 QQQ、VNQ 2026 年美国分配原件 |
| 金额或权益口径冲突 | 4 | 17 | 先查 BIL，再查原始精度、币种、拆股及组成 |

各批次的取证过程如下。旧表保留当时的分类。

1. [优先八项](../reports/data_reconciliation_2026-12-12/supplement/priority.csv)中，BIL 2022-03-01
   双源分别为 0.0215 和 0.022 美元，[State Street 历史分配表](https://www.ssga.com/library-content/products/fund-data/etfs/us/spdr-etf-historical-distributions.xlsx)
   的 `dividend!B59:I59` 为零。暂不认定权益存在或取消。先取原公告、撤销记录及供应商修订。
   若证实有误且无法回修，另审绑定原始修订号、证据版本和生效时间的研究专用更正。当前没有启用更正。
2. QQQ 2020-09-21 已在 [Invesco 税务中心](https://www.invesco.com/us/en/accounts/tax-center/etf-tax-center.html)
   的 2020 年工作簿 `Primary ICI Report!A1820:J1820` 定位，CUSIP 46090E103，每份 0.38824 美元，
   登记日 09-22，应付日 10-30。保留工作簿使用限制和 2023-09-18 修订标记。QQQ 及另外六项
   XLV、MDY 两笔、SPY、BIL 2022-09-01、HYG 都有支持主源的发行人线索，仍需人工裁决。
3. [首窗口 12 项](../reports/data_reconciliation_2026-12-12/supplement/first_fold.csv)中，4 笔 QQQ 的除息日及主源金额匹配。
   4 笔 VNQ 只核对了 [2021 年](https://investor.vanguard.com/content/dam/retail/us/en/pdfs/taxes/form8937-real-estate-index-fund-etf-shares-012022.pdf)
   和 [2022 年](https://investor.vanguard.com/content/dam/retail/us/en/pdfs/taxes/form8937-real-estate-index-fund-etf-shares-012023.pdf)
   Form 8937 第 14 栏的登记日与金额。后续已补 2022 年 3 月一笔的日程，其余三笔仍缺除息日和应付日原件。
   2021-11-01 的 HYG、LQD、TIP 各有金额精度差异，另有上述 BIL。未按四舍五入自动接受。
4. [全验证区间 66 项](../reports/data_reconciliation_2026-12-12/supplement/validation_gaps.csv)覆盖 2021-04 至 2026-09，
   包含首窗口。20 笔 QQQ 有除息日和金额佐证，另有 4 笔 VNQ 部分线索。余下 42 笔含 2026 年 QQQ 3 笔、
   VNQ 18 笔、DBC 4 笔和 17 笔金额或口径争议。[补充统计](../reports/data_reconciliation_2026-12-12/supplement/summary.json)
   保留原待审列和独立补充列。各表重叠，确认、导入、券商回执均为零。
   [第二批七项核查](../reports/data_reconciliation_2026-12-12/additional_issuer_checks.csv)从上述 42 笔中另查 4 笔 DBC
   和 3 笔 QQQ。DBC 的 [2022](https://www.invesco.com/us-rest/contentdetail?contentId=d80df7ad-d488-415b-9d1b-5400a558b976&dnsName=us)、
   [2023](https://www.invesco.com/us-rest/contentdetail?contentId=5cf5cf18-89ef-4343-94e2-2e6d926ca93c&dnsName=us)、
   [2024](https://www.invesco.com/us-rest/contentdetail?contentId=083ba7fa-a1de-4f70-9b8e-e77ff1228dac&dnsName=us)、
   [2025](https://www.invesco.com/content/dam/invesco/us/en/documents/tax-centre/Distribution-Qualified-Notices-25.12.09.pdf)
   分配公告均能匹配 CUSIP 46138B103、除息日及金额，并列出登记日和应付日。
   QQQ 仅以[季度分配构成表](https://www.invesco.com/content/dam/invesco/hk/en/pdf/INV-Composition-of-dividend-payments-Invesco-QQQ-ETF.pdf)
   佐证金额。[美国产品页](https://www.invesco.com/us/en/financial-products/etfs/invesco-qqq-trust-series-1.html)
   检索到的日期尚未取得包含相应行的静态原件。[原件摘要与限制](../reports/data_reconciliation_2026-12-12/sources/notices.json)单列。
   两批合计 24 项有除息日和金额原件，7 项有部分线索，另 35 项为 18 项 VNQ 和 17 项金额或口径冲突。
   第三批用 CUSIP 922908553 和登记日，将 [Vanguard 份额税表](https://investor.vanguard.com/investor-resources-education/taxes/form-8937)
   与 [2022](https://personal1.vanguard.com/pdf/RTDIVDAT-082022-RETAIL-8-31-22.pdf#page=27)、
   [2023](https://personal1.vanguard.com/pdf/PIDIVDAT_2023.pdf#page=26)、
   [2024](https://personal1.vanguard.com/pdf/PIDIVDAT_2024.pdf#page=28)、
   [2025](https://investor.vanguard.com/content/dam/retail/publicsite/en/documents/taxes/DIVDAT_012025.pdf#page=30)
   日历配对，核对了 16 笔 VNQ，含首窗的 2022-03-23。2026 年三笔仅有
   [产品页索引](https://advisors.vanguard.com/investments/products/vnq/vanguard-real-estate-etf?holding=true)线索。
   [逐行转录、页码和摘要](../reports/data_reconciliation_2026-12-12/sources/vnq_notices.json)单列。
5. [原始批量预检](../reports/data_reconciliation_2026-12-12/sources/issuer_preflight.json)对 2,847 项完成比对。
   2,529 项金额及日期顺序匹配。[其余 318 项](../reports/data_reconciliation_2026-12-12/full_history_gaps.csv)
   包含金额或口径 135 项、日期顺序 2 项和未匹配 181 项。该统计在补充 Invesco 与 Vanguard 之前，按原值保留。
   发行人日程不证明到账。原始登记、确认人、发布时间与接收时间须分列。复核后才可通过
   `scripts.import_payment_evidence` 逐项登记和修订，重新质检新快照，从受影响除息日前重放。
6. [全历史原表](../reports/data_reconciliation_2026-11-13/acquisition/snapshot_8_pending_review.csv)保留 2006 年起的历史。
   7,457 原始减 0 解释加 2 新增，人工接受 0、拒绝 0、未审和未解均为 7,459。
   [逐日汇总](../reports/data_reconciliation_2026-12-12/window/parent_daily.csv)中 2,720 个交易日有价格争议，
   开盘 4,131 项、收盘 3,204 项。先查 2008-12-19 的 22 个开盘和 1 个收盘。
   XLF 分配条款、价格调整口径与开盘成交定义分开核实。[询证草稿及第三方字段需求](../reports/data_reconciliation_2026-12-12/vendor_inquiries.md)
   未发送。不拟合价格、不多数表决、不批量豁免。

## 复跑与时效

- [README 命令](../README.md)的窗口及预检输出目录必须全新。预检读取 `.runtime/review_20261212/issuer/`
  下九份 [iShares 原件清单](../reports/data_reconciliation_2026-12-12/sources/ishares.json)对应的 HTML 和上轮 State Street 文件。
  默认额外核验 `windows.json`、`candidate_comparison.csv`。`--issuer-only` 可跳过旧派生文件，仍需原件和清单。
  两种模式生成的四张原始 CSV 摘要一致。全表位于本机 `.runtime/round5_evidence/payments/all_events.csv`。
- 离线复跑 `python -B reports/data_reconciliation_2026-12-12/supplement.py` 需本机
  `.runtime/round5_evidence/{payments,invesco,vanguard}` 中的原始预检表、[工作簿清单](../reports/data_reconciliation_2026-12-12/sources/invesco.json)、
  [税表清单](../reports/data_reconciliation_2026-12-12/sources/vanguard.json)及对应原件。摘要不符即拒绝，原件未随报告再分发。
- 无本机原件时，可执行 `python -B reports/data_reconciliation_2026-12-12/assemble_review.py`
  重算清单并逐字节比对。它仅核对随包证据的关联、日期、金额与汇总，无法替代原件核查。
- [VIX 探测](../reports/data_reconciliation_2026-12-12/sources/vix.jsonl)仅覆盖一次周末后的执行周期，三次探测含一次连接错误。
  纽约时间 12 月 12 日 19:34 观测到 Cboe 至 12 月 11 日、FRED 至 12 月 10 日，本次跳过采集。
  首次观测时间无法证明供应商的首发时间。12 月 14 日 09:25 前是否会齐备仍未知。
  继续按普通、月末、周末后去重统计。若持续错过截止，分别评估带时间戳的独立来源和延后执行对覆盖、成本、
  信息集及 T+1 假设的影响，单独审批。当前未替换数据源或改动截止时间。

## 工程验收与兼容性

- 验收前复现了空 Git 配置丢失、初始化残留、镜像权重和阶段统计问题。第二次复核另复现次源限制遗漏与主动截断误判。
- 准入按协议重建窗口并逐一核对编号及训练、验证日期，拒绝重复年度。已封存结果按清单截止日检查，
  未封存结果只能核对至所报末窗。信号入库、草案、批准按事件时间排序。已知证券应收需要估值，可卖交付还需要成交额证据。
- 首轮全量 920 项通过，影子账本夹具 8 项报错。只读影子回放现明确输出 WARNING 和警告代码，保持非执行状态，
  仍拒绝过期、未解决的阻断与账本篡改。[影子回归](../tests/test_shadow_economic_view.py)等 24 项集成复测通过。
- 审查基线列出的 5 个 P0、3 个 P1 和镜像缺陷均已修复并纳入回归。此结论限于已复现的工程缺陷，不消除数据或审批阻断。
- `scripts.validate_project` 最终通过，954 项通过，比 828 项基线增加 126 项。Python 3.14.3、68 个锁定依赖、
  `pip check`、空库升级、Alembic 差异和文档链接均通过。未设置临时 Git 覆盖。仅
  `tests/test_round2_research.py:235` 有一条既有 pandas FutureWarning。
  [完整验收日志](../reports/data_reconciliation_2026-12-12/validation.txt)去掉了本机路径前缀。
  原始日志保存在本机 `.runtime/round5_final.log`。原始日志与交付数据的 SHA-256 见[文件清单](../reports/data_reconciliation_2026-12-12/package_manifest.json)。
- `scripts.check_readiness` 退出 0，三阶段均返回 `ready=false`。工作库只读核对版本为 `b18e7c9f3a42`，
  快照仍为 8 个，父内容摘要未变。付款证据、账户、订单、成交、验证记录和策略版本表均为空。
  `git diff --check` 退出 0，仅有 Windows 换行提示。另查新文件空白、双语链接和原件摘要，
  在临时目录独立复现合并表，并确认摘要错误、金额改写、日期倒序、重复和覆盖均被拒绝。
- 本轮无新迁移。既有冻结版本受代码身份约束，代码变化后须按原流程复核。旧周期缺失 `SIGNAL` 绑定时停止并对账，
  避免重复成交。需要回滚时恢复匹配的代码与依赖，保留快照、裁决、账户和周期原始记录，不手工补写哈希。
