"""Read the same verified economic inputs for core and factor research."""
from __future__ import annotations

from typing import Sequence

import pandas as pd
from sqlalchemy import select

from config.settings import Config
from data.economic_view import load_economic_view
from data.models import DATA_QUALITY_MODEL_VERSION, DataQualityStatus
from data.quality import assert_config_matches_contract, config_from_input_contract
from data.usage import EXPLORATORY_ROLE, LEGACY_ROLE, evidence_role
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.schema import dataset_snapshots


def load_research_frames(
    repository: TrustedMarketDataRepository,
    snapshot_id: int,
    *,
    require_actionable: bool,
    required_tickers: Sequence[str] | None = None,
) -> dict[str, pd.DataFrame]:
    """Validate snapshot identities before interpreting bars or corporate actions."""
    with repository.engine.connect() as connection:
        row = connection.execute(select(dataset_snapshots).where(
            dataset_snapshots.c.id == snapshot_id)).mappings().one_or_none()
    if row is None:
        raise ValueError(f"Dataset snapshot {snapshot_id} does not exist.")
    role = evidence_role((row, {"quality_status": row["status"]}))
    if role == EXPLORATORY_ROLE:
        raise ValueError("Exploratory universe data cannot enter formal admission.")

    quality = row["quality_json"] or {}
    status = DataQualityStatus(row["status"])
    if status == DataQualityStatus.BLOCKED:
        raise ValueError("A blocked dataset snapshot cannot enter model admission.")
    if require_actionable:
        if quality.get("quality_model_version") != DATA_QUALITY_MODEL_VERSION:
            raise ValueError("Admission requires a newly audited current-quality snapshot.")
        if quality.get("stale_sessions") != 0:
            raise ValueError("Admission requires a zero-staleness dataset snapshot.")
        if status == DataQualityStatus.WARNING:
            raise ValueError("WARNING snapshots are diagnostic only.")
    if quality.get("status") != status.value:
        raise ValueError("Snapshot status does not match the quality assessment.")
    if not row["content_hash"] or quality.get("content_hash") != row["content_hash"]:
        raise ValueError("Snapshot quality metadata does not match its stored content hash.")
    if status == DataQualityStatus.TRUSTED_WITH_EXCEPTIONS and (
        not row["decision_set_hash"] or quality.get("decision_set_hash") != row["decision_set_hash"]
    ):
        raise ValueError("TRUSTED_WITH_EXCEPTIONS requires a matching decision_set_hash.")

    contract = repository.snapshot_contract(snapshot_id)
    if quality.get("input_contract_hash") != row["input_contract_hash"]:
        raise ValueError("Snapshot input contract differs from the quality assessment.")
    bound = contract is not None and contract["version"] == "snapshot_input_contract_v2"
    if require_actionable and (not bound or role == LEGACY_ROLE):
        raise ValueError("Formal admission requires a bound economic input contract.")
    if bound and row["economic_evidence_json"] is None:
        raise ValueError("A v2 snapshot requires its original economic view binding.")
    if not bound and (row["economic_evidence_json"] is not None or quality.get("economic_evidence_hash")):
        raise ValueError("Economic evidence lacks the corresponding v2 input contract.")

    db_url = str(repository.engine.url)
    if contract is None:
        # Explicit diagnostics can still inspect an unbound publication. Its
        # LEGACY_UNBOUND_REASSESSMENT metadata prevents promotion to admission.
        config = Config(db_url=db_url)
    else:
        config = config_from_input_contract(contract, db_url=db_url)
        assert_config_matches_contract(config, contract)
    view = load_economic_view(repository, snapshot_id, require_actionable=require_actionable)
    if bound and quality.get("economic_evidence_hash") != view.evidence_hash:
        raise ValueError("Snapshot economic binding differs from the quality assessment.")
    frames = view.adjusted_frames(config)
    if not frames:
        raise ValueError("Immutable snapshot contains no primary market bars.")
    required = set(required_tickers or ())
    if bound:
        required.update(contract["required_tickers"])
    missing = sorted(ticker for ticker in required if ticker not in frames or frames[ticker].empty)
    if missing:
        raise ValueError("Admission snapshot is missing required universe data: " + ", ".join(missing))
    for frame in frames.values():
        frame.attrs["quality_status"] = status.value
        frame.attrs["evidence_role"] = role if bound else LEGACY_ROLE
    return frames
