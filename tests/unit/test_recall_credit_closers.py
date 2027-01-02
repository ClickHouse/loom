"""A recall credit is written only for a reader that closes the
loop — a named consumer inside a run or with a recent closer — and the bench
labels (`eval-*`, `latency-bench`, `f1-drive`) never credit. The agent
sentinels `*` / `-` are a scope, not a label,
once a consumer is named — the SDK's default cross-agent read under
`Agent(consumer=...)` is credited — and stay a measurement read with no
consumer behind them; every credit carries the request's `consumer` on the
usage ledger. The response discloses the decision as
`reinforcement`; a refused read writes nothing; an evaluation read's payload
is byte-identical."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import RateLimitedError
from server.core.pg import PostgresUnavailableError
from server.memory.app import recall_credit as rc
from server.observability import consumer as consumer_mod
from server.observability.consumer import (
    SOURCE_CLAIMED,
    SOURCE_CLASS,
    SOURCE_SELF_REPORTED,
)


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    rc._reset_for_tests()
    yield
    rc._reset_for_tests()


# ---------------------------------------------------------------- labels and consumers


@pytest.mark.parametrize("label", ["*", "-", "eval-r6g", "eval-w8", "latency-bench", "f1-drive"])
def test_measurement_labels(label: str) -> None:
    # standing alone, none of these names a reader that can close a loop
    assert rc.is_measurement_label(label)


@pytest.mark.parametrize("label", ["eval-r6g", "eval-w8", "latency-bench", "f1-drive"])
def test_bench_labels_are_explicit(label: str) -> None:
    assert rc.is_bench_label(label) and not rc.is_agent_sentinel(label)


@pytest.mark.parametrize("label", ["*", "-"])
def test_agent_sentinels_are_not_bench_labels(label: str) -> None:
    # `*` is "read across my agents", `-` "no agent" — a
    # scope, not a measurement, once a consumer stands behind the read
    assert rc.is_agent_sentinel(label) and not rc.is_bench_label(label)


@pytest.mark.parametrize("label", ["clickgap", "demo", "travel-assistant", "evaluator", ""])
def test_named_agents_are_not_measurement_labels(label: str) -> None:
    assert not rc.is_measurement_label(label)
    assert not rc.is_bench_label(label) and not rc.is_agent_sentinel(label)


def test_the_consumer_label_counts_too() -> None:
    # r6g read under agent=clickgap with consumer=eval-r6g: a bench.
    assert rc.is_measurement_read(agent="clickgap", consumer="eval-r6g")
    assert not rc.is_measurement_read(agent="clickgap", consumer="clickgap")
    # a bench label on the agent is a bench whoever the consumer is
    assert rc.is_measurement_read(agent="eval-w9", consumer="clickgap")
    assert rc.is_measurement_read(agent="latency-bench", consumer="clickgap")


def test_a_named_consumer_reads_across_its_agents_without_being_a_measurement() -> None:
    # The SDK's default `memory.search` posts `agent: "*"` — the cross-agent
    # read boundary — and a consumer's closers may arrive under `agent: "-"`;
    # with the consumer named, neither sentinel is a measurement label.
    assert not rc.is_measurement_read(agent="*", consumer="clickgap")
    assert not rc.is_measurement_read(agent="-", consumer="clickgap")
    assert not rc.is_measurement_read(
        agent="*", consumer="clickgap", consumer_source=SOURCE_SELF_REPORTED
    )
    # ... and stays one with no consumer behind it: the probes and peer
    # benches read as `*` with the class fallback or nothing
    assert rc.is_measurement_read(agent="*", consumer="")
    assert rc.is_measurement_read(agent="-", consumer="")
    assert rc.is_measurement_read(
        agent="*", consumer="service-account", consumer_source=SOURCE_CLASS
    )
    assert rc.is_measurement_read(agent="*", consumer="service-account")
    # a bench consumer behind a sentinel is still a bench
    assert rc.is_measurement_read(agent="*", consumer="eval-p6r12")


def test_is_measurement_read_defaults_to_the_requests_consumer() -> None:
    consumer_mod.set_current_consumer("clickgap", SOURCE_SELF_REPORTED)
    try:
        assert not rc.is_measurement_read(agent="*")
    finally:
        consumer_mod.set_current_consumer("service-account", SOURCE_CLASS)
    try:
        assert rc.is_measurement_read(agent="*")
    finally:
        consumer_mod.set_current_consumer("", "")
    assert rc.is_measurement_read(agent="*")


def test_named_consumer_is_the_claimed_or_self_reported_value() -> None:
    assert rc.named_consumer("clickgap", SOURCE_SELF_REPORTED) == "clickgap"
    assert rc.named_consumer("clickgap", SOURCE_CLAIMED) == "clickgap"
    # the class fallback is a subject class, not a client
    assert rc.named_consumer("service-account", SOURCE_CLASS) == ""
    assert rc.named_consumer("user", SOURCE_CLASS) == ""
    assert rc.named_consumer("anonymous", SOURCE_CLASS) == ""
    # a row written before the class fallback / outside a request
    assert rc.named_consumer("", "") == ""
    assert rc.named_consumer("service-account", "") == ""


# ---------------------------------------------------------------- the rule


def _static(**kw: Any) -> rc.CreditDecision | None:
    base = dict(
        agent="clickgap",
        consumer="clickgap",
        consumer_source=SOURCE_SELF_REPORTED,
        run_id="",
        session_id="",
    )
    base.update(kw)
    return rc.decide_static(**base)


def test_static_rules_in_order() -> None:
    d = _static(agent="eval-w9")
    assert d is not None and not d.credited and d.reason == rc.REASON_MEASUREMENT_LABEL
    assert d.disclosure == "not_credited (measurement_label)"
    d = _static(consumer="eval-x")
    assert d is not None and d.reason == rc.REASON_MEASUREMENT_LABEL
    # the sentinels with no consumer: still a measurement read
    d = _static(agent="*", consumer="", consumer_source="")
    assert d is not None and d.reason == rc.REASON_MEASUREMENT_LABEL
    d = _static(agent="-", consumer="service-account", consumer_source=SOURCE_CLASS)
    assert d is not None and d.reason == rc.REASON_MEASUREMENT_LABEL
    # the sentinels behind a named consumer: the consumer's rules decide
    assert _static(agent="*") is None
    d = _static(agent="*", run_id="run-1")
    assert d is not None and d.credited
    d = _static(agent="-", session_id="sess-1")
    assert d is not None and d.credited
    d = _static(consumer="service-account", consumer_source=SOURCE_CLASS)
    assert d is not None and not d.credited and d.reason == rc.REASON_NO_CONSUMER
    d = _static(consumer="", consumer_source="")
    assert d is not None and d.reason == rc.REASON_NO_CONSUMER
    # a run or a session: credited without any lookup
    d = _static(run_id="run-1")
    assert d is not None and d.credited and d.disclosure == "credited"
    d = _static(session_id="sess-1")
    assert d is not None and d.credited
    # the sentinels are not a run
    assert _static(run_id="-") is None and _static(session_id="-") is None
    # a named consumer with no run: the closer window decides
    assert _static() is None


class _CH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, params or {}))
        return self.rows


def test_closer_window_reads_the_ledger_once_per_ttl() -> None:
    ch = _CH([{"seen": 1}])
    assert asyncio.run(rc.consumer_closed_loop("o", "clickgap", ch=ch)) is True
    assert asyncio.run(rc.consumer_closed_loop("o", "clickgap", ch=ch)) is True
    assert len(ch.calls) == 1  # cached
    sql, params = ch.calls[0]
    assert "FROM loom.agent_events" in sql and "consumer = {consumer:String}" in sql
    assert "PREWHERE" not in sql
    assert params["ops"] == ["memory.outcome", "memory.outcome_run", "run.complete"]
    assert params["days"] == 14 and params["consumer"] == "clickgap"


def test_no_closer_is_cached_and_note_closer_lifts_it() -> None:
    ch = _CH([])
    assert asyncio.run(rc.consumer_closed_loop("o", "clickgap", ch=ch)) is False
    assert asyncio.run(rc.consumer_closed_loop("o", "clickgap", ch=ch)) is False
    assert len(ch.calls) == 1
    rc.note_closer("o", "clickgap")
    assert asyncio.run(rc.consumer_closed_loop("o", "clickgap", ch=ch)) is True
    assert len(ch.calls) == 1  # answered from the note
    # another org / consumer is its own key
    assert asyncio.run(rc.consumer_closed_loop("o2", "clickgap", ch=ch)) is False
    assert asyncio.run(rc.consumer_closed_loop("o", "", ch=ch)) is False


def test_a_lookup_error_credits_nothing_and_caches_nothing() -> None:
    class _Boom:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            raise RuntimeError("ch down")

    assert asyncio.run(rc.consumer_closed_loop("o", "clickgap", ch=_Boom())) is False
    assert len(rc._CLOSER_CACHE) == 0


class _HeldLedger:
    """The events ledger: each read sets `sent`, waits for `release`, then answers whether
    the (org, consumer) it asks about is in `closers`, or raises `down` while it is set."""

    def __init__(self, closers: set[tuple[str, str]]) -> None:
        self.closers = closers
        self.down: Exception | None = None
        self.sent = asyncio.Event()
        self.release = asyncio.Event()
        self.calls: list[dict[str, Any]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        params = params or {}
        self.calls.append(params)
        self.sent.set()
        await self.release.wait()
        if self.down is not None:
            raise self.down
        return [{"seen": 1}] if (params["org"], params["consumer"]) in self.closers else []


async def test_misses_of_one_consumer_at_once_share_one_read() -> None:
    ledger = _HeldLedger({("o", "clickgap")})
    misses = [
        asyncio.create_task(rc.consumer_closed_loop("o", "clickgap", ch=ledger)) for _ in range(5)
    ]
    await asyncio.sleep(0)
    ledger.release.set()
    assert await asyncio.gather(*misses) == [True] * 5
    assert len(ledger.calls) == 1
    assert rc._CLOSER_CACHE.get(("o", "clickgap")) is True


async def test_a_closer_noted_while_the_read_runs_outlasts_its_answer() -> None:
    """The closer lands on this worker while the read runs, before its event reaches the
    ledger: the read's empty answer does not replace the note."""
    ledger = _HeldLedger(set())
    miss = asyncio.create_task(rc.consumer_closed_loop("o", "clickgap", ch=ledger))
    await asyncio.wait_for(ledger.sent.wait(), 1)
    rc.note_closer("o", "clickgap")
    ledger.release.set()
    assert await miss is True
    assert len(ledger.calls) == 1
    assert rc._CLOSER_CACHE.get(("o", "clickgap")) is True


@pytest.mark.parametrize(
    ("error", "warnings"),
    [
        (RuntimeError("ch down"), 1),  # once for the read, not once per caller
        # The search's own claim meets these: nothing logs them here.
        (RateLimitedError("the org holds all its search slots"), 0),
        (PostgresUnavailableError("Postgres did not answer"), 0),
    ],
)
async def test_a_failed_shared_read_answers_false_to_each_caller_and_caches_nothing(
    caplog: pytest.LogCaptureFixture, error: Exception, warnings: int
) -> None:
    ledger = _HeldLedger({("o", "clickgap")})
    ledger.down = error
    misses = [
        asyncio.create_task(rc.consumer_closed_loop("o", "clickgap", ch=ledger)) for _ in range(3)
    ]
    await asyncio.sleep(0)
    ledger.release.set()
    assert await asyncio.gather(*misses) == [False] * 3
    assert len(ledger.calls) == 1
    assert len(rc._CLOSER_CACHE) == 0
    assert len([r for r in caplog.records if r.name == rc.log.name]) == warnings
    # the next miss reads again
    ledger.down = None
    assert await rc.consumer_closed_loop("o", "clickgap", ch=ledger) is True
    assert len(ledger.calls) == 2


async def test_misses_of_two_consumers_at_once_each_read_their_own() -> None:
    ledger = _HeldLedger({("o", "clickgap")})
    ledger.release.set()
    answers = await asyncio.gather(
        rc.consumer_closed_loop("o", "clickgap", ch=ledger),
        rc.consumer_closed_loop("o", "probe", ch=ledger),
        rc.consumer_closed_loop("o2", "clickgap", ch=ledger),
    )
    assert answers == [True, False, False]
    assert sorted((c["org"], c["consumer"]) for c in ledger.calls) == [
        ("o", "clickgap"),
        ("o", "probe"),
        ("o2", "clickgap"),
    ]


def test_decide_recall_credit_end_to_end() -> None:
    ch = _CH([{"seen": 1}])
    kw = dict(
        org="o",
        agent="clickgap",
        consumer="clickgap",
        consumer_source=SOURCE_SELF_REPORTED,
        run_id="",
        session_id="",
        ch=ch,
    )
    assert asyncio.run(rc.decide_recall_credit(**kw)).credited  # type: ignore[arg-type]
    rc._reset_for_tests()
    ch.rows = []
    d = asyncio.run(rc.decide_recall_credit(**kw))  # type: ignore[arg-type]
    assert not d.credited and d.disclosure == "not_credited (no_closer)"
    # a bench label never reaches the ledger
    ch.calls.clear()
    d = asyncio.run(rc.decide_recall_credit(**{**kw, "agent": "eval-c2"}))  # type: ignore[arg-type]
    assert d.reason == rc.REASON_MEASUREMENT_LABEL and ch.calls == []
    # nor does a sentinel with no consumer behind it
    d = asyncio.run(
        rc.decide_recall_credit(**{**kw, "agent": "*", "consumer": "", "consumer_source": ""})  # type: ignore[arg-type]
    )
    assert d.reason == rc.REASON_MEASUREMENT_LABEL and ch.calls == []
    # the SDK's default read under a named consumer asks the window like any other
    rc._reset_for_tests()
    ch.rows = [{"seen": 1}]
    d = asyncio.run(rc.decide_recall_credit(**{**kw, "agent": "*"}))  # type: ignore[arg-type]
    assert d.credited and len(ch.calls) == 1


def test_note_closer_from_request_uses_the_named_consumer() -> None:
    consumer_mod.set_current_consumer("service-account", SOURCE_CLASS)
    rc.note_closer_from_request("o")
    assert len(rc._CLOSER_CACHE) == 0
    consumer_mod.set_current_consumer("clickgap", SOURCE_SELF_REPORTED)
    rc.note_closer_from_request("o")
    assert ("o", "clickgap") in rc._CLOSER_CACHE
    consumer_mod.set_current_consumer("", "")


# ---------------------------------------------------------------- the search handler


def _ctx(**overrides: Any) -> SimpleNamespace:
    inp = SimpleNamespace(
        org="o",
        namespace="n",
        agent="clickgap",
        scope="private",
        auto_touch=True,
        run_id=None,
        user_id=None,
        session_id=None,
        session_ids=[],
    )
    for k, v in overrides.items():
        setattr(inp, k, v)
    hit = SimpleNamespace(namespace="n", memory_key="lesson_1")
    return SimpleNamespace(input=inp, final_hits=[hit], recall_credit=None)


async def _drain() -> None:
    from server.memory.app import after_write

    await after_write.drain()


def _run_auto_touch(
    monkeypatch: pytest.MonkeyPatch,
    ctx: SimpleNamespace,
    *,
    consumer: tuple[str, str] = ("clickgap", SOURCE_SELF_REPORTED),
    closer_rows: list[dict[str, Any]] | None = None,
    auth: Any = None,
    labels: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """The credits the search writes; `auth` is the request's principal, and `labels`
    gathers the label condition each credit's pick is given."""
    from server.auth.context import set_current_auth
    from server.memory.app.search import telemetry as h
    from server.memory.store import usage as mru

    written: list[dict[str, Any]] = []

    async def _rec(
        org: str,
        ns_keys: dict[str, list[str]],
        *,
        event_type: str,
        scope: Any,
        read_agent: str | None,
        user_id: str | None,
        session_id: str | None,
        session_ids: list[str],
        run_id: str | None,
        agent: str = "",
        consumer: str | None = None,
        label: Any = None,
        ch: Any = None,
    ) -> int:
        written.append(
            {
                "org": org,
                "ns_keys": ns_keys,
                "event_type": event_type,
                "agent": agent,
                "consumer": consumer,
            }
        )
        if labels is not None:
            labels.append(label)
        return 1

    monkeypatch.setattr(mru, "record_usage_for_keys", _rec)
    ch = _CH(closer_rows if closer_rows is not None else [{"seen": 1}])
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def _go() -> None:
        consumer_mod.set_current_consumer(*consumer)
        set_current_auth(auth)
        try:
            await h._schedule_auto_touch(ctx, h.launch_recall_decision(ctx.input))
            await _drain()
        finally:
            set_current_auth(None)
            consumer_mod.set_current_consumer("", "")

    asyncio.run(_go())
    return written


def test_handler_credits_a_closing_consumer_and_discloses_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _ctx()
    written = _run_auto_touch(monkeypatch, ctx)
    assert ctx.recall_credit == "credited"
    # the credit carries the request's consumer
    assert written == [
        {
            "org": "o",
            "ns_keys": {"n": ["lesson_1"]},
            "event_type": "recall",
            "agent": "clickgap",
            "consumer": "clickgap",
        }
    ]


def test_a_credit_with_a_caller_picks_its_row_under_the_callers_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the recall credit of a search with a caller gives the pick no label
    condition, or one other than the loader's scope over the targets of the hits' rows (a
    labelled row's shadow names its target): the credit would land on the newest copy of
    the key whatever its label, and raise the served count a reader of another copy's set
    sees. A search with no caller picks as before, with no condition."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope

    asked: list[tuple[str, tuple[str, ...] | None]] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append((org, targets))
        return LabelScope(targets=targets, shadows={"n~derived": (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    ctx = _ctx()
    ctx.final_hits = [
        SimpleNamespace(namespace="n", row_namespace="n~derived", memory_key="lesson_1"),
        SimpleNamespace(namespace="m", memory_key="lesson_2"),
    ]
    keyed = {"n~derived": ["lesson_1"], "m": ["lesson_2"]}
    labels: list[Any] = []
    written = _run_auto_touch(monkeypatch, ctx, labels=labels)
    assert [w["ns_keys"] for w in written] == [keyed]
    assert labels == [None] and asked == []
    labels.clear()
    written = _run_auto_touch(monkeypatch, ctx, auth=_reader(), labels=labels)
    assert [w["ns_keys"] for w in written] == [keyed]
    assert asked == [("o", ("m", "n"))]
    assert labels == [LabelScope(targets=("m", "n"), shadows={"n~derived": (7,)})]


def test_a_credit_whose_label_state_cannot_be_read_is_not_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the recall credit of a search with a caller is written once the loader
    raises (a grant it cannot read): with no condition the pick would land on the newest
    copy of the key whatever its label. The search still answers credited."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope

    async def unreadable(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise RuntimeError("grants unread")

    monkeypatch.setattr(label_scope, "_loader", unreadable)
    ctx = _ctx()
    assert _run_auto_touch(monkeypatch, ctx, auth=_reader()) == []
    assert ctx.recall_credit == "credited"


def _reader() -> Any:
    """A principal that reads every namespace of org `o`."""
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    return AuthInfo(
        subject="reader", org="o", namespaces=("*",), roles=(Role.VIEWER,), is_service_account=False
    )


def test_handler_credits_the_sdk_default_read_under_a_named_consumer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `Agent(consumer="clickgap").memory.search(...)` posts
    # `agent: "*"`; the consumer closes loops, so the read is credited and
    # the ledger row says who — agent `*`, consumer `clickgap`.
    ctx = _ctx(agent="*")
    written = _run_auto_touch(monkeypatch, ctx)
    assert ctx.recall_credit == "credited"
    assert written == [
        {
            "org": "o",
            "ns_keys": {"n": ["lesson_1"]},
            "event_type": "recall",
            "agent": "*",
            "consumer": "clickgap",
        }
    ]
    # `-` (ClickGap's closer process) the same
    ctx = _ctx(agent="-", run_id="run-9")
    assert len(_run_auto_touch(monkeypatch, ctx, closer_rows=[])) == 1
    assert ctx.recall_credit == "credited"


def test_handler_refuses_a_measurement_label_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the sentinels with no consumer behind them (the MCP default, a probe)
    ctx = _ctx(agent="*")
    assert _run_auto_touch(monkeypatch, ctx, consumer=("", "")) == []
    assert ctx.recall_credit == "not_credited (measurement_label)"
    ctx = _ctx(agent="*")
    assert _run_auto_touch(monkeypatch, ctx, consumer=("service-account", SOURCE_CLASS)) == []
    assert ctx.recall_credit == "not_credited (measurement_label)"
    # the bench labels, on the consumer or the agent, whoever else is named
    ctx = _ctx()
    assert _run_auto_touch(monkeypatch, ctx, consumer=("eval-w8", SOURCE_SELF_REPORTED)) == []
    assert ctx.recall_credit == "not_credited (measurement_label)"
    ctx = _ctx(agent="*")
    assert _run_auto_touch(monkeypatch, ctx, consumer=("eval-w8", SOURCE_SELF_REPORTED)) == []
    assert ctx.recall_credit == "not_credited (measurement_label)"
    for label in ("eval-c2", "latency-bench", "f1-drive"):
        ctx = _ctx(agent=label, run_id="run-1")
        assert _run_auto_touch(monkeypatch, ctx) == []
        assert ctx.recall_credit == "not_credited (measurement_label)"


def test_handler_refuses_the_class_fallback_consumer(monkeypatch: pytest.MonkeyPatch) -> None:
    # ClickGap today: agent=clickgap, consumer=service-account (class), no run
    ctx = _ctx()
    assert _run_auto_touch(monkeypatch, ctx, consumer=("service-account", SOURCE_CLASS)) == []
    assert ctx.recall_credit == "not_credited (no_consumer)"


def test_handler_refuses_a_consumer_without_a_closer_unless_in_a_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _ctx()
    assert _run_auto_touch(monkeypatch, ctx, closer_rows=[]) == []
    assert ctx.recall_credit == "not_credited (no_closer)"
    rc._reset_for_tests()
    ctx = _ctx(run_id="run-7")
    assert len(_run_auto_touch(monkeypatch, ctx, closer_rows=[])) == 1
    assert ctx.recall_credit == "credited"


def test_handler_honours_the_transport_bound_ledger_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.observability.run_context import reset_ledger_run, set_ledger_run

    ctx = _ctx()
    tok = set_ledger_run("mcp-session-run")
    try:
        assert len(_run_auto_touch(monkeypatch, ctx, closer_rows=[])) == 1
    finally:
        reset_ledger_run(tok)
    assert ctx.recall_credit == "credited"


def test_evaluation_read_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _ctx(auto_touch=False)
    assert _run_auto_touch(monkeypatch, ctx) == []
    assert ctx.recall_credit is None
    ctx = _ctx()
    ctx.final_hits = []
    assert _run_auto_touch(monkeypatch, ctx) == []
    assert ctx.recall_credit is None


# ---------------------------------------------------------------- the started decision


async def test_a_pass_starts_its_decision_unless_it_credits_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.search import telemetry as h

    ledger = _HeldLedger({("o", "clickgap")})
    ledger.release.set()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ledger)
    merged = _ctx().input
    merged._merged_into_parent = True
    consumer_mod.set_current_consumer("clickgap", SOURCE_SELF_REPORTED)
    try:
        # a pass that credits nothing starts nothing
        assert h.launch_recall_decision(_ctx(auto_touch=False).input) is None
        assert h.launch_recall_decision(merged) is None
        # a decision the rule makes alone reads no window
        for static in (_ctx(agent="eval-c2"), _ctx(run_id="run-1")):
            decision = h.launch_recall_decision(static.input)
            assert decision is not None
            await decision
        assert ledger.calls == []
        # a miss reads the window with the pass, and the next pass answers from the cache
        for _ in range(2):
            decision = h.launch_recall_decision(_ctx().input)
            assert decision is not None
            assert (await decision).credited
        assert len(ledger.calls) == 1
    finally:
        consumer_mod.set_current_consumer("", "")


async def _touch_with_started_decision(
    monkeypatch: pytest.MonkeyPatch,
    ledger: _HeldLedger,
    decision: asyncio.Task[rc.CreditDecision] | None = None,
) -> tuple[SimpleNamespace, list[str]]:
    """Auto-touch of a pass with the decision it started: `decision`, else the one
    `launch_recall_decision` starts on `ledger`."""
    from server.memory.app.search import telemetry as h
    from server.memory.store import usage as mru

    written: list[str] = []

    async def _rec(org: str, ns_keys: dict[str, list[str]], **kw: Any) -> int:
        written.extend(ns_keys["n"])
        return 1

    monkeypatch.setattr(mru, "record_usage_for_keys", _rec)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ledger)
    ctx = _ctx()
    consumer_mod.set_current_consumer("clickgap", SOURCE_SELF_REPORTED)
    try:
        if decision is None:
            decision = h.launch_recall_decision(ctx.input)
            assert decision is not None
        ledger.release.set()
        await h._schedule_auto_touch(ctx, decision)
        await _drain()
    finally:
        consumer_mod.set_current_consumer("", "")
    return ctx, written


async def test_auto_touch_takes_the_decision_its_pass_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _refused() -> rc.CreditDecision:
        return rc.CreditDecision(False, rc.REASON_NO_CLOSER)

    # the ledger would credit the consumer, so only the started decision refuses it
    ledger = _HeldLedger({("o", "clickgap")})
    decision = asyncio.create_task(_refused())
    await decision
    ctx, written = await _touch_with_started_decision(monkeypatch, ledger, decision)
    assert ctx.recall_credit == "not_credited (no_closer)" and written == []
    assert ledger.calls == []


async def test_auto_touch_waits_for_a_started_decision_that_credits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger = _HeldLedger({("o", "clickgap")})
    ctx, written = await _touch_with_started_decision(monkeypatch, ledger)
    assert ctx.recall_credit == "credited" and written == ["lesson_1"]
    assert len(ledger.calls) == 1


async def test_a_started_decision_whose_read_fails_credits_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger = _HeldLedger({("o", "clickgap")})
    ledger.down = RuntimeError("ch down")
    ctx, written = await _touch_with_started_decision(monkeypatch, ledger)
    assert ctx.recall_credit == "not_credited (no_closer)" and written == []
    assert len(rc._CLOSER_CACHE) == 0


async def test_the_decision_is_cancelled_with_its_pass_and_its_read_still_fills_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.search import telemetry as h
    from server.memory.app.search.scope import _SearchRun

    ledger = _HeldLedger({("o", "clickgap")})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ledger)
    consumer_mod.set_current_consumer("clickgap", SOURCE_SELF_REPORTED)
    try:
        decision = h.launch_recall_decision(_ctx().input)
    finally:
        consumer_mod.set_current_consumer("", "")
    assert decision is not None
    run = _SearchRun(
        rerank_override="",
        rerank_cfg_task=None,
        calibration_task=asyncio.create_task(asyncio.sleep(0)),
        fanout_task=None,
        recall_decision_task=decision,
    )
    await asyncio.sleep(0)
    await run.close(failure=RuntimeError("the pass failed"))
    assert decision.cancelled()
    # the read it waited on is shared: it runs on and answers the next pass from the cache
    flight = rc._CLOSER_READS.running(("o", "clickgap"))
    assert flight is not None
    ledger.release.set()
    assert await asyncio.wait_for(flight, 5) is True
    assert rc._CLOSER_CACHE.get(("o", "clickgap")) is True
    assert len(ledger.calls) == 1


# ---------------------------------------------------------------- the ledger column


@pytest.mark.asyncio
async def test_usage_event_carries_the_consumer_column(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every usage event names the consumer — the caller's
    when passed, else the request's (claim / body / class),
    else '' outside a request (a worker, an import)."""
    from server.memory.store import usage as mru

    class _Ins:
        def __init__(self) -> None:
            self.inserted: list[tuple[str, list[dict[str, Any]]]] = []

        async def insert(
            self, table: str, rows: list[dict[str, Any]], settings: Any = None, **_: Any
        ) -> None:
            self.inserted.append((table, rows))

    ch = _Ins()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    mru._reset_for_tests()
    try:
        consumer_mod.set_current_consumer("clickgap", SOURCE_SELF_REPORTED)
        try:
            await mru.record_usage_event(
                memory_id="m1", org="o", namespace="n", event_type="recall", agent="*"
            )
            await mru.record_usage_event(
                memory_id="m1", org="o", namespace="n", event_type="used", consumer="other"
            )
        finally:
            consumer_mod.set_current_consumer("", "")
        await mru.record_usage_event(memory_id="m1", org="o", namespace="n", event_type="acted")
        await mru._flush_once(background=True)
    finally:
        mru._reset_for_tests()
    rows = [r for table, batch in ch.inserted if table == "loom.memory_usage_events" for r in batch]
    assert [(r["event_type"], r["agent"], r["consumer"]) for r in rows] == [
        ("recall", "*", "clickgap"),
        ("used", "", "other"),
        ("acted", "", ""),
    ]
    assert set(rows[0]) == {
        "memory_id",
        "org",
        "namespace",
        "event_type",
        "event_count",
        "agent",
        "consumer",
        "run_id",
        "actor",
        "ts",
    }
    # Only an agent's label names a run and a principal; the server's own events do not.
    assert all((r["run_id"], r["actor"]) == ("", "") for r in rows)


def test_usage_events_are_projected_onto_the_live_table() -> None:
    # a build ahead of the service's schema (an isolated server, the
    # deployment before its boot migration) keeps writing the credit
    from server.core.ch import PROJECTED_TABLES

    assert "loom.memory_usage_events" in PROJECTED_TABLES


# ---------------------------------------------------------------- the wire


def test_reinforcement_is_absent_unless_set() -> None:
    from server.memory.api.models_search import MemorySearchOutput

    before = MemorySearchOutput(results=[], embedding_model="e").model_dump(mode="json")
    assert "reinforcement" not in before
    out = MemorySearchOutput(results=[], embedding_model="e")
    out.reinforcement = None
    assert out.model_dump(mode="json") == before  # byte-identical for an evaluation read
    out.reinforcement = "not_credited (no_closer)"
    dumped = out.model_dump(mode="json")
    assert dumped["reinforcement"] == "not_credited (no_closer)"
    assert {k: v for k, v in dumped.items() if k != "reinforcement"} == before
    assert MemorySearchOutput.model_fields["reinforcement"].default is None


def test_ask_credits_skip_measurement_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.ask import handler as ha
    from server.memory.store import usage as mru

    called: list[str] = []

    async def _boom(*a: Any, **k: Any) -> int:
        called.append("credit")
        return 1

    monkeypatch.setattr(mru, "record_usage_for_keys", _boom)
    res = SimpleNamespace(
        abstain=False,
        source="synthesized",
        answer="x [m1]",
        results=[SimpleNamespace(memory_key="m1", namespace="n")],
        consistency="contradicted",
        contradicted_key="m1",
    )
    inp = SimpleNamespace(reinforce=True, org="o", namespace="n", agent="eval-l11")
    ha._schedule_cited_used(inp, res)
    ha._record_contradiction(inp, res)
    assert called == []
    # a `*` ask with no consumer behind it is a measurement read too
    inp = SimpleNamespace(reinforce=True, org="o", namespace="n", agent="*")
    ha._schedule_cited_used(inp, res)
    ha._record_contradiction(inp, res)
    assert called == []


def test_sdk_result_carries_the_disclosure() -> None:
    from loom.memory import search_result

    assert search_result({"results": [], "reinforcement": "credited"}).reinforcement == "credited"
    assert search_result({"results": []}).reinforcement == ""


def test_settings_defaults() -> None:
    from server.settings import Settings

    f = Settings.model_fields
    assert f["memory_reinforcement_closer_window_days"].default == 14
    assert f["memory_reinforcement_closer_cache_seconds"].default == 300


@pytest.mark.parametrize("inspector", ["loom-ui", "loom-assistant"])
def test_a_person_looking_from_the_dashboard_or_the_assistant_is_never_credited(
    inspector: str,
) -> None:
    # A closer posted under the inspector's name (it is self-reported) does not open credit.
    ch = _CH([{"seen": 1}])
    for run_id, session_id in (("", ""), ("run-1", "s-1")):
        decision = asyncio.run(
            rc.decide_recall_credit(
                org="o",
                agent="*",
                consumer=inspector,
                consumer_source="self-reported",
                run_id=run_id,
                session_id=session_id,
                ch=ch,
            )
        )
        assert decision == rc.CreditDecision(False, rc.REASON_NO_CONSUMER)
    assert ch.calls == []  # refused before the closer window is read
