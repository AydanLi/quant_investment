"""Verified economic interpretation over unchanged supplier publications.

The only added event is a distribution of another security. Supplier encodings
and issuer terms remain separate: an issuer notice cannot authorize a fitted
price factor, and a supplier's synthetic split cannot create actual shares.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Mapping, Sequence

import numpy as np
import pandas as pd

from data.economic_models import ECONOMIC_VIEW_VERSION, SecurityDistribution, SecurityCashSubstitution
from data.models import CorporateAction, DataQualityIssue, ProviderPayload, QualitySeverity
from data.quality import raw_market_data_hash
from research.runtime import canonical_hash


SUPPORT_ROLE = "CORPORATE_ACTION_SUPPORT"
SIGNAL_MODEL = "causal_total_return_v1"


def _utc(value: object) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp) or timestamp.tzinfo is None:
        raise ValueError("Economic evidence time must be valid and timezone-aware.")
    return timestamp.tz_convert("UTC")


def _record_copy(record: Mapping) -> dict:
    result = dict(record)
    for key in ("published_at", "recorded_at"):
        if result.get(key) is not None:
            result[key] = _utc(result[key]).isoformat()
    material = {key: result[key] for key in (
        "kind", "event_id", "terms_json", "documents_json", "status", "recorded_by",
        "published_at", "supersedes_id")}
    if canonical_hash(material) != result.get("revision_hash"):
        raise ValueError("Economic evidence revision hash no longer matches its content.")
    expected_record_hash = canonical_hash({"revision_hash": result["revision_hash"],
        "recorded_at": result["recorded_at"]})
    if (result.get("record_hash") is not None and result["record_hash"] != expected_record_hash
            or result.get("record_hash") is None and result["status"] != "DRAFT"):
        raise ValueError("Economic evidence actual receipt time is not verified.")
    if not result["documents_json"]:
        raise ValueError("Economic evidence requires source documents.")
    return result


def select_economic_evidence(records: Sequence[Mapping], *, known_at: object,
                             use: str = "HISTORICAL_RESEARCH") -> list[dict]:
    """Select immutable revisions by the declared knowledge clock."""
    if use not in {"HISTORICAL_RESEARCH", "LOCAL_REPLAY", "PROSPECTIVE", "BROKER_ACCOUNT"}:
        raise ValueError("Unknown economic evidence use.")
    cutoff = _utc(known_at)
    latest = {}
    for original in records:
        record = _record_copy(original)
        publication = record.get("published_at")
        if use in {"PROSPECTIVE", "BROKER_ACCOUNT"}:
            # Receipt controls revisions, including unpublished revocations.
            # Filtering publication first would fall back to an obsolete proof.
            if _utc(record["recorded_at"]) > cutoff:
                continue
        elif _utc(publication or record["recorded_at"]) > cutoff:
            continue
        key = (record["kind"], record["event_id"])
        prior = latest.get(key)
        if prior is None or int(record["id"]) > int(prior["id"]):
            latest[key] = record
    if use in {"PROSPECTIVE", "BROKER_ACCOUNT"}:
        for record in latest.values():
            if record["status"] == "VERIFIED" and (
                    record.get("published_at") is None or _utc(record["published_at"]) > cutoff):
                raise ValueError("Verified economic evidence lacks a timely publication for prospective use.")
    return sorted(latest.values(), key=lambda record: int(record["id"]))


def support_requirements_for_distribution(records: Sequence[Mapping], *,
                                           strategy_tickers: Sequence[str],
                                           start: object, end: object | None) -> list[dict]:
    """Support quotes do not expand the independently approved strategy pool."""
    lower = pd.Timestamp(start)
    upper = None if end is None else pd.Timestamp(end)
    requirements = []
    for record in records:
        if record["kind"] != "SECURITY_DISTRIBUTION" or record["status"] not in {"DRAFT", "VERIFIED"}:
            continue
        terms = record["terms_json"]
        ex_date = pd.Timestamp(terms["ex_date"])
        if (terms["ticker"] not in strategy_tickers or ex_date < lower
                or (upper is not None and ex_date > upper)):
            continue
        requirements.append({"ticker": terms["recipient_ticker"], "event_id": record["event_id"],
            "ex_date": str(ex_date.date()), "quote_start": str(lower.date()),
            "quote_end": None if upper is None else str(upper.date()),
            "data_role": SUPPORT_ROLE})
    return sorted(requirements, key=lambda item: (item["ticker"], item["event_id"]))


@dataclass(frozen=True)
class EconomicView:
    raw_sources: Mapping[str, ProviderPayload]
    primary: ProviderPayload
    secondary: ProviderPayload | None
    distributions: tuple[SecurityDistribution, ...]
    support_tickers: tuple[str, ...]
    binding: dict
    issues: tuple[DataQualityIssue, ...] = ()
    cash_substitutions: tuple[SecurityCashSubstitution, ...] = ()

    @property
    def evidence_hash(self) -> str:
        return self.binding["evidence_hash"]

    def adjusted_frames(self, config) -> dict[str, pd.DataFrame]:
        """Return signal series and raw quote coverage on the benchmark calendar."""
        from data.adjustments import locally_adjust_ohlcv
        if self.issues:
            raise ValueError("Economic view has unresolved evidence; raw diagnostics cannot become signal data.")
        benchmark = self.primary.bars.get(config.benchmark)
        if benchmark is None or benchmark.empty:
            raise ValueError("Economic data requires the benchmark session calendar.")
        sessions = pd.DatetimeIndex(benchmark.index).tz_localize(None).normalize()
        result = {}
        for ticker, raw in self.primary.bars.items():
            frame = raw.copy(deep=True).sort_index()
            frame.index = pd.DatetimeIndex(frame.index).tz_localize(None).normalize()
            frame = frame.loc[frame.index.intersection(sessions)]
            actions = tuple(action for action in self.primary.actions if action.ticker == ticker)
            if ticker == config.fear_gauge:
                frame["Adjusted Close"] = frame["Close"]
                frame["Signal Total Return Close"] = frame["Close"]
                frame.attrs["corporate_actions"] = ()
            else:
                frame = locally_adjust_ohlcv(frame, actions, support_prices=self.primary.bars)
            frame.attrs["security_metadata"] = dict(self.primary.metadata.get(ticker, {}))
            result[ticker] = frame
        return result


def _basis_rule(payload: ProviderPayload, record: Mapping, *, role: str,
                event_id: str, raw_hash: str) -> tuple[ProviderPayload, set[str]]:
    terms = record["terms_json"]
    ticker = terms["ticker"]
    provider = payload.metadata.get(ticker, {}).get("source", payload.source.split("+")[0])
    factor = float(terms["factor"])
    operation = terms["operation"]
    fields = tuple(terms.get("fields", ()))
    if (terms.get("event_id") != event_id or terms.get("role") != role
            or terms.get("provider") != provider or terms.get("target_basis") != "as_traded"
            or terms.get("action_mapping") != "security_distribution"
            or operation not in {"identity", "multiply", "divide"}
            or not np.isfinite(factor) or factor <= 0.
            or not set(fields).issubset({"Open", "High", "Low", "Close", "Volume", "Dividend"})):
        raise ValueError("Price basis evidence does not identify an approved supplier rule.")
    if role == "primary" and (operation != "identity" or factor != 1. or fields):
        raise ValueError("Primary execution must retain as-traded supplier prices.")
    if operation == "identity" and factor != 1.:
        raise ValueError("Identity price evidence cannot specify a non-unit factor.")
    start, end = pd.Timestamp(terms["start_date"]), pd.Timestamp(terms["end_date"])
    if pd.isna(start) or pd.isna(end) or start > end:
        raise ValueError("Price basis evidence requires a bounded valid interval.")
    keys = set(terms.get("source_action_keys", ()))
    revisions = dict(terms.get("source_action_revisions", {}))
    if not keys:
        raise ValueError("Price basis evidence must identify the original supplier action.")
    actions = {action.action_key: action for action in payload.actions}
    if not keys.issubset(actions):
        raise ValueError("Price basis source action is missing from the immutable publication.")
    if revisions:
        if set(revisions) != keys or any(actions[key].revision_hash != revisions[key] for key in keys):
            raise ValueError("Price basis source action revision changed; review is required.")
    elif terms.get("raw_data_hash") != raw_hash or not terms.get("source_snapshot_id"):
        raise ValueError("Price basis evidence lacks exact original action identity.")
    result_bars = dict(payload.bars)
    frame = result_bars[ticker].copy(deep=True)
    multiplier = 1. if operation == "identity" else factor if operation == "multiply" else 1. / factor
    for field in fields:
        if field == "Dividend":
            continue
        if field not in frame:
            raise ValueError(f"Price basis source lacks {field}.")
        frame.loc[start:end, field] *= multiplier
    result_bars[ticker] = frame
    remaining = []
    for original in payload.actions:
        if original.action_key in keys:
            continue
        action = original
        if ("Dividend" in fields and action.ticker == ticker and action.action_type == "dividend"
                and start <= action.ex_date <= end):
            action = replace(action, cash_amount=action.cash_amount * multiplier)
        remaining.append(action)
    return replace(payload, bars=result_bars, actions=tuple(remaining)), keys


def build_economic_view(raw_sources: Mapping[str, ProviderPayload], evidence_records: Sequence[Mapping], *,
                        known_at: object, use: str = "HISTORICAL_RESEARCH",
                        support_requirements: Sequence[Mapping] | None = None,
                        account_ref: str | None = None) -> EconomicView:
    """Apply verified issuer terms and separately verified supplier mappings."""
    if "primary" not in raw_sources:
        raise ValueError("Economic view requires immutable primary data.")
    selected = select_economic_evidence(evidence_records, known_at=known_at, use=use)
    raw_hash = raw_market_data_hash(raw_sources["primary"], raw_sources.get("secondary"))
    sources = {role: replace(payload, bars=dict(payload.bars), metadata={
        ticker: dict(metadata) for ticker, metadata in payload.metadata.items()})
        for role, payload in raw_sources.items()}
    issues, distributions, used_records = [], [], []
    def block(code, message, terms=None):
        terms = terms or {}
        issues.append(DataQualityIssue(QualitySeverity.BLOCK, code, message,
            ticker=terms.get("ticker"), session=terms.get("ex_date")))
    for record in selected:
        if record["kind"] != "SECURITY_DISTRIBUTION":
            continue
        terms = record["terms_json"]
        parent = sources["primary"].bars.get(terms["ticker"])
        if parent is None or parent.empty:
            continue
        ex_date = pd.Timestamp(terms["ex_date"])
        if not parent.index.min() <= ex_date <= parent.index.max():
            continue
        used_records.append(record)
        if record["status"] != "VERIFIED":
            block("SECURITY_DISTRIBUTION_EVIDENCE_PENDING", "Issuer event is not independently verified.", terms)
            continue
        distribution = SecurityDistribution(ticker=terms["ticker"], recipient_ticker=terms["recipient_ticker"],
            ex_date=ex_date, ratio=float(terms["ratio"]), event_id=record["event_id"],
            revision=record["revision_hash"], delivery_date=terms.get("delivery_date"),
            delivery_source=terms.get("delivery_source"), delivery_rule=terms.get("delivery_rule", "UNCONFIRMED")).normalized()
        matching = [item for item in selected if item["kind"] == "PRICE_BASIS"
                    and item["terms_json"].get("event_id") == record["event_id"]]
        event_sources = dict(sources)
        event_valid = True
        for role in ("primary", "secondary"):
            rules = [item for item in matching if item["terms_json"].get("role") == role]
            used_records.extend(rules)
            if role not in event_sources or len(rules) != 1 or rules[0]["status"] != "VERIFIED":
                block("SECURITY_DISTRIBUTION_PRICE_BASIS_UNCONFIRMED",
                      f"{role} supplier representation requires its own verified evidence.", terms)
                event_valid = False
                continue
            try:
                if pd.Timestamp(rules[0]["terms_json"]["end_date"]) >= ex_date:
                    raise ValueError("Supplier price transform must end before the distribution ex-date.")
                event_sources[role], keys = _basis_rule(event_sources[role], rules[0], role=role,
                    event_id=record["event_id"], raw_hash=raw_hash)
                original_actions = {action.action_key: action for action in sources[role].actions}
                if any(original_actions[key].normalized().ticker != distribution.ticker
                       or original_actions[key].normalized().ex_date != ex_date for key in keys):
                    raise ValueError("Supplier mapping must identify the exact issuer event session.")
            except (ValueError, KeyError, TypeError) as error:
                block("SECURITY_DISTRIBUTION_PRICE_BASIS_CONFLICT", str(error), terms)
                event_valid = False
        child = sources["primary"].bars.get(distribution.recipient_ticker)
        if (child is None or "Close" not in child or ex_date not in child.index
                or not np.isfinite(float(child.at[ex_date, "Close"])) or child.at[ex_date, "Close"] <= 0.):
            block("SECURITY_DISTRIBUTION_SUPPORT_MISSING", "A verified ex-date child Close is required.", terms)
            event_valid = False
        if event_valid:
            sources = event_sources
            distributions.append(distribution)
    support_tickers = tuple(sorted({item.recipient_ticker for item in distributions}))
    cash_substitutions = []
    distribution_by_key = {item.action_key: item for item in distributions}
    for record in selected:
        if record["kind"] != "SECURITY_CASH_SUBSTITUTION":
            continue
        terms = record["terms_json"]
        distribution = distribution_by_key.get(terms["action_key"])
        if distribution is None:
            continue
        used_records.append(record)
        if account_ref is None or terms.get("account_ref") != account_ref:
            continue
        if record["status"] != "VERIFIED":
            block("SECURITY_CASH_SUBSTITUTION_UNVERIFIED", "Account cash-in-lieu requires its own verified facts.",
                  {"ticker": distribution.ticker, "ex_date": str(distribution.ex_date.date())})
            continue
        fact = SecurityCashSubstitution(event_id=record["event_id"], revision=record["revision_hash"],
            **terms).normalized()
        if fact.recipient_ticker != distribution.recipient_ticker or fact.payment_date < distribution.ex_date:
            raise ValueError("Account cash substitution does not match its security entitlement.")
        cash_substitutions.append(fact)
    xlf = sources["primary"].bars.get("XLF")
    known_ex = pd.Timestamp("2016-09-19")
    if (xlf is not None and not xlf.empty and xlf.index.min() <= known_ex <= xlf.index.max()
            and not any(item.ticker == "XLF" and item.ex_date == known_ex for item in distributions)):
        block("KNOWN_NON_CASH_DISTRIBUTION_UNVERIFIED",
              "The documented XLF security distribution cannot be interpreted as an ordinary cash dividend or split.",
              {"ticker": "XLF", "ex_date": "2016-09-19"})
    for role, payload in list(sources.items()):
        metadata = {ticker: dict(value) for ticker, value in payload.metadata.items()}
        for ticker in support_tickers:
            metadata.setdefault(ticker, {})["data_role"] = SUPPORT_ROLE
        sources[role] = replace(payload, metadata=metadata,
            actions=(*payload.actions, *distributions))
    cutoff = _utc(known_at)
    retrospective = any(record.get("published_at") is None or _utc(record["recorded_at"]) > cutoff
                        for record in used_records)
    binding = {"version": ECONOMIC_VIEW_VERSION, "signal_model": SIGNAL_MODEL,
        "raw_data_hash": raw_hash, "known_at": cutoff.isoformat(), "use": use,
        "evidence_mode": "RESTATED_RESEARCH" if retrospective else "ORIGINAL_AS_OF",
        "evidence_records": sorted({int(item["id"]): item for item in used_records}.values(), key=lambda item: int(item["id"])),
        "support_tickers": list(support_tickers), "support_requirements": list(support_requirements or ()),
        "pending_issues": [{"code": item.code, "ticker": item.ticker, "session": item.session,
                            "message": item.message} for item in issues]}
    binding["evidence_hash"] = canonical_hash(binding)
    for role, payload in list(sources.items()):
        metadata = {ticker: {**value, "economic_view": {
            "version": ECONOMIC_VIEW_VERSION, "evidence_hash": binding["evidence_hash"],
            "evidence_mode": binding["evidence_mode"]}} for ticker, value in payload.metadata.items()}
        sources[role] = replace(payload, metadata=metadata)
    return EconomicView(raw_sources=dict(raw_sources), primary=sources["primary"],
        secondary=sources.get("secondary"), distributions=tuple(distributions),
        support_tickers=support_tickers, binding=binding, issues=tuple(issues),
        cash_substitutions=tuple(cash_substitutions))


def _with_payment_overlay(view: EconomicView, overlay: Mapping) -> EconomicView:
    """Replay only bound payment metadata; entitlement amounts cannot change."""
    from data.payment_evidence import entitlement_hash
    by_key = {action.action_key: action for action in view.primary.actions
              if action.action_type != "security_distribution"}
    payments = {}
    for row in overlay.get("actions", ()):
        action = CorporateAction(**row).normalized()
        base = by_key.get(action.action_key)
        if base is None or entitlement_hash(base) != entitlement_hash(action) or base.source != action.source:
            raise ValueError("Bound payment overlay changed its original entitlement.")
        payments[action.action_key] = action
    actions = tuple(payments.get(action.action_key, action) for action in view.primary.actions)
    metadata = {ticker: dict(value) for ticker, value in view.primary.metadata.items()}
    for ticker, values in overlay.get("metadata", {}).items():
        if ticker not in view.primary.bars or not set(values).issubset({"payment_evidence", "research_restatement"}):
            raise ValueError("Bound payment overlay contains unsupported metadata.")
        metadata.setdefault(ticker, {}).update(values)
    binding = {key: value for key, value in view.binding.items() if key != "evidence_hash"}
    binding["payment_overlay"] = dict(overlay)
    if any(values.get("research_restatement") for values in overlay.get("metadata", {}).values()):
        binding["evidence_mode"] = "RESTATED_RESEARCH"
    binding["evidence_hash"] = canonical_hash(binding)
    for ticker in metadata:
        metadata[ticker]["economic_view"] = {"version": ECONOMIC_VIEW_VERSION,
            "evidence_hash": binding["evidence_hash"], "evidence_mode": binding["evidence_mode"]}
    secondary = view.secondary
    if secondary is not None:
        secondary = replace(secondary, metadata={ticker: {**values,
            "economic_view": {"version": ECONOMIC_VIEW_VERSION, "evidence_hash": binding["evidence_hash"],
                              "evidence_mode": binding["evidence_mode"]}}
            for ticker, values in secondary.metadata.items()})
    return replace(view, primary=replace(view.primary, actions=actions, metadata=metadata),
                   secondary=secondary, binding=binding)


def inherit_window_payments(view: EconomicView, parent: EconomicView) -> EconomicView:
    """Carry only payment facts bound to this parent and the selected entitlements."""
    overlay = parent.binding.get("payment_overlay")
    if overlay is None:
        return view
    keys = {action.action_key for action in view.primary.actions
            if action.action_type != "security_distribution"}
    selected = [row for row in overlay["actions"]
                if CorporateAction(**row).normalized().action_key in keys]
    metadata = {}
    for ticker, values in overlay["metadata"].items():
        if ticker not in view.primary.bars:
            continue
        scoped = dict(values)
        if "payment_evidence" in scoped:
            scoped["payment_evidence"] = [item for item in scoped["payment_evidence"]
                                          if item["event_key"] in keys]
        metadata[ticker] = scoped
    return _with_payment_overlay(view, {"actions": selected, "metadata": metadata})


def bind_payment_overlay(view: EconomicView, repository, *, known_at: object) -> EconomicView:
    """Select issuer cash dates once, without changing the captured raw data."""
    from data.payment_evidence import resolve_payment_evidence
    resolved = resolve_payment_evidence(repository, view.primary, known_at=known_at)
    # The payment helper consumes cash dividends, not canonical security events.
    ordinary = [action for action in resolved.actions if action.action_type != "security_distribution"]
    overlay = {"actions": [{"ticker": action.ticker, "ex_date": str(action.ex_date.date()),
        "action_type": action.action_type, "cash_amount": action.cash_amount,
        "split_factor": action.split_factor, "status": action.status, "source": action.source,
        "payment_date": None if action.payment_date is None else str(action.payment_date.date()),
        "payment_source": action.payment_source} for action in ordinary],
        "metadata": {ticker: {key: values[key] for key in ("payment_evidence", "research_restatement")
                               if key in values} for ticker, values in resolved.metadata.items()
                     if "payment_evidence" in values or "research_restatement" in values}}
    return _with_payment_overlay(view, overlay)


def load_economic_view(repository, snapshot_id: int, *, known_at: object | None = None,
                       use: str = "HISTORICAL_RESEARCH", require_actionable: bool = False,
                       account_ref: str | None = None) -> EconomicView:
    """Rebuild the bound interpretation; no newer evidence is silently adopted."""
    if use not in {"HISTORICAL_RESEARCH", "LOCAL_REPLAY", "PROSPECTIVE", "BROKER_ACCOUNT"}:
        raise ValueError("Unknown economic evidence use.")
    sources = repository.verified_snapshot_sources(snapshot_id,
        require_actionable=require_actionable or use != "HISTORICAL_RESEARCH")
    contract = repository.snapshot_contract(snapshot_id)
    if use in {"PROSPECTIVE", "BROKER_ACCOUNT"}:
        from data.usage import require_execution_scope
        require_execution_scope(contract)
    binding = repository.load_economic_view_binding(snapshot_id)
    if binding is None:
        if use != "HISTORICAL_RESEARCH":
            raise ValueError("Legacy snapshot has no verified economic view binding for execution.")
        cutoff = pd.Timestamp.now(tz="UTC") if known_at is None else known_at
        view = build_economic_view(sources, (), known_at=cutoff, use=use)
        primary = replace(view.primary, metadata={ticker: {**view.primary.metadata.get(ticker, {}),
            "purpose": "LEGACY_UNBOUND_REASSESSMENT"} for ticker in view.primary.bars})
        return replace(view, primary=primary)
    material = {key: value for key, value in binding.items() if key != "evidence_hash"}
    if binding.get("version") != ECONOMIC_VIEW_VERSION or canonical_hash(material) != binding.get("evidence_hash"):
        raise ValueError("Economic view identity is invalid or unsupported.")
    if raw_market_data_hash(sources["primary"], sources.get("secondary")) != binding["raw_data_hash"]:
        raise ValueError("Economic view raw input identity changed.")
    cutoff = known_at
    if cutoff is None:
        cutoff = pd.Timestamp.now(tz="UTC") if use in {"PROSPECTIVE", "BROKER_ACCOUNT"} else binding["known_at"]
    if _utc(cutoff) < _utc(binding["known_at"]):
        raise ValueError("An earlier knowledge clock requires a separate economic reassessment.")
    if use in {"PROSPECTIVE", "BROKER_ACCOUNT"}:
        if binding.get("evidence_mode") != "ORIGINAL_AS_OF":
            raise ValueError("Restated or later evidence cannot establish an earlier prospective information set.")
        bound = {(item["kind"], item["event_id"]): item for item in binding["evidence_records"]}
        latest = {}
        for original in repository.list_economic_evidence(known_at=cutoff):
            key = (original["kind"], original["event_id"])
            if key not in bound:
                continue
            record = _record_copy(original)
            if _utc(record["recorded_at"]) > _utc(cutoff):
                continue
            if key not in latest or int(record["id"]) > int(latest[key]["id"]):
                latest[key] = record
        if any(key not in latest or latest[key]["id"] != item["id"]
               or latest[key].get("record_hash") != item.get("record_hash") for key, item in bound.items()):
            raise ValueError("Economic evidence was revoked or replaced by a received revision; rebuild the snapshot.")
        selected = select_economic_evidence(binding["evidence_records"], known_at=cutoff, use=use)
        if {item["id"] for item in selected} != {item["id"] for item in binding["evidence_records"]}:
            raise ValueError("Economic evidence was not received in time for prospective use.")
    view = build_economic_view(sources, binding["evidence_records"], known_at=binding["known_at"],
        use=binding["use"], support_requirements=binding["support_requirements"], account_ref=account_ref)
    if "payment_overlay" in binding:
        view = _with_payment_overlay(view, binding["payment_overlay"])
    if view.binding != binding:
        raise ValueError("Economic interpretation no longer reproduces its immutable binding.")
    if use != "HISTORICAL_RESEARCH" and view.issues:
        raise ValueError("Economic execution view has unresolved evidence.")
    if use == "BROKER_ACCOUNT":
        from data.payment_evidence import require_payment_scope
        require_payment_scope(view.primary, use=use, account_ref=account_ref)
    if isinstance(contract, Mapping) and contract.get("purpose"):
        primary = replace(view.primary, metadata={ticker: {**view.primary.metadata.get(ticker, {}),
            "purpose": contract["purpose"]} for ticker in view.primary.bars})
        view = replace(view, primary=primary)
    return view
