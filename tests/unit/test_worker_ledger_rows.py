"""Every supervised worker pass drains a cost accumulator into
one `agent_events` row (operation worker.<name>.pass, kind='worker'); idle passes
write no row (loom.worker_status records them). Work a worker can place books to its
tenant, session and run in a row of its own, which the pass row then leaves out."""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.observability import cost_accumulator as _cost
from server.observability import events as ev_mod
from server.workers import cost_event
from server.workers import supervisor as sup
from server.workers.cost_event import SpendPart
from server.workers.registry import WorkerSpec
from tests.unit.test_entity_extract_batched import _Model, _model, _row, _status, _value
from tests.unit.test_entity_extract_batched import wired as wired


class _Emitter:
    def __init__(self) -> None:
        self.events: list = []

    def emit(self, event) -> None:
        self.events.append(event)


@pytest.fixture
def emitter(monkeypatch: pytest.MonkeyPatch) -> _Emitter:
    em = _Emitter()
    monkeypatch.setattr(ev_mod, "get_emitter", lambda: em)
    return em


@pytest.fixture(autouse=True)
def _unbind_pass_work() -> None:
    """`_begin_pass_accounting` also binds the ClickHouse work bag for the
    pass's status row. These tests call it in the
    test's own context, not a worker task, so the bag would stay bound and
    give later tests' statements a `:seq` query-id suffix
    (test_ch_statement_digest). Unbind after each test."""
    from server.core import request_work

    yield
    request_work._current.set(None)


def test_spending_pass_writes_a_row_with_model_and_cost(emitter: _Emitter) -> None:
    acc = sup._begin_pass_accounting()
    _cost.report_llm("gpt-4.1-mini", 2000, 300)
    _cost.report_embed("text-embedding-3-large", 120)
    sup._emit_pass_row("entity_extractor", acc, started=time.monotonic() - 0.25, success=True)
    (ev,) = emitter.events
    assert ev.operation == "worker.entity_extractor.pass" and ev.kind == "worker"
    assert ev.success and ev.error_code == ""
    assert ev.model == "gpt-4.1-mini" and ev.llm_calls == 1
    assert ev.input_tokens == 2000 and ev.output_tokens == 300 and ev.embedding_tokens == 120
    assert ev.upstream_cost_usd > 0
    assert ev.args == {"worker": "entity_extractor", "spent": "true"}
    assert ev.latency_ms >= 200
    # the accumulator was drained: a second pass starts from zero
    assert acc.llm_calls == 0 and acc.cost_usd == 0.0


def test_a_pass_row_has_no_traffic_class_though_the_pass_runs_as_background(
    emitter: _Emitter,
) -> None:
    """The class a pass binds picks its ClickHouse settings; the ledger column holds a
    request's class, so a worker row reads '', as cost-and-usage.md says."""
    from server.observability.traffic_class import bind_background, reset_traffic_class

    acc = sup._begin_pass_accounting()
    _cost.report_llm("gpt-4.1-mini", 10, 1)
    token = bind_background("worker:probe")
    try:
        sup._emit_pass_row("probe", acc, started=time.monotonic(), success=True)
    finally:
        reset_traffic_class(token)
    (ev,) = emitter.events
    assert ev.traffic_class == ""


def test_idle_pass_is_silent(emitter: _Emitter) -> None:
    acc = sup._begin_pass_accounting()
    sup._emit_pass_row("namespace_gc", acc, started=time.monotonic(), success=True)
    assert emitter.events == []


def test_failed_pass_writes_a_row_even_when_idle(emitter: _Emitter) -> None:
    acc = sup._begin_pass_accounting()
    sup._emit_pass_row(
        "projection_repair",
        acc,
        started=time.monotonic(),
        success=False,
        error_code="TimeoutError",
    )
    (ev,) = emitter.events
    assert (
        not ev.success
        and ev.error_code == "TimeoutError"
        and ev.operation == "worker.projection_repair.pass"
    )


def test_rows_can_be_switched_off(emitter: _Emitter, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "worker_ledger_rows", False)
    acc = sup._begin_pass_accounting()
    _cost.report_llm("gpt-4.1-mini", 10, 10)
    sup._emit_pass_row("x", acc, started=time.monotonic(), success=True)
    assert emitter.events == []


def test_supervised_loop_accounts_the_pass_it_runs(emitter: _Emitter) -> None:
    """The accumulator bound before the pass is the one the pass reports
    into; the row carries the pass's spend and the supervisor stops after."""
    s = sup.WorkerSupervisor.__new__(sup.WorkerSupervisor)
    s._stopping = asyncio.Event()
    s._tasks = []
    s._workers = []

    async def _pass() -> None:
        _cost.report_llm("gpt-4.1-mini", 500, 50)
        s._stopping.set()

    async def _sleep(_: float) -> None:
        return None

    s._sleep_or_drain = _sleep  # type: ignore[method-assign]
    spec = WorkerSpec("probe_worker", 1.0, _pass)
    asyncio.run(s._supervise(spec))
    (ev,) = emitter.events
    assert (
        ev.operation == "worker.probe_worker.pass" and ev.llm_calls == 1 and ev.input_tokens == 500
    )


def test_failed_pass_carries_the_bounded_error(emitter: _Emitter) -> None:
    """A failed pass says why on its row."""
    acc = sup._begin_pass_accounting()
    try:
        raise OSError(24, "Too many open files", "/dev/null 'secret-path'")
    except OSError as exc:
        sup._emit_pass_row(
            "embedding_worker",
            acc,
            started=time.monotonic() - 0.1,
            success=False,
            error_code=type(exc).__name__,
            error=exc,
        )
    (ev,) = emitter.events
    assert ev.success is False and ev.error_code == "OSError"
    assert ev.args["error_class"] == "OSError"
    assert "Too many open files" in ev.args["error"]
    assert "secret-path" not in ev.args["error"]  # quoted spans are elided
    assert len(ev.args["error"]) <= 200


def test_the_pass_row_ticks_the_cost_counters_once(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.observability import metrics

    ticks: list[tuple[str, dict]] = []
    monkeypatch.setattr(metrics, "record_cost", lambda op, **kw: ticks.append((op, kw)))
    acc = sup._begin_pass_accounting()
    _cost.report_llm("gpt-4.1-mini", 1000, 100)
    sup._emit_pass_row("reflection_distill", acc, started=time.monotonic(), success=True)
    ((op, kw),) = ticks
    assert op == "worker.reflection_distill.pass" and "namespace" not in kw
    assert kw["llm_input_tokens"] == 1000 and kw["llm_output_tokens"] == 100
    assert kw["cost_usd"] == emitter.events[0].upstream_cost_usd > 0


def test_spend_a_worker_drained_itself_is_not_counted_again(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.observability import metrics
    from server.workers.cost_event import emit_worker_cost_event_for

    ticks: list[str] = []
    monkeypatch.setattr(metrics, "record_cost", lambda op, **kw: ticks.append(op))
    acc = sup._begin_pass_accounting()
    _cost.report_embed("text-embedding-3-large", 50)
    emit_worker_cost_event_for(
        org="o", namespace="n", operation="worker.titler", started=time.monotonic()
    )
    sup._emit_pass_row("titler", acc, started=time.monotonic(), success=True)
    assert [e.operation for e in emitter.events] == ["worker.titler"]
    assert ticks == ["worker.titler"]
    assert emitter.events[0].embedding_tokens == 50 and emitter.events[0].namespace == "n"


@pytest.mark.parametrize("pass_rows", [True, False])
def test_part_rows_and_the_pass_row_count_a_dollar_once(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch, pass_rows: bool
) -> None:
    """The pass row holds only what no part took. LOOM_WORKER_LEDGER_ROWS=off drops that
    row alone: a part's row is spend, not pass telemetry."""
    from server.settings import settings

    monkeypatch.setattr(settings, "worker_ledger_rows", pass_rows)
    acc = sup._begin_pass_accounting()
    _cost.report_llm("gpt-4.1-mini", 1000, 100)
    with _cost.isolated_op():
        _cost.report_embed("text-embedding-3-large", 10_000)
        cost_event.emit_split_cost_events(
            lambda: [
                SpendPart("o", "n", session_id="s1", input_tokens=1),
                SpendPart("o", "n", session_id="s2", input_tokens=3),
            ],
            whole=SpendPart("o", "n"),
            operation="worker.embedding",
            started=time.monotonic(),
        )
    sup._emit_pass_row("embedding_worker", acc, started=time.monotonic(), success=True)
    parts = [
        ("worker.embedding", "o", "s1", 2_500, 0),
        ("worker.embedding", "o", "s2", 7_500, 0),
    ]
    pass_row = [("worker.embedding_worker.pass", "-", "-", 0, 1000)] if pass_rows else []
    assert [
        (e.operation, e.org, e.session_id, e.embedding_tokens, e.input_tokens)
        for e in emitter.events
    ] == parts + pass_row
    bill = _cost.embed_cost_usd("text-embedding-3-large", 10_000)
    assert sum(e.upstream_cost_usd for e in emitter.events[:2]) == pytest.approx(bill)


def test_an_estimated_worker_row_says_so(emitter: _Emitter) -> None:
    """A provider that answers without a usage block bills what Loom counted."""
    for estimated in (True, False):
        with _cost.isolated_op():
            _cost.report_embed("text-embedding-3-large", 50, estimated=estimated)
            cost_event.emit_worker_cost_event_for(
                org="o", namespace="n", operation="worker.w", started=time.monotonic()
            )
    assert [e.args for e in emitter.events] == [{"out_cost_estimated": "true"}, {}]


def test_an_unnamed_run_is_stored_as_none(emitter: _Emitter) -> None:
    """A memory saved under no run holds `-`, which the ledger spells ''."""
    for run_id in ("-", "r1"):
        with _cost.isolated_op():
            _cost.report_embed("text-embedding-3-large", 50)
            cost_event.emit_worker_cost_event_for(
                org="o", namespace="n", operation="worker.w", started=0.0, run_id=run_id
            )
    assert [e.run_id for e in emitter.events] == ["", "r1"]


def test_distillation_books_to_its_session(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each session's distillation is a row of its own, one that fails after its call too,
    under the run its observations share: `b`'s name two, so its row names none."""
    from server.memory.workers import observe_extract

    runs = {"a": ["r1", "-", "r1"], "b": ["r1", "r2"]}

    async def sessions(cfg: Any, ch: Any, **_: Any) -> list[dict[str, Any]]:
        scope = {"org": "acme", "namespace": "ns", "agent": "bot", "user_id": "u"}
        return [{**scope, "session_id": s} for s in runs]

    async def observations(session: Any, cfg: Any, ch: Any) -> list[Any]:
        common = {"actor": "", "version": 1, "sensitivity": "", "value": "v"}
        return [SimpleNamespace(run_id=r, **common) for r in runs[session["session_id"]]]

    async def distill(session: Any, observations: Any) -> Any:
        _cost.report_llm("gpt-4.1-mini", 100 * len(observations), 10)
        if session["session_id"] == "b":
            raise RuntimeError("the model refused")
        return SimpleNamespace(written=1, observations=3, events=0, extra_failures=[])

    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr(observe_extract, "_backoff", {})
    monkeypatch.setattr(observe_extract, "find_ready_sessions", sessions)
    monkeypatch.setattr(observe_extract, "_load_session_observations", observations)
    monkeypatch.setattr(observe_extract, "_distill_session", distill)
    with _cost.isolated_op() as of_the_pass:
        asyncio.run(observe_extract.run_pass())
    assert {e.operation for e in emitter.events} == {"worker.observe_extract"}
    assert [
        (e.org, e.namespace, e.agent, e.user_id, e.session_id, e.run_id, e.input_tokens)
        for e in emitter.events
    ] == [
        ("acme", "ns", "bot", "u", "a", "r1", 300),
        ("acme", "ns", "bot", "u", "b", "", 200),
    ]
    assert of_the_pass.llm_calls == 0


class _Metered(_Model):
    async def complete(self, system: str, user: str, **kw: Any) -> Any:
        _cost.report_llm("gpt-4.1-mini", 500, 50)
        return await super().complete(system, user, **kw)


@pytest.fixture
def metered(monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]) -> _Model:
    """The entity extractor over `wired`'s rows, each of its calls billed 500 tokens."""
    from server.memory.workers import entity_extractor as ee

    monkeypatch.setattr(ee, "emit_split_cost_events", cost_event.emit_split_cost_events)
    return _model(monkeypatch, _Metered())


def test_entities_are_billed_by_run(
    emitter: _Emitter, metered: _Model, wired: dict[str, Any]
) -> None:
    """Memories saved over MCP share the session `-`, so one call can hold several runs'
    and agents': each gets the share of its own values."""
    from server.memory.workers import entity_extractor as ee

    wired["rows"] = [
        *(_row(i) | {"run_id": "r1"} for i in range(3)),
        _row(3) | {"run_id": "r2"},
        _row(4) | {"run_id": "-", "agent": "b"},
    ]
    asyncio.run(ee.run_pass())
    assert len(metered.calls) == 1
    assert [
        (e.org, e.namespace, e.agent, e.user_id, e.session_id, e.run_id, e.input_tokens)
        for e in emitter.events
    ] == [
        ("dev", "ns", "a", "u", "-", "r1", 300),
        ("dev", "ns", "a", "u", "-", "r2", 100),
        ("dev", "ns", "b", "u", "-", "", 100),
    ]
    assert {e.args["split"] for e in emitter.events} == {"estimated"}


def test_a_long_value_weighs_what_its_call_sent(
    emitter: _Emitter, metered: _Model, wired: dict[str, Any]
) -> None:
    """A call carries the first 2,000 characters of a value, so a longer one costs no more
    than one of exactly that length."""
    from server.memory.workers import entity_extractor as ee

    text = "Alice runs service-0 on the staging cluster. " * 1_000
    wired["rows"] = [
        _row(0) | {"run_id": "r1", "value": text},
        _row(1) | {"run_id": "r2", "value": text[:2_000]},
    ]
    asyncio.run(ee.run_pass())
    assert metered.calls == [[text[:2_000]] * 2]
    assert [(e.run_id, e.input_tokens) for e in emitter.events] == [("r1", 250), ("r2", 250)]


def test_a_value_sent_alone_is_billed_to_its_own_run(
    emitter: _Emitter, metered: _Model, wired: dict[str, Any]
) -> None:
    """The batched answer leaves out `r2`'s value, whose own call `r1` pays nothing of."""
    from server.memory.workers import entity_extractor as ee

    def without_the_second(reply: dict[str, Any]) -> str:
        del reply["2"]
        return json.dumps(reply)

    metered.answer = without_the_second
    wired["rows"] = [_row(i) | {"run_id": f"r{i + 1}"} for i in range(2)]
    asyncio.run(ee.run_pass())
    assert [len(c) for c in metered.calls] == [2, 1]
    assert [(e.run_id, e.input_tokens, e.args) for e in emitter.events] == [
        ("r1", 250, {"split": "estimated"}),
        ("r2", 250, {"split": "estimated"}),
        ("r2", 500, {}),
    ]


def test_a_run_whose_value_was_refused_pays_for_no_other(
    monkeypatch: pytest.MonkeyPatch, emitter: _Emitter, metered: _Model, wired: dict[str, Any]
) -> None:
    """The provider refuses `r2`'s value, in the batch and alone, and bills neither call."""
    from server.memory.workers import entity_extractor as ee

    answer = metered.complete

    async def filtered(system: str, user: str, **kw: Any) -> Any:
        if _value(1) in user:
            raise _status(400)
        return await answer(system, user, **kw)

    monkeypatch.setattr(metered, "complete", filtered)
    wired["rows"] = [_row(i) | {"run_id": f"r{i + 1}"} for i in range(2)]
    result = asyncio.run(ee.run_pass())
    assert len(result.extracted) == len(result.failures) == 1
    assert [(e.run_id, e.input_tokens) for e in emitter.events] == [("r1", 500)]


def test_a_pass_starts_with_no_degradation_note() -> None:
    """A worker task keeps its context from pass to pass: a note the last pass made must
    not hold the next one's rows back (backport gaps, review briefs)."""
    from server.observability import degradations

    degradations.partial("code_index", "lexical_leg_dropped", "x")
    sup._begin_pass_accounting()
    assert degradations.current() == []


_SOURCE = "5f0c1d2e-0000-4000-8000-0000000000a1"


class _Inserts:
    """A ClickHouse client that keeps each insert: (table, rows, settings and the rest),
    and raises `raises` from it, if given."""

    def __init__(self, raises: BaseException | None = None) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self.raises = raises

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        self.inserts.append((table, rows, kw))
        if self.raises is not None:
            raise self.raises


def _book_both(
    monkeypatch: pytest.MonkeyPatch,
    client: Any,
    counted: list[tuple[str, dict[str, Any]]] | None = None,
) -> tuple[list[Any], list[tuple[str, dict[str, Any]]]]:
    """One mining run's spend booked through the queue, and the same spend booked marked
    through `client`, inside one source turn: (the queued events, the cost counters'
    calls, also kept in `counted`)."""
    from server.core import source_context
    from server.observability import metrics

    queued = _Emitter()
    counted = [] if counted is None else counted
    monkeypatch.setattr(ev_mod, "get_emitter", lambda: queued)
    monkeypatch.setattr(ev_mod, "get_client", lambda: client)
    monkeypatch.setattr(metrics, "record_cost", lambda op, **kw: counted.append((op, kw)))

    async def run() -> None:
        with source_context.for_source(_SOURCE, operation="worker.decision_mining"):
            for marked in (False, True):
                _cost.begin_op()
                _cost.report_llm("gpt-4.1-mini", 2000, 300)
                started = time.monotonic()
                op = "worker.decision_mining"
                if marked:
                    await cost_event.write_marked_cost_event_for(
                        org="acme", namespace="team-a", operation=op, started=started
                    )
                else:
                    cost_event.emit_worker_cost_event_for(
                        org="acme", namespace="team-a", operation=op, started=started
                    )

    asyncio.run(run())
    return queued.events, counted


def test_a_marked_cost_row_is_the_queued_row_committed_marked_to_the_private_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a marked mining row goes through the queue, lands in the ordinary stream,
    differs from the row the queue would have written in any field but its mark, its clock
    and its latency, or leaves the cost counters out."""
    client = _Inserts()
    (queued,), counted = _book_both(monkeypatch, client)
    ((table, (row,), kw),) = client.inserts
    assert table == "loom.agent_events_private"
    assert kw["required_columns"] == frozenset({"mirror_marked"})
    plain = ev_mod.for_this_cell(queued).to_row()
    assert (plain["mirror_marked"], row["mirror_marked"]) == (0, 1)
    changes = ("ts", "latency_ms", "mirror_marked")
    assert {k: v for k, v in row.items() if k not in changes} == {
        k: v for k, v in plain.items() if k not in changes
    }
    assert row["args"] == {"source_id": _SOURCE} and row["kind"] == "worker"
    assert row["model"] == "gpt-4.1-mini" and row["upstream_cost_usd"] > 0
    assert [op for op, _ in counted] == ["worker.decision_mining"] * 2
    assert counted[0][1] == counted[1][1]


def test_a_marked_cost_row_the_store_refuses_fails_quiet_and_still_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Inserts(RuntimeError("insert refused"))
    _queued, counted = _book_both(monkeypatch, client)
    assert len(client.inserts) == 1 and len(counted) == 2


def test_a_cancel_during_the_marked_insert_still_counts_the_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run cancelled while its marked row's insert is in flight leaves its
    spend off the cost counters, or when the cancel does not reach the run."""
    client = _Inserts(asyncio.CancelledError())
    counted: list[tuple[str, dict[str, Any]]] = []
    with pytest.raises(asyncio.CancelledError):
        _book_both(monkeypatch, client, counted)
    assert len(client.inserts) == 1
    assert [op for op, _ in counted] == ["worker.decision_mining"] * 2
    assert counted[0][1] == counted[1][1]


@pytest.mark.skipif(shutil.which("clickhouse") is None, reason="clickhouse binary not installed")
def test_a_marked_cost_row_reads_back_from_the_private_stream_as_the_queued_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the marked row the writer commits does not land in clickhouse-local's
    `agent_events_private`, or reads back other than the queued row of the same spend in
    any column but its mark, its clock, its latency and its ingest time; the ordinary
    table refuses it."""
    from tests.fixtures.ledger_rows import insert_sql
    from tests.unit.clickhouse_local import KeptCH, ddl

    class Typed(KeptCH):
        """`KeptCH` whose insert reads each value as its column's type, as the driver
        sends it."""

        async def insert(self, table: str, rows: list[dict[str, Any]], *_a: Any, **_k: Any) -> None:
            await self.execute(insert_sql(table, rows))

    ch = Typed(tmp_path, ddl("agent_events"), ddl("agent_events_private"))
    (queued,), _counted = _book_both(monkeypatch, ch)
    plain = ev_mod.for_this_cell(queued).to_row()
    asyncio.run(ch.insert("loom.agent_events", [plain]))
    apart = "ts, latency_ms, mirror_marked, ingested_at"

    def read(table: str) -> list[dict[str, Any]]:
        return asyncio.run(ch.query_all(f"SELECT * EXCEPT ({apart}) FROM {table}"))

    assert read("loom.agent_events_private") == read("loom.agent_events")
    marked = asyncio.run(
        ch.query_all("SELECT mirror_marked, kind, args FROM loom.agent_events_private")
    )
    assert marked == [{"mirror_marked": 1, "kind": "worker", "args": {"source_id": _SOURCE}}]
    with pytest.raises(AssertionError, match="ordinary_events_only"):
        asyncio.run(ch.insert("loom.agent_events", [{**plain, "mirror_marked": 1}]))


@pytest.mark.parametrize(
    "fields",
    [{"mirror_marked": False}, {"kind": "request"}, {"namespace": "acl-" + "0" * 24}],
    ids=["unmarked", "request", "reserved_namespace"],
)
def test_the_marked_worker_writer_refuses_any_other_row(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    from datetime import UTC, datetime

    client = _Inserts()
    monkeypatch.setattr(ev_mod, "get_client", lambda: client)
    event = ev_mod.AgentEvent(
        **{
            "ts": datetime.now(UTC),
            "org": "acme",
            "namespace": "team-a",
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
            "operation": "worker.decision_mining",
            "request_id": "",
            "latency_ms": 0,
            "success": True,
            "kind": "worker",
            "mirror_marked": True,
            **fields,
        }
    )
    with pytest.raises(ValueError):
        asyncio.run(ev_mod.write_marked_worker_event(event))
    assert client.inserts == []
