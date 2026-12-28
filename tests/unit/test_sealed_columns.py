"""The sealed-column registry (`server/core/sealed_columns.py`): every entry says what it is,
or why it is no credential, and names only columns its table has, on ClickHouse
(schemas/schema.sql) and, for a Postgres entry or one the Postgres authority holds, in
schemas/pg_migrations; and a value kept for no use is resealed but never listed."""

from __future__ import annotations

import re
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from server.core.sealed_columns import REMOVAL_BY_KIND, STORED, STORED_PG, SealedColumn
from server.memory.store import pg_held
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.schema_ddl import column_names

ROOT = Path(__file__).resolve().parents[2]
PG_MIGRATIONS = ROOT / "schemas" / "pg_migrations"


def _named(entry: SealedColumn) -> list[str]:
    """Every column the entry names."""
    named = [
        entry.column,
        *entry.key,
        entry.namespace,
        entry.name,
        entry.owner,
        entry.age_from,
        entry.verified_from,
        entry.scope_from,
        entry.uses_from,
        entry.serves_if,
    ]
    return [c for c in named if c]


@cache
def _pg_columns(table: str) -> set[str]:
    """Each column of `table` in schemas/pg_migrations, created or added later."""
    out: set[str] = set()
    name = re.escape(table)
    for path in sorted(PG_MIGRATIONS.glob("*.sql")):
        text = path.read_text(encoding="utf-8")
        if m := re.search(rf"CREATE TABLE IF NOT EXISTS {name} \((.*?)\n\)", text, re.S):
            out |= set(re.findall(r"(?m)^\s{4}(\w+) ", m[1]))
        out |= set(re.findall(rf"ALTER TABLE {name}\s+ADD COLUMN IF NOT EXISTS (\w+)", text))
    out -= {"PRIMARY", "UNIQUE", "CONSTRAINT", "CHECK", "FOREIGN"}
    return out


def _label(entry: SealedColumn) -> str:
    return f"{entry.table}.{entry.column}"


@pytest.mark.parametrize("entry", [*STORED, *STORED_PG, pg_held.SIGNING_COLUMN], ids=_label)
def test_each_entry_is_a_kind_with_its_scope_or_says_why_it_is_none(entry: SealedColumn) -> None:
    if entry.listed:
        assert entry.kind is not None and not entry.why_unlisted, _label(entry)
        assert entry.kind in REMOVAL_BY_KIND
        assert entry.owner_scope != "namespace" or entry.namespace, "a namespace's column"
    else:
        assert entry.kind is None and entry.why_unlisted.strip(), _label(entry)


@pytest.mark.parametrize("entry", STORED, ids=_label)
def test_a_clickhouse_entry_names_its_tables_columns(entry: SealedColumn) -> None:
    table = entry.table.removeprefix("loom.")
    columns = set(column_names(table))
    assert sorted(set(_named(entry)) - columns) == []
    if entry.pg_head:
        assert sorted(set(_named(entry)) - _pg_columns(entry.table)) == []


@pytest.mark.parametrize("entry", [*STORED_PG, pg_held.SIGNING_COLUMN], ids=_label)
def test_a_postgres_entry_names_its_tables_columns(entry: SealedColumn) -> None:
    assert _pg_columns(entry.table), f"no {entry.table} in schemas/pg_migrations"
    assert sorted(set(_named(entry)) - _pg_columns(entry.table)) == []


def test_a_retired_row_is_cleared_on_the_repository_and_tracker_tables_alone() -> None:
    cleared = {e.table for e in (*STORED, *STORED_PG) if e.clear_retired}
    assert cleared == {"loom.code_repos", "loom.qa_sources"}
    for table in cleared:
        assert "active" in column_names(table.removeprefix("loom."))


def test_a_retired_row_is_never_read_as_a_credential() -> None:
    """The inventory and the hourly count read a cleared table's live rows alone: a removed
    row an older build left holding its value is the reseal's to clear, never a listed row."""
    from server.identity.store import credentials as store

    for entry in (e for e in STORED if e.clear_retired):
        for sql in (
            store._ch_statement(entry, org=True, after="", values=False),
            store._pg_statement(entry, org=True, after=False, values=False),
        ):
            assert " AND active" in sql, _label(entry)
    plain = next(e for e in STORED if e.listed and not e.clear_retired)
    assert " active" not in store._ch_statement(plain, org=True, after="", values=False)


def test_a_postgres_head_entry_carries_no_clickhouse_filter() -> None:
    """A `pg_head` entry is read on Postgres with its ClickHouse entry's filters, so it may
    hold none: a ClickHouse filter would reach Postgres as its SQL."""
    assert [_label(e) for e in STORED if e.pg_head and (e.where or e.in_force)] == []


def test_a_value_kept_for_no_use_is_out_of_the_inventory_alone() -> None:
    """A retired signing or audit key and a replaced model configuration keep their sealed
    value: the inventory and its hourly count read the rows in force alone, so a rotation
    clears an overdue mark, while the reseal reads every row."""
    from server.identity.store import credentials as store

    held = [e for e in (*STORED, *STORED_PG) if e.in_force]
    assert {e.table for e in held} == {
        "loom.signing_keys",
        "loom.audit_keys",
        "loom.provider_configuration",
    }
    for entry in held:
        sql = (
            store._pg_statement(entry, org=False, after=False, values=False)
            if entry in STORED_PG
            else store._ch_statement(entry, org=False, after="", values=False)
        )
        assert entry.in_force in sql


async def test_the_reseal_reads_past_the_rows_in_force(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the reseal skips a retired key or a replaced configuration, which would
    leave it sealed under a root the deployment is retiring."""
    from server.cli import secrets as cli
    from server.core import pg

    sent: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            sent.append(sql)
            return []

        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            return None

        async def insert(self, table: str, rows: list[Any], settings: Any = None) -> None:
            raise AssertionError("a dry run writes nothing")

    # The tables resealed row by row under their own leases are other tests' to read: the
    # audit key's among them (test_audit_keys.py).
    scanned = {e.table for e in STORED if e.in_force} - {"loom.audit_keys"}

    async def by_rows(table: str, *_: Any, **__: Any) -> tuple[int, list[str]] | None:
        return None if table in scanned else (0, [])

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(cli, "_reseal_registry", by_rows)
    await cli.reseal_all(_CH(), dry_run=True)  # type: ignore[arg-type]
    for entry in (e for e in STORED if e.in_force and e.table in scanned):
        read = [q for q in sent if f"FROM {entry.table} FINAL WHERE {entry.column} != ''" in q]
        assert read and not any(entry.in_force in q for q in read), _label(entry)

    filters: list[str] = []

    async def reseal_table(
        table: str, keys: Any, column: str, path: Any, purpose: str, where: str, dry: bool
    ) -> tuple[int, list[str]]:
        filters.append(where)
        return 0, []

    async def no_held_writes(*, dry_run: bool, page: int) -> tuple[int, list[str]]:
        return 0, []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(cli, "_reseal_pg_table", reseal_table)
    monkeypatch.setattr(pg_held, "reseal_signing", no_held_writes)
    await cli.reseal_postgres(dry_run=True)
    assert filters and not any(e.in_force in f for e in STORED_PG if e.in_force for f in filters)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_deployment_entries_list_the_values_in_force() -> None:
    """On the real statements: the signing and audit keys in force and not the retired ones
    (an audit key in its grace still holds its private half), and of two saves of the model
    configuration the committed one, not the replaced or pending save."""
    from server.identity.store import credentials as store

    head = "gAAAAABpAAAA" + "x" * 20
    local = LocalCH(
        ddl("signing_keys"),
        ddl("audit_keys"),
        ddl("provider_configuration"),
        "INSERT INTO loom.signing_keys (kid, algorithm, sealed_key, activate_at, retired_at) "
        f"VALUES ('k-new', 'RS256', '{head}', '2026-01-01 00:00:00', NULL), "
        f"('k-old', 'RS256', '{head}', '2025-01-01 00:00:00', '2026-01-01 00:00:00'), "
        f"('default', 'HS256', '{head}', '2025-01-01 00:00:00', NULL)",
        "INSERT INTO loom.audit_keys (kid, sealed_private, public_key, activate_at, retired_at) "
        f"VALUES ('a-new', '{head}', 'p', '2026-01-01 00:00:00', NULL), "
        f"('a-old', '{head}', 'p', '2025-01-01 00:00:00', '2026-01-01 00:00:00')",
        "INSERT INTO loom.provider_configuration (config_id, state, envelope, version) VALUES "
        f"('00000000-0000-4000-8000-000000000001', 'active', '{head}', 1), "
        f"('00000000-0000-4000-8000-000000000002', 'active', '{head}', 2), "
        f"('00000000-0000-4000-8000-000000000003', 'queued', '{head}', 3)",
    )
    found = {}
    for entry in STORED:
        if entry.listed and entry.kind in ("signing_key", "audit_key", "model_provider"):
            page = await store.entry_page(
                store.Source(entry, False), org=None, after=None, limit=10, ch=local
            )
            found[entry.kind] = [r["key"] for r in page]
    assert found == {
        "signing_key": [("k-new",)],
        "audit_key": [("a-new",)],
        "model_provider": [("00000000-0000-4000-8000-000000000002",)],
    }


def test_each_kind_has_one_removal_sentence() -> None:
    for kind, sentence in REMOVAL_BY_KIND.items():
        assert sentence.endswith(".") and sentence[0].isupper(), kind
    kinds = {e.kind for e in (*STORED, *STORED_PG) if e.kind}
    assert kinds <= set(REMOVAL_BY_KIND)


def test_a_table_held_by_postgres_is_read_there_by_one_twin() -> None:
    """A table in both registries is the same credential: one kind, owner scope and key."""
    pg = {e.table: e for e in STORED_PG if e.listed}
    for entry in STORED:
        twin = pg.get(entry.table)
        if entry.listed and twin is not None and twin.column == entry.column:
            assert (twin.kind, twin.owner_scope, twin.key) == (
                entry.kind,
                entry.owner_scope,
                entry.key,
            )


@pytest.mark.parametrize("held", [False, True], ids=["clickhouse", "postgres"])
def test_each_listed_entry_is_read_where_the_authority_keeps_it(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """Under the Postgres authority no entry is read from a ClickHouse table Postgres holds
    (the repository registry's ClickHouse table is a mirror without the token) and a source
    registry's head is read on Postgres; without it, nothing is read on Postgres."""
    from server.core import pg
    from server.identity.store import credentials as store

    monkeypatch.setattr(pg, "enabled", lambda: held)
    read = store.sources()
    on_pg = {(s.entry.table, s.entry.column) for s in read if s.on_pg}
    on_ch = {s.entry.table for s in read if not s.on_pg}
    if not held:
        assert on_pg == set()
        assert {s.entry for s in read} == {e for e in STORED if e.listed}
        return
    assert not on_ch & {e.table for e in STORED_PG}
    assert {(e.table, e.column) for e in STORED_PG if e.listed} <= on_pg
    assert ("loom.knowledge_sources", "credential_enc") in on_pg
    assert len({(s.entry.table, s.entry.column) for s in read}) == len(read)


@pytest.mark.parametrize("on_pg", [False, True], ids=["clickhouse", "postgres"])
@pytest.mark.parametrize(
    "entry", [e for e in (*STORED, *STORED_PG) if e.listed and e.name], ids=_label
)
async def test_a_holders_read_binds_the_named_holders_alone(
    monkeypatch: pytest.MonkeyPatch, entry: SealedColumn, on_pg: bool
) -> None:
    """Fails when a section's read of a holder entry reads every row, or a bound shifts: each
    holder by its namespace and name, or by name in an entry with no namespace column."""
    from server.core import pg
    from server.identity.store import credentials as store

    seen: dict[str, Any] = {}

    async def fetch(sql: str, *args: Any) -> list[Any]:
        seen.update(sql=sql, args=args)
        return []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            seen.update(sql=sql, params=params)
            return []

    monkeypatch.setattr(pg, "fetch", fetch)
    named = [("team", "wiki"), ("team", "drive"), ("team", "wiki")]
    after = ("acme",) * len(entry.key)
    source = store.Source(entry, on_pg)
    await store.entry_page(source, org="acme", after=after, limit=5, named=named, ch=_CH())
    names = ["drive", "wiki"]
    if on_pg:
        held = [["team", "team"], names] if entry.namespace else [names]
        assert list(seen["args"]) == ["acme", *held, *after, 5]
        bound = {int(n) for n in re.findall(r"\$(\d+)", seen["sql"])}
        assert bound == set(range(1, len(seen["args"]) + 1))
    else:
        pairs = [("team", "drive"), ("team", "wiki")]
        assert seen["params"]["h"] == (pairs if entry.namespace else names)
        assert "{h:Array(" in seen["sql"]
    await store.entry_page(source, org="acme", after=None, limit=5, ch=_CH())
    assert "{h:" not in seen["sql"] and "unnest" not in seen["sql"]


async def test_a_key_longer_than_a_form_field_bounds_the_next_page_in_parts() -> None:
    """Fails when a ClickHouse read binds a key element past one form field whole, which
    ClickHouse refuses: each element is bound by `ch_params.text`, a short one as before
    and a longer one in parts that concat joins back."""
    from server.core.ch_params import FIELD_BYTES
    from server.identity.store import credentials as store

    seen: dict[str, Any] = {}

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            seen.update(sql=sql, params=params)
            return []

    entry = next(e for e in STORED if e.kind == "connected_account" and e.listed)
    subject = "\U0001f5dd" * FIELD_BYTES  # four times what one field carries
    source = store.Source(entry, False)
    await store.entry_page(source, org="acme", after=("acme", subject, "notion"), limit=5, ch=_CH())
    parts = sorted((k for k in seen["params"] if k.startswith("a1_")), key=lambda k: int(k[3:]))
    assert len(parts) > 1
    assert "".join(seen["params"][k] for k in parts) == subject
    assert all(len(seen["params"][k].encode()) <= FIELD_BYTES for k in parts)
    joined = ", ".join(f"{{{k}:String}}" for k in parts)
    assert f"> tuple({{a0:String}}, concat({joined}), {{a2:String}})" in seen["sql"]
    assert (seen["params"]["a0"], seen["params"]["a2"]) == ("acme", "notion")
