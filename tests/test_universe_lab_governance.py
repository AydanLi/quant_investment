from dataclasses import replace
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from config.settings import Config
from config.universe import EligibilityRules, UniversePolicy, UniverseVersion
from data.usage import is_exploratory, require_execution_scope
from research.runtime import config_payload
from storage.db import create_all, create_db_engine
from storage.repositories.execution import ExecutionRepository
from storage.repositories.governance import GovernanceRepository
from storage.schema import universe_versions


@pytest.fixture
def governance():
    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    yield GovernanceRepository(engine=engine)
    engine.dispose()


def test_purpose_checks_cover_top_level_and_nested_sources():
    for metadata in ({"evidence_role": "EXPLORATORY_UNVERIFIED"},
                     {"primary": {"QQQ": {"use_scope": "research_only", "evidence_role": "EXPLORATORY_UNVERIFIED"}}},
                     {"security_metadata": {"status": "USER_DECLARED_UNVERIFIED"}}):
        assert is_exploratory(metadata)
        with pytest.raises(ValueError, match="research-only"):
            require_execution_scope(metadata)
        snapshot = {"source_metadata_json": metadata, "status": "TRUSTED", "quality_json": {}}
        assert not GovernanceRepository._snapshot_is_actionable(snapshot)
        with pytest.raises(ValueError, match="research-only"):
            ExecutionRepository._assert_paper_snapshot_scope(snapshot)


def test_restated_history_is_not_reclassified_as_exploratory():
    metadata = {"research_restatement": {"role": "RESTATED_RESEARCH", "use_scope": "research_only"}}
    assert not is_exploratory(metadata)
    with pytest.raises(ValueError, match="research-only"):
        require_execution_scope(metadata)


def test_new_member_requires_independent_classification_before_approval(governance):
    version = UniversePolicy(["SPY", "NEWETF", "BIL"]).propose_next_version(
        version="UV-LAB", as_of=datetime.now(timezone.utc))
    governance.create_universe_draft(version, origin={"kind": "ETF_LAB"})
    declaration = {"NEWETF": {"leveraged_or_inverse": False, "issuer_url": "https://issuer.example/fund",
                  "status": "USER_DECLARED_UNVERIFIED"}}
    with pytest.raises(ValueError, match="classification|Classification"):
        governance.approve_universe_version("UV-LAB", approved_by="reviewer", classification_evidence=declaration)
    evidence = {"NEWETF": {"ticker": "NEWETF", "exchange": "NYSE ARCA", "issuer_url": "https://issuer.example/fund",
        "instrument_type": "ETF",
        "document_sha256": "a" * 64, "leveraged_or_inverse": False, "reviewed_by": "reviewer",
        "reviewed_at": datetime.now(timezone.utc).isoformat(), "status": "VERIFIED"}}
    governance.approve_universe_version("UV-LAB", approved_by="reviewer", classification_evidence=evidence)
    config = governance.config_for_universe("UV-LAB")
    assert config.universe == ["SPY", "NEWETF", "BIL"]
    assert config.universe_effective_date == version.effective_date
    with governance.engine.connect() as conn:
        row = conn.execute(select(universe_versions)).mappings().one()
    assert row["classification_evidence_json"]["NEWETF"]["document_sha256"] == "a" * 64


def test_new_lab_draft_cannot_backdate_or_silently_reuse_other_members(governance):
    old = UniverseVersion("UV-PAST", "2024-01-01", ("SPY", "BIL"), EligibilityRules())
    with pytest.raises(ValueError, match="quarter|future"):
        governance.create_universe_draft(old, origin={"kind": "ETF_LAB"})
    version = UniversePolicy(["QQQ", "BIL"]).propose_next_version(
        version="UV-NEW", as_of=datetime.now(timezone.utc))
    governance.create_universe_draft(version, origin={"kind": "ETF_LAB"})
    governance.approve_universe_version("UV-NEW", approved_by="reviewer")
    config = governance.config_for_universe("UV-NEW")
    with governance.engine.connect() as conn:
        with pytest.raises(ValueError, match="members"):
            governance._require_protocol_universe(conn, "UV-NEW", {
                "base_config": config_payload(replace(config, universe=["SPY", "BIL"]))})
        governance._require_protocol_universe(conn, "UV-NEW", {"base_config": config_payload(config)})


def test_formal_loader_reregistration_preserves_lab_provenance(governance):
    version = UniversePolicy(["QQQ", "BIL"]).propose_next_version(
        version="UV-LAB-LOAD", as_of=datetime.now(timezone.utc))
    governance.create_universe_draft(version, origin={"kind": "ETF_LAB", "draft_id": 1})
    governance.approve_universe_version(version.version, approved_by="reviewer")
    # The existing trusted loader refreshes the same economic version without
    # providing the editor provenance. Omission must not erase or conflict.
    governance.save_universe_version(version)
    with governance.engine.connect() as conn:
        row = conn.execute(select(universe_versions)).mappings().one()
    assert row["origin_json"] == {"kind": "ETF_LAB", "draft_id": 1}
    assert row["status"] == "approved"
    with pytest.raises(ValueError, match="immutable"):
        governance.create_universe_draft(version, origin={"kind": "ETF_LAB", "draft_id": 2})


def test_concurrent_approval_does_not_overwrite_the_first_reviewer(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'approval.db').as_posix()}")
    create_all(engine)
    repository = GovernanceRepository(engine=engine)
    version = UniversePolicy(["SPY", "BIL"]).propose_next_version(
        version="UV-RACE", as_of=datetime.now(timezone.utc))
    repository.create_universe_draft(version, origin={"kind": "ETF_LAB"})
    barrier = Barrier(2)
    original = repository._classification_evidence
    def synchronize(members, evidence):
        result = original(members, evidence)
        barrier.wait(timeout=10)
        return result
    monkeypatch.setattr(repository, "_classification_evidence", synchronize)
    def approve(reviewer):
        try:
            repository.approve_universe_version(version.version, approved_by=reviewer)
            return reviewer
        except ValueError as exc:
            assert "concurrently" in str(exc)
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [item for item in pool.map(approve, ["first", "second"]) if item]
    assert len(winners) == 1
    with engine.connect() as conn:
        assert conn.scalar(select(universe_versions.c.approved_by)) == winners[0]
    engine.dispose()


def test_protocol_cli_resolves_approved_members_and_does_not_overwrite_old_protocol(tmp_path, monkeypatch):
    import json
    import sys
    from scripts import create_research_protocol
    from research.runtime import capture_code_identity
    database = tmp_path / "protocol.db"
    output = tmp_path / "protocol.json"
    engine = create_db_engine(f"sqlite:///{database.as_posix()}")
    create_all(engine)
    repository = GovernanceRepository(engine=engine)
    version = UniversePolicy(["QQQ", "BIL"]).propose_next_version(
        version="UV-PROTOCOL", as_of=datetime.now(timezone.utc))
    repository.create_universe_draft(version, origin={"kind": "ETF_LAB"})
    repository.approve_universe_version(version.version, approved_by="reviewer")
    argv = ["create_research_protocol", "--version", "lab-protocol", "--code-commit",
        capture_code_identity()["code_commit"], "--dataset-snapshot-id", "1", "--universe-version",
        version.version, "--database", str(database), "--output", str(output)]
    monkeypatch.setattr(sys, "argv", argv)
    create_research_protocol.main()
    original = output.read_bytes()
    payload = json.loads(original)
    assert payload["base_config"]["universe"] == ["QQQ", "BIL"]
    assert payload["base_config"]["universe_effective_date"] == version.effective_date
    assert payload["policy_version"] is None  # Template only; no policy was silently approved.
    argv[argv.index("--version") + 1] = "another-protocol"
    with pytest.raises(FileExistsError):
        create_research_protocol.main()
    assert output.read_bytes() == original
    engine.dispose()
