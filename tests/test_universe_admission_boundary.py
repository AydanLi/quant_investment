from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from config.settings import Config
from data.calendar import NyseCalendar
from research.core_evaluator import CoreStrategyEvaluator, dataset_evidence_role, evaluate_config_path
from research.protocol import core_candidate_grid
from scripts import run_core_admission as cli


REJECTION = "Exploratory universe data cannot enter formal admission."


def marked_frame(metadata):
    frame = pd.DataFrame({"Close": [100.]}, index=pd.to_datetime(["2024-01-02"]))
    frame.attrs = metadata
    return frame


@pytest.mark.parametrize("metadata", [
    {"evidence_role": "EXPLORATORY_UNVERIFIED"},
    {"security_metadata": {"purpose": "EXPLORATORY_UNIVERSE"}},
    {"security_metadata": {"classification_declaration": {"status": "USER_DECLARED_UNVERIFIED"}}},
])
def test_exploratory_role_is_detected_in_every_supported_metadata_wrapper(metadata):
    restated = marked_frame({"security_metadata": {
        "research_restatement": {"role": "RESTATED_RESEARCH", "use_scope": "research_only"}}})
    # A preceding legitimate restatement cannot hide a later exploratory member.
    assert dataset_evidence_role({"SPY": restated, "NEW": marked_frame(metadata)}) == "EXPLORATORY_UNVERIFIED"


@pytest.mark.parametrize("location", ["training", "validation"])
def test_cli_and_shared_evaluator_reject_the_same_scope_before_economics_or_storage(location):
    frame = marked_frame({"security_metadata": {"evidence_role": "EXPLORATORY_UNVERIFIED"}})
    training = {"SPY": frame} if location == "training" else {}
    validation = {"SPY": frame} if location == "validation" else {}
    protocol = SimpleNamespace(validate_runtime=lambda: None)
    with pytest.raises(ValueError) as cli_error:
        cli.execute_core_admission(protocol=protocol, strategy_version="NEVER_CREATED",
                                   data={"SPY": frame}, repository=object())
    with pytest.raises(ValueError) as shared_error:
        evaluate_config_path(Config(), training, validation)
    with pytest.raises(ValueError) as callable_error:
        CoreStrategyEvaluator(Config())(core_candidate_grid()[0], training, validation, 7.)
    assert str(cli_error.value) == str(shared_error.value) == str(callable_error.value) == REJECTION


def test_formal_snapshot_loader_uses_the_same_scope_rejection(monkeypatch):
    from storage.db import create_all, create_db_engine
    from storage.schema import dataset_snapshots

    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    try:
        with engine.begin() as connection:
            snapshot_id = connection.execute(dataset_snapshots.insert().values(
                as_of="2024-01-03T22:00:00Z", primary_source="fixture", content_hash="x" * 64,
                status="TRUSTED", quality_json={}, source_metadata_json={"primary": {
                    "SPY": {"evidence_role": "EXPLORATORY_UNVERIFIED"}}})).inserted_primary_key[0]
        monkeypatch.setattr(cli, "create_db_engine", lambda *args, **kwargs: engine)
        with pytest.raises(ValueError) as error:
            cli.load_immutable_snapshot("unused-in-memory", snapshot_id)
        assert str(error.value) == REJECTION
    finally:
        engine.dispose()


def test_legitimate_restatement_remains_computable_and_keeps_its_role():
    dates = NyseCalendar().sessions("2022-01-03", "2024-01-03")
    data = {}
    for ticker, level, drift in (("SPY", 100., .0003), ("BIL", 100., .00001), ("^VIX", 15., 0.)):
        price = level * np.exp(np.arange(len(dates)) * drift)
        frame = pd.DataFrame({"Open": price, "High": price, "Low": price,
                              "Close": price, "Volume": 1e6}, index=dates)
        frame.attrs["corporate_actions"] = ()
        data[ticker] = frame
    data["SPY"].attrs["security_metadata"] = {"research_restatement": {
        "role": "RESTATED_RESEARCH", "use_scope": "research_only"}}
    assert dataset_evidence_role(data) == "RESTATED_RESEARCH"
    result = evaluate_config_path(Config(universe=["SPY", "BIL"]),
        {ticker: frame.loc[:"2023-12-29"] for ticker, frame in data.items()},
        {ticker: frame.loc["2024-01-02":] for ticker, frame in data.items()})
    assert len(result["portfolio"]) == 2
    assert result["portfolio"].attrs["evidence_role"] == "RESTATED_RESEARCH"
