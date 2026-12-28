"""The writes that end a turn or edit a source's status send its state notice once that
write returned and the sources lease is released, whatever ends the call after it, a
cancellation included: a turn's end, a worker's commit and an edit of the sync detail
(`edit_sync_detail`). A write that raises sends nothing. Only a shared or worker source
shared with its namespace sends."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import pytest

from server.knowledge.app import source_state_notices, source_sync
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import sources as app
from server.knowledge.domain.source_state_notices import NOTIFIED
from server.knowledge.domain.sources import MIRRORED_ACCESS, NAMESPACE_ACCESS
from server.knowledge.domain.sync_health import FAILING
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_source_worker_ops import _claim, _commit, _done, _sync_now, _World
from tests.unit.test_source_worker_ops import world as world  # the fixture

NAME = "design-decks"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
# The notice spacing the settings default to (`source_probe_interval_seconds`).
SPACING_S = 300


class _Announced(list[tuple[str, dict[str, Any]]]):
    """The (event, change) pairs announced, each change with `stored`: the notice record
    the source's stored state held when it was announced, read by `read_stored`. `held`
    says whether a sources lease is held, and `leased` counts those taken."""

    def __init__(self) -> None:
        super().__init__()
        self.read_stored: Any = lambda: None
        self.held = False
        self.leased = 0


@pytest.fixture
def announced(monkeypatch: pytest.MonkeyPatch) -> _Announced:
    """Requested after `world`, whose sources lease it wraps: an announcement made while
    the lease is held fails the call. An announcement suspends before it lands, as its
    outbox insert does, so a cancelled request is cancelled there."""
    sent = _Announced()
    inner = app.sources_lease

    @contextlib.asynccontextmanager
    async def lease(org: str, namespace: str, **kw: Any) -> AsyncIterator[None]:
        async with inner(org, namespace, **kw):
            sent.held, sent.leased = True, sent.leased + 1
            try:
                yield
            finally:
                sent.held = False

    async def announce(changes: Any, **_: Any) -> bool:
        assert not sent.held, "announced while the sources lease is held"
        await asyncio.sleep(0)
        sent.extend((event, {**change, "stored": sent.read_stored()}) for event, change in changes)
        return True

    monkeypatch.setattr(app, "sources_lease", lease)
    monkeypatch.setattr(source_state_notices.webhooks, "announce", announce)
    return sent


def _stored_notice(fake: _Store) -> Any:
    return json.loads(fake.states[NAME]["detail"]).get(NOTIFIED)


def _states(announced: _Announced) -> list[tuple[str, str]]:
    return [(c["previous_state"], c["source_state"]) for _, c in announced]


def _turn(status: str) -> source_sync.TurnResult:
    turn = source_sync.TurnResult()
    turn.status = status
    return turn


def _added(fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced) -> Any:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    monkeypatch.setattr(source_sync, "store", fake)
    announced.read_stored = lambda: _stored_notice(fake)
    return fake.rows[(ORG, NS, NAME)]


def test_a_turn_that_fails_an_ok_source_sends_one_notice_after_its_write(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced
) -> None:
    src = _added(fake, monkeypatch, announced)
    asyncio.run(source_sync._write_state(src, {}, _turn("ok")))
    assert announced == []
    for _ in range(2):
        asyncio.run(source_sync._write_state(src, fake.states[NAME], _turn("failed")))
    [(event, change)] = announced
    assert event == "source.state_changed" and announced.leased
    assert (change["org"], change["namespace"], change["source_id"]) == (ORG, NS, src.source_id)
    # Announced once the state holding its record was written.
    assert change["stored"]["state"] == "failed" and change["stored"]["at"] == change["at"]
    asyncio.run(source_sync._write_state(src, fake.states[NAME], _turn("ok")))
    assert _states(announced) == [("ok", "failed"), ("failed", "ok")]


@pytest.mark.parametrize("held", ["rate_limited", "upstream_budget_unavailable"])
def test_a_failing_sources_turn_that_sent_nothing_is_no_recovery(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced, held: str
) -> None:
    """A turn its upstream budget paused or could not draw on before it listed anything
    synced nothing: between two failed turns, each past the spacing, it sends no recovery
    and the next failure no new failure. The turn that syncs sends the recovery."""
    src = _added(fake, monkeypatch, announced)
    clock = iter(T0 + timedelta(seconds=(SPACING_S + 1) * n) for n in range(9))
    monkeypatch.setattr(source_state_notices, "utc_now", lambda: next(clock))
    asyncio.run(source_sync._write_state(src, {}, _turn("failed")))
    for status in (held, "failed", held, "ok"):
        asyncio.run(source_sync._write_state(src, fake.states[NAME], _turn(status)))
    assert _states(announced) == [("ok", "failed"), ("failed", "ok")]


def test_a_failing_sources_turn_that_wrote_before_its_limit_sends_the_recovery(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced
) -> None:
    """The upstream answered the turn until a rate limit stopped it: it synced, partly,
    and ends the failure."""
    src = _added(fake, monkeypatch, announced)
    asyncio.run(source_sync._write_state(src, {}, _turn("failed")))
    turn = _turn("rate_limited")
    turn.documents_seen, turn.changed = 20, 5
    asyncio.run(source_sync._write_state(src, fake.states[NAME], turn))
    assert _states(announced) == [("ok", "failed"), ("failed", "ok")]


def test_a_turn_whose_lease_release_fails_after_its_write_still_sends(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced
) -> None:
    """The stored record holds the move back from every later write, so a failure after
    the write returned must not lose the notice."""
    src = _added(fake, monkeypatch, announced)

    @contextlib.asynccontextmanager
    async def unreleased(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        yield
        raise RuntimeError("lease not released")

    monkeypatch.setattr(app, "sources_lease", unreleased)
    with pytest.raises(RuntimeError):
        asyncio.run(source_sync._write_state(src, {}, _turn("failed")))
    assert _states(announced) == [("ok", "failed")]
    assert announced[0][1]["stored"]["state"] == "failed"


def test_a_turn_cancelled_after_its_write_still_sends(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced
) -> None:
    """The request is cancelled once the write returned, and anyio cancels it again at
    every await: the announcement still lands, then the cancellation goes on."""
    src = _added(fake, monkeypatch, announced)
    write = fake.write_state

    async def cancelled_turn() -> bool:
        with anyio.CancelScope() as scope:

            async def written_then_cancelled(*args: Any, **kwargs: Any) -> Any:
                written = await write(*args, **kwargs)
                scope.cancel()
                return written

            monkeypatch.setattr(fake, "write_state", written_then_cancelled)
            await source_sync._write_state(src, {}, _turn("failed"))
        return scope.cancelled_caught

    assert asyncio.run(cancelled_turn())
    assert _states(announced) == [("ok", "failed")]
    assert announced[0][1]["stored"]["state"] == "failed"


def test_a_turn_whose_write_raises_sends_nothing(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced
) -> None:
    src = _added(fake, monkeypatch, announced)

    async def refused(*_: Any, **__: Any) -> None:
        raise RuntimeError("write refused")

    monkeypatch.setattr(fake, "write_state", refused)
    with pytest.raises(RuntimeError):
        asyncio.run(source_sync._write_state(src, {}, _turn("failed")))
    assert announced == []


@pytest.mark.parametrize("mode", ["shared", "connected"])
def test_a_mirrored_or_connected_sources_turn_sends_none(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced, mode: str
) -> None:
    """A connected source is created mirrored, as a person's account reads it."""
    src = _added(fake, monkeypatch, announced)
    mirrored = dataclasses.replace(
        src, access=MIRRORED_ACCESS, credential_mode=mode, owner_subject="ana@example.com"
    )
    fake.rows[(ORG, NS, NAME)] = mirrored
    asyncio.run(source_sync._write_state(mirrored, {}, _turn("failed")))
    assert announced == []


@pytest.mark.parametrize(
    ("access", "mode"),
    [
        (MIRRORED_ACCESS, "shared"),
        (MIRRORED_ACCESS, "connected"),
        # Rows no path writes: a namespace administrator still reads neither status.
        (NAMESPACE_ACCESS, "connected"),
        (NAMESPACE_ACCESS, "crawl"),
        # A mode a later build writes: this build does not know who reads its status.
        (NAMESPACE_ACCESS, "delegated"),
    ],
)
def test_a_source_whose_status_not_every_admin_reads_records_no_notice(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced, access: str, mode: str
) -> None:
    """The same failing detail records a notice once the source is a shared one of its
    namespace."""
    src = _added(fake, monkeypatch, announced)
    detail = {"status": "failed"}
    hidden = dataclasses.replace(src, access=access, credential_mode=mode)
    assert source_state_notices.record(hidden, detail) is None and NOTIFIED not in detail
    shared = dataclasses.replace(src, access=NAMESPACE_ACCESS, credential_mode="shared")
    assert source_state_notices.record(shared, detail) is not None


def test_a_commit_to_needs_reconnect_sends_one_notice(world: _World, announced: _Announced) -> None:
    src = world.assign()
    assert src.access == NAMESPACE_ACCESS
    announced.read_stored = lambda: world.detail().get(NOTIFIED)
    _done(_claim().claim, listing="partial", error="reconnect_required")
    [(_, change)] = announced
    assert announced.leased
    assert (change["previous_state"], change["source_state"]) == ("ok", "needs_reconnect")
    assert change["source_id"] == src.source_id
    assert change["stored"]["state"] == "needs_reconnect"


def test_a_commit_whose_step_after_its_write_fails_still_sends(
    world: _World, announced: _Announced, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.assign()

    def unverified(src: Any) -> None:
        raise RuntimeError("cache not cleared")

    monkeypatch.setattr(turns, "_verified", unverified)
    with pytest.raises(RuntimeError):
        _done(_claim().claim, listing="partial", error="reconnect_required")
    assert _states(announced) == [("ok", "needs_reconnect")]


def test_a_commit_into_a_status_that_waits_for_a_person_is_sent_within_the_spacing(
    world: _World, announced: _Announced, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source that needs a person starts no turn until one acts, so a notice the
    spacing held back would wait for that act while the receiver reads `ok`: the token
    that breaks again 120 seconds after the first break is sent at once."""
    world.assign()
    monkeypatch.setattr(source_state_notices, "utc_now", lambda: world.now)
    _done(_claim().claim, listing="partial", error="reconnect_required")
    world.tick(90)
    _sync_now()  # the person reconnects and asks for a turn
    _done(_claim().claim, listing="partial")
    world.tick(30)
    _done(_claim().claim, listing="partial", error="reconnect_required")
    assert _states(announced) == [
        ("ok", "needs_reconnect"),
        ("needs_reconnect", "ok"),
        ("ok", "needs_reconnect"),
    ]
    assert _claim().status == "none"


def test_a_rate_limited_commit_sends_nothing(
    world: _World, announced: _Announced, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker source's rate-limited turn ends `failed` with the reason and waits out the
    limit: one that listed nothing sends no notice, as for a native turn that reads
    `rate_limited`, and no recovery of a failing source."""
    world.assign()
    monkeypatch.setattr(source_state_notices, "utc_now", lambda: world.now)
    _done(_claim().claim, listing="partial", error="rate_limited")
    assert world.detail()["status"] == "failed" and announced == []
    for error in ("upstream_unavailable", "rate_limited", "upstream_unavailable"):
        world.tick(SPACING_S + 1)
        _sync_now()
        _done(_claim().claim, listing="partial", error=error)
    assert _states(announced) == [("ok", "failed")]


def test_a_rate_limited_commit_that_listed_documents_ends_the_failure(
    world: _World, announced: _Announced
) -> None:
    world.assign()
    _done(_claim().claim, listing="partial", error="upstream_unavailable")
    world.tick(SPACING_S + 1)
    _sync_now()
    counts = {"listed": 20, "uploaded": 5}
    _done(_claim().claim, listing="partial", error="rate_limited", counts=counts)
    assert _states(announced) == [("ok", "failed"), ("failed", "ok")]


def test_a_commit_partway_through_a_turn_is_no_recovery_from_a_rate_limited_one(
    world: _World, announced: _Announced
) -> None:
    """A commit writes the running turn's counts, but its status only on the turn's last
    commit: the next turn's first commit, which listed documents, beside the last turn's
    rate-limited status is no recovery."""
    world.assign()
    _done(_claim().claim, listing="partial", error="upstream_unavailable")
    world.tick(SPACING_S + 1)
    _sync_now()
    _done(_claim().claim, listing="partial", error="rate_limited")
    world.tick(SPACING_S + 1)
    _sync_now()
    _commit(_claim().claim, counts={"listed": 20})
    assert world.detail()["reason"] == "rate_limited"
    assert _states(announced) == [("ok", "failed")]


@pytest.mark.parametrize("status", sorted(FAILING))
def test_an_edit_that_sets_then_clears_a_failing_status_sends_two_notices(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced, status: str
) -> None:
    """An edit through `edit_sync_detail` that changes the status sends its notice."""
    src = _added(fake, monkeypatch, announced)

    def set_to(value: str) -> Any:
        def edit(detail: dict[str, Any]) -> bool:
            detail["status"] = value
            return True

        return edit

    assert asyncio.run(app.edit_sync_detail(src, set_to(status)))
    assert asyncio.run(app.edit_sync_detail(src, set_to("")))
    assert _states(announced) == [("ok", status), (status, "ok")] and announced.leased
    assert announced[-1][1]["stored"]["state"] == "ok"


def test_an_edit_that_declines_sends_nothing(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, announced: _Announced
) -> None:
    src = _added(fake, monkeypatch, announced)
    assert not asyncio.run(app.edit_sync_detail(src, lambda detail: False))
    assert announced == []
