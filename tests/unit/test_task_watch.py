"""``GET /v1/task/watch`` (wake-up layer): the SSE framing
over a fake cursor read, the cursor rules, and the route's headers. The
stream is a hint over ``task_events``; the read is the source of truth."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from server.tasks.api.models_task import SEQ_MAX
from server.tasks.app import watch_routes as w
from server.tasks.store.rows import EventPage


def _row(seq: int, event: str = "created") -> dict[str, Any]:
    return {
        "seq": seq,
        "task_id": "00000000-0000-0000-0000-000000000001",
        "inbox": "bot",
        "event": event,
        "from_status": "",
        "to_status": "todo",
        "actor": "process:sa:public-bot",
        "agent": "public-bot",
        "from_subject": "sa:public-bot",
        "fence": 0,
        "version": seq,
        "reason": "",
        "patch": json.dumps({"kind": "k"}),
        "note": "",
        "ts": datetime(2026, 9, 20, 12, 0, tzinfo=UTC),
    }


class FakeClock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def _page(rows: list[dict[str, Any]], since: int) -> EventPage:
    """A page that read every event up to its bound, here its last row or its cursor."""
    bound = int(rows[-1]["seq"]) if rows else since
    return EventPage(rows, bound, bound, more=False)  # type: ignore[arg-type]


async def _collect(gen) -> list[str]:
    return [frame async for frame in gen]


def test_frame_event_carries_the_seq_as_id_and_the_payload_as_json() -> None:
    frame = w.frame_event(_row(42))
    assert frame.startswith("id: 42\ndata: ")
    assert frame.endswith("\n\n")
    payload = json.loads(frame.split("data: ", 1)[1])
    assert payload["seq"] == 42 and payload["event"] == "created"
    assert payload["patch"] == {"kind": "k"} and payload["to_status"] == "todo"
    assert "from_subject" not in payload  # the payload is the wire shape task.updates uses


@pytest.mark.asyncio
async def test_stream_replays_after_the_cursor_then_waits_and_ends_at_the_bound() -> None:
    clock = FakeClock()
    reads: list[int] = []
    waited: list[tuple[str, float]] = []
    batches = [[_row(5), _row(7)], [], [_row(9)], []]

    async def read(since: int) -> EventPage:
        reads.append(since)
        return _page(batches.pop(0) if batches else [], since)

    async def wait(key: str, seconds: float) -> float:
        waited.append((key, seconds))
        clock.t += 2.0  # the helper's re-read window
        return 2.0

    frames = await _collect(
        w.event_stream(
            key="inbox:acme:bot",
            since_seq=4,
            heartbeat_seconds=15,
            max_seconds=5,
            read=read,
            wait=wait,
            clock=clock,
        )
    )
    assert frames[0] == "retry: 3000\n\n"
    ids = [int(f.split("\n", 1)[0][4:]) for f in frames[1:] if f.startswith("id: ")]
    assert ids == [5, 7, 9]
    # each read starts after the last seq it saw
    assert reads[:3] == [4, 7, 7] and reads[3] == 9
    assert all(k == "inbox:acme:bot" for k, _ in waited)
    # the bound ended the stream: no frame after the deadline, no error
    assert clock.t >= 105


@pytest.mark.asyncio
async def test_a_wake_reads_on_past_the_events_its_reader_is_not_served() -> None:
    # The first read served seq 5 and stopped at its pages at 8, past events it dropped:
    # the next read starts at 8, not at 5, so a wake never reads them again. The client
    # is shown no id past 5 until a read reaches its bound, 20, which the end sends.
    clock = FakeClock()
    reads: list[int] = []
    pages = [
        EventPage([_row(5)], 8, 5, more=True),  # type: ignore[list-item]
        EventPage([], 20, 20, more=False),
    ]

    async def read(since: int) -> EventPage:
        reads.append(since)
        return pages.pop(0) if pages else _page([], since)

    async def wait(key: str, seconds: float) -> float:
        clock.t += seconds
        return seconds

    frames = await _collect(
        w.event_stream(
            key="inbox:acme:bot",
            since_seq=4,
            heartbeat_seconds=15,
            max_seconds=5,
            read=read,
            wait=wait,
            clock=clock,
        )
    )
    assert reads[:3] == [4, 8, 20]
    # A reconnect resumes at 20: an id with no data moves the client's Last-Event-ID.
    assert frames[1].startswith("id: 5\ndata: ") and frames[2:] == ["id: 20\n\n"]


@pytest.mark.asyncio
async def test_a_read_past_only_unserved_events_reads_on_without_waiting() -> None:
    # Two reads stopped at their pages past events the reader is not served (to 14, then
    # 24); the stream reads on at once and frames seq 25, waiting only once caught up. No
    # frame names 14 or 24, the seqs of events the reader is not served.
    clock = FakeClock()
    reads: list[int] = []
    waits: list[int] = []
    pages = [EventPage([], 14, 0, more=True), EventPage([], 24, 0, more=True)]
    pages.append(_page([_row(25)], 24))

    async def read(since: int) -> EventPage:
        reads.append(since)
        return pages.pop(0) if pages else _page([], since)

    async def wait(key: str, seconds: float) -> float:
        waits.append(reads[-1])
        clock.t += seconds
        return seconds

    frames = await _collect(
        w.event_stream(
            key="inbox:acme:bot",
            since_seq=4,
            heartbeat_seconds=15,
            max_seconds=5,
            read=read,
            wait=wait,
            clock=clock,
        )
    )
    assert reads[:4] == [4, 14, 24, 25]
    assert waits[0] == 25 and len(frames) == 2 and frames[1].startswith("id: 25\ndata: ")


@pytest.mark.asyncio
async def test_stream_sends_a_keepalive_comment_on_the_heartbeat() -> None:
    clock = FakeClock()

    async def read(since: int) -> EventPage:
        return _page([], since)

    async def wait(key: str, seconds: float) -> float:
        clock.t += seconds
        return seconds

    frames = await _collect(
        w.event_stream(
            key="poster:acme:sa:bot",
            since_seq=0,
            heartbeat_seconds=3,
            max_seconds=7,
            read=read,
            wait=wait,
            clock=clock,
        )
    )
    assert frames[0] == "retry: 3000\n\n"
    assert frames.count(": keepalive\n\n") == 2  # at t+3 and t+6, then the bound at t+7


@pytest.mark.asyncio
async def test_a_stream_that_keeps_receiving_rows_still_ends_at_the_bound() -> None:
    """Every read returns rows: the stream never reaches its wait, yet max_seconds still
    ends it (the client resumes from its cursor)."""
    clock = FakeClock()
    seq = [0]

    async def read(since: int) -> EventPage:
        clock.t += 1.0
        seq[0] += 1
        return _page([_row(seq[0])], since)

    async def wait(key: str, seconds: float) -> float:
        raise AssertionError("a busy stream never waits")

    frames = await _collect(
        w.event_stream(
            key="inbox:acme:bot",
            since_seq=0,
            heartbeat_seconds=15,
            max_seconds=5,
            read=read,
            wait=wait,
            clock=clock,
        )
    )
    assert len([f for f in frames if f.startswith("id: ")]) == 5


def test_cursor_prefers_last_event_id_and_clamps_the_bounds() -> None:
    from starlette.requests import Request

    def req(headers: dict[str, str]) -> Request:
        # latin-1, as the server reads a header's bytes
        raw = [(k.lower().encode(), v.encode("latin-1")) for k, v in headers.items()]
        return Request({"type": "http", "headers": raw, "method": "GET", "path": "/"})

    assert w._cursor_from(req({"Last-Event-ID": "77"}), 5) == 77
    assert w._cursor_from(req({"Last-Event-ID": "0077"}), 5) == 77
    assert w._cursor_from(req({"Last-Event-ID": "000"}), 5) == 0
    assert w._cursor_from(req({"Last-Event-ID": "nope"}), 5) == 5
    # Digits `int` refuses are no sequence number.
    assert w._cursor_from(req({"Last-Event-ID": "\u00b2"}), 5) == 5
    assert w._cursor_from(req({}), -3) == 0
    # A cursor past `SEQ_MAX`, the largest seq a store holds, is `SEQ_MAX`, from the
    # header at any length or from the query parameter: no event is after either.
    assert w._cursor_from(req({"Last-Event-ID": str(SEQ_MAX)}), 5) == SEQ_MAX
    assert w._cursor_from(req({"Last-Event-ID": "0" * 30 + str(SEQ_MAX)}), 5) == SEQ_MAX
    assert w._cursor_from(req({"Last-Event-ID": "9" * 19}), 5) == SEQ_MAX
    assert w._cursor_from(req({"Last-Event-ID": "9" * 20}), 5) == SEQ_MAX
    assert w._cursor_from(req({"Last-Event-ID": "9" * 5000}), 5) == SEQ_MAX
    assert w._cursor_from(req({}), SEQ_MAX) == SEQ_MAX
    assert w._cursor_from(req({}), SEQ_MAX + 1) == SEQ_MAX
    assert w._cursor_from(req({}), int("9" * 20)) == SEQ_MAX
    assert w._clamp(0, low=1, high=60) == 1
    assert w._clamp(9_999, low=1, high=w.MAX_MAX_SECONDS) == 600


@pytest.mark.asyncio
async def test_route_streams_with_no_buffering_headers_and_a_404_for_a_missing_inbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from server.tasks.store import repo as repo

    # auth off: the route's bearer check is the knowledge.download rule and
    # row_in_scope answers True with no principal
    monkeypatch.setattr(w, "settings", SimpleNamespace(auth_actually_required=lambda: False))

    inboxes = {("acme", "bot"): {"org": "acme", "inbox": "bot", "owner_namespace": "ns"}}

    async def fetch_inbox(org: str, inbox: str) -> dict[str, Any] | None:
        return inboxes.get((org, inbox))

    calls: list[int] = []

    async def events_since(org: str, **kw: Any) -> EventPage:
        calls.append(kw["since_seq"])
        assert kw["inbox"] == "bot" and kw["from_subject"] is None
        return _page([_row(11)] if len(calls) == 1 else [], kw["since_seq"])

    monkeypatch.setattr(repo, "fetch_inbox_row", fetch_inbox)
    monkeypatch.setattr(repo, "events_since", events_since)

    app = FastAPI()
    w.attach(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/v1/task/watch", params={"org": "acme", "inbox": "nope"})
        assert r.status_code == 404
        r = await c.get("/v1/task/watch", params={"org": "acme"})
        assert r.status_code == 422
        async with c.stream(
            "GET",
            "/v1/task/watch",
            params={"org": "acme", "inbox": "bot", "max_seconds": 1, "heartbeat_seconds": 1},
            headers={"Last-Event-ID": "10"},
        ) as r:
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("text/event-stream")
            assert r.headers["cache-control"] == "no-cache"
            assert r.headers["x-accel-buffering"] == "no"
            assert r.headers["content-encoding"] == "identity"
            body = "".join([chunk async for chunk in r.aiter_text()])
    assert body.startswith("retry: 3000\n\n")
    assert "id: 11\ndata: " in body
    assert calls[0] == 10  # Last-Event-ID was the cursor


@pytest.mark.asyncio
async def test_a_present_bearer_is_honoured_even_when_auth_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CI runs the server with LOOM_AUTH_REQUIRED=false and still mints a
    stranger's token: the transport verifies a bearer that is present, and so
    does the route — the refusal is a plain 404/403 before any frame."""
    from types import SimpleNamespace

    from server.auth.jwt import AuthInfo
    from server.operations.base import Role
    from server.tasks.app import common as th
    from server.tasks.store import repo as repo

    monkeypatch.setattr(w, "settings", SimpleNamespace(auth_actually_required=lambda: False))
    # A real principal: the route checks the subject it acts for, as the op gate does.
    principal = AuthInfo(
        subject="eve",
        org="acme",
        namespaces=("elsewhere",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    monkeypatch.setattr(
        "server.auth.bearer.authenticate_token", AsyncMock(side_effect=lambda tok: principal)
    )

    async def fetch_inbox(org: str, inbox: str) -> dict[str, Any] | None:
        return {"org": org, "inbox": inbox, "owner_namespace": "ns"}

    seen: list[tuple[str, str]] = []
    eve_reads_ns = False

    async def in_scope(org: str, namespace: str, *, write: bool, hides_answer=True) -> bool:
        from server.auth.context import current_auth

        seen.append((org, namespace))
        if current_auth() is None:  # no principal = auth off
            return True
        return eve_reads_ns and not write  # eve is a writer elsewhere, at most a reader here

    async def events_since(org: str, **kw: Any) -> EventPage:
        return _page([], kw["since_seq"])

    monkeypatch.setattr(repo, "fetch_inbox_row", fetch_inbox)
    monkeypatch.setattr(repo, "events_since", events_since)
    monkeypatch.setattr(th, "_in_scope", in_scope)

    app = FastAPI()
    w.attach(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get(
            "/v1/task/watch",
            params={"org": "acme", "inbox": "bot"},
            headers={"Authorization": "Bearer eve-token"},
        )
        # not a reader of the owner namespace: the unknown-inbox 404, naming nothing
        assert r.status_code == 404 and r.json()["detail"]["code"] == "RESOURCE_NOT_FOUND"
        assert seen == [("acme", "ns")]
        # a reader short of writer already sees the inbox: the plain 403
        eve_reads_ns = True
        r = await c.get(
            "/v1/task/watch",
            params={"org": "acme", "inbox": "bot"},
            headers={"Authorization": "Bearer eve-token"},
        )
        assert r.status_code == 403 and r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
        # another org's token is refused before the inbox is even read
        r = await c.get(
            "/v1/task/watch",
            params={"org": "other", "inbox": "bot"},
            headers={"Authorization": "Bearer eve-token"},
        )
        assert r.status_code == 403
        # no bearer, auth off: no principal, the stream opens
        async with c.stream(
            "GET", "/v1/task/watch", params={"org": "acme", "inbox": "bot", "max_seconds": 1}
        ) as r:
            assert r.status_code == 200
            await r.aclose()


@pytest.mark.asyncio
async def test_each_read_of_a_stream_checks_the_items_lists_anew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream lasts up to `MAX_MAX_SECONDS`: each cursor read starts a new item memo, so
    a reader taken off an item's list is not served its line's events on what an earlier
    read found."""
    from server.auth import namespace_labels
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role
    from server.tasks.store import repo as repo

    principal = AuthInfo(
        subject="ana",
        org="acme",
        namespaces=("ns",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    monkeypatch.setattr(w, "_bearer_auth", AsyncMock(return_value=principal))
    monkeypatch.setattr(w, "_resolve_key", AsyncMock(return_value=("inbox:acme:bot", "bot", None)))
    memos: list[Any] = []

    async def events_since(org: str, **kw: Any) -> EventPage:
        memos.append(namespace_labels.items_memo.get())
        return _page([_row(10 + len(memos))] if len(memos) < 3 else [], kw["since_seq"])

    monkeypatch.setattr(repo, "events_since", events_since)
    app = FastAPI()
    w.attach(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        params = {"org": "acme", "inbox": "bot", "max_seconds": 1}
        async with c.stream("GET", "/v1/task/watch", params=params) as r:
            assert r.status_code == 200
            await r.aread()
    assert len(memos) >= 3 and None not in memos
    assert len({id(m) for m in memos}) == len(memos)
