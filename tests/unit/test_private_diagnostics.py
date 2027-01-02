"""Private work leaves ordinary diagnostic state unchanged, including with a parent span."""

from __future__ import annotations

import asyncio
import gc
import inspect
import logging
import warnings
from collections.abc import Callable, Coroutine
from contextlib import ExitStack, nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from server.core import ch, ch_request_cost, diagnostics, request_work
from server.observability import cost_accumulator, genai, metrics, otel
from server.observability.events import AgentEvent, EventEmitter
from tests.unit.not_public import NOT_PUBLIC, NotPublic, not_public, unfiltered_lines

MIRROR = "acl-" + "a" * 24


@pytest.fixture(autouse=True)
def isolated_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(request_work, "_current", ContextVar("test_work", default=None))
    monkeypatch.setattr(cost_accumulator, "_current", ContextVar("test_cost", default=None))


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> Any:
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(
        trace,
        "get_tracer",
        lambda name, *args, tracer_provider=None, **kwargs: provider.get_tracer(
            name, *args, **kwargs
        ),
    )
    yield provider.get_tracer("test"), exporter
    provider.shutdown()


def test_private_manual_spans_do_not_record_or_contaminate_an_existing_parent(spans: Any) -> None:
    tracer, exporter = spans
    with tracer.start_as_current_span("parent") as parent:
        try:
            with diagnostics.private_work():
                with otel.traced("private.query", private="secret"):
                    with genai.embedding_span(provider="fake", model="fake-ngram-1024") as emb:
                        emb.record_usage(billed_tokens=17, batch_size=3)
                        raise ValueError("private title")
        except ValueError:
            pass
        assert not parent.attributes
        assert not parent.events
    assert [s.name for s in exporter.get_finished_spans()] == ["parent"]


def test_private_database_summary_never_reaches_parent_or_shared_work_bag(spans: Any) -> None:
    tracer, exporter = spans
    bag = request_work.begin()
    result = SimpleNamespace(summary={"read_rows": 1000, "read_bytes": 9000, "elapsed_ns": 5000000})
    with tracer.start_as_current_span("parent") as parent:
        with diagnostics.private_work():
            assert ch_request_cost.note_result_summary(result) == {}
        assert not parent.attributes
    assert bag.ch_statements == bag.ch_read_bytes == 0
    ch_request_cost.note_result_summary(result)
    assert bag.ch_statements == 1 and bag.ch_read_bytes == 9000


def test_private_calls_do_not_publish_cost_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    counter = SimpleNamespace(add=lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(metrics, "_op_cost", counter)
    monkeypatch.setattr(metrics, "_op_tokens", counter)
    args = dict(cost_usd=1.0, embed_tokens=20, llm_input_tokens=30, llm_output_tokens=4)
    with diagnostics.private_work():
        metrics.record_cost("worker.source", **args)
    assert calls == []
    metrics.record_cost("worker.source", **args)
    assert len(calls) == 4


def test_private_search_shape_counters_record_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    counter = SimpleNamespace(add=lambda *args, **kwargs: calls.append((args, kwargs)))
    for name in ("_enumeration_shaped", "_search_session_truncated", "_search_session_hits"):
        monkeypatch.setattr(metrics, name, counter)
    with diagnostics.private_work():
        metrics.record_enumeration_shaped()
        metrics.record_session_truncated(source="conversation")
        metrics.record_session_hits({("conversation", "words"): 2})
    assert calls == []
    metrics.record_enumeration_shaped()
    assert len(calls) == 1


@pytest.mark.parametrize("namespace", ["team", MIRROR])
def test_private_events_never_enter_shared_queue_or_its_drop_statistics(namespace: str) -> None:
    emitter = EventEmitter(queue=asyncio.Queue(maxsize=1))
    event = AgentEvent(
        ts=datetime.now(UTC),
        org="org",
        namespace=namespace,
        agent="-",
        user_id="-",
        session_id="-",
        operation="worker.source",
        request_id="",
        latency_ms=1,
        success=True,
        kind="worker",
    )
    before = emitter.stats()
    with diagnostics.private_work():
        emitter.emit(event)
        emitter.emit(event)
    assert emitter.stats() == before
    if namespace == MIRROR:
        emitter.emit(event)
        assert emitter.stats() == before


def test_private_policy_prevents_request_scoped_embedding_cache_identity() -> None:
    token = genai._identity.set(None)
    try:
        genai.set_identity(org="org", namespace="team", operation="memory.set")
        assert genai.cache_org() == "org"
        with diagnostics.private_work():
            assert genai.cache_org() == ""
            assert genai.admitted_org() == "org"  # whom its model calls are for
        assert genai.cache_org() == "org"
    finally:
        genai._identity.reset(token)


async def test_nested_private_policy_restores_after_failure_and_cancellation() -> None:
    assert not diagnostics.codes_only()
    with pytest.raises(asyncio.CancelledError):
        with diagnostics.private_work():
            with diagnostics.private_work():
                assert diagnostics.codes_only()
            assert diagnostics.codes_only()
            raise asyncio.CancelledError
    assert not diagnostics.codes_only()


@pytest.mark.parametrize("http", [True, False])
async def test_reads_gathered_uncounted_are_started_inside_private_work(http: bool) -> None:
    """`ch.gather_uncounted` starts each read inside one `uncounted_in_request` block, so
    work a read does when it is called, before its first step, is private too, and the
    answers come back in order. Outside an HTTP request the reads run as written and
    count where the work is bound."""
    started: list[bool] = []

    def read(rows: int) -> Coroutine[Any, Any, int]:
        started.append(diagnostics.codes_only())
        request_work.note_ch_summary({"read_rows": rows, "read_bytes": rows, "elapsed_ns": 1})

        async def answer() -> int:
            return rows

        return answer()

    bag = request_work.RequestWork()
    with request_work.http_owner({}) if http else nullcontext(), request_work.bind(bag):
        assert await ch.gather_uncounted(lambda: read(3), lambda: read(4)) == [3, 4]
    assert started == [http, http]
    assert (bag.ch_statements, bag.ch_read_rows) == ((0, 0) if http else (2, 7))


async def test_reads_gathered_uncounted_close_when_their_caller_is_cancelled_first() -> None:
    """A caller cancelled after `ch.gather_uncounted` made its reads' tasks, before any of
    them took its first step, closes every read: none runs or counts, and none is left to
    warn that it was never awaited (a warning fails the test)."""
    ran: list[int] = []
    made: list[Coroutine[Any, Any, int]] = []

    async def answer(rows: int) -> int:
        ran.append(rows)
        request_work.note_ch_summary({"read_rows": rows, "read_bytes": rows, "elapsed_ns": 1})
        return rows

    def read(rows: int) -> Coroutine[Any, Any, int]:
        made.append(answer(rows))
        return made[-1]

    bag = request_work.RequestWork()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with request_work.http_owner({}), request_work.bind(bag):
            caller = asyncio.create_task(ch.gather_uncounted(lambda: read(3), lambda: read(4)))
            await asyncio.sleep(0)  # the caller's first step makes both tasks
            assert (len(made), ran) == (2, [])
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
        assert [inspect.getcoroutinestate(c) for c in made] == [inspect.CORO_CLOSED] * 2
        made.clear()
        gc.collect()
    assert [str(w.message) for w in caught] == []
    assert (ran, bag.ch_statements, bag.ch_read_rows) == ([], 0, 0)


@pytest.mark.parametrize("cancelled", [False, True])
async def test_private_spend_is_written_under_mirror_without_shared_accounting(
    cancelled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from server.observability import events
    from server.workers.cost_event import write_private_cost_event_for

    rows: list[dict[str, Any]] = []

    async def insert(table: str, batch: list[dict[str, Any]], **kwargs: Any) -> None:
        assert diagnostics.codes_only()
        assert table == "loom.agent_events_private"
        assert kwargs["required_columns"] == frozenset({"mirror_marked"})
        rows.extend(batch)

    monkeypatch.setattr(events, "get_client", lambda: SimpleNamespace(insert=insert))
    outer = cost_accumulator.begin_op()
    cost_accumulator.report_embed("fake-ngram-1024", 2)
    before = events.get_emitter().stats()
    try:
        with diagnostics.private_work(), cost_accumulator.isolated_op():
            try:
                cost_accumulator.report_embed("fake-ngram-1024", 17)
                if cancelled:
                    raise asyncio.CancelledError
            finally:
                await write_private_cost_event_for(
                    org="org",
                    namespace=MIRROR,
                    operation="worker.source",
                    started=time.monotonic(),
                    source_id="s-1",
                )
    except asyncio.CancelledError:
        assert cancelled
    assert cost_accumulator.current() is outer
    assert outer.embed_tokens == 2
    assert events.get_emitter().stats() == before
    assert len(rows) == 1
    assert {
        key: rows[0][key]
        for key in (
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "operation",
            "embedding_tokens",
            "args",
        )
    } == {
        "org": "org",
        "namespace": MIRROR,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "operation": "worker.source",
        "embedding_tokens": 17,
        # The source the spend books to, which a platform admin's catalogue card sums.
        "args": {"source_id": "s-1"},
    }
    assert not diagnostics.codes_only()


async def test_failed_private_billing_insert_never_enters_global_emitter(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import time

    from server.observability import events
    from server.workers.cost_event import write_private_cost_event_for

    async def insert(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("private source details")

    monkeypatch.setattr(events, "get_client", lambda: SimpleNamespace(insert=insert))
    outer = cost_accumulator.begin_op()
    before = events.get_emitter().stats()
    with diagnostics.private_work(), cost_accumulator.isolated_op():
        cost_accumulator.report_embed("fake-ngram-1024", 17)
        await write_private_cost_event_for(
            org="org", namespace=MIRROR, operation="worker.source", started=time.monotonic()
        )
    assert cost_accumulator.current() is outer
    assert outer.embed_tokens == 0
    assert events.get_emitter().stats() == before
    assert not caplog.records


def test_configured_console_handler_drops_private_descendant_records(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import logging

    from server.core import logging_config

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    monkeypatch.setattr(logging_config, "_configured", False)
    logging_config.configure_logging()
    logger = logging.getLogger("diagnostic-test.child")
    with diagnostics.private_work():
        logger.warning("private file content")
    logger.warning("ordinary record")
    captured = capsys.readouterr().out
    assert "private file content" not in captured
    assert "ordinary record" in captured


def test_private_work_that_logs_after_logs_its_own_records_once_it_ends(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a record logged inside `private_work(logs_after=True)` is dropped, logged
    before the block ends or twice, or when one logged in private work nested in it, or
    around it, reaches the console."""
    from server.core import logging_config

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    monkeypatch.setattr(logging_config, "_configured", False)
    logging_config.configure_logging()
    logger = logging.getLogger("diagnostic-test.child")
    with diagnostics.private_work(logs_after=True):
        logger.warning("audit item check failed")
        with diagnostics.private_work():
            logger.warning("private file content")
        assert "audit item check failed" not in capsys.readouterr().out
    with diagnostics.private_work(), diagnostics.private_work(logs_after=True):
        logger.warning("private around it")
    captured = capsys.readouterr().out
    assert captured.count("audit item check failed") == 1
    assert "private file content" not in captured
    assert "private around it" not in captured


def test_private_work_that_logs_apart_logs_its_own_records_from_no_request(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a record logged inside `private_work(logs_apart=True)` is dropped, logged
    before the block ends or twice, or carries the request id of the context around it,
    or when one logged in plain private work nested in it reaches the console. A record
    logged outside it carries the request id, so the formatter prints one."""
    from server.core import logging_config
    from server.core.logging_config import request_id_var

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    monkeypatch.setattr(logging_config, "_configured", False)
    logging_config.configure_logging()
    logger = logging.getLogger("diagnostic-test.child")
    token = request_id_var.set("req-1")
    try:
        with diagnostics.private_work(logs_apart=True):
            logger.warning("hidden row left")
            with diagnostics.private_work():
                logger.warning("private file content")
            assert "hidden row left" not in capsys.readouterr().out
        logger.warning("ordinary record")
    finally:
        request_id_var.reset(token)
    lines = capsys.readouterr().out.splitlines()
    held = [line for line in lines if "hidden row left" in line]
    assert len(held) == 1 and "req-1" not in held[0]
    assert not [line for line in lines if "private file content" in line]
    assert [line for line in lines if "ordinary record" in line and "req-1" in line]


@pytest.mark.parametrize("around", ["private work", "a marked request"])
def test_private_work_that_logs_apart_inside_withheld_diagnostics_logs_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], around: str
) -> None:
    """Fails when a record logged inside `private_work(logs_apart=True)` reaches the console
    where the diagnostics around the block withhold it: inside other private work, or in an
    HTTP request a mirror leg marked. The empty context it is logged from once the block
    ends would no longer drop it."""
    from server.core import logging_config

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    monkeypatch.setattr(logging_config, "_configured", False)
    logging_config.configure_logging()
    logger = logging.getLogger("diagnostic-test.child")

    def withheld() -> Any:
        if around == "private work":
            return diagnostics.private_work()
        return request_work.http_owner({})

    with withheld(), request_work.bind(request_work.RequestWork()):
        if around == "a marked request":
            assert request_work.mark_mirrored() and request_work.http_mirror_marked()
        with diagnostics.private_work(logs_apart=True):
            logger.warning("hidden row left")
    assert "hidden row left" not in capsys.readouterr().out


_WITHHELD = "a removal failed, and the rows stay"


def _enter_private(stack: ExitStack) -> None:
    stack.enter_context(diagnostics.private_work())


def _enter_apart(stack: ExitStack) -> None:
    stack.enter_context(diagnostics.private_work(logs_apart=True))


def _mark(_stack: ExitStack) -> None:
    assert request_work.mark_mirrored() and request_work.http_mirror_marked()


def _apart_ended(_stack: ExitStack) -> None:
    with diagnostics.private_work(logs_apart=True):
        pass


def _private_ended(_stack: ExitStack) -> None:
    with diagnostics.private_work():
        pass


# Each context a `log_apart` call is made in, inside an HTTP request: the steps, in order,
# that lead into it.
_AROUND: dict[str, tuple[Callable[[ExitStack], None], ...]] = {
    "an ordinary request": (),
    "private work": (_enter_private,),
    "a marked request": (_mark,),
    "work that logs apart": (_enter_apart,),
    "private work in work that logs apart": (_enter_apart, _enter_private),
    "a request marked in work that logs apart": (_enter_apart, _mark),
    "private work after work that logs apart": (_apart_ended, _enter_private),
    "work that logs apart, after private work in it": (_enter_apart, _private_ended),
}


def _failure_logged_apart(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], around: str
) -> str:
    """The console output of a `log_apart` call that names an op, a row count and the error
    text, with `_WITHHELD` as its fixed text, made while handling a `LookupError` in an HTTP
    request whose request id is set, inside the context `around` names (`_AROUND`)."""
    from server.core import logging_config
    from server.core.logging_config import request_id_var

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    monkeypatch.setattr(logging_config, "_configured", False)
    logging_config.configure_logging()
    logger = logging.getLogger("diagnostic-test.child")
    token = request_id_var.set("req-1")
    try:
        with ExitStack() as stack:
            stack.enter_context(request_work.http_owner({}))
            stack.enter_context(request_work.bind(request_work.RequestWork()))
            for step in _AROUND[around]:
                step(stack)
            try:
                raise LookupError("the hidden key k-secret is gone")
            except LookupError as e:
                diagnostics.log_apart(
                    logger,
                    logging.WARNING,
                    _WITHHELD,
                    "%s: %d row(s) stay: %s",
                    "memory.wipe",
                    7,
                    e,
                )
    finally:
        request_id_var.reset(token)
    return capsys.readouterr().out


@pytest.mark.parametrize(
    "around",
    [
        "private work",
        "a marked request",
        "private work in work that logs apart",
        "a request marked in work that logs apart",
        "private work after work that logs apart",
    ],
)
def test_a_failure_logged_apart_inside_withheld_diagnostics_logs_the_fixed_text_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], around: str
) -> None:
    """Fails when `log_apart`, where the diagnostics around it withhold lines (inside
    private work, before or after private work that logs apart or nested in it, or in an
    HTTP request a mirror leg marked, around such work or inside it), logs the op, the row
    count, the error text or the error's type, which the empty context it logs from would
    let through, or logs nothing at all: the operator still learns what failed, from the
    caller's fixed text alone, with no request id."""
    captured = _failure_logged_apart(monkeypatch, capsys, around)
    assert "memory.wipe" not in captured and "7 row(s)" not in captured
    assert "k-secret" not in captured and "LookupError" not in captured
    lines = [line for line in captured.splitlines() if _WITHHELD in line]
    assert len(lines) == 1 and "req-1" not in lines[0]


@pytest.mark.parametrize(
    "around",
    [
        "an ordinary request",
        "work that logs apart",
        "work that logs apart, after private work in it",
    ],
)
def test_a_failure_logged_apart_where_diagnostics_allow_it_names_its_detail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], around: str
) -> None:
    """Fails when `log_apart` in an unmarked request, outside private work or inside
    private work that logs its own lines apart (which logs them in full once it ends), also
    once private work nested in it ended, drops the op, the row count or the error text it
    is given, logs its fixed text, logs the line twice, or logs it under the request's
    id."""
    captured = _failure_logged_apart(monkeypatch, capsys, around)
    lines = [line for line in captured.splitlines() if "memory.wipe" in line]
    assert len(lines) == 1 and "req-1" not in lines[0]
    assert "memory.wipe: 7 row(s) stay: the hidden key k-secret is gone" in lines[0]
    assert _WITHHELD not in captured


def test_private_work_that_logs_apart_drops_its_lines_once_a_mark_falls_inside_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a record logged inside `private_work(logs_apart=True)`, entered in an
    unmarked HTTP request that a mirror leg marks before the block ends, reaches the console
    once it ends, logged before the mark or after it: the empty context it would be logged
    from drops nothing, and the request's diagnostics now withhold it."""
    from server.core import logging_config

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    monkeypatch.setattr(logging_config, "_configured", False)
    logging_config.configure_logging()
    logger = logging.getLogger("diagnostic-test.child")
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        with diagnostics.private_work(logs_apart=True):
            logger.warning("hidden row left before the mark")
            assert request_work.mark_mirrored() and request_work.http_mirror_marked()
            logger.warning("hidden row left after the mark")
    assert "hidden row left" not in capsys.readouterr().out


async def test_private_http_calls_emit_no_client_spans_or_http_metrics(spans: Any) -> None:
    import httpx
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    tracer, exporter = spans
    reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[reader])
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    HTTPXClientInstrumentor.instrument_client(client, meter_provider=meter_provider)
    try:
        with tracer.start_as_current_span("parent"):
            with diagnostics.private_work():
                assert (
                    await client.get("http://extractor/v1/extract?name=source.pdf")
                ).status_code == 200
        assert [s.name for s in exporter.get_finished_spans()] == ["parent"]
        assert reader.get_metrics_data() is None
        await client.get("http://extractor/healthz")
        assert reader.get_metrics_data() is not None
    finally:
        await client.aclose()
        meter_provider.shutdown()


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_pricing_where_diagnostics_are_not_public_does_not_consume_an_unpriced_model_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: NotPublic
) -> None:
    """An unpriced model met under private work, or later in a marked request, writes no
    line and keeps no key: the next ordinary call names it."""
    monkeypatch.setattr(cost_accumulator, "_UNPRICED_SEEN", set())
    caplog.handler.addFilter(diagnostics.public_log)  # as the server's logging config does
    lines = unfiltered_lines(monkeypatch, cost_accumulator.log)  # what caplog's filter hides
    with caplog.at_level(logging.WARNING, logger=cost_accumulator.log.name):
        with not_public(kind):
            assert cost_accumulator.embed_cost_usd("unpriced-private-model", 17) == 0
        assert lines == []
        assert cost_accumulator._UNPRICED_SEEN == set()
        cost_accumulator.embed_cost_usd("unpriced-private-model", 17)
    assert [r.getMessage() for r in caplog.records] == [
        "no price for model 'unpriced-private-model': its calls bill $0 in "
        "agent_events.upstream_cost_usd and on spans until PRICE_PER_1K_TOKENS learns it"
    ]


def test_private_sql_omits_application_capture_without_changing_database_policy(
    monkeypatch, tmp_path
):
    from server.core import ch

    captures = []
    monkeypatch.setattr(ch.settings, "ch_capture_statements", str(tmp_path / "statements.jsonl"))
    monkeypatch.setattr(ch.settings, "ch_log_comment_statement_digest", True)
    monkeypatch.setattr(ch, "capture_statement", lambda *args: captures.append(args))
    token = ch.query_tag_var.set("knowledge.private synthetic-address")
    try:
        public = ch.statement_settings("SELECT 'synthetic-address'")
        assert "synthetic-address" in public["log_comment"] and len(captures) == 1
        with diagnostics.private_work():
            private = ch.statement_settings(
                "SELECT 'synthetic-address'", {"log_queries": 1, "log_comment": "private-title"}
            )
            insert = ch.query_settings({"log_queries": 1, "log_comment": "private-title"})
        for actual in (private, insert):
            assert actual["log_queries"] == 1
            assert actual.get("log_comment", "") == ""
            assert set(actual).isdisjoint(
                {"log_query_views", "log_processors_profiles", "query_metric_log_interval"}
            )
        assert len(captures) == 1
        assert "synthetic-address" in ch.statement_settings("SELECT 1")["log_comment"]
    finally:
        ch.query_tag_var.reset(token)
