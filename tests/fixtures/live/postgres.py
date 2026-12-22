"""A stored Postgres registration and a pool whose connections a test scripts, for the
Postgres runner's tests: each statement's header and rows come as given, an error is
raised where it stands, and every call the runner makes on a connection is recorded."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Final

import pytest

from server.live.app import registrations
from server.live.app.engines import postgres
from server.live.app.registrations import Pinned
from server.live.domain.model import Operation, Param, Registration, SourceRow
from tests.fixtures.live.clickhouse import source_row
from tests.fixtures.live.registrations import registration

# A row that never arrives: the statement runs until its task is cancelled.
HANG: Final = object()

OBJECTS_JSON = (
    '[{"object":"public.orders","columns":[{"name":"id","type":"integer"},'
    '{"name":"note","type":"text"}]}]'
)


def postgres_registration(name: str = "orders", **kw: Any) -> Registration:
    return registration(name, engine="postgres", **kw)


def pg_source_row(reg: Registration, **kw: Any) -> SourceRow:
    """The stored row `reg` was resolved from: the same id and generation."""
    return source_row(
        reg,
        **{
            "engine": "postgres",
            "host": "pg.example.com",
            "port": 5432,
            "database": "app",
            "objects": ["public.orders"],
            "objects_json": OBJECTS_JSON,
            "server_version": "18.1",
            **kw,
        },
    )


def pg_operation(
    op_id: str = "by_id",
    *,
    columns: Sequence[tuple[str, str]] = (("id", "int4"), ("note", "text")),
    params: Sequence[Param] = (Param("id", "int", required=True),),
) -> Operation:
    return Operation(
        id=op_id,
        kind="get",
        title="One order",
        description="An order by its id.",
        body={"sql": "SELECT id, note FROM public.orders WHERE id = $1"},
        params=tuple(params),
        columns=tuple(columns),
        golden_params={"id": 1},
    )


def attributes(header: Sequence[tuple[str, str]]) -> list[SimpleNamespace]:
    """A prepared statement's attributes as the driver gives them."""
    return [SimpleNamespace(name=n, type=SimpleNamespace(name=t)) for n, t in header]


@dataclass
class Script:
    """What the next statement answers: its header and rows, `HANG` among them waiting
    for a cancel, or an error raised at `raise_at` ("prepare" or "cursor")."""

    header: Sequence[tuple[str, str]] = (("id", "int4"), ("note", "text"))
    rows: Sequence[Any] = ()
    error: BaseException | None = None
    raise_at: str = "prepare"


@dataclass
class FakeConnection:
    script: Script
    calls: list[tuple[Any, ...]] = field(default_factory=list)

    def transaction(self, **kw: Any) -> FakeTransaction:
        self.calls.append(("transaction", kw))
        return FakeTransaction(self)

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append(("execute", sql))
        return ""

    async def prepare(self, sql: str) -> FakeStatement:
        self.calls.append(("prepare", sql))
        if self.script.error is not None and self.script.raise_at == "prepare":
            raise self.script.error
        return FakeStatement(self)

    async def close(self, *, timeout: float | None = None) -> None:  # noqa: ASYNC109 — the driver's signature
        self.calls.append(("close",))

    def terminate(self) -> None:
        self.calls.append(("terminate",))


@dataclass
class FakeTransaction:
    con: FakeConnection

    async def start(self) -> None:
        self.con.calls.append(("begin",))

    async def rollback(self) -> None:
        self.con.calls.append(("rollback",))

    async def __aenter__(self) -> FakeTransaction:
        self.con.calls.append(("savepoint",))
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.con.calls.append(("release",))


@dataclass
class FakeStatement:
    con: FakeConnection

    def get_attributes(self) -> list[SimpleNamespace]:
        return attributes(self.con.script.header)

    async def cursor(self, *args: Any, prefetch: int) -> AsyncIterator[Any]:
        self.con.calls.append(("cursor", args, prefetch))
        script = self.con.script
        if script.error is not None and script.raise_at == "cursor":
            raise script.error
        for r in script.rows:
            if r is HANG:
                await asyncio.Event().wait()
            yield r


@dataclass
class CatalogConnection(FakeConnection):
    """A connection the checklist reads the catalog on: a statement answers the rows
    `answers` holds for it, and none when it holds none, which passes an item that lists
    what fails. A read of `pg_settings` answers the values its session started with,
    `session`, as a pooled connection keeps them from its own login."""

    answers: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    session: dict[str, str] = field(default_factory=dict)

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append(("fetch", sql))
        if "pg_settings" in sql:
            return [{"name": n, "setting": v, "source": "user"} for n, v in self.session.items()]
        return self.answers.get(sql, [])


@dataclass
class FakePool:
    """A pool whose connections answer `script`; `acquire_error` is raised while one is
    acquired, before any statement."""

    script: Script = field(default_factory=Script)
    acquire_error: BaseException | None = None
    acquired: int = 0
    connections: list[FakeConnection] = field(default_factory=list)

    @asynccontextmanager
    async def acquire(self, *, timeout: float) -> AsyncIterator[FakeConnection]:  # noqa: ASYNC109 — the driver's signature
        self.acquired += 1
        if self.acquire_error is not None:
            raise self.acquire_error
        con = FakeConnection(self.script)
        self.connections.append(con)
        yield con


def serve(
    monkeypatch: pytest.MonkeyPatch, row: SourceRow, pool: FakePool, *, address: str = "203.0.113.9"
) -> list[str]:
    """`pool` as the pool of every Postgres leg, with `row` as the stored row and `address`
    vetted for its host; the list returned records each pool lookup."""
    looked: list[str] = []

    async def leg_row(_: Any) -> SourceRow:
        return row

    async def pin(row: Any, host: str | None = None) -> Pinned:
        return Pinned(host or row.host, address, "")

    @asynccontextmanager
    async def held(r: SourceRow, pinned: Pinned) -> AsyncIterator[FakePool]:
        looked.append(pinned.address)
        yield pool

    monkeypatch.setattr(registrations, "leg_row", leg_row)
    monkeypatch.setattr(registrations, "pin", pin)
    monkeypatch.setattr(postgres, "_pool", held)
    return looked


@dataclass
class IdlePool:
    """A pool with one idle connection, `con`, for a check refused at the role's
    connection limit to borrow; `lent` records each time it is taken and given back."""

    con: Any
    lent: list[str] = field(default_factory=list)

    def get_idle_size(self) -> int:
        return 1

    async def acquire(self) -> Any:
        self.lent.append("acquire")
        return self.con

    async def release(self, con: Any) -> None:
        assert con is self.con
        self.lent.append("release")


async def hold_idle(
    monkeypatch: pytest.MonkeyPatch, row: SourceRow, pool: IdlePool, *, address: str = "203.0.113.9"
) -> None:
    """`pool` as the pool this process holds for `row`, built as a call at `address` builds
    it, its call ended."""
    pools = postgres._Pools()

    async def create_pool(**_: Any) -> IdlePool:
        return pool

    monkeypatch.setattr(postgres, "_POOLS", pools)
    monkeypatch.setattr(postgres.asyncpg, "create_pool", create_pool)
    pools.release(await pools.get(row, Pinned(row.host, address, "")))
