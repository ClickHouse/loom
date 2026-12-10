"""An integration run of the Postgres authority stops at start without an exported
LOOM_PG_DSN, wherever its settings declared the authority, instead of skipping every
Postgres test (`tests/integration/_pg_database.require_pg_dsn`)."""

from __future__ import annotations

import os

import pytest

from server.settings import Settings
from tests.integration._pg_database import require_pg_dsn

DSN = "postgres://x/y"


@pytest.mark.parametrize(
    "authority,environ,refused",
    [
        ("postgres", {}, True),
        ("postgres", {"LOOM_PG_DSN": ""}, True),
        ("postgres", {"LOOM_STORAGE_AUTHORITY": "postgres"}, True),
        ("postgres", {"LOOM_PG_DSN": DSN}, False),
        # The ClickHouse-only parts and the Lite run.
        ("clickhouse", {}, False),
        ("clickhouse", {"LOOM_PG_DSN": DSN}, False),
    ],
)
def test_a_run_under_the_postgres_authority_needs_a_dsn(authority, environ, refused):
    if not refused:
        require_pg_dsn(authority, environ)
        return
    with pytest.raises(pytest.UsageError, match="export LOOM_PG_DSN"):
        require_pg_dsn(authority, environ)


@pytest.fixture
def unexported(monkeypatch):
    for name in ("LOOM_STORAGE_AUTHORITY", "LOOM_PG_DSN", "LOOM_SETTINGS_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_ENV_FILE", "")
    return monkeypatch


def test_a_settings_file_authority_without_an_exported_dsn_stops(unexported, tmp_path):
    path = tmp_path / "loom.yaml"
    path.write_text("version: 1\nsettings:\n  storage_authority: postgres\n")
    unexported.setenv("LOOM_SETTINGS_FILE", str(path))
    authority = Settings().storage_authority
    assert authority == "postgres"
    with pytest.raises(pytest.UsageError, match="export LOOM_PG_DSN"):
        require_pg_dsn(authority, os.environ)


def test_a_dotenv_authority_without_an_exported_dsn_stops(unexported, tmp_path):
    path = tmp_path / ".env"
    path.write_text(f"LOOM_STORAGE_AUTHORITY=postgres\nLOOM_PG_DSN={DSN}\n")
    authority = Settings(_env_file=str(path)).storage_authority
    assert authority == "postgres"
    with pytest.raises(pytest.UsageError, match="export LOOM_PG_DSN"):
        require_pg_dsn(authority, os.environ)
