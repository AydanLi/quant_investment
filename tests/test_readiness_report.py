"""Readiness reporting must inspect evidence without manufacturing it."""
import sqlite3
from scripts.check_readiness import build_readiness_report


def test_empty_legacy_database_remains_blocked_and_unchanged(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE legacy_marker (value TEXT)")
        connection.execute("INSERT INTO legacy_marker VALUES ('keep')")
    before = path.read_bytes()
    report = build_readiness_report(path)
    assert report["ready_for_live"] is False
    assert "SCHEMA_MIGRATION_REQUIRED" in report["blockers"]
    assert "BROKER_EVIDENCE_REQUIRED" in report["blockers"]
    assert path.read_bytes() == before
    assert set(report["stages"]) == {"historical_research", "formal_admission", "paper_execution"}
    for stage in report["stages"].values():
        assert stage["ready"] is False and stage["blockers"]


def test_raw_and_additional_economic_blocks_are_distinct():
    from scripts.check_readiness import quality_breakdown
    assert quality_breakdown({"raw_block_count": 12, "explained_block_count": 4}, 10) == {
        "raw_blocking_issues": 12, "economically_explained": 4,
        "additional_economic_blocks": 2, "before_adjudication": 10,
    }
    assert quality_breakdown(None, 3)["raw_blocking_issues"] == 3
    assert quality_breakdown(None, 3)["additional_economic_blocks"] is None


def test_readiness_separates_research_only_evidence_from_execution():
    from scripts.check_readiness import stage_readiness
    snapshot = {"statistics_state": "VERIFIED", "status": "TRUSTED", "unresolved": 0,
                "contract_version": "snapshot_input_contract_v2",
                "research_only": True, "evidence_role": "RESTATED_RESEARCH"}
    facts = {"snapshots": [snapshot]}
    result = stage_readiness(facts, [])
    assert result["historical_research"]["ready"] and result["formal_admission"]["ready"]
    assert result["paper_execution"]["blockers"] == ["EXECUTION_SCOPE_REQUIRED"]
    snapshot["evidence_role"] = "LEGACY_UNBOUND_REASSESSMENT"
    assert not stage_readiness(facts, [])["formal_admission"]["ready"]
    snapshot.update(status="WARNING", evidence_role="IMMUTABLE_PROVIDER_HISTORY", research_only=False)
    result = stage_readiness(facts, ["ACTIONABLE_REQUALIFIED_SNAPSHOT_REQUIRED"])
    assert result["historical_research"]["ready"]
    assert not result["formal_admission"]["ready"] and not result["paper_execution"]["ready"]
