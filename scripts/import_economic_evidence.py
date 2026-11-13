"""Import immutable corporate-action evidence; manifests never approve themselves."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd

from storage.db import require_migrated_schema
from storage.repositories.trusted_data import TrustedMarketDataRepository


def import_economic_evidence(repository, manifest: dict, *, manifest_directory: Path,
                             recorded_by: str, status: str = "DRAFT") -> int:
    if not isinstance(manifest, dict):
        raise ValueError("Evidence manifest must be a JSON object.")
    allowed = {"kind", "event_id", "terms", "documents", "published_at", "supersedes_id"}
    unexpected = set(manifest) - allowed
    if unexpected:
        raise ValueError("Unsupported evidence fields (status and recorded_at are not manifest inputs): "
                         + ", ".join(sorted(unexpected)))
    if status not in {"DRAFT", "VERIFIED", "REVOKED"} or not recorded_by.strip():
        raise ValueError("Evidence requires an explicit reviewer/collector and a supported status.")
    if manifest.get("kind") not in {"SECURITY_DISTRIBUTION", "PRICE_BASIS", "SECURITY_CASH_SUBSTITUTION"}:
        raise ValueError("Unsupported economic evidence kind.")
    if not isinstance(manifest.get("terms"), dict) or not str(manifest.get("event_id", "")).strip():
        raise ValueError("Evidence requires a stable event_id and object terms.")
    json.dumps(manifest["terms"], allow_nan=False)
    published_at = manifest.get("published_at")
    if published_at is not None:
        stamp = pd.Timestamp(published_at)
        if pd.isna(stamp) or stamp.tzinfo is None:
            raise ValueError("Evidence published_at must include a timezone.")
    documents = manifest.get("documents")
    if not isinstance(documents, list) or not documents:
        raise ValueError("Evidence requires at least one original source document.")
    verified_documents = []
    for document in documents:
        if not isinstance(document, dict):
            raise ValueError("Evidence documents must be JSON objects.")
        uri = str(document.get("source_uri", ""))
        parsed = urlparse(uri)
        if parsed.scheme not in {"https", "http"} or not parsed.netloc:
            raise ValueError("Each original document requires its HTTP(S) source_uri.")
        raw_path = document.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("Each original document requires its local path.")
        path = Path(raw_path)
        if not path.is_absolute():
            path = manifest_directory / path
        path = path.resolve(strict=True)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if document.get("sha256", digest) != digest:
            raise ValueError(f"Evidence document SHA-256 mismatch: {path.name}.")
        verified_documents.append({**document, "path": str(path), "source_uri": uri, "sha256": digest})
    return repository.record_economic_evidence(kind=manifest["kind"], event_id=manifest["event_id"],
        terms=manifest["terms"], documents=verified_documents, status=status, recorded_by=recorded_by.strip(),
        published_at=published_at, supersedes_id=manifest.get("supersedes_id"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default="quant_research.db")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--recorded-by", required=True)
    parser.add_argument("--status", choices=("DRAFT", "VERIFIED", "REVOKED"), default="DRAFT",
                        help="VERIFIED is an explicit human review action; collected material remains DRAFT.")
    args = parser.parse_args()
    url = args.database if "://" in args.database else "sqlite:///" + Path(args.database).as_posix()
    repository = TrustedMarketDataRepository(db_url=url)
    require_migrated_schema(repository.engine)
    manifest = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    identifier = import_economic_evidence(repository, manifest, manifest_directory=args.manifest.resolve().parent,
                                         recorded_by=args.recorded_by, status=args.status)
    print(json.dumps({"economic_evidence_id": identifier, "status": args.status,
        "next_step": "Review original terms; materialize a new economic view and replay. Existing evidence is unchanged."}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
