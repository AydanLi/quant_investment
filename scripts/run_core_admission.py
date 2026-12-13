from __future__ import annotations

import argparse
from dataclasses import replace
from inspect import signature
import json
from pathlib import Path
import sys
from typing import Callable, Mapping, Sequence

import numpy as np
import pandas as pd
from sqlalchemy import select

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from data.usage import EXPLORATORY_ROLE, ORIGINAL_ROLE, RESTATED_ROLE
from research.admission_service import (build_nested_admission_payload, _compound_outer,
    _elapsed_outer_years, _replacement_hurdle_metrics)
from research.core_evaluator import CoreStrategyEvaluator, METRIC_POLICY, dataset_evidence_role
from research.nested_walk_forward import (
    NestedExpandingAdmissionRunner,
    fixed_current_baseline_candidate,
    historical_admission_gates,
)
from research.protocol import ResearchProtocol, build_protocol
from research.runtime import build_runtime_manifest
from research.snapshot import load_research_frames
from storage.db import create_db_engine
from storage.repositories.governance import GovernanceRepository
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.schema import admission_runs, parameter_trials


METHODOLOGY = "nested_expanding_v3"


def _database_url(database: str) -> str:
    return database if "://" in database else f"sqlite:///{Path(database).as_posix()}"


def _jsonable(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not np.isfinite(value):
        return None
    return value


def load_protocol(path: Path) -> ResearchProtocol:
    payload = json.loads(path.read_text(encoding="utf-8"))
    stored_hash = str(payload.pop("content_hash", ""))
    protocol = ResearchProtocol.from_dict(payload)
    expected = json.loads(json.dumps(protocol.to_dict(), sort_keys=True))
    if payload != expected or stored_hash != protocol.content_hash:
        raise ValueError("Protocol content or hash does not match the fixed 135-candidate protocol.")
    return protocol


def load_immutable_snapshot(
    database: str,
    snapshot_id: int,
    *, required_tickers: Sequence[str] | None = None,
) -> dict[str, pd.DataFrame]:
    engine = create_db_engine(_database_url(database))
    return load_research_frames(
        TrustedMarketDataRepository(engine=engine), snapshot_id, require_actionable=True,
        required_tickers=required_tickers,
    )


def _governance_call(repository: object, method: str, **kwargs: object) -> object:
    function = getattr(repository, method, None)
    if function is None:
        raise RuntimeError(
            f"GovernanceRepository.{method} is required by core admission."
        )
    return function(**kwargs)


def _start_admission(
    repository: object,
    *,
    strategy_version: str,
    protocol_hash: str,
) -> int:
    function = getattr(repository, "start_admission", None)
    if function is None:
        raise RuntimeError(
            "GovernanceRepository.start_admission is required by core admission."
        )
    parameters = signature(function).parameters
    kwargs: dict[str, object] = {
        "strategy_version": strategy_version,
        "methodology": METHODOLOGY,
    }
    if "protocol_hash" in parameters:
        kwargs["protocol_hash"] = protocol_hash
    if "results" in parameters:
        kwargs["results"] = {
            "protocol_hash": protocol_hash,
            "selection_uses_future_holdout": False,
        }
    return int(function(**kwargs))


def _finish_admission(
    repository: object,
    *,
    admission_run_id: int,
    status: str,
    results: Mapping[str, object],
    error_message: str | None = None,
) -> None:
    function = getattr(repository, "finish_admission", None)
    if function is None:
        raise RuntimeError(
            "GovernanceRepository.finish_admission is required by core admission."
        )
    kwargs: dict[str, object] = {
        "admission_run_id": admission_run_id,
        "status": status,
        "results": results,
    }
    if "error_message" in signature(function).parameters:
        kwargs["error_message"] = error_message
    function(**kwargs)


def _latest_admission(repository: object, strategy_version: str):
    engine = getattr(repository, "engine", None)
    if engine is None:
        return None
    with engine.connect() as connection:
        return connection.execute(
            select(admission_runs)
            .where(
                admission_runs.c.strategy_version == strategy_version,
                admission_runs.c.methodology == METHODOLOGY,
            )
            .order_by(admission_runs.c.id.desc())
            .limit(1)
        ).mappings().one_or_none()


def _trial_cache(
    repository: object,
    admission_run_id: int,
) -> dict[tuple[str, str, str], dict[str, object]]:
    engine = getattr(repository, "engine", None)
    if engine is None:
        return {}
    with engine.connect() as connection:
        rows = connection.execute(
            select(parameter_trials).where(
                parameter_trials.c.admission_run_id == admission_run_id,
                parameter_trials.c.stage != "final_selection_summary",
            )
        ).mappings().all()
    cache: dict[tuple[str, str, str], dict[str, object]] = {}
    for row in rows:
        folds = list(row["folds_json"] or [])
        if len(folds) != 1 or not isinstance(folds[0], Mapping):
            raise ValueError("Persisted admission trial has malformed fold data.")
        saved = dict(folds[0])
        cache[(str(row["stage"]), str(row["fold_key"]), str(row["label"]))] = {
            "protocol_hash": saved.get("protocol_hash"),
            "status": str(saved.get("status", row["status"])),
            "metrics": saved.get("metrics"),
            **({"error": saved["error"]} if "error" in saved else {}),
        }
    return cache


def execute_core_admission(
    *,
    protocol: ResearchProtocol,
    strategy_version: str,
    data: Mapping[str, pd.DataFrame],
    repository: object,
    evaluator: Callable | None = None,
) -> dict[str, object]:
    if not strategy_version.strip():
        raise ValueError("strategy_version is required.")
    protocol.validate_runtime()
    role = dataset_evidence_role(data)
    if role == EXPLORATORY_ROLE:
        raise ValueError("Exploratory universe data cannot enter formal admission.")
    if role not in {ORIGINAL_ROLE, RESTATED_ROLE}:
        raise ValueError(f"{role} data cannot enter formal admission.")
    _governance_call(
        repository,
        "create_strategy_version",
        version=strategy_version,
        universe_version=protocol.universe_version,
        dataset_snapshot_id=protocol.dataset_snapshot_id,
        code_commit=protocol.code_commit,
        protocol=protocol.to_dict(),
    )
    existing = _latest_admission(repository, strategy_version)
    if existing is not None and str(existing["status"]).lower() in {
        "admitted",
        "rejected",
        "failed",
    }:
        stored = dict(existing["results_json"] or {})
        if stored.get("protocol_hash") != protocol.content_hash:
            raise ValueError("Terminal AdmissionRun protocol hash does not match the strategy.")
        status = str(existing["status"]).upper()
        if status == "ADMITTED":
            gates = dict(stored.get("gates") or {})
            comparison = dict(stored.get("replacement_comparison") or {})
            if not all(
                gates.get(name) is True
                for name in ("replacement_sharpe", "replacement_drawdown")
            ) or comparison.get("baseline_label") != fixed_current_baseline_candidate(
                protocol
            ).label:
                raise ValueError(
                    "Terminal AdmissionRun lacks mandatory fixed-baseline evidence."
                )
        return {
            "admission_run_id": int(existing["id"]),
            "strategy_version": strategy_version,
            "status": status,
            "final_selected_label": stored.get("final_selected_label"),
            "gates": stored.get("gates", {}),
            "reused_terminal_run": True,
            "strategy_approval": "SEPARATE_MANUAL_STEP",
            "code_identity": dict(protocol.code_identity),
        }

    admission_run_id = _start_admission(
        repository,
        strategy_version=strategy_version,
        protocol_hash=protocol.content_hash,
    )

    def persist_trial(trial: Mapping[str, object]) -> None:
        _governance_call(
            repository,
            "save_admission_trial",
            admission_run_id=admission_run_id,
            stage=str(trial["stage"]),
            fold_key=str(trial["fold_key"]),
            label=str(trial["label"]),
            parameters=trial["parameters"],
            folds=[
                {
                    "cost_bps": trial["cost_bps"],
                    "protocol_hash": protocol.content_hash,
                    "status": trial["status"],
                    "metrics": trial["metrics"],
                    **({"error": trial["error"]} if "error" in trial else {}),
                }
            ],
            status=str(trial["status"]),
            score=float(trial["score"]),
        )

    runner = NestedExpandingAdmissionRunner(
        protocol,
        evaluator or CoreStrategyEvaluator(protocol.make_base_config()),
        trial_callback=persist_trial,
        trial_cache=_trial_cache(repository, admission_run_id),
    )
    finished = False
    try:
        raw_result = runner.run(data)
        replacement = _replacement_hurdle_metrics(raw_result, protocol)
        result = {**raw_result, "replacement_comparison": replacement}
        selected_candidate = next(candidate for candidate in protocol.candidates
                                  if candidate.label == result["final_selected_label"])
        from research.protocol import apply_candidate
        frozen_config = replace(apply_candidate(protocol.make_base_config(), selected_candidate),
                                strategy_version=strategy_version,
                                universe_version=protocol.universe_version)
        observed = [frame.index.max() for frame in data.values() if not frame.empty]
        cutoff = max(observed) if observed else max(
            item["fold"]["validation_end"] for item in result["outer_folds"]
        )
        manifest = build_runtime_manifest(
            frozen_config, code_identity=protocol.code_identity,
            research_cutoff=str(pd.Timestamp(cutoff).date()),
            dataset_snapshot_id=protocol.dataset_snapshot_id,
            protocol_hash=protocol.content_hash, selected_label=selected_candidate.label,
        )
        result.update(runtime_manifest=manifest.to_dict(), runtime_hash=manifest.runtime_hash,
                      data_evidence_role=role,
                      metric_policy=METRIC_POLICY,
                      evidence_role="research_selector",
                      deployment_policy="fixed_parameters_until_manually_approved_new_version",
                      final_candidate_independent_oos=False)
        payload, final_trials, admitted = build_nested_admission_payload(
            result=result, protocol=protocol)
        gates = payload["gates"]
        for trial in final_trials:
            _governance_call(
                repository,
                "save_admission_trial",
                admission_run_id=admission_run_id,
                stage="final_selection_summary",
                fold_key="aggregate",
                label=str(trial["label"]),
                parameters=trial["parameters"],
                folds=trial["folds"],
                status=str(trial["status"]),
                score=float(trial["score"]),
            )
        _finish_admission(
            repository,
            admission_run_id=admission_run_id,
            status="ADMITTED" if admitted else "REJECTED",
            results=_jsonable(payload),
        )
        finished = True
        return {
            "admission_run_id": admission_run_id,
            "strategy_version": strategy_version,
            "status": "ADMITTED" if admitted else "REJECTED",
            "final_selected_label": result["final_selected_label"],
            "gates": gates,
            "strategy_approval": "SEPARATE_MANUAL_STEP",
            "code_identity": dict(protocol.code_identity),
        }
    except Exception as exc:
        if not finished:
            error = f"{type(exc).__name__}: {exc}"
            _finish_admission(
                repository,
                admission_run_id=admission_run_id,
                status="FAILED",
                results={
                    "protocol_hash": protocol.content_hash,
                    "selection_uses_future_holdout": False,
                    "error": error,
                },
                error_message=error,
            )
        raise


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the fixed 135-candidate core admission on an immutable snapshot."
    )
    parser.add_argument("--protocol", type=Path, required=True)
    parser.add_argument("--strategy-version", required=True)
    parser.add_argument("--database", default="quant_research.db")
    args = parser.parse_args()

    protocol = load_protocol(args.protocol)
    config = protocol.make_base_config()
    data = load_immutable_snapshot(args.database, protocol.dataset_snapshot_id,
        required_tickers=list(set(config.universe + [config.benchmark, config.fear_gauge])))
    engine = create_db_engine(_database_url(args.database))
    result = execute_core_admission(
        protocol=protocol,
        strategy_version=args.strategy_version,
        data=data,
        repository=GovernanceRepository(engine=engine),
    )
    print(json.dumps(_jsonable(result), indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
