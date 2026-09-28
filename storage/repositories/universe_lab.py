"""Editable candidate workspaces and immutable, purpose-bound comparisons."""
from __future__ import annotations

from dataclasses import fields, replace
from datetime import datetime, timezone
import json
from math import isclose, isfinite
import re
from uuid import uuid4

import pandas as pd
from sqlalchemy import select, update

from config.settings import Config
from config.universe import EligibilityRules, UniversePolicy
from data.calendar import NyseCalendar
from data.usage import EXPLORATORY_PURPOSE, EXPLORATORY_ROLE, is_exploratory
from research.runtime import canonical_hash, config_payload
from storage.repositories.base import BaseRepository
from storage.repositories.experiments import _summary_json
from storage.schema import dataset_snapshots, simulation_universe_drafts, universe_comparisons


def _json(value):
    return json.loads(json.dumps(_summary_json(value), allow_nan=False))


def _members(tickers, config):
    if isinstance(tickers, str):
        raise ValueError("Universe members must be a list of ticker symbols.")
    members = sorted(set(str(ticker).strip().upper() for ticker in tickers))
    if (not members or any(not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,19}", item) for item in members)
            or config.cash_asset not in members
            or config.synthetic_cash_asset in members or config.fear_gauge in members):
        raise ValueError("Candidate universe requires valid ETF tickers and its cash ETF; auxiliary series cannot be members.")
    return members


def _expected_scenario_config(comparison, scenario):
    """Reconstruct the permitted comparison changes at the commit boundary."""
    baseline = comparison["draft_snapshot_json"]["baseline_config"]
    if set(baseline) != {field.name for field in fields(Config)}:
        raise ValueError("Comparison requires a complete immutable baseline configuration.")
    settings = comparison["settings_json"]
    if any(not settings.get(key) for key in ("trade_start", "trade_end", "warmup_start")):
        raise ValueError("Comparison requires an immutable scoring and warmup window.")
    config = replace(Config(**baseline), universe=list(scenario["tickers"]),
        universe_version=f"SIM-{comparison['id']}", strategy_version="UNFROZEN",
        historical_universe_integrity=False, operating_mode="PERSONAL_RESEARCH",
        broker_connectivity_enabled=False, live_order_submission_enabled=False,
        start_date=settings["trade_start"], end_date=settings["trade_end"],
        warmup_start_date=settings["warmup_start"])
    config.validate_risk_constraints()
    return config


def _require_account_value(value, expected, label):
    try:
        actual = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must identify the recorded account equity.") from exc
    if not isfinite(actual) or not isclose(actual, expected, rel_tol=1e-10, abs_tol=1e-8):
        raise ValueError(f"{label} differs from the locked account capital or NAV.")


def _validate_complete_result(comparison, scenario, payload):
    expected = _expected_scenario_config(comparison, scenario)
    actual = payload["config"]
    actual = actual if isinstance(actual, Config) else Config(**dict(actual))
    actual_config, expected_config = config_payload(actual), config_payload(expected)
    # Persistence routing is not an economic parameter. Every other field,
    # including scenario order and exact SIM identity, belongs to this plan.
    differences = [key for key in expected_config
                   if key != "db_url" and actual_config[key] != expected_config[key]]
    if differences:
        raise ValueError("Scenario configuration differs from its immutable plan: " + ", ".join(differences))

    portfolio = payload.get("portfolio")
    sessions = NyseCalendar().sessions(expected.start_date, expected.end_date)
    if (not isinstance(portfolio, pd.DataFrame) or portfolio.empty or sessions.empty
            or not portfolio.index.equals(sessions)):
        raise ValueError("Scenario NAV must cover the complete, ordered NYSE scoring window.")
    if "equity" not in portfolio:
        raise ValueError("Scenario NAV requires an equity column.")
    equity = pd.to_numeric(portfolio["equity"], errors="coerce")
    if equity.isna().any() or not all(isfinite(value) and value > 0 for value in equity):
        raise ValueError("Scenario NAV equity must be finite and positive on every scoring session.")
    # First close NAV may already include costs; only an explicit beginning
    # account value is compared with initial capital, never the first NAV row.
    if "initial_nav" in portfolio.attrs:
        _require_account_value(portfolio.attrs["initial_nav"], expected.initial_capital, "Initial NAV")
    summary = payload.get("summary")
    if not isinstance(summary, pd.Series):
        raise ValueError("Scenario summary must contain the reported account equity.")
    if "Start Equity" in summary:
        _require_account_value(summary["Start Equity"], expected.initial_capital, "Start equity")
    if "End Equity" in summary:
        _require_account_value(summary["End Equity"], float(equity.iloc[-1]), "End equity")


class UniverseLabRepository(BaseRepository):
    def save_draft(self, name, baseline_config, candidate_tickers, declarations, *,
                   draft_id=None, expected_revision=None):
        if not str(name).strip() or len(str(name).strip()) > 200:
            raise ValueError("A draft name of 1–200 characters is required.")
        config = baseline_config if isinstance(baseline_config, Config) else Config(**dict(baseline_config))
        config.validate_risk_constraints()
        config = replace(config, db_url=Config().db_url)
        values = dict(name=str(name).strip(), baseline_config_json=config_payload(config),
            candidate_tickers_json=_members(candidate_tickers, config), declarations_json=_json(declarations),
            updated_at=datetime.now(timezone.utc), promoted_version=None)
        with self.engine.begin() as conn:
            if draft_id is None:
                draft_id = conn.execute(simulation_universe_drafts.insert().values(**values)).inserted_primary_key[0]
            else:
                if expected_revision is None:
                    raise ValueError("Editing a draft requires its expected revision.")
                result = conn.execute(update(simulation_universe_drafts).where(
                    simulation_universe_drafts.c.id == draft_id,
                    simulation_universe_drafts.c.revision == expected_revision).values(
                        **values, revision=expected_revision + 1))
                if result.rowcount != 1:
                    raise ValueError("Draft revision changed; reload before saving.")
            return self._draft(conn, draft_id)

    @staticmethod
    def _draft(conn, draft_id):
        row = conn.execute(select(simulation_universe_drafts).where(
            simulation_universe_drafts.c.id == draft_id)).mappings().one_or_none()
        if row is None:
            raise ValueError("Unknown simulation draft.")
        return dict(row)

    def get_draft(self, draft_id):
        with self.engine.connect() as conn:
            return self._draft(conn, draft_id)

    def list_drafts(self):
        with self.engine.connect() as conn:
            return [dict(row) for row in conn.execute(select(simulation_universe_drafts).order_by(
                simulation_universe_drafts.c.updated_at.desc(), simulation_universe_drafts.c.id.desc())).mappings()]

    def create_comparison(self, draft_id, revision, *, settings, scenarios, identity):
        if not scenarios or len({item["scenario_id"] for item in scenarios}) != len(scenarios):
            raise ValueError("A comparison requires uniquely identified scenarios.")
        with self.engine.begin() as conn:
            draft = self._draft(conn, draft_id)
            if draft["revision"] != revision:
                raise ValueError("Draft revision changed; prepare again.")
            snapshot = dict(name=draft["name"], baseline_config=draft["baseline_config_json"],
                candidate_tickers=draft["candidate_tickers_json"], declarations=draft["declarations_json"])
            plan = [{**item, "status": "PENDING", "run_id": None, "diagnostics": {}, "error": None}
                    for item in scenarios]
            values = dict(draft_id=draft_id, draft_revision=revision, draft_snapshot_json=snapshot,
                settings_json=_json(settings), identity_json=_json(identity), scenarios_json=_json(plan),
                input_hash=canonical_hash(dict(draft=snapshot, settings=settings, scenarios=scenarios, identity=identity)))
            batch_id = conn.execute(universe_comparisons.insert().values(**values)).inserted_primary_key[0]
            return self._comparison(conn, batch_id)

    @staticmethod
    def _comparison(conn, comparison_id):
        row = conn.execute(select(universe_comparisons).where(
            universe_comparisons.c.id == comparison_id)).mappings().one_or_none()
        if row is None:
            raise ValueError("Unknown universe comparison.")
        return dict(row)

    def get_comparison(self, comparison_id):
        with self.engine.connect() as conn:
            return self._comparison(conn, comparison_id)

    def list_comparisons(self, draft_id):
        with self.engine.connect() as conn:
            return [dict(row) for row in conn.execute(select(universe_comparisons).where(
                universe_comparisons.c.draft_id == draft_id).order_by(universe_comparisons.c.id.desc())).mappings()]

    def claim_comparison(self, comparison_id):
        token = uuid4().hex
        with self.engine.begin() as conn:
            result = conn.execute(update(universe_comparisons).where(
                universe_comparisons.c.id == comparison_id, universe_comparisons.c.status == "PENDING")
                .values(status="RUNNING", execution_token=token, started_at=datetime.now(timezone.utc),
                        version=universe_comparisons.c.version + 1))
            if result.rowcount != 1:
                raise ValueError("Only an unclaimed PENDING comparison can be started; prepare a new attempt.")
        return token

    def _running(self, conn, comparison_id, token):
        row = self._comparison(conn, comparison_id)
        if row["status"] != "RUNNING" or not token or row["execution_token"] != token:
            raise ValueError("Comparison is not RUNNING with this execution token.")
        return row

    @staticmethod
    def _update(conn, row, **values):
        result = conn.execute(update(universe_comparisons).where(
            universe_comparisons.c.id == row["id"], universe_comparisons.c.version == row["version"],
            universe_comparisons.c.status == "RUNNING", universe_comparisons.c.execution_token == row["execution_token"])
            .values(**values, version=row["version"] + 1))
        if result.rowcount != 1:
            raise ValueError("Comparison changed concurrently; transaction rolled back.")

    def attach_dataset(self, comparison_id, token, snapshot_id, metadata):
        with self.engine.begin() as conn:
            row = self._running(conn, comparison_id, token)
            snapshot = conn.execute(select(dataset_snapshots).where(
                dataset_snapshots.c.id == snapshot_id)).mappings().one_or_none()
            if snapshot is None or not is_exploratory(snapshot):
                raise ValueError("Comparison requires an explicitly exploratory dataset snapshot.")
            if row["dataset_snapshot_id"] is not None:
                raise ValueError("Comparison dataset is immutable once attached.")
            if (metadata.get("use_scope") != "research_only"
                    or metadata.get("evidence_role") != EXPLORATORY_ROLE):
                raise ValueError("Comparison metadata requires an explicit exploratory research-only scope.")
            if not snapshot["content_hash"] or metadata.get("snapshot_hash") != snapshot["content_hash"]:
                raise ValueError("Comparison snapshot hash differs from its persisted dataset.")
            bound_metadata = {**metadata, "snapshot_hash": snapshot["content_hash"]}
            self._update(conn, row, dataset_snapshot_id=snapshot_id, metadata_json=_json(bound_metadata))

    def finish_scenario(self, comparison_id, token, scenario_id, *, status,
                        run_payload=None, diagnostics=None, error=None):
        if status not in {"COMPLETE", "BLOCKED", "FAILED", "INTERRUPTED"}:
            raise ValueError("A scenario must have an explicit terminal status.")
        from storage.store import ResearchStore
        with self.engine.begin() as conn:
            row = self._running(conn, comparison_id, token)
            scenarios = row["scenarios_json"]
            target = next((item for item in scenarios if item["scenario_id"] == scenario_id), None)
            if target is None or target["status"] not in {"PENDING", "RUNNING"}:
                raise ValueError("Unknown or already completed scenario.")
            if status == "COMPLETE":
                if not run_payload or row["dataset_snapshot_id"] is None:
                    raise ValueError("Complete scenario requires a complete experiment and dataset.")
                payload = dict(run_payload)
                _validate_complete_result(row, target, payload)
                payload.update(status="exploratory_only", purpose=EXPLORATORY_PURPOSE,
                    dataset_snapshot_id=row["dataset_snapshot_id"], strategy_version="UNFROZEN", admissible=False,
                    latest_signal={}, connection=conn)
                target["run_id"] = ResearchStore(engine=self.engine).save_full_run(**payload)
            elif run_payload is not None:
                raise ValueError("A failed scenario cannot publish a complete experiment.")
            target.update(status=status, diagnostics=_json(diagnostics or {}), error=str(error) if error else None)
            self._update(conn, row, scenarios_json=scenarios)

    def finish_comparison(self, comparison_id, token, *, error=None):
        with self.engine.begin() as conn:
            row = self._running(conn, comparison_id, token)
            scenarios = row["scenarios_json"]
            for item in scenarios:
                if item["status"] in {"PENDING", "RUNNING"}:
                    item.update(status="INTERRUPTED", error=str(error or "Execution ended before this scenario completed."))
            statuses = {item["status"] for item in scenarios}
            status = ("COMPLETE" if statuses == {"COMPLETE"} and not error else
                      "PARTIAL" if "COMPLETE" in statuses else
                      "BLOCKED" if statuses == {"BLOCKED"} else "FAILED")
            self._update(conn, row, scenarios_json=scenarios, status=status, error=str(error) if error else None,
                         completed_at=datetime.now(timezone.utc))
            return self._comparison(conn, comparison_id)

    def promote_draft(self, draft_id, revision, *, new_version):
        from storage.repositories.governance import GovernanceRepository
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}", new_version) or new_version.startswith("SIM-"):
            raise ValueError("Formal universe requires a distinct version identifier of at most 40 characters.")
        with self.engine.begin() as conn:
            draft = self._draft(conn, draft_id)
            if draft["revision"] != revision:
                raise ValueError("Draft revision changed; reload before promotion.")
            if draft["promoted_version"]:
                if draft["promoted_version"] != new_version:
                    raise ValueError("This revision already has a formal draft; edit a new revision first.")
                return new_version
            version = UniversePolicy(draft["candidate_tickers_json"], EligibilityRules()).propose_next_version(
                version=new_version, as_of=datetime.now(timezone.utc))
            comparison_ids = list(conn.scalars(select(universe_comparisons.c.id).where(
                universe_comparisons.c.draft_id == draft_id, universe_comparisons.c.draft_revision == revision)
                .order_by(universe_comparisons.c.id)))
            GovernanceRepository(engine=self.engine).create_universe_draft(version, connection=conn,
                origin={"kind": "ETF_LAB", "draft_id": draft_id, "draft_revision": revision,
                        "comparison_ids": comparison_ids, "declarations": draft["declarations_json"],
                        "baseline_config": draft["baseline_config_json"]})
            result = conn.execute(update(simulation_universe_drafts).where(
                simulation_universe_drafts.c.id == draft_id, simulation_universe_drafts.c.revision == revision,
                simulation_universe_drafts.c.promoted_version.is_(None)).values(promoted_version=new_version))
            if result.rowcount != 1:
                raise ValueError("Draft changed concurrently; promotion rolled back.")
            return new_version
