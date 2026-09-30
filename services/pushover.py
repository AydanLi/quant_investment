from __future__ import annotations

import os
from uuid import uuid4

import requests


PUSHOVER_MESSAGES_URL = "https://api.pushover.net/1/messages.json"


def send_pushover(
    message: str,
    title: str = "quant_investment",
    *,
    timeout_seconds: float = 10.0,
) -> str:
    """Send one Pushover alert and return its request identifier."""
    message = message.strip()
    if not message:
        raise ValueError("Pushover message cannot be empty.")

    token = os.getenv("PUSHOVER_APP_TOKEN")
    user = os.getenv("PUSHOVER_USER_KEY")
    if not token or not user:
        raise RuntimeError(
            "PUSHOVER_APP_TOKEN and PUSHOVER_USER_KEY must both be configured."
        )

    response = requests.post(
        PUSHOVER_MESSAGES_URL,
        data={"token": token, "user": user, "title": title, "message": message},
        timeout=timeout_seconds,
    )
    response.raise_for_status()
    payload = response.json()
    request_id = payload.get("request")
    if payload.get("status") != 1 or not isinstance(request_id, str):
        raise RuntimeError("Pushover did not confirm message acceptance.")
    return request_id


def flush_notifications(repository, *, notifier=send_pushover,
                        account_ref: str | None = None, strategy_version: str | None = None) -> dict[int, str]:
    """Deliver persisted incidents independently of strategy runtime approval."""
    outcomes = {}
    token = uuid4().hex
    for incident in repository.claim_notifications(claim_token=token, account_ref=account_ref,
                                                   strategy_version=strategy_version):
        title = f"Quant Research [{incident.severity}]"
        message = f"{incident.code} | account={incident.account_ref or '-'}"
        try:
            request_id = notifier(message, title)
        except Exception as exc:  # Delivery failure cannot remove financial evidence.
            repository.mark_notification_failed(incident.incident_id, str(exc), claim_token=token)
            outcomes[incident.incident_id] = "FAILED"
        else:
            repository.mark_notification_sent(incident.incident_id, request_id, claim_token=token)
            outcomes[incident.incident_id] = "SENT"
    return outcomes
