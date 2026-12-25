"""The precheck of the migration from which a document chunk's vector is stored once, in
its copy (`prechecks.copy_backfill_complete`): it refuses while a namespace that holds
chunk vectors of a model the copies are for has no `ready` copy of that model, an access
mirror's too, and lists no derived shadow. Under the Postgres authority it reads the
`ready` rows there, on a connection and a loop of its own, since boot runs it on its
event loop's thread."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import pg
from server.core.paths import MIGRATIONS_DIR
from server.core.schema import prechecks
from server.core.vectors.index import pg_state
from server.core.vectors.index.domain import COPY_NAMESPACES
from server.knowledge.domain.vector_copy import VECTORS_IN_COPY_MIGRATION
from server.settings import settings

MIRROR = "acl-0123456789abcdef01234567"


class _CH:
    """The statements the precheck sends: the tables present, the `ready` copy rows, the
    models of the chunk vectors and, for each model, the namespaces whose live chunks
    hold one (`COPY_NAMESPACES`, which leaves out a derived shadow)."""

    def __init__(
        self,
        held: dict[str, list[tuple[str, str]]],
        ready: list[tuple[str, str, str]],
        *,
        tables: tuple[str, ...] = ("chunks", "chunk_vector_state"),
    ) -> None:
        self.held = held
        self.ready = ready
        self.tables = tables
        self.models_asked: list[str] = []
        self.sent: list[str] = []

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> Any:
        params = parameters or {}
        self.sent.append(sql)
        if "FROM system.tables" in sql:
            rows: list[tuple[Any, ...]] = [(t,) for t in self.tables if t in params["names"]]
        elif "JSONExtractString(detail, 'model')" in sql:
            rows = list(self.ready)
        elif sql == prechecks._CHUNK_MODELS:
            rows = [(model,) for model in sorted(self.held)]
        else:
            assert sql == f"SELECT org, namespace FROM ({COPY_NAMESPACES})", sql
            self.models_asked.append(params["model"])
            rows = list(self.held.get(params["model"], []))
        return SimpleNamespace(result_rows=rows)


@pytest.fixture(autouse=True)
def _model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "embedding_model", "m-2")


def test_the_precheck_is_the_migration_that_drops_the_vectors() -> None:
    [path] = MIGRATIONS_DIR.glob(f"{VECTORS_IN_COPY_MIGRATION:03d}_*.sql")
    name = path.name.split("_", 1)[1]
    assert prechecks.PRECHECKS[name] is prechecks.copy_backfill_complete


def test_a_mirror_with_no_ready_copy_refuses_the_run() -> None:
    """An access mirror keeps its chunks' vectors, and every read of them is its copy's
    from this migration on: one with no `ready` copy refuses, named in the refusal."""
    ch = _CH({"m-2": [("acme", "docs"), ("acme", MIRROR)]}, [("acme", "docs", "m-2")])
    with pytest.raises(RuntimeError, match="the copies of 1 of 2 namespaces") as refused:
        prechecks.copy_backfill_complete(ch)  # type: ignore[arg-type]
    assert MIRROR in str(refused.value) and "'docs'" not in str(refused.value)


def test_every_ready_copy_passes() -> None:
    held = {"m-2": [("acme", "docs"), ("acme", MIRROR)]}
    ready = [("acme", "docs", "m-2"), ("acme", MIRROR, "m-2")]
    ch = _CH(held, ready)
    prechecks.copy_backfill_complete(ch)  # type: ignore[arg-type]
    assert ch.models_asked == ["m-2"]


def test_the_models_are_the_ready_rows_and_the_environments() -> None:
    """A model no `ready` row names and the environment does not serve is not asked
    about: its chunks are the leftover of an earlier model."""
    held = {"m-1": [("acme", "old")], "m-2": [("acme", "docs")], "m-3": [("acme", "new")]}
    ch = _CH(held, [("acme", "docs", "m-2"), ("acme", "gone", "m-3")])
    with pytest.raises(RuntimeError, match="the copies of 1 of 2 namespaces"):
        prechecks.copy_backfill_complete(ch)  # type: ignore[arg-type]
    assert ch.models_asked == ["m-2", "m-3"]


def test_with_no_ready_copy_every_model_of_the_chunks_is_asked_about() -> None:
    ch = _CH({"m-1": [("acme", "docs")]}, [])
    with pytest.raises(RuntimeError, match="the copies of 1 of 1 namespaces"):
        prechecks.copy_backfill_complete(ch)  # type: ignore[arg-type]
    assert ch.models_asked == ["m-1"]


def test_a_dry_run_against_a_new_server_passes() -> None:
    ch = _CH({"m-2": [("acme", "docs")]}, [], tables=("chunks",))
    prechecks.copy_backfill_complete(ch)  # type: ignore[arg-type]
    assert ch.models_asked == []


class _Conn:
    """A dedicated Postgres connection: the rows its read returns, or the error it
    raises, and the thread and loop each read ran on."""

    def __init__(self, rows: list[dict[str, str]], error: Exception | None = None) -> None:
        self.rows = rows
        self.error = error
        self.reads: list[tuple[str, tuple[Any, ...], int, asyncio.AbstractEventLoop]] = []
        self.closed = 0

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, str]]:
        self.reads.append((sql, args, threading.get_ident(), asyncio.get_running_loop()))
        if self.error is not None:
            raise self.error
        return self.rows


@pytest.fixture
def conn(monkeypatch: pytest.MonkeyPatch) -> _Conn:
    held = _Conn([])

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_Conn]:
        try:
            yield held
        finally:
            held.closed += 1

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    return held


async def test_under_the_postgres_authority_the_ready_copies_are_postgres_rows(
    conn: _Conn,
) -> None:
    """Called while this thread's event loop runs, as boot calls the runner: the read runs
    on a loop and a thread of its own, on a connection it closes, and ClickHouse's state
    table is not read."""
    conn.rows = [
        {"org": "acme", "namespace": "docs", "model": "m-2"},
        {"org": "acme", "namespace": MIRROR, "model": "m-2"},
    ]
    ch = _CH({"m-2": [("acme", "docs"), ("acme", MIRROR)]}, [])
    prechecks.copy_backfill_complete(ch)  # type: ignore[arg-type]
    [(sql, args, thread, loop)] = conn.reads
    assert sql == pg_state.MODELS_HOLDING and args == ("copy/documents", "ready")
    assert thread != threading.get_ident() and loop is not asyncio.get_running_loop()
    assert conn.closed == 1
    assert not any("JSONExtractString(detail, 'model')" in s for s in ch.sent)
    assert ch.models_asked == ["m-2"]


async def test_a_namespace_postgres_holds_no_ready_copy_of_refuses(conn: _Conn) -> None:
    conn.rows = [{"org": "acme", "namespace": "docs", "model": "m-1"}]
    ch = _CH({"m-1": [("acme", "other")], "m-2": [("acme", "docs")]}, [])
    with pytest.raises(RuntimeError, match="the copies of 2 of 2 namespaces"):
        prechecks.copy_backfill_complete(ch)  # type: ignore[arg-type]


async def test_a_failed_postgres_read_refuses_the_run_and_closes_its_connection(
    conn: _Conn,
) -> None:
    conn.error = OSError("connection refused")
    ch = _CH({"m-2": [("acme", "docs")]}, [])
    with pytest.raises(OSError, match="connection refused"):
        prechecks.copy_backfill_complete(ch)  # type: ignore[arg-type]
    assert conn.closed == 1 and ch.models_asked == []
