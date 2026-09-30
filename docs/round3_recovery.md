# 第三轮备份、恢复与验证操作

[English](round3_recovery_en.md)

本轮提供本地一致备份、24 小时备份健康检查、恢复演练及统一离线验证入口。
任务安装已执行 `-DryRun`，实际注册被 Windows 权限拒绝。没有删除旧备份或完成异机复制。

## 一致备份与恢复身份

```powershell
.\.venv\Scripts\python.exe -m scripts.backup_database --source quant_research.db --backup-directory .runtime/backups
.\.venv\Scripts\python.exe -m scripts.backup_database --check-health .runtime/backups
```

工具使用 SQLite backup API，在只读一致事务中覆盖已提交的 WAL 内容；不直接复制活跃数据库文件。
备份与 `.db.manifest.json` 一起保留。清单记录完整性、外键、每表记录数和带类型的内容摘要、
schema 版本及摘要、数据库文件摘要、实际 UTC 记录时间，以及代码 commit/source、依赖锁和经济配置身份。
清单本身也有内容摘要；修改数据库、记录时间或配置会使普通核验失败。

默认经济配置标为 `DEFAULT_APPLICATION_CONFIG`，不冒充正在运行账户的实际冻结参数。
源库中的历史实验和冻结 manifest 随数据库完整保留；需要指定配置的调用方可向 `backup_database`
传入实际 `Config`。工具不收集 `.env`、凭证文件或券商连接资料，操作连接字段不进入配置清单。
数据库备份本身含研究和账户记录，需按其敏感性保存。摘要用于完整性检查，不能代替可信的异地保管或签名。

`HEALTHY` 表示最近可核验副本不超过 24 小时；`STALE`、`MISSING` 和 `INVALID` 以非零退出码返回。
其他坏副本仍列出，不自动删除。只有本地副本时 `offsite_copy_verified` 始终为 false。
旧备份没有新版清单时不能被此入口自动认定为可恢复证据，旧文件保持原样。

## 每日 03:00 ET 与错过后补跑

```powershell
.\scripts\install_daily_backup.ps1 -DryRun
```

在 Windows `Eastern Standard Time` 主机上，计划使用 Task Scheduler 的本地每日 03:00 触发，
随 Eastern 夏令时变化，`StartWhenAvailable` 在错过后补跑，`IgnoreNew` 防止任务重叠。
任务以当前用户 S4U 运行，不保存密码；仅用于该用户可读取的本地源库和可写的本地备份目录。
锁定虚拟环境、工作目录与源库/备份路径均在 DryRun 输出中明确显示。

主机不是 Eastern 时安装器明确阻断，要求先确定正确的触发配置，不修改操作系统时区。
DryRun 不调用注册接口。批准并核对提案之后，用户可去掉 `-DryRun` 注册；同名任务不被覆盖。
本机时区已核对为 Eastern；实际注册返回 Access is denied，核查同名任务仍不存在。需要管理员 PowerShell 执行安装脚本，自动计划尚未生效。离线、关机或权限失败仍可能超过 24 小时；
应结合健康检查与 Task Scheduler 的最后运行结果排查。没有新增外部通知或异地复制承诺。

## 在全新路径恢复演练

```powershell
.\.venv\Scripts\python.exe -m scripts.restore_database --backup .runtime/backups/SELECTED_BACKUP.db --destination .runtime/recovery/NEW_RECOVERY.db
```

先选择实际存在且清单可核验的副本。目标必须是全新路径；入口拒绝覆盖源库、备份和既有恢复结果。
恢复前要求应用 checkout 对应当前 schema；它不会悄悄升级旧 schema。旧版备份应使用匹配代码做独立演练，
再按批准流程在另一副本迁移，不能把旧应用直接接到含新账本事实的数据库。

恢复后核对 schema/version、外键、完整性和每表内容，生成 `.db.restore.json`，记录实际耗时和 7,200 秒目标。
`within_two_hour_target` 只描述这次数据库恢复与核验耗时。它不证明完整环境重建、事务重放、独立对账、
人工风险恢复或业务重启已完成；`business_operations_resumed` 保持 false。
接回应用前仍需核对记录的源码/依赖/经济配置身份，按原准入与对账规则重放备份后的事实。

## 统一离线验证与 Windows CI

```powershell
.\.venv\Scripts\python.exe -m scripts.validate_project
```

入口核对 `.python-version`、`constraints.lock`、`pip check`，运行全部离线测试，在全新临时库执行
Alembic 升级和 schema 检查，并验证根文档与 `docs` 的本地文件链接。
迁移、镜像数据库和镜像结果路径覆盖为临时路径；测试使用隔离工作目录，只允许打开该目录内的
SQLite 文件或内存数据库，并阻断 requests、curl 与 Python socket 出网。不获取行情，不发送真实通知。

`.github/workflows/validate.yml` 在 Windows 安装现有锁定依赖并调用相同入口，无新依赖。
本地通过不代表 GitHub runner 已实际运行；远端结果需在提交推送后确认。

离线回归覆盖：BLOB/记录数/内容保留、外键错误拒绝、备份与清单修改拒绝、24 小时健康边界、
当前 schema 非空记录恢复、旧版本拒绝、重复目标拒绝、临时迁移目标、SQLite 越界拒绝、本地链接，
以及两种主机时区的 DryRun 行为。

## 本机实际演练（2026-09-29 ET）

已完成升级前与新评估后的带清单一致备份。`.runtime/backups/round3-after-requalification.db`
恢复至全新 `.runtime/round3-restored-drill.db`，schema 为 `9e5c7b3d1a20`，完整性、外键、记录数及逐表摘要一致。
恢复和核验耗时 34.949 秒，小于 7,200 秒目标；此数字不包括应用重启或后续事实重放。
记录保存在 `.runtime/round3-restored-drill.db.restore.json`。

管理员 PowerShell 在项目目录中执行（仅在核对 DryRun 后）：

```powershell
.\scripts\install_daily_backup.ps1
```

任务尚未安装，24 小时 RPO 是目标，不能以一次人工备份声称长期达成。
