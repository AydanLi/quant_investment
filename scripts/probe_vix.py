"""Observe public VIX delivery. No ETF API calls, database writes, or scheduling."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from config.settings import Config
from data.vix_preflight import probe_vix, summarize_observations


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, help="Append observations to a dedicated JSONL file.")
    args = parser.parse_args()
    if args.log is not None and args.log.suffix.lower() != ".jsonl":
        parser.error("--log must be a JSONL file.")
    records = []
    if args.log is not None and args.log.exists():
        records = [json.loads(line) for line in args.log.read_text(encoding="utf-8").splitlines()]
    current = probe_vix(Config()).report
    summary = summarize_observations([*records, current])
    if args.log is not None:
        args.log.parent.mkdir(parents=True, exist_ok=True)
        with args.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(current, allow_nan=False) + "\n")
    print(json.dumps({"observation": current, "summary": summary}, allow_nan=False, indent=2))
    if current["status"] == "PROVIDER_ERROR":
        return 3
    return 0 if current["ready_for_fetch"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
