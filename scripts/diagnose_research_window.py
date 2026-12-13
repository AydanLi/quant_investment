"""Read-only, fixed-baseline diagnostics. No admission, approval or snapshot writes."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from dataclasses import replace
from datetime import date
import json
from pathlib import Path
import sqlite3

import pandas as pd
from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError

from data.calendar import NyseCalendar
from data.economic_view import build_economic_view, inherit_window_payments, load_economic_view
from data.features import FeatureEngineer
from data.models import DataQualityReport, QualitySeverity
from data.quality import (
    assert_config_matches_contract, assess_economic_market_data_quality, build_input_contract,
    config_from_input_contract, input_contract_hash,
)
from data.usage import EXPLORATORY_ROLE, LEGACY_ROLE, evidence_role
from research.core_evaluator import CoreStrategyEvaluator
from research.nested_walk_forward import build_nested_folds, evaluation_status, fixed_current_baseline_candidate
from research.protocol import build_protocol
from research.runtime import canonical_hash, capture_code_identity
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.schema import dataset_snapshots


def _clip(payload, tickers, start, end):
    return replace(
        payload,
        bars={t: frame.loc[start:end].copy() for t, frame in payload.bars.items() if t in tickers},
        metadata={t: metadata for t, metadata in payload.metadata.items() if t in tickers},
        actions=tuple(a for a in payload.actions if a.ticker in tickers and start <= a.ex_date <= end),
    )


def _window_view(parent, config, contract, start, end, identity):
    # This window starts flat. An earlier distribution creates no opening
    # entitlement, so only in-period events can introduce support securities.
    binding = parent.binding
    support = [dict(item, quote_start=str(start.date()), quote_end=str(end.date()))
               for item in binding["support_requirements"]
               if start <= pd.Timestamp(item["ex_date"]) <= end]
    profile = {**contract["economic_view"], "support_requirements": support}
    scoped = build_input_contract(config, purpose="RESEARCH_DIAGNOSTIC", lineage=identity,
                                  economic_profile=profile)
    tickers = scoped["required_tickers"]
    sources = {role: _clip(source, tickers, start, end) for role, source in parent.raw_sources.items()}
    window = build_economic_view(sources, binding["evidence_records"], known_at=binding["known_at"],
                                 support_requirements=support)
    return inherit_window_payments(window, parent), scoped


def _baseline(window, config, fold, snapshot_id, code, parent_role, quality_status):
    protocol = build_protocol(protocol_version="window-diagnostic", code_commit=code["code_commit"],
                              dataset_snapshot_id=snapshot_id, universe_version=config.universe_version,
                              base_config=config)
    candidate = fixed_current_baseline_candidate(protocol)
    frames = window.adjusted_frames(config)
    for frame in frames.values():
        frame.attrs.update(evidence_role=parent_role, quality_status=quality_status,
                           use_scope="research_only")
    # Only earlier observations feed warm-up. No later sessions enter this fold.
    training = {t: frame.loc[:fold.training_end].copy() for t, frame in frames.items()}
    validation = {t: frame.loc[fold.validation_start:fold.validation_end].copy()
                  for t, frame in frames.items()}
    result = CoreStrategyEvaluator(config).evaluate_path(candidate, training, validation, 7.)
    path = result["portfolio"]
    signals = result["signals"]
    first_signal = None if signals.empty else str(signals["signal_date"].min().date())
    return {
        "candidate": candidate.label, "cost_bps": 7, "status": evaluation_status(result["metrics"]),
        "sessions": len(path), "first_signal": first_signal, "orders": len(result["orders"]),
        "unconfirmed_rows": int(path["unconfirmed_dividend_payments"].sum()),
        "unconfirmed_security_rows": int(path["unconfirmed_security_deliveries"].sum()),
        "ending_dividend_receivable": float(path["dividend_receivable"].iloc[-1]),
        "ending_cash": float(path["cash"].iloc[-1]),
    }


def _folds(window, config, calendar):
    raw = {t: window.primary.bars[t].copy() for t in config.universe}
    for ticker, frame in raw.items():
        frame.attrs["security_metadata"] = dict(window.primary.metadata.get(ticker, {}))
    dates = raw[config.benchmark].index
    prices = pd.DataFrame({t: frame["Close"] for t, frame in raw.items()}, index=dates)
    eligibility = FeatureEngineer(raw, config)._universe_eligibility(prices).drop(columns=config.cash_asset)
    offsets = []
    first = None
    for offset in (0, 3, 6):
        anchor = pd.Timestamp(config.start_date) + pd.DateOffset(months=offset)
        try:
            folds = build_nested_folds(dates, research_start=anchor)
        except ValueError as exc:
            offsets.append({"months": offset, "outer_windows": 0, "reason": str(exc)})
            continue
        inner = folds[0].inner[0]
        if offset == 0:
            first = inner
        signal = calendar.previous_session(inner.validation_start)
        offsets.append({
            "months": offset, "outer_windows": len(folds), "first_signal_session": str(signal.date()),
            "eligible_risk_assets": int(eligibility.loc[signal].sum()),
            "first_validation": [str(inner.validation_start.date()), str(inner.validation_end.date())],
            "validation_sessions": len(calendar.sessions(inner.validation_start, inner.validation_end)),
            "outer_dates": [[str(f.outer.validation_start.date()), str(f.outer.validation_end.date())]
                            for f in folds],
        })
    return offsets, first


def inspect_window(parent, config, contract, *, as_of, snapshot_id, code,
                   price_start, research_start, through):
    start, anchor, end = (pd.Timestamp(date.fromisoformat(day)) for day in
                          (price_start, research_start, through))
    if not pd.Timestamp(config.start_date) <= start <= anchor < end:
        raise ValueError("Expected parent start <= price start <= research start < through.")
    if config.end_date and end > pd.Timestamp(config.end_date):
        raise ValueError("Window extends past its parent.")
    if config.rebalance_frequency != "M" or config.cash_asset != "BIL":
        raise ValueError("The fixed baseline requires monthly rebalancing and BIL.")
    calendar = NyseCalendar()
    if (not calendar.is_session(end)
            or end > calendar.latest_completed_session(pd.Timestamp(as_of))):
        raise ValueError("The through date must be a completed NYSE session.")
    # A deliberate historical cut is complete when both sources reach that
    # session's official close. This clock governs coverage only. The parent
    # publication and its later evidence timestamps are never backdated.
    quality_as_of = calendar.schedule(end, end).loc[end, "market_close"]
    parent_role = evidence_role((contract, parent.binding, parent.primary.metadata,
                                 [s.metadata for s in parent.raw_sources.values()]))
    identity = {
        "snapshot_id": snapshot_id, "parent_raw_hash": parent.binding["raw_data_hash"],
        "parent_evidence_hash": parent.evidence_hash, "parent_contract_hash": input_contract_hash(contract),
        "parent_evidence_mode": parent.binding["evidence_mode"], "as_of": as_of,
        "parent_purpose": contract["purpose"], "parent_role": parent_role,
        "known_at": parent.binding["known_at"], "quality_as_of": quality_as_of.isoformat(),
        "price_start": price_start,
        "research_start": research_start, "through": through, "code": code,
    }
    prices = replace(config, start_date=price_start, end_date=through)
    window, inputs = _window_view(parent, prices, contract, start, end, identity)
    quality = assess_economic_market_data_quality(
        window, required_tickers=inputs["required_tickers"], config=prices,
        calendar=calendar, as_of=quality_as_of, input_contract=inputs,
    )
    review = [{"ticker": i.ticker, "session": i.session, "code": i.code, "fingerprint": i.fingerprint,
               "message": i.message} for i in quality.issues if i.severity == QualitySeverity.BLOCK]
    # This known issuer conflict passes the cross-feed tolerance. A payment date
    # or two feeds agreeing cannot resolve whether an entitlement existed.
    if any(a.ticker == "BIL" and a.action_type == "dividend" and a.status == "active"
           and a.ex_date == pd.Timestamp("2022-03-01") and a.cash_amount > 0
           for source in window.raw_sources.values() for a in source.actions):
        review.append({"ticker": "BIL", "session": "2022-03-01", "code": "BIL_ENTITLEMENT_CONFLICT",
                       "fingerprint": "", "message": "Resolve positive vendor amount against issuer zero."})
    blockers = sorted({item["code"] for item in review})
    if quality.latest_session != through:
        blockers.append("COMMON_CUTOFF_NOT_COVERED")
    if parent_role in {EXPLORATORY_ROLE, LEGACY_ROLE}:
        blockers.append(parent_role)
    expected = calendar.sessions(start, end)
    for source in window.raw_sources.values():
        benchmark = source.bars.get(config.benchmark)
        if benchmark is None or not expected.equals(benchmark.index):
            blockers.append("INCOMPLETE_BENCHMARK_HISTORY")
            break
    cfg = replace(prices, start_date=research_start, warmup_start_date=price_start)
    offsets, first = [], None
    if all(t in window.primary.bars and "Close" in window.primary.bars[t] for t in cfg.universe):
        offsets, first = _folds(window, cfg, calendar)
    if first is None or any(not row["outer_windows"] for row in offsets):
        blockers.append("INCOMPLETE_RESEARCH_WINDOWS")
    if not blockers and any(not row["eligible_risk_assets"] for row in offsets):
        blockers.append("NO_ELIGIBLE_RISK_ASSETS")
    baseline = None
    if not blockers:
        baseline = _baseline(window, cfg, first, snapshot_id, code, parent_role, quality.status.value)
        if baseline["status"] != "evaluated":
            blockers.append(baseline["status"])
    return {
        "diagnostic_only": True, "admitted": False, "actionable": False,
        "identity": identity, "window_contract_hash": input_contract_hash(inputs),
        "window_raw_hash": quality.raw_data_hash, "window_evidence_hash": window.evidence_hash,
        "quality_status": quality.status.value, "latest_session": quality.latest_session,
        "stale_sessions": quality.stale_sessions, "universe": list(cfg.universe),
        "qa_blocks": sum(i.severity == QualitySeverity.BLOCK for i in quality.issues),
        "warnings": dict(Counter(i.code for i in quality.issues if i.severity == QualitySeverity.WARNING)),
        "blockers": blockers, "offsets": offsets, "baseline": baseline,
    }, review

def _daily_disputes(issues):
    groups = defaultdict(Counter)
    for issue in issues:
        if issue.severity != QualitySeverity.BLOCK:
            continue
        group = groups[issue.session or ""]
        group[issue.code] += 1
    rows = []
    for day, counts in groups.items():
        opens = counts["CROSS_SOURCE_OPEN_MISMATCH"]
        closes = counts["CROSS_SOURCE_CLOSE_MISMATCH"]
        rows.append({"session": day, "open": opens, "close": closes, "price_disputes": opens + closes,
                     "all_blocks": sum(counts.values()), "codes": json.dumps(counts, sort_keys=True)})
    return sorted(rows, key=lambda r: (-r["price_disputes"], r["session"]))


def diagnose(database: Path, *, snapshot_id=8, price_start="2018-01-01",
             research_start="2018-04-01", through="2026-11-12"):
    uri = database.resolve(strict=True).as_uri() + "?mode=ro"
    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True))
    try:
        repository = TrustedMarketDataRepository(engine=engine)
        with engine.connect() as conn:
            row = conn.execute(select(dataset_snapshots).where(
                dataset_snapshots.c.id == snapshot_id)).mappings().one_or_none()
        if row is None:
            raise ValueError("Unknown parent snapshot.")
        contract = repository.snapshot_contract(snapshot_id)
        if not contract or contract["version"] != "snapshot_input_contract_v2":
            raise ValueError("A bound economic snapshot is required.")
        config = config_from_input_contract(contract, db_url=str(engine.url))
        assert_config_matches_contract(config, contract)
        parent = load_economic_view(repository, snapshot_id)
        original = DataQualityReport.from_dict(row["quality_json"])
        if (original.content_hash != row["content_hash"] or original.status.value != row["status"]
                or original.input_contract_hash != input_contract_hash(contract)
                or original.economic_evidence_hash != parent.evidence_hash):
            raise ValueError("Parent quality and evidence identities do not agree.")
        # No exception is inherited into a new time scope. Historical counts are
        # kept separate from the re-assessed window, including issuer disputes.
        report, review = inspect_window(parent, config, contract, as_of=row["as_of"],
                                        snapshot_id=snapshot_id, code=capture_code_identity(),
                                        price_start=price_start, research_start=research_start, through=through)
        report["parent_content_hash"] = original.content_hash
        report["parent_status"] = original.status.value
        report["parent_latest_session"] = original.latest_session
        report["parent_stale_sessions"] = original.stale_sessions
        report["parent_warnings"] = dict(Counter(
            issue.code for issue in original.issues if issue.severity == QualitySeverity.WARNING
        ))
        days = _daily_disputes(original.issues)
        report["parent_recorded_blocks"] = sum(day["all_blocks"] for day in days)
        report["report_hash"] = canonical_hash(report)
        return report, review, days
    finally:
        engine.dispose()


def write_reports(output, report, review, days):
    output.mkdir(parents=True, exist_ok=False)
    for filename, fields, rows in [
        ("issues.csv", ["ticker", "session", "code", "fingerprint", "message"], review),
        ("parent_daily.csv", ["session", "open", "close", "price_disputes", "all_blocks", "codes"], days),
    ]:
        with (output / filename).open("x", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
    (output / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("quant_research.db"))
    parser.add_argument("--snapshot-id", type=int, default=8)
    parser.add_argument("--price-start", default="2018-01-01")
    parser.add_argument("--research-start", default="2018-04-01")
    parser.add_argument("--through", default="2026-11-12")
    parser.add_argument("--output-dir", type=Path, required=True, help="New review directory")
    args = parser.parse_args()
    try:
        report, review, days = diagnose(args.database, snapshot_id=args.snapshot_id,
                                       price_start=args.price_start, research_start=args.research_start,
                                       through=args.through)
        write_reports(args.output_dir, report, review, days)
    except (OSError, ValueError, KeyError, SQLAlchemyError) as exc:
        print(json.dumps({"diagnostic_only": True, "admitted": False, "error": str(exc)}))
        return 1
    print(json.dumps({"report": str(args.output_dir / "report.json"), "diagnostic_only": True,
                      "admitted": False, "blockers": report["blockers"]}))
    return 2 if report["blockers"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
