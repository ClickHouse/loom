"""Keeping and offering proven queries: an answer keeps one shared record per statement
shape of each live source it cited, written through the memory write path as its asker,
under the label `memory.set` computes, with the server's reserved trace, a key already
kept counting as kept, and no statement text in a log line; nothing is kept before every
live process runs the migration, for an asker who may not write the namespace, from a
source that is gone or not ClickHouse, or from an answer that read a mirror, more than
one namespace, for a narrowed audience, another namespace's text or stored content; and a
refusal offers at most three records of the same registration over the tables it names,
the store order kept, a record of another value or registration, or classed `high`, left
out, and notes each one offered as served."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.assistant.app import runtime
from server.auth.bot_flags import BotFlags
from server.auth.context import current_auth, set_current_auth
from server.auth.jwt import AuthInfo
from server.core.ch import current_query_tag, query_tag
from server.live.app import proven
from server.live.domain import digests
from server.live.domain.model import SourceRow
from server.live.domain.proven import CitedStatement, record_key, run_tag
from server.live.domain.sqltext import parameterize
from server.live.store import proven as proven_store
from server.memory import store as memory_store
from server.memory.app import query as memory_query
from server.operations.base import Role
from tests.unit.ch_fake import RecordingCH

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
        self.written_as: list[dict[str, Any]] = []
        self.refusal: Exception | None = None
        self.counted: list[tuple[str, int]] = []
        self.reach_asked: list[tuple[str, str, Role]] = []
        self.noted: list[tuple[str, str, str, list[str]]] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    w = _World()

    async def fleet_at_cached(migration: int) -> bool:
        return w.ready

    async def row(org: str, namespace: str, name: str, **_: Any) -> SourceRow | None:
        return w.sources.get(name)

    async def handle_memory_set(write: Any, **kw: Any) -> Any:
        w.writes.append(write)
        w.written_as.append(kw)
        if w.refusal is not None:
            raise w.refusal
        return SimpleNamespace()

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        """The gate's answer for the bound asker's own roles; a writer when none is bound."""
        w.reach_asked.append((org, namespace, role))
        asker = current_auth()
        return asker is None or any(r.value >= role.value for r in asker.roles)

    def record(*, result: str, n: int = 1) -> None:
        w.counted.append((result, n))

    def note_shared_served(op: str, org: str, namespace: str, rows: list[Any]) -> None:
        w.noted.append((op, org, namespace, [r.memory_key for r in rows]))

    monkeypatch.setattr(proven.machines, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(proven.registrations, "row", row)
    monkeypatch.setattr(proven, "handle_memory_set", handle_memory_set)
    monkeypatch.setattr(proven.authz, "row_reach", row_reach)
    monkeypatch.setattr(proven.metrics, "record_live_proven", record)
    monkeypatch.setattr(proven, "note_shared_served", note_shared_served)
    yield w
    set_current_auth(None)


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
    # The label `memory.set` computes for the asker's write in the request.
    assert world.written_as == [{"labelled": True}]
    assert world.reach_asked == [("acme", NS, Role.WRITER)]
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
        "run": run_tag(RUN),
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


@pytest.mark.parametrize(
    "asker",
    [
        AuthInfo(
            subject="ana@example.com",
            org="acme",
            namespaces=(NS,),
            roles=(Role.VIEWER,),
            is_service_account=False,
        ),
        # A read-only bot's token, every role of which `verify_token` serves at viewer.
        AuthInfo(
            subject="sa:reporter",
            org="acme",
            namespaces=(NS,),
            roles=(Role.VIEWER,),
            is_service_account=True,
            bot_flags=BotFlags(read_only=True),
        ),
    ],
    ids=["viewer", "read-only-bot"],
)
def test_an_asker_who_may_only_read_the_namespace_keeps_nothing(
    world: _World, asker: AuthInfo
) -> None:
    """Fails when an asker whose own `memory.set` there is refused writes a record every
    reader of the namespace recalls."""
    set_current_auth(asker)
    asyncio.run(proven.keep("acme", RUN, [_cited()]))
    assert world.reach_asked == [("acme", NS, Role.WRITER)]
    assert world.writes == [] and world.counted == [("skipped", 1)]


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


def _receipt(op: str) -> Any:
    return SimpleNamespace(op=op)


@pytest.mark.parametrize(
    ("ticket", "carried", "ops", "kept"),
    [
        # One namespace, no mirror, live results alone and an op that holds no content.
        ({}, set(), ("live.query", "insights.catalog"), True),
        ({"mirrored": True}, set(), ("live.query",), False),
        ({"members": (NS, "acme-docs")}, set(), ("live.query",), False),
        # An answer for an audience narrower than the asker's, whose conversation the
        # namespace's other readers do not see; one that narrows nothing keeps.
        ({"answer_reach": SimpleNamespace(narrowed=True)}, set(), ("live.query",), False),
        ({"answer_reach": SimpleNamespace(narrowed=False)}, set(), ("live.query",), True),
        # A result that held another namespace's text, or the text of none.
        ({}, {("acme", "acme-docs")}, ("live.query",), False),
        ({}, {("acme", "")}, ("live.query",), False),
        ({}, {("acme", NS)}, ("live.query",), True),
        # A read of stored content, which may serve a row of one user or one audience.
        ({}, set(), ("live.query", "memory.search"), False),
        ({}, set(), ("live.query", "knowledge.search"), False),
        ({}, set(), ("live.query", "code.read_file"), False),
    ],
)
def test_an_answer_keeps_records_only_when_it_read_nothing_beyond_its_namespace(
    ticket: dict[str, Any], carried: set[tuple[str, str]], ops: tuple[str, ...], kept: bool
) -> None:
    """Fails when an answer whose statements could quote text a namespace's readers do not
    all read keeps a record every reader of the namespace recalls."""
    base = {"org": "acme", "namespace": NS, "mirrored": False, "members": (NS,)}
    held = SimpleNamespace(**(base | {"answer_reach": None} | ticket))
    state = SimpleNamespace(carried=carried, receipts=[_receipt(op) for op in ops])
    assert runtime._keeps_proven(held, state) is kept  # type: ignore[arg-type]
    assert runtime._keeps_proven(held, None) is False  # type: ignore[arg-type]


def test_a_kept_answer_keeps_its_cited_statements_after_it(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []

    async def keep(org: str, run_id: str, statements: Any) -> None:
        return None

    def deferred(coro: Coroutine[Any, Any, Any], *, name: str) -> None:
        coro.close()
        started.append(name)

    monkeypatch.setattr(runtime.live_proven, "keep", keep)
    monkeypatch.setattr(runtime, "create_deferred_task", deferred)
    ticket = SimpleNamespace(org="acme", namespace=NS, mirrored=False, members=(NS,))
    runtime._keep_proven(ticket, RUN, [_cited_pair()])  # type: ignore[arg-type]
    # No ad hoc statement cited: nothing to keep.
    runtime._keep_proven(ticket, RUN, [])  # type: ignore[arg-type]
    assert started == ["live.proven.keep"]


def test_no_statement_literal_table_or_run_reaches_the_log(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    """The kept value holds the statement's literals: a log line names only the outcome."""
    caplog.set_level(logging.DEBUG)
    asyncio.run(proven.keep("acme", RUN, [_cited()]))
    world.refusal = HTTPException(422, detail={"code": "VALUE_TOO_LARGE"})
    asyncio.run(proven.keep("acme", RUN, [_cited()]))
    world.refusal = None
    asyncio.run(proven.keep("acme", RUN, [_cited(name="gone"), _cited("SELECT 1 FROM system.one")]))
    world.sources[NAME] = _source(deleted=True)
    asyncio.run(proven.keep("acme", RUN, [_cited()]))
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "proven query kept" in text and "VALUE_TOO_LARGE" in text
    for secret in ("paid", "shop.orders", "status", RUN, run_tag(RUN), "SELECT"):
        assert secret not in text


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
        "run": run_tag(RUN),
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
        "k6": _record("k6", _value(example={"p1": 6})),
        "k7": _record("k7", _value(example={"p1": 5})),
    }

    async def example_keys(org: str, ns: str, name: str, tags: list[str], **_: Any) -> list[str]:
        asked.append((org, ns, name, tags))
        return ["k5", "k1", "k2", "k3", "k4", "k6", "k7"]

    async def shared_rows(org: str, ns: str, keys: list[str]) -> list[Any]:
        return [held[k] for k in keys if k in held]

    monkeypatch.setattr(proven.store, "example_keys", example_keys)
    monkeypatch.setattr(proven, "shared_rows", shared_rows)
    offered = asyncio.run(proven.examples(_source(), ["shop.orders"]))
    assert [(q.memory_key, q.example) for q in offered] == [
        ("k5", {"p1": 9}),
        ("k1", {"p1": 7}),
        ("k6", {"p1": 6}),
    ]
    assert asked == [("acme", NS, NAME, ["live-table:shop.orders"])]
    assert world.counted == [("returned", 3)]
    # Only the records offered are served, as the read receipts name them.
    assert world.noted == [("live.query", "acme", NS, ["k5", "k1", "k6"])]
    # No table of the source named: no read.
    assert asyncio.run(proven.examples(_source(), [])) == [] and len(asked) == 1


def test_a_store_that_fails_offers_none(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def example_keys(*_: Any, **__: Any) -> list[str]:
        raise RuntimeError("store down")

    monkeypatch.setattr(proven.store, "example_keys", example_keys)
    assert asyncio.run(proven.examples(_source(), ["shop.orders"])) == []
    assert world.counted == [] and world.noted == []


def test_the_examples_read_under_the_request_s_tag_and_their_step_s(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read leaves the request's tag as it found it: a later statement of the request
    carries the request's alone."""
    tags: list[str] = []

    async def example_keys(*_: Any, **__: Any) -> list[str]:
        tags.append(current_query_tag())
        return ["k1"]

    async def shared_rows(org: str, ns: str, keys: list[str]) -> list[Any]:
        tags.append(current_query_tag())
        return [_record("k1", _value())]

    monkeypatch.setattr(proven.store, "example_keys", example_keys)
    monkeypatch.setattr(proven, "shared_rows", shared_rows)
    with query_tag("live.query req-1"):
        assert len(asyncio.run(proven.examples(_source(), ["shop.orders"]))) == 1
        assert current_query_tag() == "live.query req-1"
    assert tags == ["live.query req-1 live.proven.examples"] * 2


def test_a_record_classed_high_is_never_offered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an offer reads a `high` record into a model's context: the candidates'
    read leaves them out, and so does the read of their rows."""
    ch = RecordingCH().on("FROM loom.memory", [{"memory_key": "k1"}])
    keys = asyncio.run(
        proven_store.example_keys("acme", NS, NAME, ["live-table:shop.orders"], ch=ch)  # type: ignore[arg-type]
    )
    assert keys == ["k1"]
    assert "AND sensitivity != 'high'" in ch.calls[0].sql
    asked: list[dict[str, Any]] = []

    async def get_many_by_keys(identity: Any, keys: list[str], **kw: Any) -> list[Any]:
        asked.append({"identity": identity, "keys": keys, **kw})
        return []

    monkeypatch.setattr(memory_store, "get_many_by_keys", get_many_by_keys)
    monkeypatch.setattr(memory_query, "request_scope", lambda: "scope")
    assert asyncio.run(memory_query.shared_rows("acme", NS, ["k1"])) == []
    (read,) = asked
    assert read["exclude_high_sensitivity"] is True and read["scope"] == "scope"
    assert (read["identity"].agent, read["identity"].user_id, read["identity"].session_id) == (
        "-",
        "-",
        "-",
    )
