# Quant System v3 架构说明

语言：中文 | [English](quant_system_architecture_overview_en.md)

更新日期：2026-09-29

第二轮接口、迁移与全部问题对应见[修复记录](docs/remediation_round2.md)。

第三轮安全执行、数据证据和维护边界见[修复记录](docs/remediation_round3.md)。

## 1. 架构目标

Quant System v3 是一个单人、长仓、现金账户 ETF 轮动研究系统。架构首先保证
可追溯性和失败关闭，其次才是计算绩效。

核心不变量：

1. 研究结果必须绑定代码提交、不可变数据快照、ETF 宇宙和研究协议。
2. `BLOCKED` 数据不能进入正式回测、准入、策略冻结或订单。
3. T 日收盘后计算的信号只能在 T+1 或更晚执行。
4. 回测和本地模拟使用持股数量、现金和结算账本，不隐含免费再平衡。
5. 只有完整 `ADMITTED` 运行并经独立人工批准才能冻结策略；Dashboard 实验不能替代准入。
6. 本地 `REPLAY_OPEN`、broker paper 和实盘是三个不同证据等级。
7. 外部 broker 连接和真实下单默认关闭，并由两个独立开关保护。

## 2. 系统上下文

```mermaid
flowchart TD
    subgraph EXT["外部数据"]
        T["Tiingo ETF 原始日线与公司行动"]
        Y["Yahoo ETF 交叉校验"]
        V["CBOE VIX / FRED VIXCLS"]
        C["NYSE 交易日历"]
    end

    subgraph DATA["可信数据层"]
        RAW["原始K线、公司行动、元数据、修订"]
        SRC["Source DatasetSnapshot"]
        Q{"双源质量门"}
        BLOCK["BLOCKED"]
        DEC["DataQualityDecision\n问题指纹 + 原始哈希 + 证据"]
        DER["Derived DatasetSnapshot"]
        ACT["TRUSTED / TRUSTED_WITH_EXCEPTIONS"]
    end

    subgraph GOV["研究治理层"]
        U["UniverseVersion\ndraft -> approved"]
        RP["ResearchPolicy\n事前人工批准"]
        P["不可变 ResearchProtocol\n核心策略固定135候选"]
        A["AdmissionRun + ParameterTrials"]
        S["StrategyVersion\ndraft -> frozen"]
    end

    subgraph RES["策略与回测层"]
        F["点时特征与市场区制"]
        B["T+1 数量/现金回测"]
        R["成本、基准、风险与绩效"]
    end

    subgraph EXEC["信号与本地模拟层"]
        SD["SignalDecision"]
        PC["PaperCycle"]
        OI["OrderIntent"]
        EF["ExecutionFill"]
        PA["PaperAccount + CashMovement"]
        RC["Reconciliation + RiskIncident"]
        PO["Pushover"]
    end

    subgraph FUTURE["未来外部执行"]
        IB["IBKR adapter boundary"]
        BP["Broker paper"]
        LIVE["逐单人工批准实盘"]
    end

    T --> RAW
    Y --> RAW
    V --> RAW
    C --> Q
    RAW --> SRC --> Q
    Q -- "无阻断" --> ACT
    Q -- "有阻断" --> BLOCK
    BLOCK --> DEC --> DER --> Q

    ACT --> U --> P --> A
    RP --> P
    ACT --> F
    F --> B --> R --> A
    A -- "ADMITTED + 独立人工批准" --> S
    A -- "REJECTED / FAILED" --> STOP["不冻结策略"]

    S --> SD --> PC --> OI --> EF --> PA --> RC
    ACT --> SD
    RC --> PO
    RC -. "未来独立准入" .-> IB --> BP --> LIVE
```

正式 Dashboard、因子监控、Monte Carlo 和 Robinhood 镜像是研究/诊断入口，
不会绕过上述治理链调用 broker 或真实下单。

## 3. 分层与模块职责

| 层 | 主要模块 | 职责 |
|---|---|---|
| 配置 | `config/settings.py`, `config/universe.py` | 策略、风险、执行模式、初始 ETF 池和资格规则 |
| 数据 | `data/providers.py`, `data/trusted_loader.py`, `data/quality.py` | 抓取、复权、双源检查、快照和窄范围裁决 |
| 策略 | `strategy/momentum_rotation.py`, `strategy/regime.py` | 动量排名、正动量门槛和市场区制 |
| 风险 | `risk/engine.py`, `risk/covariance.py`, `risk/controls.py` | 波动率缩放、权重约束、停机和敞口检查 |
| 回测 | `backtest/engine.py`, `backtest/ledger.py` | T+1 事件顺序、数量/现金账本、结算和成本 |
| 研究 | `research/protocol.py`, `research/nested_walk_forward.py` | 135候选协议、嵌套扩展窗口和准入门槛 |
| 服务 | `services/signal_service.py`, `services/paper_cycle.py` | 版本化信号、本地模拟、恢复和通知 |
| 执行 | `execution/pretrade.py`, `execution/oms.py`, `execution/adapters.py` | 预交易检查、OMS 状态机和 broker 隔离边界 |
| 存储 | `storage/schema.py`, `storage/repositories/` | SQLite/SQLAlchemy 表、外键、幂等和生命周期校验 |
| 入口 | `scripts/`, 正式 Streamlit Dashboard | 可审计 CLI、研究界面和运维入口 |

## 4. 可信数据架构

### 4.1 数据来源

- ETF 主源：Tiingo 原始 OHLCV、分红和拆股。
- ETF 校验源：Yahoo；主源失败时不得静默升级为主源。
- VIX：CBOE 历史数据为主，FRED `VIXCLS` 为官方再发布校验路径。
- 组合交易日历：NYSE；VIX 独有日期不能进入 ETF 收益或执行日历。

Tiingo Token 只从进程内存/环境读取，并通过请求头发送。供应商请求限制在批量执行前
预检；HTTP 429 被记录为 `provider_rate_limit`，不触发无声降级。

### 4.2 原始、来源和派生快照

`TrustedMarketDataLoader` 保存：

- `raw_market_data`：供应商原始 K 线；
- `corporate_actions`：分红和拆股；
- `security_master`：证券元数据；
- `data_revisions`：供应商修订；
- `dataset_snapshot_bars/actions`：某次研究实际使用的不可变副本；
- `dataset_snapshots`：内容哈希、原始数据哈希、质量报告和来源。

本地总回报价格由 `data/adjustments.py` 统一生成，不增量拼接供应商的历史复权价。

总收益仅用于信号；成交与估值分别要求原始 Open/Close。`execution/accounting.py`
共享公司行动、净值和成交记账，`execution/budget.py` 共享含费用的批次预算。
净值包含未支付股息应收，购买力不包含；只有支付日期时在支付日收盘转现金、下一会话可用。
不可变付款证据和修订绑定事件权益与来源文件，事后重建仅进入新研究或只读影子账户。
未知成本基础保持未知，不改写历史成交。
内存与数据库各自持久化，账户更新使用版本检查与事务。正式前收在
`paper_account_closes` 中保存，停机原因独立保存，`risk_state` 仅为兼容投影。

`FrozenRuntimeManifest` 绑定完整经济配置、代码内容、实际依赖、协议和研究数据身份。
新可信行情允许推进，旧身份和旧实验不补签。`validation_runs` 从实际阶段开始计时，
信号和成交同时核对事件时间与数据库入库时间。指标完整快照保存于 `summary_json`，
全实验一次提交；缺 RF/基准覆盖、未准入或身份失效的结果保留历史但排除有效比较。
详细接口、迁移及验收对应见[修复记录](docs/remediation_status.md)。

### 4.3 质量门

可执行快照必须满足：

- 最近完整 NYSE 会话陈旧度为 0；陈旧 1 个会话仅诊断，2 个以上阻断；
- 分拆口径标准化后，跨源收盘差异大于 5 bp 告警、大于 20 bp 阻断；
- 分红/拆股缺失或金额冲突阻断；
- ETF 单日绝对收益超过 10% 必须由第二来源或公司行动确认；
- 原始/内容/裁决哈希和质量状态必须互相一致。

`TrustedMarketDataLoader.load(require_actionable=True)` 默认失败关闭。只有质量诊断
调用者可以显式使用 `require_actionable=False`。

### 4.4 数据裁决

`DataQualityDecision` 是不可变记录，至少绑定：

- source snapshot ID 和原始数据 SHA-256；
- 精确 issue fingerprint、问题代码、ticker 和日期范围；
- 标准化规则、官方证据 URI、理由、操作人和时间。

裁决不修改来源快照。系统创建新的派生快照，并把 `decision_set_hash` 写入内容身份。
供应商值或原始哈希变化后，旧裁决自动失效。整个 ticker、全部历史或降低全局 20 bp
门槛的豁免不受支持。

## 5. ETF 宇宙、策略与回测

### 5.1 ETF 宇宙

初始候选池为 25 只：24 只风险 ETF 和现金 ETF `BIL`。风险 ETF 分布于美国股票、
海外股票、债券、实物/另类资产和行业板块。

风险 ETF 在历史时点需要：

- 至少 756 个交易会话；
- 60 日中位成交额不少于 2,500 万美元；
- 价格不少于 5 美元；
- 数据完整率不少于 98%；
- 已确认不是杠杆或反向产品。

`UniverseVersion` 只能先创建为 `draft`，再由独立命令人工批准。季度变化只影响未来，
不得回填历史。当前 `historical_universe_integrity=false`，所以历史结果只能称为
`CURRENT_UNIVERSE_BACKCAST`。

### 5.2 核心策略

正式策略是月频长仓轮动：

- 20/60/120 日动量与低波动因子用于排名；
- 加权原始动量必须大于 0；
- 按候选参数最多选择前 3/4/5 只风险 ETF，`bear_high_vol` 区制进一步限制为最多 2 只；
- 目标波动率为 8%/10%/12%；
- 原始风险分数归一一次后剔除低于 10% 的权重，不补选、不归一；
- 应用防守现金比例、裁剪 35% 单资产上限，再按实际组合波动率只向下缩放；
- 缩放后允许低于 10%，余款进入具备有效价格和 60 会话 ADV 的 BIL，否则进入 `CASH_USD`；
- sample covariance 是默认风险模型。

日频和周频可以用于探索，但必须标记 `exploratory_only`，不能进入正式准入排名。

### 5.3 回测事件顺序

```text
T 收盘后：计算特征、区制和目标权重
T+1 开盘：按原始 Open 加成本成交
T+1 收盘：按持股数量估值，权重自然漂移
成交后下一 NYSE 会话：完成美股 T+1 结算并更新三类现金
```

缺少 T+1 Open、活跃持仓价格或验证窗口 BIL 收益时直接阻断，不回退到 Close 或
填 0。账本保留碎股数量、美元现金、待结算款、交易成本和订单级审计。

研究成本使用 2/7/20 bp 三种情景。冲击连续为 `10bp × sqrt(成交额/ADV/0.001)`；超过
1% ADV 阻断。风险关闭成交至少采用 20 bp 的成本情景。

### 5.4 风险控制

以下恢复要求适用于持久化本地账户，阈值为默认配置：

- 15% 正式收盘高水位回撤：账户级 T+1 清算；最早允许月末正式收盘、独立对账、人工恢复后才能发新信号；
- 5% 单日损失和漂移停机：取消全部买入，保留可信减仓；单日损失最早下一会话人工恢复；
- 风险仓位漂移超过 35% 告警，超过 40% 进入人工复核；
- 负现金、融资、空头、未知持仓、账户差异、陈旧数据和超 ADV 订单均失败关闭。

15% 是触发值，不是损失保证；跳空和滑点可能造成更大实际回撤。
历史回测按研究协议使用月末恢复代理，日损停机可在本会话收盘后准备下一会话信号；
这些研究假设不构成真实账户的对账或人工恢复证据。

## 6. 研究治理与准入

`ResearchPolicy` 独立锁定经济规则、准入门槛和研究家族，须事前人工批准。
`ResearchProtocol` 绑定获批政策版本及哈希，并锁定代码提交、快照、宇宙、参数网格、
成本、折叠日期、基准和选择规则。未绑定获批政策的协议模板不能启动正式准入或冻结。
核心网格固定为：

```text
5组因子权重 x 3个top_n x 3个目标波动率 x 3个区制 = 135个候选
```

嵌套扩展窗口要求至少五年训练历史，外层测试窗为 12 个月。每一折重新计算特征、
参数、组合和风险模型；最终候选结果、失败和中断状态均持久化到
`AdmissionRun`/`ParameterTrial`。

以下为核心策略生命周期；准入启动和冻结均重新核验获批研究政策：

```mermaid
stateDiagram-v2
    [*] --> DraftUniverse
    DraftUniverse --> ApprovedUniverse: 人工批准
    ApprovedUniverse --> DraftStrategy: 绑定快照和协议
    DraftStrategy --> RunningAdmission: 运行固定135候选
    RunningAdmission --> Rejected: 门槛失败
    RunningAdmission --> Failed: 运行异常
    RunningAdmission --> Admitted: 全部门槛通过
    Admitted --> FrozenStrategy: 独立人工批准并冻结
    FrozenStrategy --> LocalSimulation: 显式初始化账户并记录当前验证起点
```

冻结策略前，数据库必须存在：

- 可执行不可变快照；
- 已批准宇宙；
- 与协议一致且事前获批的不可变研究政策；
- 完整、终态的 `AdmissionRun`；
- 与协议完全一致的唯一最终候选集合，核心策略为 135 个；
- 明确为真的所有准入门槛，以及通过当前代码/依赖身份核验的 `FrozenRuntimeManifest`。

动态因子风险扩展走单独协议：绑定已冻结的 sample-covariance 核心父版本，固定 6 个
候选，并使用核心研究截止日之后的独立留出期；不能用核心 135 候选结果替代该扩展的准入。

调用者不能自行传入可信的 `admissible=True`，也不能回填本地模拟起点。

## 7. 信号、OMS 与本地模拟

### 7.1 SignalDecision

`SignalService` 输出：策略/宇宙/快照版本、信号日期、数据日期、生成时间、下一执行
会话、目标和当前权重、美元差额、预计成本、数据问题和风险状态。可执行信号还绑定
真实账户快照的账户标识、版本、采集时间及 NAV；没有账户快照时不生成美元差额或成本估计。

状态为：

- `DIAGNOSTIC`：非正式时点、仅供查看或缺少账户快照；
- `ACTIONABLE`：默认从月末 T 日 20:30 ET 起、严格早于 T+1 09:25 ET，且账户及全部治理门通过；
- `BLOCKED`：数据或治理证据不完整；
- `HALTED`：账户风险状态禁止执行。

到达 T+1 批准截止时间仍未获批准的周期，在执行相关操作/过期处理时记为 `MISSED`，
不能事后伪造订单。时间窗取自冻结配置，以上为默认值。

信号不可原地覆盖；同一账户、策略和会话可显式发布后继修订。后继必须引用上一修订，
先取消未完成订单，且该会话不能已有持久化成交；被替代的信号不能执行。

### 7.2 本地 REPLAY_OPEN

`PaperCycle` 以 SQLite 为唯一事实源，主要状态路径如下：

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> DRAFTED
    DRAFTED --> APPROVED: 人工批准
    APPROVED --> FILLED: 原始T+1 Open回放
    FILLED --> RECONCILED
    RECONCILED --> COMPLETED
    PENDING --> MISSED: 超过批准截止
    DRAFTED --> MISSED: 超过批准截止
    APPROVED --> MISSED: 执行会话收盘后过期处理
    PENDING --> CANCELED: 批次撤销
    DRAFTED --> CANCELED: 批次撤销
    APPROVED --> CANCELED: 批次撤销或仅减仓完成
    PENDING --> HALTED: 风险/对账失败
    DRAFTED --> HALTED: 风险/对账失败
    APPROVED --> HALTED: 风险/对账失败
    FILLED --> HALTED: 风险/对账失败
```

`OrderIntent` 使用稳定客户端 ID，`ExecutionFill` 使用幂等 broker execution ID；
`PARTIAL`/`FILLED` 只由累计持久化成交数量决定。卖单优先，买单不得超过可用现金，
禁止融资、杠杆和空头。

本地成交价是 T+1 原始 Open 加预注册成本，不是交易所撮合。09:35 到达报价、限价单、
五分钟撤单、真实部分成交和碎股路由必须留给未来 broker paper 验证。

### 7.3 对账、事故与告警

对账覆盖：持仓数量、settled/unsettled/available cash、NAV 恒等式、成交、佣金、
未知持仓和未完成订单。

财务事务仅提交 `RiskIncident`，独立重试入口再调用 Pushover。领取锁、最多 5 次已记录尝试
和有限退避避免队头阻塞；达到次数上限的失败通知不再自动重试。通知不会阻塞财务提交，
发送后崩溃仍可能重复通知。收到通知不等于事故恢复。

## 8. 存储模型

| 领域 | 关键实体 | 身份/约束 |
|---|---|---|
| 数据 | `DatasetSnapshot`, `DataQualityDecision` | 内容、原始数据和裁决集合哈希 |
| 付款证据 | `payment_evidence` | 权益摘要、来源文件摘要、真实记录时间、修订/撤销链 |
| 研究政策 | `research_policies` | 不可变经济规则、独立审批、研究家族及跨协议尝试 |
| 账户退出 | `risk_liquidation_batches`, `execution_batch_events` | 账户/风险事件绑定、批次原子操作、剩余真实持仓 |
| 宇宙 | `UniverseVersion` | 版本不可变，draft 与人工批准分离 |
| 研究 | `StrategyVersion`, `AdmissionRun`, `ParameterTrial` | 外键、终态和协议候选集合完整性（核心135，风险扩展6） |
| 信号 | `SignalDecision`, `PaperCycle` | 信号按环境+策略+会话+账户+修订唯一；周期按 signal_decision_id 唯一 |
| 执行 | `OrderIntent`, `ExecutionFill` | 客户端订单和成交 ID 幂等 |
| 账户 | `PaperAccount`, `PaperCashMovement` | 乐观版本、T+1 结算键 |
| 控制 | `Reconciliation`, `RiskIncident` | 关联账户、周期、订单与恢复授权 |

Alembic 当前 head 为 `9e5c7b3d1a20`。旧 `market_data` 和实验表保留用于审计，
但没有可信快照引用的旧实验被标记为 `invalid_data_v1`。SQLite 是当前唯一完成全套
迁移和恢复验证的数据库后端。

## 9. 入口与部署边界

| 入口 | 角色 |
|---|---|
| `Open Quant Dashboard.cmd` | 正式 Streamlit 研究入口 |
| `streamlit_dashboard_db_v1_1_save_experiment.py` | 正式 Dashboard 实现 |
| `scripts.build_trusted_snapshot` | 构建双源快照 |
| `scripts.record_data_quality_decision` | 保存窄范围裁决 |
| `scripts.run_core_admission` | 唯一核心准入入口 |
| `scripts.paper_cycle` | 幂等本地模拟 CLI |
| `Open Robinhood Mirror.cmd` | 独立只读持仓镜像 |

`main.py`、`main_with_db.py`、`streamlit_dashboard_db.py` 和 `DNU/` 是遗留兼容路径，
不能作为准入或订单入口。

运行模式：

| 模式 | Broker连接 | 真实提交 | 当前可用性 |
|---|---:|---:|---|
| `PERSONAL_RESEARCH` | 否 | 否 | 默认模式 |
| `BROKER_PAPER` | 是 | 否 | 尚未接入/验证 |
| `MANUAL_LIVE` | 是 | 是 | 尚未准入；必须逐单人工批准 |

## 10. ETF 投资池实验室边界

独立工作区通过 `search/get_profile/get_quote` 供应商接口读取最新信息，默认 yfinance；
历史探索由单独加载器复用原始行情、公司行动、QA 和不可变快照，不登记正式投资池。
新增 `simulation_universe_drafts` 保存带修订的编辑状态，`universe_comparisons` 保存不可变
输入、共同快照、完整情景计划、执行标识及终态。明细复用既有实验、净值和交易表；单个
实验及情景完成状态共用事务与版本检查，不引入第二套账本或任务队列。

探索用途写入数据身份与实验记录，仓储强制不可准入；正式研究、信号及执行共用用途守卫。
历史重建研究继续适用既有专用规则，不因该功能自动降为探索。模拟声明不会写入正式
证券分类；批准新投资池时保存独立分类证据。正式协议从获批版本解析成员、规则和生效日，
注册及冻结再次核对，避免“新版本号、旧成员”。新迁移为 `8d4b6a2c9e10`；新证据产生后只作前向修复。

## 11. 当前运行状态

2026-09-29 ET 核验本地 `quant_research.db`（不代表其他部署）：

- 工作库和代码迁移 head 均为 `9e5c7b3d1a20`，升级后全部旧表的旧列内容/记录数保持一致。
- 旧快照 1–5 保留，均 BLOCKED；1–3 原始哈希验证失败，不能重新签发可信结果。
- 源快照 4 的新版评估 6 绑定实际 UV-001 契约与 QA v4，仍 BLOCKED：7,491 项未解决/未审、0 项接受、0 项拒绝；不继承旧裁决。
- 旧派生快照 5 和其中 706 项的历史报告保留，已不作为当前有效裁决统计。旧记录需重新评估，不以默认配置补证。
- 行情仍截至 2026-07-17；当前期望会话为 2026-09-29。
- UV-001 为 draft，历史投资池完整性仍 false；研究政策、付款证据、冻结策略、准入运行、模拟账户和本地成交均为空。
- 11 个失效旧实验及 16,166 条旧 orders 保留，不能冒充 v3 order_intents/真实执行。

就绪检查仍为 `ready_for_live=false`。本轮回归、迁移、独立审查和完整验证见[第三轮记录](docs/remediation_round3.md)。

### 第三轮输入与执行边界

`data_ingestion_attempts` 保存结构无效响应的类型化压缩捕获、请求契约、摘要和诊断；快照引用完整输入契约及捕获 ID。旧未知字段保持 NULL。正常快照与隔离捕获分离，拒绝行不通过放宽主键进入研究数据。

账户基线共用版本化 encoder；新成交入口共用原子账本路径并验证 NYSE/T+1。缺前收只限制增险，可信高水位仍允许回撤减仓；独立硬锁不可绕过。已批准 SELL 数量保持，月度剩余卖单结束后再生成账户清算。`execution_restriction_reason` 表示限卖，`execution_skip_reason` 表示实际拒单。

Dashboard/CLI 共享实验服务与单一 loader。通知领取重检退避、上限及范围；独立投递不依赖冻结 manifest 成功。增量迁移和恢复流程见[第三轮记录](docs/remediation_round3.md)及[运维说明](docs/round3_recovery.md)。
