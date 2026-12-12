"""`loom erasure-re-verify --purge`: the rows an older build's erasure stamped, counted
and deleted in the tables the census counts, bounded by the saga's census time."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from server.erasure.store import census, stamped
from server.erasure.store.predicates import UID

_CUT = datetime(2026, 1, 2, 3, 4, 5)
_SCHEMA = (Path(__file__).resolve().parents[2] / "schemas" / "schema.sql").read_text()


def _columns(table: str) -> set[str]:
    m = re.search(
        rf"CREATE TABLE IF NOT EXISTS {re.escape(table)}\n\((.*?)\n\)\nENGINE", _SCHEMA, re.S
    )
    assert m, table
    return set(re.findall(r"^\s+`([a-z_0-9]+)`", m.group(1), re.M))


class _CH:
    """One memory key, one record; every count finds a row and every mutation is done."""

    def __init__(self) -> None:
        self.counts: list[tuple[str, dict[str, Any]]] = []
        self.commands: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.counts.append((" ".join(sql.split()), params or {}))
        return {"n": 1}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "system.mutations" in sql:
            return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]
        if "DISTINCT namespace, memory_key" in sql:
            return [{"namespace": "ns", "memory_key": "k"}]
        if "toString(record_id) AS id" in sql:
            return [{"id": "00000000-0000-0000-0000-000000000001"}]
        return []

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.commands.append((" ".join(sql.split()), params or {}))


def test_every_stamped_table_is_counted_by_the_census_and_has_its_stamp_column() -> None:
    assert set(stamped.STAMPED) <= set(census.census_tables("namespace"))
    # the delete takes every row the count finds: no census exception applies
    assert not [s.table for s in census._CENSUS if s.table in stamped.STAMPED and s.not_residue]
    assert list(stamped.STAMPED)[-1] == "loom.memory"  # what the user scope reads goes first
    for table, pred in stamped.STAMPED.items():
        for col in re.findall(r"\b([a-z_]+) (?:<=|IS|=)", pred):
            assert col in _columns(table), (table, col)


def test_a_namespace_scope_counts_and_deletes_by_the_census_time() -> None:
    ch = _CH()
    found = asyncio.run(stamped.count_stamped("o", "namespace", ["a", "b"], before=_CUT, ch=ch))
    assert set(found) == set(stamped.STAMPED) and all(n == 1 for n in found.values())
    for sql, params in ch.counts:
        assert "namespace IN {ns:Array(String)}" in sql and " FINAL" not in sql
        assert params == {"org": "o", "cut": _CUT, "ns": ["a", "b"]}

    ch = _CH()
    asyncio.run(stamped.delete_stamped("o", "namespace", ["a", "b"], before=_CUT, ch=ch))
    deleted = [sql.split()[2] for sql, _ in ch.commands]
    assert deleted == list(stamped.STAMPED)
    for (sql, params), table in zip(ch.commands, deleted, strict=True):
        # a lightweight delete each, of what the old saga stamped and nothing written since
        assert sql.startswith(f"DELETE FROM {table} WHERE"), sql
        assert stamped.STAMPED[table] in sql and params["cut"] == _CUT
        assert params["ns"] == ["a", "b"]


def test_a_user_scope_binds_what_its_census_predicate_reads() -> None:
    """A mutation on a replicated table takes no subquery (code 36): the user's keys and
    record ids are read first, as their steps bind them."""
    ch = _CH()
    scopes = asyncio.run(stamped._user_scopes("o", "alice", ch=ch))
    assert list(scopes) == [t for t in stamped.STAMPED if census.scope_predicate(t, "user_id")]
    by_uid = [(UID, {"uid": "alice"})]
    assert {t for t, slices in scopes.items() if slices != by_uid} == {
        "loom.memory",
        "loom.memory_chunks",
        "loom.memory_belief_sources",
        "loom.memory_chunk_sources",
        "loom.memory_record_fields",
        "loom.memory_record_conflicts",
    }
    for table, slices in scopes.items():
        if slices == by_uid:
            assert census.scope_predicate(table, "user_id") == UID, table
        assert slices and all("SELECT" not in where for where, _ in slices), table

    ch = _CH()
    asyncio.run(stamped.delete_stamped("o", "user_id", "alice", before=_CUT, ch=ch))
    for sql, params in ch.commands:
        assert "SELECT" not in sql, sql
        assert params.get("cut") == _CUT
    assert ch.commands[-1][0].startswith("DELETE FROM loom.memory WHERE")


def test_the_owner_steps_are_the_steps_an_older_build_ran_as_a_stamp() -> None:
    for scope in ("namespace", "user_id"):
        owners = stamped.owner_steps(scope)
        assert owners and not any(step.startswith("pg_") for step in owners)
        assert {"documents.tombstone", "chunks.supersede"} <= owners
    assert "memory.tombstone" in stamped.owner_steps("namespace")
    assert "memory.retire" in stamped.owner_steps("user_id")
