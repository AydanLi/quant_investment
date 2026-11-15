# XLF 2016 证券分配取证包

语言：中文 | [English](README_EN.md)

更新：2026-11-13。全部材料为 `PENDING_HUMAN_REVIEW`；草稿未导入数据库，没有人工裁决、批准或 `VERIFIED` 记录。本包不改变原行情、快照、成交或既有证据。

## 本次取得的材料

| 材料 | 实际结果 | 可以支持的核验 | 尚不能证明 |
|---|---|---|---|
| [发行人分红历史原工作簿](../payments/spdr-etf-historical-distributions.xlsx) | 由 payments 工作包取得 HTTP 200；本包独立读取并核对原 XML 单元格及 SHA-256 | `dividend!B11831=XLF`，D/E/F 列为 2016-09-19 / 09-21 / 09-22，G 列为 `0.139146`，可与事件原文交叉核验比例和日期 | G1 是通用 `DIVIDEND ($)` 标题，该事件不能据此变成现金付款；不证明碎股交付、现金替代或账户到账 |
| [SSGA Form 8937](ssga_xlf_form8937.pdf) | HTTP 200，原文件摘要与 2026-09-30 下载一致；3 页均已渲染并逐页查看 | 附件中的除权、登记、应付日期；税务分类，签字日期 2016-11-15 | 税务金额不能直接记为现金或通用经济成本分配；签字日期不能冒充实际公开时间 |
| [SEC 发行人年报](https://www.sec.gov/Archives/edgar/data/1064641/000119312516786454/d235287dncsr.htm) | 原 HTML 下载仍 HTTP 403，失败响应保存；官方网页阅读器可读 | Printed page 94 的事件说明载有每股 XLF 分配 0.139146 股 XLRE，登记 09-21、支付 09-22 | [阅读摘要](sec_reader_summary.json)不是原始 HTML，不能声称原文件下载成功 |
| [大和证券 2016 年客户通知](daiwa_20160923_notice.pdf) | 新找到并 HTTP 200 下载，1 页已渲染查看 | 一般客户通知列出比例 `0.139146`、当地除权 09-19、分配开始 09-22，作为独立佐证 | 不是 ETF 发行人文件，也不是本项目现金账户的碎股或到账事实；不能移用日本账户条款 |
| [BOX 通知](box_2016_xlf_adjustment.pdf) | HTTP 200，摘要与旧文件一致；仅核对相关第 1 页 | 说明证券分配及日期，期权交割比例当时待定 | 期权可交割物不能替代普通现金账户的交付事实 |
| [Tiingo 字段说明](tiingo_eod_documentation.html)、[Yahoo 复权说明](yahoo_adjusted_close_help.html) | 均 HTTP 200 保存 | 通用字段定义 | 没有取得 XLF 事件专属的字段转换授权、因子和适用区间 |

原始下载的实际 UTC 时间、HTTP 状态、来源 URL 和 SHA-256 见 [retrieval_manifest.json](retrieval_manifest.json)。第一次默认沙箱下载为连接失败；第二次授权网络尝试的结果单独保留。没有因 403 更换主源或伪造身份。

## 关键结论与剩余缺口

可下载的发行人工作簿补充了比例和日期的待审原始材料；原 SEC HTML 仍未下载成功。发行人工作簿和税表的实际公开时间未知，所有草稿 `published_at` 保持空值。税表附件的 “September 31, 2016” 为原文错误，本包未改原文件。

仍需核验：

1. Tiingo `divCash=4.44014886` 对此次非现金分配的精确定义、估值日期和单位；是否混合其他现金分配。
2. Yahoo `splitFactor=1.231` 是何种数据表示；哪些 OHLCV/分红字段受影响、何时适用，及供应商公布的转换依据。它不是新增 XLF 真实股份的证明。
3. 2016-09-19 独立开盘差异：主源 19.35、次源 19.1800003，而收盘约 19.31 一致。不能用除权前的转换一并解释。
4. 实际交付、碎股、现金替代、账户可用日期和成本分配。缺少这些资料时继续保留证券应收与未知成本状态；未知成本本身不禁止可信净值计算或安全减仓。

`1.231` 是已保存的 Yahoo 行动字段原值，本包没有从两源价格比例拟合任何转换，也没有填写未知的 `operation`、`factor` 或起止日期。

## 可审阅文件与下一步

- [原始行情样本](xlf_raw_samples_snapshot7.csv)：快照 7 中 2016-09-12 至 09-23 的 XLF/XLRE、双源共 40 行；不包含转换后的推测值。
- [样本身份与原始行动](xlf_source_context_snapshot7.json)：固定快照及原始哈希，避免把旧资料误绑新输入。
- [工作簿单元格核对](issuer_distribution_row.json)：原文件摘要、具体单元格和明确的非现金限制。
- [新版发行人事件草稿](xlf_distribution_draft.json)：引用新工作簿；交付规则仍 `UNCONFIRMED`。
- [新版 Tiingo 草稿](xlf_tiingo_basis_draft.json)与[新版 Yahoo 草稿](xlf_yahoo_basis_draft.json)：绑定快照 7 和精确原行动修订；所有转换参数仍待确认。
- [中文询证草稿](vendor_inquiries.md) | [English inquiry drafts](vendor_inquiries_en.md)：只保存，没有发送。
- [视觉核对记录](visual_review.json)与[本包文件摘要](package_manifest.json)。

三个草稿引用既有修订链的最新 DRAFT 记录作为 `supersedes_id`，但未写入数据库。它们仅供人工检查；使用前须再次核对目标快照的行动修订与证据适用范围。不要直接复制旧 `VERIFIED` 身份。

人工核验后创建新证据修订、重评新经济视图和 QA；对仍异常的开盘记录单独取证并逐指纹裁决。旧快照与历史成交保留。后验资料维持研究重述身份，不能补签成历史前瞻证据。
