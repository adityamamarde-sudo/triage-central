"""Pytest configuration ensuring unit/integration tests never write into the live SQLite DB."""

from __future__ import annotations

import os
from pathlib import Path
import pytest

from app.config import BASE_DIR
import app.main as app_main


@pytest.fixture(autouse=True)
def _isolate_default_sqlite_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect default triage_central.db paths during pytest into an isolated tmp_path."""
    default_db = Path(os.getenv("SQLITE_DB_PATH", str(BASE_DIR / "triage_central.db"))).resolve()
    orig_build = app_main.build_repository

    def _isolated_build(database_url: str, sqlite_path: Path):
        if not database_url.strip() and sqlite_path.resolve() == default_db:
            sqlite_path = tmp_path / "isolated_test.db"
        return orig_build(database_url, sqlite_path)

    monkeypatch.setattr(app_main, "build_repository", _isolated_build)
