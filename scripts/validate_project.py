"""Run locked-environment, offline tests, new-database migrations and document checks."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\(\s*(?:<([^>]+)>|([^\s)]+))(?:\s+\"[^\"]*\")?\s*\)")


def check_document_links(root: Path = PROJECT_ROOT) -> list[str]:
    errors = []
    documents = [*root.glob("*.md"), *(root / "docs").rglob("*.md")]
    for document in documents:
        for match in MARKDOWN_LINK.finditer(document.read_text(encoding="utf-8")):
            target = match.group(1) or match.group(2)
            windows_path = bool(re.match(r"^[A-Za-z]:[\\/]", target))
            if target.startswith("#") or (urlsplit(target).scheme and not windows_path):
                continue
            local = unquote(target.split("#", 1)[0].split("?", 1)[0])
            if local and not (document.parent / local).exists():
                errors.append(f"{document.relative_to(root)}: missing local target {target}")
    return errors


def _run_tests(root: Path, workdir: Path) -> int:
    import pytest
    # CWD isolation prevents default relative SQLite paths from resolving to
    # the business database. Tests retain the actual checkout as their root.
    original_cwd = Path.cwd()
    original_connection = sqlite3.connect

    def isolated_connection(database, *arguments, **keywords):
        filename = os.fsdecode(database)
        if filename not in {"", ":memory:"}:
            if filename.startswith("file:"):
                uri = urlsplit(filename)
                if parse_qs(uri.query).get("mode") == ["memory"]:
                    return original_connection(database, *arguments, **keywords)
                if uri.netloc not in {"", "localhost"}:
                    raise RuntimeError("SQLite tests must use the isolated validation directory.")
                filename = unquote(uri.path)
                if re.match(r"^/[A-Za-z]:/", filename):
                    filename = filename[1:]
            if not Path(filename).resolve().is_relative_to(workdir.resolve()):
                raise RuntimeError("SQLite tests must use the isolated validation directory.")
        return original_connection(database, *arguments, **keywords)

    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    with ExitStack() as guards:
        # SQLAlchemy's SQLite dialect uses dbapi2; guard both public entry points
        # so an explicit absolute path cannot bypass temporary-CWD isolation.
        for target in ("sqlite3.connect", "sqlite3.dbapi2.connect"):
            guards.enter_context(patch(target, isolated_connection))
        for target in ("requests.sessions.Session.request", "curl_cffi.requests.Session.request",
                       "socket.create_connection", "socket.socket.connect"):
            guards.enter_context(patch(target, side_effect=RuntimeError("Network disabled during project validation.")))
        try:
            os.chdir(workdir)
            return int(pytest.main([str(root / "tests"), "-q", "--rootdir", str(root),
                                   "--basetemp", str(workdir / "pytest"), "-p", "no:cacheprovider"]))
        finally:
            os.chdir(original_cwd)


@contextmanager
def _test_environment(overrides: dict[str, str]):
    # patch.dict restores the entire mapping. Windows drops inherited empty
    # variables on reassignment, breaking Git's numbered process configuration.
    previous = {name: os.environ.get(name) for name in overrides}
    try:
        os.environ.update(overrides)
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def validate_project(root: Path = PROJECT_ROOT) -> dict[str, object]:
    root = root.resolve()
    started = perf_counter()
    errors = check_document_links(root)
    if errors:
        raise ValueError("Local document links failed:\n" + "\n".join(errors))
    runtime = root / ".runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="project-validation-", dir=runtime) as temporary:
        workdir = Path(temporary)
        # Never inherit a user's production migration target.
        overrides = {
            "QUANT_DB_URL": f"sqlite:///{(workdir / 'migration.db').as_posix()}",
            "QUANT_MIRROR_DB_URL": f"sqlite:///{(workdir / 'mirror.db').as_posix()}",
            "QUANT_MIRROR_OPTIMIZATION_PATH": str(workdir / "mirror-result.json"),
            "PYTHONUTF8": "1", "MPLBACKEND": "Agg",
        }
        environment = {**os.environ, **overrides}
        commands = [
            [sys.executable, "-m", "scripts.check_environment"],
            [sys.executable, "-m", "pip", "check"],
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            [sys.executable, "-m", "alembic", "check"],
        ]
        for arguments in commands:
            subprocess.run(arguments, cwd=root, env=environment, check=True)
        with _test_environment(overrides):
            if _run_tests(root, workdir) != 0:
                raise RuntimeError("Offline project tests failed.")
    return {"status": "PASSED", "elapsed_seconds": perf_counter() - started,
            "checks": ["locked_environment", "pip_check", "offline_tests", "new_database_migration", "local_document_links"],
            "business_database_used": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        result = validate_project()
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Project validation failed: {exc}")
        return 1
    print(f"Project validation passed in {result['elapsed_seconds']:.2f} seconds.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
