# ruff: noqa: F811 — the `store` and `audited` fixtures are imported and named in signatures
"""The probe phase of the `live_registration_check` pass, over an in-memory store and a
scripted call of each operation: the probe spacing is read on each pass, in whole seconds
the due read and the write share; due operations are probed the longest unprobed first, at
most `PROBES_PER_PASS` a pass and none after `PROBE_STARTS_S`, one operation of a
registration at a time, each bounded by `PROBE_RUN_S`; an operation of another spec, of a
registration that does not serve (one held for its tier included) or of an org that takes
no work is left alone; one
failure, a LookupError past the call included, leaves the other probes running, a failed
read leaves the re-checks to run, a stop reaches the supervisor as `PassStopped`, and a
pass deadline cancels the probes; the operations of a registration whose probe a pass
stored failing are named in one notice, which a later pass sends again when it was lost;
and a pass leaves no result bytes held. The reads' SQL runs in
`test_live_probe_reads_local_ch.py`."""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.clients import upstream_draw
from server.core import org_registry
from server.core.datetimes import naive_utc_now_ms
from server.live.app import broker, cards, engines, notices, registrations
from server.live.domain import jsonrows
from server.live.domain.model import (
    EngineAnswer,
    Leg,
    LegContext,
    LegResult,
    LegStats,
    Operation,
    Registration,
    Spec,
)
from server.live.store import specs as spec_store
from server.live.store.specs import DueOp
from server.live.workers import checks as worker
from server.memory.app import reminders
from server.observability import metrics_gauges
from server.settings import settings
from server.tasks.app import inbox_notices
from server.tasks.app.inbox_notices import InboxNotice
from server.workers import pass_context, status_store
from server.workers import status as wstatus
from server.workers import supervisor as sup
from server.workers.registry import WorkerSpec
from tests.fixtures.live.audit import audit_rows
from tests.unit.test_live_probe_write import audited, stored_op  # noqa: F401 — fixture reuse
from tests.unit.test_live_sources import Store, store  # noqa: F401 — fixture reuse


def _op(op_id: str) -> Operation:
    return Operation(
        id=op_id,
        kind="query",
        title=op_id,
        description="An operation.",
        golden_params={"since": "now-1h"},
    )


def _answer(state: Any = "searched", reason: str | None = None, **detail: str) -> LegResult:
    return LegResult(
        id="svc",
        namespace="team",
        registration_id="src",
        source_name="",
        engine="clickhouse",
        operation_id="",
        credential_mode="service",
        state=state,
        reason=reason,
        rows=0,
        bytes=0,
        locators=(),
        detail=detail,
    )


_UNKNOWN = _answer("unavailable", "upstream_error", **{"class": "unknown_identifier"})


@dataclass
class Target:
    """The probe calls: each operation's scripted answer (a LegResult, or an exception
    raised), each call in order with the time it had, and the most calls of one
    registration that ran at once."""

    answers: dict[str, Any] = field(default_factory=dict)
    delay_s: float = 0.0
    calls: list[tuple[str, str]] = field(default_factory=list)
    bounds: list[float] = field(default_factory=list)
    params: list[dict[str, Any]] = field(default_factory=list)
    running: Counter[str] = field(default_factory=Counter)
    most_at_once: int = 0
    cancelled: int = 0
    events: list[str] = field(default_factory=list)

    async def run_service(
        self, org: str, ns: str, name: str, op_id: str, params: Any, deadline: float
    ) -> LegResult:
        self.calls.append((name, op_id))
        self.events.append(f"probe {name}/{op_id}")
        self.bounds.append(deadline - time.monotonic())
        self.params.append(dict(params))
        self.running[name] += 1
        self.most_at_once = max(self.most_at_once, self.running[name])
        try:
            await asyncio.sleep(self.delay_s)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.running[name] -= 1
        found = self.answers.get(op_id, _answer())
        if isinstance(found, BaseException):
            raise found
        return found


@dataclass
class Told:
    notices: list[InboxNotice] = field(default_factory=list)
    gauge: list[int] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)


@pytest.fixture
def target(
    store: Store, audited: list[Any], monkeypatch: pytest.MonkeyPatch
) -> tuple[Target, Told]:
    """The scripted calls, the store's due operations and failing count read from
    `store.specs`, and what the pass told: inbox notices, the gauge, noted failures."""
    t, told = Target(), Told()

    def newest() -> list[dict[str, Any]]:
        heads: dict[tuple[Any, ...], dict[str, Any]] = {}
        for r in store.specs:
            key = tuple(
                r[c] for c in ("org", "namespace", "source_name", "spec_digest", "operation")
            )
            if key not in heads or r["version"] > heads[key]["version"]:
                heads[key] = r
        return [r for r in heads.values() if r["state"] == "active" and not r["deleted"]]

    async def probes_due(due_s: int, *, refused: Any, limit: int, **_: Any) -> list[DueOp]:
        cutoff = naive_utc_now_ms() - timedelta(seconds=due_s)
        due = sorted((r for r in newest() if r["probed_at"] < cutoff), key=lambda r: r["probed_at"])
        return [
            DueOp(r["org"], r["namespace"], r["source_name"], r["spec_digest"], _op(r["operation"]))
            for r in due[:limit]
        ]

    async def failing_count(**_: Any) -> int:
        return sum(r["probe_state"] == "failing" for r in newest())

    async def nothing_refused() -> list[str]:
        return []

    async def reminder_inbox(org: str, ns: str) -> str:
        return "live-notices"

    monkeypatch.setattr(spec_store, "probes_due", probes_due)
    monkeypatch.setattr(spec_store, "failing_count", failing_count)
    monkeypatch.setattr(broker, "run_service", t.run_service)
    monkeypatch.setattr(org_registry, "work_refused", nothing_refused)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(reminders, "reminder_inbox", reminder_inbox)
    monkeypatch.setattr(inbox_notices, "schedule", told.notices.append)
    monkeypatch.setattr(notices.metrics, "record_live_owner_notice", lambda *, kind: None)
    monkeypatch.setattr(
        metrics_gauges,
        "set_live_probe_failing_operations",
        lambda n, *, fresh_for: told.gauge.append(n),
    )
    monkeypatch.setattr(
        pass_context, "note_failure", lambda e, what="": told.failures.append(type(e).__name__)
    )
    monkeypatch.setattr(settings, "source_probe_interval_seconds", 300)
    return t, told


def _ready(store: Store, name: str, *, digest: str = "d1", **changes: Any) -> None:
    """A ready registration, checked just now, so no re-check is due."""
    now = naive_utc_now_ms()
    store.seed(
        **{
            "source_name": name,
            "source_id": f"src-{name}",
            "active_spec": digest,
            "check_state": "ready",
            "checked_at": now,
            "check_ok_at": now,
        }
        | changes
    )


def _due_op(store: Store, name: str, op_id: str, probed_s_ago: float, **changes: Any) -> None:
    store.specs.append(
        stored_op(
            source_name=name,
            operation=op_id,
            probed_at=naive_utc_now_ms() - timedelta(seconds=probed_s_ago),
            **changes,
        )
    )


def _probe_states(store: Store) -> dict[tuple[str, str], tuple[str, int]]:
    heads: dict[tuple[str, str], dict[str, Any]] = {}
    for r in store.specs:
        key = (r["source_name"], r["operation"])
        if key not in heads or r["version"] > heads[key]["version"]:
            heads[key] = r
    return {k: (r["probe_state"], r["consecutive_failures"]) for k, r in heads.items()}


async def test_the_spacing_is_read_on_each_pass(
    store: Store, target: tuple[Target, Told], monkeypatch: pytest.MonkeyPatch
) -> None:
    t, _ = target
    _ready(store, "events")
    _due_op(store, "events", "errors", 70)
    out = await worker.run_pass()
    assert t.calls == [] and out["probed"] == 0
    monkeypatch.setattr(settings, "source_probe_interval_seconds", 60)
    out = await worker.run_pass()
    assert t.calls == [("events", "errors")] and out["probed"] == 1
    assert t.params == [{"since": "now-1h"}]  # the golden parameters


async def test_the_due_read_and_the_write_take_one_whole_second_spacing(
    store: Store, target: tuple[Target, Told], monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.9 of a 61 s interval is 54.9 s, rounded up to 55 for both: an operation the read
    finds due is never called only to have its write refused."""
    t, _ = target
    monkeypatch.setattr(settings, "source_probe_interval_seconds", 61)
    _ready(store, "events")
    _due_op(store, "events", "early", 54.5)
    _due_op(store, "events", "due", 56)
    written = len(store.specs)
    out = await worker.run_pass()
    assert t.calls == [("events", "due")] and out["probed"] == 1
    assert len(store.specs) == written + 1


async def test_due_operations_run_the_longest_unprobed_first_one_at_a_time(
    store: Store, target: tuple[Target, Told]
) -> None:
    t, told = target
    t.delay_s = 0.02
    _ready(store, "events")
    _ready(store, "orders")
    _due_op(store, "events", "recent", 400)
    _due_op(store, "events", "errors", 900)
    _due_op(store, "orders", "daily", 600)
    out = await worker.run_pass()
    assert t.calls == [("events", "errors"), ("orders", "daily"), ("events", "recent")]
    assert t.most_at_once == 1  # one operation of a registration at a time
    assert out == {
        "checked": 0,
        "refused": 0,
        "probed": 3,
        "probe_failing": 0,
        "probes_left": 0,
    }
    assert _probe_states(store) == {
        ("events", "recent"): ("ok", 0),
        ("events", "errors"): ("ok", 0),
        ("orders", "daily"): ("ok", 0),
    }
    assert told.gauge == [0] and told.failures == []


async def test_probes_left_counts_what_a_pass_did_not_start(
    store: Store, target: tuple[Target, Told], monkeypatch: pytest.MonkeyPatch
) -> None:
    t, _ = target
    _ready(store, "events")
    for n, op_id in enumerate(("first", "second", "third")):
        _due_op(store, "events", op_id, 900 - n)
    monkeypatch.setattr(worker, "PROBES_PER_PASS", 2)
    out = await worker.run_pass()
    assert t.calls == [("events", "first"), ("events", "second")] and out["probes_left"] == 1
    # The next pass takes the one left first; none starts past PROBE_STARTS_S.
    t.calls.clear()
    monkeypatch.setattr(worker, "PROBE_STARTS_S", 0.0)
    store.specs.append(
        stored_op(source_name="events", operation="fourth", probed_at=datetime(2000, 1, 1))
    )
    out = await worker.run_pass()
    assert t.calls == [] and out["probes_left"] == 2


async def test_a_registration_out_of_service_or_another_spec_is_not_probed(
    store: Store, target: tuple[Target, Told], monkeypatch: pytest.MonkeyPatch
) -> None:
    t, told = target
    monkeypatch.setattr(settings, "environment_tier", "staging")
    _ready(store, "moved", digest="d2")  # approved another spec since the read
    _ready(store, "refused", check_state="refused")
    _ready(store, "stale", check_ok_at=datetime(2000, 1, 1))  # past its check's age
    _ready(store, "removed", deleted=1, credential_enc="")
    _ready(store, "held", tier="production")  # held for its tier since the read
    _ready(store, "served")
    for name in ("moved", "refused", "stale", "removed", "held", "served"):
        _due_op(store, name, "errors", 900)
    written = len(store.specs)
    await worker.run_pass()
    assert t.calls == [("served", "errors")]
    # Still due, they are left alone on the next pass too.
    await worker.run_pass()
    assert t.calls == [("served", "errors")] and len(store.specs) == written + 1
    assert told.failures == []


async def test_an_org_that_takes_no_work_is_not_probed(
    store: Store, target: tuple[Target, Told], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check of each registration's org, past the read: a cell may refuse an org the
    refused list leaves in, or shut its gate during the pass."""
    t, _ = target
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: org != "acme")
    _ready(store, "events")
    _due_op(store, "events", "errors", 900)
    written = len(store.specs)
    out = await worker.run_pass()
    assert t.calls == [] and out["probed"] == 0 and len(store.specs) == written


async def test_one_probe_raising_leaves_the_others_probed(
    store: Store, target: tuple[Target, Told]
) -> None:
    t, told = target
    t.answers["broken"] = RuntimeError("the connection was reset")
    t.answers["faulty"] = KeyError("class")
    # An approval dropped it since the read: no outcome, and no failure of the pass.
    t.answers["gone"] = LookupError("no such approved live operation")
    _ready(store, "events")
    for n, op_id in enumerate(("broken", "faulty", "gone", "errors")):
        _due_op(store, "events", op_id, 900 - n)
    out = await worker.run_pass()
    assert [op for _, op in t.calls] == ["broken", "faulty", "gone", "errors"]
    assert told.failures == ["RuntimeError", "KeyError"] and out["probed"] == 1


async def test_a_lookup_error_past_the_call_is_a_failure(
    store: Store, target: tuple[Target, Told], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the call's own bare LookupError says an approval dropped the operation."""
    _, told = target

    async def write_probe(*_: Any, **__: Any) -> bool:
        raise LookupError("a context value is not set")

    monkeypatch.setattr(cards, "write_probe", write_probe)
    _ready(store, "events")
    _due_op(store, "events", "errors", 900)
    out = await worker.run_pass()
    assert told.failures == ["LookupError"] and out["probed"] == 0


@pytest.mark.parametrize("read", ["probes_due", "failing_count"])
async def test_a_failed_probe_read_leaves_the_rechecks_to_run(
    store: Store, target: tuple[Target, Told], monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    _, told = target

    async def unread(*_: Any, **__: Any) -> Any:
        raise ConnectionError("the store did not answer")

    async def recheck(org: str, ns: str, name: str, *, notify: bool) -> dict[str, Any]:
        rechecked.append(name)
        return {"check_state": "ready"}

    rechecked: list[str] = []
    monkeypatch.setattr(spec_store, read, unread)
    monkeypatch.setattr(worker.sources_app, "recheck", recheck)
    store.seed(source_name="rechecked", source_id="src-rechecked", checked_at=datetime(2000, 1, 1))
    out = await worker.run_pass()
    assert rechecked == ["rechecked"] and out["checked"] == 1
    # The gauge is left to go stale.
    assert told.failures == ["ConnectionError"] and told.gauge == []


async def test_a_transient_outcome_writes_nothing(
    store: Store, target: tuple[Target, Told]
) -> None:
    t, _ = target
    t.answers["errors"] = _answer("unavailable", "breaker_open")
    _ready(store, "events")
    _due_op(store, "events", "errors", 900, probe_state="failing", consecutive_failures=2)
    written = len(store.specs)
    out = await worker.run_pass()
    assert t.calls == [("events", "errors")] and out["probed"] == 0
    assert len(store.specs) == written


async def test_a_pass_deadline_cancels_the_probes(
    store: Store, target: tuple[Target, Told]
) -> None:
    t, _ = target
    t.delay_s = 30.0
    _ready(store, "events")
    _ready(store, "orders")
    _due_op(store, "events", "errors", 900)
    _due_op(store, "orders", "daily", 900)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.2):
            await worker.run_pass()
    assert t.cancelled == 2 and len(t.calls) == 2


async def test_a_probe_is_bounded_by_the_lower_of_its_limits(
    store: Store, target: tuple[Target, Told]
) -> None:
    t, _ = target
    _ready(store, "slow", limits_json=json.dumps({"max_execution_s": 600}))
    _ready(store, "quick", limits_json=json.dumps({"max_execution_s": 5}))
    _due_op(store, "slow", "errors", 900)
    _due_op(store, "quick", "errors", 800)
    await worker.run_pass()
    slow, quick = t.bounds
    assert worker.PROBE_RUN_S - 1 < slow <= worker.PROBE_RUN_S
    assert 4 < quick <= 5


async def test_operations_turned_failing_in_a_pass_are_named_in_one_notice(
    store: Store, target: tuple[Target, Told], audited: list[tuple[str, dict[str, Any]]]
) -> None:
    t, told = target
    t.answers = {"errors": _UNKNOWN, "recent": _answer("cut_off", "deadline")}
    _ready(store, "events")
    _due_op(store, "events", "errors", 900)
    _due_op(store, "events", "recent", 800)
    _due_op(store, "events", "daily", 700)
    out = await worker.run_pass()
    assert (out["probed"], out["probe_failing"]) == (3, 2)
    assert _probe_states(store) == {
        ("events", "errors"): ("failing", 1),
        ("events", "recent"): ("failing", 1),
        ("events", "daily"): ("ok", 0),
    }
    [notice] = told.notices
    assert (notice.event, notice.inbox) == ("live.operation.probe_failing", "live-notices")
    failed = [
        {"operation": "errors", "reason": "upstream_error:unknown_identifier"},
        {"operation": "recent", "reason": "deadline"},
    ]
    assert notice.payload == {"namespace": "team", "source": "events", "operations": failed}
    assert notice.note.startswith(
        "Live source events in team: operations failed their golden-parameter probe "
        "(errors: upstream_error:unknown_identifier, recent: deadline)."
    )
    # The operation that stayed ok changed nothing to audit.
    by_event = Counter(event for event, _ in audited)
    assert by_event == {"live.probe": 2, "live.source.notice": 1}
    assert told.gauge == [2]

    # An interval later, the failing operations are counted and named again with a third
    # that turned failing, under the same event id: the inbox keeps one a day. Only the
    # turn is audited.
    t.answers["daily"] = _UNKNOWN
    for r in store.specs:
        r["probed_at"] -= timedelta(seconds=600)
    await worker.run_pass()
    assert _probe_states(store)[("events", "errors")] == ("failing", 2)
    first, again = told.notices
    assert [o["operation"] for o in again.payload["operations"]] == ["errors", "recent", "daily"]
    assert inbox_notices.event_id(again) == inbox_notices.event_id(first)
    assert Counter(event for event, _ in audited) == {"live.probe": 3, "live.source.notice": 2}
    # Failing alike once more: named under the same event id, and nothing audited.
    for r in store.specs:
        r["probed_at"] -= timedelta(seconds=600)
    await worker.run_pass()
    assert {inbox_notices.event_id(n) for n in told.notices} == {inbox_notices.event_id(first)}
    assert len(told.notices) == 3 and len(audited) == 5


@pytest.mark.parametrize("lost_by", ["stop", "unread_inbox"])
async def test_a_notice_lost_in_its_pass_goes_out_with_a_later_one(
    store: Store, target: tuple[Target, Told], monkeypatch: pytest.MonkeyPatch, lost_by: str
) -> None:
    t, told = target
    t.answers["first"] = _UNKNOWN
    _ready(store, "events")
    _due_op(store, "events", "first", 900)
    _due_op(store, "events", "second", 800)
    if lost_by == "stop":
        stops = iter([False, True])  # stopped after the failing probe was stored

        def check_stop() -> None:
            if next(stops, False):
                raise pass_context.PassStopped

        monkeypatch.setattr(pass_context, "check_stop", check_stop)
        with pytest.raises(pass_context.PassStopped):
            await worker.run_pass()
    else:
        unread = iter([ConnectionError("the store did not answer")])

        async def reminder_inbox(org: str, ns: str) -> str:
            if (e := next(unread, None)) is not None:
                raise e
            return "live-notices"

        monkeypatch.setattr(reminders, "reminder_inbox", reminder_inbox)
        await worker.run_pass()
        assert told.failures == ["ConnectionError"]
    assert _probe_states(store)[("events", "first")] == ("failing", 1) and told.notices == []
    # The next probe finds it failing still, and the owners are told.
    for r in store.specs:
        r["probed_at"] -= timedelta(seconds=600)
    await worker.run_pass()
    [notice] = told.notices
    assert notice.payload["operations"] == [
        {"operation": "first", "reason": "upstream_error:unknown_identifier"}
    ]


async def test_two_registrations_of_one_namespace_both_write(
    store: Store, target: tuple[Target, Told], monkeypatch: pytest.MonkeyPatch
) -> None:
    t, _ = target
    write = registrations.write

    async def slow_write(*args: Any, **kw: Any) -> None:
        await asyncio.sleep(0.05)  # holds the namespace's claim a while
        await write(*args, **kw)

    monkeypatch.setattr(registrations, "write", slow_write)
    _ready(store, "events")
    _ready(store, "orders")
    _due_op(store, "events", "errors", 900)
    _due_op(store, "orders", "daily", 900)
    out = await worker.run_pass()
    assert out["probed"] == 2 and len(t.calls) == 2
    assert {k for k, (s, _) in _probe_states(store).items() if s == "ok"} == {
        ("events", "errors"),
        ("orders", "daily"),
    }


async def test_one_unreadable_registration_leaves_the_others_probed_and_rechecked(
    store: Store, target: tuple[Target, Told], monkeypatch: pytest.MonkeyPatch
) -> None:
    t, told = target
    for name in ("first", "broken", "third"):
        _ready(store, name)
        _due_op(store, name, "errors", 900)
    store.seed(source_name="rechecked", source_id="src-rechecked", checked_at=datetime(2000, 1, 1))
    row = registrations.row
    rechecked: list[str] = []

    async def unreadable(org: str, ns: str, name: str, **kw: Any) -> Any:
        if name == "broken" and not kw.get("fresh"):
            raise ConnectionError("the store did not answer")
        return await row(org, ns, name, **kw)

    async def recheck(org: str, ns: str, name: str, *, notify: bool) -> dict[str, Any]:
        rechecked.append(name)
        return {"check_state": "ready"}

    monkeypatch.setattr(registrations, "row", unreadable)
    monkeypatch.setattr(worker.sources_app, "recheck", recheck)
    out = await worker.run_pass()
    assert sorted(t.calls) == [("first", "errors"), ("third", "errors")]
    assert told.failures == ["ConnectionError"]
    assert rechecked == ["rechecked"] and out["checked"] == 1


async def test_a_stop_during_probes_reaches_the_supervisor_as_pass_stopped(
    store: Store, target: tuple[Target, Told], monkeypatch: pytest.MonkeyPatch
) -> None:
    t, _ = target
    _ready(store, "events")
    for n, op_id in enumerate(("first", "second", "third")):
        _due_op(store, "events", op_id, 900 - n)
    store.seed(source_name="rechecked", source_id="src-rechecked", checked_at=datetime(2000, 1, 1))
    stops = iter([False, True])

    def check_stop() -> None:
        if next(stops, True):
            raise pass_context.PassStopped

    rechecked: list[str] = []

    async def recheck(*args: Any, **kw: Any) -> None:
        rechecked.append(args[2])

    monkeypatch.setattr(pass_context, "check_stop", check_stop)
    monkeypatch.setattr(worker.sources_app, "recheck", recheck)
    with pytest.raises(pass_context.PassStopped):  # itself, never a group
        await worker.run_pass()
    assert t.calls == [("events", "first")] and rechecked == []

    # Under the supervisor, the stopped pass is recorded as cut.
    stops = iter([False, True])

    class Status:
        def __init__(self) -> None:
            self.inserts: list[dict[str, Any]] = []

        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            self.inserts.extend(rows)

        async def query_one(self, *_: Any, **__: Any) -> dict[str, Any]:
            return {}

        async def query_all(self, *_: Any, **__: Any) -> list[Any]:
            return []

    status = Status()
    status_store.reset_for_tests(client=status)
    wstatus.get_registry().reset()
    try:
        supervisor = sup.WorkerSupervisor()
        spec = WorkerSpec("live_registration_check", 1.0, worker.run_pass, max_pass_seconds=60)
        task = asyncio.create_task(supervisor._supervise(spec))
        await asyncio.sleep(0.3)
        supervisor._stopping.set()
        await asyncio.wait_for(task, timeout=2)
        await status_store.flush()
    finally:
        status_store.reset_for_tests()
        wstatus.get_registry().reset()
    rows = [r for r in status.inserts if r["worker"] == "live_registration_check"]
    assert rows and rows[0]["status"] == "cancelled"
    assert rechecked == []


async def test_a_pass_leaves_no_result_bytes_held(
    store: Store, audited: list[tuple[str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the real service call: each probe's rows are held under its own lease and
    given back when it returns."""
    op = Operation(
        id="errors",
        kind="query",
        title="Errors",
        description="Errors by service.",
        columns=(("day", "Date"),),
    )
    reserved: list[int] = []

    async def rows(leg: Leg, ctx: LegContext, /) -> EngineAnswer:
        await upstream_draw.draw()
        builder = jsonrows.TableBuilder(
            op.columns,
            fields=None,
            max_bytes=1 << 20,
            max_rows=None,
            reserve=broker.reserve_result_bytes,
        )
        builder.add(["2026-01-01"])
        reserved.append(broker._RESULTS.reserved)
        table = builder.build(exact=True)
        return EngineAnswer(
            table=table, bytes=builder.bytes, stats=LegStats(elapsed_ms=1, upstream_calls=1)
        )

    async def active_spec(reg: Registration) -> Spec:
        return Spec(reg.active_spec, reg.namespace, reg.source_name, {op.id: op})

    async def probes_due(due_s: int, **_: Any) -> list[DueOp]:
        return [DueOp("acme", "team", "events", "d1", op)]

    async def nothing_refused() -> list[str]:
        return []

    async def none(**_: Any) -> int:
        return 0

    audit_rows(monkeypatch)
    monkeypatch.setattr(registrations, "active_spec", active_spec)
    monkeypatch.setattr(engines, "adapter", lambda e: SimpleNamespace(runner=rows))
    monkeypatch.setattr(spec_store, "probes_due", probes_due)
    monkeypatch.setattr(spec_store, "failing_count", none)
    monkeypatch.setattr(org_registry, "work_refused", nothing_refused)
    _ready(store, "events")
    _due_op(store, "events", "errors", 900)
    out = await worker.run_pass()
    assert out["probed"] == 1 and reserved and reserved[0] > 0
    assert broker._RESULTS.reserved == 0
    assert _probe_states(store)[("events", "errors")] == ("ok", 0)
