"""Notification delivery remains independent of trading runtime approval."""
from types import SimpleNamespace

import pytest

from execution.models import IncidentNotification


@pytest.mark.parametrize("fail", [False, True])
def test_independent_notification_delivery_is_scoped_and_records_sender_result(fail):
    from services.pushover import flush_notifications
    calls = []
    incident = IncidentNotification(7, "DAILY_LOSS_HALTED", "HIGH", "retired", "paper-a", {}, 0)

    def claim(**kwargs):
        assert kwargs["account_ref"] == "paper-a"
        assert kwargs["strategy_version"] == "retired"
        assert kwargs["claim_token"]
        return (incident,)

    repository = SimpleNamespace(
        claim_notifications=claim,
        mark_notification_sent=lambda *args, **kwargs: calls.append(("SENT", args, kwargs)),
        mark_notification_failed=lambda *args, **kwargs: calls.append(("FAILED", args, kwargs)),
    )

    def sender(message, title):
        assert "DAILY_LOSS_HALTED" in message
        if fail:
            raise RuntimeError("offline fixture")
        return "fixture-request"

    result = flush_notifications(repository, notifier=sender, account_ref="paper-a", strategy_version="retired")
    status = "FAILED" if fail else "SENT"
    assert result == {7: status}
    assert calls[0][0] == status
    assert calls[0][2]["claim_token"]


def test_notification_cli_does_not_load_a_frozen_runtime(monkeypatch, capsys):
    import scripts.paper_cycle as cli
    import sys
    repo = object()

    def forbidden_manifest(*args, **kwargs):
        pytest.fail("Existing incident delivery must not need frozen trading approval")

    def deliver(repository, **kwargs):
        assert repository is repo
        assert kwargs["account_ref"] == "paper-a"
        assert kwargs["strategy_version"] == "retired"
        return {7: "SENT"}

    monkeypatch.setattr(sys, "argv", ["paper_cycle", "--strategy-version", "retired",
                                      "--account-ref", "paper-a", "retry-notifications"])
    monkeypatch.setattr(cli, "create_db_engine", lambda *_: object())
    monkeypatch.setattr(cli, "GovernanceRepository", forbidden_manifest)
    monkeypatch.setattr(cli, "ExecutionRepository", lambda **kwargs: repo, raising=False)
    monkeypatch.setattr(cli, "flush_notifications", deliver, raising=False)
    cli.main()
    assert '"SENT"' in capsys.readouterr().out
