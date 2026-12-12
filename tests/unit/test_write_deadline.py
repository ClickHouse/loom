"""A request's writes start before its gate time plus `request_write_deadline_s`; a later
ClickHouse insert, Postgres write or post-handler row answers 504 REQUEST_DEADLINE, while
its handler and its reads run on (server/core/write_deadline.py)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.core import background, pg, write_deadline
from server.core.errors import RequestDeadlineError
from server.settings import settings
from server.transport import gates, post_rows
from server.transport._common import begin_request
from tests.unit.clock_fake import ManualClock

R = 600.0


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The deadline's monotonic clock, moved by the test."""
    manual = ManualClock(t=1000.0)
    monkeypatch.setattr(write_deadline, "time", SimpleNamespace(monotonic=manual.monotonic))
    monkeypatch.setattr(settings, "request_write_deadline_s", R)
    return manual


def _past(clock: ManualClock) -> None:
    write_deadline.start()
    clock.advance(R)


class _Driver:
    """The driver behind CHClient: what reaches it."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def query(self, sql: str, parameters: Any, settings: Any, **kwargs: Any) -> Any:
        self.sent.append(sql)
        return SimpleNamespace(column_names=["v"], result_rows=[(1,)], summary={})

    async def command(self, sql: str, **kwargs: Any) -> Any:
        self.sent.append(sql)
        return SimpleNamespace(summary={})

    async def insert(self, *args: Any, **kwargs: Any) -> Any:
        self.sent.append("insert")


@pytest.fixture
def driver(monkeypatch: pytest.MonkeyPatch) -> tuple[ch_mod.CHClient, _Driver]:
    fake = _Driver()

    async def unguarded(*args: Any, **kwargs: Any) -> None:
        return None

    client = ch_mod.CHClient()
    monkeypatch.setattr(type(client), "client", property(lambda self: fake))
    monkeypatch.setattr(ch_mod, "guard_pending_schema", unguarded)
    return client, fake


async def test_a_clickhouse_write_past_the_deadline_never_reaches_the_server(
    clock: ManualClock, driver: tuple[ch_mod.CHClient, _Driver]
) -> None:
    client, fake = driver
    _past(clock)
    with pytest.raises(RequestDeadlineError) as refused:
        await client.insert("loom.memory", [{"org": "o", "namespace": "n"}])
    assert refused.value.code == "REQUEST_DEADLINE" and refused.value.status_code == 504
    with pytest.raises(RequestDeadlineError):
        await client.execute("INSERT INTO loom.memory SELECT * FROM loom.memory")
    assert fake.sent == []


async def test_reads_and_deletes_run_past_the_deadline(
    clock: ManualClock, driver: tuple[ch_mod.CHClient, _Driver]
) -> None:
    client, fake = driver
    _past(clock)
    assert await client.query_all("SELECT 1 AS v") == [{"v": 1}]
    await client.execute("ALTER TABLE loom.memory DELETE WHERE org = 'o'")
    assert fake.sent == ["SELECT 1 AS v", "ALTER TABLE loom.memory DELETE WHERE org = 'o'"]


async def test_a_write_just_before_the_deadline_starts(
    clock: ManualClock, driver: tuple[ch_mod.CHClient, _Driver]
) -> None:
    client, fake = driver
    write_deadline.start()
    clock.advance(R - 0.001)
    await client.execute("INSERT INTO loom.memory SELECT * FROM loom.memory")
    assert fake.sent == ["INSERT INTO loom.memory SELECT * FROM loom.memory"]


async def test_no_deadline_outside_a_request(
    clock: ManualClock, driver: tuple[ch_mod.CHClient, _Driver]
) -> None:
    """A worker pass, the boot and a CLI command draw none: their own bounds apply."""
    client, fake = driver
    clock.advance(10 * R)
    await client.execute("INSERT INTO loom.memory SELECT * FROM loom.memory")
    assert fake.sent == ["INSERT INTO loom.memory SELECT * FROM loom.memory"]


class _Conn:
    """A pooled Postgres connection: its statements, its transaction's start, commit and
    rollback."""

    def __init__(self) -> None:
        self.log: list[str] = []

    def is_closed(self) -> bool:
        return False

    def transaction(self) -> Any:
        log = self.log

        class _Tx:
            async def start(self) -> None:
                log.append("BEGIN")

            async def commit(self) -> None:
                log.append("COMMIT")

            async def rollback(self) -> None:
                log.append("ROLLBACK")

        return _Tx()

    async def execute(self, sql: str, *args: Any) -> str:
        self.log.append(sql)
        return "UPDATE 1"

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.log.append(sql)
        return [(1,)]


@pytest.fixture
def conn(monkeypatch: pytest.MonkeyPatch) -> _Conn:
    fake = _Conn()

    @asynccontextmanager
    async def connection() -> AsyncIterator[_Conn]:
        yield fake

    monkeypatch.setattr(pg, "connection", connection)
    return fake


async def test_a_postgres_commit_past_the_deadline_rolls_back(
    clock: ManualClock, conn: _Conn
) -> None:
    write_deadline.start()
    with pytest.raises(RequestDeadlineError):
        async with pg.transaction() as tx:
            await tx.execute("UPDATE loom.idempotency SET state = 'done'")
            clock.advance(R)
    assert conn.log == ["BEGIN", "UPDATE loom.idempotency SET state = 'done'", "ROLLBACK"]


async def test_a_postgres_statement_that_changes_rows_is_refused_past_the_deadline(
    clock: ManualClock, conn: _Conn
) -> None:
    _past(clock)
    for sql in (
        "UPDATE loom.idempotency SET state = 'done'",
        "WITH gone AS (DELETE FROM loom.idempotency WHERE org = $1) SELECT 1",
        "INSERT INTO loom.tenancy (org) VALUES ($1) ON CONFLICT DO NOTHING RETURNING org",
    ):
        with pytest.raises(RequestDeadlineError):
            await pg.fetch(sql, "o")
        with pytest.raises(RequestDeadlineError):
            await pg.execute(sql, "o")
    # A read runs, as does a lock or a setting, which changes no row.
    assert await pg.fetchval("SELECT updated_at, deleted FROM loom.orgs") == 1
    assert await pg.execute("SELECT pg_advisory_lock($1)", 1) == "UPDATE 1"
    assert conn.log == ["SELECT updated_at, deleted FROM loom.orgs", "SELECT pg_advisory_lock($1)"]


async def test_a_spawned_task_carries_the_deadline_and_a_detached_one_does_not(
    clock: ManualClock,
) -> None:
    async def write() -> str:
        write_deadline.check("a write")
        return "written"

    _past(clock)
    with pytest.raises(RequestDeadlineError):
        await background.create_deferred_task(write())
    with pytest.raises(RequestDeadlineError):
        await background.TaskSet().spawn(write(), name="child")
    # A process-lifetime task belongs to no request.
    assert await background.detached_task(write(), name="loop") == "written"


async def test_the_gate_draws_the_deadline_and_a_new_request_clears_it(
    clock: ManualClock,
) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["memory.set"]
    target = gates.authz_target(op, org="o", namespace="n", auth=None)
    await gates.authorize(op, None, target, transport="http")
    clock.advance(R - 1)
    write_deadline.check("a write")
    clock.advance(1)
    with pytest.raises(RequestDeadlineError):
        write_deadline.check("a write")
    # The next call an MCP batch serves on this task starts with none.
    begin_request()
    write_deadline.check("a write")


async def test_post_handler_rows_past_the_deadline_are_not_started(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import _common

    started: list[str] = []

    async def emit(**kwargs: Any) -> None:
        started.append(kwargs["op_name"])

    monkeypatch.setattr(_common, "emit_op_audit", emit)
    monkeypatch.setattr(_common, "emit_budget_violation", emit)
    op = OPERATIONS_BY_NAME["memory.set"]
    _past(clock)
    await post_rows.post_handler_rows(
        op,
        transport="http",
        request_id="r",
        org="o",
        namespace="n",
        agent="a",
        actor="u",
        input_obj=None,
        elapsed_ms=10_000_000,
        response_body={},
        idem=(None, None),
        replay_headers={},
    )
    assert started == []


def _probe(monkeypatch: pytest.MonkeyPatch, clock: ManualClock, *, writes: bool) -> Any:
    from tests.unit.mcp_probe import serve_probe

    async def handler(inp: Any) -> Any:
        clock.advance(R)  # the handler outlives the deadline, then reads, or writes
        if writes:
            await ch_mod.get_client().insert("loom.memory", [{"org": "acme"}])
        return None

    return serve_probe(monkeypatch, handler=handler)


def test_an_op_that_writes_past_the_deadline_answers_504_on_both_transports(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.transport import mcp_call
    from tests.unit.mcp_probe import PATH, TOOL

    probe = _probe(monkeypatch, clock, writes=True)
    r = probe["http"].post(PATH, json={}, headers={"Authorization": "Bearer alice"})
    assert r.status_code == 504, r.text
    assert r.json()["detail"]["code"] == "REQUEST_DEADLINE"
    out = asyncio.run(
        mcp_call._call_tool(1, {"name": TOOL, "arguments": {}}, auth=probe["tokens"]["alice"])
    )
    assert out["error"]["data"]["code"] == "REQUEST_DEADLINE"


def test_an_op_that_only_reads_past_the_deadline_answers(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.mcp_probe import PATH

    probe = _probe(monkeypatch, clock, writes=False)
    r = probe["http"].post(PATH, json={}, headers={"Authorization": "Bearer alice"})
    assert r.status_code == 200, r.text
