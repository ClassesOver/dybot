"""Shared pytest fixtures for PostgreSQL and SQLite migrated test databases."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet

from dybot.runtime.store import Store

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def migrated_db_url(tmp_path, monkeypatch) -> str:
    """Return a migrated database URL (PostgreSQL if configured, otherwise temporary SQLite)."""
    url = os.environ.get("DYBOT_DATABASE_URL") or os.environ.get("DYBOT_TEST_DATABASE_URL")
    if not url:
        url = f"sqlite:///{tmp_path / 'dybot_test.db'}"
        monkeypatch.setenv("DYBOT_DATABASE_URL", url)
        cfg = Config(str(REPO_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
        command.upgrade(cfg, "head")
    return url


@pytest.fixture()
def migrated_store(migrated_db_url, monkeypatch):
    """Yield a Store bound to a migrated database with a test encryption key configured."""
    if not os.environ.get("DYBOT_ENCRYPTION_KEY"):
        monkeypatch.setenv("DYBOT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    store = Store(migrated_db_url)
    try:
        yield store
    finally:
        store.engine.dispose()
