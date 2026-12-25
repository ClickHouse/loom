"""An audit row written inside a request carries the request's id without its caller
passing one, and a row written outside a request carries none."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.core.background import create_deferred_task, detached_task
from server.core.logging_config import request_id_var
from server.observability import audit

# Read at import: while a unit test runs, a fixture of every test holds a stand-in
# that writes nothing under this name.
from server.live.app.broker import _emit as _broker_emit  # isort: skip


class _CH:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_kw: Any) -> None:
        assert table == "loom.audit_log"
        self.rows.extend(rows)


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> _CH:
    client = _CH()
    monkeypatch.setattr(audit, "get_client", lambda: client)
    return client


@pytest.fixture
def bound() -> Iterator[str]:
    """A request id bound as a transport binds one, for the length of the case."""
    token = request_id_var.set("rid-1")
    try:
        yield "rid-1"
    finally:
        request_id_var.reset(token)


def _row(**kw: Any) -> dict[str, Any]:
    return audit.audit_row("memory.set", "o", "n", "a", {"memory_key": "k"}, **kw)


def test_a_row_built_in_a_request_carries_its_id_under_the_hash(bound: str) -> None:
    """Fails when the builder leaves the id empty, or reads it after it hashed the row."""
    row = _row()
    assert row["request_id"] == bound
    assert audit.row_matches_hash(row)
    assert not audit.row_matches_hash(row | {"request_id": ""})


def test_an_id_the_caller_passes_is_kept_as_it_is(bound: str) -> None:
    """Fails when the request's id replaces a caller's own, or its explicit empty one."""
    named = _row(request_id="intent-1")
    assert named["request_id"] == "intent-1" and audit.row_matches_hash(named)
    empty = _row(request_id="")
    assert empty["request_id"] == "" and audit.row_matches_hash(empty)


def test_a_row_built_outside_a_request_carries_no_id() -> None:
    assert request_id_var.get() is None
    row = _row()
    assert row["request_id"] == "" and audit.row_matches_hash(row)


async def _emit_each(request_id: str | None = None) -> None:
    """One call of every function that writes audit rows, with the id each defaults to
    unless `request_id` names one."""
    kw: dict[str, Any] = {} if request_id is None else {"request_id": request_id}
    at: dict[str, Any] = {"org": "o", "namespace": "n", "actor": "a"}
    await audit.emit("e.emit", **at, subject={}, **kw)
    await audit.emit_strict("e.strict", **at, subject={}, **kw)
    await audit.emit_strict_each("e.each", org="o", namespaces=["n", "m"], actor="a", **kw)
    await audit.emit_unawaited("e.unawaited", **at, subject={}, **kw)
    await audit.emit_many("e.many", **at, subjects=[{"i": 1}, {"i": 2}], **kw)
    await audit.drain()


@pytest.mark.asyncio
async def test_every_emit_function_writes_the_requests_id(ch: _CH, bound: str) -> None:
    """Fails when a function that writes audit rows passes its own empty default to the
    builder, which then keeps it."""
    await _emit_each()
    assert len(ch.rows) == 7
    assert {r["event_type"] for r in ch.rows} == {
        "e.emit",
        "e.strict",
        "e.each",
        "e.unawaited",
        "e.many",
    }
    assert [r["request_id"] for r in ch.rows] == [bound] * 7
    assert all(audit.row_matches_hash(r) for r in ch.rows)


@pytest.mark.asyncio
async def test_every_emit_function_keeps_an_id_passed_to_it(ch: _CH, bound: str) -> None:
    await _emit_each("")
    await _emit_each("run-9")
    assert [r["request_id"] for r in ch.rows] == [""] * 7 + ["run-9"] * 7


@pytest.mark.asyncio
async def test_every_emit_function_writes_no_id_outside_a_request(ch: _CH) -> None:
    await _emit_each()
    assert [r["request_id"] for r in ch.rows] == [""] * 7


@pytest.mark.asyncio
async def test_a_follow_up_of_a_request_keeps_its_id_and_a_process_task_has_none(
    ch: _CH, bound: str
) -> None:
    """A receipt written after the response is a row of the request that caused it; a
    loop that belongs to the process, which a request may have started, names none."""

    async def write(event: str) -> None:
        await audit.emit(event, org="o", namespace="n", actor="a", subject={})

    await create_deferred_task(write("e.follow_up"))
    await detached_task(write("e.process"), name="audit request id case")
    ids = {r["event_type"]: r["request_id"] for r in ch.rows}
    assert ids == {"e.follow_up": bound, "e.process": ""}


@pytest.mark.asyncio
async def test_the_live_brokers_row_carries_the_request_that_wrote_it(ch: _CH, bound: str) -> None:
    """The broker's wrapper has a default of its own: fails when it passes an empty id on."""
    await _broker_emit("live.breaker", "o", "n", "system", [{"source": "s"}])
    await _broker_emit("live.query", "o", "n", "a", [{"source": "s"}], "req-2")
    assert [r["request_id"] for r in ch.rows] == [bound, "req-2"]
