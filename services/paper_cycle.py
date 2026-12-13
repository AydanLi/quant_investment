from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timezone
from hashlib import sha256
from typing import Callable, Mapping
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import Engine

from config.settings import Config
from data.calendar import NyseCalendar
from execution.accounting import CorporateActionState
from execution.adapters import InMemoryPaperBroker
from execution.models import (
    AccountSnapshot,
    BrokerPosition,
    BrokerEnvironment,
    ExecutionFill,
    OrderIntent,
    OrderState,
    Quote,
    Side,
)
from execution.oms import OrderManagementSystem, reconcile_account
from execution.budget import price_order, ExecutionBlocked
from execution.validation import finite_number
from execution.pretrade import PreTradeVerification, verify_replay_pre_open
from services.models import PaperCycleStatus, SignalDecision, StoredSignalDecision
from services.pushover import send_pushover, flush_notifications
from risk.controls import requires_sell_only
from storage.repositories.execution import ExecutionRepository
from storage.repositories.signals import SignalRepository
from storage.repositories.governance import GovernanceRepository
from storage.repositories.trusted_data import TrustedMarketDataRepository
from research.runtime import assert_runtime_matches


NEW_YORK = ZoneInfo("America/New_York")


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Paper execution timestamp must include a UTC offset.")
    return value


def _valuation_tickers(account: AccountSnapshot) -> set[str]:
    state = CorporateActionState.from_dict(account.accounting_state)
    return set(account.positions) | {item.recipient_ticker for item in state.security_receivables}


@dataclass(frozen=True)
class PaperCycleResult:
    decision_id: int
    paper_cycle_id: int
    status: PaperCycleStatus
    account: AccountSnapshot
    order_states: Mapping[str, str]
    reconciliation_id: int | None = None


class PaperCycle:
    """One-user, restart-safe REPLAY_OPEN workflow backed only by SQLite."""

    def __init__(
        self,
        config: Config,
        *,
        engine: Engine,
        account_ref: str = "local-paper",
        notifier: Callable[[str, str], str] = send_pushover,
        calendar: NyseCalendar | None = None,
    ) -> None:
        self.config = config
        self.account_ref = account_ref
        self.signals = SignalRepository(engine=engine)
        self.execution = ExecutionRepository(engine=engine, environment="PAPER")
        self.notifier = notifier
        self.calendar = calendar or NyseCalendar()

    @staticmethod
    def _liquidation_allowed(account: AccountSnapshot) -> bool:
        reasons = set(account.halt_reasons) | {account.risk_state}
        return "DRAWDOWN_HALTED" in reasons and not reasons & {"RECONCILIATION_HALTED", "EXECUTION_HALTED"}

    def _economic_use(self) -> str:
        from sqlalchemy import select
        from storage.schema import paper_accounts
        with self.execution.engine.connect() as connection:
            account = connection.execute(select(paper_accounts).where(
                paper_accounts.c.account_ref == self.account_ref,
                paper_accounts.c.environment == 'PAPER')).mappings().one()
            mode = self.execution._observation_mode(connection, account)
        return 'PROSPECTIVE' if mode == 'PROSPECTIVE' else 'LOCAL_REPLAY'

    def _assert_runtime(self, decision: SignalDecision) -> None:
        if decision.account_ref != self.account_ref:
            raise ValueError("Signal decision belongs to a different paper account.")
        manifest = GovernanceRepository(engine=self.execution.engine).load_frozen_runtime(decision.strategy_version)
        assert_runtime_matches(self.config, manifest)
        if decision.runtime_hash != manifest.runtime_hash:
            raise ValueError("Decision runtime identity does not match the frozen execution policy.")
        if (decision.signal_cutoff_time_et != self.config.signal_cutoff_time_et
                or decision.approval_deadline_time_et != self.config.approval_deadline_time_et):
            raise ValueError("Signal timing differs from the frozen execution policy.")
        if set(decision.target_weights) - set(self.config.universe) - {self.config.synthetic_cash_asset}:
            raise ValueError("Signal targets are outside the frozen universe.")
        # A current execution snapshot cannot replace the signal's information set.
        self.execution.verify_known_snapshot(
            decision.dataset_snapshot_id,
            known_at=datetime.fromisoformat(decision.generated_at),
        )

    def _preflight_open(self, stored, intents, account, prices, at, *, source_snapshot_id, order_type="REPLAY_OPEN"):
        """Validate the remaining basket before any simulated order is submitted."""
        fills = {}
        cash = account.available_cash
        for intent in sorted(intents, key=lambda item: item.side == Side.BUY):
            if intent.state == OrderState.FILLED:
                continue
            if intent.state not in {OrderState.APPROVED, OrderState.SUBMITTED, OrderState.PARTIAL}:
                raise ValueError("Every remaining replay order must be approved and executable.")
            if intent.ticker not in prices:
                raise ValueError(f"Missing open for order {intent.ticker}.")
            try:
                planned = price_order(self.config, ticker=intent.ticker, side=intent.side.value,
                                      quantity=intent.remaining_quantity, reference_price=prices[intent.ticker],
                                      risk_off=stored.decision.regime == "risk_off",
                                      adv=stored.median_daily_dollar_volume.get(intent.ticker, 0.))
            except ExecutionBlocked:
                self.execution.terminate_batch(self.account_ref, target="MISSED", reason="OPEN_LIQUIDITY_BLOCKED",
                    actor="execution_policy", at=at, paper_cycle_id=stored.paper_cycle_id)
                raise
            cash += planned.signed_cash_flow
            if cash < -1e-6:
                self._record_incident(stored, code="OPEN_BUDGET_EXCEEDED", severity="HIGH",
                                      details={"ticker": intent.ticker, "cash_shortfall": -cash})
                self.execution.terminate_batch(self.account_ref, target="MISSED", reason="OPEN_BUDGET_EXCEEDED",
                    actor="execution_policy", at=at, paper_cycle_id=stored.paper_cycle_id)
                raise ValueError("Open replay basket exceeds available cash; no new fills were applied.")
            fills[intent.client_order_id] = planned
        self.execution.freeze_replay_inputs(stored.paper_cycle_id, account=account,
                                            order_type=order_type, prices=prices, at=at, source_snapshot_id=source_snapshot_id)
        return fills

    def initialize_account(
        self,
        *,
        strategy_version: str,
        initial_cash: float | None = None,
        at: datetime | None = None,
        observation_mode: str = "HISTORICAL_REPLAY",
        execution_snapshot_id: int | None = None,
    ) -> AccountSnapshot:
        from sqlalchemy import select
        from data.economic_view import load_economic_view
        from data.usage import require_execution_scope
        from storage.schema import dataset_snapshots

        governance = GovernanceRepository(engine=self.execution.engine)
        manifest = governance.load_frozen_runtime(strategy_version)
        assert_runtime_matches(self.config, manifest)
        current_id = manifest.dataset_snapshot_id if execution_snapshot_id is None else execution_snapshot_id
        prospective = observation_mode == "PROSPECTIVE"
        now = datetime.now(timezone.utc)
        # Verify the publication before starting either clock. The historical
        # baseline can be restated, but it cannot serve as execution evidence.
        with self.execution.engine.connect() as conn:
            snapshot = conn.execute(select(dataset_snapshots).where(
                dataset_snapshots.c.id == current_id)).mappings().one_or_none()
        if snapshot is None:
            raise ValueError("Unknown initialization snapshot.")
        require_execution_scope(snapshot)
        if prospective:
            expected = str(self.calendar.latest_completed_session(pd.Timestamp(now)).date())
            if (snapshot["quality_json"] or {}).get("latest_session") != expected:
                raise ValueError("Prospective observation requires a current session snapshot.")
            self.execution.verify_known_snapshot(current_id, known_at=now)
        view = load_economic_view(
            TrustedMarketDataRepository(engine=self.execution.engine), current_id,
            use="PROSPECTIVE" if prospective else "LOCAL_REPLAY",
            known_at=now if prospective else None, account_ref=self.account_ref,
        )
        require_execution_scope(view.binding)
        require_execution_scope(view.primary.metadata)
        # Readiness requires the clock. Its update is provisional until funding,
        # inception close and validation have succeeded on this same connection.
        with self.execution.engine.begin() as conn:
            governance.start_local_sim_clock(strategy_version, connection=conn)
            self.signals._require_local_sim_ready(
                conn, strategy_version=strategy_version, dataset_snapshot_id=current_id,
            )
            account = self.execution.initialize_account(
                account_ref=self.account_ref, strategy_version=strategy_version,
                initial_cash=float(self.config.initial_capital if initial_cash is None else initial_cash),
                at=at, connection=conn,
            )
            governance.start_validation_run(
                strategy_version, account_ref=self.account_ref, environment="PAPER",
                execution_model="REPLAY_OPEN", observation_mode=observation_mode, connection=conn,
            )
            return account

    def _action_view(self, source_snapshot_id: int, at: datetime):
        from data.economic_view import load_economic_view
        economic_use = self._economic_use()
        # Replay uses the bound evidence clock; its simulated execution time
        # does not claim that later-collected evidence was known prospectively.
        return load_economic_view(TrustedMarketDataRepository(engine=self.execution.engine),
            source_snapshot_id, known_at=None if economic_use == "LOCAL_REPLAY" else at,
            use=economic_use, account_ref=self.account_ref)

    def process_actions(self, *, session: str, at: datetime, source_snapshot_id: int,
                        require_current_coverage: bool = True, phase: str = "OPEN") -> AccountSnapshot:
        if require_current_coverage:
            self.execution.verify_execution_snapshot(source_snapshot_id, session=session,
                tickers=_valuation_tickers(self.execution.get_account(self.account_ref)))
        else:
            self.execution.verify_known_snapshot(source_snapshot_id, known_at=at)
        view = self._action_view(source_snapshot_id, at)
        payload = view.primary
        field = 'Open' if phase == 'OPEN' else 'Close'
        marks = {ticker: float(frame.loc[pd.Timestamp(session), field]) for ticker, frame in payload.bars.items()
                 if pd.Timestamp(session) in frame.index}
        return self.execution.process_corporate_actions(
            self.account_ref, actions=payload.actions, session=session, at=at,
            source_snapshot_id=source_snapshot_id,
            phase=phase, valuation_prices=(marks if marks or require_current_coverage else None), config=self.config,
            cash_substitutions=view.cash_substitutions,
        )

    def record_close(self, *, session: str, prices: Mapping[str, float], at: datetime,
                     source_snapshot_id: int | None = None) -> int:
        now = _aware(at)
        prices = {ticker: finite_number(value, f"{ticker} close", positive=True) for ticker, value in prices.items()}
        if source_snapshot_id is not None:
            self.execution.verify_execution_snapshot(source_snapshot_id, session=session,
                tickers=_valuation_tickers(self.execution.get_account(self.account_ref)), closes=prices, known_at=now)
        view = self._action_view(source_snapshot_id, now) if source_snapshot_id is not None else None
        with self.execution.engine.begin() as conn:
            if view is not None:
                self.execution.process_corporate_actions(self.account_ref, actions=view.primary.actions,
                    session=session, at=now, source_snapshot_id=source_snapshot_id, phase="CLOSE", valuation_prices=prices,
                    config=self.config, cash_substitutions=view.cash_substitutions, connection=conn)
            return self.execution.record_session_close(self.account_ref, session=session, prices=prices,
                recorded_at=now, source_snapshot_id=source_snapshot_id, config=self.config, connection=conn)

    def persist_decision(
        self,
        decision: SignalDecision,
        *,
        recorded_at: datetime | None = None,
    ) -> StoredSignalDecision:
        self._assert_runtime(decision)
        persisted = self.signals.save_decision(
            decision, environment="PAPER", paper_recorded_at=recorded_at or datetime.now(timezone.utc),
        )
        stored = self.signals.get_stored_decision(int(persisted.decision_id))
        if stored.cycle_status == PaperCycleStatus.MISSED:
            self._record_incident(
                stored,
                code="PAPER_DECISION_MISSED",
                severity="HIGH",
                details={"reason": stored.missed_reason or "DECISION_AFTER_0925_ET"},
            )
        return stored

    def _record_incident(
        self,
        stored: StoredSignalDecision,
        *,
        code: str,
        severity: str,
        details: Mapping[str, object],
        trigger_value: float | None = None,
        reconciliation_id: int | None = None,
        order_intent_id: int | None = None,
    ) -> int:
        return self.execution.record_incident(
            strategy_version=stored.decision.strategy_version,
            code=code,
            severity=severity,
            trigger_value=trigger_value,
            details=details,
            account_ref=self.account_ref,
            paper_cycle_id=stored.paper_cycle_id,
            reconciliation_id=reconciliation_id,
            order_intent_id=order_intent_id,
        )

    def flush_notifications(self) -> Mapping[int, str]:
        return flush_notifications(self.execution, notifier=self.notifier,
            account_ref=self.account_ref, strategy_version=self.config.strategy_version)

    def _miss(self, stored: StoredSignalDecision, *, reason: str, at: datetime) -> None:
        self.signals.transition_cycle(
            stored.paper_cycle_id,
            PaperCycleStatus.MISSED,
            expected=(PaperCycleStatus.PENDING, PaperCycleStatus.DRAFTED),
            at=at,
            missed_reason=reason,
        )
        self.execution.mark_cycle_orders_missed(stored.paper_cycle_id)
        self._record_incident(
            stored,
            code="PAPER_APPROVAL_MISSED",
            severity="HIGH",
            details={"reason": reason, "deadline": stored.approval_deadline.isoformat()},
        )

    def _create_liquidation_drafts(self, stored, *, account, prices, at, replace_terminal=False, source_snapshot_id=None):
        batch_id = self.execution.ensure_account_liquidation(self.account_ref, prices=prices,
            at=_aware(at), config=self.config, source_snapshot_id=source_snapshot_id)
        return tuple(order.client_order_id for order in self.execution.list_intents(liquidation_batch_id=batch_id)) if batch_id else ()

    def redraft_liquidation(self, decision_id: int, *, reference_prices, requested_by, reason, requested_at):
        batches = self.execution.list_liquidation_batches(self.account_ref)
        if not batches:
            raise ValueError("No account liquidation batch exists.")
        return self.redraft_account_liquidation(int(batches[-1]["id"]), reference_prices=reference_prices,
            requested_by=requested_by, reason=reason, requested_at=requested_at)

    def _halt_cycle(self, stored: StoredSignalDecision, *, account: AccountSnapshot,
                    prices: Mapping[str, float], at: datetime, source_snapshot_id: int | None = None) -> PaperCycleResult:
        with self.execution.engine.begin() as conn:
            self.execution.terminate_batch(self.account_ref, target="HALTED", reason="INDEPENDENT_ACCOUNT_RISK_LOCK",
                at=_aware(at), actor="risk_policy", paper_cycle_id=stored.paper_cycle_id, connection=conn)
            self.execution.ensure_account_liquidation(self.account_ref, prices=prices,
                at=at, config=self.config, source_snapshot_id=source_snapshot_id, connection=conn)
        account = self.execution.get_account(self.account_ref)
        intents = self.execution.list_intents(paper_cycle_id=stored.paper_cycle_id)
        return PaperCycleResult(int(stored.decision.decision_id), stored.paper_cycle_id, PaperCycleStatus.HALTED,
            account, {item.client_order_id: item.state.value for item in intents})

    def _reconcile_cycle(
        self,
        stored: StoredSignalDecision,
        *,
        mark_prices: Mapping[str, float],
        at: datetime,
        order_type: str | None = None,
    ) -> tuple[AccountSnapshot, int, bool]:
        expected = self.execution.expected_account_from_cycle(
            account_ref=self.account_ref,
            paper_cycle_id=stored.paper_cycle_id,
            mark_prices=mark_prices,
            at=at,
            order_type=order_type,
        )
        actual = self.execution.get_account(self.account_ref)
        result = reconcile_account(
            account=actual,
            expected_account=expected,
            expected_total_commission=expected.total_commission,
            open_order_ids=self.execution.open_order_ids(
                paper_cycle_id=stored.paper_cycle_id
            ),
            reconciled_at=at,
        )
        reconciliation_id = self.execution.save_reconciliation(
            account_ref=self.account_ref,
            nav=actual.nav,
            result=result,
            paper_cycle_id=stored.paper_cycle_id,
        )
        if not result.matched:
            self._record_incident(
                stored,
                code="PAPER_RECONCILIATION_LOCK",
                severity="CRITICAL",
                reconciliation_id=reconciliation_id,
                details={"reasons": list(result.reasons)},
            )
        return actual, reconciliation_id, result.matched

    def draft_orders(
        self,
        decision_id: int,
        *,
        reference_prices: Mapping[str, float],
        median_daily_dollar_volume: Mapping[str, float],
        verified_at: datetime,
        source_snapshot_id: int | None = None,
    ) -> tuple[str, ...]:
        stored = self.signals.get_stored_decision(decision_id)
        now = _aware(verified_at)
        self._assert_runtime(stored.decision)
        if stored.cycle_status == PaperCycleStatus.DRAFTED:
            return tuple(item.client_order_id for item in self.execution.list_intents(paper_cycle_id=stored.paper_cycle_id))
        if stored.cycle_status == PaperCycleStatus.MISSED:
            raise ValueError("Paper cycle is MISSED and cannot create orders.")
        if now.astimezone(timezone.utc) >= stored.approval_deadline.astimezone(timezone.utc):
            self._miss(stored, reason="DRAFT_AFTER_0925_ET", at=now)
            raise ValueError("REPLAY_OPEN draft deadline is 09:25 ET.")
        if now.astimezone(NEW_YORK).date().isoformat() != stored.decision.next_rebalance_session:
            raise ValueError("Draft must be created on the T+1 execution session.")
        if now < max(stored.cycle_updated_at, datetime.fromisoformat(stored.decision.generated_at)):
            raise ValueError("Draft cannot precede signal generation or cycle recording.")
        # A second pre-open snapshot may add action evidence but cannot change
        # the signal's pricing basis. Reject mismatches before account writes.
        stored.verify_references(reference_prices, median_daily_dollar_volume)
        reference_prices = stored.reference_prices
        median_daily_dollar_volume = stored.median_daily_dollar_volume
        source_snapshot_id = source_snapshot_id or stored.decision.dataset_snapshot_id
        self.execution.verify_known_snapshot(source_snapshot_id, known_at=now)
        view = self._action_view(source_snapshot_id, now)
        self.execution.process_corporate_actions(
            self.account_ref, actions=view.primary.actions, session=stored.decision.next_rebalance_session,
            at=now, source_snapshot_id=source_snapshot_id, config=self.config,
            preopen_receivable_prices=reference_prices, cash_substitutions=view.cash_substitutions,
        )
        account = self.execution.settle_due(
            self.account_ref,
            session=stored.decision.next_rebalance_session,
            settled_at=now,
        )
        try:
            account, _trigger, _trigger_value, _incident_id = self.execution.mark_account(
                self.account_ref,
                prices=reference_prices,
                valuation_session=stored.decision.next_rebalance_session,
                at=now,
                drawdown_limit=self.config.portfolio_drawdown_stop,
                daily_loss_limit=self.config.daily_loss_halt,
                config=self.config,
                paper_cycle_id=stored.paper_cycle_id,
            )
        except Exception as exc:
            self._record_incident(
                stored,
                code="PAPER_REFERENCE_MARK_FAILED",
                severity="HIGH",
                details={"error": str(exc)},
            )
            raise
        if set(account.halt_reasons) & {"RECONCILIATION_HALTED", "EXECUTION_HALTED"}:
            self._halt_cycle(stored, account=account, prices=reference_prices, at=now)
            raise ValueError("Paper account has an independent execution lock.")
        sell_only = requires_sell_only(account, decision_risk_state=stored.decision.risk_state)
        required = set(account.positions) if sell_only else set(account.positions) | set(stored.decision.target_weights)
        quotes = {
            ticker: Quote(ticker, float(price), float(price), now)
            for ticker, price in reference_prices.items()
            if ticker in required and float(price) > 0.0
        }
        verification = verify_replay_pre_open(decision=stored.decision, verified_at=now,
            account=account, reference_prices=reference_prices, synthetic_cash_asset=self.config.synthetic_cash_asset,
            sell_only=sell_only)
        broker = InMemoryPaperBroker(account, quotes)
        oms = OrderManagementSystem(
            self.config, broker, repository=self.execution
        )
        drafts = oms.create_drafts(
            stored.decision,
            quotes=quotes,
            median_daily_dollar_volume=median_daily_dollar_volume,
            account=account,
            verification=verification,
            paper_cycle_id=stored.paper_cycle_id,
            execution_model="REPLAY_OPEN",
        )
        self.signals.transition_cycle(
            stored.paper_cycle_id,
            PaperCycleStatus.DRAFTED,
            expected=(PaperCycleStatus.PENDING, PaperCycleStatus.DRAFTED),
            at=now,
        )
        return tuple(intent.client_order_id for intent in drafts)

    def approve(self, decision_id: int, *, approved_by: str, approved_at: datetime) -> tuple[str, ...]:
        stored = self.signals.get_stored_decision(decision_id)
        self._assert_runtime(stored.decision)
        return self.execution.approve_batch(self.account_ref, approved_by=approved_by,
            at=_aware(approved_at), deadline=stored.approval_deadline, paper_cycle_id=stored.paper_cycle_id)

    def cancel_batch(self, *, decision_id: int | None = None, liquidation_batch_id: int | None = None,
                     requested_by: str, reason: str, at: datetime) -> tuple[str, ...]:
        cycle_id = self.signals.get_stored_decision(decision_id).paper_cycle_id if decision_id is not None else None
        with self.execution.engine.begin() as conn:
            canceled = self.execution.terminate_batch(self.account_ref, target="CANCELED", reason=reason,
                actor=requested_by, at=_aware(at), paper_cycle_id=cycle_id,
                liquidation_batch_id=liquidation_batch_id, connection=conn)
            if cycle_id is not None:
                account = self.execution.get_account(self.account_ref, connection=conn)
                self.execution.ensure_account_liquidation(self.account_ref,
                    prices={ticker: position.mark_price for ticker, position in account.positions.items()},
                    at=at, config=self.config, connection=conn)
            return canceled

    def expire_batch(self, *, decision_id: int | None = None, liquidation_batch_id: int | None = None,
                     at: datetime) -> tuple[str, ...]:
        now = _aware(at)
        if decision_id is not None:
            stored = self.signals.get_stored_decision(decision_id)
            cycle_id, status = stored.paper_cycle_id, stored.cycle_status.value
            session, deadline = stored.decision.next_rebalance_session, stored.approval_deadline
        else:
            batch = self._account_liquidation_batch(liquidation_batch_id)
            cycle_id, status = None, batch["status"]
            session = batch["execution_session"]
            deadline = batch["approval_deadline"].replace(tzinfo=timezone.utc)
        expires_at = deadline if status in {"PENDING", "DRAFTED"} else self.calendar.schedule(session, session).iloc[0]["market_close"].to_pydatetime()
        if now < expires_at:
            raise ValueError("Execution batch has not reached its expiry boundary.")
        return self.execution.terminate_batch(self.account_ref, target="MISSED", reason="OPERATIONAL_EXPIRY",
            actor="expiry_policy", at=now, paper_cycle_id=cycle_id, liquidation_batch_id=liquidation_batch_id)

    def _account_liquidation_batch(self, batch_id: int):
        batch = next((row for row in self.execution.list_liquidation_batches(self.account_ref)
                      if row["id"] == batch_id), None)
        if batch is None:
            raise ValueError("Liquidation batch does not belong to this account.")
        manifest = GovernanceRepository(engine=self.execution.engine).load_frozen_runtime(batch["strategy_version"])
        assert_runtime_matches(self.config, manifest)
        if batch["runtime_hash"] != manifest.runtime_hash:
            raise ValueError("Liquidation runtime identity differs from the approved strategy.")
        return batch

    def approve_account_liquidation(self, batch_id: int, *, approved_by: str, approved_at: datetime):
        batch = self._account_liquidation_batch(batch_id)
        account = self.execution.get_account(self.account_ref)
        if not self._liquidation_allowed(account):
            raise ValueError("Only a trusted drawdown-halted account may approve liquidation.")
        intents = self.execution.list_intents(liquidation_batch_id=batch_id)
        if any("LIQUIDITY_EVIDENCE_OR_CAPACITY_BLOCKED" in order.notes for order in intents):
            raise ValueError("Liquidation requires 60 completed sessions of trusted ADV and sufficient capacity.")
        remaining = {order.ticker: order.remaining_quantity for order in intents
                     if order.state not in {OrderState.FILLED, OrderState.CANCELED, OrderState.MISSED}}
        holdings = {ticker: position.quantity for ticker, position in account.positions.items()}
        if remaining and (set(remaining) != set(holdings) or any(abs(qty - holdings[ticker]) > 1e-8 for ticker, qty in remaining.items())):
            raise ValueError("Liquidation drafts no longer match current holdings.")
        return self.execution.approve_batch(self.account_ref, approved_by=approved_by, at=_aware(approved_at),
            deadline=batch["approval_deadline"].replace(tzinfo=timezone.utc), liquidation_batch_id=batch_id)

    def approve_liquidation(self, decision_id: int, *, approved_by: str, approved_at: datetime):
        batches = self.execution.list_liquidation_batches(self.account_ref)
        if not batches:
            raise ValueError("No account liquidation batch exists.")
        return self.approve_account_liquidation(int(batches[-1]["id"]), approved_by=approved_by, approved_at=approved_at)

    def redraft_account_liquidation(self, batch_id: int, *, reference_prices, requested_by, reason, requested_at,
                                   source_snapshot_id: int | None = None):
        batch = self._account_liquidation_batch(batch_id)
        now = _aware(requested_at)
        if not requested_by.strip() or not reason.strip():
            raise ValueError("Liquidation redraft requires an operator and explanation.")
        latest = self.execution.list_liquidation_batches(self.account_ref)[-1]
        if latest["id"] != batch_id or batch["status"] == "COMPLETED":
            raise ValueError("Only the latest unfinished liquidation may be redrafted.")
        if source_snapshot_id is not None:
            self.execution.verify_known_snapshot(source_snapshot_id, known_at=now)
        with self.execution.engine.begin() as conn:
            self.execution.terminate_batch(self.account_ref, target="CANCELED", reason=reason,
                at=now, actor=requested_by, liquidation_batch_id=batch_id, connection=conn)
            new_id = self.execution.ensure_account_liquidation(self.account_ref, prices=reference_prices,
                at=now, config=self.config, source_snapshot_id=source_snapshot_id, connection=conn)
            self.execution._batch_event(conn, account_id=batch["account_id"], operation="REDRAFT", before=batch["status"],
                after="DRAFTED" if new_id else "CANCELED", at=now, actor=requested_by, reason=reason,
                liquidation_batch_id=new_id or batch_id)
        return tuple(order.client_order_id for order in self.execution.list_intents(liquidation_batch_id=new_id)) if new_id else ()

    def materialize_account_liquidation(self, batch_id: int, *, open_prices, published_at,
                                       source_snapshot_id: int):
        batch = self._account_liquidation_batch(batch_id)
        now = _aware(published_at)
        session = str(batch["execution_session"])
        if now.astimezone(NEW_YORK).date().isoformat() != session or now.astimezone(NEW_YORK).time().replace(tzinfo=None) < time(9, 30):
            raise ValueError("Liquidation replay requires its scheduled session at or after the open.")
        if batch["status"] not in {"APPROVED", "COMPLETED"}:
            raise ValueError("Liquidation batch must be approved before replay.")
        intents = self.execution.list_intents(liquidation_batch_id=batch_id)
        required = _valuation_tickers(self.execution.get_account(self.account_ref))
        self.execution.verify_execution_snapshot(source_snapshot_id, session=session,
            tickers=required | {order.ticker for order in intents}, opens=open_prices)
        self.execution.freeze_liquidation_inputs(self.account_ref, batch_id=batch_id,
            prices=open_prices, source_snapshot_id=source_snapshot_id, at=now)
        self.process_actions(session=session, at=now, source_snapshot_id=source_snapshot_id)
        account = self.execution.settle_due(self.account_ref, session=session, settled_at=now)
        account, *_ = self.execution.mark_account(self.account_ref, prices=open_prices,
            valuation_session=session, at=now, drawdown_limit=self.config.portfolio_drawdown_stop,
            daily_loss_limit=self.config.daily_loss_halt, config=self.config)
        if set(account.halt_reasons) & {"RECONCILIATION_HALTED", "EXECUTION_HALTED"}:
            raise ValueError("An independent account lock prevents liquidation execution.")
        remaining = {order.ticker: order.remaining_quantity for order in intents if order.state != OrderState.FILLED}
        from dataclasses import replace
        sellable = replace(CorporateActionState.from_dict(account.accounting_state),
            quantities={k: v.quantity for k, v in account.positions.items()}).sellable_quantities(session)
        if any(qty > sellable.get(ticker, 0.) + 1e-8 for ticker, qty in remaining.items()):
            self.execution.terminate_batch(self.account_ref, target="CANCELED", reason="HOLDINGS_CHANGED_AFTER_APPROVAL",
                at=now, actor="execution_policy", liquidation_batch_id=batch_id)
            raise ValueError("Approved liquidation quantities differ from current holdings; redraft and approve again.")
        try:
            plans = {order.client_order_id: price_order(self.config, ticker=order.ticker, side="SELL",
                     quantity=order.remaining_quantity, reference_price=open_prices[order.ticker],
                     risk_off=True, adv=order.quantity * order.limit_price / order.adv_fraction if order.adv_fraction > 0 else 0)
                     for order in intents if order.state != OrderState.FILLED}
        except ExecutionBlocked:
            self.execution.terminate_batch(self.account_ref, target="MISSED", reason="OPEN_LIQUIDITY_BLOCKED",
                actor="execution_policy", at=now, liquidation_batch_id=batch_id)
            raise
        oms = OrderManagementSystem(self.config, InMemoryPaperBroker(account,
            {ticker: Quote(ticker, price, price, now) for ticker, price in open_prices.items()}), repository=self.execution)
        for order in intents:
            if order.state == OrderState.FILLED:
                continue
            if order.state == OrderState.APPROVED:
                order = oms.submit(order.client_order_id)
            plan = plans[order.client_order_id]
            key = sha256(f"{order.client_order_id}|{order.remaining_quantity:.12f}|{plan.price:.12f}".encode()).hexdigest()
            fill = ExecutionFill(order.client_order_id, f"liquidation-{key}", now,
                order.remaining_quantity, plan.price, plan.commission,
                (plan.slippage + plan.impact) / (plan.quantity * plan.reference_price) * 10000,
                str(self.calendar.next_session(session).date()))
            oms.record_fill(order.client_order_id, fill, account_ref=self.account_ref)
        self.execution.mark_account(self.account_ref, prices=open_prices, valuation_session=session, at=now,
            drawdown_limit=self.config.portfolio_drawdown_stop, daily_loss_limit=self.config.daily_loss_halt, config=self.config)
        expected = self.execution.expected_account_from_cycle(account_ref=self.account_ref,
            liquidation_batch_id=batch_id, mark_prices=open_prices, at=now)
        actual = self.execution.get_account(self.account_ref)
        result = reconcile_account(account=actual, expected_account=expected,
            expected_total_commission=expected.total_commission, reconciled_at=now)
        reconciliation_id = self.execution.save_reconciliation(account_ref=self.account_ref, nav=actual.nav,
            result=result, liquidation_batch_id=batch_id)
        if not result.matched:
            self.execution.set_account_risk_state(self.account_ref, "RECONCILIATION_HALTED", at=now)
            raise ValueError("Liquidation reconciliation failed; account locked.")
        self.execution.complete_liquidation(self.account_ref, batch_id=batch_id, at=now)
        self.execution.ensure_account_liquidation(self.account_ref, prices=open_prices, at=now,
            config=self.config, source_snapshot_id=source_snapshot_id)
        return {"batch_id": batch_id, "status": "COMPLETED", "reconciliation_id": reconciliation_id,
                "account": self.execution.get_account(self.account_ref)}

    def materialize_liquidation_open(self, decision_id: int, *, open_prices, published_at, source_snapshot_id=None):
        batches = self.execution.list_liquidation_batches(self.account_ref)
        if not batches:
            raise ValueError("No account liquidation batch exists.")
        result = self.materialize_account_liquidation(int(batches[-1]["id"]), open_prices=open_prices,
            published_at=published_at, source_snapshot_id=source_snapshot_id)
        stored = self.signals.get_stored_decision(decision_id)
        return PaperCycleResult(decision_id, stored.paper_cycle_id, PaperCycleStatus.HALTED,
            result["account"], {order.client_order_id: order.state.value for order in
                self.execution.list_intents(liquidation_batch_id=int(batches[-1]["id"]))}, result["reconciliation_id"])

    def materialize_open(
        self,
        decision_id: int,
        *,
        open_prices: Mapping[str, float],
        published_at: datetime,
        source_snapshot_id: int | None = None,
    ) -> PaperCycleResult:
        stored = self.signals.get_stored_decision(decision_id)
        now = _aware(published_at)
        self._assert_runtime(stored.decision)
        local = now.astimezone(NEW_YORK)
        if local.date().isoformat() != stored.decision.next_rebalance_session:
            raise ValueError("Open prices belong to the wrong execution session.")
        if local.time().replace(tzinfo=None) < time(9, 30):
            raise ValueError("Open prices cannot be materialized before 09:30 ET.")
        required = _valuation_tickers(self.execution.get_account(self.account_ref)) - {self.config.synthetic_cash_asset}
        if stored.cycle_status == PaperCycleStatus.COMPLETED:
            required |= set(stored.decision.target_weights) - {self.config.synthetic_cash_asset}
        self.execution.verify_execution_snapshot(source_snapshot_id, session=stored.decision.next_rebalance_session,
            tickers=required, opens=open_prices)
        frozen_tickers = self.execution.frozen_replay_tickers(stored.paper_cycle_id)
        if frozen_tickers is not None:
            self.execution.verify_frozen_replay_inputs(stored.paper_cycle_id,
                order_type="REPLAY_OPEN",
                prices={ticker: value for ticker, value in open_prices.items() if ticker in frozen_tickers},
                source_snapshot_id=source_snapshot_id)
        if stored.cycle_status == PaperCycleStatus.HALTED:
            account = self.execution.get_account(self.account_ref)
            return self._halt_cycle(stored, account=account, prices=open_prices, at=now)
        if stored.cycle_status == PaperCycleStatus.COMPLETED:
            self._preflight_open(stored, self.execution.list_intents(paper_cycle_id=stored.paper_cycle_id),
                self.execution.get_account(self.account_ref), open_prices, now, source_snapshot_id=source_snapshot_id)
            account, reconciliation_id, matched = self._reconcile_cycle(
                stored, mark_prices=open_prices, at=now
            )
            if not matched:
                account = self.execution.set_account_risk_state(
                    self.account_ref, "RECONCILIATION_HALTED", at=now
                )
                halted = self._halt_cycle(stored, account=account, prices=open_prices, at=now)
                return PaperCycleResult(
                    decision_id=halted.decision_id,
                    paper_cycle_id=halted.paper_cycle_id,
                    status=halted.status,
                    account=halted.account,
                    order_states=halted.order_states,
                    reconciliation_id=reconciliation_id,
                )
            intents = self.execution.list_intents(paper_cycle_id=stored.paper_cycle_id)
            return PaperCycleResult(
                decision_id=decision_id,
                paper_cycle_id=stored.paper_cycle_id,
                status=PaperCycleStatus.COMPLETED,
                account=account,
                order_states={item.client_order_id: item.state.value for item in intents},
                reconciliation_id=reconciliation_id,
            )
        if stored.cycle_status not in {
            PaperCycleStatus.APPROVED,
            PaperCycleStatus.FILLED,
            PaperCycleStatus.RECONCILED,
        }:
            raise ValueError("Paper cycle must be approved before open replay.")
        self.process_actions(session=stored.decision.next_rebalance_session, at=now, source_snapshot_id=source_snapshot_id)
        account = self.execution.settle_due(
            self.account_ref,
            session=stored.decision.next_rebalance_session,
            settled_at=now,
        )
        try:
            account, _trigger, _trigger_value, _incident_id = self.execution.mark_account(
                self.account_ref,
                prices=open_prices,
                valuation_session=stored.decision.next_rebalance_session,
                at=now,
                drawdown_limit=self.config.portfolio_drawdown_stop,
                daily_loss_limit=self.config.daily_loss_halt,
                config=self.config,
                paper_cycle_id=stored.paper_cycle_id,
            )
        except Exception as exc:
            self._record_incident(
                stored,
                code="PAPER_MARK_FAILED",
                severity="HIGH",
                details={"error": str(exc)},
            )
            raise
        hard_locks = set(account.halt_reasons) & {"RECONCILIATION_HALTED", "EXECUTION_HALTED"}
        if hard_locks:
            return self._halt_cycle(stored, account=account, prices=open_prices, at=now)
        sell_only = requires_sell_only(account, decision_risk_state=stored.decision.risk_state)
        if sell_only:
            self.execution.restrict_batch_to_sells(self.account_ref, paper_cycle_id=stored.paper_cycle_id, at=now)
            account = self.execution.get_account(self.account_ref)
        if sell_only:
            # A prohibited buy must not make an approved risk-reducing sale
            # depend on that asset's unavailable quote or liquidity evidence.
            input_tickers = set(frozen_tickers) if frozen_tickers is not None else required | {
                order.ticker for order in self.execution.list_intents(paper_cycle_id=stored.paper_cycle_id)
                if order.side == Side.SELL
            }
            open_prices = {ticker: value for ticker, value in open_prices.items() if ticker in input_tickers}
        else:
            required |= set(stored.decision.target_weights) - {self.config.synthetic_cash_asset}
        open_prices = {ticker: finite_number(value, f"{ticker} open", positive=True)
                       for ticker, value in open_prices.items()}
        self.execution.verify_execution_snapshot(source_snapshot_id, session=stored.decision.next_rebalance_session,
            tickers=required, opens=open_prices)
        quotes = {
            ticker: Quote(ticker, float(price), float(price), now)
            for ticker, price in open_prices.items()
        }
        oms = OrderManagementSystem(
            self.config,
            InMemoryPaperBroker(account, quotes),
            repository=self.execution,
        )
        intents = self.execution.list_intents(paper_cycle_id=stored.paper_cycle_id)
        intents = tuple(sorted((item for item in intents if item.state not in
            {OrderState.CANCELED, OrderState.MISSED, OrderState.REJECTED}), key=lambda item: item.side == Side.BUY))
        baseline = next((item.account_before for item in intents if item.account_before), None)
        if baseline is not None:
            approved_actions = dict(dict(baseline.get("accounting_state") or {}).get("applied_actions") or {})
            current_actions = dict(account.accounting_state.get("applied_actions") or {})
            if current_actions != approved_actions:
                self.execution.cancel_cycle_orders(stored.paper_cycle_id)
                self.signals.transition_cycle(stored.paper_cycle_id, PaperCycleStatus.MISSED,
                    expected=(PaperCycleStatus.APPROVED,), at=now, missed_reason="CORPORATE_ACTIONS_CHANGED_AFTER_APPROVAL")
                self._record_incident(stored, code="CORPORATE_ACTIONS_CHANGED_AFTER_APPROVAL", severity="HIGH",
                    details={"source_snapshot_id": source_snapshot_id, "reason": "Approved quantities require a new decision and approval."})
                raise ValueError("Corporate actions changed after approval; no replay orders were filled.")
        self.execution.verify_execution_snapshot(source_snapshot_id, session=stored.decision.next_rebalance_session,
            tickers={item.ticker for item in intents}, opens=open_prices)
        planned_fills = self._preflight_open(stored, intents, account, open_prices, now, source_snapshot_id=source_snapshot_id)
        settlement_date = str(
            self.calendar.next_session(pd.Timestamp(stored.decision.next_rebalance_session)).date()
        )
        for intent in intents:
            if intent.state == OrderState.FILLED:
                continue
            try:
                if intent.state == OrderState.APPROVED:
                    intent = oms.submit(intent.client_order_id)
                if intent.state not in {OrderState.SUBMITTED, OrderState.PARTIAL}:
                    continue
                if intent.ticker not in open_prices:
                    raise ValueError(f"Missing open for order {intent.ticker}.")
                quantity = intent.remaining_quantity
                planned = planned_fills[intent.client_order_id]
                price = planned.price
                commission = planned.commission
                directional_bps = (planned.slippage + planned.impact) / (quantity * planned.reference_price) * 10000
                execution_key = sha256(
                    f"{intent.client_order_id}|{quantity:.12f}|{price:.12f}".encode("utf-8")
                ).hexdigest()
                fill = ExecutionFill(
                    client_order_id=intent.client_order_id,
                    broker_execution_id=f"replay-{execution_key}",
                    filled_at=now.astimezone(timezone.utc),
                    quantity=quantity,
                    price=price,
                    commission=commission,
                    implementation_shortfall_bps=directional_bps,
                    settlement_date=settlement_date,
                )
                oms.record_fill(
                    intent.client_order_id,
                    fill,
                    account_ref=self.account_ref,
                )
            except Exception as exc:
                self._record_incident(
                    stored,
                    code="PAPER_FILL_FAILED",
                    severity="HIGH",
                    order_intent_id=self.execution.get_intent_id(intent.client_order_id),
                    details={"ticker": intent.ticker, "error": str(exc)},
                )
                raise
        if sell_only:
            # Finish the interrupted monthly batch before reserving its residual
            # holdings for a new, separately approved drawdown liquidation.
            with self.execution.engine.begin() as conn:
                self.execution.terminate_batch(self.account_ref, target="CANCELED", reason="RISK_REDUCTION_ONLY",
                    at=now, actor="risk_policy", paper_cycle_id=stored.paper_cycle_id, connection=conn)
                self.execution.ensure_account_liquidation(self.account_ref, prices=open_prices,
                    at=now, config=self.config, connection=conn)
            account, reconciliation_id, matched = self._reconcile_cycle(stored, mark_prices=open_prices, at=now)
            if not matched:
                account = self.execution.set_account_risk_state(self.account_ref, "RECONCILIATION_HALTED", at=now)
            return PaperCycleResult(decision_id, stored.paper_cycle_id, PaperCycleStatus.CANCELED, account,
                {order.client_order_id: order.state.value for order in self.execution.list_intents(paper_cycle_id=stored.paper_cycle_id)},
                reconciliation_id)
        self.signals.transition_cycle(
            stored.paper_cycle_id,
            PaperCycleStatus.FILLED,
            expected=(PaperCycleStatus.APPROVED, PaperCycleStatus.FILLED),
            at=now,
        )
        account, _trigger, _trigger_value, _incident_id = self.execution.mark_account(
            self.account_ref,
            prices=open_prices,
            valuation_session=stored.decision.next_rebalance_session,
            at=now,
            drawdown_limit=self.config.portfolio_drawdown_stop,
            daily_loss_limit=self.config.daily_loss_halt,
            config=self.config,
            paper_cycle_id=stored.paper_cycle_id,
        )
        account, reconciliation_id, reconciliation_matched = self._reconcile_cycle(
            stored, mark_prices=open_prices, at=now
        )
        if account.risk_state not in {"NORMAL", "WARNING", "DRIFT_REVIEW"}:
            halted = self._halt_cycle(stored, account=account, prices=open_prices, at=now)
            return PaperCycleResult(
                decision_id=halted.decision_id,
                paper_cycle_id=halted.paper_cycle_id,
                status=halted.status,
                account=halted.account,
                order_states=halted.order_states,
                reconciliation_id=reconciliation_id,
            )
        if not reconciliation_matched:
            account = self.execution.set_account_risk_state(
                self.account_ref, "RECONCILIATION_HALTED", at=now
            )
            halted = self._halt_cycle(stored, account=account, prices=open_prices, at=now)
            return PaperCycleResult(
                decision_id=halted.decision_id,
                paper_cycle_id=halted.paper_cycle_id,
                status=halted.status,
                account=halted.account,
                order_states=halted.order_states,
                reconciliation_id=reconciliation_id,
            )
        else:
            self.signals.transition_cycle(
                stored.paper_cycle_id,
                PaperCycleStatus.RECONCILED,
                expected=(PaperCycleStatus.FILLED, PaperCycleStatus.RECONCILED),
                at=now,
            )
            self.signals.transition_cycle(
                stored.paper_cycle_id,
                PaperCycleStatus.COMPLETED,
                expected=(PaperCycleStatus.RECONCILED, PaperCycleStatus.COMPLETED),
                at=now,
            )
            self.signals.mark_executed(decision_id, at=now)
            status = PaperCycleStatus.COMPLETED
        final_intents = self.execution.list_intents(paper_cycle_id=stored.paper_cycle_id)
        return PaperCycleResult(
            decision_id=decision_id,
            paper_cycle_id=stored.paper_cycle_id,
            status=status,
            account=account,
            order_states={item.client_order_id: item.state.value for item in final_intents},
            reconciliation_id=reconciliation_id,
        )

    def settle(self, *, session: str, at: datetime | None = None) -> AccountSnapshot:
        return self.execution.settle_due(
            self.account_ref, session=session, settled_at=at
        )

    def reconcile_halted_account(
        self,
        decision_id: int,
        *,
        prices: Mapping[str, float],
        at: datetime,
        source_snapshot_id: int | None = None,
    ) -> PaperCycleResult:
        stored = self.signals.get_stored_decision(decision_id)
        if stored.cycle_status not in {PaperCycleStatus.HALTED, PaperCycleStatus.CANCELED}:
            raise ValueError("Halt reconciliation requires a halted or risk-canceled paper cycle.")
        account = self.execution.get_account(self.account_ref)
        if not set(account.halt_reasons) & {"DRAWDOWN_HALTED", "DAILY_LOSS_HALTED", "RECONCILIATION_HALTED"}:
            raise ValueError("Account has no recoverable risk halt.")
        now = _aware(at)
        session = now.astimezone(NEW_YORK).date().isoformat()
        prices = {ticker: finite_number(price, f"{ticker} reconciliation mark", positive=True)
                  for ticker, price in prices.items()}
        if source_snapshot_id is not None:
            phase = "CLOSE" if account.accounting_state.get("last_session") == session and account.accounting_state.get("last_phase") == "CLOSE" else "OPEN"
            self.process_actions(session=session, at=now, source_snapshot_id=source_snapshot_id, phase=phase)
        elif account.accounting_state.get("last_session") != session:
            raise ValueError("Process a current-session execution snapshot before halt reconciliation.")
        account, _trigger, _trigger_value, _incident_id = self.execution.mark_account(
            self.account_ref,
            prices=prices,
            valuation_session=session,
            at=now,
            drawdown_limit=self.config.portfolio_drawdown_stop,
            daily_loss_limit=self.config.daily_loss_halt,
            config=self.config,
            paper_cycle_id=stored.paper_cycle_id,
        )
        batches = self.execution.list_liquidation_batches(self.account_ref)
        if batches:
            result = self.reconcile_account_state(liquidation_batch_id=int(batches[-1]["id"]),
                prices=prices, at=now, source_snapshot_id=source_snapshot_id)
            return PaperCycleResult(decision_id, stored.paper_cycle_id, stored.cycle_status,
                result["account"], {}, result["reconciliation_id"])
        order_type = None
        account, reconciliation_id, _matched = self._reconcile_cycle(
            stored,
            mark_prices=prices,
            at=now,
            order_type=order_type,
        )
        intents = self.execution.list_intents(paper_cycle_id=stored.paper_cycle_id)
        return PaperCycleResult(
            decision_id=decision_id,
            paper_cycle_id=stored.paper_cycle_id,
            status=PaperCycleStatus.HALTED,
            account=account,
            order_states={
                intent.client_order_id: intent.state.value for intent in intents
            },
            reconciliation_id=reconciliation_id,
        )

    def reconcile_account_state(self, *, prices, at: datetime, source_snapshot_id: int,
                                decision_id: int | None = None, liquidation_batch_id: int | None = None):
        now = _aware(at)
        session = now.astimezone(NEW_YORK).date().isoformat()
        account = self.execution.get_account(self.account_ref)
        phase = "CLOSE" if account.accounting_state.get("last_session") == session and account.accounting_state.get("last_phase") == "CLOSE" else "OPEN"
        self.process_actions(session=session, at=now, source_snapshot_id=source_snapshot_id, phase=phase)
        cycle_id = self.signals.get_stored_decision(decision_id).paper_cycle_id if decision_id is not None else None
        if liquidation_batch_id is not None:
            self._account_liquidation_batch(liquidation_batch_id)
        self.execution.mark_account(self.account_ref, prices=prices, valuation_session=session, at=now,
            drawdown_limit=self.config.portfolio_drawdown_stop, daily_loss_limit=self.config.daily_loss_halt, config=self.config)
        expected = self.execution.expected_account_from_cycle(account_ref=self.account_ref, paper_cycle_id=cycle_id,
            liquidation_batch_id=liquidation_batch_id, mark_prices=prices, at=now)
        actual = self.execution.get_account(self.account_ref)
        orders = self.execution.list_intents(paper_cycle_id=cycle_id, liquidation_batch_id=liquidation_batch_id, nonterminal_only=True)
        result = reconcile_account(account=actual, expected_account=expected, expected_total_commission=expected.total_commission,
            open_order_ids=tuple(order.client_order_id for order in orders), reconciled_at=now)
        reconciliation_id = self.execution.save_reconciliation(account_ref=self.account_ref, nav=actual.nav, result=result,
            paper_cycle_id=cycle_id, liquidation_batch_id=liquidation_batch_id)
        if not result.matched:
            actual = self.execution.set_account_risk_state(self.account_ref, "RECONCILIATION_HALTED", at=now)
        return {"account": actual, "reconciliation_id": reconciliation_id, "matched": result.matched}

    def authorize_risk_recovery(
        self,
        *,
        reconciliation_id: int,
        authorized_by: str,
        note: str,
        at: datetime,
        reasons: tuple[str, ...] | None = None,
    ) -> AccountSnapshot:
        return self.execution.authorize_risk_recovery(
            account_ref=self.account_ref,
            reconciliation_id=reconciliation_id,
            authorized_by=authorized_by,
            note=note,
            at=at,
            reasons=reasons,
        )

    def value_account(
        self,
        *,
        prices: Mapping[str, float],
        valuation_session: str,
        at: datetime,
        decision_id: int | None = None,
        source_snapshot_id: int | None = None,
    ) -> AccountSnapshot:
        stored = (
            self.signals.get_stored_decision(decision_id)
            if decision_id is not None
            else None
        )
        if source_snapshot_id is not None:
            self.execution.verify_execution_snapshot(source_snapshot_id, session=valuation_session,
                tickers=self.execution.get_account(self.account_ref).positions)
            current = self.execution.get_account(self.account_ref)
            phase = "CLOSE" if current.accounting_state.get("last_session") == valuation_session and current.accounting_state.get("last_phase") == "CLOSE" else "OPEN"
            self.process_actions(session=valuation_session, at=at, source_snapshot_id=source_snapshot_id, phase=phase)
        elif self.execution.get_account(self.account_ref).accounting_state.get("last_session") != valuation_session:
            raise ValueError("Process a current-session execution snapshot before account valuation.")
        account, _trigger, _trigger_value, incident_id = self.execution.mark_account(
            self.account_ref,
            prices=prices,
            valuation_session=valuation_session,
            at=at,
            drawdown_limit=self.config.portfolio_drawdown_stop,
            daily_loss_limit=self.config.daily_loss_halt,
            config=self.config,
            paper_cycle_id=(stored.paper_cycle_id if stored is not None else None),
        )
        if stored is not None:
            if set(account.halt_reasons) & {"RECONCILIATION_HALTED", "EXECUTION_HALTED"}:
                self._halt_cycle(stored, account=account, prices=prices, at=at, source_snapshot_id=source_snapshot_id)
            elif requires_sell_only(account):
                # Preserve approvals for fixed sell quantities. Liquidation
                # reserves only the residual after those sells are terminal.
                self.execution.restrict_batch_to_sells(self.account_ref, paper_cycle_id=stored.paper_cycle_id, at=_aware(at))
        if self._liquidation_allowed(account):
            self.execution.ensure_account_liquidation(self.account_ref, prices=prices, at=_aware(at), config=self.config, source_snapshot_id=source_snapshot_id)
            account = self.execution.get_account(self.account_ref)
        return account
