"""Keeping and offering proven queries: an answer keeps one shared record per statement
shape of each live source it cited, written through the memory write path as its asker
with the server's reserved trace, a key already kept counting as kept; nothing is kept
before every live process runs the migration, from a source that is gone or not
ClickHouse, or from an answer that read a mirror or more than one namespace; and a
refusal offers the records of the same registration over the tables it names, the store
order kept, a record of another value or registration left out."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.assistant.app import runtime
from server.live.app import proven
from server.live.domain import digests
from server.live.domain.model import SourceRow
from server.live.domain.proven import CitedStatement, record_key, run_tag
from server.live.domain.sqltext import parameterize

NS, NAME, RUN = "acme-shop", "orders", "assistant-0123"
SQL = "SELECT sku, count() AS n FROM shop.orders WHERE status = 'paid' GROUP BY sku"


def _source(**over: Any) -> SourceRow:
    columns = {f: "" for f in SourceRow.__dataclass_fields__} | {
        "org": "acme",
        "namespace": NS,
        "source_name": NAME,
        "source_id": "src-1",
        "version": 1,
        "deleted": False,
        "port": 8443,
        "secure": True,
        "generation": 1,
        "replica_hosts": [],
        "database": "shop",
        "objects": ["shop.orders", "shop.items"],
        "attested_objects": [],
        "value_columns": [],
        "ad_hoc_sql": 1,
        "cluster_reads": False,
        "engine": "clickhouse",
        "credential_mode": "service",
        "active_spec": "",
        "check_state": "ready",
    }
    return SourceRow.of(columns | over)


def _cited(sql: str = SQL, name: str = NAME) -> CitedStatement:
    return CitedStatement(
        namespace=NS,
        source_name=name,
        sql=sql,
        statement_digest=digests.statement_digest(sql),
        columns=(("sku", "String"), ("n", "UInt64")),
        as_of=datetime(2026, 11, 2, 10, tzinfo=UTC),
    )


class _World:
    def __init__(self) -> None:
        self.ready = True
        self.sources: dict[str, SourceRow] = {NAME: _source()}
        self.writes: list[Any] = []
        self.refusal: Exception | None = None
        self.counted: list[tuple[str, int]] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def fleet_at_cached(migration: int) -> bool:
        return w.ready

    async def row(org: str, namespace: str, name: str, **_: Any) -> SourceRow | None:
        return w.sources.get(name)

    async def handle_memory_set(write: Any, **_: Any) -> Any:
        w.writes.append(write)
        if w.refusal is not None:
            raise w.refusal
        return SimpleNamespace()

    def record(*, result: str, n: int = 1) -> None:
        w.counted.append((result, n))

    monkeypatch.setattr(proven.machines, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(proven.registrations, "row", row)
    monkeypatch.setattr(proven, "handle_memory_set", handle_memory_set)
    monkeypatch.setattr(proven.metrics, "record_live_proven", record)
    return w


def test_a_cited_statement_is_kept_as_a_shared_record_with_the_server_s_trace(
    world: _World,
) -> None:
    asyncio.run(proven.keep("acme", RUN, [_cited()]))
    (write,) = world.writes
    shape = parameterize(SQL)
    assert shape is not None
    assert (write.org, write.namespace, write.agent, write.user_id, write.session_id) == (
        "acme",
        NS,
        "-",
        "-",
        "-",
    )
    assert write.memory_key == record_key(NAME, shape.shape, RUN)
    assert (write.memory_type, write.source_class, write.if_match_sha256) == (
        "proven_query",
        "derived",
        "absent",
    )
    assert write.tags == ["live-source:orders", "live-table:shop.orders"]
    assert write._trace == f"live.proven:{run_tag(RUN)}"
    assert write.value == {
        "statement": (
            "SELECT sku, count() AS n FROM shop.orders WHERE status = {p1:String} GROUP BY sku"
        ),
        "params": [{"name": "p1", "type": "String"}],
        "example": {"p1": "paid"},
        "statement_digest": digests.statement_digest(SQL),
        "shape": shape.shape,
        "tables": ["shop.orders"],
        "registration": f"{NS}/{NAME}",
        "source_id": "src-1",
        "engine": "clickhouse",
        "columns": [["sku", "String"], ["n", "UInt64"]],
        "as_of": "2026-11-02T10:00:00Z",
        "run_id": RUN,
    }
    assert world.counted == [("kept", 1)]


def test_one_answer_keeps_one_record_per_shape_and_a_retry_finds_it_kept(world: _World) -> None:
    other_value = SQL.replace("'paid'", "'open'")
    asyncio.run(proven.keep("acme", RUN, [_cited(), _cited(other_value)]))
    assert len(world.writes) == 1
    world.refusal = HTTPException(409, detail={"code": "PRECONDITION_FAILED"})
    asyncio.run(proven.keep("acme", RUN, [_cited()]))
    assert world.counted == [("kept", 1), ("kept", 1)]


@pytest.mark.parametrize(
    ("change", "sql"),
    [
        ({"deleted": True}, SQL),
        ({"engine": "postgres"}, SQL),
        # Not a query, and a query of no table of the source.
        ({}, "DESCRIBE TABLE shop.orders"),
        ({}, "SELECT 1 FROM system.one"),
    ],
)
def test_a_statement_with_no_record_to_keep_is_skipped(
    world: _World, change: dict[str, Any], sql: str
) -> None:
    world.sources[NAME] = _source(**change)
    asyncio.run(proven.keep("acme", RUN, [_cited(sql)]))
    assert world.writes == [] and world.counted == [("skipped", 1)]


def test_a_source_that_is_gone_or_a_refused_write_skips_and_a_failed_store_never_raises(
    world: _World,
) -> None:
    asyncio.run(proven.keep("acme", RUN, [_cited(name="gone")]))
    world.refusal = HTTPException(422, detail={"code": "VALUE_TOO_LARGE"})
    asyncio.run(proven.keep("acme", RUN, [_cited()]))
    world.refusal = HTTPException(503, detail={"code": "BACKEND_UNAVAILABLE"})
    asyncio.run(proven.keep("acme", RUN, [_cited()]))
    assert world.counted == [("skipped", 1), ("skipped", 1)]


def test_nothing_is_kept_before_every_live_process_runs_the_migration(world: _World) -> None:
    world.ready = False
    asyncio.run(proven.keep("acme", RUN, [_cited()]))
    assert world.writes == [] and world.counted == []


def _cited_pair() -> tuple[dict[str, Any], dict[str, Any]]:
    request = {"source": f"{NS}/{NAME}", "sql": SQL}
    reply = {
        "op": f"{NS}/{NAME}",
        "generated": True,
        "status": "ok",
        "statement_digest": digests.statement_digest(SQL),
    }
    return request, reply


@pytest.mark.parametrize(
    ("mirrored", "members", "kept"),
    [(False, (NS,), True), (True, (NS,), False), (False, (NS, "acme-docs"), False)],
)
def test_an_answer_keeps_records_only_from_one_namespace_and_no_mirror(
    monkeypatch: pytest.MonkeyPatch, mirrored: bool, members: tuple[str, ...], kept: bool
) -> None:
    started: list[str] = []

    async def keep(org: str, run_id: str, statements: Any) -> None:
        return None

    def deferred(coro: Coroutine[Any, Any, Any], *, name: str) -> None:
        coro.close()
        started.append(name)

    monkeypatch.setattr(runtime.live_proven, "keep", keep)
    monkeypatch.setattr(runtime, "create_deferred_task", deferred)
    ticket = SimpleNamespace(org="acme", mirrored=mirrored, members=members)
    runtime._keep_proven(ticket, RUN, [_cited_pair()])  # type: ignore[arg-type]
    runtime._keep_proven(ticket, RUN, [])  # type: ignore[arg-type]
    assert started == (["live.proven.keep"] if kept else [])


def _record(key: str, value: dict[str, Any]) -> Any:
    return SimpleNamespace(memory_key=key, value=value)


def _value(**over: Any) -> dict[str, Any]:
    return {
        "statement": "SELECT 1 FROM shop.orders WHERE id = {p1:Int64}",
        "params": [{"name": "p1", "type": "Int64"}],
        "example": {"p1": 7},
        "statement_digest": "a" * 64,
        "shape": "b" * 64,
        "tables": ["shop.orders"],
        "registration": f"{NS}/{NAME}",
        "source_id": "src-1",
        "columns": [],
        "as_of": "2026-11-02T10:00:00Z",
        "run_id": RUN,
        **over,
    }


def test_a_refusal_offers_the_registration_s_records_in_the_store_s_order(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[Any, ...]] = []
    held = {
        "k1": _record("k1", _value()),
        "k2": _record("k2", _value(source_id="src-0")),  # an earlier registration's
        "k3": _record("k3", {"note": "not a proven query"}),
        "k5": _record("k5", _value(example={"p1": 9})),
    }

    async def example_keys(org: str, ns: str, name: str, tags: list[str], **_: Any) -> list[str]:
        asked.append((org, ns, name, tags))
        return ["k5", "k1", "k2", "k3", "k4"]

    async def shared_rows(org: str, ns: str, keys: list[str]) -> list[Any]:
        return [held[k] for k in keys if k in held]

    monkeypatch.setattr(proven.store, "example_keys", example_keys)
    monkeypatch.setattr(proven, "shared_rows", shared_rows)
    offered = asyncio.run(proven.examples(_source(), ["shop.orders"]))
    assert [(q.memory_key, q.example) for q in offered] == [("k5", {"p1": 9}), ("k1", {"p1": 7})]
    assert asked == [("acme", NS, NAME, ["live-table:shop.orders"])]
    assert world.counted == [("returned", 2)]
    # No table of the source named: no read.
    assert asyncio.run(proven.examples(_source(), [])) == [] and len(asked) == 1


def test_a_store_that_fails_offers_none(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def example_keys(*_: Any, **__: Any) -> list[str]:
        raise RuntimeError("store down")

    monkeypatch.setattr(proven.store, "example_keys", example_keys)
    assert asyncio.run(proven.examples(_source(), ["shop.orders"])) == []
    assert world.counted == []
