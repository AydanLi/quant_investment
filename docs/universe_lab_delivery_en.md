# ETF Universe Lab Delivery and Validation

[简体中文](universe_lab_delivery.md) | [Usage](../README_EN.md) | [Architecture](../quant_system_architecture_overview_en.md)

## Implemented Behavior

Based on `94af1de`, the main dashboard now includes a separate bilingual ETF Universe Lab. It supports
U.S.-listed ETF discovery, background information and latest available quotes, revisioned candidate
drafts, fixed-parameter whole-universe and individual addition/removal comparisons, and future-quarter
formal universe drafts. Existing frozen strategies remain unchanged; no live or broker connection was created.

A replaceable provider interface uses the existing yfinance dependency. Search/profile/quote caches
last 15 minutes/24 hours/60 seconds. Missing values are not inferred, market capitalization does not
substitute for AUM, and quote/retrieval/AUM dates remain distinct. Issuer links and classification
declarations are scoped to individual tickers. Missing or mismatched returned symbols fail explicitly.

Historical exploration retains Tiingo as-traded bars, corporate actions and the existing economic
ledger. All scenarios share the union snapshot, RF observations, scoring window and initial cash.
Individual scenarios each modify the original universe independently. Warmup covers 756 actual
sessions before the quarter containing the legal initial signal; later ETF inception never shifts
scoring. Unknown payment dates remain receivables. Economic errors block dependent scenarios, while
evidence limitations remain visible. Holdings, selection exclusions and execution refusals are saved.

Persistence checks the complete economic configuration, exact simulation identity, snapshot digest,
scoring dates and NAV coverage. A scenario's experiment and completion state commit atomically. All
attempts remain available; interrupted batches do not become successful, automatically resume orders
or select new parameters. Exploratory data, experiments and declarations cannot enter formal research
admission, executable signals, Paper or OMS.

Formal drafts retain editor revisions and comparison references. Approval checks new issuer evidence,
U.S. ETF identity and quarterly effective dates. Concurrent approval cannot replace the first approval.
Protocols resolve actual approved members, with checks at registration and freezing. Reloading the same
formal universe preserves its existing origin instead of conflicting with or erasing it.

## Regression and Integration Evidence

| Check | Result and evidence |
|---|---|
| Previous baseline | Isolated `94af1de` copy: 497 passed; an in-place source-identity race during edits was not used as the baseline |
| Full suite | 609 passed, one pandas FutureWarning already present in the baseline; 268.62 seconds; log `.runtime/etf_lab_full_tests_verified.log` |
| Identity and purpose | Missing/mismatched quote symbols, cross-ETF declarations, exploratory CLI/shared research, signal and execution rejection |
| Economic comparisons | Identical universes, late inception, first-session initialization, missing RF/reference benchmarks, bad-ticker isolation, costs and first-day loss |
| Persistence and approval | Changed configuration/window, empty NAV and false snapshot hashes rejected; atomic failure rollback; duplicate claims and approval races blocked |
| UI | AppTest covers the empty-history entry point, discovery through comparison/formal draft, bilingual/workspace side effects and initial-capital charts; main research history excludes Lab results before applying the query limit |
| Environment | Python 3.14.3 and all 68 locked packages match; dependency, compilation and Alembic schema checks pass |

Independent review findings received reproducing regressions before fixes: origin conflicts on formal
reload, overwritten approvals, result identity mismatches, reused ETF form state and mislabeled quote
identity. Source-identity failures caused by concurrent development were recorded and rerun after
production code stopped changing; identity guards were not weakened.

The public SPY probe at 2026-09-28 22:22 UTC returned U.S. ETF search results, name, category, issuer,
description, AUM and a timestamped quote. A 22:26 UTC follow-up verified inception date, change,
volume and market state. Issuer website, the known-ratio expense field and AUM as-of date were missing
and remain Unknown. Restricted-network attempts initially failed; authorized public-source access
succeeded. This does not establish coverage for every ETF or exchange-real-time quotes.

## Migration and Legacy Evidence

Migration `8d4b6a2c9e10` adds two business tables and purpose/classification fields. A consistent backup
copy passed upgrade, downgrade and repeat upgrade before the working database was upgraded. Row-wise
digests of every old column in all 35 original tables and their row counts match. Integrity is `ok`,
foreign-key violations are zero, and schema comparison reports no pending operations.

All five legacy raw-data hash outcomes are unchanged: snapshots 1–3 failed before and after migration;
4–5 passed before and after. Legacy evidence was not reapproved, and existing snapshot states remain
unchanged. Unknown purposes, classification evidence and approvals were not backfilled.

The consistent local backup is `.runtime/quant_research_before_etf_lab_20260928.db`; rehearsal,
table digests and old hash results are in `.runtime/etf_lab_migration_verification.json`. Full-suite,
regression and connectivity evidence is also retained under `.runtime/`, outside version control.

The migration can be downgraded before new business records exist. Once drafts, comparisons or approval
evidence exist, downgrade explicitly refuses to discard them: repair forward, or restore a consistent
backup and replay facts.

## Remaining Boundaries

- Free latest quotes are not guaranteed real-time. Current AUM and fund descriptions are not historical factors.
- Historical simulation requires usable Tiingo raw-data access and coverage. Missing access is explained;
  live connectivity verification covered only public discovery/information, while historical integration used offline evidence fixtures.
- Comparisons remain fixed-parameter `CURRENT_UNIVERSE_BACKCAST` with historical universe integrity false.
- Unknown payment dates, unresolved discrepancies, historical membership, frozen-version new samples
  and broker fills remain separate admission constraints. Passing tests proves neither profitability nor live readiness.
