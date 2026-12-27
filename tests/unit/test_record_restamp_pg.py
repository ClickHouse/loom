"""A record rewritten in place under the Postgres authority (`records.restamp_records`),
against recording stores: the head replace runs inside its removal path, so the strict
governance guard counts no bypass, and a record the authority holds at another version
than ClickHouse's copy, or one made active while the head is a record the call leaves, is
left in both stores, and so is every record of a call that sets a status when one is
left; a record made active on a key with no head becomes its head. The statements run
against Postgres in tests/integration/test_decision_records_pg.py."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from uuid import UUID

import pytest

from server.core import governance_journal, pg
from server.memory.app import records as record_app
from server.memory.store import record_rewrites

NOW = datetime(2031, 3, 1, 12, 0, 0)
R1 = "00000000-0000-0000-0000-0000000000a1"
R2 = "00000000-0000-0000-0000-0000000000a2"
OTHER = "00000000-0000-0000-0000-0000000000b9"
KEY = "decision:" + "a" * 32
FIELDS: list[dict[str, Any]] = [
    {"field_name": "outcome", "field_type": "string", "required": True},
    {"field_name": "owner", "field_type": "string"},
]


def _row(rid: str, version: int, status: str = "active") -> dict[str, Any]:
    return {
        "record_id": rid,
        "org": "acme",
        "namespace": "team",
        "schema_id": "00000000-0000-0000-0000-000000000007",
        "schema_name": "decision",
        "memory_key": KEY,
        "memory_id": None,
        "identity_agent": "agent-1",
        "user_id": "-",
        "session_id": "-",
        "record_json": json.dumps({"outcome": "Blue-green"}),
        "status": status,
        "valid_at": None,
        "valid_to": None,
        "version": version,
        "created_at": NOW,
        "updated_at": NOW,
        "tombstoned_at": None,
        "source_class": "asserted",
    }


def _head(rid: str, version: int) -> dict[str, Any]:
    """The key's head as the head read returns it."""
    return {
        "record_id": rid,
        "version": version,
        "schema_name": "decision",
        "memory_key": KEY,
        "identity_agent": "agent-1",
        "user_id": "-",
        "session_id": "-",
    }


class _Conn:
    """One transaction's connection: each statement goes through the guard, as asyncpg's
    query logger sends it, and is logged; the head and the pending versions are given."""

    def __init__(self, log: list[str], head: tuple[str, int] | None, pending: dict[str, int]):
        self.log, self.head, self.pending = log, head, pending

    def _seen(self, sql: str) -> None:
        governance_journal.observe_pg(sql)
        self.log.append(sql.split("(", 1)[0].split(" WHERE", 1)[0].strip())

    async def execute(self, sql: str, *args: Any) -> str:
        self._seen(sql)
        return "OK"

    async def executemany(self, sql: str, rows: Any) -> None:
        self._seen(sql)

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self._seen(sql)
        return None if self.head is None else {"rid": self.head[0], "version": self.head[1]}

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self._seen(sql)
        if "jsonb_array_elements" in sql:
            return [{"rid": r, "version": v} for r, v in self.pending.items()]
        if "FROM loom.records" in sql and self.head is not None:
            return [_head(*self.head)]
        return []


class _Stores:
    def __init__(self) -> None:
        self.log: list[str] = []
        self.head: tuple[str, int] | None = (R1, 2)
        self.pending: dict[str, int] = {}
        self.clickhouse: list[str] = []


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch, strict_guard: None) -> _Stores:
    """The Postgres authority, `pg:loom.records` a content table of the census, a key
    whose ClickHouse copy holds R1 active at version 2 and R2 superseded at version 1."""
    held = _Stores()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(governance_journal, "_census", frozenset({"pg:loom.records"}))

    async def schema(*_a: Any) -> tuple[str, list[dict[str, Any]], dict[str, Any], str]:
        return "sid", FIELDS, {str(f["field_name"]): f for f in FIELDS}, ""

    async def stored(*_a: Any, **_k: Any) -> Any:
        rows = {R1: _row(R1, 2), R2: _row(R2, 1, "superseded")}
        out = {
            rid: record_rewrites.StoredRecord(r["status"], r["version"], r)
            for rid, r in rows.items()
        }
        return out, {R1}, {}

    async def restamp(*args: Any, **_k: Any) -> set[str]:
        held.clickhouse += sorted(args[4])
        return set(args[4])

    class _Client:
        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            held.log.append(f"clickhouse {table}")

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[_Conn]:
        yield _Conn(held.log, held.head, held.pending)

    monkeypatch.setattr(record_app, "_active_schema", schema)
    monkeypatch.setattr(record_rewrites, "stored", stored)
    monkeypatch.setattr(record_rewrites, "restamp", restamp)
    monkeypatch.setattr(record_app, "get_client", _Client)
    monkeypatch.setattr(pg, "transaction", transaction)
    return held


def _change(**over: Any) -> record_app.RecordChange:
    return record_app.RecordChange({"outcome": "Canary first"}, **over)


async def test_the_head_replace_runs_inside_its_removal_path(stores: _Stores) -> None:
    """Fails when the Postgres head replace runs outside `store.superseded`, which the
    strict guard refuses, or ClickHouse's row is written before it."""
    assert await record_app.restamp_records("acme", "team", "decision", KEY, {R1: _change()}) == 1
    assert [s for s in stores.log if s.startswith(("DELETE", "INSERT"))] == [
        "DELETE FROM loom.records",
        "INSERT INTO loom.records",
        "INSERT INTO loom.record_fields",
    ]
    assert stores.clickhouse == [R1] and not governance_journal.bypasses()


async def test_a_record_a_newer_write_replaced_is_left_in_both_stores(stores: _Stores) -> None:
    """Fails when a rewrite built from ClickHouse's copy of R1 takes the head back from a
    newer record R2, or lands R1 in ClickHouse, while a pending job carries R1 at a newer
    version than the one read."""
    stores.head, stores.pending = (R2, 5), {R1: 5, R2: 5}
    assert await record_app.restamp_records("acme", "team", "decision", KEY, {R1: _change()}) == 0
    assert not [s for s in stores.log if s.startswith(("DELETE", "INSERT", "UPDATE"))]
    assert stores.clickhouse == []


async def test_a_record_made_active_beside_another_head_leaves_the_whole_swap(
    stores: _Stores,
) -> None:
    """Fails when a change that makes R2 active swaps out a head the call does not rewrite
    (the authority's head is the key's current record, whatever ClickHouse read), or when
    the swap's other half, R1 leaving active, lands without it."""
    stores.head = (OTHER, 7)
    swap = {R2: _change(status="active"), R1: _change(status="superseded")}
    assert await record_app.restamp_records("acme", "team", "decision", KEY, swap) == 0
    assert not [s for s in stores.log if s.startswith(("DELETE", "INSERT", "UPDATE"))]
    assert stores.clickhouse == []


async def test_a_swap_whose_promoted_record_moved_is_left_in_both_stores(
    stores: _Stores,
) -> None:
    """Fails when a swap built from a stale read of R2 still lands R1 superseded: the
    authority's head would be deleted with none written, and the key would hold no active
    record."""
    swap = {
        R1: _change(status="superseded", read_version=2),
        R2: _change(status="active", read_version=0),
    }
    assert await record_app.restamp_records("acme", "team", "decision", KEY, swap) == 0
    assert not [s for s in stores.log if s.startswith(("DELETE", "INSERT", "UPDATE"))]
    assert stores.clickhouse == []


async def test_a_record_made_active_on_a_key_with_no_head_becomes_its_head(
    stores: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rewrite that makes R1 active on a key whose records are all closed
    writes no head: ClickHouse would hold an active record the authority does not."""

    async def closed(*_a: Any, **_k: Any) -> Any:
        rows = {R1: _row(R1, 2, "superseded"), R2: _row(R2, 1, "superseded")}
        out = {
            rid: record_rewrites.StoredRecord(r["status"], r["version"], r)
            for rid, r in rows.items()
        }
        return out, set(), {}

    monkeypatch.setattr(record_rewrites, "stored", closed)
    stores.head = None
    change = {R1: _change(status="active")}
    assert await record_app.restamp_records("acme", "team", "decision", KEY, change) == 1
    assert [s for s in stores.log if s.startswith(("DELETE", "INSERT"))] == [
        "INSERT INTO loom.records",
        "INSERT INTO loom.record_fields",
    ]
    assert stores.clickhouse == [R1] and not governance_journal.bypasses()


_PKEYS = ("pk-ana",)


@pytest.mark.parametrize(
    ("scrub", "conflict_keys", "dropped", "held_dropped"),
    [
        (False, None, (), []),
        (True, None, ("conflicts", "conflict_classes", "priors"), []),
        (True, _PKEYS, (), [(["owner_ref", "decision_maker_ref"], list(_PKEYS))]),
    ],
)
async def test_a_job_entry_rewritten_takes_its_rows_and_their_classes_together(
    stores: _Stores,
    monkeypatch: pytest.MonkeyPatch,
    scrub: bool,
    conflict_keys: Any,
    dropped: tuple[str, ...],
    held_dropped: list[tuple[list[str], list[str]]],
) -> None:
    """Fails when a rewrite of an open job's entry sets its record rows without the class
    list beside them, which would pair the new rows with the classes of the old, when a
    scrubbing rewrite drops the conflict rows and leaves their classes, or when one asked
    to delete the conflicts holding some person keys alone drops every conflict the job
    carries."""
    from server.core import jobs
    from server.memory.store import pg_records

    rewrites: list[tuple[str, dict[str, Any], tuple[str, ...]]] = []
    filtered: list[tuple[list[str], list[str]]] = []

    async def rewrite(*args: Any, drop: tuple[str, ...] = (), **_k: Any) -> list[float]:
        rewrites.append((str(args[4]), dict(args[5]), tuple(drop)))
        return []

    async def execute(self: _Conn, sql: str, *args: Any) -> str:
        if sql == pg_records._DROP_HELD_CONFLICTS:
            assert (args[:3], args[3]) == (("acme", "team", UUID(R1)), pg_records.KIND)
            filtered.append((list(args[4]), list(args[5])))
        return "OK"

    monkeypatch.setattr(jobs, "rewrite_memory", rewrite)
    monkeypatch.setattr(_Conn, "execute", execute)
    stores.pending = {R1: 2}
    await pg_records.restamp_heads(
        "acme",
        "team",
        "decision",
        KEY,
        [_row(R1, 3)],
        {},
        {R1: 2},
        scrub=scrub,
        whole=False,
        conflict_keys=conflict_keys,
    )
    [(rid, entry, drop)] = rewrites
    assert rid == R1 and drop == dropped
    assert filtered == held_dropped
    assert entry["record_classes"] == ["asserted"]
    assert len(entry["records"]) == 1 and "source_class" not in entry["records"][0]


@pytest.mark.parametrize("conflict_keys", [None, _PKEYS])
async def test_the_erasure_form_deletes_the_conflicts_holding_the_keys_asked(
    stores: _Stores, monkeypatch: pytest.MonkeyPatch, conflict_keys: Any
) -> None:
    """Fails when a rewrite asked to delete the conflict rows holding some person keys
    alone deletes every conflict row naming the record, in ClickHouse or in an open job
    that carries the record, or the reverse."""
    deleted: list[Any] = []

    async def delete_below(*_a: Any, conflict_keys: Any = None, **_k: Any) -> None:
        deleted.append(conflict_keys)

    async def no_wait(_leases: Any) -> None:
        return None

    monkeypatch.setattr(record_rewrites, "delete_below", delete_below)
    monkeypatch.setattr(pg, "wait_out", no_wait)
    changes = {R1: _change()}
    assert (
        await record_app.restamp_records(
            "acme", "team", "decision", KEY, changes, scrub=True, conflict_keys=conflict_keys
        )
        == 1
    )
    assert deleted == [conflict_keys]
    filtered = [sql for sql in stores.log if sql.startswith("UPDATE loom.jobs j SET payload")]
    assert len(filtered) == (conflict_keys is not None)


async def test_conflict_keys_on_another_schema_is_refused_before_any_read(
    stores: _Stores,
) -> None:
    """Fails when a rewrite of another schema's records matches its conflict rows by the
    decision schema's ref fields and deletes none of them, with no error."""
    with pytest.raises(ValueError, match="decision records"):
        await record_app.restamp_records(
            "acme", "team", "requirement", KEY, {R1: _change()}, scrub=True, conflict_keys=_PKEYS
        )
    assert stores.log == [] and stores.clickhouse == []
