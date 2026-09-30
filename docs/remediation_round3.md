# 第三轮修复与验收

语言：中文 | [English](remediation_round3_en.md)

本轮基线为 `a53672a`，迁移前版本为 `8d4b6a2c9e10`。本轮先重新运行测试：609 项通过（318.66 秒）；此数字仅描述修改前基线。没有提交代码、补签批准或覆盖历史结果。

## 问题—修改—回归对应

| 本轮编号 | 已确认问题与行为变化 | 主要位置 | 回归证据 |
|---|---|---|---|
| R3-01 | 缺精确前收仍阻断增险；可信高水位下继续检查回撤并生成减仓。硬对账/执行锁不可绕过；原批准卖单先完成或取消，再按实际余仓清算。 | `risk/controls.py`, `storage/repositories/execution.py`, `services/paper_cycle.py` | `test_round3_storage.py`, `test_round3_execution.py` |
| R3-02 | 日损失/漂移/估值停机取消所有买入（含 BIL），完整卖出预算只检查实际减仓资产。不因买入资产缺报价/ADV阻断可信卖出，不为现金缓冲额外卖出。 | `execution/budget.py`, `execution/pretrade.py`, `execution/oms.py`, `backtest/engine.py` | `test_round3_execution.py` 的真实 paper 与 backtest 链路 |
| R3-03 | 新成交必须使用带时区时间、NYSE 会话与真实 T+1；结算拒绝未来会话、倒序处理，前瞻时钟不能填未来事件。旧重复成交仅验证既存事实，不重记。 | `execution/validation.py`, `execution/accounting.py`, `storage/repositories/execution.py`, `backtest/ledger.py` | `test_round3_storage.py` 的两个真实仓储入口与结算测试；`test_round3_execution.py` |
| R3-04 | Tiingo 缺失、null、非有限或非法公司行动字段不可默认为无事件；Yahoo 非有限行动也明确失败。已取得响应在后续 VIX 失败时仍留证。 | `data/providers.py`, `data/trusted_loader.py` | `test_round3_data.py` |
| R3-05 | 正式数据 CLI 读取真实 Universe 成员和规则；draft 只可采集/诊断。完整输入契约绑定范围、资格、QA、哈希和用途，版本标签不能代替成员。 | `scripts/build_trusted_snapshot.py`, `data/quality.py`, `storage/repositories/governance.py` | `test_round3_data.py` |
| R3-06 | duplicate、NaT、非有限等结构无效输入保留有序类型化原始响应、不可变压缩捕获和诊断；不伪造正常快照、不放宽数据库主键。 | `data/models.py`, `data/trusted_loader.py`, `data/universe_exploration.py`, `storage/repositories/trusted_data.py` | `test_round3_data.py`, `test_round3_schema_evidence.py` |
| R3-07 | 精确前收和高水位依据恢复后，同一账户事务仅解除 VALUATION 事故并保存恢复依据；其他风险锁和事故继续保留。 | `storage/repositories/execution.py` | `test_round3_storage.py` |
| R3-08 | 通知 CAS 领取重新检查退避、5 次上限、租约及账户/策略范围；旧读取结果无法绕过。独立重试先于冻结身份加载，通知故障不影响财务事务。 | `storage/repositories/execution.py`, `services/pushover.py`, `scripts/paper_cycle.py` | `test_round3_storage.py`, `test_round3_execution_notifications.py` |
| R3-09 | 分数并列固定按 ticker 排序，Universe 输入顺序不改变赢家。 | `strategy/momentum_rotation.py` | `test_round3_research.py` |
| R3-10 | 持久化应用入口只检查 Alembic 版本/完整结构，不运行 create_all；显式完整内存测试库仍支持。 | `storage/db.py`, `storage/store.py`, `data/trusted_loader.py` | `test_round3_schema_evidence.py`, `test_round3_data.py` |

## 必要技术债

- `account_baseline_payload` 是唯一的版本化账户基线序列化入口，保留资金、持仓、应收、支付限制、高水位依据、风险周期、结算队列和账户身份。
- Dashboard 与 CLI 共用 `services/experiment_runner.py`；一个可信 loader、同一数据库、完整经济配置核对和原子保存，失败不留下完整半成品。
- 连续外层失败先保存窗口/候选/成本/输入账户上下文，再把整个研究运行标为失败；不能删失败窗或继续拼接成功结果。
- 就绪统计共用裁决应用规则。接受、拒绝、未审和未解决分别显示；拒绝仍属于未解决。旧未绑定契约不能用默认配置重解读或计为零问题。
- 付款证据标记 `ISSUER_SCHEDULE` 与 `BROKER_RECEIPT`：历史研究/本地回放只用发行人日期；未来券商到账必须绑定实际账户。尚无券商实现或到账证据。
- `scripts.validate_project` 与 Windows CI 共用锁定环境、依赖检查、无网络临时目录测试、临时库迁移和文档链接检查；不接触业务库。
- 提供每日 03:00 ET 备份安装及 24 小时 RPO 健康检查，本机任务尚未安装。数据库恢复与核验按 7,200 秒目标计时，不代表完整业务 RTO 完成。见[备份恢复说明](round3_recovery.md)；异机副本仍是独立外部关卡，不自动删除备份。
- 严格冻结源码/依赖身份不放松；经济版本为 `round3_safe_execution_v4`，账本版本为 `raw_shares_settlement_clock_v4`，QA 为 `raw_ohlcv_actions_v4`。源码或经济变化要求新研究和批准。

## 迁移与历史保护

增量迁移 `9e5c7b3d1a20` 增加 `data_ingestion_attempts`、快照输入契约和捕获引用。旧新字段保持 NULL；旧原始哈希按原口径验证，旧实验、批准及裁决不补签。

一致备份 `.runtime/backups/round3-before-change.db` 的副本已完成升级 → schema check → 降级 → 再升级。全部旧表按旧列逐行摘要/记录数相等；完整性为 ok，外键无违规。初次比对把新增空列纳入后误报差异，改为只核对旧列后确认全部保留。证据为 `.runtime/round3-migration-rehearsal.json`。

新捕获/契约证据产生后，downgrade 会拒绝删除证据；应前向修复，或使用一致备份和配套身份恢复并重放事实。不能直接删字段再运行旧经济逻辑。

`requalify_snapshot --source-snapshot-id ... --universe-version ...` 对旧未绑定快照仅创建 `LEGACY_UNBOUND_REASSESSMENT` 新 ID，并要求原始哈希验证。不会继承旧批准或宣称历史前瞻证据；修改真实成员需要新下载。

## 独立复核补修

独立复核走真实 loader、仓储和 paper 调用链，以下补修均先增加失败回归，再修改共同入口：

- 可信减仓预算不为现金缓冲增加额外卖出。
- 新成交不能早于市场开盘、订单创建或批准；前瞻成交还必须有真实提交时间，并且不能早于该时间。历史回放的逻辑时间与系统真实接收时间分开处理。
- 账户绑定的 `save_fill` 统一进入账户、订单和现金流水事务；已有成交若缺配套流水，返回 `ACCOUNTING_INCOMPLETE`，不猜测补账。
- metadata/VIX 解析失败保留已收到的安全原响应和准确失败阶段；二进制使用 Base64，反射的已知 token 及凭证字段脱敏并保留标记。
- 镜像源码身份从项目路径计算，不依赖调用目录；页面查询释放自己的数据库连接，不关闭共享引擎。
- 备份任务安装必须成功注册并读回任务才报告成功。Windows 权限失败保留真实失败，不输出已注册状态。

## 迁移、重资格与运维实测

工作库已从 `8d4b6a2c9e10` 升至 `9e5c7b3d1a20`。升级前另有一致备份；全部旧表的旧列内容与记录数保留，完整性为 ok、外键无违规，见 `.runtime/round3-working-migration.json`。

旧快照 1–3 的原始内容哈希不匹配，重新评估明确阻断；没有修改旧哈希。旧快照 4 通过原始哈希验证，仅创建新快照 6，用途为 `LEGACY_UNBOUND_REASSESSMENT`，新版 QA 得到 7,491 个未审且未解决问题，状态仍为 BLOCKED。旧衍生快照 5 保留原来源和裁决；新快照不继承裁决，不取得前瞻资格。7,491 是新版原始来源重评估口径，不能与旧衍生快照裁决后的 706 直接比较。见 `.runtime/round3-requalification.json`。

重新评估后的一致备份实际恢复到全新路径，并核对全部表摘要、记录数、schema、完整性和外键，耗时 34.949 秒。此数字只描述数据库恢复与核验；异机副本、完整环境重建、后续事实重放和业务恢复没有完成。含新契约证据的副本降级被拒绝，证据未丢失。见 `.runtime/round3-restored-drill.db.restore.json` 和 `.runtime/round3-downgrade-guard.json`。

本机确认 Eastern 时区，03:00 ET 提案的 DryRun 通过；真实任务注册返回 Access is denied，读回无同名任务，自动备份尚未生效。最新人工副本健康检查通过，但 24 小时 RPO 仍为目标，不能据此宣称持续达标。管理员安装命令及恢复步骤见[运维说明](round3_recovery.md)。

## 性能测量

本轮仅测量，没有新增缓存或改变经济计算。1,305 会话的合成输入中，基准三次运行中位耗时为 0.142 秒，结果完全相同；特征计算为 0.0104 秒；三次相同研究评估为 1.039 秒且净收益一致。完整压力链路含 profiler 为 3.400 秒，交易日历占主要累计时间。真实快照 6 加载及验证单次为 3.155 秒，未控制操作系统缓存。见 `.runtime/round3-performance.json`；这些数据不代表正式候选网格或生产吞吐，也不能与不同样本上的旧基准直接计算提速比例。

## 最终验证与验收边界

最终 `scripts.validate_project` 完成：728 项通过，测试耗时 537.89 秒，整个入口耗时 543.10 秒，退出码为 0。锁定环境、`pip check`、断网隔离测试、新临时库 Alembic 升级/schema check 及本地文档链接全部通过；业务库未用于测试。保留 1 个既有 pandas FutureWarning，位于 `test_round2_research.py:235` 的测试拼接。另已完成受影响模块 compileall 和 `git diff --check`。日志为 `.runtime/round3-project-validation-accepted.log`。

前次联调记录为 697 通过、10 失败，已修复对应实现/旧夹具并加入回归；另一次运行因末项成交守卫修复而停止，不计为通过。两份日志保留，未用旧阶段通过数代替本轮验收。三位独立代理分别复核数据证据、财务仓储和交付文档，发现均由指定所有者修复；最后两项前瞻提交时间回归先失败、修复后通过，并包含于最终全量验收。

验收后只读复核仍为 6 个 BLOCKED 快照，Universe 仍为 draft；付款证据、研究政策、冻结策略、准入、paper 账户和成交证据尚未建立。`check_readiness` 明确返回 `ready_for_live=false`，见 `.runtime/round3-readiness-final.json`；软件验收摘要见 `.runtime/round3-final-acceptance.json`。可信数据、支付资料、历史投资池、冻结后新样本及券商成交仍独立阻断。365 天、12 次调仓、30 笔成交门槛不变。本地离线验证只证明软件行为，不证明策略盈利或实盘准入。远端 Windows CI 尚未运行；本轮未提交代码。
