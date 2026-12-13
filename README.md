# Quant System v3

语言：中文 | [English](README_EN.md)

面向个人研究的 ETF 动量轮动平台。项目重点不是生成一条漂亮的历史净值，
而是让每个研究结论都能追溯到代码提交、不可变数据快照、ETF 宇宙版本、
预注册参数、成本假设和执行记录；任一关键证据缺失时，系统默认失败关闭
（fail closed）。

> 第四轮修复基线为 `f97eb8d` / 数据库 `9e5c7b3d1a20`。基线快照 6 的 7,491 个
> 未解决项已只读导出；这不是新采集后的剩余项统计。当前工作加入证券分配证据、
> 经济视图和证券应收账本。实际采集、迁移及验收进度见[第四轮记录](docs/remediation_round4.md)。
> `DRAFT` 文件不解除阻断，历史重建不能成为前瞻证据。工程修复不授予策略准入、
> broker paper 验证或实盘资格。
> 2026-09-30 重采已生成快照 7：原始阻断 7,463、证据解释 0、剩余 7,465；
> 共同覆盖仍截至 09-29，付款证据尚缺。工作库已升至 `b18e7c9f3a42`。
> 2026-11-13 取证及重采新增快照 8：原始阻断 7,457、解释 0、剩余 7,459；ETF 到 11-13，
> 两路 VIX 到 11-12。已整理 1,084 个发行人付款候选，均未确认或导入。
> 本次结果及待审材料见[数据差异取证包](reports/data_reconciliation_2026-11-13/README.md)。
>
> 2026-12-12 第五轮已复现独立窗口。7 项双源冲突及 1 项 BIL 权益争议阻止真实评分。
> 历史研究、正式准入和模拟执行均未就绪。见[第五轮工程与验收记录](docs/remediation_round5.md)。

## 文档入口

| 文档 | 用途 |
|---|---|
| [项目简介](PROJECT_OVERVIEW.md) | 项目定位、策略轮廓、成熟度和当前结论 |
| [架构说明](quant_system_architecture_overview.md) | 数据流、治理状态机、存储模型和执行边界 |
| [经济链路修复与验收](docs/remediation_status.md) | 问题—修改—测试对应、迁移与外部关卡 |
| [第二轮修复与验收](docs/remediation_round2.md) | 48 项处置、付款证据、政策版本、账户清算与回归 |
| [第三轮修复与验收](docs/remediation_round3.md) | 安全减仓、输入证据、统一实验与迁移回归 |
| [第四轮快照与证券分配修复](docs/remediation_round4.md) | XLF 证据、经济视图、证券应收、迁移及待审关卡 |
| [第五轮工程与验收记录](docs/remediation_round5.md) | 风险、模拟执行、独立窗口、证据清单和恢复条件 |
| [运行手册](docs/upgrade_v3_runbook.md) | 数据事故、准入、本地模拟、停机和恢复流程 |
| `docs/personal_research_operating_profile.md`（仅本地，不纳入 Git） | 账户、税务、数据源、告警和历史宇宙约束 |
| [ETF 投资池实验室交付](docs/universe_lab_delivery.md) | 探索功能、迁移、验证与限制 |

历史审计报告仅在本地留存，不作为版本库文档入口或当前准入证据。

## 核心能力

- Tiingo ETF 原始日线/公司行动为主源，Yahoo 为 ETF 交叉校验；VIX 使用
  CBOE/FRED 路径。
- 原始数据、公司行动、供应商修订和使用结果均保存为可追溯的不可变快照。
- 原始验签与版本化经济视图分离；证券分配、供应商口径和支持行情绑定各自证据，
  证券应收独立于现金和可卖持仓。
- 数据质量裁决绑定具体快照、问题指纹、原始数据哈希、ticker、日期、证据和
  操作人；禁止整个 ticker 或整段历史通配放行。
- 月频 ETF 动量轮动、市场区制、波动率缩放和 sample covariance 风险模型。
- 持股数量与现金账本、T+1 原始开盘执行、自然权重漂移、T+1 结算和成本/冲击
  建模。
- 固定 135 个候选的嵌套扩展窗口准入；所有候选和失败结果必须持久化。
- SQLite 持久化的本地 `REPLAY_OPEN`：信号、人工批准、幂等成交、结算、对账、
  风险事故和 Pushover 重试。
- 只读因子归因、Monte Carlo 和 Robinhood 镜像；正式 Streamlit Dashboard
  支持显式运行并保存研究实验，以及 ETF 投资池探索。

## 能力边界

| 能力 | 当前状态 | 不能据此证明 |
|---|---|---|
| 双源数据与裁决 | 已实现；当前快照仍 `BLOCKED` | 数据已可用于准入 |
| 回测和 135 候选准入引擎 | 已实现、可恢复 | 已产生可信策略结论 |
| 本地 `REPLAY_OPEN` | 已实现并通过重启幂等测试 | 真实 bid/ask、限价成交或 7 bp 真实成本 |
| Pushover | 事故先落库、发送失败可重试 | 事故已对账或已恢复 |
| IBKR 适配器边界 | 默认断开、双开关保护 | broker paper 或实盘可用 |
| 税务与历史 ETF 宇宙 | 仅记录约束 | 税后绩效或无幸存者偏差 |
| 实时新闻与实时行情 | 未实现 | 盘中事件驱动交易能力 |

所有历史 ETF 结果必须标记为 `CURRENT_UNIVERSE_BACKCAST`，并保留
`historical_universe_integrity=false`。当前绩效口径为税前。

## 环境安装

项目验证环境为 Windows 和 CPython 3.14.3（见 `.python-version`）。

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -c constraints.lock
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt -c constraints.lock
.\.venv\Scripts\python.exe -m scripts.check_environment
```

`requirements.txt` 固定 9 个直接运行依赖，`constraints.lock` 固定当前验证过的
68 个运行/测试依赖。依赖升级时必须同步更新根依赖和完整约束，并重跑全套验证。

## 数据库与凭据

运行数据库默认为 `sqlite:///quant_research.db`，由 Alembic 管理且不进入 Git。
SQLite 是当前唯一完成迁移、完整性、外键和重启恢复验证的后端；其他数据库 URL
属于未验证扩展，不应仅通过修改配置直接投入使用。

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic current
```

真实凭据只能放在环境变量、忽略的本地 `.env` 或操作系统密钥存储中。程序不会
自动读取 `.env` 或操作系统密钥存储，使用相应功能时须由启动环境安全注入
`TIINGO_API_TOKEN`，以及可选通知所需的 `PUSHOVER_APP_TOKEN` 和 `PUSHOVER_USER_KEY`；
两个数据 CLI 缺少 Tiingo 环境变量时
会交互式提示输入。`.env.example` 的凭据字段必须为空，可保留非敏感默认值。
开始无人值守任务前，应轮换任何曾在聊天、截图或命令参数中暴露过的凭据。

数据源授权测试和完整快照构建：

```powershell
.\.venv\Scripts\python.exe -m scripts.validate_data_sources
.\.venv\Scripts\python.exe -m scripts.build_trusted_snapshot --universe-version UV-001
```

HTTP 429 或供应商失败不会静默切换主源。构建命令返回供应商失败退出码 3、
数据质量阻断退出码 2。正常获得但不合格的数据先保存 BLOCKED 快照；duplicate、
NaT、非有限等无法无损存储的输入只保存不可变 ingestion 隔离记录和诊断，不建立假快照。
输出同时包含 ingestion_attempt_id 与 dataset_snapshot_id（可能为空），应据此核对证据。
真实 Universe 成员必须来自指定存储版本；draft 采集不能替代正式研究批准。
裁决和派生快照流程见[运行手册](docs/upgrade_v3_runbook.md)。

### 只读窗口、付款证据及采集预检

在仓库根目录运行。前两条分别使用新的输出目录，只写报告。付款预检还需要本地保存的
发行人原件及摘要清单，详见[第五轮记录](docs/remediation_round5.md)。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.diagnose_research_window --output-dir .runtime\my_window
.\.venv\Scripts\python.exe -B -m scripts.preflight_payment_evidence --snapshot-id 8 --review-dir .runtime\review_20261212 --ssga-dir reports\data_reconciliation_2026-11-13\payments --output-dir .runtime\my_review
.\.venv\Scripts\python.exe -B -m scripts.probe_vix --log .runtime\vix.jsonl
```

诊断默认读取快照 8，保留 2018 年第一季度预热，研究期自 2018-04-01 至 2026-11-12。
检查 `report.json`、`issues.csv` 和 `parent_daily.csv`。退出码 2 表示仍有阻断，1 表示输入或运行错误。
诊断可显式记录 WARNING。正式准入和执行仍要求严格质检。付款预检退出 0 仅说明已生成待审清单。

VIX 探测会访问两个公开数据源。退出码 0 表示允许继续采集，2 表示跳过，3 表示供应商错误。
`build_trusted_snapshot` 在读取凭据前检查共同覆盖，再在采集 ETF 前复查时限。预检失败不生成快照。
命令拒绝 `--as-of` 覆盖实测时间。用 `--end` 指定更早的历史截止日，仍须通过原有完整质检。

### 证券分配证据与问题导出

只读导出指定快照的问题、指纹、原始值、裁决状态和分类汇总：

```powershell
.\.venv\Scripts\python.exe -m scripts.export_snapshot_issues `
  --snapshot-id 6 --output .runtime\snapshot_6_issues.json
```

导入本地待审工作包中的证券分配或供应商口径 manifest：

```powershell
.\.venv\Scripts\python.exe -m scripts.import_economic_evidence `
  --manifest reports\round4_evidence\xlf_distribution_draft.json `
  --recorded-by <collector>
```

默认状态是 `DRAFT`；命令核对本地来源文件摘要，数据库记录实际接收时间。公开文件下载成功
不等于完成核验。`VERIFIED` 必须由人工审阅后显式提交；修订保留旧记录。工作包与原始文件
保存在本地，未随 Git 分发时需先准备相同结构的 manifest 和真实文件。
字段、供应商独立修订链、重新 QA 和付款证据步骤见[第四轮记录](docs/remediation_round4.md)。
工具不按价格比拟合转换因子，也不会放宽数据容差。

## 运行入口

### 正式 Dashboard

双击：

```text
Open Quant Dashboard.cmd
```

正式入口是 `streamlit_dashboard_db_v1_1_save_experiment.py`，默认使用 sample
covariance 和单只风险资产 35% 上限。只有数据库存在绑定冻结策略的正式风险模型准入
记录时，才会显示 `dynamic_factor`。日频/周频实验始终标记为
`exploratory_only`。

侧栏顶部的 **Language / 语言** 可在 **中文**（默认）和 **English** 之间切换。
界面标签、提示、诊断表格及图表随之切换；已输入参数和当前选中的实验保持不变。
所选语言通过地址中的 `?lang=zh` 或 `?lang=en` 保留，刷新或分享该地址仍使用同一语言。
原始数据页保留数据库字段名，用户输入、存储值和底层异常详情保持原样。

数据诊断分别显示原始阻断、证据解释和剩余阻断；未执行经济评估时显示未评估。
账户展示区分证券应收、当前卖单批次完成和账户全部转现金。卖单成本基础不足时，
胜率和盈亏比保留证据不足状态，并显示已知/未知 P/L 的覆盖数量。

`streamlit_dashboard_db.py`、`main.py`、`main_with_db.py` 和 `DNU/` 仅作历史兼容
或审计，不是正式准入入口。

### Robinhood 只读镜像

双击：

```text
Open Robinhood Mirror.cmd
```

镜像只显示导入的持仓快照和诊断性 walk-forward 结果，不连接下单链路，也不授权
仓位变化。

## 研究准入

只有在存在可执行快照和人工批准的宇宙版本时，才准备以下流程。模板不授予运行资格；
政策须由操作人独立审阅后批准，新协议再绑定该政策：

```powershell
.\.venv\Scripts\python.exe -m scripts.approve_universe `
  --version <universe-version> --approved-by <operator>

$commit = git rev-parse HEAD
.\.venv\Scripts\python.exe -m scripts.create_research_protocol `
  --version <protocol-version> `
  --code-commit $commit `
  --dataset-snapshot-id <snapshot-id> `
  --universe-version <universe-version> `
  --output .runtime\core_protocol.json

.\.venv\Scripts\python.exe -m scripts.research_policy create `
  --version <policy-version> --protocol .runtime\core_protocol.json
.\.venv\Scripts\python.exe -m scripts.research_policy approve `
  --version <policy-version> --approved-by <operator>
.\.venv\Scripts\python.exe -m scripts.create_research_protocol `
  --version <protocol-version> --code-commit $commit `
  --dataset-snapshot-id <snapshot-id> --universe-version <universe-version> `
  --policy-version <policy-version> --output .runtime\core_protocol_approved.json

.\.venv\Scripts\python.exe -m scripts.run_core_admission `
  --protocol .runtime\core_protocol_approved.json `
  --strategy-version <strategy-version>
```

完整结束的准入评估必须留下恰好 135 个最终候选汇总；失败或中断记录可能仅包含已执行的
阶段结果，不能视为完成评估。全部候选被拒绝是有效研究结论；不得在查看结果后临时扩展
参数网格。研究通过仅保存待人工批准结果，不自动冻结或启动观察期。
人工审阅完整结果后，使用独立批准命令：

```powershell
.\.venv\Scripts\python.exe -m scripts.approve_strategy_version `
  --version <strategy-version> --admission-run-id <run-id> --approved-by <operator>
```

批准记录绑定操作者、时间和冻结版本。当前数据库尚无可执行快照，因此不应运行正式准入。

## 本地模拟

本地模拟要求策略已准入并经人工批准冻结。显式初始化账户时才记录实际验证起点；批准日期不计为验证开始日期。先查看命令，再在条件满足后初始化：

```powershell
.\.venv\Scripts\python.exe -m scripts.paper_cycle `
  --strategy-version <strategy-version> --help

.\.venv\Scripts\python.exe -m scripts.paper_cycle `
  --strategy-version <strategy-version> --account-ref <account> init-account --cash 10000 --execution-snapshot-id <snapshot-id>
```

历史准入使用重述数据时，必须单独提供合格的执行快照。省略该参数时仍校验原快照的执行用途。
信号按冻结策略、账户版本与受信行情重算。草案的 `--prices` 和 `--adv` 用于一致性检查，
成交额依据截至信号日最近 60 个完整交易日的行情重建。外部文件不能延长批准期限。

上述初始化默认使用 `HISTORICAL_REPLAY`，历史回放成交不计入前向观察证据。需要开始
前向观察时，应在新账户初始化命令末尾显式添加 `--observation-mode PROSPECTIVE`；
已启动验证记录的观察模式不可更改，证据仍须通过时间与来源校验。

它使用 T+1 原始开盘价加预注册成本做确定性回放，并持久化决策、订单、成交、三类
现金、结算、对账和风险事故。它不是 broker paper；不能验证 09:35 限价单、盘口、
真实冲击成本或碎股路由。

## 验证

统一验收使用全新临时数据库和无网络测试目录，不触碰业务数据库：

```powershell
.\.venv\Scripts\python.exe -m scripts.validate_project
```

分项诊断：

```powershell
.\.venv\Scripts\python.exe -m scripts.check_environment
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m compileall -q backtest config data execution report research risk scripts services storage strategy tests utils
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m alembic current
.\.venv\Scripts\python.exe -m alembic check
.\.venv\Scripts\python.exe -m scripts.check_readiness
```

历史各轮测试结果只证明当时版本；第三轮结果见[第三轮记录](docs/remediation_round3.md)。
最新回归与验收结果见[第五轮记录](docs/remediation_round5.md)。就绪报告的 `stages` 分列历史研究、正式准入和模拟执行，运行成功不授予资格。
迁移链新增 `9e5c7b3d1a20 → af6d8c4e2b31 → b18e7c9f3a42`；实际数据库版本以
`alembic current` 为准。持久化应用入口只检查迁移，不运行 create_all。
每日 03:00 ET 备份、健康检查和恢复演练见[运维说明](docs/round3_recovery.md)。
当前主机注册计划任务被权限拒绝，尚需管理员执行安装脚本；异机副本仍未核验。

## ETF 投资池实验室

升级数据库后，在主界面“工作区”选择“ETF 投资池实验室”。搜索 ticker 或基金名称，
查看基金简介、发行人、费用率、最新可得报价和资产规模，再保存一个命名的模拟投资池。
新标的需要发行人链接和明确的非杠杆、非反向声明才能参与探索；声明不等于正式核验。
现金工具受保护，SPY 可退出风险池但继续作为基准数据。

“运行整池与逐只比较”固定同一数据快照、评分区间、初始资金及策略参数，分别计算原池、
完整候选池和每只标的单独增删。结果保存净值、指标差异、持仓和未入选原因。晚上市 ETF
不会缩短原池评分区间。中断或失败保留原批次，重新运行建立新批次，不自动恢复或选参。

搜索和最新资料使用已有 yfinance；免费报价不保证实时，缺失字段显示暂无数据，基金规模
不以市值代替。搜索/资料/报价缓存分别为 15 分钟/24 小时/60 秒，可主动刷新。历史计算仍需
Tiingo 原始行情及现有公司行动证据；无权限或覆盖时说明阻断，不降级为 Yahoo 调整价格成交。
未知股息支付日仍计应收；数据、RF 或基准不足的指标保留限制。

用户主动“生成正式草稿”只创建下一季度的新版本。正式批准还需新增标的的独立发行人分类
证据，随后从获批版本生成新协议、批准匹配政策并重新研究；不会覆盖当前冻结策略。

```powershell
.\.venv\Scripts\python.exe -m scripts.approve_universe --version UV-NEW --approved-by reviewer --classification-evidence classification.json
```

`classification.json` 以新 ticker 为键，每项包括 `ticker`、`instrument_type: ETF`、美国交易所 `exchange`、
`issuer_url`、真实文件 `document_sha256`、`leveraged_or_inverse: false`、`status: VERIFIED`、
`reviewed_by` 和带时区的实际 `reviewed_at`。只有完成实际审阅后才能提交；探索声明不能替代。
已错过生效日的实验室草稿需要创建未来季度新版本。

本功能迁移为 `8d4b6a2c9e10`，延续一致备份、增量升级流程。旧记录不补签用途或分类证据；
产生新草稿、比较或批准证据后禁止直接降级删除字段。所有模拟结果均为探索用途，不能用于
正式准入、可执行信号或 Paper/OMS。操作、验证与限制见[交付记录](docs/universe_lab_delivery.md)。

## 目录结构

| 路径 | 职责 |
|---|---|
| `config/` | 策略、风险、执行模式和 ETF 宇宙默认值 |
| `data/` | 供应商、交易日历、复权、质量检查和可信加载 |
| `strategy/` | 动量轮动和市场区制 |
| `risk/` | 协方差、仓位约束、风险控制和敞口 |
| `backtest/` | T+1 回测引擎与数量/现金账本 |
| `research/` | 协议、嵌套 walk-forward、准入和诊断 |
| `services/` | 信号、Dashboard 视图、本地模拟和 Pushover |
| `execution/` | 预交易检查、OMS 和 broker 隔离边界 |
| `storage/` | SQLAlchemy 表结构和仓储 |
| `scripts/` | 唯一可审计的运维/研究 CLI |
| `tests/` | 单元、集成、迁移、前视、治理和重启测试 |

本项目仅供研究与软件工程验证，不构成投资、税务或法律建议。
