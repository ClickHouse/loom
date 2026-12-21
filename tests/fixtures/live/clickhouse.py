"""A stored ClickHouse registration and a client whose answer bodies a test scripts, for the
ClickHouse runner's tests: each statement's body comes in the chunks given, and an error in
them is raised where it stands."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from server.core.datetimes import naive_utc_now_ms
from server.live.domain.model import Operation, Param, Registration, SourceRow
from tests.fixtures.live.registrations import registration

OBJECTS_JSON = (
    '[{"object":"db.events","columns":[{"name":"day","type":"Date"},'
    '{"name":"service","type":"String"}]}]'
)


def clickhouse_registration(name: str = "events", **kw: Any) -> Registration:
    return registration(name, engine="clickhouse", **kw)


def source_row(reg: Registration, **kw: Any) -> SourceRow:
    """The stored row `reg` was resolved from: the same id and generation."""
    now = naive_utc_now_ms()
    columns = {f: "" for f in SourceRow.__dataclass_fields__} | {
        "org": reg.org,
        "namespace": reg.namespace,
        "source_name": reg.source_name,
        "source_id": reg.source_id,
        "generation": reg.generation,
        "version": 1,
        "deleted": 0,
        "engine": "clickhouse",
        "credential_mode": "service",
        "host": "ch.example.com",
        "port": 8443,
        "secure": 1,
        "database": "db",
        "login": "loom_reader",
        "credential_enc": "sealed",
        "replica_hosts": [],
        "objects": ["db.events"],
        "objects_json": OBJECTS_JSON,
        "attested_objects": [],
        "value_columns": [],
        "ad_hoc_sql": 0,
        "cluster_reads": 0,
        "limits_json": json.dumps({"max_execution_s": reg.limits.max_execution_s}),
        "active_spec": reg.active_spec,
        "check_state": "ready",
        "server_version": "25.8.1.1",
        "checked_at": now,
        "check_ok_at": now,
        "created_at": now,
        "updated_at": now,
    }
    return SourceRow.of(columns | kw)


def ch_operation(
    op_id: str = "daily",
    *,
    columns: Sequence[tuple[str, str]] = (("day", "Date"), ("n", "UInt64")),
    params: Sequence[Param] = (Param("service", "string", required=True),),
    audience: tuple[str, ...] = (),
) -> Operation:
    return Operation(
        id=op_id,
        kind="query",
        title="Daily counts",
        description="Rows per day.",
        audience=audience,
        body={"sql": "SELECT day, count() AS n FROM db.events WHERE service = {service:String}"},
        params=tuple(params),
        columns=tuple(columns),
        golden_params={"service": "api"},
    )


class Body:
    """One statement's answer body: its chunks in order, an error among them raised where
    it stands. Closing it is recorded."""

    def __init__(self, chunks: Sequence[bytes | BaseException]) -> None:
        self._chunks = list(chunks)
        self.closed = False

    async def __aenter__(self) -> Body:
        return self

    async def __aexit__(self, *_: Any) -> None:
        self.closed = True

    def __aiter__(self) -> Body:
        return self

    async def __anext__(self) -> bytes:
        if not self._chunks:
            raise StopAsyncIteration
        chunk = self._chunks.pop(0)
        if isinstance(chunk, BaseException):
            raise chunk
        return chunk


class ScriptedClient:
    """A client whose statements answer the scripted bodies in order, the last one
    repeating: a body in one chunk, or its chunks. A body that is an error is raised by
    the call itself, as an HTTP error status is."""

    def __init__(self, *bodies: bytes | Sequence[bytes | BaseException] | BaseException) -> None:
        self.bodies = list(bodies)
        self.calls: list[dict[str, Any]] = []
        self.opened: list[Body] = []
        self.closed = False

    async def raw_stream(self, sql: str, **kwargs: Any) -> Body:
        self.calls.append({"sql": sql, **kwargs})
        script = self.bodies.pop(0) if len(self.bodies) > 1 else self.bodies[0]
        if isinstance(script, BaseException):
            raise script
        body = Body([script] if isinstance(script, bytes) else script)
        self.opened.append(body)
        return body

    async def close(self) -> None:
        self.closed = True


def compact(header: Sequence[tuple[str, str]], *rows: Sequence[Any]) -> bytes:
    """A `JSONCompactEachRowWithNamesAndTypes` body."""
    lines = [json.dumps([n for n, _ in header]), json.dumps([t for _, t in header])]
    lines += [json.dumps(list(r)) for r in rows]
    return ("\n".join(lines) + "\n").encode()
