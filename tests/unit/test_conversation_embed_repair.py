"""The conversation embedding repair walk: which turns it embeds, where it resumes, and what
it does with a failed, held or busy turn."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.errors import ErasureUnfinished
from server.knowledge.store.conversations import ThreadLockBusy, WalkedTurn
from server.knowledge.workers import conversation_embed_repair as repair
from server.llm import customer
from server.workers import holds, pass_context
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, ddl_less_vector_codec

_NOW = datetime(2026, 7, 1, 12, 0, 0)


def _turn(
    minutes_ago: int,
    msg_id: str,
    *,
    org: str = "o1",
    thread: str = "t",
    writer: str = "human:alice",
    user: str = "u1",
) -> WalkedTurn:
    ts = _NOW - timedelta(minutes=minutes_ago)
    return WalkedTurn(ts, org, "ns", thread, "a", msg_id, writer, user)


class _Walk:
    """The stored turns `turns_to_embed` pages through (less those holding a vector or a
    failed row of the walk's), what each embed brings, and the turns the pass embedded."""

    def __init__(self) -> None:
        self.now = _NOW
        self.turns: list[WalkedTurn] = []
        self.vectors: set[str] = set()  # turns holding a vector, which the statement drops
        self.pages: list[tuple] = []
        self.tried: list[str] = []
        self.keys: list[Any] = []  # the key each try reads the turn by
        self.attributions: list[customer.Attribution] = []
        self.embedded: list[str] = []
        self.no_vector: set[str] = set()  # embeds that bring no vector
        self.walk_failed: set[str] = set()  # failed rows the walk stored, which it reads no more
        self.left: set[str] = set()  # turns left as they are (deleted, high)
        self.fail: dict[str, BaseException] = {}
        self.shut_after = ""  # the turn after whose embed the cell gate shuts
        self.shut = False
        self.stop_after = ""  # the turn after whose embed the pass is stopped

    async def turns_to_embed(self, after, *, since, until, limit, ch=None):
        self.pages.append((after, since, until, limit))
        window = [
            t
            for t in sorted(self.turns)
            if since < t.ts <= until
            and t > after
            and t.msg_id not in self.vectors | self.walk_failed
        ]
        return window[:limit]

    async def finish(self, key):
        self.tried.append(key.msg_id)
        self.keys.append(key)
        self.attributions.append(customer.attribution())
        self.shut = key.msg_id == self.shut_after
        if key.msg_id == self.stop_after:
            pass_context.current().stopped.set()
        if key.msg_id in self.fail:
            raise self.fail[key.msg_id]
        if key.msg_id in self.left:
            return "left"
        if key.msg_id in self.no_vector:
            self.walk_failed.add(key.msg_id)
            return "failed"
        self.embedded.append(key.msg_id)
        self.vectors.add(key.msg_id)
        return "embedded"


@pytest.fixture
def walk(monkeypatch):
    w = _Walk()

    async def refused():
        return ["off-org"]

    async def switched_off():
        return frozenset({"quiet-org"})

    async def no_backfill(*_a: object, **_kw: object) -> int:
        return 0

    monkeypatch.setattr(repair.conversation_repo, "turns_to_embed", w.turns_to_embed)
    monkeypatch.setattr(repair.conversation_repo, "backfill_embedding_repos", no_backfill)
    monkeypatch.setattr(repair.conversations, "finish_turn_embedding", w.finish)
    monkeypatch.setattr(repair, "naive_utc_now", lambda: w.now)
    monkeypatch.setattr(repair.org_registry, "work_refused", refused)
    monkeypatch.setattr(repair.org_registry, "takes_work", lambda org, r: org not in r)
    monkeypatch.setattr(repair.org_registry, "gate_shut", lambda: w.shut)
    monkeypatch.setattr(repair.customer, "switched_off_orgs", switched_off)
    return w


async def _pass(cursor: str = "") -> tuple[dict[str, int], pass_context.PassContext]:
    ctx = pass_context.begin("conversation_embed_repair", resume_cursor=cursor)
    try:
        return await repair.run_pass(), ctx
    finally:
        pass_context.clear()


def _counts(**seen: int) -> dict[str, int]:
    zero = {
        "walked": 0,
        "tried": 0,
        "embedded": 0,
        "failed": 0,
        "busy": 0,
        "held": 0,
        "repos_backfilled": 0,
        "behind_seconds": 0,
    }
    return zero | seen


def _window_end(now: datetime = _NOW) -> datetime:
    return now - timedelta(seconds=repair.conversations.STORE_GRACE_S)


def _window_edge(now: datetime = _NOW) -> WalkedTurn:
    """Where a walk with no cursor in its window starts."""
    return WalkedTurn(now - timedelta(days=1), "", "", "", "", "")


# Identity headers that name a call's writer, not its user.
_BY_WRITER = '{"X-Agent": "{subject}"}'


def _holds_end() -> None:
    """End every hold the walk met (every registry is emptied)."""
    holds._reset_for_tests()


@pytest.mark.asyncio
async def test_a_pass_embeds_each_turn_without_a_vector_and_leaves_the_rest(walk) -> None:
    walk.turns = [
        _turn(30, "embed-1"),
        _turn(29, "has-vector"),
        _turn(28, "refused", org="off-org"),
        _turn(27, "switched-off", org="quiet-org"),
        _turn(26, "embed-2"),
        _turn(2, "too-new"),  # inside the grace an append's own store still has
    ]
    walk.vectors = {"has-vector"}
    counts, ctx = await _pass()
    assert walk.embedded == ["embed-1", "embed-2"]
    assert counts == _counts(walked=4, tried=2, embedded=2)
    [(after, since, until, limit)] = walk.pages
    assert (after, limit) == (_window_edge(), repair._PAGE)
    assert since == _NOW - timedelta(days=1)
    assert until == _window_end()
    # A short page walked to its end: the next walk starts at the window's end.
    assert json.loads(ctx.cursor) == [until.isoformat(), "", "", "", "", ""]


@pytest.mark.asyncio
async def test_a_pass_resumes_where_the_last_one_left_off(walk) -> None:
    walk.turns = [_turn(30, "before"), _turn(20, "after")]
    first, ctx = await _pass()
    assert walk.embedded == ["before", "after"]
    walk.embedded.clear()
    walk.now = _NOW + timedelta(minutes=10)
    walk.turns.append(_turn(-1, "new"))
    again, _ = await _pass(ctx.cursor)
    assert walk.embedded == ["new"]
    assert walk.pages[-1][0] == WalkedTurn(_window_end(), "", "", "", "", "")
    assert (first["walked"], again["walked"]) == (2, 1)


@pytest.mark.asyncio
async def test_a_cursor_older_than_the_window_or_unreadable_starts_at_its_edge(walk) -> None:
    walk.turns = [_turn(30, "recent")]
    stale = json.dumps([(_NOW - timedelta(days=3)).isoformat(), "o1", "ns", "t", "a", "m"])
    for cursor in (stale, "not json", json.dumps(["2026-07-01"])):
        walk.vectors.clear()
        walk.embedded.clear()
        await _pass(cursor)
        assert walk.embedded == ["recent"]
        assert walk.pages[-1][0] == _window_edge()


@pytest.mark.asyncio
async def test_a_pass_embeds_at_most_its_budget_and_says_how_far_behind_it_is(
    walk, monkeypatch
) -> None:
    monkeypatch.setattr(repair, "_TRIES_PER_PASS", 2)
    published: list[float] = []
    monkeypatch.setattr(repair.metrics_gauges, "set_conversation_embed_lag", published.append)
    walk.turns = [_turn(40, "e1"), _turn(39, "vector"), _turn(38, "e2"), _turn(37, "e3")]
    walk.vectors = {"vector"}
    counts, ctx = await _pass()
    assert walk.embedded == ["e1", "e2"]
    assert json.loads(ctx.cursor)[-1] == "e2"
    behind = int((_window_end() - walk.turns[3].ts).total_seconds())  # e3, the turn left
    assert counts == _counts(walked=2, tried=2, embedded=2, behind_seconds=behind)
    walk.embedded.clear()
    await _pass(ctx.cursor)
    assert walk.embedded == ["e3"]
    # The gauge reads what each pass published: behind, then caught up.
    assert published == [behind, 0]


@pytest.mark.asyncio
async def test_a_pass_pages_through_a_window_longer_than_a_page(walk, monkeypatch) -> None:
    monkeypatch.setattr(repair, "_PAGE", 2)
    monkeypatch.setattr(repair, "_PAGES_PER_PASS", 2)
    walk.turns = [_turn(50 - i, f"m{i}") for i in range(5)]
    counts, ctx = await _pass()
    assert walk.embedded == ["m0", "m1", "m2", "m3"]
    assert counts["behind_seconds"] > 0
    assert [p[0] for p in walk.pages] == [_window_edge(), walk.turns[1]]
    await _pass(ctx.cursor)
    assert walk.embedded[-1] == "m4"


@pytest.mark.asyncio
async def test_an_embed_with_no_vector_counts_as_failed_and_a_left_turn_as_neither(walk) -> None:
    """A walk embed that brings no vector is a failure; a turn the replayed import leaves as
    it is (deleted, expired, high) is neither embedded nor failed, and costs the pass no
    try."""
    walk.turns = [_turn(30, "no-vector"), _turn(29, "high"), _turn(28, "good")]
    walk.no_vector = {"no-vector"}
    walk.left = {"high"}
    counts, _ = await _pass()
    assert walk.tried == ["no-vector", "high", "good"]
    assert counts == _counts(walked=3, tried=2, embedded=1, failed=1)


@pytest.mark.asyncio
async def test_a_later_pass_tries_again_no_turn_whose_walk_embed_failed(walk, monkeypatch) -> None:
    """The pass after one that left a turn starts before it, and of the turns after it tries
    again those still to embed: not one whose walk embed failed, and one left as it is at no
    try."""
    from server.core.errors import ModelCallRefused

    monkeypatch.setattr(repair.settings, "inference_identity_headers_json", _BY_WRITER)

    walk.turns = [
        _turn(30, "held", writer="human:bob"),
        _turn(29, "no-vector"),
        _turn(28, "high"),
        _turn(27, "good"),
    ]
    walk.fail["held"] = ModelCallRefused("the gateway refused the turn's agent", hold_s=60.0)
    walk.no_vector = {"no-vector"}
    walk.left = {"high"}
    first, ctx = await _pass()
    assert walk.tried == ["held", "no-vector", "high", "good"]
    assert (first["tried"], first["failed"], first["embedded"]) == (3, 1, 1)
    del walk.fail["held"]
    _holds_end()
    again, _ = await _pass(ctx.cursor)
    assert walk.tried[4:] == ["held", "high"]
    assert (again["tried"], again["embedded"]) == (1, 1)


@pytest.mark.asyncio
async def test_turns_left_as_they_are_cost_the_pass_no_try(walk, monkeypatch) -> None:
    """Turns read again after a turn left for a later pass, which the replayed import leaves
    as they are, spend none of the pass's tries, so they cannot keep the walk from a newer
    turn of another org."""
    from server.core.errors import ModelCallRefused

    monkeypatch.setattr(repair, "_TRIES_PER_PASS", 2)
    monkeypatch.setattr(repair.settings, "inference_identity_headers_json", _BY_WRITER)
    walk.turns = [_turn(30, "held", writer="human:bob")]
    walk.turns += [_turn(29 - i, f"high-{i}") for i in range(5)]
    walk.turns.append(_turn(20, "newer", org="other-org"))
    walk.fail["held"] = ModelCallRefused("the gateway refused the turn's agent", hold_s=60.0)
    walk.left = {f"high-{i}" for i in range(5)}
    counts, _ = await _pass()
    assert walk.embedded == ["newer"]
    assert (counts["walked"], counts["tried"]) == (7, 2)


@pytest.mark.asyncio
async def test_a_turn_that_fails_is_counted_and_the_walk_goes_on(walk) -> None:
    walk.turns = [_turn(30, "bad"), _turn(29, "good")]
    walk.fail["bad"] = ValueError("not this turn")
    counts, ctx = await _pass()
    assert walk.embedded == ["good"]
    assert (counts["failed"], counts["embedded"], ctx.count) == (1, 1, 1)
    assert json.loads(ctx.cursor)[0] == _window_end().isoformat()


@pytest.mark.asyncio
async def test_a_busy_thread_lock_is_counted_once_a_thread_and_the_walk_goes_on(walk) -> None:
    """A thread whose lock stays held waits the walk once a pass; its later turns are
    counted busy without another wait, and other threads' turns are embedded. The cursor
    stays before the thread's first turn, so the next pass embeds the thread's turns."""
    walk.turns = [
        _turn(30, "first"),
        _turn(29, "busy-1", thread="hot"),
        _turn(28, "other", thread="calm"),
        _turn(27, "busy-2", thread="hot"),
    ]
    walk.fail["busy-1"] = ThreadLockBusy("the conversation's saved state is busy; retry")
    counts, ctx = await _pass()
    assert walk.tried == ["first", "busy-1", "other"]
    assert walk.embedded == ["first", "other"]
    behind = int((_window_end() - walk.turns[1].ts).total_seconds())
    assert counts == _counts(walked=4, tried=3, embedded=2, busy=2, behind_seconds=behind)
    assert json.loads(ctx.cursor)[-1] == "first"
    assert ctx.count == 0, "a busy lock is no failure of the pass"
    del walk.fail["busy-1"]
    await _pass(ctx.cursor)
    assert walk.embedded == ["first", "other", "busy-1", "busy-2"]


@pytest.mark.asyncio
async def test_a_busy_thread_is_one_thread_under_both_names(walk) -> None:
    """Fails when the walk keys a busy thread by the name that holds the turn: the thread's
    lock covers its namespace and its derived shadow, so a turn of the other name would wait
    on the same held lock once more in the pass."""
    walk.turns = [
        _turn(29, "kept")._replace(namespace="ns~derived", label_set_id=9),
        _turn(28, "plain"),
    ]
    walk.fail["kept"] = ThreadLockBusy("the conversation's saved state is busy; retry")
    counts, _ = await _pass()
    assert walk.tried == ["kept"]
    assert (counts["busy"], counts["walked"]) == (2, 2)


@pytest.mark.asyncio
async def test_an_unfinished_erasure_passes_its_namespace_over_and_the_walk_goes_on(walk) -> None:
    """Fails when the walk reads ErasureUnfinished as a store that cannot answer, which
    fails the pass on that turn for every org until the erasure ends. The erasure's
    namespace is asked once in a pass, its shadow with it; other namespaces' turns are
    embedded, and the cursor stays before the first turn left, so a pass after the erasure
    embeds them."""
    walk.turns = [
        _turn(30, "first"),
        _turn(29, "gone-1", thread="t1")._replace(namespace="gone"),
        _turn(28, "other", thread="t2"),
        _turn(27, "gone-2", thread="t3")._replace(namespace="gone"),
        _turn(26, "gone-3", thread="t4")._replace(namespace="gone~derived", label_set_id=9),
    ]
    walk.fail["gone-1"] = ErasureUnfinished("held", whole_namespace=True)
    counts, ctx = await _pass()
    assert walk.tried == ["first", "gone-1", "other"]
    assert walk.embedded == ["first", "other"]
    behind = int((_window_end() - walk.turns[1].ts).total_seconds())
    assert counts == _counts(walked=5, tried=3, embedded=2, held=3, behind_seconds=behind)
    assert json.loads(ctx.cursor)[-1] == "first"
    assert ctx.count == 0, "an erasure's hold is no failure of the pass"
    del walk.fail["gone-1"]
    await _pass(ctx.cursor)
    assert walk.embedded == ["first", "other", "gone-1", "gone-2", "gone-3"]


@pytest.mark.asyncio
async def test_an_unfinished_session_erasure_passes_only_its_thread_over(walk) -> None:
    """A session erasure reaches its own thread (`whole_namespace` false): the thread's
    later turns wait with no try, and the namespace's other threads are embedded."""
    walk.turns = [
        _turn(30, "erasing-1", thread="erasing"),
        _turn(29, "calm-1", thread="calm"),
        _turn(28, "erasing-2", thread="erasing"),
    ]
    walk.fail["erasing-1"] = ErasureUnfinished("held", whole_namespace=False)
    counts, ctx = await _pass()
    assert walk.tried == ["erasing-1", "calm-1"]
    assert walk.embedded == ["calm-1"]
    behind = int((_window_end() - walk.turns[0].ts).total_seconds())
    assert counts == _counts(walked=3, tried=2, embedded=1, held=2, behind_seconds=behind)
    assert ctx.count == 0


def _held_for_every_org() -> list[BaseException]:
    from server.clients._http_errors import CredentialsRefused
    from server.core.errors import (
        EgressRefused,
        GatewayRequiredError,
        ProviderRefusedError,
        ProviderUnavailableError,
    )

    return [
        ProviderUnavailableError("the embedder did not answer"),
        ProviderRefusedError("the embedder's model is unknown"),
        CredentialsRefused("HTTP 401"),
        EgressRefused("embedder.test is not an allowed host"),
        GatewayRequiredError("embedder.test is not a gateway host"),
        customer.SwitchUnread("the model-call switch could not be read"),
    ]


def _held_for_one_identity() -> list[BaseException]:
    from server.core.errors import ModelCallRefused
    from server.llm.identity import IdentityUnread

    return [
        ModelCallRefused("the gateway refused the turn's agent", hold_s=60.0),
        IdentityUnread("the namespace's owner could not be read"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("held", _held_for_every_org(), ids=lambda e: type(e).__name__)
async def test_an_embed_held_for_every_org_holds_the_walk_on_its_turn(walk, held) -> None:
    """The provider down or refusing the deployment, an egress or gateway refusal, or a
    switch this process cannot read, would fail every turn alike: the walk stops on the
    turn, storing no row, and the next pass embeds it once the hold ends."""
    walk.turns = [_turn(30, "first"), _turn(29, "held"), _turn(28, "later")]
    walk.fail["held"] = held
    counts, ctx = await _pass()
    assert walk.tried == ["first", "held"]
    assert json.loads(ctx.cursor)[-1] == "first"
    behind = int((_window_end() - walk.turns[1].ts).total_seconds())
    assert counts == _counts(walked=1, tried=2, embedded=1, behind_seconds=behind)
    assert ctx.count == 1
    del walk.fail["held"]
    await _pass(ctx.cursor)
    assert walk.embedded == ["first", "held", "later"]


@pytest.mark.asyncio
@pytest.mark.parametrize("held", _held_for_one_identity(), ids=lambda e: type(e).__name__)
async def test_a_call_held_for_one_identity_passes_that_identity_over(
    walk, held, monkeypatch
) -> None:
    """A call held for one identity (the gateway refusing it, or what names it unread)
    leaves that identity's turns for a later pass, counted `held`, and the walk goes on with
    the other identities' turns, of the same org and namespace too; the next pass, from
    before the held turn, embeds them once the hold ends."""
    monkeypatch.setattr(repair.settings, "inference_identity_headers_json", _BY_WRITER)
    walk.turns = [
        _turn(30, "first"),
        _turn(29, "held", writer="human:bob"),
        _turn(28, "same-identity", writer="human:bob"),
        _turn(27, "other-writer", writer="human:carol"),
    ]
    walk.fail["held"] = held
    counts, ctx = await _pass()
    assert walk.tried == ["first", "held", "other-writer"]
    assert walk.embedded == ["first", "other-writer"]
    behind = int((_window_end() - walk.turns[1].ts).total_seconds())
    assert counts == _counts(walked=4, tried=3, embedded=2, held=2, behind_seconds=behind)
    assert json.loads(ctx.cursor)[-1] == "first"
    assert ctx.count == 0, "a held call is no failure of the pass"
    del walk.fail["held"]
    _holds_end()
    await _pass(ctx.cursor)
    assert walk.embedded == ["first", "other-writer", "held", "same-identity"]


@pytest.mark.asyncio
async def test_an_org_switched_off_mid_pass_is_passed_over_whole(walk) -> None:
    """An org whose model calls were switched off since the pass began leaves every turn of
    the org for the rest of the pass, whoever wrote it."""
    walk.turns = [
        _turn(30, "first"),
        _turn(29, "held", org="busy-org", writer="human:bob"),
        _turn(28, "same-org", org="busy-org", writer="human:carol"),
        _turn(27, "other"),
    ]
    walk.fail["held"] = customer.ModelCallsDisabled("the org's model calls are off")
    counts, ctx = await _pass()
    assert walk.tried == ["first", "held", "other"]
    assert counts == _counts(walked=4, tried=3, embedded=2, held=1)
    assert ctx.count == 0


@pytest.mark.asyncio
async def test_a_key_a_metering_gateway_refuses_passes_its_org_over(walk, monkeypatch) -> None:
    """Behind a gateway that names each call's org, a refused key is that org's: the walk
    leaves the org's turns for a later pass, counted `held`, and goes on with the other
    orgs' turns. Without one, the key is the deployment's and the walk stops on the turn
    (`test_an_embed_held_for_every_org_holds_the_walk_on_its_turn`)."""
    from server.clients._http_errors import CredentialsRefused

    monkeypatch.setattr(repair.settings, "inference_customer_header", "X-Customer")
    walk.turns = [
        _turn(30, "first"),
        _turn(29, "refused", org="unpaid-org"),
        _turn(28, "same-org", org="unpaid-org", writer="human:carol"),
        _turn(27, "other"),
    ]
    walk.fail["refused"] = CredentialsRefused("HTTP 401")
    counts, ctx = await _pass()
    assert walk.tried == ["first", "refused", "other"]
    behind = int((_window_end() - walk.turns[1].ts).total_seconds())
    assert counts == _counts(walked=4, tried=3, embedded=2, held=2, behind_seconds=behind)
    assert json.loads(ctx.cursor)[-1] == "first"
    assert ctx.count == 1
    del walk.fail["refused"]
    _holds_end()
    await _pass(ctx.cursor)
    assert walk.embedded == ["first", "other", "refused", "same-org"]


@pytest.mark.asyncio
async def test_holds_outlast_their_pass_and_cost_the_next_no_try(walk, monkeypatch) -> None:
    """An identity whose call was held, and an org whose key a metering gateway refused,
    stay held after the pass until the hold ends: the next pass leaves their turns without a
    try, so holds that took every try of one pass cannot keep the walk from a newer turn."""
    from server.clients._http_errors import CredentialsRefused
    from server.core.errors import ModelCallRefused

    monkeypatch.setattr(repair, "_TRIES_PER_PASS", 2)
    monkeypatch.setattr(repair.settings, "inference_customer_header", "X-Customer")
    walk.turns = [
        _turn(30, "held", writer="human:bob"),
        _turn(29, "refused", org="unpaid-org"),
        _turn(28, "newer", org="other-org"),
    ]
    walk.fail["held"] = ModelCallRefused("the gateway refused the turn's agent", hold_s=60.0)
    walk.fail["refused"] = CredentialsRefused("HTTP 401")
    _, ctx = await _pass()
    assert walk.tried == ["held", "refused"]
    again, _ = await _pass(ctx.cursor)
    assert walk.tried[2:] == ["newer"]
    assert walk.embedded == ["newer"]
    assert (again["tried"], again["held"]) == (1, 2)


@pytest.mark.asyncio
async def test_a_hold_holds_what_the_identity_headers_name(walk, monkeypatch) -> None:
    """The gateway holds the identity its headers name: with headers that name the writer
    and not the user, a writer held for one user's turn is held for its other users' turns,
    which cost no try, while another writer's turn is embedded."""
    from server.core.errors import ModelCallRefused

    monkeypatch.setattr(repair.settings, "inference_identity_headers_json", _BY_WRITER)
    walk.turns = [
        _turn(30, "held", writer="human:bob"),
        _turn(29, "other-user", writer="human:bob", user="u2"),
        _turn(28, "other-writer", writer="human:carol"),
    ]
    walk.fail["held"] = ModelCallRefused("the gateway refused the turn's agent", hold_s=60.0)
    counts, _ = await _pass()
    assert walk.tried == ["held", "other-writer"]
    assert (counts["tried"], counts["held"]) == (2, 2)


@pytest.mark.asyncio
async def test_turns_left_for_later_that_fill_the_pass_are_stepped_past(walk, monkeypatch) -> None:
    """A pass that walks every page it may read with turns left for a later pass steps the
    cursor past them, so one held identity cannot keep the walk from the turns after it."""
    from server.core.errors import ModelCallRefused

    monkeypatch.setattr(repair, "_PAGE", 2)
    monkeypatch.setattr(repair, "_PAGES_PER_PASS", 2)
    walk.turns = [_turn(30 - i, f"bob-{i}", writer="human:bob") for i in range(5)]
    walk.fail["bob-0"] = ModelCallRefused("the gateway refused the turn's agent", hold_s=60.0)
    counts, ctx = await _pass()
    assert walk.tried == ["bob-0"]
    assert json.loads(ctx.cursor)[-1] == "bob-3"
    assert counts["walked"] == 4


@pytest.mark.asyncio
async def test_each_embed_is_for_the_turns_writer_and_user(walk) -> None:
    """The walk's model call names the turn's org, namespace, writer and user, and no
    subject for a turn that names no writer. A turn its namespace's derived shadow holds
    is that namespace's, as its append was."""
    walk.turns = [
        _turn(30, "person"),
        _turn(29, "unwritten", writer=""),
        _turn(28, "kept")._replace(namespace="ns~derived"),
    ]
    await _pass()
    assert walk.attributions == [
        customer.Attribution("o1", "ns", "alice", "u1"),
        customer.Attribution("o1", "ns", "", "u1"),
        customer.Attribution("o1", "ns", "alice", "u1"),
    ]


@pytest.mark.asyncio
async def test_a_shadow_turn_is_read_as_the_copy_walked(walk) -> None:
    """Fails when the walk keys a shadow turn with no label set: the repair would read every
    reader's copy under its msg_id as one turn, so a live copy whose sibling was undone would
    never be repaired, and the vector would be built from the latest copy's text. A turn of
    the namespace is read with every copy, as its other writes read it."""
    kept = _turn(29, "kept")._replace(namespace="ns~derived", label_set_id=9)
    walk.turns = [_turn(30, "plain"), kept]
    await _pass()
    assert [(k.namespace, k.label_sets) for k in walk.keys] == [("ns", None), ("ns~derived", (9,))]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
@pytest.mark.asyncio
async def test_the_walk_reads_a_shadow_turn_with_its_namespace() -> None:
    """Fails when the walk joins a turn's own name to the namespace registry: a turn drawn
    from per-item reads, which its namespace's derived shadow holds, would never be walked,
    and a vector its append did not store would never be repaired. A shadow of a namespace
    that does not record conversations is not read."""
    from server.knowledge.store import conversations as conversation_repo

    class _Dated(LocalCH):
        """clickhouse-local answers a time as text, which the client reads as a datetime."""

        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            rows = await super().query_all(sql, params, **kw)
            return [{**r, "ts": datetime.fromisoformat(r["ts"])} for r in rows]

    at = (_NOW - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    ch = _Dated(
        ddl("namespaces"),
        ddl("conversations"),
        ddl_less_vector_codec("conversation_embeddings"),
        "INSERT INTO loom.namespaces (org, namespace, active, conversation_logging_enabled)"
        " VALUES ('o', 'ns', true, true), ('o', 'quiet', true, false)",
        "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role,"
        f" content, ts, label_set_id) VALUES ('o', 'ns', 'a', 't', 'm0', 'user', 'x', '{at}', 0),"
        f" ('o', 'ns~derived', 'a', 't', 'm1', 'user', 'y', '{at}', 9),"
        f" ('o', 'quiet~derived', 'a', 't', 'm2', 'user', 'z', '{at}', 9)",
    )
    after = WalkedTurn(_NOW - timedelta(days=1), "", "", "", "", "")
    turns = await conversation_repo.turns_to_embed(
        after, since=after.ts, until=_NOW, limit=10, ch=ch
    )
    assert [(t.namespace, t.msg_id, t.label_set_id) for t in turns] == [
        ("ns", "m0", 0),
        ("ns~derived", "m1", 9),
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
@pytest.mark.asyncio
async def test_a_retired_row_counts_in_a_namespace_and_not_in_its_shadow() -> None:
    """Fails when the walk counts only live rows in a namespace: a turn a compaction removed
    under the Postgres authority carries no stamp and keeps only its retired row, so every
    such turn would be walked, each costing a repair that leaves it as deleted. In the
    derived shadow only a live row counts, so a copy whose sibling's row was retired is
    walked."""
    from server.knowledge.store import conversations as conversation_repo

    class _Dated(LocalCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            rows = await super().query_all(sql, params, **kw)
            return [{**r, "ts": datetime.fromisoformat(r["ts"])} for r in rows]

    at = (_NOW - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    gone = (_NOW - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
    ch = _Dated(
        ddl("namespaces"),
        ddl("conversations"),
        ddl_less_vector_codec("conversation_embeddings"),
        "INSERT INTO loom.namespaces (org, namespace, active, conversation_logging_enabled)"
        " VALUES ('o', 'ns', true, true)",
        "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role,"
        f" content, ts, label_set_id) VALUES ('o', 'ns', 'a', 't', 'm0', 'user', 'x', '{at}', 0),"
        f" ('o', 'ns~derived', 'a', 't', 'm1', 'user', 'y', '{at}', 9)",
        "INSERT INTO loom.conversation_embeddings (org, namespace, agent, thread_id, msg_id,"
        " role, embedding_model, embedding_dim, label_set_id, ts, tombstoned_at) VALUES"
        f" ('o', 'ns', 'a', 't', 'm0', 'user', 'm', 2, 0, '{at}', '{gone}'),"
        f" ('o', 'ns~derived', 'a', 't', 'm1', 'user', 'm', 2, 7, '{at}', '{gone}')",
    )
    after = WalkedTurn(_NOW - timedelta(days=1), "", "", "", "", "")
    turns = await conversation_repo.turns_to_embed(
        after, since=after.ts, until=_NOW, limit=10, ch=ch
    )
    assert [(t.namespace, t.msg_id) for t in turns] == [("ns~derived", "m1")]


@pytest.mark.asyncio
async def test_a_walk_held_on_its_first_turn_reports_how_far_it_trails(walk, monkeypatch) -> None:
    """A walk with no cursor that is held on the first turn of its window reports how far
    that turn trails the window's end, not the window's length."""
    from server.core.errors import ProviderUnavailableError

    published: list[float] = []
    monkeypatch.setattr(repair.metrics_gauges, "set_conversation_embed_lag", published.append)
    walk.turns = [_turn(30, "held")]
    walk.fail["held"] = ProviderUnavailableError("the embedder did not answer")
    counts, _ = await _pass()
    behind = int((_window_end() - walk.turns[0].ts).total_seconds())
    assert behind == 25 * 60
    assert counts == _counts(tried=1, behind_seconds=behind)
    assert published == [behind]


@pytest.mark.asyncio
async def test_a_store_that_cannot_answer_fails_the_pass_at_that_turn(walk) -> None:
    """The supervisor retries a failed pass from its cursor, the turn before the failure."""
    from server.core.errors import BackendUnavailableError

    walk.turns = [_turn(30, "first"), _turn(29, "down"), _turn(28, "later")]
    walk.fail["down"] = BackendUnavailableError("ClickHouse is unavailable")
    ctx = pass_context.begin("conversation_embed_repair")
    try:
        with pytest.raises(BackendUnavailableError):
            await repair.run_pass()
    finally:
        pass_context.clear()
    assert walk.embedded == ["first"]
    assert json.loads(ctx.cursor)[-1] == "first"


@pytest.mark.asyncio
async def test_a_gate_that_shuts_mid_pass_holds_the_cursor(walk) -> None:
    """A cell gate that shuts during a walk stops it at the last turn it walked: the turns
    after it are embedded once the gate opens, not stepped past."""
    walk.turns = [_turn(30, "first"), _turn(29, "second"), _turn(28, "third")]
    walk.shut_after = "first"
    counts, ctx = await _pass()
    assert walk.tried == ["first"]
    assert json.loads(ctx.cursor)[-1] == "first"
    assert counts["walked"] == 1
    walk.shut = False
    walk.shut_after = ""
    await _pass(ctx.cursor)
    assert walk.embedded == ["first", "second", "third"]


@pytest.mark.asyncio
async def test_a_pass_stopped_mid_walk_holds_the_cursor(walk) -> None:
    """A pass stopped during a walk, by the supervisor or a lease no longer fresh, tries no
    turn after the one it was on."""
    walk.turns = [_turn(30, "first"), _turn(29, "second"), _turn(28, "third")]
    walk.stop_after = "first"
    counts, ctx = await _pass()
    assert walk.tried == ["first"]
    assert json.loads(ctx.cursor)[-1] == "first"
    assert counts["walked"] == 1


@pytest.mark.asyncio
async def test_a_pass_short_of_time_for_another_try_holds_the_cursor(walk, monkeypatch) -> None:
    """With less time left than the longest try, the pass stops at the turn instead of being
    cut by the supervisor."""
    walk.turns = [_turn(30, "first"), _turn(29, "second")]
    longest = repair._try_s()
    monkeypatch.setattr(
        repair.pass_context, "time_left", lambda: longest - 1 if walk.tried else longest
    )
    counts, ctx = await _pass()
    assert walk.tried == ["first"]
    assert json.loads(ctx.cursor)[-1] == "first"
    behind = int((_window_end() - walk.turns[1].ts).total_seconds())
    assert counts == _counts(walked=1, tried=1, embedded=1, behind_seconds=behind)


@pytest.mark.asyncio
async def test_a_shut_gate_or_an_empty_window_walks_nothing(walk, monkeypatch) -> None:
    counts, _ = await _pass()
    assert counts["walked"] == 0

    async def shut():
        return None

    monkeypatch.setattr(repair.org_registry, "work_refused", shut)
    walk.turns = [_turn(30, "waiting")]
    walk.pages.clear()
    counts, _ = await _pass()
    assert (counts["walked"], walk.pages, walk.embedded) == (0, [], [])


def test_the_lag_gauge_ages_a_published_lag_and_drops_a_stale_one(monkeypatch) -> None:
    """`loom.conversation.embed_repair_lag_seconds` grows while no pass publishes again, a
    caught-up walk reads 0, and a process whose last pass is over an hour old reports
    none."""
    from server.observability import metrics_gauges

    monkeypatch.setattr(metrics_gauges, "_conversation_embed_lag", [])
    reading = metrics_gauges._aged_lag(metrics_gauges._conversation_embed_lag)
    assert reading(None) == []
    metrics_gauges.set_conversation_embed_lag(120)
    [observed] = reading(None)
    assert 120 <= observed.value < 130
    held = metrics_gauges._conversation_embed_lag
    held[:] = [(120.0, held[0][1] - 600)]
    [observed] = reading(None)
    assert 720 <= observed.value < 730
    metrics_gauges.set_conversation_embed_lag(0)
    [observed] = reading(None)
    assert observed.value == 0
    held[:] = [(120.0, held[0][1] - metrics_gauges._LAG_FRESH_S - 1)]
    assert reading(None) == []


@pytest.mark.asyncio
async def test_the_walks_read_is_sequential() -> None:
    """The cursor steps past every turn the walk's read leaves out, so no replica behind the
    writes answers it."""
    from server.core.ch import sequential_reads_active
    from server.knowledge.store import conversations as conversation_repo

    sequential: list[bool] = []

    class _CH:
        async def query_all(self, sql, params):
            sequential.append(sequential_reads_active())
            return []

    after = WalkedTurn(_NOW - timedelta(days=1), "", "", "", "", "")
    await conversation_repo.turns_to_embed(after, since=after.ts, until=_NOW, limit=10, ch=_CH())
    assert sequential == [True]


@pytest.mark.asyncio
async def test_under_postgres_the_walk_reads_an_owing_orgs_switch_from_the_head(
    monkeypatch,
) -> None:
    """A cell-wide read of the registry's mirror declares a patch scope: an org owing a
    registry delivery has its rows from the Postgres head, so the walk neither waits on the
    delivery nor steps past that org's turns."""
    from server.core import pg, pg_mirrors
    from server.knowledge.store import conversations as conversation_repo
    from tests.unit.ch_fake import RecordingCH

    head_reads: list[list[str]] = []

    async def fetch(sql: str, orgs: list[str], *args: object) -> list[dict[str, object]]:
        head_reads.append(orgs)
        row = {"org": "b", "namespace": "ns", "active": True, "conversation_logging_enabled": True}
        return [row]

    async def behind(names: list[str], params: dict[str, object]) -> str:
        reading = pg_mirrors._reading.get()
        assert reading is not None and reading.scope.kind == "patch"
        assert reading.scope.read is not None
        params["mirror_behind"] = ["b"]
        params[pg_mirrors.PATCH_PARAM] = await reading.scope.read(["b"])
        return " AND org NOT IN {mirror_behind:Array(String)}"

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg_mirrors, "behind", behind)
    ch = RecordingCH(strict=False)
    after = WalkedTurn(_NOW - timedelta(days=1), "", "", "", "", "")
    await conversation_repo.turns_to_embed(after, since=after.ts, until=_NOW, limit=10, ch=ch)
    [statement] = ch.calls
    assert head_reads == [["b"]]
    assert "FROM loom.namespaces FINAL WHERE 1 AND org NOT IN" in statement.sql
    assert "UNION ALL" in statement.sql
    assert statement.params["mirror_behind"] == ["b"]


@pytest.mark.parametrize("provider", ["openai", "bedrock"])
def test_the_deadline_holds_the_longest_try_after_the_time_tries_start(
    monkeypatch, provider
) -> None:
    """The longest try follows the live settings: its statements, the thread lock's wait,
    and the embed and the probe after it, each with its retries and the request in flight.
    The pass deadline is a worker's usual one, in which tries start, and that try after
    it."""
    from server.workers import registry

    settings = repair.settings
    monkeypatch.setattr(settings, "embedding_provider", provider)
    monkeypatch.setattr(settings, "embedding_retry_total_s", 600.0)
    request_s = (
        settings.llm_request_timeout_s if provider == "bedrock" else settings.http_client_timeout_s
    )
    assert repair._try_s() == 30 + 30 + 2 * (600 + request_s)
    usual = registry.default_max_pass_seconds(settings.conversation_embed_repair_interval_seconds)
    spec = registry.worker_spec("conversation_embed_repair")
    assert spec.deadline_seconds() == usual + repair._try_s()


async def test_backfill_failure_does_not_stall_embed_repair(walk, monkeypatch) -> None:
    order: list[str] = []

    async def tracked_walk(turns, run):
        order.append("walk")
        return len(turns)

    async def failing_backfill(*_a: object, **_kw: object) -> int:
        order.append("backfill")
        raise RuntimeError("Query exceeded max_execution_time")

    walk.turns = [_turn(5, "m1")]
    monkeypatch.setattr(repair, "_walk", tracked_walk)
    monkeypatch.setattr(repair.conversation_repo, "backfill_embedding_repos", failing_backfill)
    counts, ctx = await _pass()
    assert order == ["walk", "backfill"]
    assert counts["repos_backfilled"] == 0
    assert counts["behind_seconds"] == 0
    first = ctx.first()
    assert first is not None
    assert first[0] == "conversation embedding repo backfill"
    assert "max_execution_time" in first[2]


async def test_backfill_narrows_since_only_after_clean_complete_pass(walk, monkeypatch) -> None:
    seen_since: list[datetime] = []
    outcomes = iter([(0, False), (0, True), (0, True), (1, False), (0, True)])

    async def tracked_backfill(*, since: datetime, status: dict[str, bool] | None = None, **_kw):
        seen_since.append(since)
        written, ok = next(outcomes)
        if status is not None:
            status["admitted_complete"] = ok
            status["complete"] = False
        return written

    monkeypatch.setattr(repair, "_REPO_BACKFILL_STATE", repair._RepoBackfillState())
    monkeypatch.setattr(repair.conversation_repo, "backfill_embedding_repos", tracked_backfill)
    window_s = repair.settings.conversation_embed_repair_window_seconds
    full_since = walk.now - timedelta(seconds=window_s)
    # Pass 1: incomplete -> watermark does not advance; Pass 2 still scans full window.
    await _pass()
    assert seen_since[-1] == full_since
    await _pass()
    assert seen_since[-1] == full_since
    # Pass 2 completed cleanly -> Pass 3 narrows to the overlap around the clean watermark.
    first_clean = walk.now
    walk.now = first_clean + timedelta(minutes=10)
    await _pass()
    expected = first_clean - timedelta(seconds=2 * repair.conversations.STORE_GRACE_S)
    assert seen_since[-1] == expected
    # Pass 3 was clean on a short scan, which must NOT advance full_at past first_clean.
    # Once the periodic full-sweep interval elapses, Pass 4 revisits the full window.
    every_s = repair._repo_backfill_full_sweep_seconds()
    walk.now = first_clean + timedelta(seconds=every_s)
    await _pass()
    assert seen_since[-1] == walk.now - timedelta(seconds=window_s)
    # Pass 4 wrote a row -> Pass 5 immediately revisits the full window again.
    walk.now = walk.now + timedelta(minutes=1)
    await _pass()
    assert seen_since[-1] == walk.now - timedelta(seconds=window_s)


async def test_backfill_revisits_full_window_when_refused_org_resumes(walk, monkeypatch) -> None:
    seen_since: list[datetime] = []
    refused_orgs = ["off-org"]

    async def dynamic_refused():
        return list(refused_orgs)

    async def tracked_backfill(*, since: datetime, status: dict[str, bool] | None = None, **_kw):
        seen_since.append(since)
        if status is not None:
            status["admitted_complete"] = True
            status["complete"] = not refused_orgs
        return 0

    monkeypatch.setattr(repair, "_REPO_BACKFILL_STATE", repair._RepoBackfillState())
    monkeypatch.setattr(repair.org_registry, "work_refused", dynamic_refused)
    monkeypatch.setattr(repair.conversation_repo, "backfill_embedding_repos", tracked_backfill)
    window_s = repair.settings.conversation_embed_repair_window_seconds

    # Pass 1: clean full pass while off-org is refused.
    await _pass()
    assert seen_since[-1] == walk.now - timedelta(seconds=window_s)

    # Pass 2: same refused org -> narrowed short scan; org-b newly refused during short scan.
    refused_orgs[:] = ["off-org", "org-b"]
    t_clean = walk.now
    walk.now = t_clean + timedelta(minutes=5)
    await _pass()
    assert seen_since[-1] == t_clean - timedelta(seconds=2 * repair.conversations.STORE_GRACE_S)

    # Pass 3: org-b resumes -> immediately revisits the full window.
    refused_orgs[:] = ["off-org"]
    walk.now = walk.now + timedelta(minutes=1)
    await _pass()
    assert seen_since[-1] == walk.now - timedelta(seconds=window_s)

    # Pass 4: off-org also resumes -> immediately revisits the full window.
    refused_orgs[:] = []
    walk.now = walk.now + timedelta(minutes=1)
    await _pass()
    assert seen_since[-1] == walk.now - timedelta(seconds=window_s)


async def test_backfill_revisits_full_window_on_backward_clock_jump(walk, monkeypatch) -> None:
    seen_since: list[datetime] = []

    async def tracked_backfill(*, since: datetime, status: dict[str, bool] | None = None, **_kw):
        seen_since.append(since)
        if status is not None:
            status["admitted_complete"] = True
            status["complete"] = True
        return 0

    monkeypatch.setattr(repair, "_REPO_BACKFILL_STATE", repair._RepoBackfillState())
    monkeypatch.setattr(repair.conversation_repo, "backfill_embedding_repos", tracked_backfill)
    window_s = repair.settings.conversation_embed_repair_window_seconds
    await _pass()
    walk.now = walk.now - timedelta(minutes=5)
    await _pass()
    assert seen_since[-1] == walk.now - timedelta(seconds=window_s)
