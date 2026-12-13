"""Check public VIX publications before starting a metered ETF refresh."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import time
from hashlib import sha256
import math
from typing import Callable, Iterable

import pandas as pd
import requests

from config.settings import Config
from data.calendar import NEW_YORK, NyseCalendar
from data.providers import CboeVixProvider, FredVixProvider, ProviderError


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


@dataclass(frozen=True)
class CapturedFeed:
    """Reuse exactly the public file that was checked, even if a revision arrives."""
    name: str
    frame: pd.DataFrame

    def fetch(self, start=None, end=None) -> pd.DataFrame:
        return self.frame.loc[start:end].copy()


@dataclass(frozen=True)
class VixProbe:
    report: dict
    feeds: dict[str, CapturedFeed]

    def permits_fetch(self, at: pd.Timestamp | None = None) -> bool:
        if not self.report["ready_for_fetch"]:
            return False
        # A password prompt can outlast the window after the request succeeded.
        now = _now() if at is None else pd.Timestamp(at)
        return self.report["history_only"] or now < pd.Timestamp(self.report["deadline"])


def _observe(provider_type, target: pd.Timestamp, current: pd.Timestamp, clock) -> tuple[dict, CapturedFeed | None]:
    record = {"observed_at": None, "sha256": None, "http_status": None,
              "latest_session": None, "latest_close": None, "target_close": None, "error": None}

    def capture(response, **kwargs):
        digest = sha256(response.content).hexdigest()
        record.update(http_status=response.status_code, sha256=digest,
                      observed_at=clock().tz_convert("UTC").isoformat(),
                      last_modified=response.headers.get("Last-Modified"))

    with requests.Session() as session:
        session.hooks["response"].append(capture)
        provider = provider_type(session=session)
        try:
            frame = provider.fetch()
        except (ProviderError, requests.RequestException) as exc:
            record.update(error="PROVIDER_ERROR", error_type=type(exc).__name__,
                          failed_at=clock().tz_convert("UTC").isoformat())
            return record, None

    if (not record["sha256"] or frame.empty or frame.index.has_duplicates or frame.index.hasnans
            or frame.index.tz is not None or not frame.index.equals(frame.index.normalize())):
        record["error"] = "INVALID_SERIES"
        return record, None
    record["latest_session"] = str(frame.index.max().date())
    latest = pd.to_numeric(frame.at[frame.index.max(), "Close"], errors="coerce")
    if math.isfinite(latest) and latest > 0:
        record["latest_close"] = float(latest)
    if frame.index.max() > current:
        record["error"] = "FUTURE_SESSION"
        return record, None
    if target not in frame.index:
        record["error"] = "MISSING_SESSION"
        return record, None
    close = pd.to_numeric(frame.at[target, "Close"], errors="coerce")
    if not math.isfinite(close) or close <= 0:
        record["error"] = "INVALID_SERIES"
        return record, None
    record["target_close"] = float(close)
    return record, CapturedFeed(provider.name, frame)


def probe_vix(config: Config, *, clock: Callable[[], pd.Timestamp] = _now) -> VixProbe:
    """Probe T using actual receipt times. Explicit older end dates are historical only."""
    calendar = NyseCalendar()
    started = clock().tz_convert(NEW_YORK)
    current = calendar.latest_completed_session(started)
    target = current
    if config.end_date:
        end = pd.Timestamp(config.end_date).tz_localize(None).normalize()
        if pd.isna(end) or end > current:
            raise ValueError("End date must not exceed the latest completed session.")
        target = calendar.previous_session(end + pd.Timedelta(days=1))
    if target < pd.Timestamp(config.start_date).tz_localize(None).normalize():
        raise ValueError("No target session in the requested range.")
    history = target < current
    following = calendar.next_session(target)
    deadline = pd.Timestamp.combine(following.date(), time.fromisoformat(
        config.approval_deadline_time_et)).tz_localize(NEW_YORK)
    classes = []
    if calendar.is_month_end_session(target):
        classes.append("MONTH_END")
    if following.weekday() <= target.weekday():
        classes.append("AFTER_WEEKEND")
    sources = {}
    feeds = {}
    for source in (CboeVixProvider, FredVixProvider):
        record, feed = _observe(source, target, current, clock)
        sources[source.name] = record
        if feed is not None:
            feeds[source.name] = feed
    finished = clock().tz_convert("UTC")
    errors = {record["error"] for record in sources.values()}
    status = next((code for code in ("PROVIDER_ERROR", "INVALID_SERIES", "FUTURE_SESSION", "MISSING_SESSION")
                   if code in errors), None)
    difference = None
    if status is None:
        left = sources[CboeVixProvider.name]["target_close"]
        right = sources[FredVixProvider.name]["target_close"]
        difference = abs(left / right - 1.0) * 10000.0
        if not math.isfinite(difference):
            status, difference = "INVALID_SERIES", None
        elif difference > config.source_block_bps:
            status = "BLOCK_DIFFERENCE"
        elif difference > config.source_warning_bps:
            status = "WARNING_DIFFERENCE"
    on_time = finished < deadline
    if not history and not on_time and status != "PROVIDER_ERROR":
        status = "DEADLINE_PASSED"
    if status is None:
        status = "HISTORY_ONLY" if history else "READY"
    return VixProbe({
        "target_session": str(target.date()), "next_session": str(following.date()),
        "classes": classes or ["ORDINARY"], "deadline": deadline.isoformat(),
        "observed_at": finished.isoformat(), "on_time": on_time,
        "history_only": history, "sources": sources, "difference_bps": difference,
        "status": status, "ready_for_fetch": status in ("READY", "HISTORY_ONLY"),
    }, feeds)


def summarize_observations(records: Iterable[dict]) -> dict:
    """One denominator per T, with overlapping month-end and post-weekend groups."""
    grouped = defaultdict(list)
    for record in records:
        grouped[record["target_session"]].append(record)
    sessions = {}
    groups = {name: {"sessions": 0, "ready_before_deadline": 0}
              for name in ("ORDINARY", "MONTH_END", "AFTER_WEEKEND")}
    for target, samples in sorted(grouped.items()):
        samples.sort(key=lambda row: pd.Timestamp(row["observed_at"]))
        first_ready = next((row["observed_at"] for row in samples if row["status"] == "READY"), None)
        first_both = None
        first_seen = {}
        revisions = {}
        for name in (CboeVixProvider.name, FredVixProvider.name):
            observed = [row["sources"][name] for row in samples
                        if row["sources"][name]["target_close"] is not None]
            first_seen[name] = observed[0]["observed_at"] if observed else None
            revisions[name] = sum(a["target_close"] != b["target_close"] for a, b in zip(observed, observed[1:]))
        for row in samples:
            if all(row["sources"][name]["target_close"] is not None for name in first_seen):
                first_both = max(row["sources"][name]["observed_at"] for name in first_seen)
                break
        sessions[target] = {"observations": len(samples), "first_seen": first_seen,
                            "first_both_at": first_both, "first_ready_at": first_ready,
                            "revisions": revisions, "last_status": samples[-1]["status"]}
        for name in samples[0]["classes"]:
            groups[name]["sessions"] += 1
            groups[name]["ready_before_deadline"] += int(first_ready is not None)
    return {"sessions": sessions, "by_class": groups}
