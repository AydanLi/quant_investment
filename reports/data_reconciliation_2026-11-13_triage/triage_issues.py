#!/usr/bin/env python
"""Read-only root-cause triage of a snapshot issue export.

Every output is a PROPOSAL. This script records no adjudication, writes nothing
to the database (SQLite is opened with mode=ro) and changes no vendor row.

Standard library only. Example (from the repository root):

    .venv\\Scripts\\python.exe reports/data_reconciliation_2026-11-13_triage/triage_issues.py
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
PACKAGE = REPO / "reports" / "data_reconciliation_2026-11-13"

# Hypothesis marker, not a fact about any bar: the Select Sector SPDRs moved
# from Amex to NYSE Arca on 2008-11-06/07 and their close moved from 4:15 pm to
# 4:00 pm. It is used only to split the price-definition bucket into two eras.
ARCA_TRANSFER = "2008-11-06"
DIVIDEND_HALF_UNIT = 0.0005  # half of the secondary's last published decimal
EXTREME_RETURN_FLOOR = 0.05  # secondary must move at least this far, same sign


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_database(db: Path, snapshot_id: int):
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        splits = {"primary": defaultdict(list), "secondary": defaultdict(list)}
        dividends = {"primary": defaultdict(list), "secondary": defaultdict(list)}
        for ticker, ex_date, kind, role, cash, factor in con.execute(
            "select ticker, ex_date, action_type, role, cash_amount, split_factor "
            "from dataset_snapshot_actions where snapshot_id=? and status='active'",
            (snapshot_id,),
        ):
            if kind == "split" and factor and factor > 0:
                splits[role][ticker].append((ex_date[:10], float(factor)))
            elif kind == "dividend":
                dividends[role][ticker].append((ex_date[:10], float(cash or 0.0)))
        sessions = [row[0][:10] for row in con.execute(
            "select distinct date from dataset_snapshot_bars "
            "where snapshot_id=? and role='primary' and ticker='SPY' order by date",
            (snapshot_id,),
        )]
    finally:
        con.close()
    if not sessions:
        raise SystemExit(f"Snapshot {snapshot_id} has no SPY primary sessions in {db}.")
    month_first = {s for i, s in enumerate(sessions) if i == 0 or sessions[i - 1][:7] != s[:7]}
    month_end = {s for i, s in enumerate(sessions) if i == len(sessions) - 1 or sessions[i + 1][:7] != s[:7]}
    return splits, dividends, month_first, month_end


def load_issuer_rows(path: Path | None) -> dict[tuple[str, str], dict]:
    if path is None or not path.exists():
        return {}
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return {(row["ticker"], row["ex_date"][:10]): row for row in csv.DictReader(handle)}


def factor_after(splits: dict, ticker: str, session: str) -> float:
    """Product of split factors with ex-date strictly after the session."""
    value = 1.0
    for ex_date, factor in splits.get(ticker, ()):
        if ex_date > session:
            value *= factor
    return value


def comparison_scale(splits: dict, ticker: str, session: str) -> float:
    """Primary as-traded value / scale = value on the secondary's basis.

    Shared splits use the primary's own factor, exactly as the production QA
    does; secondary-only split-like actions are applied on top.
    """
    primary_dates = {d for d, _ in splits["primary"].get(ticker, ())}
    value = factor_after(splits["primary"], ticker, session)
    for ex_date, factor in splits["secondary"].get(ticker, ()):
        if ex_date not in primary_dates and ex_date > session:
            value *= factor
    return value


def basis_gap_event(splits: dict, ticker: str, session: str) -> tuple[str, float] | None:
    """Secondary-only split-like action that still applies to this session."""
    primary_dates = {d for d, _ in splits["primary"].get(ticker, ())}
    for ex_date, factor in splits["secondary"].get(ticker, ()):
        if ex_date not in primary_dates and ex_date > session:
            return ex_date, factor
    return None


def bar(issue: dict, role: str, which: str = "bar") -> dict:
    return ((issue.get("raw_values") or {}).get(role) or {}).get(which) or {}


def cash(issue: dict, role: str) -> float | None:
    actions = ((issue.get("raw_values") or {}).get(role) or {}).get("actions") or []
    values = [float(a.get("cash_amount") or 0.0) for a in actions if a.get("action_type") == "dividend"]
    return sum(values) if values else None


def classify(issue, splits, dividends, month_first, month_end, issuer, block_bps, warn_bps):
    code, ticker, session = issue["code"], issue["ticker"], issue["session"][:10]
    out = {
        "fingerprint": issue["fingerprint"], "issue_code": code, "ticker": ticker, "session": session,
        "qa_value": issue.get("value"), "root_cause": "", "sub_pattern": "", "rule_id": "",
        "residual_bps": "", "decision_relevance": "", "within_other_range": "", "volume_equal": "",
        "issuer_verdict": "", "proposed_handling": "", "review_unit": "ROW", "detail": "",
    }
    gap = basis_gap_event(splits, ticker, session)
    event_days = {d for d, _ in splits["secondary"].get(ticker, ())} - {d for d, _ in splits["primary"].get(ticker, ())}

    if code in ("CROSS_SOURCE_OPEN_MISMATCH", "CROSS_SOURCE_CLOSE_MISMATCH"):
        field = "open" if code.endswith("OPEN_MISMATCH") else "close"
        p, s = bar(issue, "primary"), bar(issue, "secondary")
        scale = comparison_scale(splits, ticker, session)
        p_on_secondary_basis = p[field] / scale
        residual = abs(p_on_secondary_basis / s[field] - 1.0) * 1e4
        out["residual_bps"] = round(residual, 4)
        tick = 0.0051 / scale
        out["within_other_range"] = bool(
            s["low"] - tick <= p_on_secondary_basis <= s["high"] + tick
            and p["low"] / scale - tick <= s[field] <= p["high"] / scale + tick
        )
        if p.get("volume") and s.get("volume"):
            out["volume_equal"] = math.isclose(p["volume"] * scale, s["volume"], rel_tol=1e-3)
        if field == "open" and session in month_first:
            out["decision_relevance"] = "EXECUTION_SESSION"
        if field == "close" and session in month_end:
            out["decision_relevance"] = "SIGNAL_SESSION"
        if gap and residual <= block_bps:
            out.update(
                root_cause="VENDOR_BASIS_ONLY", rule_id=f"BASIS:{ticker}|{gap[0]}|secondary_split_{gap[1]:g}",
                sub_pattern="CLEAN" if residual <= warn_bps else "WARNING_LEVEL_RESIDUAL",
                proposed_handling="AUTO_RESOLVE_BY_BASIS_RULE", review_unit="RULE",
                detail=f"secondary applies its own {gap[1]:g} action dated {gap[0]}; primary does not",
            )
            return out
        ps, ss = bar(issue, "primary", "previous_bar"), bar(issue, "secondary", "previous_bar")
        secondary_flat = field == "open" and (s["open"] == s["close"] or s["open"] == ss.get("close"))
        primary_flat = field == "open" and (p["open"] == p["close"] or p["open"] == ps.get("close"))
        if secondary_flat and not primary_flat:
            out.update(root_cause="SECONDARY_DEGENERATE_OPEN", rule_id="SECONDARY_BAR_DEFECT",
                       sub_pattern="OPEN_EQUALS_CLOSE" if s["open"] == s["close"] else "OPEN_EQUALS_PREVIOUS_CLOSE")
        elif session <= ARCA_TRANSFER:
            out.update(root_cause="PRICE_DEFINITION_PRE_ARCA_TRANSFER", rule_id="THIRD_SOURCE_VOTE")
        else:
            out.update(root_cause="PRICE_DEFINITION_POST_ARCA_TRANSFER", rule_id="THIRD_SOURCE_VOTE")
        if gap:
            out["sub_pattern"] = (out["sub_pattern"] + "+" if out["sub_pattern"] else "") + "AFTER_BASIS_RULE"
        out["proposed_handling"] = "THIRD_SOURCE_VOTE_ELSE_ADVERSE_FILL"
        return out

    if code == "UNCONFIRMED_EXTREME_RETURN":
        p, s = bar(issue, "primary"), bar(issue, "secondary")
        pp, sp = bar(issue, "primary", "previous_bar"), bar(issue, "secondary", "previous_bar")
        rp, rs = p["close"] / pp["close"] - 1.0, s["close"] / sp["close"] - 1.0
        out["detail"] = f"primary_return={rp:.4f}; secondary_return={rs:.4f}; gap={abs(rp - rs):.4f}"
        if session in event_days:
            out.update(root_cause="VENDOR_BASIS_EVENT_DAY", rule_id=f"EVENT:{ticker}|{session}",
                       proposed_handling="COVERED_BY_EVENT_EVIDENCE", review_unit="EVENT")
        elif rp * rs > 0 and abs(rs) >= EXTREME_RETURN_FLOOR:
            out.update(root_cause="EXTREME_RETURN_BOTH_SOURCES_SAME_DIRECTION", rule_id="DIRECTIONAL_CONFIRMATION",
                       sub_pattern="GAP_LE_2PCT" if abs(rp - rs) <= 0.02 else "GAP_GT_2PCT",
                       proposed_handling="RULE_CHANGE_DIRECTIONAL_CONFIRMATION", review_unit="RULE")
        else:
            out.update(root_cause="EXTREME_RETURN_NOT_CORROBORATED", proposed_handling="ROW_REVIEW")
        return out

    if code == "CORPORATE_ACTION_VALUE_MISMATCH":
        pc, sc = cash(issue, "primary"), cash(issue, "secondary")
        scale = comparison_scale(splits, ticker, session)
        row = issuer.get((ticker, session))
        if pc is None or sc is None:
            out.update(root_cause="ACTION_VALUE_UNCLASSIFIED", proposed_handling="ROW_REVIEW")
            return out
        s_as_traded = sc * scale
        diff = abs(pc - s_as_traded)
        out["detail"] = f"primary={pc:.6f}; secondary={sc:.6f}; secondary_as_traded={s_as_traded:.6f}; diff={diff:.6f}"
        if diff <= DIVIDEND_HALF_UNIT + 1e-9:
            out.update(root_cause="DIVIDEND_ROUNDED_BEFORE_ADJUSTMENT", rule_id="DIVIDEND_ROUNDING_AS_TRADED")
        elif diff <= 2 * DIVIDEND_HALF_UNIT + 1e-9:
            out.update(root_cause="DIVIDEND_ROUNDING_BOUNDARY", rule_id="DIVIDEND_ROUNDING_AS_TRADED")
        else:
            out.update(root_cause="DIVIDEND_AMOUNT_CONFLICT", rule_id="ISSUER_ARBITRATION")
        if row is None:
            out["issuer_verdict"] = "NO_ISSUER_ROW"
        else:
            published = float(row["published_component_sum"])
            dp, ds = abs(pc - published), abs(s_as_traded - published)
            out["detail"] += f"; issuer={published:.6f} ({row['source_cell_range']})"
            if dp <= DIVIDEND_HALF_UNIT and ds <= DIVIDEND_HALF_UNIT:
                out["issuer_verdict"] = "BOTH_WITHIN_ROUNDING"
            elif dp <= DIVIDEND_HALF_UNIT:
                out["issuer_verdict"] = "SUPPORTS_PRIMARY"
            elif ds <= DIVIDEND_HALF_UNIT:
                out["issuer_verdict"] = "SUPPORTS_SECONDARY"
            else:
                out["issuer_verdict"] = "SUPPORTS_NEITHER"
        rounding = out["root_cause"] != "DIVIDEND_AMOUNT_CONFLICT"
        if out["issuer_verdict"] in ("SUPPORTS_PRIMARY", "BOTH_WITHIN_ROUNDING"):
            out.update(proposed_handling="ISSUER_ARBITRATION_KEEP_PRIMARY", review_unit="RULE")
        elif rounding and out["issuer_verdict"] == "NO_ISSUER_ROW":
            out.update(proposed_handling="ROUNDING_RULE_THEN_ISSUER_DOCUMENT", review_unit="RULE")
        else:
            out["proposed_handling"] = "FETCH_ISSUER_DOCUMENT_ROW_REVIEW"
        return out

    if code == "CORPORATE_ACTION_MISMATCH":
        kind = (issue.get("context") or {}).get("action_type")
        if session in event_days:
            out.update(root_cause="VENDOR_BASIS_EVENT_DAY", rule_id=f"EVENT:{ticker}|{session}",
                       proposed_handling="COVERED_BY_EVENT_EVIDENCE", review_unit="EVENT",
                       detail=f"action_type={kind}")
            return out
        present = [r for r in ("primary", "secondary") if any(d == session for d, _ in dividends[r].get(ticker, ()))]
        side = present[0] if len(present) == 1 else "unknown"
        other = "secondary" if side == "primary" else "primary"
        amount = next((a for d, a in dividends.get(side, {}).get(ticker, ()) if d == session), None)
        near = [d for d, _ in dividends.get(other, {}).get(ticker, ())
                if abs((date.fromisoformat(d) - date.fromisoformat(session)).days) <= 7]
        row = issuer.get((ticker, session))
        out.update(root_cause="DIVIDEND_PRESENT_IN_ONE_SOURCE", sub_pattern=f"{side.upper()}_ONLY",
                   rule_id="ISSUER_ARBITRATION", detail=f"amount={amount}; other_source_within_7d={near or 'none'}")
        if row is not None:
            out["issuer_verdict"] = "ISSUER_LISTS_EVENT"
            out["detail"] += f"; issuer={row['published_component_sum']} ({row['source_cell_range']})"
            out.update(proposed_handling="ISSUER_ARBITRATION_KEEP_PRIMARY" if side == "primary"
                       else "ISSUER_SUPPORTS_SECONDARY_ROW_REVIEW",
                       review_unit="RULE" if side == "primary" else "ROW")
        else:
            out.update(issuer_verdict="NO_ISSUER_ROW", proposed_handling="FETCH_ISSUER_DOCUMENT_ROW_REVIEW")
        return out

    if session in event_days:
        out.update(root_cause="VENDOR_BASIS_EVENT_DAY", rule_id=f"EVENT:{ticker}|{session}",
                   proposed_handling="COVERED_BY_EVENT_EVIDENCE", review_unit="EVENT")
    else:
        out.update(root_cause="UNCLASSIFIED", proposed_handling="ROW_REVIEW")
    return out


RULE_TEXT = {
    "BASIS": ("Vendor price-basis action",
              "Divide primary OHLC and cash by the secondary's own split-like action before comparing; "
              "accept only rows whose residual is within the unchanged block gate."),
    "THIRD_SOURCE_VOTE": ("Open/close definition difference",
                          "Fetch a third source with a documented open/close definition; resolve where two of three "
                          "agree within the warning gate; otherwise fill at the adverse price in research replays."),
    "SECONDARY_BAR_DEFECT": ("Secondary open equals its close or previous close",
                             "Treat the secondary bar as unusable for the open cross-check; confirm the primary open "
                             "against a third source."),
    "DIRECTIONAL_CONFIRMATION": ("Extreme return seen in both sources",
                                 "Confirm when the secondary return has the same sign and exceeds the floor; the "
                                 "0.2% return gap gate inherits close-definition noise."),
    "DIVIDEND_ROUNDING_AS_TRADED": ("Secondary dividend rounded before split adjustment",
                                    "Compare on the as-traded basis with half of the secondary's last published "
                                    "decimal (boundary rows: one full unit)."),
    "ISSUER_ARBITRATION": ("Issuer document decides corporate-action conflicts",
                           "Use the issuer distribution table as the authority for amount and existence."),
    "EVENT": ("Single documented event", "One human review of the event evidence covers every row on that day."),
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--issues", type=Path, default=PACKAGE / "acquisition" / "snapshot_8_issues.json")
    parser.add_argument("--issuer-candidates", type=Path,
                        default=PACKAGE / "payments" / "snapshot_8" / "issuer_payment_candidates.csv")
    parser.add_argument("--db", type=Path, default=REPO / "quant_research.db")
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--block-bps", type=float, default=20.0)
    parser.add_argument("--warn-bps", type=float, default=5.0)
    parser.add_argument("--force", action="store_true", help="overwrite files in an existing output directory")
    args = parser.parse_args()

    export = json.loads(args.issues.read_text(encoding="utf-8"))
    snapshot_id = int(export["snapshot_id"])
    output = args.output_dir or HERE / f"snapshot_{snapshot_id}"
    if output.exists() and any(output.iterdir()) and not args.force:
        raise SystemExit(f"{output} already has files; pass --force or another --output-dir.")
    output.mkdir(parents=True, exist_ok=True)

    splits, dividends, month_first, month_end = load_database(args.db, snapshot_id)
    issuer = load_issuer_rows(args.issuer_candidates)
    issues = export["issues"]
    rows = [classify(i, splits, dividends, month_first, month_end, issuer, args.block_bps, args.warn_bps)
            for i in issues]

    # Self-checks: the export is fully covered, fingerprints are unique, and the
    # residual reproduces the QA value wherever no vendor-basis gap applies.
    assert len(rows) == len(issues) == export["summary"]["issue_count"]
    assert len({r["fingerprint"] for r in rows}) == len(rows)
    reproduction_failures = [
        r["fingerprint"] for r, i in zip(rows, issues)
        if r["residual_bps"] != "" and basis_gap_event(splits, r["ticker"], r["session"]) is None
        and abs(r["residual_bps"] - i["value"]) > 0.01
    ]

    fields = list(rows[0])
    def write_csv(name: str, data: list[dict]) -> None:
        with (output / name).open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(data)

    write_csv("issue_triage.csv", rows)
    residual = [r for r in rows if r["review_unit"] == "ROW"]
    residual.sort(key=lambda r: (r["decision_relevance"] == "", -(r["residual_bps"] or 0.0), r["ticker"], r["session"]))
    write_csv("residual_review.csv", residual)

    rules = defaultdict(lambda: {"issue_count": 0, "by_code": Counter(), "tickers": set(), "first": "9999", "last": "0000"})
    for r in rows:
        if not r["rule_id"]:
            continue
        item = rules[r["rule_id"]]
        item["issue_count"] += 1
        item["by_code"][r["issue_code"]] += 1
        item["tickers"].add(r["ticker"])
        item["first"], item["last"] = min(item["first"], r["session"]), max(item["last"], r["session"])
    proposed = []
    for rule_id, item in sorted(rules.items(), key=lambda kv: -kv[1]["issue_count"]):
        title, predicate = RULE_TEXT[rule_id.split(":")[0]]
        proposed.append({
            "rule_id": rule_id, "title": title, "predicate": predicate, "status": "PROPOSED_NOT_APPLIED",
            "issue_count": item["issue_count"], "by_code": dict(item["by_code"]),
            "tickers": sorted(item["tickers"]), "first_session": item["first"], "last_session": item["last"],
        })
    (output / "proposed_rules.json").write_text(json.dumps(proposed, indent=2, ensure_ascii=False), encoding="utf-8")

    price_rows = [r for r in rows if r["residual_bps"] != "" and r["review_unit"] == "ROW"]
    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "status": "PROPOSAL_ONLY_NO_ADJUDICATION",
        "snapshot_id": snapshot_id, "raw_data_hash": export.get("raw_data_hash"),
        "quality_model_version": export.get("quality_model_version"),
        "inputs": {
            "issues": {"path": str(args.issues), "sha256": sha256(args.issues)},
            "issuer_candidates": ({"path": str(args.issuer_candidates), "sha256": sha256(args.issuer_candidates)}
                                  if args.issuer_candidates.exists() else None),
            "database_opened_read_only": str(args.db),
        },
        "gates": {"block_bps": args.block_bps, "warn_bps": args.warn_bps,
                  "dividend_half_unit": DIVIDEND_HALF_UNIT, "extreme_return_floor": EXTREME_RETURN_FLOOR,
                  "arca_transfer_marker": ARCA_TRANSFER},
        "issue_count": len(rows),
        "by_review_unit": dict(Counter(r["review_unit"] for r in rows)),
        "by_root_cause": dict(Counter(r["root_cause"] for r in rows).most_common()),
        "by_root_cause_and_handling": {f"{k[0]} -> {k[1]} [{k[2]}]": v for k, v in sorted(
            Counter((r["root_cause"], r["proposed_handling"], r["review_unit"]) for r in rows).items(),
            key=lambda kv: -kv[1])},
        "row_review": {
            "total": len(residual),
            "price_rows": len(price_rows),
            "price_rows_decision_relevant": sum(1 for r in price_rows if r["decision_relevance"]),
            "price_rows_decision_relevant_from_2009": sum(
                1 for r in price_rows if r["decision_relevance"] and r["session"] >= "2009-01-01"),
            "price_rows_within_other_range": sum(1 for r in price_rows if r["within_other_range"] is True),
            "non_price_rows": len(residual) - len(price_rows),
        },
        "self_checks": {
            "all_issues_classified_once": True,
            "qa_value_reproduction_failures": len(reproduction_failures),
            "unclassified": sum(1 for r in rows if "UNCLASSIFIED" in r["root_cause"]),
        },
    }
    (output / "triage_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("issue_count", "by_review_unit", "by_root_cause", "row_review",
                                              "self_checks")}, indent=2))
    return 1 if reproduction_failures or summary["self_checks"]["unclassified"] else 0


if __name__ == "__main__":
    sys.exit(main())
