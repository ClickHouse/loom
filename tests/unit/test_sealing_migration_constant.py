"""The migration that creates loom.audit_keys is the number every replica must run before
values are sealed under the sealing root: a build at that migration opens them. Renumbering
the file moves the constant with it."""

from __future__ import annotations

from pathlib import Path

from server.core.secrets_at_rest import SEALING_MIGRATION

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "schemas" / "migrations"
PG_MIGRATIONS = ROOT / "schemas" / "pg_migrations"


def test_the_constant_names_the_file_that_creates_the_audit_key_table() -> None:
    (path,) = MIGRATIONS.glob("*_audit_keys.sql")
    assert int(path.name.split("_", 1)[0]) == SEALING_MIGRATION
    text = path.read_text()
    assert "CREATE TABLE IF NOT EXISTS loom.audit_keys" in text
    assert "ENGINE = ReplacingMergeTree(version)" in text
    assert "ORDER BY kid" in text


def test_no_other_file_takes_the_number() -> None:
    taken = [p.name for p in MIGRATIONS.glob(f"{SEALING_MIGRATION:03d}_*.sql")]
    assert taken == [f"{SEALING_MIGRATION:03d}_audit_keys.sql"]


def test_postgres_holds_the_same_table() -> None:
    (path,) = PG_MIGRATIONS.glob("*_audit_keys.sql")
    text = path.read_text()
    assert "CREATE TABLE IF NOT EXISTS loom.audit_keys" in text
    for column in ("kid", "algorithm", "sealed_private", "public_key", "activate_at"):
        assert f"\n    {column} " in text, column
