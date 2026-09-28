"""Approved research rules, separate from a particular dataset or trial run."""
from __future__ import annotations

from math import isfinite
from typing import Mapping

from research.runtime import OPERATIONAL_FIELDS, canonical_hash


def policy_definition(protocol: Mapping[str, object]) -> dict[str, object]:
    """Keep the complete economic hypothesis; exclude identities and connections."""
    config = protocol.get("base_config")
    if not isinstance(config, Mapping) or not config:
        raise ValueError("Research policy requires a complete base configuration.")
    thresholds = protocol.get("thresholds")
    if not isinstance(thresholds, Mapping) or not thresholds:
        raise ValueError("Research policy requires explicit admission thresholds.")
    validate_thresholds(thresholds)
    identity_fields = {"protocol_version", "code_commit", "code_identity", "dataset_snapshot_id",
                       "universe_version", "parent_runtime_hash", "policy_version", "policy_hash",
                       "research_family", "core_research_cutoff", "holdout_start", "base_config"}
    rules = {key: value for key, value in protocol.items() if key not in identity_fields}
    economic = {key: value for key, value in config.items()
                if key not in OPERATIONAL_FIELDS | {"strategy_version"}}
    risk_extension = "parent_runtime_hash" in protocol
    return {"schema_version": 1, "methodology": "risk_extension" if risk_extension else "core",
            "research_family": "core_momentum_risk_extension" if risk_extension else "core_momentum_rotation",
            "base_config": economic, "rules": rules}


def validate_thresholds(thresholds: Mapping[str, object]) -> None:
    for name, raw in thresholds.items():
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not isfinite(raw):
            raise ValueError(f"Admission threshold {name} must be a finite number.")
        if raw < 0:
            raise ValueError(f"Admission threshold {name} cannot be negative.")
        if any(token in name for token in ("rate", "probability", "reduction", "correlation", "overshoot", "drawdown_improvement")) and raw > 1:
            raise ValueError(f"Admission threshold {name} must be between zero and one.")


def validate_policy_binding(protocol: Mapping[str, object], policy: Mapping[str, object]) -> None:
    if policy.get("status") != "approved" or not str(policy.get("approved_by") or "").strip() or policy.get("approved_at") is None:
        raise ValueError("Research policy requires explicit prior human approval.")
    definition = policy_definition(protocol)
    expected = canonical_hash(policy["policy_json"])
    if (expected != policy.get("policy_hash") or canonical_hash(definition) != expected
            or protocol.get("policy_hash") != expected
            or protocol.get("policy_version") != policy.get("policy_version")
            or protocol.get("research_family") != policy.get("research_family")):
        raise ValueError("Protocol differs from the approved immutable research policy.")
