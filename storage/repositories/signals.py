"""Legacy run signals plus immutable executable signal decisions."""
from __future__ import annotations

from datetime import datetime, time, timezone
from math import isfinite
from typing import Any, Mapping

import pandas as pd
from sqlalchemy import and_, select

from data.calendar import NEW_YORK, NyseCalendar
from services.models import PaperCycleStatus, SignalDecision, StoredSignalDecision
from storage.repositories.base import BaseRepository
from storage.repositories.governance import GovernanceRepository
from research.runtime import FrozenRuntimeManifest, assert_code_identity, canonical_hash
from storage.schema import (
    dataset_snapshots,
    order_intents,
    paper_cycles,
    paper_accounts,
    signal_decisions,
    signals,
    strategy_versions,
    universe_versions,
)


def _utc_naive(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("Event timestamps must be timezone-aware.")
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _as_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class SignalRepository(BaseRepository):
    @staticmethod
    def _is_sha256(value: object) -> bool:
        text = str(value or "")
        return len(text) == 64 and all(character in "0123456789abcdef" for character in text.lower())

    @classmethod
    def _validate_current_snapshot(
        cls,
        snapshot: Mapping[str, object],
        decision: SignalDecision,
    ) -> None:
        quality = dict(snapshot["quality_json"] or {})
        data_as_of = pd.Timestamp(decision.data_as_of).normalize().date().isoformat()
        if quality.get("latest_session") != data_as_of or quality.get(
            "expected_session"
        ) != data_as_of:
            raise ValueError(
                "SignalDecision snapshot sessions do not match decision data_as_of."
            )
        if quality.get("stale_sessions") != 0:
            raise ValueError("SignalDecision snapshot must have zero stale sessions.")
        if quality.get("status") != snapshot["status"]:
            raise ValueError("SignalDecision snapshot quality status is inconsistent.")
        if (
            quality.get("content_hash") != snapshot["content_hash"]
            or not cls._is_sha256(snapshot["content_hash"])
            or not cls._is_sha256(quality.get("raw_data_hash"))
        ):
            raise ValueError("SignalDecision snapshot content hashes are inconsistent.")
        if quality.get("decision_set_hash") != snapshot["decision_set_hash"]:
            raise ValueError("SignalDecision snapshot decision hash is inconsistent.")
        if snapshot["decision_set_hash"] is not None and not cls._is_sha256(
            snapshot["decision_set_hash"]
        ):
            raise ValueError("SignalDecision snapshot decision hash is invalid.")

    @staticmethod
    def _validate_actionable_timing(decision: SignalDecision, manifest: FrozenRuntimeManifest) -> None:
        if (decision.signal_cutoff_time_et != manifest.config["signal_cutoff_time_et"]
                or decision.approval_deadline_time_et != manifest.config["approval_deadline_time_et"]):
            raise ValueError("Signal timing differs from the frozen execution policy.")
        calendar = NyseCalendar()
        try:
            signal_session = pd.Timestamp(decision.signal_session).normalize()
            next_session = pd.Timestamp(decision.next_rebalance_session).normalize()
            data_as_of = pd.Timestamp(decision.data_as_of).normalize()
            generated = pd.Timestamp(decision.generated_at)
        except (TypeError, ValueError) as exc:
            raise ValueError("SignalDecision contains an invalid session timestamp.") from exc
        if generated.tzinfo is None:
            raise ValueError("SignalDecision generated_at must include a UTC offset.")
        if not calendar.is_month_end_session(signal_session):
            raise ValueError("ACTIONABLE signal_session must be an NYSE month-end session.")
        expected_next = calendar.next_session(signal_session)
        if next_session != expected_next:
            raise ValueError("ACTIONABLE next_rebalance_session must be the next NYSE session.")
        if data_as_of != signal_session:
            raise ValueError("ACTIONABLE data_as_of must equal signal_session.")
        generated_et = generated.tz_convert(NEW_YORK)
        window_start = pd.Timestamp(
            datetime.combine(signal_session.date(), time.fromisoformat(manifest.config["signal_cutoff_time_et"]), tzinfo=NEW_YORK)
        )
        window_end = pd.Timestamp(datetime.combine(
            next_session.date(), time.fromisoformat(manifest.config["approval_deadline_time_et"]), tzinfo=NEW_YORK))
        if not window_start <= generated_et < window_end:
            raise ValueError(
                "ACTIONABLE generated_at must be between T 20:30 ET and T+1 09:25 ET."
            )

    def _require_local_sim_ready(
        self,
        conn,
        *,
        strategy_version: str,
        universe_version: str | None = None,
        dataset_snapshot_id: int | None = None,
        decision: SignalDecision | None = None,
        verify_inputs: bool = False,
    ) -> dict | None:
        governance = GovernanceRepository(engine=self.engine)
        strategy = conn.execute(
            select(strategy_versions).where(
                strategy_versions.c.version == strategy_version
            )
        ).mappings().one_or_none()
        if strategy is None:
            raise ValueError(f"Unknown strategy version {strategy_version}.")
        if strategy["status"] != "frozen" or strategy["frozen_at"] is None:
            raise ValueError("Local paper requires a frozen strategy version.")
        if not str(strategy["approved_by"] or "").strip() or strategy["approved_at"] is None:
            raise ValueError("Local paper requires explicit human strategy-version approval.")
        if strategy["local_sim_start"] is None:
            raise ValueError("Local paper requires a started local simulation clock.")
        if not strategy["runtime_manifest_json"]:
            raise ValueError("Local paper requires a verified runtime manifest.")
        manifest = FrozenRuntimeManifest.from_dict(strategy["runtime_manifest_json"])
        if strategy["runtime_hash"] != manifest.runtime_hash:
            raise ValueError("Local paper runtime hash does not match its manifest.")
        assert_code_identity(manifest.code_identity)
        if decision is not None and decision.runtime_hash != manifest.runtime_hash:
            raise ValueError("SignalDecision runtime hash differs from the frozen strategy.")

        baseline_universe_version = str(strategy["universe_version"])
        baseline_snapshot_id = int(strategy["dataset_snapshot_id"])
        baseline_universe = conn.execute(
            select(universe_versions).where(
                universe_versions.c.version == baseline_universe_version
            )
        ).mappings().one_or_none()
        if (
            baseline_universe is None
            or baseline_universe["status"] != "approved"
            or baseline_universe["approved_at"] is None
            or not str(baseline_universe["approved_by"] or "").strip()
        ):
            raise ValueError(
                "Local paper requires an approved baseline universe with audit identity."
            )
        baseline_snapshot = conn.execute(
            select(dataset_snapshots).where(
                dataset_snapshots.c.id == baseline_snapshot_id
            )
        ).mappings().one_or_none()
        if baseline_snapshot is None or not governance._snapshot_is_actionable(
            baseline_snapshot
        ):
            raise ValueError(
                "Local paper requires an actionable strategy admission snapshot."
            )

        current_universe_version = universe_version or baseline_universe_version
        current_universe = conn.execute(
            select(universe_versions).where(
                universe_versions.c.version == current_universe_version
            )
        ).mappings().one_or_none()
        if (
            current_universe is None
            or current_universe["status"] != "approved"
            or current_universe["approved_at"] is None
            or not str(current_universe["approved_by"] or "").strip()
        ):
            raise ValueError(
                "SignalDecision requires an approved universe with audit identity."
            )
        if any(
            current_universe[name] != baseline_universe[name]
            for name in (
                "seed_tickers_json",
                "rules_json",
                "historical_universe_integrity",
            )
        ):
            raise ValueError(
                "SignalDecision universe changes the frozen universe policy."
            )
        if decision is not None and pd.Timestamp(
            current_universe["effective_date"]
        ).normalize() > pd.Timestamp(decision.signal_session).normalize():
            raise ValueError("SignalDecision universe is not yet effective.")

        current_snapshot_id = (
            int(dataset_snapshot_id)
            if dataset_snapshot_id is not None
            else baseline_snapshot_id
        )
        current_snapshot = conn.execute(
            select(dataset_snapshots).where(
                dataset_snapshots.c.id == current_snapshot_id
            )
        ).mappings().one_or_none()
        if current_snapshot is None or not governance._snapshot_is_actionable(
            current_snapshot
        ):
            raise ValueError(
                "SignalDecision requires an actionable current dataset snapshot."
            )
        # A strategy may have been researched on corrected historical evidence,
        # but the snapshot producing its executable signal must be contemporaneous.
        from data.usage import require_execution_scope
        require_execution_scope(current_snapshot)
        if decision is not None:
            self._validate_current_snapshot(current_snapshot, decision)

        admission = governance._admitted_run(conn, strategy_version)
        if admission is None:
            raise ValueError("Local paper requires a completed ADMITTED run.")
        results = dict(admission["results_json"] or {})
        gates = results.get("gates")
        if (
            admission["error_message"] is not None
            or results.get("admitted") is not True
            or not isinstance(gates, Mapping)
            or not gates
            or not all(bool(value) for value in gates.values())
        ):
            raise ValueError("Local paper requires explicit passing admission gates.")
        governance._require_complete_final_trials(conn, admission)

        if decision is not None:
            if not decision.actionable:
                raise ValueError("Only ACTIONABLE decisions may enter local paper.")
            if (not decision.account_ref or decision.account_version is None
                    or decision.account_captured_at is None or decision.account_nav is None
                    or not isfinite(decision.account_nav) or decision.account_nav <= 0):
                raise ValueError("ACTIONABLE decisions require a real account snapshot identity.")
            account = conn.execute(select(paper_accounts).where(
                paper_accounts.c.environment == "PAPER",
                paper_accounts.c.account_ref == decision.account_ref,
                paper_accounts.c.strategy_version == strategy_version,
            )).mappings().one_or_none()
            if account is None:
                raise ValueError("Signal account is not initialized for this strategy.")
            # Publication binds the account it described. Execution performs a
            # fresh budget/holdings check and may legitimately have newer marks.
            if (verify_inputs or decision.decision_id is None) and (
                account["version"] != decision.account_version
                or abs(float(account["nav"]) - decision.account_nav) > 1e-6
            ):
                raise ValueError("Signal account snapshot is stale or inconsistent.")
            if decision.decision_id is not None:
                latest = conn.scalar(select(signal_decisions.c.id).where(
                    signal_decisions.c.environment == "PAPER",
                    signal_decisions.c.strategy_version == decision.strategy_version,
                    signal_decisions.c.signal_session == decision.signal_session,
                    signal_decisions.c.account_ref == decision.account_ref,
                ).order_by(signal_decisions.c.revision.desc()).limit(1))
                if latest != decision.decision_id:
                    raise ValueError("A superseded signal decision cannot execute.")
            self._validate_actionable_timing(decision, manifest)
            if verify_inputs:
                from services.signal_service import verify_signal_inputs
                from storage.repositories.execution import ExecutionRepository
                from storage.repositories.trusted_data import TrustedMarketDataRepository

                execution = ExecutionRepository(engine=self.engine)
                mode = execution._observation_mode(conn, account)
                return verify_signal_inputs(
                    config=manifest.to_config(), decision=decision, snapshot=current_snapshot,
                    account=execution.get_account(decision.account_ref, connection=conn),
                    repository=TrustedMarketDataRepository(engine=self.engine),
                    use="PROSPECTIVE" if mode == "PROSPECTIVE" else "LOCAL_REPLAY",
                )
        return None

    def assert_local_sim_ready(
        self,
        strategy_version: str,
        *,
        universe_version: str | None = None,
        dataset_snapshot_id: int | None = None,
        decision: SignalDecision | None = None,
    ) -> None:
        with self.engine.connect() as conn:
            self._require_local_sim_ready(
                conn,
                strategy_version=strategy_version,
                universe_version=universe_version,
                dataset_snapshot_id=dataset_snapshot_id,
                decision=decision,
            )

    def save(self, run_id: int, latest_signal: Mapping[str, Any], *, connection=None) -> None:
        """Persist the latest signal. ``latest_signal`` carries
        ``date``, ``regime`` and a ``weights`` ticker->weight mapping."""
        weights = latest_signal.get("weights") or {}
        if not weights:
            return

        signal_date = latest_signal.get("date")
        regime = latest_signal.get("regime")
        rows = [
            {
                "run_id": run_id,
                "signal_date": signal_date,
                "regime": regime,
                "ticker": ticker,
                "weight": float(weight),
            }
            for ticker, weight in weights.items()
        ]

        with self.transaction(connection) as conn:
            conn.execute(signals.insert(), rows)

    def get(self, run_id: int) -> pd.DataFrame:
        """The signal rows for a run, in insertion order."""
        stmt = signals.select().where(signals.c.run_id == run_id).order_by(signals.c.id)
        with self.engine.connect() as conn:
            return pd.read_sql(stmt, conn)

    def save_decision(
        self,
        decision: SignalDecision,
        *,
        environment: str = "PAPER",
        paper_recorded_at: datetime | None = None,
    ) -> SignalDecision:
        """Insert once, optionally binding a paper cycle in the same transaction."""
        environment = environment.upper()
        if environment not in {"RESEARCH", "PAPER", "LIVE"}:
            raise ValueError("Unknown signal-decision environment.")
        if paper_recorded_at is not None and (environment != "PAPER" or not decision.actionable):
            raise ValueError("Only ACTIONABLE paper decisions may create a paper cycle.")
        if decision.dataset_snapshot_id is None:
            raise ValueError("An executable SignalDecision requires a dataset snapshot.")
        generated_at = pd.Timestamp(decision.generated_at)
        if generated_at.tzinfo is None:
            raise ValueError("Signal generation time must be timezone-aware.")
        else:
            generated_at = generated_at.tz_convert("UTC")
        identity = and_(
            signal_decisions.c.environment == environment,
            signal_decisions.c.strategy_version == decision.strategy_version,
            signal_decisions.c.signal_session == decision.signal_session,
            signal_decisions.c.account_ref == decision.account_ref,
        )
        with self.engine.begin() as conn:
            existing = conn.execute(
                select(signal_decisions).where(identity).order_by(signal_decisions.c.revision.desc()).limit(1)
            ).mappings().one_or_none()
            identical = existing is not None and existing["decision_key"] == decision.decision_key
            if decision.decision_id is not None and (not identical or decision.decision_id != existing["id"]):
                raise ValueError("SignalDecision id must match its immutable published decision.")
            if identical:
                published = self._from_row(existing)
                if paper_recorded_at is not None:
                    self._ensure_paper_cycle(conn, published, paper_recorded_at)
                return published
            inputs = None
            if decision.actionable:
                inputs = self._require_local_sim_ready(
                    conn, strategy_version=decision.strategy_version,
                    universe_version=decision.universe_version,
                    dataset_snapshot_id=decision.dataset_snapshot_id, decision=decision,
                    verify_inputs=True,
                )
            if existing is not None:
                if (decision.supersedes_decision_id != existing["id"]
                        or decision.revision != int(existing["revision"]) + 1):
                    raise ValueError(
                        "SignalDecision is immutable; publish an explicit successor revision."
                    )
                earlier_ids = select(signal_decisions.c.id).where(identity)
                orders = conn.execute(select(order_intents.c.status, order_intents.c.filled_quantity).where(
                    order_intents.c.signal_decision_id.in_(earlier_ids)
                )).mappings().all()
                if any(float(order["filled_quantity"]) > 0 for order in orders):
                    raise ValueError("A successor cannot re-execute a session with actual fills.")
                if any(order["status"] in {"DRAFT", "APPROVED", "SUBMITTED", "PARTIAL"} for order in orders):
                    raise ValueError("Cancel unfinished orders before publishing a successor revision.")
            elif decision.revision != 0 or decision.supersedes_decision_id is not None:
                raise ValueError("The first signal revision must be zero with no predecessor.")
            inserted = conn.execute(
                signal_decisions.insert().values(
                    decision_key=decision.decision_key,
                    environment=environment,
                    strategy_version=decision.strategy_version,
                    universe_version=decision.universe_version,
                    dataset_snapshot_id=decision.dataset_snapshot_id,
                    signal_session=decision.signal_session,
                    data_as_of=decision.data_as_of,
                    generated_at=generated_at.to_pydatetime().replace(tzinfo=None),
                    next_rebalance_session=decision.next_rebalance_session,
                    status=decision.status.value,
                    runtime_hash=decision.runtime_hash,
                    regime=decision.regime,
                    decision_json=decision.immutable_payload(),
                    account_ref=decision.account_ref,
                    revision=decision.revision,
                    supersedes_decision_id=decision.supersedes_decision_id,
                )
            )
            published = decision.with_id(int(inserted.inserted_primary_key[0]))
            if paper_recorded_at is not None:
                self._insert_cycle(conn, published, inputs, paper_recorded_at)
            return published

    def latest_decision(self, *, strategy_version: str, signal_session: str,
                        account_ref: str | None, environment: str = "PAPER") -> SignalDecision | None:
        with self.engine.connect() as conn:
            row = conn.execute(select(signal_decisions).where(
                signal_decisions.c.environment == environment,
                signal_decisions.c.strategy_version == strategy_version,
                signal_decisions.c.signal_session == signal_session,
                signal_decisions.c.account_ref == account_ref,
            ).order_by(signal_decisions.c.revision.desc()).limit(1)).mappings().one_or_none()
        return None if row is None else self._from_row(row)

    @staticmethod
    def _from_row(row) -> SignalDecision:
        decision = SignalDecision.from_dict(row["decision_json"]).with_id(int(row["id"]))
        columns = ("strategy_version", "universe_version", "dataset_snapshot_id", "signal_session",
                   "data_as_of", "next_rebalance_session", "status", "runtime_hash", "regime",
                   "account_ref", "revision", "supersedes_decision_id")
        if (decision.decision_key != row["decision_key"]
                or any(getattr(decision, name) != row[name] for name in columns)
                or _utc_naive(datetime.fromisoformat(decision.generated_at)) != row["generated_at"]):
            raise ValueError("Persisted SignalDecision does not match its immutable content identity.")
        return decision

    def get_decision(self, decision_id: int) -> SignalDecision:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(signal_decisions).where(signal_decisions.c.id == decision_id)
            ).mappings().one_or_none()
        if row is None:
            raise KeyError(f"Unknown SignalDecision {decision_id}.")
        return self._from_row(row)

    def ensure_paper_cycle(
        self,
        decision_id: int,
        *,
        recorded_at: datetime | None = None,
    ) -> int:
        with self.engine.begin() as conn:
            row = conn.execute(select(signal_decisions).where(
                signal_decisions.c.id == decision_id, signal_decisions.c.environment == "PAPER",
            )).mappings().one_or_none()
            if row is None:
                raise KeyError(f"Unknown paper SignalDecision {decision_id}.")
            return self._ensure_paper_cycle(conn, self._from_row(row), recorded_at or datetime.now(timezone.utc))

    def _ensure_paper_cycle(self, conn, decision: SignalDecision, recorded_at: datetime) -> int:
        if not decision.actionable:
            raise ValueError("Only ACTIONABLE decisions may create a paper cycle.")
        existing = conn.execute(select(paper_cycles).where(
            paper_cycles.c.signal_decision_id == decision.decision_id,
        )).mappings().one_or_none()
        # At creation the original account must still be available. A retry
        # after fills uses the already-bound inputs, never today's account.
        inputs = self._require_local_sim_ready(
            conn, strategy_version=decision.strategy_version, universe_version=decision.universe_version,
            dataset_snapshot_id=decision.dataset_snapshot_id, decision=decision, verify_inputs=existing is None,
        )
        if existing is not None:
            self._bound_inputs(existing, decision)
            return int(existing["id"])
        return self._insert_cycle(conn, decision, inputs, recorded_at)

    @staticmethod
    def _insert_cycle(conn, decision: SignalDecision, inputs: dict | None, recorded_at: datetime) -> int:
        if not inputs or inputs.get("decision_key") != decision.decision_key:
            raise ValueError("A paper cycle requires verified signal inputs.")
        event = _utc_naive(recorded_at)
        if event < _utc_naive(datetime.fromisoformat(decision.generated_at)):
            raise ValueError("A paper cycle cannot precede signal generation.")
        deadline = _utc_naive(decision.approval_deadline)
        missed = event >= deadline
        inserted = conn.execute(paper_cycles.insert().values(
            environment="PAPER", strategy_version=decision.strategy_version,
            account_ref=decision.account_ref, signal_decision_id=decision.decision_id,
            signal_session=decision.signal_session, execution_session=decision.next_rebalance_session,
            approval_deadline=deadline, execution_payload_json={"SIGNAL": inputs},
            status=PaperCycleStatus.MISSED.value if missed else PaperCycleStatus.PENDING.value,
            missed_reason="DECISION_AFTER_0925_ET" if missed else None,
            updated_at=event,
        ))
        return int(inserted.inserted_primary_key[0])

    @staticmethod
    def _bound_inputs(cycle, decision: SignalDecision) -> dict:
        inputs = dict((cycle["execution_payload_json"] or {}).get("SIGNAL") or {})
        digest = inputs.pop("input_hash", None)
        if (digest != canonical_hash(inputs) or inputs.get("decision_key") != decision.decision_key
                or inputs.get("snapshot_id") != decision.dataset_snapshot_id
                or inputs.get("signal_session") != decision.signal_session
                or cycle["execution_session"] != decision.next_rebalance_session
                or cycle["signal_session"] != decision.signal_session
                or cycle["account_ref"] != decision.account_ref
                or cycle["strategy_version"] != decision.strategy_version
                or cycle["approval_deadline"] != _utc_naive(decision.approval_deadline)):
            raise ValueError("Paper cycle lacks verified signal inputs or its decision identity changed.")
        return inputs

    def get_stored_decision(self, decision_id: int) -> StoredSignalDecision:
        decision = self.get_decision(decision_id)
        with self.engine.connect() as conn:
            cycle = conn.execute(
                select(paper_cycles).where(
                    paper_cycles.c.signal_decision_id == decision_id
                )
            ).mappings().one_or_none()
            if cycle is None:
                raise KeyError(f"SignalDecision {decision_id} has no paper cycle.")
            inputs = self._bound_inputs(cycle, decision)
            approval = conn.execute(
                select(order_intents.c.approved_at, order_intents.c.approved_by)
                .where(
                    order_intents.c.paper_cycle_id == cycle["id"],
                    order_intents.c.approved_at.is_not(None),
                )
                .order_by(order_intents.c.approved_at)
                .limit(1)
            ).mappings().one_or_none()
        deadline = _as_aware_utc(cycle["approval_deadline"])
        approved_at = None
        approved_by = None
        if approval is not None:
            approved_at = _as_aware_utc(approval["approved_at"])
            approved_by = approval["approved_by"]
        return StoredSignalDecision(
            decision=decision,
            paper_cycle_id=int(cycle["id"]),
            cycle_status=PaperCycleStatus(cycle["status"]),
            approval_deadline=deadline,
            cycle_updated_at=_as_aware_utc(cycle["updated_at"]),
            approved_at=approved_at,
            approved_by=approved_by,
            missed_reason=cycle["missed_reason"],
            reference_prices=inputs["closes"],
            median_daily_dollar_volume=inputs["adv"],
        )

    def transition_cycle(
        self,
        cycle_id: int,
        target: PaperCycleStatus,
        *,
        expected: tuple[PaperCycleStatus, ...],
        at: datetime | None = None,
        missed_reason: str | None = None,
    ) -> PaperCycleStatus:
        now = _utc_naive(at or datetime.now(timezone.utc))
        with self.engine.begin() as conn:
            current = conn.execute(
                select(paper_cycles.c.status).where(paper_cycles.c.id == cycle_id)
            ).scalar_one_or_none()
            if current is None:
                raise KeyError(f"Unknown paper cycle {cycle_id}.")
            current_status = PaperCycleStatus(current)
            if current_status == target:
                return target
            if current_status not in set(expected):
                raise ValueError(
                    f"Invalid paper-cycle transition {current_status.value} -> {target.value}."
                )
            values: dict[str, object] = {"status": target.value, "updated_at": now}
            if target == PaperCycleStatus.MISSED:
                values["missed_reason"] = missed_reason or "APPROVAL_DEADLINE_MISSED"
            result = conn.execute(
                paper_cycles.update()
                .where(
                    paper_cycles.c.id == cycle_id,
                    paper_cycles.c.status == current_status.value,
                )
                .values(**values)
            )
            if result.rowcount != 1:
                raise RuntimeError("Concurrent paper-cycle state change detected.")
        return target

    def mark_executed(self, decision_id: int, *, at: datetime) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                signal_decisions.update()
                .where(
                    signal_decisions.c.id == decision_id,
                    signal_decisions.c.executed_at.is_(None),
                )
                .values(executed_at=_utc_naive(at))
            )
