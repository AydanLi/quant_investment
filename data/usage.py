"""Purpose checks shared by research admission, signals and execution.

Metadata is persisted both per security and inside snapshot source-role maps.
Explore every mapping, so moving an annotation to a different wrapper cannot
silently promote exploratory data into formal evidence.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping

EXPLORATORY_PURPOSE = "EXPLORATORY_UNIVERSE"
EXPLORATORY_ROLE = "EXPLORATORY_UNVERIFIED"
LEGACY_ROLE = "LEGACY_UNBOUND_REASSESSMENT"
WARNING_ROLE = "DIAGNOSTIC_WARNING"
RESTATED_ROLE = "RESTATED_RESEARCH"
ORIGINAL_ROLE = "IMMUTABLE_PROVIDER_HISTORY"


def _annotations(value: object) -> Iterator[Mapping]:
    if isinstance(value, Mapping):
        yield value
        for item in value.values():
            yield from _annotations(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _annotations(item)


def evidence_role(value: object) -> str:
    """Preserve the most restrictive use across all sources, frames and periods."""
    roles = set()
    for item in _annotations(value):
        role = item.get("evidence_role")
        purpose = item.get("purpose")
        if (role == EXPLORATORY_ROLE or purpose == EXPLORATORY_PURPOSE
                or item.get("status") == "USER_DECLARED_UNVERIFIED"):
            return EXPLORATORY_ROLE
        if purpose == LEGACY_ROLE or role == LEGACY_ROLE:
            roles.add(LEGACY_ROLE)
        if item.get("quality_status") == "WARNING" or role == WARNING_ROLE:
            roles.add(WARNING_ROLE)
        if (item.get("use_scope") == "research_only" or item.get("role") == RESTATED_ROLE
                or purpose == RESTATED_ROLE or role == RESTATED_ROLE
                or item.get("evidence_mode") == RESTATED_ROLE):
            roles.add(RESTATED_ROLE)
    return next((role for role in (LEGACY_ROLE, WARNING_ROLE, RESTATED_ROLE) if role in roles),
                ORIGINAL_ROLE)


def is_exploratory(value: object) -> bool:
    return evidence_role(value) == EXPLORATORY_ROLE


def is_research_only(value: object) -> bool:
    return evidence_role(value) != ORIGINAL_ROLE


def require_execution_scope(metadata: object) -> None:
    role = evidence_role(metadata)
    if role != ORIGINAL_ROLE:
        raise ValueError(f"{role} data is research-only and cannot enter execution.")
