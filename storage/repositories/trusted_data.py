from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import gzip
import json
from typing import Iterable, Mapping, Sequence

import numpy as np
import pandas as pd
from sqlalchemy import and_, select

from config.settings import Config
from data.models import (
    CorporateAction,
    DataQualityDecision,
    DataQualityReport,
    DataQualityStatus,
    ProviderPayload,
    QualitySeverity,
)
from data.quality import apply_data_quality_decisions, verify_raw_market_data_hash
from storage.repositories.base import BaseRepository, upsert
from storage.schema import (
    corporate_actions,
    data_ingestion_attempts,
    data_quality_decisions,
    data_revisions,
    dataset_snapshots,
    dataset_snapshot_actions,
    dataset_snapshot_bars,
    economic_evidence,
    raw_market_data,
    security_master,
)


_BAR_MAP = {"Open": "open", "High": "high", "Low": "low", "Close": "close", "Volume": "volume"}
_BAR_FIELDS = tuple(_BAR_MAP.values())


def _date_str(value: object) -> str:
    return str(pd.Timestamp(value).date())


def _opt_float(value: object) -> float | None:
    return float(value) if value is not None and pd.notna(value) else None


def _different(left: float | None, right: float | None) -> bool:
    if left is None or right is None:
        return left != right
    return not np.isclose(float(left), float(right), rtol=0.0, atol=1e-12)


class TrustedMarketDataRepository(BaseRepository):
    def record_economic_evidence(self, *, kind: str, event_id: str, terms: dict,
                                 documents: list[dict], recorded_by: str, status: str = 'DRAFT',
                                 published_at=None, supersedes_id: int | None = None) -> int:
        """Append reviewed facts; recording time cannot be supplied or backdated."""
        from data.economic_models import SecurityDistribution, SecurityCashSubstitution
        from research.runtime import canonical_hash
        if kind not in {'SECURITY_DISTRIBUTION', 'PRICE_BASIS', 'SECURITY_CASH_SUBSTITUTION'}:
            raise ValueError('Unknown economic evidence kind.')
        if status not in {'DRAFT', 'VERIFIED', 'REVOKED'} or not event_id.strip() or not recorded_by.strip():
            raise ValueError('Evidence requires explicit identity, status and operator.')
        if not documents or any(not item.get('source_uri') or len(str(item.get('sha256', ''))) != 64
                                or any(c not in '0123456789abcdef' for c in str(item.get('sha256', '')))
                                for item in documents):
            raise ValueError('Evidence requires source documents and SHA-256 digests.')
        now = datetime.now(timezone.utc)
        publication = None if published_at is None else pd.Timestamp(published_at)
        if publication is not None:
            if pd.isna(publication) or publication.tzinfo is None or publication > now:
                raise ValueError('Publication time must be timezone-aware and cannot be in the future.')
            publication = publication.tz_convert('UTC').to_pydatetime()
        terms = json.loads(json.dumps(terms, allow_nan=False))
        documents = json.loads(json.dumps(documents, allow_nan=False))
        if kind == 'SECURITY_DISTRIBUTION':
            SecurityDistribution(ticker=terms['ticker'], recipient_ticker=terms['recipient_ticker'],
                ex_date=pd.Timestamp(terms['ex_date']), ratio=float(terms['ratio']), event_id=event_id,
                revision='validation', delivery_date=terms.get('delivery_date'),
                delivery_source=terms.get('delivery_source'),
                delivery_rule=terms.get('delivery_rule', 'UNCONFIRMED')).normalized()
        elif kind == 'SECURITY_CASH_SUBSTITUTION':
            SecurityCashSubstitution(event_id=event_id, revision='validation', **terms).normalized()
        elif status == 'VERIFIED':
            import math
            factor = float(terms.get('factor', float('nan')))
            if (terms.get('role') not in {'primary', 'secondary'} or not terms.get('provider')
                or terms.get('operation') not in {'identity', 'multiply', 'divide'}
                or not math.isfinite(factor) or factor <= 0
                or terms.get('target_basis') != 'as_traded'
                or terms.get('action_mapping') != 'security_distribution'
                or not terms.get('source_action_keys')
                or not (terms.get('source_action_revisions') or
                        (terms.get('source_snapshot_id') and terms.get('raw_data_hash')))):
                raise ValueError('Verified price basis requires explicit provider rules and exact original action evidence.')
        material = dict(kind=kind, event_id=event_id, terms_json=terms, documents_json=documents,
                        status=status, recorded_by=recorded_by,
                        published_at=None if publication is None else publication.isoformat(), supersedes_id=supersedes_id)
        digest = canonical_hash(material)
        with self.engine.begin() as conn:
            existing = conn.execute(select(economic_evidence.c.id).where(
                economic_evidence.c.revision_hash == digest)).scalar_one_or_none()
            if existing is not None:
                return int(existing)
            history = conn.execute(select(economic_evidence).where(economic_evidence.c.kind == kind,
                economic_evidence.c.event_id == event_id).order_by(economic_evidence.c.id)).mappings().all()
            if history and supersedes_id != history[-1]['id']:
                raise ValueError('A changed evidence revision must supersede the latest record.')
            if not history and supersedes_id is not None:
                raise ValueError('Cannot supersede an unknown or different event.')
            material['published_at'] = None if publication is None else publication.replace(tzinfo=None)
            return int(conn.execute(economic_evidence.insert().values(**material,
                revision_hash=digest, recorded_at=now.replace(tzinfo=None),
                record_hash=canonical_hash({'revision_hash': digest, 'recorded_at': now.isoformat()})
                )).inserted_primary_key[0])

    def list_economic_evidence(self, *, kind=None, known_at=None) -> list[dict]:
        from research.runtime import canonical_hash
        statement = select(economic_evidence).order_by(economic_evidence.c.id)
        if kind is not None:
            statement = statement.where(economic_evidence.c.kind == kind)
        if known_at is not None:
            cutoff = pd.Timestamp(known_at)
            if pd.isna(cutoff) or cutoff.tzinfo is None:
                raise ValueError('Evidence knowledge cutoff must include a timezone.')
            statement = statement.where(economic_evidence.c.recorded_at <= cutoff.tz_convert('UTC').tz_localize(None).to_pydatetime())
        with self.engine.connect() as conn:
            rows = [dict(row) for row in conn.execute(statement).mappings()]
        for row in rows:
            for key in ('published_at', 'recorded_at'):
                if row[key] is not None:
                    row[key] = row[key].replace(tzinfo=timezone.utc)
            if row.get('record_hash') is not None and row['record_hash'] != canonical_hash({
                'revision_hash': row['revision_hash'], 'recorded_at': row['recorded_at'].isoformat()}):
                raise ValueError('Economic evidence actual recording clock hash mismatch.')
        return rows

    def load_economic_view_binding(self, snapshot_id: int) -> dict | None:
        from research.runtime import canonical_hash
        with self.engine.connect() as conn:
            row = conn.execute(select(dataset_snapshots.c.economic_evidence_json,
                dataset_snapshots.c.economic_evidence_hash).where(dataset_snapshots.c.id == snapshot_id)).mappings().one()
        binding = row['economic_evidence_json']
        if binding is not None and canonical_hash(binding) != row['economic_evidence_hash']:
            raise ValueError('Economic view binding hash mismatch.')
        return binding

    def bind_economic_view(self, snapshot_id: int, binding: dict) -> None:
        from research.runtime import canonical_hash
        digest = canonical_hash(binding)
        with self.engine.begin() as conn:
            row = conn.execute(select(dataset_snapshots).where(dataset_snapshots.c.id == snapshot_id)).mappings().one()
            if row['economic_evidence_json'] == binding and row['economic_evidence_hash'] == digest:
                return
            if row['economic_evidence_json'] is not None:
                raise ValueError('An economic view revision requires a new snapshot.')
            if row['quality_json'].get('economic_evidence_hash') != binding.get('evidence_hash', digest):
                raise ValueError('Legacy snapshots cannot be retroactively bound to economic evidence.')
            changed = conn.execute(dataset_snapshots.update().where(dataset_snapshots.c.id == snapshot_id,
                dataset_snapshots.c.economic_evidence_json.is_(None)).values(
                    economic_evidence_json=binding, economic_evidence_hash=digest))
            if changed.rowcount != 1:
                raise ValueError('Concurrent economic binding conflict.')

    @staticmethod
    def _ingestion_record_hash(record) -> str:
        material = {key: record[key] for key in (
            "attempt_key", "input_contract_hash", "outcome", "payload_encoding", "payload_sha256",
            "requested_config_json", "diagnostic_json")}
        material["recorded_at"] = record["recorded_at"].isoformat()
        return sha256(json.dumps(material, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()

    def record_ingestion_attempt(self, *, attempt_key: str, requested_config: dict,
                                 sources: dict, outcome: str, diagnostic: dict,
                                 recorded_at: datetime) -> int:
        """Commit immutable rejected/captured inputs independently of snapshot writes."""
        if not attempt_key or outcome not in {"CAPTURED", "FETCH_FAILED", "PARSE_FAILED", "QUARANTINED"}:
            raise ValueError("Invalid ingestion identity or outcome.")
        if recorded_at.tzinfo is None:
            raise ValueError("Ingestion recording time must include a UTC offset.")
        def reject_credentials(value):
            if isinstance(value, Mapping):
                for key, item in value.items():
                    if str(key).lower() in {"authorization", "cookie", "set-cookie", "token", "api_key", "apikey", "password", "secret", "access_token"}:
                        raise ValueError("Ingestion evidence must redact credential fields before storage.")
                    reject_credentials(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    reject_credentials(item)
        reject_credentials({"sources": sources, "config": requested_config, "diagnostic": diagnostic})
        encoded = json.dumps(sources, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        config_hash = sha256(json.dumps(requested_config, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        record = dict(attempt_key=attempt_key, recorded_at=recorded_at.astimezone(timezone.utc).replace(tzinfo=None),
            requested_config_json=requested_config, input_contract_hash=config_hash, outcome=outcome,
            payload_encoding="gzip-json-v1", payload_blob=gzip.compress(encoded, mtime=0),
            payload_sha256=sha256(encoded).hexdigest(), diagnostic_json=diagnostic)
        record["record_hash"] = self._ingestion_record_hash(record)
        with self.engine.begin() as connection:
            existing = connection.execute(select(data_ingestion_attempts).where(
                data_ingestion_attempts.c.attempt_key == attempt_key)).mappings().one_or_none()
            if existing is not None:
                if existing["record_hash"] != record["record_hash"]:
                    raise ValueError("Existing ingestion attempt has different immutable content.")
                self._verified_ingestion_sources(existing)
                return int(existing["id"])
            return int(connection.execute(data_ingestion_attempts.insert().values(**record)).inserted_primary_key[0])

    def _verified_ingestion_sources(self, record) -> dict:
        if record["payload_encoding"] != "gzip-json-v1" or self._ingestion_record_hash(record) != record["record_hash"]:
            raise ValueError("Ingestion evidence metadata hash is invalid.")
        try:
            payload = gzip.decompress(record["payload_blob"])
        except (OSError, EOFError) as error:
            raise ValueError("Ingestion evidence payload is corrupt.") from error
        if sha256(payload).hexdigest() != record["payload_sha256"]:
            raise ValueError("Ingestion evidence payload hash is invalid.")
        return json.loads(payload)

    def load_ingestion_attempt(self, identifier: int) -> dict:
        with self.engine.connect() as connection:
            record = connection.execute(select(data_ingestion_attempts).where(
                data_ingestion_attempts.c.id == identifier)).mappings().one()
        return {"id": identifier, "attempt_key": record["attempt_key"], "outcome": record["outcome"],
            "recorded_at": record["recorded_at"].replace(tzinfo=timezone.utc).isoformat(),
            "requested_config": record["requested_config_json"], "sources": self._verified_ingestion_sources(record),
            "diagnostic": record["diagnostic_json"], "record_hash": record["record_hash"]}

    def snapshot_contract(self, snapshot_id: int) -> dict | None:
        from data.quality import input_contract_hash
        with self.engine.connect() as connection:
            row = connection.execute(select(dataset_snapshots).where(dataset_snapshots.c.id == snapshot_id)).mappings().one()
        contract = row["input_contract_json"]
        if contract is None:
            if row["input_contract_hash"] is not None:
                raise ValueError("Snapshot input contract is missing while its hash is present.")
            return None
        if input_contract_hash(contract) != row["input_contract_hash"]:
            raise ValueError("Snapshot input contract hash is invalid.")
        return dict(contract)

    def save_quality_decision(self, decision: DataQualityDecision) -> int:
        """Insert one immutable decision after exact source-issue validation."""
        return self.save_quality_decisions([decision])[0]

    def save_quality_decisions(self, decisions: Sequence[DataQualityDecision]) -> list[int]:
        """Validate each immutable source once and insert one atomic review batch."""
        from data.decision_dependencies import economic_dependency_sources
        source_ids = {item.source_snapshot_id for item in decisions if item.dependency_spec is not None}
        verified_sources = {identifier: economic_dependency_sources(self, identifier) for identifier in source_ids}
        with self.engine.begin() as connection:
            return [self._save_quality_decision(connection, decision,
                verified_sources.get(decision.source_snapshot_id)) for decision in decisions]

    def _save_quality_decision(self, conn, decision: DataQualityDecision, verified_sources) -> int:
        snapshot = conn.execute(
            select(dataset_snapshots).where(
                dataset_snapshots.c.id == decision.source_snapshot_id
            )
        ).mappings().one_or_none()
        if snapshot is None:
            raise ValueError(
                f"Unknown source dataset snapshot {decision.source_snapshot_id}."
            )
        report = DataQualityReport.from_dict(snapshot["quality_json"])
        if report.status != DataQualityStatus.BLOCKED:
            raise ValueError("Only a blocked source snapshot can be adjudicated.")
        if report.source_snapshot_id is not None:
            raise ValueError("Derived snapshots cannot be adjudication sources.")
        if report.raw_data_hash != decision.raw_data_hash:
            raise ValueError("Decision raw_data_hash does not match the source snapshot.")
        issue = next(
            (
                item
                for item in report.issues
                if item.severity == QualitySeverity.BLOCK
                and item.fingerprint == decision.issue_fingerprint
            ),
            None,
        )
        if issue is None:
            raise ValueError("Decision fingerprint is not a blocking source issue.")
        if (
            issue.code != decision.issue_code
            or issue.ticker != decision.ticker
            or issue.session is None
            or not decision.start_date <= issue.session <= decision.end_date
        ):
            raise ValueError("Decision code, ticker, or date scope does not match.")

        if decision.dependency_spec is not None:
            from data.decision_dependencies import decision_dependency_spec, dependency_hash
            spec_config = Config(**dict(decision.dependency_spec["thresholds"]))
            spec = decision_dependency_spec(decision, spec_config)
            if (report.quality_model_version != spec["quality_model_version"]
                    or report.raw_hash_model != spec["raw_hash_model"]):
                raise ValueError("Reusable decisions require current-model source evidence.")
            if (spec != decision.to_dict(include_hash=False)["dependency_spec_json"]
                    or dependency_hash(spec, verified_sources) != decision.dependency_hash):
                raise ValueError("Decision dependencies do not match the source evidence.")
        if decision.inherited_from_decision_id is not None:
            parent_row = conn.execute(select(data_quality_decisions).where(
                data_quality_decisions.c.id == decision.inherited_from_decision_id)).mappings().one_or_none()
            if parent_row is None:
                raise ValueError("Inherited decision requires an existing immutable parent.")
            parent = DataQualityDecision.from_record(parent_row)
            if (parent.decision_hash != parent_row["decision_hash"] or parent.dependency_spec is None
                    or parent.dependency_hash != decision.dependency_hash
                    or parent.dependency_spec != decision.dependency_spec
                    or parent.disposition != decision.disposition):
                raise ValueError("Inherited decision differs from its approved parent dependencies.")

        existing = conn.execute(
            select(data_quality_decisions).where(
                data_quality_decisions.c.source_snapshot_id
                == decision.source_snapshot_id,
                data_quality_decisions.c.issue_fingerprint
                == decision.issue_fingerprint,
            )
        ).mappings().one_or_none()
        if existing is not None:
            if existing["decision_hash"] != decision.decision_hash:
                raise ValueError(
                    "Data quality decisions are immutable; create a new source snapshot."
                )
            return int(existing["id"])

        values = decision.to_dict()
        values["decided_at"] = decision.decided_at
        result = conn.execute(data_quality_decisions.insert().values(**values))
        return int(result.inserted_primary_key[0])

    def quality_decisions(
        self, source_snapshot_id: int
    ) -> tuple[DataQualityDecision, ...]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(data_quality_decisions)
                .where(
                    data_quality_decisions.c.source_snapshot_id
                    == int(source_snapshot_id)
                )
                .order_by(data_quality_decisions.c.id)
            ).mappings().all()
        return tuple(DataQualityDecision.from_record(row) for row in rows)

    def adjudicated_report(
        self,
        source_snapshot_id: int,
        *,
        config: Config | None = None,
    ) -> DataQualityReport:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(dataset_snapshots.c.quality_json).where(
                    dataset_snapshots.c.id == int(source_snapshot_id)
                )
            ).scalar_one_or_none()
        if row is None:
            raise KeyError(f"Unknown dataset snapshot {source_snapshot_id}.")
        report = DataQualityReport.from_dict(row)
        sources = self.verified_snapshot_sources(source_snapshot_id)
        if self.load_economic_view_binding(source_snapshot_id) is not None:
            from data.economic_view import load_economic_view
            view = load_economic_view(self, source_snapshot_id)
            sources = {'primary': view.primary, 'secondary': view.secondary}
        contract = self.snapshot_contract(source_snapshot_id)
        if contract is not None:
            from data.quality import config_from_input_contract, assert_config_matches_contract
            if config is not None:
                assert_config_matches_contract(config, contract)
            config = config_from_input_contract(contract, db_url=str(self.engine.url))
        return apply_data_quality_decisions(
            report,
            self.quality_decisions(source_snapshot_id),
            source_snapshot_id=source_snapshot_id,
            primary=sources.get("primary"),
            secondary=sources.get("secondary"),
            config=config,
        )

    def upsert_metadata(
        self,
        metadata: Mapping[str, Mapping[str, object]],
        *,
        source: str,
    ) -> int:
        now = datetime.now(timezone.utc)
        rows = []
        for ticker, item in metadata.items():
            raw = dict(item)
            rows.append(
                {
                    "ticker": ticker.upper(),
                    "source": source.lower(),
                    "name": raw.get("name") or raw.get("description"),
                    "asset_type": raw.get("assetType") or raw.get("asset_type"),
                    "exchange": raw.get("exchangeCode") or raw.get("exchange"),
                    "listing_date": raw.get("startDate") or raw.get("listing_date"),
                    "delisting_date": raw.get("endDate") or raw.get("delisting_date"),
                    "leveraged_or_inverse": int(bool(raw.get("leveraged_or_inverse", False))),
                    "metadata_json": raw,
                    "fetched_at": now,
                }
            )
        if not rows:
            return 0
        with self.engine.begin() as conn:
            upsert(
                conn,
                security_master,
                rows,
                index_elements=["ticker", "source"],
                update_columns=[
                    "name", "asset_type", "exchange", "listing_date",
                    "delisting_date", "leveraged_or_inverse", "metadata_json",
                    "fetched_at",
                ],
            )
        return len(rows)

    def upsert_raw_bars(self, bars: Mapping[str, pd.DataFrame], *, source: str) -> int:
        source = source.lower()
        now = datetime.now(timezone.utc)
        proposed: list[dict[str, object]] = []
        keys: list[tuple[str, str]] = []
        for ticker, frame in bars.items():
            for session, row in frame.sort_index().iterrows():
                record: dict[str, object] = {
                    "ticker": ticker.upper(),
                    "date": _date_str(session),
                    "source": source,
                    "fetched_at": now,
                }
                for frame_column, db_column in _BAR_MAP.items():
                    record[db_column] = _opt_float(row.get(frame_column))
                proposed.append(record)
                keys.append((ticker.upper(), _date_str(session)))
        if not proposed:
            return 0

        tickers = sorted({key[0] for key in keys})
        dates = sorted({key[1] for key in keys})
        stmt = select(raw_market_data).where(
            and_(
                raw_market_data.c.source == source,
                raw_market_data.c.ticker.in_(tickers),
                raw_market_data.c.date.in_(dates),
            )
        )
        with self.engine.begin() as conn:
            existing = {
                (row.ticker, row.date): row._mapping
                for row in conn.execute(stmt)
            }
            revisions: list[dict[str, object]] = []
            for record in proposed:
                key = (str(record["ticker"]), str(record["date"]))
                previous = existing.get(key)
                revision = 1
                if previous is not None:
                    changed = False
                    for field in _BAR_FIELDS:
                        if _different(previous[field], record[field]):
                            changed = True
                            revisions.append(
                                {
                                    "dataset_table": "raw_market_data",
                                    "ticker": record["ticker"],
                                    "date": record["date"],
                                    "field": field,
                                    "old_value": previous[field],
                                    "new_value": record[field],
                                    "source": source,
                                    "detected_at": now,
                                }
                            )
                    revision = int(previous["revision"]) + (1 if changed else 0)
                record["revision"] = revision
            if revisions:
                conn.execute(data_revisions.insert(), revisions)
            upsert(
                conn,
                raw_market_data,
                proposed,
                index_elements=["ticker", "date", "source"],
                update_columns=[*_BAR_FIELDS, "revision", "fetched_at"],
            )
        return len(proposed)

    def upsert_actions(self, actions: Iterable[CorporateAction]) -> int:
        now = datetime.now(timezone.utc)
        rows = []
        for raw in actions:
            action = raw.normalized()
            rows.append(
                {
                    "ticker": action.ticker,
                    "ex_date": str(action.ex_date.date()),
                    "action_type": action.action_type,
                    "cash_amount": action.cash_amount,
                    "split_factor": action.split_factor,
                    "payment_date": None if action.payment_date is None else _date_str(action.payment_date),
                    "payment_source": action.payment_source,
                    "status": action.status,
                    "source": action.source,
                    "fetched_at": now,
                }
            )
        if not rows:
            return 0
        with self.engine.begin() as conn:
            keys = {
                (str(row["ticker"]), str(row["ex_date"]), str(row["action_type"]), str(row["source"]))
                for row in rows
            }
            tickers = sorted({item[0] for item in keys})
            dates = sorted({item[1] for item in keys})
            existing = {
                (row.ticker, row.ex_date, row.action_type, row.source): row._mapping
                for row in conn.execute(
                    select(corporate_actions).where(
                        and_(
                            corporate_actions.c.ticker.in_(tickers),
                            corporate_actions.c.ex_date.in_(dates),
                        )
                    )
                )
            }
            action_revisions: list[dict[str, object]] = []
            for row in rows:
                key = (
                    row["ticker"], row["ex_date"], row["action_type"], row["source"]
                )
                previous = existing.get(key)
                if previous is None:
                    continue
                for field in ("cash_amount", "split_factor"):
                    if _different(previous[field], row[field]):
                        action_revisions.append(
                            {
                                "dataset_table": "corporate_actions",
                                "ticker": row["ticker"],
                                "date": row["ex_date"],
                                "field": field,
                                "old_value": previous[field],
                                "new_value": row[field],
                                "old_text": None,
                                "new_text": None,
                                "source": row["source"],
                                "detected_at": now,
                            }
                        )
                for field in ("payment_date", "payment_source"):
                    if previous[field] != row[field]:
                        action_revisions.append({
                            "dataset_table": "corporate_actions", "ticker": row["ticker"],
                            "date": row["ex_date"], "field": field,
                            "old_value": None, "new_value": None,
                            "old_text": previous[field], "new_text": row[field],
                            "source": row["source"], "detected_at": now,
                        })
            if action_revisions:
                conn.execute(data_revisions.insert(), action_revisions)
            upsert(
                conn,
                corporate_actions,
                rows,
                index_elements=["ticker", "ex_date", "action_type", "source"],
                update_columns=["cash_amount", "split_factor", "status", "payment_date", "payment_source", "fetched_at"],
            )
        return len(rows)

    def get_raw_bars(
        self,
        tickers: Sequence[str],
        *,
        source: str,
        start: str | None = None,
        end: str | None = None,
    ) -> dict[str, pd.DataFrame]:
        stmt = select(raw_market_data).where(
            and_(
                raw_market_data.c.source == source.lower(),
                raw_market_data.c.ticker.in_([ticker.upper() for ticker in tickers]),
            )
        )
        if start:
            stmt = stmt.where(raw_market_data.c.date >= start)
        if end:
            stmt = stmt.where(raw_market_data.c.date <= end)
        stmt = stmt.order_by(raw_market_data.c.ticker, raw_market_data.c.date)
        with self.engine.connect() as conn:
            frame = pd.read_sql(stmt, conn)
        result: dict[str, pd.DataFrame] = {}
        if frame.empty:
            return result
        for ticker, group in frame.groupby("ticker"):
            item = group[["date", *_BAR_FIELDS]].copy()
            item["date"] = pd.to_datetime(item["date"])
            item = item.set_index("date").rename(columns={value: key for key, value in _BAR_MAP.items()})
            result[str(ticker)] = item[[column for column in _BAR_MAP if column in item]]
        return result

    def get_actions(
        self,
        tickers: Sequence[str],
        *,
        source: str,
        start: str | None = None,
        end: str | None = None,
    ) -> tuple[CorporateAction, ...]:
        stmt = select(corporate_actions).where(
            and_(
                corporate_actions.c.source == source.lower(),
                corporate_actions.c.ticker.in_([ticker.upper() for ticker in tickers]),
            )
        )
        if start:
            stmt = stmt.where(corporate_actions.c.ex_date >= start)
        if end:
            stmt = stmt.where(corporate_actions.c.ex_date <= end)
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return tuple(
            CorporateAction(
                ticker=row["ticker"],
                ex_date=pd.Timestamp(row["ex_date"]),
                action_type=row["action_type"],
                cash_amount=row["cash_amount"],
                split_factor=row["split_factor"],
                payment_date=None if row.get("payment_date") is None else pd.Timestamp(row["payment_date"]),
                payment_source=row.get("payment_source"),
                status=row["status"],
                source=row["source"],
            )
            for row in rows
        )

    def create_snapshot(
        self,
        report: DataQualityReport,
        *,
        as_of: str,
        start_date: str | None,
        end_date: str | None,
        bars: Mapping[str, pd.DataFrame],
        actions: Iterable[CorporateAction],
        source_by_ticker: Mapping[str, str],
        secondary_payload: ProviderPayload | None = None,
        primary_metadata: Mapping[str, Mapping[str, object]] | None = None,
        input_contract: dict | None = None,
        ingestion_attempt_id: int | None = None,
        economic_binding: dict | None = None,
    ) -> int:
        from data.quality import input_contract_hash, validate_snapshot_storage_payload
        from research.runtime import canonical_hash
        actions = tuple(actions)
        validate_snapshot_storage_payload(ProviderPayload(dict(bars), actions, dict(primary_metadata or {}), report.primary_source))
        if secondary_payload is not None:
            validate_snapshot_storage_payload(secondary_payload)
        contract_hash = None if input_contract is None else input_contract_hash(input_contract)
        if getattr(report, "input_contract_hash", None) != contract_hash:
            raise ValueError("Snapshot report and input contract identity differ.")
        if not report.content_hash:
            raise ValueError("A dataset snapshot requires a content hash.")
        if economic_binding is not None:
            material = {key: value for key, value in economic_binding.items() if key != 'evidence_hash'}
            if (economic_binding.get('version') != 'economic_view_v1'
                or economic_binding.get('evidence_hash') != canonical_hash(material)
                or report.economic_evidence_hash != economic_binding['evidence_hash']
                or report.raw_data_hash != economic_binding.get('raw_data_hash')):
                raise ValueError('Snapshot report and economic interpretation identities differ.')
        elif report.economic_evidence_hash is not None:
            raise ValueError('Economic QA requires its immutable view binding.')
        with self.engine.begin() as conn:
            existing = conn.execute(
                select(dataset_snapshots.c.id).where(
                    dataset_snapshots.c.content_hash == report.content_hash
                )
            ).scalar_one_or_none()
            if existing is not None:
                return int(existing)
            result = conn.execute(
                dataset_snapshots.insert().values(
                    as_of=as_of,
                    start_date=start_date,
                    end_date=end_date,
                    primary_source=report.primary_source,
                    secondary_source=report.secondary_source,
                    content_hash=report.content_hash,
                    status=report.status.value,
                    decision_set_hash=report.decision_set_hash,
                    quality_json=report.to_dict(),
                    source_metadata_json={
                        "primary": {ticker: dict(item) for ticker, item in (primary_metadata or {}).items()},
                        "secondary": None if secondary_payload is None else {
                            ticker: dict(item) for ticker, item in secondary_payload.metadata.items()},
                    },
                    input_contract_json=input_contract,
                    input_contract_hash=contract_hash,
                    ingestion_attempt_id=ingestion_attempt_id,
                    economic_evidence_json=economic_binding,
                    economic_evidence_hash=(None if economic_binding is None else canonical_hash(economic_binding)),
                )
            )
            snapshot_id = int(result.inserted_primary_key[0])
            bar_rows: list[dict[str, object]] = []
            action_rows: list[dict[str, object]] = []

            def append_payload(
                payload_bars: Mapping[str, pd.DataFrame],
                payload_actions: Iterable[CorporateAction],
                *,
                role: str,
                sources: Mapping[str, str],
            ) -> None:
                for ticker, frame in payload_bars.items():
                    for session, row in frame.sort_index().iterrows():
                        bar_rows.append(
                            {
                                "snapshot_id": snapshot_id,
                                "ticker": ticker.upper(),
                                "date": _date_str(session),
                                "role": role,
                                "source": sources[ticker].lower(),
                                **{
                                    db_column: _opt_float(row.get(frame_column))
                                    for frame_column, db_column in _BAR_MAP.items()
                                },
                            }
                        )
                for raw_action in payload_actions:
                    action = raw_action.normalized()
                    action_rows.append(
                        {
                            "snapshot_id": snapshot_id,
                            "ticker": action.ticker,
                            "ex_date": str(action.ex_date.date()),
                            "action_type": action.action_type,
                            "role": role,
                            "cash_amount": action.cash_amount,
                            "split_factor": action.split_factor,
                            "payment_date": None if action.payment_date is None else _date_str(action.payment_date),
                            "payment_source": action.payment_source,
                            "status": action.status,
                            "source": action.source,
                        }
                    )

            append_payload(
                bars, actions, role="primary", sources=source_by_ticker
            )
            if secondary_payload is not None:
                secondary_sources = {
                    ticker: str(
                        secondary_payload.metadata.get(ticker, {}).get(
                            "source", secondary_payload.source
                        )
                    )
                    for ticker in secondary_payload.bars
                }
                append_payload(
                    secondary_payload.bars,
                    secondary_payload.actions,
                    role="secondary",
                    sources=secondary_sources,
                )
            for start in range(0, len(bar_rows), 1000):
                conn.execute(dataset_snapshot_bars.insert(), bar_rows[start:start + 1000])
            if action_rows:
                conn.execute(dataset_snapshot_actions.insert(), action_rows)
            return snapshot_id

    def load_snapshot(
        self, snapshot_id: int, *, role: str = "primary"
    ) -> ProviderPayload:
        if role not in {"primary", "secondary"}:
            raise ValueError("Snapshot role must be primary or secondary.")
        with self.engine.connect() as conn:
            snapshot = conn.execute(
                select(dataset_snapshots.c.id, dataset_snapshots.c.primary_source,
                       dataset_snapshots.c.secondary_source, dataset_snapshots.c.source_metadata_json)
                .where(dataset_snapshots.c.id == snapshot_id)
            ).mappings().one_or_none()
            if snapshot is None:
                raise KeyError(f"Unknown dataset snapshot {snapshot_id}.")
            bar_rows = conn.execute(
                select(dataset_snapshot_bars)
                .where(
                    dataset_snapshot_bars.c.snapshot_id == snapshot_id,
                    dataset_snapshot_bars.c.role == role,
                )
                .order_by(dataset_snapshot_bars.c.ticker, dataset_snapshot_bars.c.date)
            ).mappings().all()
            action_rows = conn.execute(
                select(dataset_snapshot_actions)
                .where(
                    dataset_snapshot_actions.c.snapshot_id == snapshot_id,
                    dataset_snapshot_actions.c.role == role,
                )
                .order_by(dataset_snapshot_actions.c.ticker, dataset_snapshot_actions.c.ex_date)
            ).mappings().all()
        grouped: dict[str, list[Mapping[str, object]]] = {}
        for row in bar_rows:
            grouped.setdefault(str(row["ticker"]), []).append(row)
        bars: dict[str, pd.DataFrame] = {}
        metadata: dict[str, dict[str, object]] = {}
        for ticker, rows in grouped.items():
            frame = pd.DataFrame(rows)
            frame["date"] = pd.to_datetime(frame["date"])
            frame = frame.set_index("date").rename(
                columns={value: key for key, value in _BAR_MAP.items()}
            )
            bars[ticker] = frame[list(_BAR_MAP)].astype(float)
            source = str(rows[0]["source"])
            split_basis = (
                "as_traded"
                if source == "tiingo"
                else "current_share_basis"
                if source.startswith("yahoo")
                else "unknown"
            )
            metadata[ticker] = {
                "source": source,
                "price_split_basis": split_basis,
                "dividend_split_basis": split_basis,
            }
        actions = tuple(
            CorporateAction(
                ticker=str(row["ticker"]),
                ex_date=pd.Timestamp(row["ex_date"]),
                action_type=str(row["action_type"]),
                cash_amount=float(row["cash_amount"]),
                split_factor=float(row["split_factor"]),
                payment_date=None if row.get("payment_date") is None else pd.Timestamp(row["payment_date"]),
                payment_source=row.get("payment_source"),
                status=str(row["status"]),
                source=str(row["source"]),
            )
            for row in action_rows
        )
        frozen_metadata = snapshot.get("source_metadata_json")
        if frozen_metadata is not None:
            metadata = dict(frozen_metadata.get(role) or {})
        return ProviderPayload(
            bars=bars,
            actions=actions,
            metadata=metadata,
            source=str(snapshot[f"{role}_source"]),
        )

    def load_snapshot_sources(self, snapshot_id: int) -> dict[str, ProviderPayload]:
        with self.engine.connect() as conn:
            snapshot = conn.execute(select(dataset_snapshots.c.primary_source,
                dataset_snapshots.c.secondary_source).where(dataset_snapshots.c.id == snapshot_id)).mappings().one_or_none()
        if snapshot is None:
            raise KeyError(snapshot_id)
        # An empty publication remains part of the immutable source identity.
        # Inferring roles from bar rows erased total provider failures and made
        # their original content hash impossible to verify after reloading.
        roles = [role for role in ("primary", "secondary") if snapshot[f"{role}_source"] is not None]
        return {role: self.load_snapshot(snapshot_id, role=role) for role in roles}

    def verified_snapshot_sources(self, snapshot_id: int, *, require_actionable: bool = False) -> dict[str, ProviderPayload]:
        """Verify the recorded version without changing historical QA or hashes."""
        with self.engine.connect() as connection:
            quality = connection.execute(select(dataset_snapshots.c.quality_json).where(
                dataset_snapshots.c.id == snapshot_id)).scalar_one()
        payloads = self.load_snapshot_sources(snapshot_id)
        if "primary" not in payloads:
            raise ValueError("Snapshot has no immutable primary evidence.")
        if require_actionable and not DataQualityReport.from_dict(quality).actionable:
            raise ValueError("Snapshot is not actionable under the current quality model.")
        if not verify_raw_market_data_hash(payloads["primary"], payloads.get("secondary"),
            expected_hash=quality.get("raw_data_hash"), hash_model=quality.get("raw_hash_model")):
            raise ValueError("Immutable snapshot raw content hash no longer matches its evidence.")
        return payloads

    def revisions(self, ticker: str | None = None) -> pd.DataFrame:
        stmt = select(data_revisions).order_by(data_revisions.c.id)
        if ticker:
            stmt = stmt.where(data_revisions.c.ticker == ticker.upper())
        with self.engine.connect() as conn:
            return pd.read_sql(stmt, conn)
