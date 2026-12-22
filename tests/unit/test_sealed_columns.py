"""The sealed-column registry (`server/core/sealed_columns.py`): every entry says what it is,
or why it is no credential, and names only columns its table has, on ClickHouse
(schemas/schema.sql) and, for a Postgres entry or one the Postgres authority holds, in
schemas/pg_migrations."""

from __future__ import annotations

import re
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from server.core.sealed_columns import REMOVAL_BY_KIND, STORED, STORED_PG, SealedColumn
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


@pytest.mark.parametrize("entry", [*STORED, *STORED_PG], ids=_label)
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


@pytest.mark.parametrize("entry", STORED_PG, ids=_label)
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
        for statement in (store._ch_statement, store._pg_statement):
            sql = statement(entry, org=True, after=False, values=False)
            assert " AND active" in sql, _label(entry)
    plain = next(e for e in STORED if e.listed and not e.clear_retired)
    assert " active" not in store._ch_statement(plain, org=True, after=False, values=False)


def test_a_postgres_head_entry_carries_no_clickhouse_filter() -> None:
    """A `pg_head` entry is read on Postgres with its ClickHouse entry's `where`, so it may
    hold none: a ClickHouse filter would reach Postgres as its SQL."""
    assert [_label(e) for e in STORED if e.pg_head and e.where] == []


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
