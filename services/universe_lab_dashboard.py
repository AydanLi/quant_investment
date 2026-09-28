"""Explicit-action UI for exploratory ETF universe comparisons."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from functools import partial
import re
from urllib.parse import urlparse

import pandas as pd
import streamlit as st

from config.settings import Config
from services.dashboard_display import equity_chart
from services.dashboard_i18n import localize_frame, translate
from services.etf_discovery import CachedETFDiscovery, YFinanceETFProvider


def new_editor(config: Config) -> dict:
    return {"id": None, "revision": None, "name": "", "baseline": asdict(config),
            "tickers": list(config.universe), "declarations": {}, "promoted_version": None}


def _protected(editor: dict) -> set[str]:
    baseline = editor["baseline"]
    return {baseline["cash_asset"], baseline["synthetic_cash_asset"], baseline["fear_gauge"]}


def build_declaration(issuer_url: str, declared_by: str, confirmed: bool) -> dict:
    url = urlparse(issuer_url.strip())
    if url.scheme not in {"http", "https"} or not url.netloc or not declared_by.strip() or not confirmed:
        raise ValueError("Provide an issuer HTTP(S) link, your name, and a non-leveraged/non-inverse declaration.")
    return {"issuer_url": issuer_url.strip(), "leveraged_or_inverse": False,
            "declared_by": declared_by.strip(), "declared_at": datetime.now(timezone.utc).isoformat(),
            "status": "USER_DECLARED_UNVERIFIED"}


def add_candidate(editor: dict, ticker: str, declaration: dict) -> None:
    ticker = ticker.strip().upper()
    if ticker in _protected(editor):
        raise ValueError("Cash and market-state instruments are protected.")
    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", ticker):
        raise ValueError("Invalid ETF ticker.")
    if declaration.get("leveraged_or_inverse") is not False or declaration.get("status") != "USER_DECLARED_UNVERIFIED":
        raise ValueError("An explicit exploratory classification declaration is required.")
    if ticker not in editor["tickers"]:
        editor["tickers"].append(ticker)
    editor["declarations"][ticker] = dict(declaration)


def remove_candidate(editor: dict, ticker: str) -> None:
    if ticker in _protected(editor):
        raise ValueError("Cash and market-state instruments are protected.")
    editor["tickers"] = [item for item in editor["tickers"] if item != ticker]
    editor["declarations"].pop(ticker, None)


def _load_editor(row: dict) -> dict:
    return {"id": row["id"], "revision": row["revision"], "name": row["name"],
            "baseline": dict(row["baseline_config_json"]), "tickers": list(row["candidate_tickers_json"]),
            "declarations": dict(row["declarations_json"] or {}), "promoted_version": row.get("promoted_version")}


def _require_saved_editor(repository, editor: dict) -> None:
    saved = _load_editor(repository.get_draft(editor["id"]))
    if any(saved[field] != editor[field] for field in ("revision", "name", "baseline", "tickers", "declarations")):
        raise ValueError("Save pending draft changes and reload concurrent revisions before continuing.")


def _dependencies(config: Config):
    from storage.store import ResearchStore
    from storage.repositories.universe_lab import UniverseLabRepository
    from services.universe_comparison import UniverseComparisonService

    store = ResearchStore(db_url=config.db_url)
    repository = UniverseLabRepository(engine=store.engine)
    if "_lab_discovery" not in st.session_state:
        st.session_state["_lab_discovery"] = CachedETFDiscovery(YFinanceETFProvider())
    return store, repository, UniverseComparisonService(store), st.session_state["_lab_discovery"]


def _render_comparison(store, comparison: dict, t, language: str) -> None:
    st.subheader(t("比较结果"))
    st.caption(t("批次 {id} · 状态 {status}", id=comparison["id"], status=comparison["status"]))
    if comparison.get("error"):
        st.error(str(comparison["error"]))
    scenarios = comparison.get("scenarios_json") or []
    rows, equity = [], {}
    for scenario in scenarios:
        row = {t("Scenario"): scenario["scenario_id"], t("状态"): scenario["status"], "run_id": scenario.get("run_id")}
        diagnostics = scenario.get("diagnostics") or {}
        if scenario.get("run_id"):
            run = store.experiments.get_run(int(scenario["run_id"]))
            summary = {} if run is None else (run.get("summary_json") or {})
            for metric in ("CAGR", "Sharpe", "Max Drawdown", "Annual Vol", "Metric Status"):
                row[t(metric)] = summary.get(metric)
            portfolio = store.get_run_portfolio(int(scenario["run_id"]))
            if not portfolio.empty and {"date", "equity"}.issubset(portfolio):
                # Preserve the first session's gain/loss from actual funding.
                # Legacy results without a certified opening NAV stay in dollars.
                equity[scenario["scenario_id"]] = equity_chart(portfolio, summary)["equity"]
        rows.append(row)
        with st.expander(str(scenario["scenario_id"])):
            if scenario.get("error"):
                st.error(str(scenario["error"]))
            changes = diagnostics.get("metric_deltas_vs_baseline") or {}
            if changes:
                st.caption(t("相对基线的指标差异"))
                st.dataframe(localize_frame(pd.DataFrame([changes]), language), width="stretch")
            etfs = diagnostics.get("etfs") or []
            if etfs:
                st.caption(t("持仓与未入选原因"))
                st.dataframe(localize_frame(pd.DataFrame(etfs), language), width="stretch")
            if diagnostics.get("issues"):
                st.write(diagnostics["issues"])
            if diagnostics.get("execution_rejections"):
                st.write(diagnostics["execution_rejections"])
            if scenario.get("run_id"):
                weights = store.get_run_weights(int(scenario["run_id"]), wide=True)
                if not weights.empty:
                    st.dataframe(weights, width="stretch")
    if rows:
        st.dataframe(pd.DataFrame(rows), width="stretch")
    if equity:
        st.caption(t("美元净值；已知期初资金展示于首个交易日前一会话，保留首日盈亏。"))
        st.line_chart(pd.DataFrame(equity))


def render_universe_lab(base_config: Config, language: str) -> None:
    t = partial(translate, language=language)
    st.header(t("ETF 投资池实验室"))
    st.info(t("仅供探索：资料和用户分类声明未经正式审核，比较结果不能用于订单或策略准入。"))
    try:
        store, repository, comparison_service, discovery = _dependencies(base_config)
        drafts = repository.list_drafts()
    except Exception as exc:
        st.error(t("操作未完成：{error}", error=str(exc)))
        return
    if "_lab_editor" not in st.session_state:
        st.session_state["_lab_editor"] = new_editor(base_config)
    editor = st.session_state["_lab_editor"]
    draft_map = {item["id"]: item for item in drafts}
    selected_draft = st.selectbox(t("已保存投资池"), [None, *draft_map], key="lab_draft_selection",
        format_func=lambda value: t("新投资池") if value is None else f'{draft_map[value]["name"]} · r{draft_map[value]["revision"]}')
    load_col, new_col = st.columns(2)
    if load_col.button(t("加载所选草稿"), key="lab_load", disabled=selected_draft is None):
        st.session_state["_lab_editor"] = _load_editor(repository.get_draft(selected_draft))
        st.session_state["lab_name"] = st.session_state["_lab_editor"]["name"]
        st.rerun()
    if new_col.button(t("使用当前侧栏参数新建"), key="lab_new"):
        st.session_state["_lab_editor"] = new_editor(base_config)
        st.session_state["lab_name"] = ""
        st.rerun()
    if "lab_name" not in st.session_state:
        st.session_state["lab_name"] = editor["name"]
    def remember_name():
        st.session_state["_lab_editor"]["name"] = st.session_state["lab_name"]
    st.text_input(t("投资池名称"), key="lab_name", on_change=remember_name)
    st.caption(t("当前风险池：{tickers}", tickers=", ".join(editor["tickers"])))
    with st.expander(t("基线参数快照")):
        st.json(editor["baseline"])

    st.subheader(t("发现美国上市 ETF"))
    st.text_input(t("代码或名称"), key="lab_search_query")
    query = st.session_state["lab_search_query"]
    search_col, refresh_col = st.columns(2)
    search = search_col.button(t("搜索 ETF"), key="lab_search", disabled=not query.strip())
    refresh = refresh_col.button(t("刷新搜索"), key="lab_refresh_search", disabled=not query.strip())
    if search or refresh:
        try:
            st.session_state["_lab_matches"] = discovery.search(query, refresh=refresh)
            st.session_state.pop("_lab_search_error", None)
            st.session_state.pop("lab_selected_etf", None)
        except Exception as exc:
            st.session_state["_lab_search_error"] = str(exc)
            st.session_state["_lab_matches"] = ()
    if st.session_state.get("_lab_search_error"):
        st.error(t("查询失败：{error}", error=st.session_state["_lab_search_error"]))
    matches = st.session_state.get("_lab_matches")
    if matches == () and not st.session_state.get("_lab_search_error"):
        st.info(t("没有匹配的美国上市 ETF。"))
    if matches:
        by_ticker = {item.ticker: item for item in matches}
        selected = st.selectbox(t("搜索结果"), list(by_ticker), key="lab_selected_etf",
            format_func=lambda ticker: f"{ticker} · {by_ticker[ticker].name or ''}")
        detail_col, refresh_col, quote_col = st.columns(3)
        details = detail_col.button(t("加载 ETF 资料"), key="lab_details")
        refresh_details = refresh_col.button(t("刷新 ETF 资料"), key="lab_refresh_details")
        refresh_quote = quote_col.button(t("刷新最新报价"), key="lab_quote")
        if details or refresh_details or refresh_quote:
            try:
                profiles = st.session_state.setdefault("_lab_profiles", {})
                if details or refresh_details:
                    profiles[selected] = discovery.get_profile(selected, refresh=refresh_details)
                st.session_state.setdefault("_lab_quotes", {})[selected] = discovery.get_quote(selected, refresh=refresh_quote or refresh_details)
                st.session_state.pop("_lab_detail_error", None)
            except Exception as exc:
                st.session_state["_lab_detail_error"] = str(exc)
        if st.session_state.get("_lab_detail_error"):
            st.error(t("查询失败：{error}", error=st.session_state["_lab_detail_error"]))
        profile = st.session_state.get("_lab_profiles", {}).get(selected)
        quote = st.session_state.get("_lab_quotes", {}).get(selected)
        if profile:
            st.write(profile.name or profile.ticker)
            st.caption(t("资料来源：{source}；抓取时间：{time}", source=profile.source, time=profile.retrieved_at.isoformat()))
            st.dataframe(pd.DataFrame([{t("交易所"): profile.exchange, t("币种"): profile.currency or t("未知"),
                t("类别"): profile.category or t("未知"), t("发行人"): profile.issuer or t("未知"),
                t("基金资产 AUM"): profile.aum if profile.aum is not None else t("未知"),
                t("AUM 截至日"): str(profile.aum_as_of) if profile.aum_as_of else t("未知"),
                t("成立日期"): str(profile.inception_date) if profile.inception_date else t("未知"),
                t("年度费用率"): f"{profile.expense_ratio:.2%}" if profile.expense_ratio is not None else t("未知"),
            }]), width="stretch")
            if profile.description:
                st.write(profile.description)
            else:
                st.caption(t("产品简介：暂无数据"))
            if profile.issuer_url:
                st.link_button(t("发行人网站"), profile.issuer_url)
            else:
                st.caption(t("发行人网站：暂无数据，请自行提供产品资料链接。"))
            if profile.source_url:
                st.link_button(t("查看资料来源"), profile.source_url)
        if quote:
            st.metric(t("最新报价"), t("未知") if quote.price is None else f"{quote.price:g} {quote.currency or t('未知')}")
            st.dataframe(pd.DataFrame([{
                t("报价涨跌幅"): f"{quote.change_percent:+.2f}%" if quote.change_percent is not None else t("未知"),
                t("成交量"): quote.volume if quote.volume is not None else t("未知"),
                t("市场状态"): quote.market_state or t("未知"),
            }]), width="stretch")
            st.caption(t("报价实际时间：{time}", time=quote.quoted_at.isoformat() if quote.quoted_at else t("未知")))
            st.caption(t("资料来源：{source}；抓取时间：{time}", source=quote.source, time=quote.retrieved_at.isoformat()))
            if quote.source_url:
                st.link_button(t("查看报价来源"), quote.source_url)
            st.caption(t("报价仅供参考，不是回测或成交价格。"))
        with st.form(f"lab_add_form_{selected}"):
            issuer_url = st.text_input(t("发行人产品资料链接"), key=f"lab_issuer_url_{selected}")
            declared_by = st.text_input(t("声明人"), key="lab_declared_by")
            confirmed = st.checkbox(t("我声明 {ticker} 是非杠杆、非反向 ETF；此声明仅供探索。", ticker=selected),
                key=f"lab_nonleveraged_{selected}")
            if st.form_submit_button(t("加入候选池"), disabled=profile is None):
                try:
                    add_candidate(editor, selected, build_declaration(issuer_url, declared_by, confirmed))
                    st.rerun()
                except ValueError as exc:
                    st.error(t("操作未完成：{error}", error=str(exc)))

    removable = [ticker for ticker in editor["tickers"] if ticker not in _protected(editor)]
    removal = st.multiselect(t("从风险池移除"), removable, key="lab_remove_tickers")
    def remove_selected():
        for ticker in st.session_state["lab_remove_tickers"]:
            remove_candidate(editor, ticker)
        st.session_state["lab_remove_tickers"] = []
    st.button(t("移除所选 ETF"), key="lab_remove", disabled=not removal, on_click=remove_selected)
    st.caption(t("BIL、CASH_USD 与波动率指标受保护；SPY 可移出风险池，仍保留为市场基准。"))
    if st.button(t("保存投资池草稿"), key="lab_save", disabled=not editor["name"].strip()):
        try:
            row = repository.save_draft(editor["name"], Config(**editor["baseline"]), editor["tickers"],
                editor["declarations"], draft_id=editor["id"], expected_revision=editor["revision"])
            st.session_state["_lab_editor"] = editor = _load_editor(row)
            st.success(t("草稿已保存，版本 {revision}", revision=editor["revision"]))
        except Exception as exc:
            st.error(t("操作未完成：{error}", error=str(exc)))

    if editor["id"] is None:
        st.caption(t("保存草稿后可运行整池、逐只增删比较，并保留历史。"))
        return
    st.subheader(t("同区间比较"))
    st.caption(t("一次比较包含基线、完整候选池和逐只增删情景；未修改其他策略参数。"))
    trade_start = st.text_input(t("比较开始日期"), value=editor["baseline"]["start_date"], key="lab_trade_start")
    trade_end = st.text_input(t("比较结束日期"), value="", key="lab_trade_end",
        help=t("留空使用最近已完成的 NYSE 交易会话。"))
    warmup = st.text_input(t("预热开始日期（可留空）"), key="lab_warmup_start")
    if st.button(t("运行整池与逐只比较"), key="lab_run"):
        try:
            # Require saving pending edits; compare the exact stored revision.
            _require_saved_editor(repository, editor)
            comparison = comparison_service.prepare(editor["id"], editor["revision"],
                trade_start=trade_start, trade_end=trade_end or None, warmup_start=warmup or None)
            progress = st.empty()
            def show_progress(event):
                progress.info(t("比较进度：{completed}/{total} · {scenario}",
                    completed=event.get("completed", 0), total=event.get("total", 0), scenario=event.get("scenario_id", "")))
            comparison_service.run(comparison["id"], progress=show_progress)
        except Exception as exc:
            st.error(t("操作未完成：{error}", error=str(exc)))
    comparisons = repository.list_comparisons(editor["id"])
    if comparisons:
        comparison_map = {item["id"]: item for item in comparisons}
        comparison_id = st.selectbox(t("比较历史"), list(comparison_map), key=f"lab_comparison_{editor['id']}")
        _render_comparison(store, repository.get_comparison(comparison_id), t, language)

    with st.expander(t("生成正式投资池草稿")):
        st.caption(t("仅生成未批准的新版本；正式分类证据、季度生效与人工批准仍走现有流程。"))
        version = st.text_input(t("新 UniverseVersion 名称"), key="lab_formal_version")
        if st.button(t("生成正式草稿"), key="lab_promote", disabled=not version.strip()):
            try:
                _require_saved_editor(repository, editor)
                created = repository.promote_draft(editor["id"], editor["revision"], new_version=version.strip())
                st.success(t("已生成未批准草稿：{version}", version=created))
            except Exception as exc:
                st.error(t("操作未完成：{error}", error=str(exc)))
