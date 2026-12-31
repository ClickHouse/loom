"""loom.write_trace: a request that reached its durable write records one row with its span
walls, its acceptance and its statements; a step it ran after its answer records its run,
its lag, its own spans and statements and whether it failed, none of which reach the
request's row, nor does its own write move the request's acceptance; a request that wrote
nothing durable, a worker pass, a detached task, or a deployment with the trace off, records
none."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Iterator
from types import SimpleNamespace

import pytest

from server.core import diagnostics, request_work, write_deadline
from server.core.ch import current_query_tag, quota_key_var, set_query_tag, set_quota_key
from server.core.errors import SchemaPendingError
from server.core.log_every import LogEvery
from server.core.logging_config import request_id_var
from server.memory.app import after_write
from server.observability import write_trace
from server.observability.otel import traced
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.clock_fake import ManualClock

pytestmark = pytest.mark.asyncio

_COLUMNS = {
    "ts",
    "org",
    "namespace",
    "operation",
    "request_id",
    "step",
    "latency_ms",
    "accepted_ms",
    "lag_ms",
    "span_ms",
    "ch_statements",
    "provider_ms",
    "failed",
}


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    fake = RecordingCH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: fake)
    return fake


@pytest.fixture
def request_bag() -> Iterator[request_work.RequestWork]:
    """A bag bound as the transports bind one, with the request's clock started."""
    with request_work.http_owner({}):
        token = request_id_var.set("req-1")
        try:
            yield request_work.begin()
        finally:
            request_id_var.reset(token)


def _rows(ch: RecordingCH) -> list[dict]:
    inserts = [s for s in ch.calls if s.kind == "insert"]
    assert all(s.table == "loom.write_trace" for s in inserts)
    return [row for s in inserts for row in s.rows]


async def _trace_tasks_ran() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _answer(operation: str = "memory.set", *, latency_ms: int = 5, success: bool = True) -> None:
    write_trace.record_answer(
        operation=operation,
        org="o",
        namespace="ns",
        request_id="req-1",
        latency_ms=latency_ms,
        success=success,
    )


def _statement() -> None:
    """One ClickHouse statement's summary, as the client folds it into the bound work."""
    request_work.note_ch_summary({"read_rows": "1", "read_bytes": "8", "elapsed_ns": "1000"})


async def test_a_write_records_its_spans_and_its_acceptance(
    ch: RecordingCH, request_bag: request_work.RequestWork
) -> None:
    with traced("memory.write.insert"):
        await asyncio.sleep(0.02)
    request_work.note_accepted()
    with traced("memory.write.insert"):
        pass
    after_insert = time.perf_counter()
    with traced("memory.set.post_insert"):
        await asyncio.sleep(0.01)
    request_bag.ch_statements = 7
    _answer(latency_ms=55)
    await _trace_tasks_ran()

    [row] = _rows(ch)
    assert set(row) == _COLUMNS
    assert (row["step"], row["lag_ms"]) == ("", 0)
    assert (row["org"], row["namespace"], row["operation"], row["request_id"]) == (
        "o",
        "ns",
        "memory.set",
        "req-1",
    )
    assert row["latency_ms"] == 55
    assert set(row["span_ms"]) == {"memory.write.insert", "memory.set.post_insert"}
    assert row["span_ms"]["memory.write.insert"] >= 20
    assert row["span_ms"]["memory.set.post_insert"] >= 10
    # Accepted once the insert returned, before the later span ran.
    began = request_work.request_began()
    assert 20 <= row["accepted_ms"] <= round((after_insert - began) * 1000)
    assert row["ch_statements"] == 7
    assert row["provider_ms"] == 0
    assert row["failed"] is False


async def test_a_failed_request_that_was_accepted_says_so(
    ch: RecordingCH, request_bag: request_work.RequestWork
) -> None:
    request_work.note_accepted()
    _answer(success=False)
    await _trace_tasks_ran()
    [row] = _rows(ch)
    assert row["failed"] is True


async def test_a_step_after_the_answer_records_its_run_and_lag(
    ch: RecordingCH, request_bag: request_work.RequestWork
) -> None:
    request_work.note_accepted()
    answered = asyncio.Event()

    async def graph() -> str:
        await answered.wait()
        await asyncio.sleep(0.02)
        return "done"

    # The step row takes its request row's id and operation, not the context's.
    request_id_var.set("req-from-context")
    task = after_write.schedule(graph(), name="loom-set-graph", scope=("o", "ns"))
    assert task is not None
    _answer()
    answered.set()
    assert await task == "done"
    await _trace_tasks_ran()

    [row] = [r for r in _rows(ch) if r["step"]]
    assert set(row) == _COLUMNS
    assert row["accepted_ms"] == 0
    assert (row["org"], row["namespace"], row["operation"], row["request_id"]) == (
        "o",
        "ns",
        "memory.set",
        "req-1",
    )
    assert row["step"] == "loom-set-graph"
    assert row["latency_ms"] >= 20
    assert row["lag_ms"] >= row["latency_ms"]
    assert row["failed"] is False


@pytest.mark.parametrize("ends_first", [True, False])
async def test_a_step_is_filed_with_its_requests_row(
    ch: RecordingCH, request_bag: request_work.RequestWork, ends_first: bool
) -> None:
    """Whatever scope the task names for `settle`, and whether it ends before or after the
    request's row, its row is filed in the (org, namespace) of the request's own."""
    request_work.note_accepted()
    answered = asyncio.Event()

    async def mirror() -> None:
        if not ends_first:
            await answered.wait()

    task = after_write.schedule(mirror(), name="memory.verify.mirror", scope=("o", "other"))
    assert task is not None
    if ends_first:
        await task
        await _trace_tasks_ran()
        assert _rows(ch) == []  # held for the request's row
    _answer()
    answered.set()
    await task
    await _trace_tasks_ran()

    # A step that ended first goes in with the request's row, in one insert.
    inserts = [s for s in ch.calls if s.kind == "insert"]
    assert len(inserts) == (1 if ends_first else 2)
    rows = _rows(ch)
    assert sorted(r["step"] for r in rows) == ["", "memory.verify.mirror"]
    assert {(r["org"], r["namespace"]) for r in rows} == {("o", "ns")}
    assert all(set(r) == _COLUMNS for r in rows)


async def test_each_entry_of_an_mcp_batch_files_its_own_step(ch: RecordingCH) -> None:
    """A batch runs its entries in one task, each with a bag of its own (`begin_call`): the
    first entry's step, ending while the second runs, is filed with the first."""
    answered = asyncio.Event()

    async def graph() -> None:
        await answered.wait()

    with request_work.http_owner({}):
        request_work.begin()
        token = request_id_var.set("req-1")
        request_work.note_accepted()
        task = after_write.schedule(graph(), name="loom-set-entities")
        write_trace.record_answer(
            operation="memory.set",
            org="o",
            namespace="first",
            request_id="req-1",
            latency_ms=5,
            success=True,
        )
        request_work.restart_request_clock()
        request_work.begin()
        request_id_var.set("req-2")
        request_work.note_accepted()
        write_trace.record_answer(
            operation="memory.set",
            org="o",
            namespace="second",
            request_id="req-2",
            latency_ms=6,
            success=True,
        )
        answered.set()
        assert task is not None
        await task
        request_id_var.reset(token)
    await _trace_tasks_ran()

    rows = {(r["request_id"], r["step"]): r for r in _rows(ch)}
    assert set(rows) == {("req-1", ""), ("req-2", ""), ("req-1", "loom-set-entities")}
    assert rows[("req-1", "loom-set-entities")]["namespace"] == "first"
    assert rows[("req-2", "")]["namespace"] == "second"


async def test_each_entry_of_an_mcp_batch_is_accepted_on_its_own_clock(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch restarts the request clock for each entry (`restart_request_clock`): an
    entry's `accepted_ms` runs from its own start, not the batch's."""
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(request_work.time, "perf_counter", clock)
    with request_work.http_owner({}):
        token = request_id_var.set("req-1")
        for request_id, accepted_s in (("req-1", 0.004), ("req-2", 0.007)):
            request_id_var.set(request_id)
            request_work.restart_request_clock()
            request_work.begin()
            clock.advance(accepted_s)
            request_work.note_accepted()
            write_trace.record_answer(
                operation="memory.set",
                org="o",
                namespace="ns",
                request_id=request_id,
                latency_ms=9,
                success=True,
            )
            clock.advance(0.05)
        request_id_var.reset(token)
    await _trace_tasks_ran()

    accepted = {r["request_id"]: r["accepted_ms"] for r in _rows(ch)}
    assert accepted == {"req-1": 4, "req-2": 7}


async def test_an_acceptance_in_the_last_millisecond_reads_within_the_latency(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`accepted_ms` truncates as the ledger row's `latency_ms` does
    (`request_work.ms_since`): an acceptance at 10.6 ms of a request answered at 10.9 ms
    reads 10, never after the request's end."""
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(request_work.time, "perf_counter", clock)
    with request_work.http_owner({}):
        token = request_id_var.set("req-1")
        request_work.restart_request_clock()
        request_work.begin()
        clock.advance(0.0106)
        request_work.note_accepted()
        clock.advance(0.0003)
        _answer(latency_ms=request_work.ms_since(request_work.request_began()))
        request_id_var.reset(token)
    await _trace_tasks_ran()

    (row,) = _rows(ch)
    assert (row["accepted_ms"], row["latency_ms"]) == (10, 10)


async def test_a_private_request_records_nothing(ch: RecordingCH) -> None:
    """A request marked as a mirror's (`mark_mirrored`) emits its ledger row privately and
    records no trace row; work under `private_work` hides the bag, so it stamps nothing."""
    with request_work.http_owner({}):
        request_work.begin()
        assert request_work.mark_mirrored()
        request_work.note_accepted()
        _answer()
    with request_work.http_owner({}):
        request_work.begin()
        with diagnostics.private_work():
            request_work.note_accepted()
            _answer()
    await _trace_tasks_ran()
    assert _rows(ch) == []


async def test_a_steps_spans_and_statements_stay_out_of_the_request_row(
    ch: RecordingCH, request_bag: request_work.RequestWork
) -> None:
    """A step that ends before the request's ledger row keeps its spans and statements on
    its own row: the request row holds only what the request ran."""
    with traced("memory.write.insert"):
        _statement()
    request_work.note_accepted()

    async def graph() -> None:
        with traced("entities.write_edges"):
            _statement()
            _statement()

    task = after_write.schedule(graph(), name="loom-set-entities", scope=("o", "ns"))
    assert task is not None
    await task
    _answer()
    await _trace_tasks_ran()

    step, request = sorted(_rows(ch), key=lambda r: r["step"], reverse=True)
    assert set(request["span_ms"]) == {"memory.write.insert"}
    assert request["ch_statements"] == 1
    assert set(step["span_ms"]) == {"entities.write_edges"}
    assert step["ch_statements"] == 2


async def test_a_steps_provider_wait_is_the_steps_alone(
    ch: RecordingCH, request_bag: request_work.RequestWork
) -> None:
    """An embed a step runs after the answer waits on its provider on the step's row; the
    request row's provider wait is the request's own."""
    with request_work.provider_wait():
        await asyncio.sleep(0.01)
    request_work.note_accepted()
    waited = request_bag.provider_wait_ms

    async def embed() -> None:
        with request_work.provider_wait():
            await asyncio.sleep(0.03)

    task = after_write.schedule(embed(), name="loom-conversation-embed")
    assert task is not None
    await task
    _answer()
    await _trace_tasks_ran()

    step, request = sorted(_rows(ch), key=lambda r: r["step"], reverse=True)
    assert step["provider_ms"] >= 30
    assert waited >= 10
    assert request["provider_ms"] == round(waited)


async def test_a_row_emitted_inside_a_step_carries_the_steps_provider_wait(
    ch: RecordingCH, request_bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verdict row a step emits (`memory.ask.consistency`) reports the provider wait of
    the step, not the request's."""
    from server.observability import ledger

    events: list = []
    monkeypatch.setattr(ledger, "get_emitter", lambda: SimpleNamespace(emit=events.append))
    with request_work.provider_wait():
        await asyncio.sleep(0.01)
    identity = {"org": "o", "namespace": "ns", "agent": "a", "user_id": "-", "session_id": "-"}
    judged: list[float] = []

    async def judge() -> None:
        with request_work.provider_wait():
            await asyncio.sleep(0.02)
        step = request_work.running_step()
        assert step is not None
        judged.append(step.provider_wait_ms)
        ledger.emit_agent_event(
            op_name="memory.ask.consistency",
            identity=identity,
            request_id="req-1",
            latency_ms=1,
            success=True,
            error_code="",
            kind="verdict",
        )

    task = after_write.schedule(judge(), name="memory.ask.deferred_consistency")
    assert task is not None
    await task

    [event] = events
    assert event.args["out_provider_wait_ms"] == f"{judged[0]:.1f}"


async def test_a_steps_own_write_leaves_the_requests_acceptance_alone(
    ch: RecordingCH, request_bag: request_work.RequestWork
) -> None:
    """A step such as `memory.restates` writes memory versions of its own; the request row
    keeps the time the request's write returned."""
    request_work.note_accepted()
    accepted = request_bag.accepted_at

    async def restate() -> None:
        await asyncio.sleep(0.01)
        request_work.note_accepted()

    task = after_write.schedule(restate(), name="memory.restates")
    assert task is not None
    await task
    assert request_bag.accepted_at == accepted


async def test_a_trace_rows_insert_is_no_requests_or_steps_work(
    monkeypatch: pytest.MonkeyPatch, request_bag: request_work.RequestWork
) -> None:
    """The request row, and a step row sent from the step's own task once it ends after the
    answer, add nothing to the request's or the step's statements."""
    bound: list[object] = []

    class Seeing:
        async def insert(self, *args: object, **kwargs: object) -> None:
            bound.append(request_work.current())
            _statement()

    monkeypatch.setattr("server.core.ch.get_client", lambda: Seeing())
    request_work.note_accepted()
    answered = asyncio.Event()

    async def graph() -> None:
        await answered.wait()
        _statement()

    task = after_write.schedule(graph(), name="loom-set-entities", scope=("o", "ns"))
    assert task is not None
    _answer()
    answered.set()
    await task
    await _trace_tasks_ran()
    assert bound == [None, None]
    assert (request_bag.ch_statements, request_bag.step_statements) == (1, 1)


async def test_a_step_a_worker_pass_queued_records_none(ch: RecordingCH) -> None:
    """A pass binds a work bag that its writes stamp, but no request clock; the step's spans
    and provider waits are the pass's."""
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        request_work.note_accepted()

        async def graph() -> None:
            with traced("entities.write_edges"), request_work.provider_wait():
                await asyncio.sleep(0.01)

        task = after_write.schedule(graph(), name="loom-set-entities", scope=("o", "ns"))
        assert task is not None
        await task
    await _trace_tasks_ran()
    assert _rows(ch) == []
    assert set(bag.span_ms) == {"entities.write_edges"}
    assert bag.provider_wait_ms >= 10


async def test_a_step_cancelled_before_it_started_closes_its_coroutine(
    ch: RecordingCH, request_bag: request_work.RequestWork
) -> None:
    request_work.note_accepted()

    async def graph() -> None:
        return None

    inner = graph()
    task = after_write.schedule(inner, name="loom-set-entities", scope=("o", "ns"))
    assert task is not None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert inspect.getcoroutinestate(inner) == inspect.CORO_CLOSED
    _answer()
    await _trace_tasks_ran()
    [row] = _rows(ch)
    assert row["step"] == ""


async def test_a_step_cancelled_while_it_runs_records_no_row(
    ch: RecordingCH, request_bag: request_work.RequestWork
) -> None:
    """A step cut short mid-run, as the process stopping cuts it, ran only part of its work:
    it records no row, failed or not."""
    request_work.note_accepted()
    started = asyncio.Event()

    async def graph() -> None:
        started.set()
        await asyncio.Event().wait()

    task = after_write.schedule(graph(), name="loom-set-entities", scope=("o", "ns"))
    assert task is not None
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    _answer()
    await _trace_tasks_ran()
    [row] = _rows(ch)
    assert row["step"] == ""


async def test_a_failed_step_records_that_it_failed(
    ch: RecordingCH, request_bag: request_work.RequestWork
) -> None:
    request_work.note_accepted()

    async def graph() -> None:
        await asyncio.sleep(0.01)
        raise RuntimeError("edge insert refused")

    task = after_write.schedule(graph(), name="loom-set-entities", scope=("o", "ns"))
    assert task is not None
    with pytest.raises(RuntimeError):
        await task
    _answer()
    await _trace_tasks_ran()
    [row] = [r for r in _rows(ch) if r["step"]]
    assert (row["step"], row["failed"]) == ("loom-set-entities", True)
    assert row["latency_ms"] >= 10


async def test_a_detached_task_records_no_step(
    ch: RecordingCH, request_bag: request_work.RequestWork
) -> None:
    """A detached task carries none of the request's identity, so it is no step of it."""
    request_work.note_accepted()

    async def settle() -> None:
        return None

    task = after_write.schedule(settle(), name="loom-graph-settle", detached=True)
    assert task is not None
    await task
    _answer()
    await _trace_tasks_ran()
    [row] = _rows(ch)
    assert row["step"] == ""


async def test_the_ledger_row_of_a_write_brings_its_trace_row(
    ch: RecordingCH, request_bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both transports emit a call's ledger row through `ledger.emit_agent_event`, and the
    trace row takes that row's operation, scope, id and latency."""
    from server.observability import ledger

    events: list[object] = []
    monkeypatch.setattr(ledger, "get_emitter", lambda: SimpleNamespace(emit=events.append))
    request_work.note_accepted()
    ledger.emit_agent_event(
        op_name="memory.set",
        identity={
            "org": "o",
            "namespace": "team",
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
        },
        request_id="req-1",
        latency_ms=9,
        success=True,
        error_code="",
    )
    await _trace_tasks_ran()

    assert len(events) == 1
    [row] = _rows(ch)
    assert (row["org"], row["namespace"], row["operation"], row["request_id"]) == (
        "o",
        "team",
        "memory.set",
        "req-1",
    )
    assert (row["latency_ms"], row["failed"]) == (9, False)


async def test_only_the_requests_own_ledger_row_records_and_only_once(
    ch: RecordingCH, request_bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verdict row the request emits on the side (`memory.ask.consistency`) records no
    trace row and leaves the request's to its own ledger row; a second request row of the
    same request records nothing again."""
    from server.observability import ledger

    monkeypatch.setattr(ledger, "get_emitter", lambda: SimpleNamespace(emit=lambda _e: None))
    request_work.note_accepted()
    identity = {"org": "o", "namespace": "ns", "agent": "a", "user_id": "-", "session_id": "-"}
    sent = {"identity": identity, "request_id": "req-1", "success": True, "error_code": ""}
    ledger.emit_agent_event(op_name="memory.ask.consistency", latency_ms=1, kind="verdict", **sent)
    ledger.emit_agent_event(op_name="memory.set", latency_ms=7, **sent)
    ledger.emit_agent_event(op_name="memory.set", latency_ms=8, **sent)
    await _trace_tasks_ran()

    [row] = _rows(ch)
    assert (row["operation"], row["latency_ms"]) == ("memory.set", 7)


async def test_a_request_of_an_org_being_deleted_records_no_rows(
    ch: RecordingCH, request_bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its ledger row names no tenant (`events.for_this_cell`), so neither it nor its steps
    record a trace row."""
    from server.core import org_registry
    from server.observability import ledger

    monkeypatch.setattr(ledger, "get_emitter", lambda: SimpleNamespace(emit=lambda _e: None))
    monkeypatch.setattr(org_registry, "retired", lambda org: org == "o")
    request_work.note_accepted()
    answered = asyncio.Event()

    async def graph() -> None:
        await answered.wait()

    task = after_write.schedule(graph(), name="loom-set-entities")
    assert task is not None
    identity = {"org": "o", "namespace": "ns", "agent": "a", "user_id": "-", "session_id": "-"}
    ledger.emit_agent_event(
        op_name="memory.set",
        identity=identity,
        request_id="req-1",
        latency_ms=7,
        success=True,
        error_code="",
    )
    answered.set()
    await task
    await _trace_tasks_ran()
    assert _rows(ch) == []


async def test_the_first_durable_write_is_the_acceptance(
    ch: RecordingCH, request_bag: request_work.RequestWork
) -> None:
    """A write that then supersedes the peers its own row refines is accepted when its own
    row landed."""
    request_work.note_accepted()
    accepted = request_bag.accepted_at
    await asyncio.sleep(0.01)
    request_work.note_accepted()  # the peers' supersede
    assert request_bag.accepted_at == accepted


async def test_a_request_without_a_durable_write_records_nothing(
    ch: RecordingCH, request_bag: request_work.RequestWork
) -> None:
    with traced("memory.search.legs"):
        pass

    async def trace_log() -> None:
        return None

    task = after_write.schedule(trace_log(), name="memory.search.trace_log")
    assert task is not None
    await task
    _answer("memory.search")
    await _trace_tasks_ran()
    assert _rows(ch) == []


async def test_the_trace_off_records_nothing(
    ch: RecordingCH, request_bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "write_trace_enabled", False)
    request_work.note_accepted()

    async def graph() -> None:
        return None

    task = after_write.schedule(graph(), name="loom-set-graph", scope=("o", "ns"))
    assert task is not None
    await task
    _answer()
    await _trace_tasks_ran()
    assert _rows(ch) == []


async def test_a_trace_row_goes_in_under_a_tag_of_its_own_and_no_quota_key(
    monkeypatch: pytest.MonkeyPatch, request_bag: request_work.RequestWork
) -> None:
    """The insert is none of the write's statements, so it is not logged under its tag, and
    it shares one async-insert buffer with every caller's."""
    sent: list[tuple[str, str]] = []

    class Seeing:
        async def insert(self, *args: object, **kwargs: object) -> None:
            sent.append((current_query_tag(), quota_key_var.get()))

    monkeypatch.setattr("server.core.ch.get_client", lambda: Seeing())
    set_query_tag("memory.set")
    set_quota_key("o")
    request_work.note_accepted()
    before = set(asyncio.all_tasks())
    _answer()
    [task] = [t for t in asyncio.all_tasks() - before if t.get_name() == "loom-write-trace"]
    await task
    assert sent == [("write_trace.insert", "")]
    assert (current_query_tag(), quota_key_var.get()) == ("memory.set", "o")


async def test_a_trace_row_goes_in_under_its_requests_write_deadline(
    monkeypatch: pytest.MonkeyPatch, request_bag: request_work.RequestWork
) -> None:
    """A step row sent after the request's reuses its scope without asking whether the org
    is still served: the deadline keeps a deleted org's late row from landing after its
    purge."""
    left: list[float | None] = []

    class Seeing:
        async def insert(self, *args: object, **kwargs: object) -> None:
            left.append(write_deadline.left_s())

    monkeypatch.setattr("server.core.ch.get_client", lambda: Seeing())
    write_deadline.start()
    request_work.note_accepted()
    answered = asyncio.Event()

    async def graph() -> None:
        await answered.wait()

    task = after_write.schedule(graph(), name="loom-set-graph", scope=("o", "ns"))
    assert task is not None
    _answer()
    answered.set()
    await task
    await _trace_tasks_ran()
    assert len(left) == 2 and None not in left


@pytest.mark.parametrize(
    ("error", "logged"),
    [
        (RuntimeError("refused"), ["loom.write_trace rows not written (1 since the last line)"]),
        (SchemaPendingError(table="loom.write_trace"), []),
    ],
)
async def test_a_failed_insert_never_reaches_the_write(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    logged: list[str],
) -> None:
    """A failing insert is logged at warning, once a minute; a build ahead of its migration
    says nothing."""

    class Refusing:
        async def insert(self, *args: object, **kwargs: object) -> None:
            raise error

    monkeypatch.setattr("server.core.ch.get_client", lambda: Refusing())
    monkeypatch.setattr(write_trace, "_UNWRITTEN", LogEvery(60.0))
    caplog.set_level(logging.WARNING, logger=write_trace.log.name)
    for _ in range(2):
        with request_work.http_owner({}):
            request_work.begin()
            request_work.note_accepted()
            before = set(asyncio.all_tasks())
            _answer()
        [task] = [t for t in asyncio.all_tasks() - before if t.get_name() == "loom-write-trace"]
        await task
        assert task.exception() is None
    lines = [r.getMessage() for r in caplog.records if r.name == write_trace.log.name]
    assert [line.split(":")[0] for line in lines] == logged
