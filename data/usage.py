"""Purpose checks shared by research admission, signals and execution.

Metadata is persisted both per security and inside snapshot source-role maps.
Explore every mapping, so moving an annotation to a different wrapper cannot
silently promote exploratory data into formal evidence.
"""
from __future__ import annotations

from collections.abc import Mapping

EXPLORATORY_PURPOSE = "EXPLORATORY_UNIVERSE"
EXPLORATORY_ROLE = "EXPLORATORY_UNVERIFIED"


def is_exploratory(value: object) -> bool:
    if isinstance(value, Mapping):
        if (value.get("evidence_role") == EXPLORATORY_ROLE
                or value.get("purpose") == EXPLORATORY_PURPOSE
                or value.get("status") == "USER_DECLARED_UNVERIFIED"):
            return True
        return any(is_exploratory(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(is_exploratory(item) for item in value)
    return False


def is_research_only(value: object) -> bool:
    if is_exploratory(value):
        return True
    if isinstance(value, Mapping):
        if (value.get("use_scope") == "research_only"
                or value.get("role") == "RESTATED_RESEARCH"
                or value.get("purpose") in {"LEGACY_UNBOUND_REASSESSMENT", "RESTATED_RESEARCH"}
                or value.get("evidence_mode") == "RESTATED_RESEARCH"):
            return True
        return any(is_research_only(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(is_research_only(item) for item in value)
    return False


def require_execution_scope(metadata: object) -> None:
    if is_research_only(metadata):
        raise ValueError("EXPLORATORY_UNVERIFIED / RESTATED_RESEARCH data is research-only and cannot enter execution.")
