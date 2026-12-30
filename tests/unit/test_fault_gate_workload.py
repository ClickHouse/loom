"""The fault gate's client (scripts/gates/testsupport/fault_gate/workload.py): the token
each request carries, what an answer says when none came, how long its search check waits
for a write, which writes an erasure stops, and that the admin org is placed before it
creates an org."""

from __future__ import annotations

import asyncio
import json
import math
import os
import subprocess
import sys
import time
from collections.abc import Collection
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from scripts.gates import fault_gate
from scripts.gates.testsupport.fault_gate import oracle, rungs, schedule, workload
from scripts.gates.testsupport.fault_gate.deployment import (
    ROOT,
    GateError,
    PostgresDeployment,
    ReplicatedDeployment,
)
from scripts.gates.testsupport.fault_gate.faults import Runner
from scripts.gates.testsupport.fault_gate.hosted import HostedRunner
from scripts.gates.testsupport.fault_gate.oracle import Erasure, Write
from scripts.gates.testsupport.fault_gate.schedule import WRITE_OPS, Op
from scripts.gates.testsupport.fault_gate.workload import (
    Answer,
    Client,
    Tokens,
    Workload,
    refused_for_good,
)
from server.erasure.domain.failure_reason import REPLAY_PENDING_REASON
from tests.unit.clock_fake import ManualClock, idle_time

# Refusals the server says may pass: a busy process, and a reach check a store did not answer.
_REFUSALS = pytest.mark.parametrize(
    "refusal",
    [Answer(503, None, "OVERLOADED"), Answer(403, None, "AUTH_INSUFFICIENT", retryable=True)],
    ids=("busy", "reach unread"),
)


def test_the_first_request_gets_a_token_on_a_host_booted_minutes_ago(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The monotonic clock counts from boot: on a fresh runner it is below the renewal
    age, and a key with no token yet is still minted, not answered empty."""
    monkeypatch.setattr(time, "monotonic", lambda: 30.0)
    tokens = Tokens()
    token = tokens.get("fg-a", admin=True)
    assert token.count(".") == 2
    assert tokens.get("fg-a", admin=True) == token
    assert tokens.get("fg-a") not in ("", token)
    # A write that declares outside content is refused with a token that read another
    # namespace, so the readers' token writes nothing and each namespace has a writer's.
    writers = {tokens.get("fg-a", writes_in=ns) for ns in ("ns-1", "ns-2")}
    assert len(writers | {tokens.get("fg-a"), token}) == 4


@pytest.mark.parametrize(
    "error", [httpx.ConnectError, httpx.PoolTimeout, httpx.ReadError, httpx.ReadTimeout]
)
async def test_an_answer_that_never_came_names_the_client_exception(
    error: type[httpx.TransportError],
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise error("refused")

    client = Client(Tokens())
    client.http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    answer = await client.call("http://cell", "memory.set", {}, org="fg-a")
    await client.close()
    assert answer.unknown
    assert answer.unsent == (error in (httpx.ConnectError, httpx.PoolTimeout))
    assert answer.timed_out == (error is httpx.ReadTimeout)
    assert str(answer) == f"0 CONNECTION ({error.__name__}: refused)"
    assert str(Answer(503, None, "BACKEND_UNAVAILABLE")) == "503 BACKEND_UNAVAILABLE"


async def test_the_workload_declares_session_protection_on_every_request() -> None:
    """A deployment that had mirrored sources on, as the leakage phase leaves it, refuses
    session content without the declaration."""
    client = Client(Tokens())
    request = client.http.build_request("POST", "http://cell/v1/memory.set")
    await client.close()
    assert request.headers["X-Loom-Session-Protection"] == "v1"


@pytest.mark.parametrize(
    ("a", "given_up", "lost", "for_good"),
    [
        (Answer(0, None, unknown=True, timed_out=True), True, True, False),
        # A connection a kill cut: no process is left to land it.
        (Answer(0, None, unknown=True), False, True, False),
        (Answer(0, None, unknown=True, unsent=True), False, False, False),
        (Answer(504, None), True, True, False),
        (Answer(504, None, "REQUEST_DEADLINE"), False, True, False),
        (Answer(500, None), False, True, False),
        (Answer(503, None), False, False, False),
        (Answer(503, None, unknown=True), False, True, False),
        (Answer(429, None), False, False, False),
        (Answer(403, None, retryable=True), False, False, False),
        (Answer(403, None), False, False, True),
        (Answer(200, {}), False, False, False),
    ],
)
def test_what_an_answer_leaves_open(a: Answer, given_up: bool, lost: bool, for_good: bool) -> None:
    assert (a.given_up, a.lost, refused_for_good(a)) == (given_up, lost, for_good)


async def test_an_answer_keeps_what_the_server_says_of_a_retry() -> None:
    """A 403 of a check that could not run may pass later; one that ran is final."""
    said = [{"code": "AUTH_INSUFFICIENT", "retryable": True}, {"code": "AUTH_INSUFFICIENT"}]
    answers = iter(said)
    client = Client(Tokens())
    client.http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(403, json={"detail": next(answers)}))
    )
    got = [await client.call("http://cell", "erasure.request", {}, org="fg-a") for _ in said]
    await client.close()
    assert [a.retryable for a in got] == [True, False]


async def test_the_search_check_gives_a_pending_write_the_orphan_scans_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A fault can lose the step that stores a pending write's search document, which the
    orphan scan then finds: such a write has 180 s, one answered with its verdict 60 s. The
    many that wait for the scan leave the others their turns."""
    clock = ManualClock()
    monkeypatch.setattr(workload, "time", SimpleNamespace(monotonic=clock.monotonic))
    # The verdict each write answered and the second a search first finds it.
    writes = [("pending", 110.0)] * 40 + [("clear", 10.0)] * 40
    writes += [("pending", math.inf), ("clear", 110.0)]
    load = Workload(7, {"A": "http://a"}, tmp_path)
    found_at: dict[str, float] = {}
    for n, (verdict, at) in enumerate(writes):
        w = Write(n, "memory.set", "fg-a", "ns-1", f"k-{n}", f"fg:fg-a:{n}", version=1)
        w.verdict = verdict
        load.ledger.writes.append(w)
        found_at[w.sentinel] = at

    refused: set[str] = set()

    async def search(_url: str, _op: str, body: dict[str, Any], **_: Any) -> Answer:
        await asyncio.sleep(0.01)
        if body["query"] not in refused:  # says nothing of the row, so it is asked again
            refused.add(body["query"])
            return Answer(503, None, "OVERLOADED")
        found = clock.t >= found_at[body["query"]]
        return Answer(200, {"results": [{"content_excerpt": body["query"]}] if found else []})

    monkeypatch.setattr(load.client, "call", search)
    with idle_time(asyncio.get_running_loop(), clock):
        missed = await load.visibility([], set())
    await load.client.close()
    assert sorted(missed) == [
        "request 80 (fg-a/ns-1/k-80) not found by search in 180 s",
        "request 81 (fg-a/ns-1/k-81) not found by search in 60 s",
    ]


@pytest.mark.parametrize(
    ("answered", "found_at", "line"),
    [
        # Never answered, and answered once: the refusals after it are no search that missed.
        ((), math.inf, "searches refused for 120 s: 503 OVERLOADED"),
        ((0,), math.inf, "searches refused for 120 s: 503 OVERLOADED"),
        # Answered from 100 s on: the row has 60 s from there.
        (range(100, 1000), 155.0, ""),
        (range(100, 1000), 170.0, "not found by search in 60 s"),
    ],
)
async def test_a_refused_search_is_told_from_a_row_not_found(
    answered: Collection[int],
    found_at: float,
    line: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """It is one line of the report, so what the oracle found before stays in it."""
    clock = ManualClock()
    monkeypatch.setattr(workload, "time", SimpleNamespace(monotonic=clock.monotonic))
    load = Workload(7, {"A": "http://a"}, tmp_path)
    load.ledger.writes.append(
        Write(1, "memory.set", "fg-a", "ns-1", "k", "fg:fg-a:1", version=1, verdict="clear")
    )

    async def search(*_: Any, **__: Any) -> Answer:
        if int(clock.t - start) not in answered:
            return Answer(503, None, "OVERLOADED")
        found = clock.t - start >= found_at
        return Answer(200, {"results": [{"content_excerpt": "fg:fg-a:1"}] if found else []})

    start = clock.t
    monkeypatch.setattr(load.client, "call", search)
    with idle_time(asyncio.get_running_loop(), clock):
        missed = await load.visibility([], set())
    await load.client.close()
    assert missed == ([f"request 1 (fg-a/ns-1/k) {line}"] if line else [])


@pytest.mark.parametrize("name", [name for name, _ in WRITE_OPS])
async def test_a_quiet_erasure_stops_a_write_when_it_holds_what_the_write_stores(
    name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A writer stops for a quiet erasure exactly when the erasure holds the write it would
    store, at the scope the write is stored under rather than the op's."""
    load = Workload(7, {"A": "http://a"}, tmp_path)

    async def answer(*_: Any, **__: Any) -> Answer:
        return Answer(200, {})

    monkeypatch.setattr(load.client, "call", answer)
    op = Op(name, "fg-a", "ns-1", "u-1", "s-1", "k-1")
    await load.write(op)
    await load.client.close()
    stored = list(load.ledger.writes)
    assert stored
    session = json.dumps({"namespace": "ns-1", "session_id": "s-1"})
    for scope, value in [("user_id", "u-1"), ("namespace", "ns-1"), ("session", session)]:
        erasure = Erasure(1, scope, "fg-a", value, math.inf)
        load.ledger.erasures[:] = [erasure]
        assert {erasure.holds(w) for w in stored} == {load.blocked(op)}, scope


async def test_a_failed_erasure_is_followed_until_recovery_ends_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recovery worker resumes a saga that failed at a step, so only one it abandoned or
    never takes is at its end."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    answers: list[dict[str, Any]] = []

    async def call(*_: Any, **__: Any) -> Answer:
        return Answer(200, answers.pop(0))

    async def now(_: float) -> None:
        return None

    monkeypatch.setattr(load.client, "call", call)
    monkeypatch.setattr(asyncio, "sleep", now)
    failed = {"status": "failed", "failure_reason": "memory.tombstone: OVERLOADED: busy"}
    for last, state in (
        ({"status": "completed", "census": {"loom.memory": 0}}, "completed"),
        ({"status": "failed", "failure_reason": "max_attempts (5) exceeded"}, "failed"),
        ({"status": "failed", "failure_reason": REPLAY_PENDING_REASON}, "failed"),
    ):
        answers[:] = [failed, {"status": "in_progress"}, last]
        e = Erasure(1, "user_id", "fg-a", "u", 0.0, ref="e-1")
        await load.follow(e)
        assert (e.state, answers, e.open()) == (state, [], False)


async def test_the_ledger_keeps_what_an_answer_leaves_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    load = Workload(7, {"A": "http://a"}, tmp_path)
    answers = [Answer(0, None, unknown=True, timed_out=True), Answer(0, None, unknown=True)]
    answers += [Answer(503, None, "OVERLOADED"), Answer(200, {})]

    async def answer(*_: Any, **__: Any) -> Answer:
        return answers[len(load.ledger.writes)]

    monkeypatch.setattr(load.client, "call", answer)
    for _ in answers:
        await load.write(Op("knowledge.upsert", "fg-a", "ns-1", "u-1", "s-1", "k-1"))
    await load.client.close()
    kept = [(w.given_up, w.lost) for w in load.ledger.writes]
    assert kept == [(True, True), (False, True), (False, False), (False, False)]


@pytest.mark.parametrize("name", ["memory.set", "memory.bulk_set", "knowledge.upsert"])
async def test_a_write_declares_outside_content_under_its_namespaces_token(
    name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A bot's write that declares nothing after reading nothing is refused
    `derivation_required`, so without this the run writes nothing it can lose."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    sent: list[tuple[dict[str, Any], dict[str, Any]]] = []

    async def answer(_url: str, _op: str, body: dict[str, Any], **kw: Any) -> Answer:
        sent.append((body, kw))
        return Answer(200, {"version": 1, "memory_id": "m-1"})

    monkeypatch.setattr(load.client, "call", answer)
    op = Op(name, "fg-a", "ns-1", "u-1", "s-1", "k-1")
    await load.write(op)
    await load.client.close()
    assert sent
    for body, kw in sent:
        assert kw["writes_in"] == "ns-1"
        assert all(e["labels"] == [] for e in body.get("entries", [body]))


@_REFUSALS
@pytest.mark.parametrize(("registered", "sends"), [(False, 2), (True, 1)])
async def test_an_erasure_refused_before_it_registered_is_sent_again(
    refusal: Answer,
    registered: bool,
    sends: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A busy server answers 503 before the saga's row exists, and one that could not read
    the caller's reach a 403 it marks retryable; the cut is the send the server took. A
    refusal after the row exists is followed, not sent again."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    asked: list[str] = []

    async def call(_url: str, op: str, _body: Any, **_: Any) -> Answer:
        asked.append(op)
        done = {"erasure_id": "e-1", "status": "completed", "requested_at": "2026-01-01T00:00:09Z"}
        if op == "erasure.list":
            rows = [{**done, "reference": "fg-1"}] if registered else []
            return Answer(200, {"results": rows})
        if op == "erasure.request" and asked.count(op) == 1:
            return refusal
        return Answer(200, {**done, "requested_at": "2026-01-01T00:00:09.700000Z"})

    monkeypatch.setattr(load.client, "call", call)
    with idle_time(asyncio.get_running_loop(), ManualClock()):
        e = await load.erase("user_id", "fg-a", "u-1")
    await load.client.close()
    assert asked.count("erasure.request") == sends
    assert e.state == "completed" and e.t_done is not None and e.t_send <= e.t_done
    assert [o["answer"] for o in load.ledger.other] == [str(refusal)]
    # Registered in the second the server says, also when the request's own answer was lost.
    assert e.accepted == datetime(2026, 1, 1, 0, 0, 9, tzinfo=UTC).timestamp()


@pytest.mark.parametrize(
    "last", [Answer(0, None, "CONNECTION", unknown=True), Answer(503, None, "BACKEND_UNAVAILABLE")]
)
async def test_the_last_request_may_have_its_saga_though_it_was_refused(
    last: Answer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Refused would say its scope was never erased, while the saga goes on. A list that
    does not answer yet says nothing, so it is asked again."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    done = {"erasure_id": "e-1", "status": "completed"}
    lists = 0

    async def call(_url: str, op: str, _body: Any, **_: Any) -> Answer:
        nonlocal lists
        if op == "erasure.request":
            return last
        lists += op == "erasure.list"
        if lists < 10:
            return Answer(503, None, "OVERLOADED")
        return Answer(200, {"results": [{**done, "reference": "fg-1"}], **done})

    monkeypatch.setattr(load.client, "call", call)
    monkeypatch.setattr(workload, "TAKEN_S", 0.0)
    with idle_time(asyncio.get_running_loop(), ManualClock()):
        e = await load.erase("user_id", "fg-a", "u-1")
    await load.client.close()
    assert (e.state, e.ref) == ("completed", "e-1")


@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.parametrize(
    "lost", [Answer(0, None, "CONNECTION", unknown=True), Answer(504, None, "BACKEND_TIMEOUT")]
)
async def test_a_request_refused_for_good_after_a_lost_answer_may_have_a_saga(
    lost: Answer, registered: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The first send's row can come after the second send, which the server then refuses
    for what the first saga did. With no row the refusal stands, and nothing is sent again."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    clock = ManualClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    sends = [lost, Answer(409, None, "PREVIEW_STALE")]
    done = {"erasure_id": "e-1", "status": "completed"}

    async def call(_url: str, op: str, _body: Any, **_: Any) -> Answer:
        if op == "erasure.request":
            return sends.pop(0)
        rows = [{**done, "reference": "fg-1"}] if registered and not sends else []
        return Answer(200, {"results": rows, **done})

    monkeypatch.setattr(load.client, "call", call)
    with idle_time(asyncio.get_running_loop(), clock):
        e = await load.erase("user_id", "fg-a", "u-1")
    await load.client.close()
    assert not sends
    assert (e.state, e.ref) == (("completed", "e-1") if registered else ("refused", ""))


@pytest.mark.parametrize(("took", "cut"), [(3.4, 0.0), (20.6, 20.5), (0.0, 0.0)])
@pytest.mark.parametrize("answered", [True, False])
async def test_the_cut_is_the_send_the_saga_answers(
    took: float, cut: float, answered: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A write between the first send's saga and a second send may survive it, so a later cut
    would report it. The server's time of the saga is rounded down to a second."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    clock = ManualClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    now = 0.0
    sends = 0
    saga = {
        "erasure_id": "e-1",
        "status": "completed",
        "requested_at": (start + timedelta(seconds=int(took))).isoformat(),
    }
    monkeypatch.setattr(time, "time", lambda: start.timestamp() + now)

    async def call(_url: str, op: str, _body: Any, **_: Any) -> Answer:
        nonlocal now, sends
        if op == "erasure.list":
            rows = [{**saga, "reference": "fg-1"}] if sends == 2 else []
            return Answer(200, {"results": rows})
        if op != "erasure.request":
            return Answer(200, saga)
        sends += 1
        now = 20.5
        if sends == 2 and answered:
            return Answer(200, saga)
        return Answer(0, None, "CONNECTION", unknown=True)

    monkeypatch.setattr(load.client, "call", call)
    with idle_time(asyncio.get_running_loop(), clock):
        e = await load.erase("user_id", "fg-a", "u-1")
    await load.client.close()
    assert sends == 2
    assert e.t_send == start.timestamp() + cut


@_REFUSALS
async def test_a_refused_speaker_preview_is_sent_again(
    refusal: Answer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A person's erasure is built from it. A refusal for what it says ends the erasure."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    answers = [refusal, refusal, Answer(422, None, "VALIDATION_FAILED")]

    async def call(_url: str, _op: str, _body: Any, **_: Any) -> Answer:
        return answers.pop(0)

    monkeypatch.setattr(load.client, "call", call)
    with idle_time(asyncio.get_running_loop(), ManualClock()):
        with pytest.raises(RuntimeError, match="VALIDATION_FAILED"):
            await load.erase("speaker", "fg-a", "meeting")
    await load.client.close()
    assert not answers


async def test_an_erasure_is_not_sent_again_until_the_list_says_it_is_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A refused list says nothing of the row: a second send could register a second saga."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    asked: list[str] = []

    async def call(_url: str, op: str, _body: Any, **_: Any) -> Answer:
        asked.append(op)
        if asked.count("erasure.list") < 3:
            return Answer(503, None, "OVERLOADED")
        if op == "erasure.list":
            return Answer(200, {"results": []})
        return Answer(200, {"erasure_id": "e-1", "status": "completed"})

    monkeypatch.setattr(load.client, "call", call)
    with idle_time(asyncio.get_running_loop(), ManualClock()):
        await load.erase("user_id", "fg-a", "u-1")
    await load.client.close()
    assert asked == ["erasure.request", *["erasure.list"] * 3, "erasure.request"]


@pytest.mark.parametrize(
    ("answer", "listed"),
    [
        (Answer(503, None, "OVERLOADED"), 200),
        (Answer(503, None, "OVERLOADED"), 503),
        (Answer(422, None, "VALIDATION_FAILED"), 503),
    ],
)
async def test_an_erasure_no_server_took_ends_refused(
    answer: Answer, listed: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No saga will end for it, so nothing waits for one, and I2 says what refused it."""
    load = Workload(7, {"A": "http://a"}, tmp_path)

    async def call(_url: str, op: str, _body: Any, **_: Any) -> Answer:
        return Answer(listed, {"results": []}) if op == "erasure.list" else answer

    monkeypatch.setattr(load.client, "call", call)
    monkeypatch.setattr(workload, "RESEND_S", 0.0)
    monkeypatch.setattr(workload, "TAKEN_S", 0.0)
    with idle_time(asyncio.get_running_loop(), ManualClock()):
        e = await load.erase("user_id", "fg-a", "u-1")
        with pytest.raises(RuntimeError, match=answer.code):
            await load.erase("speaker", "fg-a", "meeting")
    await load.client.close()
    speaker = load.ledger.erasures[-1]
    assert (e.state, speaker.state) == ("refused", "refused")
    assert e.accepted is None and answer.code in e.failure_reason
    assert answer.code in speaker.failure_reason and speaker.asked


@pytest.mark.parametrize(
    ("unsent", "row_after", "lists", "sends"),
    # Never sent; the saga's row late; and none, as for a server killed before it wrote one.
    [(True, math.inf, 1, 2), (False, 6.0, 3, 1), (False, math.inf, 5, 2)],
)
async def test_an_erasure_request_with_no_answer(
    unsent: bool,
    row_after: float,
    lists: int,
    sends: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A request no connection carried is sent again at once. One that may have arrived has
    LOST_S to show its saga's row, and is followed if it does."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    clock = ManualClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    started = clock.monotonic()
    asked: list[str] = []

    async def call(_url: str, op: str, _body: Any, **_: Any) -> Answer:
        asked.append(op)
        done = {"erasure_id": "e-1", "status": "completed"}
        if op == "erasure.list":
            row = clock.monotonic() >= started + row_after
            return Answer(200, {"results": [{**done, "reference": "fg-1"}] if row else []})
        if op == "erasure.request" and asked.count(op) == 1:
            return Answer(0, None, "CONNECTION", unknown=True, error="gone", unsent=unsent)
        return Answer(200, done)

    monkeypatch.setattr(load.client, "call", call)
    with idle_time(asyncio.get_running_loop(), clock):
        e = await load.erase("user_id", "fg-a", "u-1")
    await load.client.close()
    assert (asked.count("erasure.list"), asked.count("erasure.request")) == (lists, sends)
    assert e.state == "completed"


async def test_the_orgs_send_their_requests_in_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Sent together, a period's requests ask for more than the CPUs have, then for nothing."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    clock = ManualClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    sent: list[float] = []

    async def send(op: Op) -> None:
        sent.append(round(clock.monotonic() - started, 3))

    monkeypatch.setattr(load, "write", send)
    monkeypatch.setattr(load, "read", send)
    started = clock.monotonic()
    with idle_time(asyncio.get_running_loop(), clock):
        load.start()
        await asyncio.sleep(7.9)
        await load.stop()
    await load.client.close()
    assert sent == [n / 2 for n in range(16)]


def test_a_refused_erasure_covers_nothing() -> None:
    """It erased nothing, so the rows of its scope are no residue and their loss is a loss."""
    w = Write(1, "memory.set", "fg-a", "ns-1", "k", user_id="u-1", status=200, answered=1.0)
    e = Erasure(2, "user_id", "fg-a", "u-1", 5.0)
    assert e.covers(w)
    e.state = "refused"
    assert not e.covers(w) and not e.overlaps(replace(w, sent=6.0, answered=7.0))


@pytest.mark.parametrize("rung", [False, True], ids=("local", "hosted"))
async def test_the_scan_takes_no_scope_of_a_refused_erasure(
    rung: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The rows there were never erased, so its census would name them all as left behind."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    load.ledger.erasures = [
        Erasure(1, "user_id", "fg-a", "u-1", 1.0, state="completed"),
        Erasure(2, "namespace", "fg-b", "ns-2", 1.0, state="refused"),
    ]
    asked: list[dict[str, Any]] = []

    async def readback(
        _deleted: set[str], _judged: Any = None
    ) -> tuple[dict[Any, Any], dict[Any, Any]]:
        return {}, {}

    def child(_command: str, payload: dict[str, Any]) -> None:
        asked.append(payload)
        raise GateError("read no further")

    monkeypatch.setattr(load, "readback", readback)
    d = cast("Any", SimpleNamespace(child=child, ch_ports=(1, 2)))
    runner = HostedRunner(d, load, 7, rungs.RUNGS["1e8"]) if rung else Runner(d, load, 7)
    with pytest.raises(GateError, match="read no further"):
        await runner.oracle()
    await load.client.close()
    assert [e["id"] for e in asked[0]["erasures"]] == [1]


def test_a_contended_erasure_met_the_writes_open_while_its_saga_was(tmp_path: Path) -> None:
    """Not those a refused request saw: they met no saga."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    e = Erasure(1, "user_id", "fg-a", "u-1", 5.0, contended=True)
    write = Write(0, "memory.set", "fg-a", "ns-1", "k", user_id="u-1")
    for sent, answered, status in ((1, 2, 200), (4, 6, 200), (7, 8, 503), (12, 13, 200)):
        load.ledger.writes.append(replace(write, sent=sent, answered=answered, status=status))
    assert load.met(e) == {"acknowledged": 0, "not_acknowledged": 0, "open": 0}
    e.accepted = 5.0  # some time in the second from 5.0
    assert load.met(e) == {"acknowledged": 2, "not_acknowledged": 1, "open": 0}
    e.t_stop = 10.0
    assert load.met(e) == {"acknowledged": 1, "not_acknowledged": 1, "open": 0}


async def test_a_burst_is_spread_up_to_the_kill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Sent together a moment before it, every call would still be reading when the store
    dies, and the kill would cut no write. The step takes the burst's time itself, so the
    kill does not come sooner when the step before it ended late."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    clock = ManualClock()
    sent: list[tuple[float, str, str]] = []

    async def bulk_set(org: str, ns: str, _keys: list[str], *, server: str) -> None:
        sent.append((round(clock.monotonic() - started, 3), org, ns))

    monkeypatch.setattr(load, "bulk_set", bulk_set)
    runner = Runner(cast("Any", SimpleNamespace()), load, 7)
    started = clock.monotonic()
    with idle_time(asyncio.get_running_loop(), clock):
        await runner.bulk_burst(calls=4, entries=10, spread_s=schedule.BURST_S)
        ended = clock.monotonic() - started
        await asyncio.gather(*runner.background)
    await load.client.close()
    assert ended == pytest.approx(schedule.BURST_S)
    assert [at for at, _, _ in sent] == [n / 2 for n in range(12)]
    assert {(org, ns) for _, org, ns in sent} == {
        (org, ns) for org in load.orgs[:3] for ns in schedule.NAMESPACES
    }


@pytest.mark.parametrize(
    ("deployment", "second"), [(PostgresDeployment, "A"), (ReplicatedDeployment, "B")]
)
async def test_f4_sends_the_quiet_erasures_once_both_contended_sagas_are_registered(
    deployment: type, second: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The kill stops the contended scopes' writers, so a contended saga registered after it
    would run on a quiet scope. Under the Postgres authority a server runs its sagas one at a
    time, so the second goes to another."""
    load = Workload(7, {"A": "http://a", "B": "http://b"}, tmp_path)
    d = object.__new__(deployment)
    monkeypatch.setattr(d, "holder", lambda: "B", raising=False)
    runner = Runner(d, load, 7)
    steps: list[tuple[str, str]] = []
    writes: list[tuple[str, str]] = []

    def erase(scope: str, org: str, value: str, *, server: str, contended: bool = False) -> None:
        steps.append((f"send {scope} {org}", server))
        load.ledger.erasures.append(Erasure(len(steps), scope, org, value, 1.0, contended))

    async def listed(e: Erasure) -> dict[str, Any] | None:
        steps.append((f"list {e.scope_type} {e.org}", ""))
        # Refused once, then without the row, then with it.
        asks = len([1 for step, _ in steps if step == f"list {e.scope_type} {e.org}"])
        row = {"status": "in_progress", "requested_at": "2026-01-01T00:00:09Z"}
        return None if asks == 1 else {} if asks == 2 else row

    async def bulk_set(_org: str, ns: str, _keys: list[str], user: str, **_: str) -> None:
        writes.append((user, ns))

    monkeypatch.setattr(runner, "_erase", erase)
    monkeypatch.setattr(load, "listed", listed)
    monkeypatch.setattr(load, "bulk_set", bulk_set)
    with idle_time(asyncio.get_running_loop(), ManualClock()):
        await runner.erase_f4()
        await asyncio.gather(*runner.background)
    await load.client.close()
    contended = ["user_id fg-a", "namespace fg-a"]
    sends = [(f"send {contended[0]}", "B"), (f"send {contended[1]}", second)]
    lists = [(f"list {scope}", "") for scope in contended] * 3
    assert steps[:8] == sends + lists
    assert [server for _, server in steps[8:]] == ["B"] * 5
    # Each scope gets four writes at least once its saga is registered, and the user's reach
    # the namespace scope last.
    users = [ns for user, ns in writes if user == "u-1"]
    assert users[:4] == ["ns-2", "ns-3", "ns-4", "ns-1"]
    assert min(len(users), len(writes) - len(users)) >= 4


@pytest.mark.parametrize(
    ("holder", "report"),
    [
        ("B", []),
        ("C", ["F4.kill: B ran the erasures, C held the workers lease"]),
        ("", ["F4.kill: B ran the erasures, no server held the workers lease"]),
    ],
)
async def test_f4_kills_the_server_that_runs_the_erasures_wherever_the_lease_is(
    holder: str, report: list[str], tmp_path: Path
) -> None:
    load = Workload(7, {"A": "http://a", "B": "http://b"}, tmp_path)
    killed: list[str] = []
    d = SimpleNamespace(holder=lambda: holder, kill_server=killed.append)
    runner = Runner(cast("Any", d), load, 7)
    runner.killed_target = "B"
    await runner.kill_eraser()
    await load.client.close()
    assert killed == ["B"] and runner.report["unproven"] == report


async def test_the_report_tells_a_list_that_did_not_answer_from_no_saga(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    load = Workload(7, {"A": "http://a"}, tmp_path)
    runner = Runner(cast("Any", SimpleNamespace()), load, 7)
    for n, scope in enumerate(("user_id", "namespace")):
        load.ledger.erasures.append(Erasure(n, scope, "fg-a", "x", 1.0, contended=True))

    async def listed(e: Erasure) -> dict[str, Any] | None:
        return None if e.scope_type == "user_id" else {}

    monkeypatch.setattr(load, "listed", listed)
    with idle_time(asyncio.get_running_loop(), ManualClock()):
        await runner.report_contended()
    await load.client.close()
    facts = runner.report["faults"][runner.phase]
    assert facts["contended_sagas_at_kill"] == {"user_id": "unknown", "namespace": ""}


async def test_the_kill_waits_for_no_answer_and_the_sagas_status_is_read_after_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A list awaited before the kill gives a cut saga the time to finish. The dead server may
    get the list first, and then another one does."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    steps: list[str] = []
    deployment = SimpleNamespace(kill_server=lambda name: steps.append(f"kill {name}"))
    runner = Runner(cast("Any", deployment), load, 7)
    erasure = Erasure(1, "user_id", "fg-a", "x", 1.0, contended=True)
    load.ledger.erasures.append(erasure)

    async def listed(_: Erasure) -> dict[str, Any] | None:
        assert erasure.t_stop is not None
        steps.append("list")
        return None if steps.count("list") == 1 else {"status": "in_progress"}

    monkeypatch.setattr(load, "listed", listed)
    with idle_time(asyncio.get_running_loop(), ManualClock()):
        await runner.kill_server("B")
    await load.client.close()
    assert steps == ["kill B", "list", "list"]
    facts = runner.report["faults"][runner.phase]
    assert facts["contended_sagas_at_kill"] == {"user_id": "in_progress"}


async def test_a_contended_scopes_bulk_writes_stop_with_its_writers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    load = Workload(7, {"A": "http://a"}, tmp_path)
    runner = Runner(cast("Any", SimpleNamespace()), load, 7)
    erasure = Erasure(1, "namespace", "fg-a", "ns-1", 1.0, contended=True)
    load.ledger.erasures.append(erasure)
    sent = 0

    async def bulk_set(*_: Any, **__: Any) -> None:
        nonlocal sent
        sent += 1
        if sent == 2:
            runner.stop_contended()

    async def listed(_: Erasure) -> dict[str, Any]:
        return {"status": "in_progress", "requested_at": "2026-01-01T00:00:09Z"}

    monkeypatch.setattr(load, "listed", listed)
    monkeypatch.setattr(load, "bulk_set", bulk_set)
    with idle_time(asyncio.get_running_loop(), ManualClock()):
        await runner._contend("namespace", "fg-a", "ns-1")
    await load.client.close()
    assert sent == 2 and erasure.t_stop is not None


@pytest.mark.parametrize("calls", [schedule.PRELOAD, schedule.PRELOAD_PG])
async def test_the_preloads_calls_in_flight_go_to_different_namespaces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, calls: schedule.Preload
) -> None:
    """A call to a namespace whose earlier write is not published yet is refused under the
    Postgres authority."""
    load = Workload(7, {"A": "http://a"}, tmp_path, preload=calls)
    open_calls: list[tuple[str, str]] = []
    most = 0

    async def bulk_set(org: str, ns: str, keys: list[str]) -> Answer:
        nonlocal most
        assert (org, ns) not in open_calls and len(keys) == calls.entries
        open_calls.append((org, ns))
        most = max(most, len(open_calls))
        await asyncio.sleep(1.0)
        open_calls.remove((org, ns))
        return Answer(200, {})

    async def nothing(*_: Any) -> Answer:
        return Answer(200, {})

    monkeypatch.setattr(load, "bulk_set", bulk_set)
    monkeypatch.setattr(load, "write", nothing)
    monkeypatch.setattr(load, "_seed_quiet", nothing)
    with idle_time(asyncio.get_running_loop(), ManualClock()):
        await load.preload(24_000, 0, 0, lambda plan: ["uri"] * len(plan))
    await load.client.close()
    assert most == calls.calls


async def test_a_round_of_the_preload_does_not_pass_its_chunks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A round is a call an org, and a hosted rung has hundreds."""
    orgs = [f"o-{n}" for n in range(500)]
    load = Workload(7, {"A": "http://a"}, tmp_path, orgs=orgs)
    sent: list[int] = []
    placed: set[tuple[str, str]] = set()

    async def docs(org: str, ns: str, keys: list[str], _gate: Any) -> int:
        sent.append(len(keys))
        placed.add((org, ns))
        return len(keys) * workload.CHUNKS_PER_DOC

    async def nothing(*_: Any) -> Answer:
        return Answer(200, {})

    monkeypatch.setattr(load, "_docs", docs)
    monkeypatch.setattr(load, "_taken", nothing)
    monkeypatch.setattr(load, "_seed_quiet", nothing)
    monkeypatch.setattr(load, "_check_preload", lambda: None)
    out = await load.preload(0, 20_000, 0, lambda plan: ["uri"] * len(plan))
    await load.client.close()
    assert out["chunks"] == 20_000 and len(sent) == len(orgs)
    # Every org has documents in each namespace, whose names the orgs share.
    placed.clear()
    small = Workload(7, {"A": "http://a"}, tmp_path)
    for name in ("_docs", "_taken", "_seed_quiet", "_check_preload"):
        monkeypatch.setattr(small, name, getattr(load, name))
    await small.preload(0, 4_000, 0, lambda plan: ["uri"] * len(plan))
    await small.client.close()
    assert placed == {(o, ns) for o in small.orgs for ns in schedule.NAMESPACES}


@pytest.mark.parametrize(
    "refusal",
    [
        Answer(503, None, "OVERLOADED"),
        Answer(403, None, "AUTH_INSUFFICIENT", retryable=True),
        Answer(500, None, "INTERNAL_ERROR"),
    ],
    ids=("busy", "reach unread", "failed"),
)
@pytest.mark.parametrize("refusals", [2, 1_000])
async def test_the_preload_sends_a_call_the_servers_did_not_take_again(
    refusal: Answer, refusals: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A preload that stored nothing would leave nothing to lose, so it ends in a bound."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    asked = 0

    async def send() -> Answer:
        nonlocal asked
        asked += 1
        return refusal if asked <= refusals else Answer(200, {})

    with idle_time(asyncio.get_running_loop(), ManualClock()):
        if refusals == 2:
            assert (await load._taken(send)).status == 200 and asked == 3
        else:
            monkeypatch.setattr(workload, "RESEND_S", 0.0)
            with pytest.raises(RuntimeError, match=f"took a preload call for 0 s: {refusal}"):
                await load._taken(send)
    await load.client.close()


async def test_half_of_the_key_reads_ask_for_a_latest_acknowledged_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A key drawn apart from the writers' has seldom been written, so a read of it could not
    show a lost or a stale version."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    for n in range(100):
        w = load._write("memory.set", "fg-a", "ns-1", f"w-{n}", user_id="u-1", session_id="s-1")
        w.version, w.sent = 1, time.time()
        load._record(w, Answer(200, {}))
    # Neither a key deleted since nor one of an erased scope owes a version.
    removed = load._write("memory.delete", "fg-a", "ns-1", "w-99", user_id="u-1", session_id="s-1")
    removed.version, removed.sent = 2, time.time()
    load._record(removed, Answer(200, {}))
    erased = load._write("memory.set", "fg-a", "ns-1", "w-e", user_id="u-9", session_id="s-1")
    erased.version, erased.sent = 1, time.time()
    load._record(erased, Answer(200, {}))
    load.ledger.erasures.append(Erasure(1, "user_id", "fg-a", "u-9", time.time() + 1))
    asked: list[str] = []

    async def call(_url: str, _op: str, body: dict[str, Any], **_: Any) -> Answer:
        asked.append(body["memory_key"])
        return Answer(200, {"found": True, "version": 1, "rows": [{"version": 1}]})

    monkeypatch.setattr(load.client, "call", call)
    for name in oracle.KEY_READS * 100:
        await load._read_drawn(schedule.Op(name, "fg-a", "ns-2", "u-2", "s-2", "s-2:k-1"))
    search = schedule.Op("memory.search", "fg-a", "ns-2", "u-2", "s-2", "s-2:k-1")
    assert load._aimed(search) is search
    written = [k for k in asked if k.startswith("w-")]
    assert 70 <= len(written) <= 130 and set(written) == {f"w-{n}" for n in range(81, 99)}
    assert len(load.judged) == len(written)
    for key, user in (("w-99", "u-1"), ("w-e", "u-9")):
        await load.read(schedule.Op("memory.get", "fg-a", "ns-1", user, "s-1", key))
    assert len(load.judged) == len(written)
    # The oracle skips a read whose key's scope is erased after it, so it counts no more.
    load.ledger.erasures.append(Erasure(2, "user_id", "fg-a", "u-1", time.time() + 1))
    assert load.judged == []
    await load.client.close()


async def test_a_read_of_a_scope_the_kill_phase_erases_does_not_end_the_wait_for_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    load = Workload(7, {"A": "http://a"}, tmp_path)

    async def call(*_: Any, **__: Any) -> Answer:
        return Answer(200, {"found": True, "version": 1})

    monkeypatch.setattr(load.client, "call", call)
    org, user = schedule.during_scopes("F5")["user_id"]
    for who, beside in ((user, False), ("u-1", True)):
        w = load._write("memory.set", org, "ns-1", "k", user_id=who, session_id="s-1")
        w.version, w.sent = 1, time.time()
        load._record(w, Answer(200, {}))
        await load.read(schedule.Op("memory.get", org, "ns-1", who, "s-1", "k"))
        assert load.judged and load.judged_beside("F5") == beside
    await load.client.close()


async def test_documents_stored_but_not_yet_published_count_their_chunks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The preload would write them again, up to four times the chunks it was asked for."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    pending = Answer(503, None, "PUBLICATION_PENDING", committed=True)

    async def call(*_: Any, **__: Any) -> Answer:
        return pending

    monkeypatch.setattr(load.client, "call", call)
    made = await load._docs("fg-a", "ns-1", ["doc-1", "doc-2"], asyncio.Semaphore(1))
    await load.client.close()
    assert made == 2 * workload.CHUNKS_PER_DOC
    assert all(w.acknowledged() for w in load.ledger.writes)


@pytest.mark.parametrize("retryable", [True, False])
async def test_a_refused_read_after_the_quiesce_is_no_absent_row(
    retryable: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A 403 says nothing of the row: one that may pass later is read again, and one that
    stays, or is final, fails the run."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    refusal = Answer(403, None, "AUTH_INSUFFICIENT", retryable=retryable)
    answers = [refusal, Answer(200, {})]

    async def call() -> Answer:
        return answers.pop(0)

    clock = ManualClock()
    monkeypatch.setattr(workload, "time", SimpleNamespace(monotonic=clock.monotonic))
    with idle_time(asyncio.get_running_loop(), clock):
        if retryable:
            assert (await load._retry(call)).status == 200
            answers = [refusal] * 100
        with pytest.raises(RuntimeError, match="403"):
            await load._retry(call)
    await load.client.close()


async def test_a_read_after_the_quiesce_waits_out_a_rate_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    load = Workload(7, {"A": "http://a"}, tmp_path)
    answers = [Answer(429, None)] * 20 + [Answer(200, {})]

    async def call() -> Answer:
        return answers.pop(0)

    clock = ManualClock()
    monkeypatch.setattr(workload, "time", SimpleNamespace(monotonic=clock.monotonic))
    with idle_time(asyncio.get_running_loop(), clock):
        assert (await load._retry(call)).status == 200
        answers = [Answer(503, None)] * 100
        with pytest.raises(RuntimeError, match="503"):
            await load._retry(call)
    await load.client.close()
    assert len(answers) == 38  # one every 2 s, for 120 s and once past it


async def test_a_read_that_failed_once_is_sent_again(tmp_path: Path) -> None:
    load = Workload(7, {"A": "http://a"}, tmp_path)
    answers = [Answer(500, None, "INTERNAL"), Answer(200, {"results": {}})]

    async def call() -> Answer:
        return answers.pop(0)

    with idle_time(asyncio.get_running_loop(), ManualClock()):
        assert (await load._retry(call)).status == 200
    await load.client.close()


async def test_the_readback_asks_for_a_document_of_each_namespace_in_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The preload names its documents in blocks of one namespace, whose read rate has a
    limit."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    asked: list[str] = []

    async def call(_url: str, _op: str, body: dict[str, Any], **_: Any) -> Answer:
        asked.append(body["namespace"])
        return Answer(200, {"version": 1})

    monkeypatch.setattr(load.client, "call", call)
    writes = [
        Write(n, "knowledge.upsert", "fg-a", f"ns-{n // 3}", f"loom://doc-{n}") for n in range(6)
    ]
    _, docs = await load.readback(set(), writes)
    await load.client.close()
    assert asked == ["ns-0", "ns-1"] * 3 and len(docs) == 6


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (
            {"written": [{"memory_key": "p-0", "conflict_verdict": "derivation_required"}]},
            "200 derivation_required",
        ),
        ({"skipped_blacklisted": ["p-0"]}, "200 skipped_blacklisted"),
        (None, "422 VALIDATION_FAILED"),
    ],
)
async def test_a_preload_the_server_refuses_fails_the_run(
    answer: dict[str, Any] | None,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    load = Workload(7, {"A": "http://a"}, tmp_path)

    async def call(*_: Any, **__: Any) -> Answer:
        return Answer(200, answer) if answer else Answer(422, None, "VALIDATION_FAILED")

    monkeypatch.setattr(load.client, "call", call)
    with pytest.raises(RuntimeError, match=reason):
        await load.preload(16, 1, 1, lambda _plan: [])
    await load.client.close()


async def test_a_preload_write_refused_for_now_does_not_fail_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Its first send keeps a ledger row, which the check after the round reads too."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    refused: list[str] = []

    async def call(_url: str, op: str, body: dict[str, Any], **_: Any) -> Answer:
        if not refused:
            refused.append(op)
            return Answer(403, None, "AUTH_INSUFFICIENT", retryable=True)
        made = [{"memory_key": e["memory_key"], "version": 1} for e in body.get("entries", ())]
        return Answer(200, {"written": made, "version": 1})

    monkeypatch.setattr(load.client, "call", call)
    with idle_time(asyncio.get_running_loop(), ManualClock()):
        out = await load.preload(16, 0, 0, lambda plan: ["uri"] * len(plan))
    await load.client.close()
    assert refused and out["not_acknowledged"] == 1 and out["memories"] > 16


async def test_a_document_the_server_refuses_in_a_bulk_call_fails_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """knowledge.bulk_add answers 200 with each refused entry's reason. An entry that
    declares no labels, or goes with a token that read another namespace, is refused so."""
    load = Workload(7, {"A": "http://a"}, tmp_path)
    added: list[tuple[str, dict[str, Any], str]] = []

    async def call(_url: str, op: str, body: dict[str, Any], **kw: Any) -> Answer:
        entries = body["entries"]
        if op == "memory.bulk_set":
            made = [{"memory_key": e["memory_key"], "version": 1} for e in entries]
            return Answer(200, {"written": made})
        added.extend((body["namespace"], e, kw["writes_in"]) for e in entries)
        why = {"code": "VALIDATION_FAILED", "reason": "derivation_required"}
        return Answer(
            200,
            {
                "written": [],
                "outcomes": [{"source_uri": e["source_uri"], "refused": why} for e in entries],
            },
        )

    monkeypatch.setattr(load.client, "call", call)
    with pytest.raises(RuntimeError, match="200 VALIDATION_FAILED derivation_required"):
        await load.preload(16, 100, 1, lambda _plan: [])
    await load.client.close()
    assert added and all(e["labels"] == [] and token == ns for ns, e, token in added)


async def test_the_preload_writes_in_every_scope_a_fault_erases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """At the workload's rate a scope may get no write before its erasure is sent, and an
    erasure of nothing shows nothing."""
    load = Workload(7, {"A": "http://a"}, tmp_path)

    async def call(_url: str, op: str, body: dict[str, Any], **_: Any) -> Answer:
        entries = body.get("entries", ())
        if op == "knowledge.bulk_add":
            made = [{"source_uri": e["source_uri"], "chunks_created": 4} for e in entries]
            return Answer(200, {"written": made})
        made = [{"memory_key": e["memory_key"], "version": 1} for e in entries]
        return Answer(200, {"version": 1, "memory_id": "m-1", "written": made})

    monkeypatch.setattr(load.client, "call", call)
    monkeypatch.setattr(load, "_meetings", list)
    told = await load.preload(16, 100, 4, lambda _plan: [])
    await load.client.close()
    assert told["chunks"] >= 100 and told["not_acknowledged"] == 0
    for fault in schedule.DURING:
        for scope_type, (org, value) in schedule.during_scopes(fault).items():
            if scope_type == "session":
                value = json.dumps({"namespace": schedule.NAMESPACES[0], "session_id": value})
            erasure = Erasure(1, scope_type, org, value, math.inf)
            held = {w.op for w in load.ledger.writes if erasure.covers(w)}
            assert held >= {"conversation.append"}, value
            assert scope_type == "session" or held >= {
                "memory.set",
                "memory.update_by_id",
                "memory.bulk_set",
            }, value
            assert scope_type != "namespace" or "knowledge.upsert" in held, value


def test_the_gate_finds_the_sdk_on_its_own() -> None:
    """These tests have the SDK on their path; a run of the gate has only the checkout, and
    builds a person's erasure with it."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    argv = [sys.executable, "-m", "scripts.gates.fault_gate", "--help"]
    done = subprocess.run(argv, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr


def test_the_local_admin_org_is_placed_before_it_creates_an_org(tmp_path: Path) -> None:
    """A platform admin's request places no org, so one with the org's own token comes
    first; a refusal says what the server said."""
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        op = request.url.path.rsplit("/", 1)[-1]
        sent.append(op)
        if len(sent) < 3:
            return httpx.Response(200, json={})
        detail = {"code": "FORBIDDEN", "message": "not placed here"}
        return httpx.Response(403, json={"detail": detail})

    async def run() -> None:
        wl = Workload(7, {"A": "http://a"}, tmp_path)
        wl.client.http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
        runner: Any = SimpleNamespace(
            wl=wl, d=SimpleNamespace(servers={"A": SimpleNamespace(url="http://a")})
        )
        await fault_gate._run(runner, ())

    with pytest.raises(GateError, match="FORBIDDEN.*not placed here"):
        asyncio.run(run())
    assert sent == ["namespace.list", "org.create", "org.create"]
