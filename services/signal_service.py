from __future__ import annotations

from dataclasses import dataclass, replace
from inspect import signature
from datetime import datetime, time
from math import isfinite
from statistics import median
from typing import Mapping

import pandas as pd

from config.settings import Config
from data.calendar import NEW_YORK, NyseCalendar
from data.features import FeatureEngineer
from data.models import DATA_QUALITY_MODEL_VERSION, DataQualityReport
from data.economic_view import load_economic_view
from data.trusted_loader import TrustedMarketDataLoader
from risk.engine import RiskEngine
from services.models import SignalDecision, SignalStatus
from strategy.momentum_rotation import MomentumRotationStrategy
from strategy.regime import RegimeDetector
from storage.repositories import GovernanceRepository
from storage.repositories.signals import SignalRepository
from storage.repositories.trusted_data import TrustedMarketDataRepository
from research.runtime import assert_runtime_matches, canonical_hash
from execution.accounting import CorporateActionState, apply_corporate_actions
from execution.models import AccountSnapshot
from execution.budget import plan_rebalance
from execution.validation import finite_number


@dataclass(frozen=True)
class _SnapshotLoader:
    """Signal replay is limited to one verified publication, with no provider fallback."""

    repository: TrustedMarketDataRepository
    dataset_snapshot_id: int
    quality_report: DataQualityReport
    frames: Mapping[str, pd.DataFrame]

    def load(self) -> Mapping[str, pd.DataFrame]:
        return self.frames


def _opening_holdings(account: AccountSnapshot, session: str) -> dict[str, float]:
    """Project only deliveries already evidenced by the signal account."""
    holdings = {ticker: position.quantity for ticker, position in account.positions.items()}
    state = CorporateActionState.from_dict(account.accounting_state)
    if not state.security_receivables:
        return holdings
    # Use the ledger's delivery calendar and whole-share rules. No future
    # market data or newly discovered actions belong in a T-close estimate.
    projected = apply_corporate_actions(replace(state, quantities=holdings), (), session, phase="OPEN")
    return projected.sellable_quantities(session)


def verify_signal_inputs(*, config: Config, decision: SignalDecision, account: AccountSnapshot,
                         snapshot: Mapping[str, object], repository: TrustedMarketDataRepository,
                         use: str) -> dict:
    """Reproduce an executable decision and bind its T-close references for T+1."""
    generated = pd.Timestamp(decision.generated_at)
    published = pd.Timestamp(snapshot["as_of"])
    if published.tzinfo is None or published > generated:
        raise ValueError("Signal refers to a future or timezone-ambiguous snapshot.")
    snapshot_id = int(snapshot["id"])
    quality = DataQualityReport.from_dict(snapshot["quality_json"])
    view = load_economic_view(repository, snapshot_id, use=use, known_at=generated,
                              account_ref=account.account_ref)
    frames = view.adjusted_frames(config)
    required = set(config.universe) | {config.benchmark, config.fear_gauge}
    if not required.issubset(frames):
        raise ValueError("Signal snapshot does not cover the frozen universe and benchmark.")
    loader = _SnapshotLoader(repository, snapshot_id, quality, frames)
    rebuilt = SignalService(config, loader=loader).generate_decision(as_of=generated, account=account)
    # The repository independently checks successor revisions and the compatibility
    # of a later approved universe version. Neither changes strategy economics.
    expected = replace(rebuilt, universe_version=decision.universe_version,
                       revision=decision.revision, supersedes_decision_id=decision.supersedes_decision_id)
    if not expected.actionable or expected.decision_key != decision.decision_key:
        raise ValueError("Signal does not reproduce the frozen strategy, snapshot and account decision.")

    session = pd.Timestamp(decision.signal_session)
    sessions = NyseCalendar().sessions(session - pd.Timedelta(days=120), session)[-60:]
    closes = {}
    liquidity = {}
    holdings = _opening_holdings(account, expected.next_rebalance_session)
    tradable = (set(holdings) | set(expected.target_weights)) - {config.synthetic_cash_asset}
    # Pending entitlements require valuation even without an executable sale.
    # A support symbol alone never creates a trading or liquidity requirement.
    receivables = CorporateActionState.from_dict(account.accounting_state).security_receivables
    for ticker in sorted({item.recipient_ticker for item in receivables} - tradable):
        frame = frames.get(ticker)
        if frame is None or session not in frame.index:
            raise ValueError(f"Missing {ticker} security receivable close on the signal session.")
        closes[ticker] = finite_number(frame.at[session, "Close"], f"{ticker} receivable close", positive=True)
    for ticker in sorted(tradable):
        frame = frames.get(ticker)
        if frame is None or len(sessions) != 60 or not frame.index[-60:].equals(sessions):
            raise ValueError(f"{ticker} ADV needs 60 complete NYSE sessions ending at the signal close.")
        history = frame.loc[sessions]
        prices = [finite_number(x, f"{ticker} ADV close", positive=True) for x in history["Close"]]
        volumes = [finite_number(x, f"{ticker} ADV volume", nonnegative=True) for x in history["Volume"]]
        closes[ticker] = prices[-1]
        liquidity[ticker] = finite_number(median(p * v for p, v in zip(prices, volumes)),
                                          f"{ticker} ADV", positive=True)
    inputs = {"decision_key": expected.decision_key, "snapshot_id": snapshot_id,
              "raw_data_hash": quality.raw_data_hash, "economic_evidence_hash": view.evidence_hash,
              "signal_session": decision.signal_session, "closes": closes, "adv": liquidity}
    return {**inputs, "input_hash": canonical_hash(inputs)}


class SignalService:
    def __init__(
        self,
        config: Config,
        *,
        loader: TrustedMarketDataLoader | _SnapshotLoader | None = None,
        calendar: NyseCalendar | None = None,
        signal_repository: SignalRepository | None = None,
    ) -> None:
        self.config = config
        self.calendar = calendar or NyseCalendar()
        self.loader = loader
        self.signal_repository = signal_repository

    def generate_decision(
        self,
        *,
        as_of: pd.Timestamp | None = None,
        current_weights: Mapping[str, float] | None = None,
        nav: float | None = None,
        risk_state: str = "NORMAL",
        account: AccountSnapshot | None = None,
    ) -> SignalDecision:
        now = pd.Timestamp.now(tz=NEW_YORK) if as_of is None else pd.Timestamp(as_of)
        if now.tzinfo is None:
            raise ValueError("Signal time must be timezone-aware.")
        else:
            now = now.tz_convert(NEW_YORK)
        loader = self.loader or TrustedMarketDataLoader(
            self.config, calendar=self.calendar, as_of=now
        )
        load_parameters = signature(loader.load).parameters
        data = (
            loader.load(require_actionable=False)
            if "require_actionable" in load_parameters
            else loader.load()
        )
        quality = loader.quality_report
        issues = () if quality is None else tuple(quality.to_dict()["issues"])
        block_reasons: list[str] = []
        from data.usage import is_research_only
        for frame in data.values():
            if is_research_only(frame.attrs):
                block_reasons.append("EXPLORATORY_UNVERIFIED / RESTATED_RESEARCH data is research-only and cannot generate an executable signal.")
                break
        if account is not None:
            captured = pd.Timestamp(account.captured_at)
            if (captured.tzinfo is None or captured > now or not account.account_ref.strip()
                    or account.version < 1 or not isfinite(account.nav) or account.nav <= 0):
                raise ValueError("Signal requires an identified, finite and time-consistent account snapshot.")
            if nav is not None or current_weights is not None:
                raise ValueError("Supply the account snapshot rather than overriding its NAV or holdings.")
            nav = account.nav
            current_weights = {ticker: position.market_value / account.nav
                               for ticker, position in account.positions.items()}
            economic_state = CorporateActionState.from_dict(account.accounting_state)
            for item in economic_state.security_receivables:
                mark = float(economic_state.valuation_prices.get(item.recipient_ticker, float('nan')))
                current_weights[item.recipient_ticker] = current_weights.get(item.recipient_ticker, 0.) + item.quantity * mark / account.nav
            if any(not isfinite(weight) or weight < 0 for weight in current_weights.values()):
                raise ValueError("Signal account positions must be finite and long-only.")
            risk_state = account.risk_state
        if quality is not None and quality.quality_model_version != DATA_QUALITY_MODEL_VERSION:
            block_reasons.append("Dataset requires a new audit under the current raw OHLCV/action quality model.")
        if quality is not None and quality.status.value == "WARNING" and quality.stale_sessions == 0:
            block_reasons.append("WARNING data must pass the trusted-data gate before execution.")
        runtime_hash = None
        repository = getattr(loader, "repository", None)
        if self.config.strategy_version != "UNFROZEN":
            if repository is None:
                block_reasons.append("Frozen runtime storage is unavailable.")
            else:
                try:
                    manifest = GovernanceRepository(engine=repository.engine).load_frozen_runtime(
                        self.config.strategy_version
                    )
                    assert_runtime_matches(self.config, manifest, verify_code=False)
                    runtime_hash = manifest.runtime_hash
                except ValueError as exc:
                    block_reasons.append(str(exc))
        current_staleness = None
        if quality is not None and quality.latest_session is not None and quality.stale_sessions is not None:
            current_staleness = max(quality.stale_sessions, self.calendar.freshness(
                quality.latest_session, as_of=now).stale_sessions)
            if pd.Timestamp(quality.latest_session) > self.calendar.latest_completed_session(now):
                block_reasons.append("Dataset contains sessions not yet completed at the signal time.")
        diagnostic_data_only = bool(
            quality is not None
            and quality.status.value != "BLOCKED"
            and current_staleness == self.config.diagnostic_staleness_sessions
        )
        data_blocked = (
            quality is None
            or quality.status.value == "BLOCKED"
            or current_staleness is None
            or current_staleness > self.config.diagnostic_staleness_sessions
        )
        if data_blocked:
            block_reasons.append("Data quality or freshness gate did not pass.")

        # A blocked dataset is still useful for a diagnostic decision, but it
        # must not reach feature or strategy code.  Derive only a display date
        # from the immutable quality report (or, as a last resort, the raw
        # frame indexes) so malformed blocked inputs fail closed as BLOCKED.
        if quality is not None and quality.latest_session is not None:
            date = pd.Timestamp(quality.latest_session).normalize()
        else:
            available_dates = [
                pd.Timestamp(frame.index[-1]).normalize()
                for frame in data.values()
                if frame is not None and not frame.empty
            ]
            date = (
                max(available_dates)
                if available_dates
                else self.calendar.latest_completed_session(now)
            )

        regime = "UNAVAILABLE"
        target: dict[str, float] = {}
        target_available = False
        if not data_blocked:
            try:
                fe = FeatureEngineer(data, self.config)
                prices = fe.make_price_frame()
                returns = fe.make_returns_frame(prices)
                features = fe.compute_features(prices, returns)
                date = pd.Timestamp(prices.index[-1]).normalize()
                regime = RegimeDetector(self.config).classify(date, prices, features)
                strategy = MomentumRotationStrategy(self.config)
                risk_engine = RiskEngine(self.config)
                raw_close_prices = fe.make_raw_close_frame()
                median_dollar_volume = fe.make_median_dollar_volume_frame()
                target = risk_engine.build_target_weights(
                    date=date, regime=regime, prices=prices, features=features, returns=returns,
                    raw_close_prices=raw_close_prices, median_dollar_volume=median_dollar_volume,
                    strategy=strategy,
                )
                if account is not None and account.drift_state == "DRIFT_REVIEW":
                    target = {ticker: min(weight, current_weights.get(ticker, 0.))
                              for ticker, weight in target.items() if ticker != self.config.synthetic_cash_asset}
                    target[self.config.synthetic_cash_asset] = 1. - sum(target.values())
                ok, reason = risk_engine.pre_trade_check(target)
                if not ok:
                    block_reasons.append(reason)
                else:
                    target_available = True
            except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
                block_reasons.append(f"Signal inputs failed validation: {exc}")

        if loader.dataset_snapshot_id is None:
            block_reasons.append("No reproducible dataset snapshot was persisted.")
        if self.config.strategy_version == "UNFROZEN":
            block_reasons.append("Strategy version is not frozen.")
        repository = getattr(loader, "repository", None)
        if repository is not None:
            governance = GovernanceRepository(engine=repository.engine)
            if not governance.is_universe_approved(self.config.universe_version):
                block_reasons.append("Universe version is not approved.")
            if not governance.is_strategy_frozen(self.config.strategy_version):
                block_reasons.append("Strategy version is not frozen in governance storage.")

        month_end = self.calendar.is_month_end_session(date)
        next_session = (
            self.calendar.next_session(date)
            if month_end
            else self.calendar.next_month_end_session(date)
        )
        local_now = now.tz_convert(NEW_YORK)
        window_start = pd.Timestamp(datetime.combine(date.date(), time.fromisoformat(self.config.signal_cutoff_time_et), NEW_YORK))
        window_end = pd.Timestamp(datetime.combine(next_session.date(), time.fromisoformat(self.config.approval_deadline_time_et), NEW_YORK))
        actionable_window = month_end and window_start <= local_now < window_end
        if account is not None and pd.Timestamp(account.captured_at).tz_convert(NEW_YORK).date() < date.date():
            block_reasons.append("Account snapshot predates the signal session.")
        admitted_frequency = self.config.rebalance_frequency == "M"
        halted = risk_state.upper() not in {"NORMAL", "WARNING", "DRIFT_REVIEW"}
        if halted:
            status = SignalStatus.HALTED
        elif block_reasons:
            status = SignalStatus.BLOCKED
        elif diagnostic_data_only or account is None:
            status = SignalStatus.DIAGNOSTIC
        elif month_end and actionable_window and admitted_frequency:
            status = SignalStatus.ACTIONABLE
        else:
            status = SignalStatus.DIAGNOSTIC

        current = {ticker: float(weight) for ticker, weight in (current_weights or {}).items()}
        all_tickers = set(current).union(target) if target_available and account is not None else set()
        deltas = {
            ticker: float(target.get(ticker, 0.0) - current.get(ticker, 0.0))
            for ticker in sorted(all_tickers)
        }
        dollar_deltas = None if account is None else {ticker: delta * account.nav for ticker, delta in deltas.items()}
        estimated_cost = None
        if account is not None and target_available:
            try:
                plan = plan_rebalance(
                    self.config, account.nav, account.available_cash,
                    _opening_holdings(account, str(next_session.date())),
                    target, raw_close_prices.loc[date].to_dict(), median_dollar_volume.loc[date].to_dict(),
                    risk_off=regime == "risk_off",
                )
                estimated_cost = plan.total_commission + plan.total_slippage + plan.total_impact
            except ValueError as exc:
                block_reasons.append(f"Reference-price order estimate is unavailable: {exc}")
                if status != SignalStatus.HALTED:
                    status = SignalStatus.BLOCKED
        decision = SignalDecision(
            strategy_version=self.config.strategy_version,
            universe_version=self.config.universe_version,
            dataset_snapshot_id=loader.dataset_snapshot_id,
            signal_session=str(date.date()),
            data_as_of=(
                quality.latest_session
                if quality is not None and quality.latest_session is not None
                else str(date.date())
            ),
            generated_at=now.isoformat(),
            next_rebalance_session=str(next_session.date()),
            status=status,
            regime=regime,
            target_weights=target,
            current_weights=current,
            weight_deltas=deltas,
            dollar_deltas=dollar_deltas,
            estimated_cost_dollars=estimated_cost,
            data_issues=issues,
            risk_state=risk_state.upper(),
            block_reasons=tuple(dict.fromkeys(block_reasons)),
            runtime_hash=runtime_hash,
            account_ref=None if account is None else account.account_ref,
            account_version=None if account is None else account.version,
            account_captured_at=None if account is None else account.captured_at.isoformat(),
            account_nav=None if account is None else account.nav,
            approval_deadline_time_et=self.config.approval_deadline_time_et,
            signal_cutoff_time_et=self.config.signal_cutoff_time_et,
        )
        if (
            self.signal_repository is not None
            and decision.dataset_snapshot_id is not None
            and decision.strategy_version != "UNFROZEN"
        ):
            prior = self.signal_repository.latest_decision(
                strategy_version=decision.strategy_version, signal_session=decision.signal_session,
                account_ref=decision.account_ref,
            )
            if prior is not None and prior.decision_key != decision.decision_key:
                if prior.status in {SignalStatus.HALTED, SignalStatus.BLOCKED, SignalStatus.DIAGNOSTIC}:
                    decision = replace(decision, revision=prior.revision + 1,
                                       supersedes_decision_id=prior.decision_id)
            decision = self.signal_repository.save_decision(decision)
        return decision

    def generate_latest_allocation(self, **kwargs: object) -> dict[str, object]:
        """Compatibility wrapper returning the unified decision as a mapping."""
        return self.generate_decision(**kwargs).to_dict()
