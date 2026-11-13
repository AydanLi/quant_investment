"""Database schema for the quant research platform.

Single source of truth for all tables, defined with SQLAlchemy Core so the same
schema runs unchanged on SQLite (today) and Postgres / MySQL (later). Only
portable column types are used (Integer / Float / String / DateTime / JSON);
no dialect-specific SQL appears here.

Alembic imports ``metadata`` from this module to autogenerate migrations, so
this file — not the live database — is the authoritative definition.
"""
from __future__ import annotations

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    func,
    text,
)

# Explicit naming convention so every constraint/index has a deterministic name.
# Alembic needs this to emit clean ALTER statements, and named constraints
# behave consistently across SQLite / Postgres / MySQL.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

metadata = MetaData(naming_convention=NAMING_CONVENTION)


# --------------------------------------------------------------------------- #
# experiment_runs: one row per backtest run.
# Filterable params are promoted to columns; the complete config is also kept
# as JSON so any run is fully reproducible regardless of future param changes.
# --------------------------------------------------------------------------- #
experiment_runs = Table(
    "experiment_runs",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("scenario_name", String(200)),
    Column("purpose", String(40)),
    # Reproducibility: full config snapshot + a hash for dedup / lookup.
    Column("config_json", JSON, nullable=False),
    Column("config_hash", String(64)),
    # Promoted, queryable config fields (mirrors of values inside config_json).
    Column("start_date", String(20)),
    Column("end_date", String(20)),
    Column("benchmark", String(20)),
    Column("rebalance_frequency", String(4)),
    Column("top_n", Integer),
    Column("min_momentum_threshold", Float),
    Column("target_annual_vol", Float),
    Column("max_asset_weight", Float),
    Column("risk_off_cash_weight", Float),
    Column("vix_risk_off_threshold", Float),
    Column("vix_high_threshold", Float),
    Column("trading_cost_bps", Float),
    # Summary metrics.
    Column("start_equity", Float),
    Column("end_equity", Float),
    Column("total_return", Float),
    Column("cagr", Float),
    Column("annual_vol", Float),
    Column("sharpe", Float),
    Column("sortino", Float),
    Column("max_drawdown", Float),
    Column("avg_turnover", Float),
    # Latest-signal pointer + research metadata.
    Column("latest_signal_date", String(20)),
    Column("latest_regime", String(40)),
    Column("status", String(20), nullable=False, server_default="complete"),
    Column("notes", String),
    Column("tags", String(200)),
    Column("dataset_snapshot_id", Integer, ForeignKey("dataset_snapshots.id")),
    Column("universe_version", String(40), ForeignKey("universe_versions.version")),
    Column("strategy_version", String(40), ForeignKey("strategy_versions.version")),
    Column("admissible", Integer, nullable=False, server_default="0"),
    Column("invalidated_reason", String),
    Column("summary_json", JSON),
    Column("runtime_hash", String(64)),
    Index("ix_experiment_runs_config_hash", "config_hash"),
    Index("ix_experiment_runs_scenario_name", "scenario_name"),
)


# --------------------------------------------------------------------------- #
# portfolio_daily: one row per day, per run.
# --------------------------------------------------------------------------- #
portfolio_daily = Table(
    "portfolio_daily",
    metadata,
    Column("id", Integer, primary_key=True),
    Column(
        "run_id",
        Integer,
        ForeignKey("experiment_runs.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("date", String(20), nullable=False),
    Column("equity", Float),
    Column("gross_return", Float),
    Column("daily_return", Float),
    Column("regime", String(40)),
    Column("turnover", Float),
    Column("est_trading_cost", Float),
    Column("est_slippage", Float),
    Column("est_impact", Float),
    Column("est_cost", Float),
    Column("cost_dollars", Float),
    Column("cash", Float),
    Column("settled_cash", Float),
    Column("unsettled_cash", Float),
    Column("dividend_receivable", Float),
    Column("drawdown", Float),
    Column("high_water", Float),
    Column("risk_status", String(30)),
    Column("stop_triggered", Integer),
    Column("maximum_adv_fraction", Float),
    UniqueConstraint("run_id", "date", name="uq_portfolio_daily_run_id_date"),
    Index("ix_portfolio_daily_run_id_date", "run_id", "date"),
)


# --------------------------------------------------------------------------- #
# portfolio_weights: daily per-asset weight, long format.
# NEW vs the old store — captures what the portfolio actually held each day.
# --------------------------------------------------------------------------- #
portfolio_weights = Table(
    "portfolio_weights",
    metadata,
    Column("id", Integer, primary_key=True),
    Column(
        "run_id",
        Integer,
        ForeignKey("experiment_runs.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("date", String(20), nullable=False),
    Column("ticker", String(20), nullable=False),
    Column("weight", Float, nullable=False),
    UniqueConstraint(
        "run_id", "date", "ticker", name="uq_portfolio_weights_run_id_date_ticker"
    ),
    Index("ix_portfolio_weights_run_id_date", "run_id", "date"),
)


# --------------------------------------------------------------------------- #
# orders: rebalance trades emitted by the (mock) broker.
# --------------------------------------------------------------------------- #
orders = Table(
    "orders",
    metadata,
    Column("id", Integer, primary_key=True),
    Column(
        "run_id",
        Integer,
        ForeignKey("experiment_runs.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("order_date", String(20), nullable=False),
    Column("signal_date", String(20)),
    Column("ticker", String(20)),
    Column("side", String(8)),
    Column("weight_change", Float),
    Column("quantity", Float),
    Column("notional", Float),
    Column("price", Float),
    Column("est_cost", Float),
    Column("trading_cost_dollars", Float),
    Column("slippage_dollars", Float),
    Column("impact_cost_dollars", Float),
    Column("adv_fraction", Float),
    Column("average_entry_cost", Float),
    Column("gross_realized_pnl", Float),
    Column("realized_pnl", Float),
    Index("ix_orders_run_id", "run_id"),
)


# --------------------------------------------------------------------------- #
# signals: latest target allocation snapshot for a run.
# --------------------------------------------------------------------------- #
signals = Table(
    "signals",
    metadata,
    Column("id", Integer, primary_key=True),
    Column(
        "run_id",
        Integer,
        ForeignKey("experiment_runs.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("signal_date", String(20), nullable=False),
    Column("regime", String(40)),
    Column("ticker", String(20)),
    Column("weight", Float),
    Index("ix_signals_run_id", "run_id"),
)


# --------------------------------------------------------------------------- #
# market_data: cached OHLCV bars, shared across runs.
# Download once, reuse everywhere -> reproducible backtests, no API hammering.
# --------------------------------------------------------------------------- #
market_data = Table(
    "market_data",
    metadata,
    Column("ticker", String(20), primary_key=True),
    Column("date", String(20), primary_key=True),
    Column("open", Float),
    Column("high", Float),
    Column("low", Float),
    Column("close", Float),
    Column("volume", Float),
    Column("auto_adjusted", Integer, nullable=False, server_default="1"),
    Column("source", String(40), nullable=False, server_default="yfinance"),
    Column("fetched_at", DateTime, nullable=False, server_default=func.now()),
    Index("ix_market_data_ticker_date", "ticker", "date"),
)

# Trusted-data v3 tables. The legacy ``market_data`` table remains read-only.
raw_market_data = Table(
    "raw_market_data",
    metadata,
    Column("ticker", String(20), primary_key=True),
    Column("date", String(20), primary_key=True),
    Column("source", String(40), primary_key=True),
    Column("open", Float),
    Column("high", Float),
    Column("low", Float),
    Column("close", Float),
    Column("volume", Float),
    Column("revision", Integer, nullable=False, server_default="1"),
    Column("fetched_at", DateTime, nullable=False, server_default=func.now()),
    Index("ix_raw_market_data_ticker_date", "ticker", "date"),
)

security_master = Table(
    "security_master",
    metadata,
    Column("ticker", String(20), primary_key=True),
    Column("source", String(40), primary_key=True),
    Column("name", String(200)),
    Column("asset_type", String(60)),
    Column("exchange", String(60)),
    Column("listing_date", String(20)),
    Column("delisting_date", String(20)),
    Column("leveraged_or_inverse", Integer, nullable=False, server_default="0"),
    Column("metadata_json", JSON, nullable=False),
    Column("fetched_at", DateTime, nullable=False, server_default=func.now()),
    Index("ix_security_master_ticker", "ticker"),
)

corporate_actions = Table(
    "corporate_actions",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("ticker", String(20), nullable=False),
    Column("ex_date", String(20), nullable=False),
    Column("action_type", String(20), nullable=False),
    Column("cash_amount", Float, nullable=False, server_default="0"),
    Column("split_factor", Float, nullable=False, server_default="1"),
    Column("status", String(20), nullable=False, server_default="active"),
    Column("source", String(40), nullable=False),
    Column("payment_date", String(20)),
    Column("payment_source", String(200)),
    Column("fetched_at", DateTime, nullable=False, server_default=func.now()),
    UniqueConstraint(
        "ticker", "ex_date", "action_type", "source",
        name="uq_corporate_actions_ticker_ex_date_action_type_source",
    ),
    Index("ix_corporate_actions_ticker_ex_date", "ticker", "ex_date"),
)

data_revisions = Table(
    "data_revisions",
    metadata,
    Column("old_text", String(500)),
    Column("new_text", String(500)),
    Column("id", Integer, primary_key=True),
    Column("dataset_table", String(40), nullable=False),
    Column("ticker", String(20), nullable=False),
    Column("date", String(20), nullable=False),
    Column("field", String(40), nullable=False),
    Column("old_value", Float),
    Column("new_value", Float),
    Column("source", String(40), nullable=False),
    Column("detected_at", DateTime, nullable=False, server_default=func.now()),
    Index("ix_data_revisions_ticker_date", "ticker", "date"),
)

data_ingestion_attempts = Table(
    "data_ingestion_attempts", metadata,
    Column("id", Integer, primary_key=True),
    Column("attempt_key", String(80), nullable=False, unique=True),
    Column("recorded_at", DateTime, nullable=False),
    Column("requested_config_json", JSON, nullable=False),
    Column("input_contract_hash", String(64), nullable=False),
    Column("outcome", String(30), nullable=False),
    Column("payload_encoding", String(30), nullable=False),
    Column("payload_blob", LargeBinary, nullable=False),
    Column("payload_sha256", String(64), nullable=False),
    Column("diagnostic_json", JSON, nullable=False),
    Column("record_hash", String(64), nullable=False),
)

economic_evidence = Table(
    "economic_evidence", metadata,
    Column("id", Integer, primary_key=True),
    Column("kind", String(40), nullable=False),
    Column("event_id", String(160), nullable=False),
    Column("revision_hash", String(64), nullable=False, unique=True),
    Column("record_hash", String(64)),
    Column("terms_json", JSON, nullable=False),
    Column("documents_json", JSON, nullable=False),
    Column("status", String(20), nullable=False),
    Column("published_at", DateTime),
    Column("recorded_at", DateTime, nullable=False),
    Column("recorded_by", String(120), nullable=False),
    Column("supersedes_id", Integer, ForeignKey("economic_evidence.id"), unique=True),
)

dataset_snapshots = Table(
    "dataset_snapshots",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("as_of", String(40), nullable=False),
    Column("start_date", String(20)),
    Column("end_date", String(20)),
    Column("primary_source", String(40), nullable=False),
    Column("secondary_source", String(40)),
    Column("content_hash", String(64), nullable=False, unique=True),
    Column("status", String(20), nullable=False),
    Column("decision_set_hash", String(64)),
    Column("quality_json", JSON, nullable=False),
    Column("source_metadata_json", JSON),
    Column("input_contract_json", JSON),
    Column("input_contract_hash", String(64)),
    Column("ingestion_attempt_id", Integer, ForeignKey("data_ingestion_attempts.id")),
    Column("economic_evidence_json", JSON),
    Column("economic_evidence_hash", String(64)),
    Index("ix_dataset_snapshots_content_hash", "content_hash"),
)

dataset_snapshot_bars = Table(
    "dataset_snapshot_bars",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("snapshot_id", Integer, ForeignKey("dataset_snapshots.id", ondelete="CASCADE"), nullable=False),
    Column("ticker", String(20), nullable=False),
    Column("date", String(20), nullable=False),
    Column("role", String(20), nullable=False),
    Column("source", String(40), nullable=False),
    Column("open", Float),
    Column("high", Float),
    Column("low", Float),
    Column("close", Float),
    Column("volume", Float),
    UniqueConstraint("snapshot_id", "ticker", "date", "role", name="uq_dataset_snapshot_bars_snapshot_ticker_date_role"),
    Index("ix_dataset_snapshot_bars_snapshot_ticker", "snapshot_id", "ticker"),
)

dataset_snapshot_actions = Table(
    "dataset_snapshot_actions",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("snapshot_id", Integer, ForeignKey("dataset_snapshots.id", ondelete="CASCADE"), nullable=False),
    Column("ticker", String(20), nullable=False),
    Column("ex_date", String(20), nullable=False),
    Column("action_type", String(20), nullable=False),
    Column("role", String(20), nullable=False),
    Column("cash_amount", Float, nullable=False),
    Column("split_factor", Float, nullable=False),
    Column("status", String(20), nullable=False),
    Column("source", String(40), nullable=False),
    Column("payment_date", String(20)),
    Column("payment_source", String(200)),
    UniqueConstraint("snapshot_id", "ticker", "ex_date", "action_type", "role", name="uq_dataset_snapshot_actions_snapshot_ticker_date_type_role"),
    Index("ix_dataset_snapshot_actions_snapshot_ticker", "snapshot_id", "ticker"),
)

data_quality_decisions = Table(
    "data_quality_decisions",
    metadata,
    Column("id", Integer, primary_key=True),
    Column(
        "source_snapshot_id",
        Integer,
        ForeignKey("dataset_snapshots.id", ondelete="RESTRICT"),
        nullable=False,
    ),
    Column("issue_fingerprint", String(64), nullable=False),
    Column("issue_code", String(60), nullable=False),
    Column("ticker", String(20), nullable=False),
    Column("start_date", String(20), nullable=False),
    Column("end_date", String(20), nullable=False),
    Column("raw_data_hash", String(64), nullable=False),
    Column("disposition", String(40), nullable=False),
    Column("normalization_json", JSON, nullable=False),
    Column("evidence_json", JSON, nullable=False),
    Column("reason", String, nullable=False),
    Column("decided_by", String(100), nullable=False),
    Column("decided_at", DateTime, nullable=False, server_default=func.now()),
    Column("decision_hash", String(64), nullable=False, unique=True),
    Column("dependency_spec_json", JSON),
    Column("dependency_hash", String(64)),
    Column("inherited_from_decision_id", Integer, ForeignKey("data_quality_decisions.id")),
    UniqueConstraint(
        "source_snapshot_id",
        "issue_fingerprint",
        name="uq_data_quality_decisions_snapshot_issue",
    ),
    Index(
        "ix_data_quality_decisions_snapshot_ticker_dates",
        "source_snapshot_id",
        "ticker",
        "start_date",
        "end_date",
    ),
)

universe_versions = Table(
    "universe_versions",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("version", String(40), nullable=False, unique=True),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("effective_date", String(20), nullable=False),
    Column("status", String(20), nullable=False, server_default="draft"),
    Column("seed_tickers_json", JSON, nullable=False),
    Column("rules_json", JSON, nullable=False),
    Column("eligibility_json", JSON),
    Column("origin_json", JSON),
    Column("classification_evidence_json", JSON),
    Column("approved_at", DateTime),
    Column("approved_by", String(100)),
    Column("historical_universe_integrity", Integer, nullable=False, server_default="0"),
)

simulation_universe_drafts = Table(
    "simulation_universe_drafts", metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(200), nullable=False),
    Column("revision", Integer, nullable=False, server_default="1"),
    Column("baseline_config_json", JSON, nullable=False),
    Column("candidate_tickers_json", JSON, nullable=False),
    Column("declarations_json", JSON, nullable=False),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("updated_at", DateTime, nullable=False, server_default=func.now()),
    Column("promoted_version", String(40), ForeignKey("universe_versions.version")),
)

universe_comparisons = Table(
    "universe_comparisons", metadata,
    Column("id", Integer, primary_key=True),
    Column("draft_id", Integer, ForeignKey("simulation_universe_drafts.id"), nullable=False),
    Column("draft_revision", Integer, nullable=False),
    Column("draft_snapshot_json", JSON, nullable=False),
    Column("settings_json", JSON, nullable=False),
    Column("identity_json", JSON, nullable=False),
    Column("input_hash", String(64), nullable=False),
    Column("scenarios_json", JSON, nullable=False),
    Column("dataset_snapshot_id", Integer, ForeignKey("dataset_snapshots.id")),
    Column("metadata_json", JSON),
    Column("status", String(20), nullable=False, server_default="PENDING"),
    Column("version", Integer, nullable=False, server_default="1"),
    Column("execution_token", String(40)),
    Column("error", String),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("started_at", DateTime),
    Column("completed_at", DateTime),
    Index("ix_universe_comparisons_draft_id", "draft_id"),
)

strategy_versions = Table(
    "strategy_versions",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("version", String(40), nullable=False, unique=True),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("frozen_at", DateTime),
    Column("status", String(20), nullable=False, server_default="draft"),
    Column(
        "universe_version",
        String(40),
        ForeignKey("universe_versions.version"),
        nullable=False,
    ),
    Column(
        "dataset_snapshot_id",
        Integer,
        ForeignKey("dataset_snapshots.id"),
        nullable=False,
    ),
    Column("code_commit", String(64)),
    Column("protocol_json", JSON, nullable=False),
    Column("runtime_manifest_json", JSON),
    Column("runtime_hash", String(64)),
    Column("approved_by", String(100)),
    Column("approved_at", DateTime),
    Column("paper_start", DateTime),
    Column("local_sim_start", DateTime),
    Column("paper_clock_restart_reason", String),
    Column("research_policy_version", String(80), ForeignKey("research_policies.policy_version")),
)

admission_runs = Table(
    "admission_runs",
    metadata,
    Column("id", Integer, primary_key=True),
    Column(
        "strategy_version",
        String(40),
        ForeignKey("strategy_versions.version", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("updated_at", DateTime, nullable=False, server_default=func.now()),
    Column("completed_at", DateTime),
    Column("methodology", String(100), nullable=False),
    Column("status", String(20), nullable=False),
    Column("selection_uses_future_holdout", Integer, nullable=False, server_default="0"),
    Column("results_json", JSON, nullable=False),
    Column("error_message", String),
    Column("runtime_hash", String(64)),
    Column("parent_runtime_hash", String(64)),
    Column("evidence_role", String(40), nullable=False, server_default="research_selector"),
    Column("research_policy_version", String(80), ForeignKey("research_policies.policy_version")),
    Column("research_family", String(100), index=True),
    Column("protocol_hash", String(64)),
    Column("research_start", String(20)),
    Column("research_end", String(20)),
    Column("holdout_start", String(20)),
    Column("holdout_end", String(20)),
    Column("resumed_from_run_id", Integer, ForeignKey("admission_runs.id")),
    Index("ix_admission_runs_strategy_version", "strategy_version"),
)

parameter_trials = Table(
    "parameter_trials",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("admission_run_id", Integer, ForeignKey("admission_runs.id", ondelete="CASCADE"), nullable=False),
    Column("stage", String(30), nullable=False, server_default="final"),
    Column("fold_key", String(100), nullable=False, server_default="ALL"),
    Column("label", String(100), nullable=False),
    Column("parameters_json", JSON, nullable=False),
    Column("folds_json", JSON, nullable=False),
    Column("status", String(20), nullable=False),
    Column("score", Float),
    Column("updated_at", DateTime, nullable=False, server_default=func.now()),
    UniqueConstraint(
        "admission_run_id",
        "stage",
        "fold_key",
        "label",
        name="uq_parameter_trials_admission_stage_fold_label",
    ),
)

signal_decisions = Table(
    "signal_decisions",
    metadata,
    Column("recorded_at", DateTime, server_default=func.now()),
    Column("id", Integer, primary_key=True),
    Column("decision_key", String(64), nullable=False, unique=True),
    Column("environment", String(20), nullable=False),
    Column(
        "strategy_version",
        String(40),
        ForeignKey("strategy_versions.version"),
        nullable=False,
    ),
    Column(
        "universe_version",
        String(40),
        ForeignKey("universe_versions.version"),
        nullable=False,
    ),
    Column(
        "dataset_snapshot_id",
        Integer,
        ForeignKey("dataset_snapshots.id"),
        nullable=False,
    ),
    Column("signal_session", String(20), nullable=False),
    Column("data_as_of", String(40), nullable=False),
    Column("generated_at", DateTime, nullable=False),
    Column("next_rebalance_session", String(20), nullable=False),
    Column("status", String(20), nullable=False),
    Column("regime", String(40), nullable=False),
    Column("decision_json", JSON, nullable=False),
    Column("runtime_hash", String(64)),
    Column("executed_at", DateTime),
    Column("account_ref", String(80)),
    Column("revision", Integer, nullable=False, server_default="0"),
    Column("supersedes_decision_id", Integer, ForeignKey("signal_decisions.id")),
    UniqueConstraint(
        "environment",
        "strategy_version",
        "signal_session",
        "account_ref",
        "revision",
        name="uq_signal_decisions_account_session_revision",
    ),
)

paper_cycles = Table(
    "paper_cycles",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("environment", String(20), nullable=False),
    Column(
        "strategy_version",
        String(40),
        ForeignKey("strategy_versions.version"),
        nullable=False,
    ),
    Column(
        "signal_decision_id",
        Integer,
        ForeignKey("signal_decisions.id"),
        nullable=False,
    ),
    Column("signal_session", String(20), nullable=False),
    Column("execution_session", String(20), nullable=False),
    Column("approval_deadline", DateTime, nullable=False),
    Column("status", String(30), nullable=False),
    Column("missed_reason", String),
    Column("execution_payload_json", JSON),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("updated_at", DateTime, nullable=False, server_default=func.now()),
    Column("account_ref", String(80)),
    UniqueConstraint("signal_decision_id", name="uq_paper_cycles_signal_decision_id"),
)

paper_accounts = Table(
    "paper_accounts",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("environment", String(20), nullable=False),
    Column("account_ref", String(80), nullable=False),
    Column(
        "strategy_version",
        String(40),
        ForeignKey("strategy_versions.version"),
        nullable=False,
    ),
    Column("nav", Float, nullable=False),
    Column("settled_cash", Float, nullable=False),
    Column("available_cash", Float, nullable=False),
    Column("positions_json", JSON, nullable=False),
    Column("high_water", Float, nullable=False),
    Column("risk_state", String(30), nullable=False, server_default="NORMAL"),
    Column("halt_reasons_json", JSON, nullable=False, server_default="[]"),
    Column("drift_state", String(30), nullable=False, server_default="NORMAL"),
    Column("accounting_state_json", JSON, nullable=False, server_default="{}"),
    Column("high_water_close_id", Integer),
    Column("risk_epoch", Integer, nullable=False, server_default="0"),
    Column("last_valuation_session", String(20)),
    Column("version", Integer, nullable=False, server_default="1"),
    Column("updated_at", DateTime, nullable=False, server_default=func.now()),
    UniqueConstraint(
        "environment",
        "account_ref",
        name="uq_paper_accounts_environment_account_ref",
    ),
)

paper_account_closes = Table(
    "paper_account_closes", metadata,
    Column("id", Integer, primary_key=True),
    Column("account_id", Integer, ForeignKey("paper_accounts.id", ondelete="CASCADE"), nullable=False),
    Column("session", String(20), nullable=False),
    Column("nav", Float, nullable=False),
    Column("account_version", Integer, nullable=False),
    Column("closed_at", DateTime, nullable=False),
    Column("recorded_at", DateTime, nullable=False),
    Column("source_snapshot_id", Integer, ForeignKey("dataset_snapshots.id")),
    Column("input_hash", String(64), nullable=False),
    Column("baseline_kind", String(30), nullable=False),
    UniqueConstraint("account_id", "session", "baseline_kind", name="uq_paper_account_closes_account_session"),
)

paper_account_actions = Table(
    "paper_account_actions", metadata,
    Column("id", Integer, primary_key=True),
    Column("account_id", Integer, ForeignKey("paper_accounts.id", ondelete="CASCADE"), nullable=False),
    Column("action_key", String(200), nullable=False),
    Column("phase", String(20), nullable=False),
    Column("revision_hash", String(64), nullable=False),
    Column("session", String(20), nullable=False),
    Column("payload_json", JSON, nullable=False),
    Column("recorded_at", DateTime, nullable=False),
    UniqueConstraint("account_id", "action_key", "phase", name="uq_paper_account_action_phase"),
)

validation_runs = Table(
    "validation_runs", metadata,
    Column("id", Integer, primary_key=True),
    Column("strategy_version", String(40), ForeignKey("strategy_versions.version"), nullable=False),
    Column("runtime_hash", String(64), nullable=False),
    Column("environment", String(20), nullable=False),
    Column("execution_model", String(50), nullable=False),
    Column("account_ref", String(80), nullable=False),
    Column("started_at", DateTime, nullable=False),
    Column("ended_at", DateTime),
    Column("status", String(30), nullable=False),
    Column("restart_reason", String),
    Column("observation_mode", String(30)),
)
Index("uq_validation_runs_active", validation_runs.c.strategy_version,
      validation_runs.c.environment, validation_runs.c.execution_model,
      validation_runs.c.account_ref, unique=True,
      sqlite_where=validation_runs.c.status == "active",
      postgresql_where=validation_runs.c.status == "active")

paper_cash_movements = Table(
    "paper_cash_movements",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("movement_key", String(100), nullable=False, unique=True),
    Column(
        "account_id",
        Integer,
        ForeignKey("paper_accounts.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("order_intent_id", Integer, ForeignKey("order_intents.id")),
    Column("amount", Float, nullable=False),
    Column("trade_date", String(20), nullable=False),
    Column("settlement_date", String(20), nullable=False),
    Column("status", String(20), nullable=False, server_default="PENDING"),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("settled_at", DateTime),
    Index("ix_paper_cash_movements_account_settlement", "account_id", "settlement_date"),
)

order_intents = Table(
    "order_intents",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("client_order_id", String(100), nullable=False),
    Column("environment", String(20), nullable=False),
    Column(
        "strategy_version",
        String(40),
        ForeignKey("strategy_versions.version"),
        nullable=False,
    ),
    Column("signal_decision_id", Integer, ForeignKey("signal_decisions.id")),
    Column("paper_cycle_id", Integer, ForeignKey("paper_cycles.id")),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("approved_at", DateTime),
    Column("approved_by", String(100)),
    Column("status", String(20), nullable=False),
    Column("ticker", String(20), nullable=False),
    Column("side", String(8), nullable=False),
    Column("quantity", Float, nullable=False),
    Column("limit_price", Float, nullable=False),
    Column("order_type", String(20), nullable=False, server_default="LMT"),
    Column("execution_session", String(20)),
    Column("filled_quantity", Float, nullable=False, server_default="0"),
    Column("arrival_bid", Float),
    Column("arrival_ask", Float),
    Column("arrival_mid", Float),
    Column("adv_fraction", Float),
    Column("broker_order_id", String(100)),
    Column("submitted_at", DateTime),
    Column("metadata_json", JSON),
    Column("account_id", Integer, ForeignKey("paper_accounts.id")),
    Column("liquidation_batch_id", Integer, ForeignKey("risk_liquidation_batches.id")),
    Column("approved_received_at", DateTime),
    Column("created_received_at", DateTime, server_default=func.now()),
    Column("version", Integer, nullable=False, server_default="1"),
    UniqueConstraint("environment", "client_order_id"),
)

execution_fills = Table(
    "execution_fills",
    metadata,
    Column("recorded_at", DateTime, server_default=func.now()),
    Column("id", Integer, primary_key=True),
    Column("order_intent_id", Integer, ForeignKey("order_intents.id", ondelete="CASCADE"), nullable=False),
    Column("environment", String(20), nullable=False),
    Column("filled_at", DateTime, nullable=False),
    Column("quantity", Float, nullable=False),
    Column("price", Float, nullable=False),
    Column("commission", Float, nullable=False, server_default="0"),
    Column("implementation_shortfall_bps", Float),
    Column("broker_execution_id", String(100), nullable=False),
    Column("settlement_date", String(20)),
    UniqueConstraint("environment", "broker_execution_id"),
)

reconciliations = Table(
    "reconciliations",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("environment", String(20), nullable=False),
    Column("account_ref", String(80), nullable=False),
    Column("paper_cycle_id", Integer, ForeignKey("paper_cycles.id")),
    Column("status", String(20), nullable=False),
    Column("nav", Float),
    Column("difference_value", Float),
    Column("details_json", JSON, nullable=False),
    Column("liquidation_batch_id", Integer, ForeignKey("risk_liquidation_batches.id")),
)

risk_incidents = Table(
    "risk_incidents",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("resolved_at", DateTime),
    Column(
        "strategy_version",
        String(40),
        ForeignKey("strategy_versions.version"),
        nullable=False,
    ),
    Column("environment", String(20), nullable=False, server_default="PAPER"),
    Column("account_ref", String(80)),
    Column("paper_cycle_id", Integer, ForeignKey("paper_cycles.id")),
    Column("reconciliation_id", Integer, ForeignKey("reconciliations.id")),
    Column("order_intent_id", Integer, ForeignKey("order_intents.id")),
    Column("code", String(60), nullable=False),
    Column("severity", String(20), nullable=False),
    Column("status", String(20), nullable=False, server_default="open"),
    Column("trigger_value", Float),
    Column("details_json", JSON, nullable=False),
    Column("resolution_note", String),
    Column("recovery_authorized_by", String(100)),
    Column("recovery_authorized_at", DateTime),
    Column("notification_status", String(20), nullable=False, server_default="PENDING"),
    Column("notification_request_id", String(100)),
    Column("notification_attempts", Integer, nullable=False, server_default="0"),
    Column("notification_last_error", String),
    Column("notification_next_attempt_at", DateTime),
    Column("notification_claimed_until", DateTime),
    Column("notification_claim_token", String(64)),
    Column("incident_key", String(64), unique=True),
)


payment_evidence = Table(
    "payment_evidence", metadata,
    Column("id", Integer, primary_key=True),
    Column("event_key", String(100), nullable=False),
    Column("entitlement_hash", String(64), nullable=False),
    Column("payment_date", String(20)),
    Column("status", String(20), nullable=False),
    Column("evidence_json", JSON, nullable=False),
    Column("record_hash", String(64), nullable=False, unique=True),
    Column("recorded_by", String(100), nullable=False),
    Column("recorded_at", DateTime, nullable=False, server_default=func.now()),
    Column("supersedes_evidence_id", Integer, ForeignKey("payment_evidence.id")),
)

research_policies = Table(
    "research_policies", metadata,
    Column("policy_version", String(80), primary_key=True),
    Column("research_family", String(100), nullable=False, index=True),
    Column("policy_hash", String(64), nullable=False, unique=True),
    Column("policy_json", JSON, nullable=False),
    Column("status", String(20), nullable=False, server_default="draft"),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("approved_by", String(100)),
    Column("approved_at", DateTime),
)

risk_liquidation_batches = Table(
    "risk_liquidation_batches", metadata,
    Column("id", Integer, primary_key=True),
    Column("account_id", Integer, ForeignKey("paper_accounts.id"), nullable=False),
    # The incident can itself reference an order or reconciliation in this
    # batch. Name the deferred DDL edge so metadata can sort that real cycle.
    Column("risk_incident_id", Integer, ForeignKey("risk_incidents.id", use_alter=True,
           name="fk_risk_liquidation_batches_risk_incident_id_risk_incidents")),
    Column("strategy_version", String(40), ForeignKey("strategy_versions.version"), nullable=False),
    Column("runtime_hash", String(64), nullable=False),
    Column("execution_session", String(20), nullable=False),
    Column("approval_deadline", DateTime, nullable=False),
    Column("status", String(32), nullable=False),
    Column("version", Integer, nullable=False, server_default="1"),
    Column("generation", Integer, nullable=False, server_default="1"),
    Column("supersedes_batch_id", Integer, ForeignKey("risk_liquidation_batches.id")),
    Column("account_before_json", JSON, nullable=False),
    Column("execution_payload_json", JSON),
    Column("created_at", DateTime, nullable=False),
    Column("recorded_at", DateTime, nullable=False, server_default=func.now()),
    Column("terminal_reason", String),
    Index("uq_risk_liquidation_active_account", "account_id", unique=True,
          sqlite_where=text("status IN ('DRAFTED','APPROVED','PARTIAL')"),
          postgresql_where=text("status IN ('DRAFTED','APPROVED','PARTIAL')")),
)

execution_batch_events = Table(
    "execution_batch_events", metadata,
    Column("id", Integer, primary_key=True),
    Column("account_id", Integer, ForeignKey("paper_accounts.id"), nullable=False),
    Column("paper_cycle_id", Integer, ForeignKey("paper_cycles.id")),
    Column("liquidation_batch_id", Integer, ForeignKey("risk_liquidation_batches.id")),
    Column("operation", String(40), nullable=False),
    Column("from_status", String(32)),
    Column("to_status", String(32)),
    Column("event_at", DateTime, nullable=False),
    Column("received_at", DateTime, nullable=False, server_default=func.now()),
    Column("actor", String(100)),
    Column("reason", String),
    Column("idempotency_key", String(200), nullable=False, unique=True),
)

# Read-only snapshots imported from an external brokerage.  This is deliberately
# separate from backtest portfolio state and the mock-broker order tables.
brokerage_mirror_snapshots = Table(
    "brokerage_mirror_snapshots",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("provider", String(40), nullable=False),
    Column("account_ref", String(40), nullable=False),
    Column("account_type", String(40), nullable=False),
    Column("captured_at", DateTime, nullable=False),
    Column("position_count", Integer, nullable=False),
    Index(
        "ix_brokerage_mirror_snapshots_provider_account_ref_captured_at",
        "provider",
        "account_ref",
        "captured_at",
    ),
)

brokerage_mirror_positions = Table(
    "brokerage_mirror_positions",
    metadata,
    Column("id", Integer, primary_key=True),
    Column(
        "snapshot_id",
        Integer,
        ForeignKey("brokerage_mirror_snapshots.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("symbol", String(20), nullable=False),
    Column("quantity", Float, nullable=False),
    Column("average_buy_price", Float),
    Column("shares_available_for_sells", Float, nullable=False),
    Column("position_type", String(20), nullable=False),
    UniqueConstraint(
        "snapshot_id", "symbol", name="uq_brokerage_mirror_positions_snapshot_symbol"
    ),
    Index("ix_brokerage_mirror_positions_snapshot_id", "snapshot_id"),
)


__all__ = [
    "metadata",
    "experiment_runs",
    "portfolio_daily",
    "portfolio_weights",
    "orders",
    "signals",
    "market_data",
    "raw_market_data",
    "security_master",
    "corporate_actions",
    "data_revisions",
    "data_ingestion_attempts",
    "dataset_snapshots",
    "economic_evidence",
    "dataset_snapshot_bars",
    "dataset_snapshot_actions",
    "data_quality_decisions",
    "universe_versions",
    "strategy_versions",
    "admission_runs",
    "parameter_trials",
    "signal_decisions",
    "paper_cycles",
    "paper_accounts",
    "paper_account_closes",
    "paper_account_actions",
    "validation_runs",
    "paper_cash_movements",
    "order_intents",
    "execution_fills",
    "reconciliations",
    "risk_incidents",
    "payment_evidence",
    "research_policies",
    "risk_liquidation_batches",
    "execution_batch_events",
    "brokerage_mirror_snapshots",
    "brokerage_mirror_positions",
]
