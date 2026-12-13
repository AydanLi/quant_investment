from __future__ import annotations

from dataclasses import asdict, replace
from contextlib import nullcontext
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import json
from typing import Mapping, Sequence

from sqlalchemy import and_, or_, case, func, select
from uuid import uuid4

from data.calendar import NEW_YORK, NyseCalendar
from data.models import DATA_QUALITY_MODEL_VERSION
from execution.models import (
    AccountSnapshot,
    BrokerEnvironment,
    BrokerPosition,
    ExecutionFill,
    IncidentNotification,
    OrderIntent,
    OrderState,
    PendingSettlement,
    Quote,
    ReconciliationResult,
    Side,
    account_baseline_payload,
)
from storage.repositories.base import BaseRepository
from execution.validation import finite_number, validate_account, validate_fill
from config.settings import Config
from risk.controls import evaluate_account_risk, risk_state_projection
from execution.accounting import (CorporateActionState, apply_corporate_actions, apply_fill,
                                  apply_security_cash_substitution, portfolio_nav)
from storage.schema import (
    execution_fills,
    dataset_snapshots,
    dataset_snapshot_bars,
    order_intents,
    paper_accounts,
    paper_account_closes,
    paper_account_actions,
    paper_cycles,
    paper_cash_movements,
    reconciliations,
    risk_incidents,
    risk_liquidation_batches,
    execution_batch_events,
    strategy_versions,
    validation_runs,
)


TERMINAL_ORDER_STATES = {
    OrderState.FILLED.value,
    OrderState.CANCELED.value,
    OrderState.REJECTED.value,
    OrderState.MISSED.value,
}


def _utc_naive(value: datetime | None = None) -> datetime:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        raise ValueError("Execution timestamp must include a UTC offset.")
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class ExecutionRepository(BaseRepository):
    """SQLite-backed execution journal and local cash-account ledger."""

    def __init__(self, *args: object, environment: str = "PAPER", **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.environment = environment.upper()
        if self.environment not in {"RESEARCH", "PAPER", "LIVE"}:
            raise ValueError("Unknown execution environment.")

    @staticmethod
    def _intent_from_row(row: Mapping[str, object]) -> OrderIntent:
        metadata = dict(row.get("metadata_json") or {})
        captured = metadata.get("arrival_captured_at") or row.get("created_at")
        captured_at = _aware_utc(captured if isinstance(captured, datetime) else datetime.fromisoformat(str(captured)))
        return OrderIntent(
            client_order_id=str(row["client_order_id"]),
            environment=BrokerEnvironment(str(row["environment"])),
            strategy_version=str(row["strategy_version"]),
            signal_session=str(metadata.get("signal_session") or ""),
            ticker=str(row["ticker"]),
            side=Side(str(row["side"])),
            quantity=float(row["quantity"]),
            limit_price=float(row["limit_price"]),
            arrival_quote=Quote(
                str(row["ticker"]),
                float(row.get("arrival_bid") or row["limit_price"]),
                float(row.get("arrival_ask") or row["limit_price"]),
                captured_at,
            ),
            adv_fraction=float(row.get("adv_fraction") or 0.0),
            estimated_impact_bps=float(metadata.get("estimated_impact_bps") or 0.0),
            signal_decision_id=(
                int(row["signal_decision_id"])
                if row.get("signal_decision_id") is not None
                else None
            ),
            paper_cycle_id=(
                int(row["paper_cycle_id"])
                if row.get("paper_cycle_id") is not None
                else None
            ),
            account_id=row.get("account_id"),
            liquidation_batch_id=row.get("liquidation_batch_id"),
            version=int(row.get("version") or 1),
            approved_received_at=(_aware_utc(row["approved_received_at"])
                if row.get("approved_received_at") is not None else None),
            order_type=str(row.get("order_type") or "LMT"),
            execution_session=(
                str(row["execution_session"])
                if row.get("execution_session") is not None
                else None
            ),
            filled_quantity=float(row.get("filled_quantity") or 0.0),
            state=OrderState(str(row["status"])),
            created_at=(
                _aware_utc(row["created_at"])
                if isinstance(row.get("created_at"), datetime)
                else None
            ),
            approved_at=(
                _aware_utc(row["approved_at"])
                if isinstance(row.get("approved_at"), datetime)
                else None
            ),
            approved_by=(str(row["approved_by"]) if row.get("approved_by") else None),
            broker_order_id=(
                str(row["broker_order_id"]) if row.get("broker_order_id") else None
            ),
            submitted_at=(
                _aware_utc(row["submitted_at"])
                if isinstance(row.get("submitted_at"), datetime)
                else None
            ),
            notes=list(metadata.get("notes") or ()),
            account_before=(
                dict(metadata["account_before"])
                if isinstance(metadata.get("account_before"), Mapping)
                else None
            ),
        )

    def save_intent(self, intent: OrderIntent, *, connection=None) -> int:
        if intent.environment.value != self.environment:
            raise ValueError("Execution repository environment mismatch.")
        finite_number(intent.quantity, "Order quantity", positive=True)
        finite_number(intent.limit_price, "Order price", positive=True)
        finite_number(intent.arrival_quote.bid, "Arrival bid", positive=True)
        finite_number(intent.arrival_quote.ask, "Arrival ask", positive=True)
        row = {
            "client_order_id": intent.client_order_id,
            "environment": intent.environment.value,
            "strategy_version": intent.strategy_version,
            "signal_decision_id": intent.signal_decision_id,
            "paper_cycle_id": intent.paper_cycle_id,
            "account_id": intent.account_id,
            "liquidation_batch_id": intent.liquidation_batch_id,
            "created_at": _utc_naive(intent.created_at),
            "approved_at": _utc_naive(intent.approved_at) if intent.approved_at else None,
            "approved_by": intent.approved_by,
            "approved_received_at": None,
            "status": intent.state.value,
            "ticker": intent.ticker,
            "side": intent.side.value,
            "quantity": intent.quantity,
            "limit_price": intent.limit_price,
            "order_type": intent.order_type,
            "execution_session": intent.execution_session,
            "filled_quantity": intent.filled_quantity,
            "arrival_bid": intent.arrival_quote.bid,
            "arrival_ask": intent.arrival_quote.ask,
            "arrival_mid": intent.arrival_quote.mid,
            "adv_fraction": intent.adv_fraction,
            "broker_order_id": intent.broker_order_id,
            "submitted_at": _utc_naive(intent.submitted_at) if intent.submitted_at else None,
            "metadata_json": {
                "signal_session": intent.signal_session,
                "estimated_impact_bps": intent.estimated_impact_bps,
                "arrival_captured_at": intent.arrival_quote.captured_at.isoformat(),
                "notes": list(intent.notes),
                "account_before": (
                    dict(intent.account_before) if intent.account_before is not None else None
                ),
            },
        }
        with (nullcontext(connection) if connection is not None else self.engine.begin()) as conn:
            existing = conn.execute(
                select(order_intents).where(
                    order_intents.c.environment == self.environment,
                    order_intents.c.client_order_id == intent.client_order_id,
                )
            ).mappings().one_or_none()
            if existing is not None:
                immutable = (
                    "strategy_version",
                    "signal_decision_id",
                    "paper_cycle_id",
                    "account_id",
                    "liquidation_batch_id",
                    "ticker",
                    "side",
                    "quantity",
                    "order_type",
                    "execution_session",
                )
                if any(existing[name] != row[name] for name in immutable):
                    raise ValueError("Existing OrderIntent has different immutable fields.")
                return int(existing["id"])
            inserted = conn.execute(order_intents.insert().values(**row))
            return int(inserted.inserted_primary_key[0])

    @staticmethod
    def _update_account(conn, account, **values) -> None:
        """All account mutations use the same optimistic concurrency boundary."""
        result = conn.execute(paper_accounts.update().where(
            paper_accounts.c.id == account["id"], paper_accounts.c.version == account["version"]
        ).values(**values, version=int(account["version"]) + 1))
        if result.rowcount != 1:
            raise RuntimeError("Concurrent paper-account update detected.")

    def save_draft_batch(self, intents, *, account: AccountSnapshot, paper_cycle_id: int | None) -> None:
        validate_account(account)
        intents = tuple(intents)
        with self.engine.begin() as conn:
            row = conn.execute(select(paper_accounts).where(
                paper_accounts.c.environment == self.environment,
                paper_accounts.c.account_ref == account.account_ref,
            )).mappings().one()
            if int(row["version"]) != account.version:
                raise RuntimeError("Account changed while drafting orders.")
            if paper_cycle_id is not None:
                cycle = conn.execute(select(paper_cycles).where(paper_cycles.c.id == paper_cycle_id)).mappings().one()
                if cycle["account_ref"] != account.account_ref:
                    raise ValueError("Paper cycle belongs to another account or has unknown ownership.")
                # The pre-open valuation carries the execution clock even when
                # no order was necessary. The server clock may be years later.
                events = [_utc_naive(item.created_at) for item in intents] or [row["updated_at"]]
                draft_at = max(events)
                if min(events) < max(cycle["updated_at"], row["updated_at"]):
                    raise ValueError("Draft cannot precede cycle recording or its account valuation.")
                if draft_at >= cycle["approval_deadline"] or any(
                    _aware_utc(event).astimezone(NEW_YORK).date().isoformat() != cycle["execution_session"]
                    for event in events
                ):
                    raise ValueError("Draft must be on the execution session before the approval deadline.")
            for intent in intents:
                intent.account_id = int(row["id"])
                self.save_intent(intent, connection=conn)
            if paper_cycle_id is not None:
                exists = conn.execute(select(reconciliations.c.id).where(
                    reconciliations.c.account_ref == account.account_ref,
                    reconciliations.c.paper_cycle_id == paper_cycle_id,
                    reconciliations.c.status == "baseline",
                )).scalar_one_or_none()
                if exists is None:
                    conn.execute(reconciliations.insert().values(
                        environment=self.environment, account_ref=account.account_ref,
                        paper_cycle_id=paper_cycle_id, status="baseline", nav=account.nav,
                        difference_value=0.0, details_json={"account_before": self._account_payload(account)},
                    ))
                result = conn.execute(paper_cycles.update().where(
                    paper_cycles.c.id == paper_cycle_id,
                    paper_cycles.c.status.in_(["PENDING", "DRAFTED"]),
                    paper_cycles.c.updated_at == cycle["updated_at"],
                ).values(status="DRAFTED", updated_at=draft_at))
                if result.rowcount != 1:
                    raise ValueError("Paper cycle cannot accept a draft batch.")
            self._update_account(conn, row)

    @staticmethod
    def _batch_table(paper_cycle_id=None, liquidation_batch_id=None):
        if (paper_cycle_id is None) == (liquidation_batch_id is None):
            raise ValueError("Exactly one execution batch identity is required.")
        return ((paper_cycles, paper_cycle_id, order_intents.c.paper_cycle_id)
                if paper_cycle_id is not None else
                (risk_liquidation_batches, liquidation_batch_id, order_intents.c.liquidation_batch_id))

    def _batch_event(self, conn, *, account_id, operation, before, after, at,
                     actor=None, reason=None, paper_cycle_id=None, liquidation_batch_id=None):
        conn.execute(execution_batch_events.insert().values(
            account_id=account_id, paper_cycle_id=paper_cycle_id,
            liquidation_batch_id=liquidation_batch_id, operation=operation,
            from_status=before, to_status=after, event_at=_utc_naive(at),
            actor=actor, reason=reason, idempotency_key=uuid4().hex))

    def approve_batch(self, account_ref: str, *, approved_by: str, at: datetime,
                      deadline: datetime, paper_cycle_id=None, liquidation_batch_id=None) -> tuple[str, ...]:
        """Approve every leg or expire every unfilled leg in one transaction."""
        if not approved_by.strip():
            raise ValueError("An identifiable human approver is required.")
        event_at = _utc_naive(at)
        table, batch_id, order_column = self._batch_table(paper_cycle_id, liquidation_batch_id)
        expired = False
        with self.engine.begin() as conn:
            account = conn.execute(select(paper_accounts).where(
                paper_accounts.c.environment == self.environment,
                paper_accounts.c.account_ref == account_ref)).mappings().one()
            batch = conn.execute(select(table).where(table.c.id == batch_id)).mappings().one()
            if (liquidation_batch_id is not None and batch["account_id"] != account["id"]) or (paper_cycle_id is not None and batch["account_ref"] != account_ref):
                raise ValueError("Execution batch belongs to another account or has unknown ownership.")
            if _utc_naive(deadline) != batch["approval_deadline"]:
                raise ValueError("Approval deadline does not match the immutable execution batch.")
            if liquidation_batch_id is not None:
                reasons = set(account["halt_reasons_json"] or ()) | {str(account["risk_state"])}
                if reasons & {"RECONCILIATION_HALTED", "EXECUTION_HALTED"} or not self._high_water_basis_is_verified(conn, account):
                    raise ValueError("Liquidation approval requires verified account evidence without hard locks.")
            rows = conn.execute(select(order_intents).where(order_column == batch_id,
                order_intents.c.environment == self.environment)).mappings().all()
            if any(row["account_id"] != account["id"] for row in rows):
                raise ValueError("Execution batch belongs to another account or has unknown ownership.")
            if batch["status"] == "APPROVED" and all(row["status"] in {"APPROVED", "SUBMITTED", "PARTIAL", "FILLED"} for row in rows):
                return tuple(row["client_order_id"] for row in rows)
            if batch["status"] != "DRAFTED" or any(row["status"] != "DRAFT" for row in rows):
                raise ValueError("Only a complete DRAFT batch may receive approval.")
            # Monthly created_at is the database receipt time. Liquidation
            # batches store the simulated creation event in created_at.
            drafted_at = batch["updated_at"] if paper_cycle_id is not None else batch["created_at"]
            if event_at < drafted_at or any(event_at < row["created_at"] for row in rows):
                raise ValueError("Approval cannot precede the draft batch or any of its orders.")
            run = conn.execute(select(validation_runs).where(validation_runs.c.account_ref == account_ref,
                validation_runs.c.strategy_version == account["strategy_version"],
                validation_runs.c.status == "active")).mappings().one_or_none()
            received_at = datetime.now(timezone.utc)
            prospective = run is not None and run["observation_mode"] == "PROSPECTIVE"
            expired = event_at >= _utc_naive(deadline) or (prospective and received_at >= _aware_utc(deadline))
            target = "MISSED" if expired else "APPROVED"
            values = {"status": target, "version": order_intents.c.version + 1}
            if not expired:
                values.update(approved_at=event_at, approved_by=approved_by.strip(), approved_received_at=func.now())
            conn.execute(order_intents.update().where(order_column == batch_id,
                order_intents.c.status == "DRAFT").values(**values))
            batch_values = {"status": target}
            if paper_cycle_id is not None:
                batch_values["updated_at"] = event_at
            changed = conn.execute(table.update().where(table.c.id == batch_id,
                table.c.status == "DRAFTED").values(**batch_values))
            if changed.rowcount != 1:
                raise RuntimeError("Concurrent execution-batch approval detected.")
            if expired:
                conn.execute(risk_incidents.insert().values(environment=self.environment, account_ref=account_ref,
                    strategy_version=account["strategy_version"], code="PAPER_APPROVAL_MISSED", severity="HIGH",
                    paper_cycle_id=paper_cycle_id, incident_key=f"APPROVAL_EXPIRED|{table.name}|{batch_id}",
                    details_json={"deadline": deadline.isoformat(), "valuation_session": at.astimezone(NEW_YORK).date().isoformat()},
                    notification_status="PENDING", notification_attempts=0))
            self._batch_event(conn, account_id=account["id"], operation="EXPIRE" if expired else "APPROVE",
                before=batch["status"], after=target, at=at, actor=approved_by.strip(),
                reason="APPROVAL_DEADLINE" if expired else None,
                paper_cycle_id=paper_cycle_id, liquidation_batch_id=liquidation_batch_id)
            self._update_account(conn, account)
        if expired:
            raise ValueError("REPLAY_OPEN approval deadline has passed (configured default 09:25 ET).")
        return tuple(row["client_order_id"] for row in rows)

    def terminate_batch(self, account_ref: str, *, target: str, reason: str, at: datetime,
                        actor: str, paper_cycle_id=None, liquidation_batch_id=None,
                        connection=None) -> tuple[str, ...]:
        if target not in {"CANCELED", "MISSED", "HALTED"} or not reason.strip() or not actor.strip():
            raise ValueError("Batch termination requires a terminal state, actor and explanation.")
        table, batch_id, order_column = self._batch_table(paper_cycle_id, liquidation_batch_id)
        with (nullcontext(connection) if connection is not None else self.engine.begin()) as conn:
            account = conn.execute(select(paper_accounts).where(paper_accounts.c.environment == self.environment,
                paper_accounts.c.account_ref == account_ref)).mappings().one()
            batch = conn.execute(select(table).where(table.c.id == batch_id)).mappings().one()
            if (liquidation_batch_id is not None and batch["account_id"] != account["id"]) or (paper_cycle_id is not None and batch["account_ref"] != account_ref):
                raise ValueError("Execution batch belongs to another account or has unknown ownership.")
            rows = conn.execute(select(order_intents).where(order_column == batch_id)).mappings().all()
            if any(row["account_id"] != account["id"] for row in rows):
                raise ValueError("Execution batch belongs to another account or has unknown ownership.")
            if batch["status"] in {"COMPLETED", "CANCELED", "MISSED"}:
                return ()
            ids = tuple(row["client_order_id"] for row in rows if row["status"] not in TERMINAL_ORDER_STATES)
            conn.execute(order_intents.update().where(order_column == batch_id,
                order_intents.c.status.not_in(TERMINAL_ORDER_STATES)).values(
                    status="CANCELED" if target == "HALTED" else target, version=order_intents.c.version + 1))
            values = {"status": target}
            values["missed_reason" if paper_cycle_id is not None else "terminal_reason"] = reason.strip()
            changed = conn.execute(table.update().where(table.c.id == batch_id,
                table.c.status == batch["status"]).values(**values))
            if changed.rowcount != 1:
                raise RuntimeError("Concurrent execution-batch termination detected.")
            self._batch_event(conn, account_id=account["id"], operation="TERMINATE", before=batch["status"],
                after=target, at=at, actor=actor, reason=reason, paper_cycle_id=paper_cycle_id,
                liquidation_batch_id=liquidation_batch_id)
            self._update_account(conn, account)
            return ids

    def restrict_batch_to_sells(self, account_ref: str, *, paper_cycle_id: int, at: datetime, connection=None) -> None:
        """Cancel BUY remainders, including BIL, without changing approved SELL quantities."""
        with (nullcontext(connection) if connection is not None else self.engine.begin()) as conn:
            account = conn.execute(select(paper_accounts).where(paper_accounts.c.environment == self.environment,
                paper_accounts.c.account_ref == account_ref)).mappings().one()
            positions = self._decode_positions(account["positions_json"])
            rows = conn.execute(select(order_intents).where(order_intents.c.paper_cycle_id == paper_cycle_id,
                order_intents.c.status.not_in(TERMINAL_ORDER_STATES))).mappings().all()
            for row in rows:
                if row["account_id"] != account["id"]:
                    raise ValueError("Order ownership is unknown or differs from account.")
                if row["side"] == "SELL" and float(row["quantity"]) - float(row["filled_quantity"]) > positions.get(row["ticker"], {}).get("quantity", 0) + 1e-8:
                    raise ValueError("Risk-reduction SELL exceeds trusted holdings.")
            changed = conn.execute(order_intents.update().where(order_intents.c.paper_cycle_id == paper_cycle_id,
                order_intents.c.side == "BUY", order_intents.c.status.not_in(TERMINAL_ORDER_STATES)).values(
                    status="CANCELED", version=order_intents.c.version + 1))
            if not changed.rowcount:
                return
            self._batch_event(conn, account_id=account["id"], operation="SELL_ONLY", before="APPROVED",
                after="APPROVED", at=at, actor="risk_policy", reason="FINANCIAL_HALT_OR_DRIFT",
                paper_cycle_id=paper_cycle_id)
            self._update_account(conn, account)

    def list_liquidation_batches(self, account_ref: str) -> tuple[Mapping[str, object], ...]:
        with self.engine.connect() as conn:
            return tuple(conn.execute(select(risk_liquidation_batches).join(paper_accounts,
                risk_liquidation_batches.c.account_id == paper_accounts.c.id).where(
                paper_accounts.c.account_ref == account_ref, paper_accounts.c.environment == self.environment
            ).order_by(risk_liquidation_batches.c.id)).mappings())

    def freeze_liquidation_inputs(self, account_ref: str, *, batch_id: int, prices,
                                  source_snapshot_id: int, at: datetime) -> None:
        inputs, digest = self._replay_inputs("REPLAY_OPEN_LIQUIDATION", prices, source_snapshot_id)
        with self.engine.begin() as conn:
            account = conn.execute(select(paper_accounts).where(paper_accounts.c.environment == self.environment,
                paper_accounts.c.account_ref == account_ref)).mappings().one()
            batch = conn.execute(select(risk_liquidation_batches).where(
                risk_liquidation_batches.c.id == batch_id,
                risk_liquidation_batches.c.account_id == account["id"])).mappings().one()
            existing = dict(batch["execution_payload_json"] or {})
            if existing:
                if existing.get("input_hash") != digest:
                    raise ValueError("Replay inputs differ from the immutable approved replay batch.")
                return
            snapshot_as_of = conn.execute(select(dataset_snapshots.c.as_of).where(
                dataset_snapshots.c.id == source_snapshot_id)).scalar_one()
            changed = conn.execute(risk_liquidation_batches.update().where(
                risk_liquidation_batches.c.id == batch_id, risk_liquidation_batches.c.version == batch["version"]
            ).values(execution_payload_json={**inputs, "input_hash": digest,
                "snapshot_as_of": str(snapshot_as_of), "event_at": at.isoformat()}, version=int(batch["version"]) + 1))
            if changed.rowcount != 1:
                raise RuntimeError("Concurrent liquidation input update.")
            self._batch_event(conn, account_id=account["id"], operation="FREEZE_INPUTS", before=batch["status"],
                after=batch["status"], at=at, actor="replay", liquidation_batch_id=batch_id)
            self._update_account(conn, account)

    def complete_liquidation(self, account_ref: str, *, batch_id: int, at: datetime) -> None:
        with self.engine.begin() as conn:
            account = conn.execute(select(paper_accounts).where(paper_accounts.c.environment == self.environment,
                paper_accounts.c.account_ref == account_ref)).mappings().one()
            batch = conn.execute(select(risk_liquidation_batches).where(risk_liquidation_batches.c.id == batch_id,
                risk_liquidation_batches.c.account_id == account["id"])).mappings().one()
            if batch["status"] == "COMPLETED":
                return
            remaining = conn.execute(select(func.count()).select_from(order_intents).where(
                order_intents.c.liquidation_batch_id == batch_id, order_intents.c.status != "FILLED")).scalar_one()
            if remaining:
                raise ValueError("Liquidation completion requires every approved fill.")
            positions = self._decode_positions(account['positions_json'])
            state = CorporateActionState.from_dict(dict(account['accounting_state_json'] or {}))
            baseline = dict(batch['account_before_json'] or {})
            known_deliveries = {item['action_key'] for item in dict(baseline.get('accounting_state') or {}).get('security_deliveries', ())}
            later = {}
            for item in state.security_deliveries:
                if item.action_key not in known_deliveries:
                    later[item.recipient_ticker] = later.get(item.recipient_ticker, 0.) + item.quantity
            if any(position['quantity'] > later.get(ticker, 0.) + 1e-8 for ticker, position in positions.items()):
                raise ValueError('Liquidation residual holdings lack subsequent delivery evidence.')
            changed = conn.execute(risk_liquidation_batches.update().where(risk_liquidation_batches.c.id == batch_id,
                risk_liquidation_batches.c.version == batch["version"], risk_liquidation_batches.c.status == "APPROVED"
            ).values(status="COMPLETED", version=int(batch["version"]) + 1))
            if changed.rowcount != 1:
                raise RuntimeError("Concurrent liquidation completion.")
            self._batch_event(conn, account_id=account["id"], operation="COMPLETE", before=batch["status"],
                after="COMPLETED", at=at, actor="replay", liquidation_batch_id=batch_id)
            self._update_account(conn, account)

    def ensure_account_liquidation(self, account_ref: str, *, prices: Mapping[str, float], at: datetime,
                                   config: Config, source_snapshot_id: int | None = None, connection=None) -> int | None:
        """Reserve only current residual holdings after terminating monthly orders."""
        with (nullcontext(connection) if connection is not None else self.engine.begin()) as conn:
            row = conn.execute(select(paper_accounts).where(paper_accounts.c.environment == self.environment,
                paper_accounts.c.account_ref == account_ref)).mappings().one()
            reasons = set(row["halt_reasons_json"] or ())
            if "DRAWDOWN_HALTED" not in reasons or reasons & {"RECONCILIATION_HALTED", "EXECUTION_HALTED"}:
                return None
            if not self._high_water_basis_is_verified(conn, row):
                return None
            active = conn.execute(select(risk_liquidation_batches.c.id).where(
                risk_liquidation_batches.c.account_id == row["id"],
                risk_liquidation_batches.c.status.in_(["DRAFTED", "APPROVED", "FILLED", "RECONCILED"]))).scalar_one_or_none()
            if active is not None:
                return int(active)
            positions = self._decode_positions(row["positions_json"])
            if not positions:
                return None
            cycles = conn.execute(select(order_intents.c.paper_cycle_id).where(order_intents.c.account_id == row["id"],
                order_intents.c.paper_cycle_id.is_not(None), order_intents.c.liquidation_batch_id.is_(None),
                order_intents.c.status.not_in(TERMINAL_ORDER_STATES)).distinct()).scalars().all()
            for cycle_id in cycles:
                self.restrict_batch_to_sells(account_ref, paper_cycle_id=cycle_id, at=at, connection=conn)
            live_sells = conn.execute(select(order_intents.c.id).where(
                order_intents.c.account_id == row["id"], order_intents.c.liquidation_batch_id.is_(None),
                order_intents.c.side == "SELL", order_intents.c.status.in_(["APPROVED", "SUBMITTED", "PARTIAL"]),
                order_intents.c.quantity > order_intents.c.filled_quantity)).first()
            if live_sells is not None:
                return None
            for cycle_id in cycles:
                self.terminate_batch(account_ref, target="CANCELED", reason="ACCOUNT_DRAWDOWN_LIQUIDATION",
                    at=at, actor="risk_policy", paper_cycle_id=cycle_id, connection=conn)
            row = conn.execute(select(paper_accounts).where(paper_accounts.c.id == row["id"])).mappings().one()
            account = self.get_account(account_ref, connection=conn)
            prior = conn.execute(select(risk_liquidation_batches).where(
                risk_liquidation_batches.c.account_id == row["id"]).order_by(risk_liquidation_batches.c.id.desc()).limit(1)).mappings().one_or_none()
            incident_id = conn.execute(select(risk_incidents.c.id).where(risk_incidents.c.account_ref == account_ref,
                risk_incidents.c.environment == self.environment, risk_incidents.c.code == "DRAWDOWN_HALTED",
                risk_incidents.c.status == "open").order_by(risk_incidents.c.id.desc()).limit(1)).scalar_one_or_none()
            runtime_hash = conn.execute(select(strategy_versions.c.runtime_hash).where(
                strategy_versions.c.version == row["strategy_version"])).scalar_one()
            session = str(NyseCalendar().next_session(at.astimezone(NEW_YORK).date()).date())
            from datetime import time
            deadline = datetime.combine(datetime.fromisoformat(session).date(),
                time.fromisoformat(config.approval_deadline_time_et), tzinfo=NEW_YORK)
            batch_id = int(conn.execute(risk_liquidation_batches.insert().values(account_id=row["id"],
                risk_incident_id=incident_id, strategy_version=row["strategy_version"], runtime_hash=runtime_hash,
                execution_session=session, approval_deadline=_utc_naive(deadline), status="DRAFTED",
                generation=int(prior["generation"]) + 1 if prior else 1,
                supersedes_batch_id=prior["id"] if prior else None,
                account_before_json=self._account_payload(account), created_at=_utc_naive(at))).inserted_primary_key[0])
            schedule = NyseCalendar().schedule(at.astimezone(NEW_YORK).date(), at.astimezone(NEW_YORK).date())
            cutoff = at.astimezone(NEW_YORK).date().isoformat()
            if schedule.empty or at.astimezone(timezone.utc) < schedule.iloc[0]["market_close"].to_pydatetime():
                cutoff = str(NyseCalendar().previous_session(cutoff).date())
            if source_snapshot_id is None:
                source_snapshot_id = conn.execute(select(paper_account_closes.c.source_snapshot_id).where(
                    paper_account_closes.c.account_id == row["id"], paper_account_closes.c.session <= cutoff,
                    paper_account_closes.c.source_snapshot_id.is_not(None)).order_by(paper_account_closes.c.session.desc()).limit(1)).scalar_one_or_none()
            for ticker, position in sorted(positions.items()):
                price = finite_number(prices.get(ticker), f"{ticker} liquidation mark", positive=True)
                values = conn.execute(select(dataset_snapshot_bars.c.close, dataset_snapshot_bars.c.volume,
                    dataset_snapshot_bars.c.date).where(dataset_snapshot_bars.c.snapshot_id == source_snapshot_id,
                    dataset_snapshot_bars.c.ticker == ticker, dataset_snapshot_bars.c.role == "primary",
                    dataset_snapshot_bars.c.date <= cutoff).order_by(dataset_snapshot_bars.c.date.desc()).limit(60)).all()
                expected_sessions = NyseCalendar().schedule(datetime.fromisoformat(cutoff).date() - timedelta(days=120), cutoff).index[-60:]
                expected_dates = {str(day.date()) for day in expected_sessions}
                adv = None
                if len(values) == 60 and {str(value.date) for value in values} == expected_dates:
                    from statistics import median
                    dollars = [finite_number(value.close, "ADV close", positive=True) * finite_number(value.volume, "ADV volume", nonnegative=True) for value in values]
                    adv = median(dollars)
                fraction = position["quantity"] * price / adv if adv is not None and adv > 0 else 0.
                liquidity_blocked = adv is None or adv <= 0 or fraction > config.maximum_order_adv
                notes = ["ACCOUNT_DRAWDOWN_LIQUIDATION", "REQUIRES_NEW_HUMAN_APPROVAL"]
                if liquidity_blocked:
                    notes.append("LIQUIDITY_EVIDENCE_OR_CAPACITY_BLOCKED")
                intent = OrderIntent(client_order_id=sha256(f"LIQUIDATION|{batch_id}|{ticker}".encode()).hexdigest(),
                    environment=BrokerEnvironment(self.environment), strategy_version=str(row["strategy_version"]),
                    signal_session=str(row["last_valuation_session"] or at.astimezone(NEW_YORK).date()),
                    ticker=ticker, side=Side.SELL, quantity=position["quantity"], limit_price=price,
                    arrival_quote=Quote(ticker, price, price, at), adv_fraction=fraction, estimated_impact_bps=0,
                    account_id=int(row["id"]), liquidation_batch_id=batch_id,
                    order_type="REPLAY_OPEN_LIQUIDATION", execution_session=session,
                    account_before=self._account_payload(account), created_at=at,
                    notes=notes)
                self.save_intent(intent, connection=conn)
            self._batch_event(conn, account_id=row["id"], operation="CREATE", before=None, after="DRAFTED",
                at=at, actor="risk_policy", reason="DRAWDOWN_HALTED", liquidation_batch_id=batch_id)
            self._update_account(conn, row)
            return batch_id

    def get_intent(self, client_order_id: str) -> OrderIntent:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(order_intents).where(
                    order_intents.c.environment == self.environment,
                    order_intents.c.client_order_id == client_order_id,
                )
            ).mappings().one_or_none()
        if row is None:
            raise KeyError(client_order_id)
        return self._intent_from_row(row)

    @staticmethod
    def _replay_inputs(order_type, prices, source_snapshot_id):
        inputs = {"prices": {ticker: finite_number(price, f"{ticker} replay open", positive=True)
                             for ticker, price in prices.items()},
                  "order_type": order_type, "source_snapshot_id": source_snapshot_id}
        digest = sha256(json.dumps(inputs, sort_keys=True, allow_nan=False).encode()).hexdigest()
        return inputs, digest

    def verify_frozen_replay_inputs(self, paper_cycle_id: int, *, order_type: str,
                                   prices: Mapping[str, float], source_snapshot_id: int) -> None:
        _, digest = self._replay_inputs(order_type, prices, source_snapshot_id)
        with self.engine.connect() as conn:
            payload = dict(conn.execute(select(paper_cycles.c.execution_payload_json).where(
                paper_cycles.c.id == paper_cycle_id)).scalar_one() or {})
        existing = payload.get(order_type)
        if existing is not None and existing["input_hash"] != digest:
            raise ValueError("Replay inputs differ from the immutable approved replay batch.")

    def frozen_replay_tickers(self, paper_cycle_id: int, *, order_type: str = "REPLAY_OPEN") -> tuple[str, ...] | None:
        with self.engine.connect() as connection:
            payload = dict(connection.execute(select(paper_cycles.c.execution_payload_json).where(
                paper_cycles.c.id == paper_cycle_id)).scalar_one() or {})
        existing = payload.get(order_type)
        return None if existing is None else tuple(sorted(existing["prices"]))

    def freeze_replay_inputs(self, paper_cycle_id: int, *, account: AccountSnapshot,
                             order_type: str, prices: Mapping[str, float], at: datetime,
                             source_snapshot_id: int) -> None:
        inputs, digest = self._replay_inputs(order_type, prices, source_snapshot_id)
        with self.engine.begin() as conn:
            snapshot_as_of = conn.execute(select(dataset_snapshots.c.as_of).where(
                dataset_snapshots.c.id == source_snapshot_id)).scalar_one()
            row = conn.execute(select(paper_accounts).where(paper_accounts.c.environment == self.environment,
                paper_accounts.c.account_ref == account.account_ref)).mappings().one()
            if int(row["version"]) != account.version:
                raise RuntimeError("Account changed during replay preflight.")
            payload = dict(conn.execute(select(paper_cycles.c.execution_payload_json).where(
                paper_cycles.c.id == paper_cycle_id)).scalar_one() or {})
            existing = payload.get(order_type)
            if existing is not None:
                if existing["input_hash"] != digest:
                    raise ValueError("Replay inputs differ from the immutable approved replay batch.")
                return
            payload[order_type] = {**inputs, "input_hash": digest, "event_at": _aware_utc(at).isoformat(),
                                   "received_at": datetime.now(timezone.utc).isoformat(),
                                   "snapshot_as_of": str(snapshot_as_of)}
            conn.execute(paper_cycles.update().where(paper_cycles.c.id == paper_cycle_id).values(execution_payload_json=payload))
            self._batch_event(conn, account_id=row["id"], operation="FREEZE_INPUTS", before="APPROVED",
                after="APPROVED", at=at, actor="replay", paper_cycle_id=paper_cycle_id)
            self._update_account(conn, row)

    def verify_known_snapshot(self, snapshot_id: int, *, known_at: datetime) -> None:
        _utc_naive(known_at)
        with self.engine.connect() as conn:
            snapshot = conn.execute(select(dataset_snapshots).where(dataset_snapshots.c.id == snapshot_id)).mappings().one_or_none()
        self._assert_paper_snapshot_scope(snapshot)
        if snapshot is None or snapshot["status"] not in {"TRUSTED", "TRUSTED_WITH_EXCEPTIONS"}:
            raise ValueError("Pre-open corporate action snapshot must pass the trusted-data gate.")
        if dict(snapshot["quality_json"] or {}).get("quality_model_version") != DATA_QUALITY_MODEL_VERSION:
            raise ValueError("Pre-open snapshot requires current raw OHLCV and corporate-action validation.")
        captured = datetime.fromisoformat(str(snapshot["as_of"]))
        if captured.tzinfo is None or _aware_utc(captured) > _aware_utc(known_at):
            raise ValueError("Pre-open drafts cannot use a future or timezone-ambiguous snapshot.")

    @staticmethod
    def _assert_paper_snapshot_scope(snapshot) -> None:
        if snapshot is None:
            raise ValueError("Paper execution requires an existing trusted snapshot.")
        from data.usage import require_execution_scope
        require_execution_scope(snapshot)

    def verify_execution_snapshot(self, snapshot_id: int | None, *, session: str,
                                  tickers, opens: Mapping[str, float] | None = None,
                                  closes: Mapping[str, float] | None = None,
                                  known_at: datetime | None = None, connection=None) -> None:
        if snapshot_id is None:
            raise ValueError("An explicit execution snapshot covering corporate actions is required.")
        with (nullcontext(connection) if connection is not None else self.engine.connect()) as conn:
            snapshot = conn.execute(select(dataset_snapshots).where(dataset_snapshots.c.id == snapshot_id)).mappings().one_or_none()
            self._assert_paper_snapshot_scope(snapshot)
            if snapshot is None or snapshot["status"] not in {"TRUSTED", "TRUSTED_WITH_EXCEPTIONS"}:
                raise ValueError("Execution snapshot must pass the trusted-data gate.")
            if dict(snapshot["quality_json"] or {}).get("quality_model_version") != DATA_QUALITY_MODEL_VERSION:
                raise ValueError("Execution snapshot requires current raw OHLCV and corporate-action validation.")
            if str(snapshot["end_date"] or "") < session:
                raise ValueError("Execution snapshot does not cover this session's corporate actions.")
            if known_at is not None:
                captured = datetime.fromisoformat(str(snapshot["as_of"]))
                if captured.tzinfo is None or _aware_utc(captured) > _aware_utc(known_at):
                    raise ValueError("Formal close snapshot must already be known at recording time.")
            rows = conn.execute(select(dataset_snapshot_bars).where(
                dataset_snapshot_bars.c.snapshot_id == snapshot_id,
                dataset_snapshot_bars.c.role == "primary", dataset_snapshot_bars.c.date == session,
            )).mappings().all()
            by_ticker = {row["ticker"]: row for row in rows}
            missing = set(tickers) - set(by_ticker)
            if missing:
                raise ValueError(f"Execution snapshot is missing current-session bars: {', '.join(sorted(missing))}.")
            for field, supplied in (("open", opens), ("close", closes)):
                if supplied is None:
                    continue
                for ticker in tickers:
                    price = finite_number(supplied.get(ticker), f"{ticker} {field}", positive=True)
                    source_price = finite_number(by_ticker[ticker][field], f"{ticker} source {field}", positive=True)
                    if abs(price - source_price) > max(price * 1e-10, 1e-8):
                        raise ValueError(f"{ticker} replay {field} differs from its immutable execution snapshot.")

    def get_intent_id(self, client_order_id: str) -> int:
        with self.engine.connect() as conn:
            value = conn.execute(
                select(order_intents.c.id).where(
                    order_intents.c.environment == self.environment,
                    order_intents.c.client_order_id == client_order_id,
                )
            ).scalar_one_or_none()
        if value is None:
            raise KeyError(client_order_id)
        return int(value)

    def list_intents(
        self,
        *,
        paper_cycle_id: int | None = None,
        nonterminal_only: bool = False,
        liquidation_batch_id: int | None = None,
        account_id: int | None = None,
    ) -> tuple[OrderIntent, ...]:
        stmt = select(order_intents).where(order_intents.c.environment == self.environment)
        if paper_cycle_id is not None:
            stmt = stmt.where(order_intents.c.paper_cycle_id == paper_cycle_id)
        if liquidation_batch_id is not None:
            stmt = stmt.where(order_intents.c.liquidation_batch_id == liquidation_batch_id)
        if account_id is not None:
            stmt = stmt.where(order_intents.c.account_id == account_id)
        if nonterminal_only:
            stmt = stmt.where(order_intents.c.status.not_in(TERMINAL_ORDER_STATES))
        stmt = stmt.order_by(order_intents.c.id)
        with self.engine.connect() as conn:
            return tuple(self._intent_from_row(row) for row in conn.execute(stmt).mappings())

    def transition_intent(
        self,
        client_order_id: str,
        *,
        expected: Sequence[OrderState],
        target: OrderState,
        values: Mapping[str, object] | None = None,
    ) -> OrderIntent:
        updates = dict(values or {})
        updates["status"] = target.value
        updates["version"] = order_intents.c.version + 1
        if target == OrderState.APPROVED:
            updates["approved_received_at"] = func.now()
        for name in ("approved_at", "submitted_at"):
            if isinstance(updates.get(name), datetime):
                updates[name] = _utc_naive(updates[name])
        with self.engine.begin() as conn:
            current = conn.execute(
                select(order_intents.c.status).where(
                    order_intents.c.environment == self.environment,
                    order_intents.c.client_order_id == client_order_id,
                )
            ).scalar_one_or_none()
            if current is None:
                raise KeyError(client_order_id)
            if current == target.value:
                pass
            elif current not in {state.value for state in expected}:
                raise ValueError(f"Invalid OMS transition {current} -> {target.value}.")
            else:
                result = conn.execute(
                    order_intents.update()
                    .where(
                        order_intents.c.environment == self.environment,
                        order_intents.c.client_order_id == client_order_id,
                        order_intents.c.status == current,
                    )
                    .values(**updates)
                )
                if result.rowcount != 1:
                    raise RuntimeError("Concurrent OrderIntent state change detected.")
        return self.get_intent(client_order_id)

    def mark_cycle_orders_missed(self, paper_cycle_id: int) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                order_intents.update()
                .where(
                    order_intents.c.environment == self.environment,
                    order_intents.c.paper_cycle_id == paper_cycle_id,
                    order_intents.c.status.in_(
                        [OrderState.DRAFT.value, OrderState.APPROVED.value]
                    ),
                )
                .values(status=OrderState.MISSED.value)
            )

    def save_fill(self, order_intent_id: int, fill: ExecutionFill) -> int:
        """Journal a fill idempotently and derive PARTIAL/FILLED from quantity."""
        validate_fill(fill)
        # Account-bound orders must never create a journal-only economic fact.
        # apply_paper_fill rechecks identity, state and account CAS atomically.
        with self.engine.connect() as conn:
            account_ref = conn.execute(select(paper_accounts.c.account_ref).select_from(
                order_intents.join(paper_accounts, order_intents.c.account_id == paper_accounts.c.id)
            ).where(order_intents.c.id == order_intent_id,
                    order_intents.c.environment == self.environment,
                    paper_accounts.c.environment == self.environment)).scalar_one_or_none()
        if account_ref is not None:
            self.apply_paper_fill(account_ref=str(account_ref), order_intent_id=order_intent_id, fill=fill)
            with self.engine.connect() as conn:
                return int(conn.execute(select(execution_fills.c.id).where(
                    execution_fills.c.environment == self.environment,
                    execution_fills.c.broker_execution_id == fill.broker_execution_id)).scalar_one())
        with self.engine.begin() as conn:
            order = conn.execute(
                select(order_intents).where(order_intents.c.id == order_intent_id)
            ).mappings().one_or_none()
            if order is None or order["environment"] != self.environment:
                raise ValueError("Fill order does not belong to this execution environment.")
            if order["client_order_id"] != fill.client_order_id:
                raise ValueError("Fill client order identity differs from its order.")
            existing = conn.execute(
                select(execution_fills).where(
                    execution_fills.c.environment == self.environment,
                    execution_fills.c.broker_execution_id == fill.broker_execution_id,
                )
            ).mappings().one_or_none()
            if existing is not None:
                self._verify_duplicate_fill(existing, order_intent_id, fill)
                return int(existing["id"])
            self._validate_new_local_fill(conn, order, fill)
            if order["status"] not in {
                OrderState.SUBMITTED.value,
                OrderState.PARTIAL.value,
            }:
                raise ValueError("A fill requires a SUBMITTED or PARTIAL order.")
            prior = float(order["filled_quantity"] or 0.0)
            cumulative = prior + float(fill.quantity)
            if fill.quantity <= 0.0 or cumulative > float(order["quantity"]) + 1e-8:
                raise ValueError("Fill quantity is non-positive or exceeds the order quantity.")
            inserted = conn.execute(
                execution_fills.insert().values(
                    order_intent_id=order_intent_id,
                    environment=self.environment,
                    filled_at=_utc_naive(fill.filled_at),
                    quantity=fill.quantity,
                    price=fill.price,
                    commission=fill.commission,
                    implementation_shortfall_bps=fill.implementation_shortfall_bps,
                    broker_execution_id=fill.broker_execution_id,
                    settlement_date=fill.settlement_date,
                )
            )
            target = (
                OrderState.FILLED
                if cumulative >= float(order["quantity"]) - 1e-8
                else OrderState.PARTIAL
            )
            result = conn.execute(
                order_intents.update()
                .where(order_intents.c.id == order_intent_id,
                       order_intents.c.filled_quantity == prior,
                       order_intents.c.status == order["status"],
                       order_intents.c.version == order["version"])
                .values(filled_quantity=cumulative, status=target.value, version=int(order["version"]) + 1)
            )
            if result.rowcount != 1:
                raise RuntimeError("Concurrent order fill detected.")
            return int(inserted.inserted_primary_key[0])

    @staticmethod
    def _verify_duplicate_fill(existing, order_intent_id, fill) -> None:
        expected = {"order_intent_id": order_intent_id, "quantity": fill.quantity, "price": fill.price,
                    "commission": fill.commission, "settlement_date": fill.settlement_date,
                    "filled_at": _utc_naive(fill.filled_at)}
        if any(existing[name] != value for name, value in expected.items()):
            raise ValueError("Duplicate broker execution identity has conflicting fill data.")

    def _observation_mode(self, conn, account) -> str:
        run = conn.execute(select(validation_runs.c.observation_mode).where(
            validation_runs.c.environment == self.environment,
            validation_runs.c.account_ref == account["account_ref"],
            validation_runs.c.strategy_version == account["strategy_version"]
        ).order_by(validation_runs.c.id.desc()).limit(1)).scalar_one_or_none()
        return str(run) if run in {"HISTORICAL_REPLAY", "PROSPECTIVE"} else "UNRECORDED"

    def _validate_new_local_fill(self, conn, order, fill, account=None) -> str:
        from execution.validation import validate_local_fill_calendar, validate_execution_clock
        trade_session = validate_local_fill_calendar(fill, execution_session=order["execution_session"]
            if str(order["order_type"]).startswith("REPLAY_OPEN") else None)
        if account is None and order["account_id"] is not None:
            account = conn.execute(select(paper_accounts).where(
                paper_accounts.c.id == order["account_id"], paper_accounts.c.environment == self.environment)).mappings().one()
        fill_at = _utc_naive(fill.filled_at)
        for name in ("created_at", "approved_at"):
            if order[name] is not None and fill_at < order[name]:
                raise ValueError("Fill timestamp precedes the order creation or approval event.")
        if str(order["order_type"]).startswith("REPLAY_OPEN"):
            opening = NyseCalendar().schedule(trade_session, trade_session).iloc[0]["market_open"]
            if fill_at < _utc_naive(opening.to_pydatetime()):
                raise ValueError("REPLAY_OPEN fills cannot precede the NYSE open.")
        if account is not None:
            state = dict(account["accounting_state_json"] or {})
            last = max((str(value) for value in (state.get("last_settlement_session"), account["last_valuation_session"])
                        if value is not None), default=None)
            mode = self._observation_mode(conn, account)
            validate_execution_clock(trade_session, fill.filled_at,
                observation_mode=mode, last_session=last)
            # Historical submission records use real receipt time, while fills
            # use declared replay time. Only prospective events share this clock.
            if mode == "PROSPECTIVE":
                if order["submitted_at"] is None:
                    raise ValueError("Prospective fill requires actual submission time evidence.")
                if fill_at < order["submitted_at"]:
                    raise ValueError("Prospective fill precedes its actual submission.")
            reasons = set(account["halt_reasons_json"] or ()) | {str(account["risk_state"])}
            if reasons & {"RECONCILIATION_HALTED", "EXECUTION_HALTED"}:
                raise ValueError("Account hard lock prevents local fills.")
            if order["side"] == "BUY" and (any(reason.endswith("HALTED") for reason in reasons)
                    or account["drift_state"] == "DRIFT_REVIEW"):
                raise ValueError("Risk halt forbids every BUY, including BIL.")
            if order["liquidation_batch_id"] is not None and not self._high_water_basis_is_verified(conn, account):
                raise ValueError("Liquidation requires verified high-water evidence.")
        return trade_session

    def initialize_account(
        self,
        *,
        account_ref: str,
        strategy_version: str,
        initial_cash: float,
        at: datetime | None = None,
        connection=None,
    ) -> AccountSnapshot:
        initial_cash = finite_number(initial_cash, "Initial paper cash", positive=True)
        now = _utc_naive(at)
        with self.transaction(connection) as conn:
            existing = conn.execute(
                select(paper_accounts).where(
                    paper_accounts.c.environment == self.environment,
                    paper_accounts.c.account_ref == account_ref,
                )
            ).mappings().one_or_none()
            if existing is None:
                session = _aware_utc(now).astimezone(NEW_YORK).date().isoformat()
                calendar = NyseCalendar()
                if not calendar.is_session(session):
                    session = str(calendar.next_session(session).date())
                inserted = conn.execute(
                    paper_accounts.insert().values(
                        environment=self.environment,
                        account_ref=account_ref,
                        strategy_version=strategy_version,
                        nav=initial_cash,
                        settled_cash=initial_cash,
                        available_cash=initial_cash,
                        positions_json={"_meta": {"total_commission": 0.0}},
                        high_water=initial_cash,
                        risk_state="NORMAL",
                        accounting_state_json={"started_session": session},
                        version=1,
                        updated_at=now,
                    )
                )
                funding = conn.execute(paper_account_closes.insert().values(
                    account_id=int(inserted.inserted_primary_key[0]), session=session,
                    nav=initial_cash, account_version=1, closed_at=now, recorded_at=now,
                    input_hash=sha256(f"INCEPTION|{account_ref}|{initial_cash}|{now}".encode()).hexdigest(),
                    baseline_kind="INCEPTION",
                ))
                conn.execute(paper_accounts.update().where(
                    paper_accounts.c.id == int(inserted.inserted_primary_key[0]), paper_accounts.c.version == 1
                ).values(high_water_close_id=int(funding.inserted_primary_key[0])))
            elif existing["strategy_version"] != strategy_version:
                raise ValueError("Paper account strategy version is immutable.")
            return self.get_account(account_ref, connection=conn)

    @staticmethod
    def _receivable_total(payload) -> float:
        return sum(finite_number(item["amount"], "Dividend receivable", nonnegative=True)
                   for item in dict(payload or {}).get("receivables", ()))

    @staticmethod
    def _security_receivable_value(payload, prices=None) -> float:
        state = CorporateActionState.from_dict(dict(payload or {}))
        marks = state.valuation_prices if prices is None else prices
        value = 0.
        for item in state.security_receivables:
            price = finite_number(marks.get(item.recipient_ticker),
                f"{item.recipient_ticker} security receivable mark", positive=True)
            value += item.quantity * price
        return value

    @staticmethod
    def _decode_positions(payload: Mapping[str, object]) -> dict[str, dict[str, float]]:
        positions: dict[str, dict[str, float]] = {}
        for ticker, raw in dict(payload or {}).items():
            item = dict(raw) if isinstance(raw, Mapping) else {"quantity": raw}
            quantity = finite_number(item.get("quantity") or 0.0, f"{ticker} holding", nonnegative=True)
            if abs(quantity) < 1e-12:
                continue
            positions[str(ticker)] = {
                "quantity": quantity,
                "mark_price": finite_number(item.get("mark_price") or 0.0, f"{ticker} holding mark", positive=True),
            }
        return positions

    @staticmethod
    def _account_payload(account: AccountSnapshot) -> dict[str, object]:
        return account_baseline_payload(account)

    def save_cycle_baseline(
        self,
        *,
        account: AccountSnapshot,
        paper_cycle_id: int,
    ) -> int:
        with self.engine.begin() as conn:
            existing = conn.execute(
                select(reconciliations.c.id).where(
                    reconciliations.c.environment == self.environment,
                    reconciliations.c.account_ref == account.account_ref,
                    reconciliations.c.paper_cycle_id == paper_cycle_id,
                    reconciliations.c.status == "baseline",
                )
            ).scalar_one_or_none()
            if existing is not None:
                return int(existing)
            inserted = conn.execute(
                reconciliations.insert().values(
                    environment=self.environment,
                    account_ref=account.account_ref,
                    paper_cycle_id=paper_cycle_id,
                    status="baseline",
                    nav=account.nav,
                    difference_value=0.0,
                    details_json={"account_before": self._account_payload(account)},
                )
            )
            return int(inserted.inserted_primary_key[0])

    def _total_commission(self, conn, strategy_version: str) -> float:  # noqa: ANN001
        value = conn.execute(
            select(func.coalesce(func.sum(execution_fills.c.commission), 0.0))
            .select_from(
                execution_fills.join(
                    order_intents,
                    execution_fills.c.order_intent_id == order_intents.c.id,
                )
            )
            .where(
                execution_fills.c.environment == self.environment,
                order_intents.c.strategy_version == strategy_version,
            )
        ).scalar_one()
        return float(value or 0.0)

    def get_account(self, account_ref: str, *, connection=None) -> AccountSnapshot:
        with (nullcontext(connection) if connection is not None else self.engine.connect()) as conn:
            row = conn.execute(
                select(paper_accounts).where(
                    paper_accounts.c.environment == self.environment,
                    paper_accounts.c.account_ref == account_ref,
                )
            ).mappings().one_or_none()
            if row is None:
                raise KeyError(f"Unknown paper account {account_ref}.")
            movement_rows = tuple(
                conn.execute(
                    select(paper_cash_movements)
                    .where(
                        paper_cash_movements.c.account_id == row["id"],
                        paper_cash_movements.c.status == "PENDING",
                    )
                    .order_by(paper_cash_movements.c.id)
                ).mappings()
            )
            raw_positions = dict(row["positions_json"] or {})
            account_metadata = dict(raw_positions.get("_meta") or {})
            commission = float(
                account_metadata.get("total_commission")
                if account_metadata.get("total_commission") is not None
                else self._total_commission(conn, str(row["strategy_version"]))
            )
        decoded = self._decode_positions(row["positions_json"])
        positions = {
            ticker: BrokerPosition(
                ticker=ticker,
                quantity=item["quantity"],
                market_value=item["quantity"] * item["mark_price"],
            )
            for ticker, item in decoded.items()
        }
        pending = tuple(
            PendingSettlement(
                movement_key=str(item["movement_key"]),
                amount=float(item["amount"]),
                trade_date=str(item["trade_date"]),
                settlement_date=str(item["settlement_date"]),
                status=str(item["status"]),
            )
            for item in movement_rows
        )
        account = AccountSnapshot(
            account_ref=account_ref,
            account_id=int(row["id"]),
            nav=float(row["nav"]),
            settled_cash=float(row["settled_cash"]),
            available_cash=float(row["available_cash"]),
            buying_power=float(row["available_cash"]),
            positions=positions,
            captured_at=_aware_utc(row["updated_at"]),
            unsettled_cash=sum(item.amount for item in pending),
            pending_settlements=pending,
            high_water=float(row["high_water"]),
            high_water_close_id=row.get("high_water_close_id"),
            risk_epoch=int(row.get("risk_epoch") or 0),
            risk_state=str(row["risk_state"]),
            total_commission=commission,
            last_valuation_session=(
                str(row["last_valuation_session"])
                if row["last_valuation_session"] is not None
                else None
            ),
            version=int(row["version"]),
            halt_reasons=tuple(row["halt_reasons_json"] or ()),
            drift_state=str(row["drift_state"] or "NORMAL"),
            accounting_state=dict(row["accounting_state_json"] or {}),
            security_receivable_value=self._security_receivable_value(row['accounting_state_json']),
            dividend_receivable=self._receivable_total(row["accounting_state_json"]),
        )
        validate_account(account)
        return account

    def get_account_strategy_version(self, account_ref: str) -> str:
        with self.engine.connect() as conn:
            value = conn.execute(
                select(paper_accounts.c.strategy_version).where(
                    paper_accounts.c.environment == self.environment,
                    paper_accounts.c.account_ref == account_ref,
                )
            ).scalar_one_or_none()
        if value is None:
            raise KeyError(account_ref)
        return str(value)

    def set_account_risk_state(
        self,
        account_ref: str,
        risk_state: str,
        *,
        at: datetime | None = None,
    ) -> AccountSnapshot:
        if risk_state in {"NORMAL", "WARNING", "DRIFT_REVIEW"}:
            raise ValueError("Use verified valuation or authorized recovery to clear risk controls.")
        with self.engine.begin() as conn:
            account = conn.execute(select(paper_accounts).where(paper_accounts.c.environment == self.environment,
                paper_accounts.c.account_ref == account_ref)).mappings().one_or_none()
            if account is None:
                raise KeyError(account_ref)
            reasons = set(account["halt_reasons_json"] or ())
            if str(account["risk_state"]).endswith("HALTED"):
                reasons.add(str(account["risk_state"]))
            if risk_state in reasons:
                return self.get_account(account_ref, connection=conn)
            reasons.add(risk_state)
            incident_key = f"{self.environment}|{account_ref}|{risk_state}|{account['version']}"
            exists = conn.execute(select(risk_incidents.c.id).where(risk_incidents.c.incident_key == incident_key)).scalar_one_or_none()
            if exists is None:
                effective_at = at or datetime.now(timezone.utc)
                conn.execute(risk_incidents.insert().values(environment=self.environment, account_ref=account_ref,
                    strategy_version=account["strategy_version"], code=risk_state, severity="CRITICAL",
                    incident_key=incident_key, details_json={"valuation_session": effective_at.astimezone(NEW_YORK).date().isoformat()},
                    notification_status="PENDING", notification_attempts=0))
            self._update_account(conn, account, halt_reasons_json=sorted(reasons),
                risk_state=risk_state_projection(reasons, str(account["drift_state"])), updated_at=_utc_naive(at))
        return self.get_account(account_ref)

    def expected_account_from_cycle(
        self,
        *,
        account_ref: str,
        paper_cycle_id: int | None = None,
        liquidation_batch_id: int | None = None,
        mark_prices: Mapping[str, float],
        at: datetime,
        order_type: str | None = None,
    ) -> AccountSnapshot:
        """Rebuild expected state from the immutable pre-cycle snapshot and journal."""
        intent_type_filter = (
            order_intents.c.order_type == order_type
            if order_type is not None
            else order_intents.c.order_type != "REPLAY_OPEN_LIQUIDATION"
        )
        _, batch_id, order_column = self._batch_table(paper_cycle_id, liquidation_batch_id)
        if liquidation_batch_id is not None:
            intent_type_filter = order_intents.c.order_type == "REPLAY_OPEN_LIQUIDATION"
        with self.engine.connect() as conn:
            account_row = conn.execute(
                select(paper_accounts).where(
                    paper_accounts.c.environment == self.environment,
                    paper_accounts.c.account_ref == account_ref,
                )
            ).mappings().one_or_none()
            if account_row is None:
                raise KeyError(account_ref)
            intent_rows = tuple(
                conn.execute(
                    select(order_intents)
                    .where(
                        order_intents.c.environment == self.environment,
                        order_column == batch_id,
                        intent_type_filter,
                    )
                    .order_by(order_intents.c.id)
                ).mappings()
            )
            snapshots = [
                dict(row["metadata_json"] or {}).get("account_before")
                for row in intent_rows
                if dict(row["metadata_json"] or {}).get("account_before") is not None
            ]
            if not snapshots:
                baseline = conn.execute(
                    select(reconciliations.c.details_json)
                    .where(
                        reconciliations.c.environment == self.environment,
                        reconciliations.c.account_ref == account_ref,
                        reconciliations.c.paper_cycle_id == paper_cycle_id,
                        reconciliations.c.status == "baseline",
                    )
                    .order_by(reconciliations.c.id)
                    .limit(1)
                ).scalar_one_or_none()
                if baseline is not None and baseline.get("account_before") is not None:
                    snapshots.append(baseline["account_before"])
            if not snapshots:
                raise ValueError("Paper cycle has no immutable pre-cycle account snapshot.")
            first = snapshots[0]
            if any(snapshot != first for snapshot in snapshots[1:]):
                raise ValueError("Paper-cycle intents disagree on the pre-cycle account snapshot.")
            pre = dict(first)
            positions = self._decode_positions(pre.get("positions") or {})
            fills = tuple(
                conn.execute(
                    select(
                        execution_fills.c.id,
                        execution_fills.c.quantity,
                        execution_fills.c.price,
                        execution_fills.c.commission,
                        order_intents.c.ticker,
                        order_intents.c.side,
                    )
                    .select_from(
                        execution_fills.join(
                            order_intents,
                            execution_fills.c.order_intent_id == order_intents.c.id,
                        )
                    )
                    .where(
                        execution_fills.c.environment == self.environment,
                        order_column == batch_id,
                        intent_type_filter,
                    )
                    .order_by(execution_fills.c.id)
                ).mappings()
            )
            action_rows = conn.execute(select(paper_account_actions).where(
                paper_account_actions.c.account_id == account_row["id"],
                paper_account_actions.c.recorded_at <= _utc_naive(at),
            ).order_by(paper_account_actions.c.id)).mappings().all()
            action_changes = [dict(row["payload_json"]) for row in action_rows
                              if int(dict(row["payload_json"]).get("account_version", 0)) > int(pre.get("version", 0))]
            action_cash = sum(float(change.get("settled_cash_change", 0)) for change in action_changes)
            dividend_receivable = float(pre.get("dividend_receivable", 0)) + sum(
                float(change.get("receivable_change", 0)) for change in action_changes)
            for change in action_changes:
                for ticker, delta in dict(change.get("quantities_delta") or {}).items():
                    current = positions.get(ticker, {"quantity": 0., "mark_price": 0.})
                    positions[ticker] = {**current, "quantity": current["quantity"] + float(delta)}
            for fill in fills:
                ticker = str(fill["ticker"])
                current = positions.get(ticker, {"quantity": 0.0, "mark_price": 0.0})
                signed = float(fill["quantity"]) if fill["side"] == Side.BUY.value else -float(fill["quantity"])
                quantity = float(current["quantity"]) + signed
                if quantity < -1e-8:
                    raise ValueError("Fill journal reconstructs a short position.")
                if abs(quantity) < 1e-8:
                    positions.pop(ticker, None)
                else:
                    positions[ticker] = {"quantity": quantity, "mark_price": float(fill["price"])}
            missing = sorted(set(positions) - set(mark_prices))
            if missing:
                raise ValueError(f"Missing marks for expected positions: {', '.join(missing)}.")
            for ticker, item in positions.items():
                item["mark_price"] = float(mark_prices[ticker])
            movement_rows = {
                str(row["movement_key"]): row
                for row in conn.execute(
                    select(paper_cash_movements).where(
                        paper_cash_movements.c.account_id == account_row["id"]
                    )
                ).mappings()
            }
            relevant_movements: dict[str, Mapping[str, object]] = {}
            for raw in pre.get("pending_settlements") or ():
                item = dict(raw)
                key = str(item["movement_key"])
                relevant_movements[key] = movement_rows.get(key, item)
            order_ids = {int(row["id"]) for row in intent_rows}
            for key, row in movement_rows.items():
                if row["order_intent_id"] is not None and int(row["order_intent_id"]) in order_ids:
                    relevant_movements[key] = row
            settled_cash = float(pre["settled_cash"]) + action_cash
            pending: list[PendingSettlement] = []
            for key, movement in relevant_movements.items():
                amount = float(movement["amount"])
                status = str(movement.get("status") or "PENDING")
                if status == "SETTLED":
                    settled_cash += amount
                else:
                    pending.append(
                        PendingSettlement(
                            movement_key=key,
                            amount=amount,
                            trade_date=str(movement["trade_date"]),
                            settlement_date=str(movement["settlement_date"]),
                            status=status,
                        )
                    )
            cycle_commission = sum(float(row["commission"] or 0.0) for row in fills)
        payment_state = dict(pre.get("accounting_state") or {})
        if action_changes:
            payment_state = dict(action_changes[-1].get("state_after") or payment_state)
        restricted = sum(float(payment["amount"]) for payment in (*payment_state.get("payments", ()),
                         *payment_state.get('security_cash_substitutions', ()))
                         if payment["available_from_session"] > at.astimezone(NEW_YORK).date().isoformat())
        unsettled_cash = sum(item.amount for item in pending)
        broker_positions = {
            ticker: BrokerPosition(
                ticker=ticker,
                quantity=item["quantity"],
                market_value=item["quantity"] * item["mark_price"],
            )
            for ticker, item in positions.items()
        }
        security_value = self._security_receivable_value(payment_state, mark_prices)
        payment_state['valuation_prices'] = dict(mark_prices)
        nav = settled_cash + unsettled_cash + dividend_receivable + security_value + sum(
            position.market_value for position in broker_positions.values()
        )
        return AccountSnapshot(
            account_ref=account_ref,
            nav=nav,
            settled_cash=settled_cash,
            available_cash=settled_cash + unsettled_cash - restricted,
            buying_power=settled_cash + unsettled_cash - restricted,
            positions=broker_positions,
            captured_at=_aware_utc(at),
            unsettled_cash=unsettled_cash,
            pending_settlements=tuple(pending),
            high_water=None if pre.get("high_water") is None else float(pre["high_water"]),
            high_water_close_id=pre.get("high_water_close_id"),
            risk_epoch=int(pre.get("risk_epoch") or 0),
            account_id=pre.get("account_id"),
            halt_reasons=tuple(pre.get("halt_reasons") or ()),
            drift_state=str(pre.get("drift_state") or "NORMAL"),
            accounting_state=payment_state,
            risk_state=str(pre.get("risk_state") or "NORMAL"),
            total_commission=float(pre.get("total_commission") or 0.0) + cycle_commission,
            last_valuation_session=(
                str(pre["last_valuation_session"])
                if pre.get("last_valuation_session") is not None
                else None
            ),
            version=int(account_row["version"]),
            dividend_receivable=dividend_receivable,
            security_receivable_value=security_value,
        )

    def cancel_cycle_orders(self, paper_cycle_id: int) -> tuple[str, ...]:
        with self.engine.begin() as conn:
            rows = tuple(
                conn.execute(
                    select(order_intents.c.client_order_id).where(
                        order_intents.c.environment == self.environment,
                        order_intents.c.paper_cycle_id == paper_cycle_id,
                        order_intents.c.order_type != "REPLAY_OPEN_LIQUIDATION",
                        order_intents.c.status.in_(
                            [
                                OrderState.DRAFT.value,
                                OrderState.APPROVED.value,
                                OrderState.SUBMITTED.value,
                                OrderState.PARTIAL.value,
                            ]
                        ),
                    )
                ).scalars()
            )
            if rows:
                conn.execute(
                    order_intents.update()
                    .where(
                        order_intents.c.environment == self.environment,
                        order_intents.c.paper_cycle_id == paper_cycle_id,
                        order_intents.c.order_type != "REPLAY_OPEN_LIQUIDATION",
                        order_intents.c.status.in_(
                            [
                                OrderState.DRAFT.value,
                                OrderState.APPROVED.value,
                                OrderState.SUBMITTED.value,
                                OrderState.PARTIAL.value,
                            ]
                        ),
                    )
                    .values(status=OrderState.CANCELED.value)
                )
        return tuple(str(value) for value in rows)

    def apply_paper_fill(
        self,
        *,
        account_ref: str,
        order_intent_id: int,
        fill: ExecutionFill,
    ) -> AccountSnapshot:
        validate_fill(fill)
        if not fill.settlement_date:
            raise ValueError("Paper fills require a T+1 settlement date.")
        with self.engine.begin() as conn:
            order = conn.execute(
                select(order_intents).where(order_intents.c.id == order_intent_id)
            ).mappings().one_or_none()
            if order is None or order["environment"] != self.environment:
                raise ValueError("Fill order does not belong to this execution environment.")
            account = conn.execute(
                select(paper_accounts).where(
                    paper_accounts.c.environment == self.environment,
                    paper_accounts.c.account_ref == account_ref,
                )
            ).mappings().one_or_none()
            if account is None:
                raise KeyError(account_ref)
            if order["account_id"] != account["id"] or order["strategy_version"] != account["strategy_version"] or order["client_order_id"] != fill.client_order_id:
                raise ValueError("Fill order does not belong to this account strategy or client identity.")
            existing = conn.execute(
                select(execution_fills).where(
                    execution_fills.c.environment == self.environment,
                    execution_fills.c.broker_execution_id == fill.broker_execution_id,
                )
            ).mappings().one_or_none()
            duplicate = existing is not None
            if duplicate:
                self._verify_duplicate_fill(existing, order_intent_id, fill)
                movement = conn.execute(select(paper_cash_movements).where(
                    paper_cash_movements.c.movement_key == f"FILL:{self.environment}:{fill.broker_execution_id}",
                    paper_cash_movements.c.account_id == account["id"],
                    paper_cash_movements.c.order_intent_id == order_intent_id)).mappings().one_or_none()
                expected_cash = (-1 if order["side"] == Side.BUY.value else 1) * fill.quantity * fill.price - fill.commission
                if movement is None or abs(float(movement["amount"]) - expected_cash) > 1e-8:
                    raise ValueError("ACCOUNTING_INCOMPLETE: existing fill lacks matching account cash evidence; repair forward.")
            elif order["status"] not in {
                OrderState.SUBMITTED.value,
                OrderState.PARTIAL.value,
            }:
                raise ValueError("A paper fill requires a SUBMITTED or PARTIAL order.")
            else:
                trade_session = self._validate_new_local_fill(conn, order, fill, account)
                cumulative = float(order["filled_quantity"] or 0.0) + fill.quantity
                if fill.quantity <= 0.0 or cumulative > float(order["quantity"]) + 1e-8:
                    raise ValueError("Fill quantity is non-positive or exceeds the order quantity.")
                raw_positions = dict(account["positions_json"] or {})
                account_metadata = dict(raw_positions.get("_meta") or {})
                positions = self._decode_positions(raw_positions)
                state_payload = dict(account["accounting_state_json"] or {})
                state = replace(CorporateActionState.from_dict(state_payload),
                    quantities={k: v['quantity'] for k, v in positions.items()})
                if order['side'] == Side.SELL.value and fill.quantity > state.sellable_quantities(trade_session).get(str(order['ticker']), 0.) + 1e-8:
                    raise ValueError('Fill exceeds delivered, available shares.')
                signed_quantity = fill.quantity if order["side"] == Side.BUY.value else -fill.quantity
                applied = apply_fill(
                    quantities={k: v["quantity"] for k, v in positions.items()},
                    average_costs=dict(state_payload.get("average_costs") or {}),
                    basis_status=state.basis_status,
                    ticker=str(order["ticker"]), quantity_change=signed_quantity,
                    price=fill.price, commission=fill.commission,
                )
                positions = {ticker: {"quantity": quantity,
                             "mark_price": fill.price if ticker == order["ticker"] else positions[ticker]["mark_price"]}
                             for ticker, quantity in applied.quantities.items()}
                state_payload["average_costs"] = applied.average_costs
                state_payload['basis_status'] = applied.basis_status
                state_payload["quantities"] = applied.quantities
                state_payload["settled_cash"] = float(account["settled_cash"])
                cash_amount = applied.cash_change
                pending_before = float(
                    conn.execute(
                        select(func.coalesce(func.sum(paper_cash_movements.c.amount), 0.0)).where(
                            paper_cash_movements.c.account_id == account["id"],
                            paper_cash_movements.c.status == "PENDING",
                        )
                    ).scalar_one()
                    or 0.0
                )
                if float(account["available_cash"]) + cash_amount < -1e-6:
                    raise ValueError("Paper buy exceeds available cash after same-cycle sales.")
                inserted = conn.execute(
                    execution_fills.insert().values(
                        order_intent_id=order_intent_id,
                        environment=self.environment,
                        filled_at=_utc_naive(fill.filled_at),
                        quantity=fill.quantity,
                        price=fill.price,
                        commission=fill.commission,
                        implementation_shortfall_bps=fill.implementation_shortfall_bps,
                        broker_execution_id=fill.broker_execution_id,
                        settlement_date=fill.settlement_date,
                    )
                )
                conn.execute(
                    paper_cash_movements.insert().values(
                        movement_key=f"FILL:{self.environment}:{fill.broker_execution_id}",
                        account_id=account["id"],
                        order_intent_id=order_intent_id,
                        amount=cash_amount,
                        trade_date=trade_session,
                        settlement_date=fill.settlement_date,
                        status="PENDING",
                        created_at=_utc_naive(fill.filled_at),
                    )
                )
                pending_after = pending_before + cash_amount
                market_value = sum(
                    item["quantity"] * item["mark_price"] for item in positions.values()
                )
                nav = finite_number(float(account["settled_cash"]) + pending_after + market_value
                                    + self._receivable_total(state_payload)
                                    + self._security_receivable_value(state_payload), "Post-fill NAV", positive=True)
                self._update_account(
                    conn, account,
                        nav=nav,
                        accounting_state_json=state_payload,
                        available_cash=float(account["available_cash"]) + cash_amount,
                        positions_json={
                            **positions,
                            "_meta": {
                                **account_metadata,
                                "total_commission": float(
                                    account_metadata.get("total_commission") or 0.0
                                )
                                + fill.commission,
                            },
                        },
                        updated_at=_utc_naive(fill.filled_at),
                )
                target = (
                    OrderState.FILLED
                    if cumulative >= float(order["quantity"]) - 1e-8
                    else OrderState.PARTIAL
                )
                changed = conn.execute(
                    order_intents.update()
                    .where(order_intents.c.id == order_intent_id,
                           order_intents.c.status == order["status"],
                           order_intents.c.filled_quantity == order["filled_quantity"],
                           order_intents.c.version == order["version"])
                    .values(filled_quantity=cumulative, status=target.value,
                            version=int(order["version"]) + 1)
                )
                if changed.rowcount != 1:
                    raise RuntimeError("Concurrent order fill detected.")
                if int(inserted.inserted_primary_key[0]) <= 0:  # pragma: no cover
                    raise RuntimeError("Fill insert did not return an identifier.")
        return self.get_account(account_ref)

    def settle_due(
        self,
        account_ref: str,
        *,
        session: str,
        settled_at: datetime | None = None,
    ) -> AccountSnapshot:
        now = _utc_naive(settled_at)
        with self.engine.begin() as conn:
            account = conn.execute(
                select(paper_accounts).where(
                    paper_accounts.c.environment == self.environment,
                    paper_accounts.c.account_ref == account_ref,
                )
            ).mappings().one_or_none()
            if account is None:
                raise KeyError(account_ref)
            from execution.validation import validate_execution_clock
            last_settlement = dict(account["accounting_state_json"] or {}).get("last_settlement_session")
            validate_execution_clock(session, _aware_utc(now),
                observation_mode=self._observation_mode(conn, account), last_session=last_settlement)
            due = float(
                conn.execute(
                    select(func.coalesce(func.sum(paper_cash_movements.c.amount), 0.0)).where(
                        paper_cash_movements.c.account_id == account["id"],
                        paper_cash_movements.c.status == "PENDING",
                        paper_cash_movements.c.settlement_date <= session,
                    )
                ).scalar_one()
                or 0.0
            )
            due_count = conn.execute(select(func.count()).select_from(paper_cash_movements).where(
                paper_cash_movements.c.account_id == account["id"],
                paper_cash_movements.c.status == "PENDING",
                paper_cash_movements.c.settlement_date <= session,
            )).scalar_one()
            state_before = replace(CorporateActionState.from_dict(dict(account["accounting_state_json"] or {})), settled_cash=float(account["settled_cash"]))
            pending_total = conn.execute(select(func.coalesce(func.sum(paper_cash_movements.c.amount), 0.)).where(
                paper_cash_movements.c.account_id == account["id"], paper_cash_movements.c.status == "PENDING")).scalar_one()
            recomputed_available = state_before.available_cash(session) + float(pending_total)
            if due_count or last_settlement != session or abs(recomputed_available - float(account["available_cash"])) > 1e-8:
                conn.execute(
                    paper_cash_movements.update()
                    .where(
                        paper_cash_movements.c.account_id == account["id"],
                        paper_cash_movements.c.status == "PENDING",
                        paper_cash_movements.c.settlement_date <= session,
                    )
                    .values(status="SETTLED", settled_at=now)
                )
                remaining = float(
                    conn.execute(
                        select(func.coalesce(func.sum(paper_cash_movements.c.amount), 0.0)).where(
                            paper_cash_movements.c.account_id == account["id"],
                            paper_cash_movements.c.status == "PENDING",
                        )
                    ).scalar_one()
                    or 0.0
                )
                settled_cash = float(account["settled_cash"]) + due
                finite_number(settled_cash, "Settled cash", nonnegative=True)
                state_payload = dict(account["accounting_state_json"] or {})
                state_payload["settled_cash"] = settled_cash
                state_payload["last_settlement_session"] = session
                self._update_account(conn, account, settled_cash=settled_cash,
                    available_cash=CorporateActionState.from_dict(state_payload).available_cash(session) + remaining, accounting_state_json=state_payload, updated_at=now)
        return self.get_account(account_ref)

    def mark_account(
        self, account_ref: str, *, prices: Mapping[str, float], valuation_session: str,
        at: datetime, drawdown_limit: float, daily_loss_limit: float,
        paper_cycle_id: int | None = None, config: Config | None = None,
        connection=None,
    ) -> tuple[AccountSnapshot, str | None, float | None, int | None]:
        marks = {ticker: finite_number(price, f"{ticker} mark", positive=True) for ticker, price in prices.items()}
        calendar = NyseCalendar()
        if not calendar.is_session(valuation_session):
            raise ValueError("Valuation requires an exchange session.")
        policy = replace(config or Config(), portfolio_drawdown_stop=drawdown_limit, daily_loss_halt=daily_loss_limit)
        with (nullcontext(connection) if connection is not None else self.engine.begin()) as conn:
            account = conn.execute(select(paper_accounts).where(
                paper_accounts.c.environment == self.environment,
                paper_accounts.c.account_ref == account_ref,
            )).mappings().one_or_none()
            if account is None:
                raise KeyError(account_ref)
            last = account["last_valuation_session"]
            if last is not None and valuation_session < str(last):
                raise ValueError("Account valuations cannot move backwards in session time.")
            raw_positions = dict(account["positions_json"] or {})
            positions = self._decode_positions(raw_positions)
            missing = set(positions) - set(marks)
            if missing:
                raise ValueError(f"Missing marks for active positions: {', '.join(sorted(missing))}.")
            for ticker, item in positions.items():
                item["mark_price"] = marks[ticker]
            pending = float(conn.execute(select(func.coalesce(func.sum(paper_cash_movements.c.amount), 0.0)).where(
                paper_cash_movements.c.account_id == account["id"], paper_cash_movements.c.status == "PENDING",
            )).scalar_one())
            nav = portfolio_nav(quantities={k: v["quantity"] for k, v in positions.items()}, prices=marks,
                                settled_cash=float(account["settled_cash"]), unsettled_cash=pending,
                                dividend_receivable=self._receivable_total(account["accounting_state_json"]),
                                security_receivables=CorporateActionState.from_dict(dict(account['accounting_state_json'] or {})).security_receivables)
            economic_state = replace(CorporateActionState.from_dict(dict(account['accounting_state_json'] or {})),
                quantities={k: v['quantity'] for k, v in positions.items()}, valuation_prices=marks)
            prior_session = str(calendar.previous_session(valuation_session).date())
            close = conn.execute(select(paper_account_closes).where(
                paper_account_closes.c.account_id == account["id"],
                paper_account_closes.c.session == prior_session,
                paper_account_closes.c.baseline_kind == "CLOSE",
            )).mappings().one_or_none()
            # The funding baseline is explicit and may be used on inception day
            # only. A missing intervening close never falls back to a stale NAV.
            if close is None:
                close = conn.execute(select(paper_account_closes).where(
                    paper_account_closes.c.account_id == account["id"],
                    paper_account_closes.c.session == valuation_session,
                    paper_account_closes.c.baseline_kind == "INCEPTION",
                )).mappings().one_or_none()
            reasons = set(account["halt_reasons_json"] or ())
            legacy = str(account["risk_state"])
            if legacy.endswith("HALTED"):
                reasons.add(legacy)
            basis_valid = self._high_water_basis_is_verified(conn, account)
            assessment = evaluate_account_risk(
                config=policy, nav=nav, high_water=float(account["high_water"]),
                previous_close_nav=float(close["nav"]) if close is not None else None,
                weights={k: quantity * marks[k] / nav for k, quantity in economic_state.valuation_quantities().items()},
                halt_reasons=reasons,
                high_water_verified=basis_valid,
            )
            if not basis_valid:
                assessment = replace(assessment,
                    halt_reasons=tuple(sorted(set(assessment.halt_reasons) | {"VALUATION_HALTED"})),
                    new_halts=tuple(sorted(set(assessment.new_halts) | ({"VALUATION_HALTED"} - reasons))))
            incident_id = None
            trigger = None
            trigger_value = None
            for reason in assessment.new_halts:
                value = assessment.drawdown if reason == "DRAWDOWN_HALTED" else assessment.daily_return
                incident = conn.execute(select(risk_incidents.c.id).where(
                    risk_incidents.c.environment == self.environment,
                    risk_incidents.c.account_ref == account_ref,
                    risk_incidents.c.code == reason, risk_incidents.c.status == "open",
                )).scalar_one_or_none()
                if incident is None:
                    incident = int(conn.execute(risk_incidents.insert().values(
                        created_at=_utc_naive(at), strategy_version=account["strategy_version"],
                        environment=self.environment, account_ref=account_ref, paper_cycle_id=paper_cycle_id,
                        code=reason, severity="CRITICAL", trigger_value=value,
                        details_json={"nav": nav, "high_water": assessment.high_water,
                                      "valuation_session": valuation_session, "triggered_at": _aware_utc(at).isoformat(),
                                      "previous_close_session": prior_session,
                                      "valuation_reasons": list(assessment.valuation_reasons),
                                      "high_water_basis": "VERIFIED" if basis_valid else "HIGH_WATER_BASIS_MISSING"},
                        notification_status="PENDING", notification_attempts=0,
                    )).inserted_primary_key[0])
                trigger, trigger_value, incident_id = reason, value, int(incident)
            if "VALUATION_HALTED" not in assessment.halt_reasons and close is not None and basis_valid:
                unresolved = conn.execute(select(risk_incidents).where(
                    risk_incidents.c.environment == self.environment,
                    risk_incidents.c.account_ref == account_ref,
                    risk_incidents.c.strategy_version == account["strategy_version"],
                    risk_incidents.c.code == "VALUATION_HALTED",
                    risk_incidents.c.status == "open")).mappings().all()
                for incident in unresolved:
                    evidence = {"previous_close_id": close["id"], "previous_close_session": close["session"],
                        "source_snapshot_id": close["source_snapshot_id"], "high_water_close_id": account["high_water_close_id"],
                        "account_version": int(account["version"]) + 1, "risk_epoch": account["risk_epoch"],
                        "valuation_session": valuation_session, "resolved_at": at.isoformat()}
                    conn.execute(risk_incidents.update().where(risk_incidents.c.id == incident["id"],
                        risk_incidents.c.status == "open").values(status="resolved", resolved_at=_utc_naive(at),
                        resolution_note="Exact close and high-water evidence verified by account valuation.",
                        details_json={**dict(incident["details_json"] or {}), "resolution_evidence": evidence}))
            if assessment.drift_state != str(account["drift_state"]):
                conn.execute(risk_incidents.update().where(
                    risk_incidents.c.environment == self.environment, risk_incidents.c.account_ref == account_ref,
                    risk_incidents.c.code.in_(["POSITION_DRIFT_WARNING", "POSITION_DRIFT_REVIEW"]),
                    risk_incidents.c.status == "open",
                ).values(status="resolved", resolved_at=_utc_naive(at), resolution_note="Position drift state changed after valuation."))
                if assessment.drift_state != "NORMAL":
                    code = "POSITION_DRIFT_REVIEW" if assessment.drift_state == "DRIFT_REVIEW" else "POSITION_DRIFT_WARNING"
                    drift_incident = conn.execute(risk_incidents.insert().values(
                        created_at=_utc_naive(at), strategy_version=account["strategy_version"],
                        environment=self.environment, account_ref=account_ref, paper_cycle_id=paper_cycle_id,
                        code=code, severity="HIGH" if assessment.drift_state == "DRIFT_REVIEW" else "WARNING",
                        details_json={"valuation_session": valuation_session, "nav": nav},
                        notification_status="PENDING", notification_attempts=0,
                    ))
                    incident_id = incident_id or int(drift_incident.inserted_primary_key[0])
            self._update_account(conn, account, nav=nav, available_cash=replace(CorporateActionState.from_dict(dict(account["accounting_state_json"] or {})), settled_cash=float(account["settled_cash"])).available_cash(valuation_session) + pending,
                positions_json={**positions, "_meta": dict(raw_positions.get("_meta") or {})},
                accounting_state_json=economic_state.to_dict(),
                high_water=assessment.high_water, risk_state=assessment.state,
                halt_reasons_json=list(assessment.halt_reasons), drift_state=assessment.drift_state,
                last_valuation_session=valuation_session, updated_at=_utc_naive(at))
        return self.get_account(account_ref, connection=connection), trigger, trigger_value, incident_id

    @staticmethod
    def _high_water_basis_is_verified(conn, account) -> bool:
        basis_id = account["high_water_close_id"]
        if basis_id is None:
            return False
        basis = conn.execute(select(paper_account_closes).where(
            paper_account_closes.c.id == basis_id, paper_account_closes.c.account_id == account["id"],
            paper_account_closes.c.baseline_kind.in_(["INCEPTION", "CLOSE"]))).mappings().one_or_none()
        return basis is not None and abs(float(basis["nav"]) - float(account["high_water"])) <= max(1e-8, abs(float(account["high_water"])) * 1e-10)

    def record_session_close(self, account_ref: str, *, session: str,
                             prices: Mapping[str, float], recorded_at: datetime,
                             source_snapshot_id: int | None = None, config: Config | None = None,
                             connection=None) -> int:
        calendar = NyseCalendar()
        schedule = calendar.schedule(session, session)
        if schedule.empty:
            raise ValueError("A formal close requires an exchange session.")
        closed_at = schedule.iloc[0]["market_close"].to_pydatetime()
        if _utc_naive(recorded_at) < _utc_naive(closed_at):
            raise ValueError("A formal close cannot be recorded before the exchange close.")
        marks = {k: finite_number(v, f"{k} close", positive=True) for k, v in prices.items()}
        with (nullcontext(connection) if connection is not None else self.engine.begin()) as conn:
            if source_snapshot_id is not None:
                snapshot = conn.execute(select(dataset_snapshots).where(dataset_snapshots.c.id == source_snapshot_id)).mappings().one()
                self._assert_paper_snapshot_scope(snapshot)
            row = conn.execute(select(paper_accounts).where(paper_accounts.c.environment == self.environment,
                paper_accounts.c.account_ref == account_ref)).mappings().one()
            if row["last_valuation_session"] and str(row["last_valuation_session"]) > session:
                raise ValueError("Cannot infer an earlier close from a later account state.")
            positions = self._decode_positions(row["positions_json"])
            economic_state = replace(CorporateActionState.from_dict(dict(row['accounting_state_json'] or {})),
                quantities={k: v['quantity'] for k, v in positions.items()}, valuation_prices=marks)
            if economic_state.valuation_quantities():
                self.verify_execution_snapshot(source_snapshot_id, session=session, tickers=economic_state.valuation_quantities(),
                    closes=marks, known_at=recorded_at, connection=conn)
            for ticker, position in positions.items():
                position["mark_price"] = marks[ticker]
            pending = float(conn.execute(select(func.coalesce(func.sum(paper_cash_movements.c.amount), 0.0)).where(
                paper_cash_movements.c.account_id == row["id"], paper_cash_movements.c.status == "PENDING",
            )).scalar_one())
            nav = portfolio_nav(quantities={k: v["quantity"] for k, v in positions.items()}, prices=marks,
                settled_cash=float(row["settled_cash"]), unsettled_cash=pending,
                dividend_receivable=self._receivable_total(row["accounting_state_json"]),
                security_receivables=economic_state.security_receivables)
            digest = sha256(json.dumps({"session": session, "nav": nav, "prices": marks,
                "positions": positions, "settled_cash": float(row["settled_cash"]), "unsettled_cash": pending,
                "dividend_receivable": self._receivable_total(row["accounting_state_json"]),
                'security_receivables': [asdict(item) for item in economic_state.security_receivables],
                "source_snapshot_id": source_snapshot_id}, sort_keys=True, allow_nan=False).encode()).hexdigest()
            existing = conn.execute(select(paper_account_closes).where(paper_account_closes.c.account_id == row["id"],
                paper_account_closes.c.session == session,
                paper_account_closes.c.baseline_kind == "CLOSE")).mappings().one_or_none()
            if existing is not None:
                if existing["input_hash"] == digest:
                    return int(existing["id"])
                else:
                    raise ValueError("Formal close already exists with different immutable inputs.")
            inserted = conn.execute(paper_account_closes.insert().values(account_id=row["id"], session=session,
                nav=nav, account_version=int(row["version"]) + 1, closed_at=_utc_naive(closed_at),
                recorded_at=_utc_naive(recorded_at), source_snapshot_id=source_snapshot_id,
                input_hash=digest, baseline_kind="CLOSE"))
            close_id = int(inserted.inserted_primary_key[0])
            # Only this committed exchange-close observation may advance HWM.
            high_water = max(float(row["high_water"]), nav)
            basis_valid = self._high_water_basis_is_verified(conn, row)
            updated_positions = {ticker: {**position, "mark_price": marks[ticker]}
                                 for ticker, position in positions.items()}
            self._update_account(conn, row, nav=nav, high_water=high_water,
                high_water_close_id=(close_id if nav >= float(row["high_water"]) else row["high_water_close_id"]) if basis_valid else None,
                positions_json={**updated_positions, "_meta": dict(row["positions_json"] or {}).get("_meta", {})},
                last_valuation_session=session, updated_at=_utc_naive(recorded_at))
            policy = config or Config(strategy_version=str(row["strategy_version"]))
            self.mark_account(account_ref, prices=marks, valuation_session=session, at=recorded_at,
                drawdown_limit=policy.portfolio_drawdown_stop, daily_loss_limit=policy.daily_loss_halt,
                config=policy, connection=conn)
            self.ensure_account_liquidation(account_ref, prices=marks, at=recorded_at, config=policy, source_snapshot_id=source_snapshot_id, connection=conn)
            final_version = conn.execute(select(paper_accounts.c.version).where(paper_accounts.c.id == row["id"])).scalar_one()
            conn.execute(paper_account_closes.update().where(paper_account_closes.c.id == close_id).values(account_version=final_version))
            return close_id

    def process_corporate_actions(self, account_ref: str, *, actions, session: str, at: datetime,
                                  source_snapshot_id: int | None = None, phase: str = "OPEN",
                                  valuation_prices: Mapping[str, float] | None = None,
                                  preopen_receivable_prices: Mapping[str, float] | None = None,
                                  config: Config | None = None, cash_substitutions=(), connection=None) -> AccountSnapshot:
        """Post entitlements and confirmed payments with an immutable journal."""
        from execution.validation import validate_execution_clock
        validate_execution_clock(session, at)
        if phase == 'CLOSE':
            close_time = NyseCalendar().schedule(session, session).iloc[0]['market_close'].to_pydatetime()
            if _utc_naive(at) < _utc_naive(close_time):
                raise ValueError('Security delivery and payment close processing cannot precede the NYSE close.')
        actions = tuple(actions)
        with (nullcontext(connection) if connection is not None else self.engine.begin()) as conn:
            if source_snapshot_id is not None:
                snapshot = conn.execute(select(dataset_snapshots).where(dataset_snapshots.c.id == source_snapshot_id)).mappings().one()
                self._assert_paper_snapshot_scope(snapshot)
            row = conn.execute(select(paper_accounts).where(paper_accounts.c.environment == self.environment,
                paper_accounts.c.account_ref == account_ref)).mappings().one()
            raw = dict(row["positions_json"] or {})
            positions = self._decode_positions(raw)
            state = CorporateActionState.from_dict(dict(row["accounting_state_json"] or {}))
            validate_execution_clock(session, at, observation_mode=self._observation_mode(conn, row),
                                     last_session=state.last_session)
            if state.account_ref is not None and state.account_ref != account_ref:
                raise ValueError('Accounting state belongs to a different account.')
            state = replace(state, quantities={k: v["quantity"] for k, v in positions.items()},
                            settled_cash=float(row["settled_cash"]), account_ref=account_ref)
            updated = apply_corporate_actions(state, actions, session, phase=phase)
            updated = apply_security_cash_substitution(updated, cash_substitutions, session, phase=phase)
            marks = ({k: finite_number(v, f'{k} action mark', positive=True) for k, v in valuation_prices.items()}
                     if valuation_prices is not None else {k: v['mark_price'] for k, v in positions.items()})
            if preopen_receivable_prices is not None:
                if phase != "OPEN" or valuation_prices is not None:
                    raise ValueError("Signal receivable marks apply only before the opening quote.")
                for item in state.security_receivables:
                    ticker = item.recipient_ticker
                    marks[ticker] = finite_number(preopen_receivable_prices.get(ticker),
                                                  f"{ticker} receivable close", positive=True)
            # A new security has no inherited mark. Never infer its price from
            # the parent distribution value or a later delivery quotation.
            if updated.security_receivables or updated.security_deliveries:
                self._security_receivable_value(updated.to_dict(), marks)
            updated = replace(updated, valuation_prices=marks)
            if updated == state:
                return self.get_account(account_ref, connection=connection)
            cash_change = updated.settled_cash - state.settled_cash
            receivable_change = updated.dividend_receivable - state.dividend_receivable
            quantities_delta = {ticker: updated.quantities.get(ticker, 0) - state.quantities.get(ticker, 0)
                                for ticker in set(updated.quantities) | set(state.quantities)}
            before_keys = set(state.applied_actions)
            new_keys = set(updated.applied_actions) - before_keys
            paid_keys = {item.action_key for item in state.receivables} - {item.action_key for item in updated.receivables}
            paid_keys.update(action.action_key for action in actions
                if action.action_key in new_keys and action.action_type == "dividend"
                and action.payment_date is not None and action.payment_source
                and (str(action.payment_date.date()) < session or (str(action.payment_date.date()) == session and phase == "CLOSE"))
                and state.quantities.get(action.ticker, 0) > 0 and action.status == "active")
            event_keys = [(key, "EX_DATE") for key in sorted(new_keys)] + [(key, "PAYMENT") for key in sorted(paid_keys)]
            old_deliveries = {(item.action_key, item.delivery_date, item.quantity) for item in state.security_deliveries}
            event_keys += [(item.action_key, 'DELIVERY') for item in updated.security_deliveries
                          if (item.action_key, item.delivery_date, item.quantity) not in old_deliveries]
            old_cash = {item.event_id for item in state.security_cash_substitutions}
            cash_revisions = {item.event_id: item.revision_hash for item in updated.security_cash_substitutions
                              if item.event_id not in old_cash}
            event_keys += [(key, 'CASH_SUBSTITUTION') for key in sorted(cash_revisions)]
            # One transaction may contain several actions; financial deltas are
            # recorded once so the journal can rebuild the account independently.
            for index, (key, phase) in enumerate(event_keys):
                revision = cash_revisions.get(key, updated.applied_actions.get(key, state.applied_actions.get(key, "")))
                payload = {"account_version": int(row["version"]) + 1,
                           "source_snapshot_id": source_snapshot_id,
                           "quantities_delta": quantities_delta if index == 0 else {},
                           "settled_cash_change": cash_change if index == 0 else 0.0,
                           "receivable_change": receivable_change if index == 0 else 0.0,
                           'state_before': state.to_dict(),
                           "state_after": updated.to_dict()}
                conn.execute(paper_account_actions.insert().values(account_id=row["id"], action_key=key,
                    phase=phase, revision_hash=revision, session=session, payload_json=payload, recorded_at=_utc_naive(at)))
            next_positions = {}
            for ticker, quantity in updated.quantities.items():
                old = positions.get(ticker)
                # Splits adjust the stale mark inversely until the session's
                # raw quote arrives; a dividend leaves the mark unchanged.
                if valuation_prices is not None or (old is None and ticker in marks):
                    mark = finite_number(marks.get(ticker), f'{ticker} action mark', positive=True)
                elif old is not None:
                    split = any(action.ticker == ticker and action.action_type == 'split'
                                and action.action_key in new_keys for action in actions)
                    mark = old['mark_price'] * old['quantity'] / quantity if split else old['mark_price']
                else:
                    raise ValueError(f'Missing mark price for delivered security {ticker}.')
                next_positions[ticker] = {"quantity": quantity, "mark_price": mark}
            pending = float(conn.execute(select(func.coalesce(func.sum(paper_cash_movements.c.amount), 0.0)).where(
                paper_cash_movements.c.account_id == row["id"], paper_cash_movements.c.status == "PENDING",
            )).scalar_one())
            nav = portfolio_nav(quantities=updated.quantities,
                prices={**marks, **{k: v["mark_price"] for k, v in next_positions.items()}}, settled_cash=updated.settled_cash,
                unsettled_cash=pending, dividend_receivable=updated.dividend_receivable,
                security_receivables=updated.security_receivables)
            self._update_account(conn, row, positions_json={**next_positions, "_meta": raw.get("_meta", {})},
                accounting_state_json=updated.to_dict(), settled_cash=updated.settled_cash,
                available_cash=updated.available_cash(session) + pending, nav=nav, updated_at=_utc_naive(at))
            if config is not None:
                current_marks = {**marks, **{k: v['mark_price'] for k, v in next_positions.items()}}
                self.mark_account(account_ref, prices=current_marks, valuation_session=session, at=at,
                    drawdown_limit=config.portfolio_drawdown_stop, daily_loss_limit=config.daily_loss_halt,
                    config=config, connection=conn)
                self.ensure_account_liquidation(account_ref, prices=current_marks, at=at, config=config,
                    source_snapshot_id=source_snapshot_id, connection=conn)
        return self.get_account(account_ref, connection=connection)

    def open_order_ids(self, *, paper_cycle_id: int | None = None) -> tuple[str, ...]:
        stmt = select(order_intents.c.client_order_id).where(
            order_intents.c.environment == self.environment,
            order_intents.c.status.in_(
                [OrderState.SUBMITTED.value, OrderState.PARTIAL.value]
            ),
        )
        if paper_cycle_id is not None:
            stmt = stmt.where(order_intents.c.paper_cycle_id == paper_cycle_id)
        with self.engine.connect() as conn:
            return tuple(str(value) for value in conn.execute(stmt).scalars())

    def save_reconciliation(
        self,
        *,
        account_ref: str,
        nav: float,
        result: ReconciliationResult,
        paper_cycle_id: int | None = None,
        liquidation_batch_id: int | None = None,
    ) -> int:
        details = asdict(result)
        if result.reconciled_at is not None:
            details["reconciled_at"] = result.reconciled_at.isoformat()
        with self.engine.begin() as conn:
            inserted = conn.execute(
                reconciliations.insert().values(
                    environment=self.environment,
                    account_ref=account_ref,
                    paper_cycle_id=paper_cycle_id,
                    liquidation_batch_id=liquidation_batch_id,
                    status="matched" if result.matched else "locked",
                    nav=nav,
                    difference_value=result.difference_value,
                    details_json=details,
                )
            )
            return int(inserted.inserted_primary_key[0])

    def record_incident(
        self,
        *,
        strategy_version: str,
        code: str,
        severity: str,
        trigger_value: float | None,
        details: Mapping[str, object],
        account_ref: str | None = None,
        paper_cycle_id: int | None = None,
        reconciliation_id: int | None = None,
        order_intent_id: int | None = None,
    ) -> int:
        """Persist before notification; identical open incidents are reused."""
        with self.engine.begin() as conn:
            existing = conn.execute(
                select(risk_incidents.c.id).where(
                    risk_incidents.c.strategy_version == strategy_version,
                    risk_incidents.c.environment == self.environment,
                    risk_incidents.c.account_ref.is_(account_ref)
                    if account_ref is None
                    else risk_incidents.c.account_ref == account_ref,
                    risk_incidents.c.paper_cycle_id.is_(paper_cycle_id)
                    if paper_cycle_id is None
                    else risk_incidents.c.paper_cycle_id == paper_cycle_id,
                    risk_incidents.c.order_intent_id.is_(order_intent_id)
                    if order_intent_id is None
                    else risk_incidents.c.order_intent_id == order_intent_id,
                    risk_incidents.c.code == code,
                    risk_incidents.c.status == "open",
                )
            ).scalar_one_or_none()
            if existing is not None:
                return int(existing)
            inserted = conn.execute(
                risk_incidents.insert().values(
                    strategy_version=strategy_version,
                    environment=self.environment,
                    account_ref=account_ref,
                    paper_cycle_id=paper_cycle_id,
                    reconciliation_id=reconciliation_id,
                    order_intent_id=order_intent_id,
                    code=code,
                    severity=severity,
                    trigger_value=trigger_value,
                    details_json=dict(details),
                    notification_status="PENDING",
                    notification_attempts=0,
                )
            )
            return int(inserted.inserted_primary_key[0])

    @staticmethod
    def _notification(row) -> IncidentNotification:
        return IncidentNotification(incident_id=int(row["id"]), code=str(row["code"]),
            severity=str(row["severity"]), strategy_version=str(row["strategy_version"]),
            account_ref=str(row["account_ref"]) if row["account_ref"] else None,
            details=dict(row["details_json"] or {}), attempts=int(row["notification_attempts"] or 0))

    def _notification_filters(self, now, *, account_ref=None, strategy_version=None):
        filters = [risk_incidents.c.environment == self.environment,
            risk_incidents.c.notification_status.in_(["PENDING", "FAILED"]),
            risk_incidents.c.notification_attempts < 5,
            or_(risk_incidents.c.notification_next_attempt_at.is_(None), risk_incidents.c.notification_next_attempt_at <= now),
            or_(risk_incidents.c.notification_claimed_until.is_(None), risk_incidents.c.notification_claimed_until <= now)]
        if account_ref is not None:
            filters.append(risk_incidents.c.account_ref == account_ref)
        if strategy_version is not None:
            filters.append(risk_incidents.c.strategy_version == strategy_version)
        return filters

    def pending_notifications(self, *, limit: int = 20, account_ref=None, strategy_version=None) -> tuple[IncidentNotification, ...]:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with self.engine.connect() as conn:
            rows = conn.execute(select(risk_incidents).where(
                *self._notification_filters(now, account_ref=account_ref, strategy_version=strategy_version),
            ).order_by(case((risk_incidents.c.severity == "CRITICAL", 0),
                (risk_incidents.c.severity == "HIGH", 1), else_=2), risk_incidents.c.id).limit(limit)).mappings().all()
        return tuple(self._notification(row) for row in rows)

    def claim_notifications(self, *, claim_token: str, limit: int = 20,
                            account_ref=None, strategy_version=None) -> tuple[IncidentNotification, ...]:
        if not claim_token.strip():
            raise ValueError("Notification claim token is required.")
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        candidates = self.pending_notifications(limit=limit, account_ref=account_ref, strategy_version=strategy_version)
        claimed = []
        with self.engine.begin() as conn:
            for incident in candidates:
                changed = conn.execute(risk_incidents.update().where(risk_incidents.c.id == incident.incident_id,
                    *self._notification_filters(now, account_ref=account_ref, strategy_version=strategy_version)
                ).values(notification_claim_token=claim_token, notification_claimed_until=now + timedelta(minutes=5)))
                if changed.rowcount == 1:
                    current = conn.execute(select(risk_incidents).where(
                        risk_incidents.c.id == incident.incident_id)).mappings().one()
                    claimed.append(self._notification(current))
        return tuple(claimed)

    def mark_notification_sent(self, incident_id: int, request_id: str, *, claim_token: str | None = None) -> None:
        with self.engine.begin() as conn:
            conn.execute(risk_incidents.update().where(risk_incidents.c.id == incident_id,
                risk_incidents.c.notification_claim_token == claim_token,
                risk_incidents.c.notification_status.in_(["PENDING", "FAILED"])).values(
                notification_status="SENT", notification_request_id=request_id,
                notification_attempts=risk_incidents.c.notification_attempts + 1,
                notification_last_error=None, notification_claim_token=None, notification_claimed_until=None))

    def mark_notification_failed(self, incident_id: int, error: str, *, claim_token: str | None = None) -> None:
        with self.engine.begin() as conn:
            row = conn.execute(select(risk_incidents).where(risk_incidents.c.id == incident_id,
                risk_incidents.c.notification_claim_token == claim_token)).mappings().one_or_none()
            if row is None:
                return
            attempts = int(row["notification_attempts"] or 0) + 1
            conn.execute(risk_incidents.update().where(risk_incidents.c.id == incident_id,
                risk_incidents.c.notification_claim_token == claim_token).values(
                notification_status="FAILED", notification_attempts=attempts,
                notification_last_error=error[:500], notification_claim_token=None,
                notification_claimed_until=None,
                notification_next_attempt_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=min(60, 2 ** attempts))))

    def authorize_risk_recovery(
        self,
        *,
        account_ref: str,
        reconciliation_id: int,
        authorized_by: str,
        note: str,
        at: datetime | None = None,
        reasons: Sequence[str] | None = None,
    ) -> AccountSnapshot:
        if not authorized_by.strip() or not note.strip():
            raise ValueError("Risk recovery requires an operator and explanation.")
        effective_at = at or datetime.now(timezone.utc)
        if effective_at.tzinfo is None or effective_at.utcoffset() is None:
            raise ValueError("Risk recovery timestamp must include a UTC offset.")
        now = _utc_naive(effective_at)
        calendar = NyseCalendar()
        with self.engine.begin() as conn:
            account = conn.execute(
                select(paper_accounts).where(
                    paper_accounts.c.environment == self.environment,
                    paper_accounts.c.account_ref == account_ref,
                )
            ).mappings().one_or_none()
            if account is None:
                raise KeyError(account_ref)
            risk_state = str(account["risk_state"])
            selected = set(reasons or (risk_state,))
            active_reasons = set(account["halt_reasons_json"] or ()) | {risk_state}
            if not selected or not selected <= {"DRAWDOWN_HALTED", "DAILY_LOSS_HALTED", "RECONCILIATION_HALTED"} or not selected <= active_reasons:
                raise ValueError("Recovery must explicitly select active financial halt reasons.")
            risk_state = "DRAWDOWN_HALTED" if "DRAWDOWN_HALTED" in selected else sorted(selected)[0]
            incidents = {}
            for selected_reason in sorted(selected):
                incident = conn.execute(select(risk_incidents).where(
                    risk_incidents.c.environment == self.environment,
                    risk_incidents.c.account_ref == account_ref,
                    risk_incidents.c.strategy_version == account["strategy_version"],
                    risk_incidents.c.code == selected_reason,
                    risk_incidents.c.status == "open",
                ).order_by(risk_incidents.c.id.desc()).limit(1)).mappings().one_or_none()
                if incident is None:
                    raise ValueError("Risk recovery requires the persisted trigger incident.")
                trigger_session = str(dict(incident["details_json"] or {}).get("valuation_session") or "")
                if not trigger_session:
                    raise ValueError("Risk incident is missing its trigger session.")
                if selected_reason == "DRAWDOWN_HALTED":
                    earliest = calendar.next_month_end_session(trigger_session).date()
                    if (self._decode_positions(account["positions_json"]) or
                        CorporateActionState.from_dict(dict(account['accounting_state_json'] or {})).security_receivables):
                        raise ValueError("Drawdown recovery requires a fully liquidated account.")
                elif selected_reason == "DAILY_LOSS_HALTED":
                    earliest = calendar.next_session(trigger_session).date()
                else:
                    earliest = effective_at.astimezone(NEW_YORK).date()
                if effective_at.astimezone(NEW_YORK).date() < earliest:
                    raise ValueError(f"Risk recovery is not eligible before {earliest.isoformat()}.")
                incidents[selected_reason] = incident
            incident = incidents[risk_state]
            unfinished = tuple(
                conn.execute(
                    select(order_intents.c.client_order_id).where(
                        order_intents.c.environment == self.environment,
                        order_intents.c.account_id == account["id"],
                        order_intents.c.status.in_(
                            [
                                OrderState.DRAFT.value,
                                OrderState.APPROVED.value,
                                OrderState.SUBMITTED.value,
                                OrderState.PARTIAL.value,
                            ]
                        ),
                    )
                ).scalars()
            )
            if unfinished:
                raise ValueError("Risk recovery requires no unfinished orders.")
            reconciliation = conn.execute(
                select(reconciliations).where(
                    reconciliations.c.id == reconciliation_id,
                    reconciliations.c.environment == self.environment,
                    reconciliations.c.account_ref == account_ref,
                    reconciliations.c.status == "matched",
                )
            ).mappings().one_or_none()
            if reconciliation is None:
                raise ValueError("Risk recovery requires a matched reconciliation.")
            reconciled_raw = dict(reconciliation["details_json"] or {}).get(
                "reconciled_at"
            )
            try:
                reconciled_at = datetime.fromisoformat(str(reconciled_raw))
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "Risk recovery reconciliation lacks a trustworthy timestamp."
                ) from exc
            if reconciled_at.tzinfo is None or reconciled_at.utcoffset() is None:
                raise ValueError("Risk recovery reconciliation timestamp must be timezone-aware.")
            if reconciled_at.astimezone(NEW_YORK).date() != effective_at.astimezone(NEW_YORK).date():
                raise ValueError("Risk recovery requires a same-session reconciliation.")
            if effective_at.astimezone(timezone.utc) < reconciled_at.astimezone(
                timezone.utc
            ):
                raise ValueError("Risk recovery cannot predate its reconciliation.")
            if reconciled_at.astimezone(timezone.utc) < _aware_utc(account["updated_at"]):
                raise ValueError("Risk recovery requires reconciliation of the latest account state.")
            reconciled_version = dict(reconciliation["details_json"] or {}).get("account_version")
            if reconciled_version != int(account["version"]):
                raise ValueError("Risk recovery requires reconciliation of the latest account version.")
            remaining_reasons = set(account["halt_reasons_json"] or ()) - selected
            account_updates: dict[str, object] = {
                "risk_state": risk_state_projection(remaining_reasons, str(account["drift_state"])),
                "halt_reasons_json": sorted(remaining_reasons),
                "updated_at": now,
                "version": int(account["version"]) + 1,
            }
            if risk_state == "DRAWDOWN_HALTED":
                recovery_session = effective_at.astimezone(NEW_YORK).date().isoformat()
                close = conn.execute(select(paper_account_closes).where(
                    paper_account_closes.c.account_id == account["id"], paper_account_closes.c.session == recovery_session,
                    paper_account_closes.c.baseline_kind == "CLOSE")).mappings().one_or_none()
                if close is None or _aware_utc(close["closed_at"]) > effective_at:
                    raise ValueError("Drawdown recovery requires the eligible month's formal close before reconciliation and approval.")
                if _aware_utc(close["recorded_at"]) > reconciled_at:
                    raise ValueError("Recovery reconciliation must follow the formal close.")
                account_updates["high_water"] = float(close["nav"])
                account_updates["high_water_close_id"] = int(close["id"])
                account_updates["risk_epoch"] = int(account["risk_epoch"]) + 1
            result = conn.execute(
                paper_accounts.update()
                .where(
                    paper_accounts.c.id == account["id"],
                    paper_accounts.c.risk_state == account["risk_state"],
                    paper_accounts.c.version == account["version"],
                )
                .values(**account_updates)
            )
            if result.rowcount != 1:
                raise RuntimeError("Concurrent risk-state change detected.")
            conn.execute(
                risk_incidents.update()
                .where(
                    risk_incidents.c.account_ref == account_ref,
                    risk_incidents.c.environment == self.environment,
                    risk_incidents.c.code.in_(selected),
                    risk_incidents.c.status == "open",
                )
                .values(
                    status="resolved",
                    resolved_at=now,
                    reconciliation_id=reconciliation_id,
                    resolution_note=note.strip(),
                    recovery_authorized_by=authorized_by.strip(),
                    recovery_authorized_at=now,
                )
            )
        return self.get_account(account_ref)
