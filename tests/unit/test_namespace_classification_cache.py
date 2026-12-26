"""The classification lookup is an authorization input: one
statement per org, a short TTL, the last good snapshot on error while it is younger
than the stale bound, and a raise — never an empty set — when there is nothing to
serve. The same statement notes the org's closed rows, which a refusal's join hint
leaves out. The ClickHouse read is the process's: a call a snapshot may stand in for
waits for it at most `STAND_IN_WAIT_S`, and a call with none waits for the read."""

from __future__ import annotations

import asyncio
import logging
import types
from collections.abc import Awaitable
from typing import Any

import pytest

import server.identity.app.namespace_classification as nc
from server.auth.directory import ClassificationUnavailable
from server.core import tenant_pool
from server.core.ch import (
    current_query_tag,
    decision_reads_var,
    query_tag,
    quota_key_var,
    set_quota_key,
    statement_timeout,
    statement_timeout_var,
)
from server.core.diagnostics import private_work, public_diagnostics
from server.core.errors import BackendTimeoutError
from server.core.logging_config import log_value
from server.core.polled_copy import STAND_IN_WAIT_S
from server.settings import settings
from tests.unit.ch_fake import RecordingCH, chdb_error, server_error
from tests.unit.clock_fake import ManualClock, idle_time


class _Client:
    def __init__(self, rows=None, fail: bool = False) -> None:
        self.rows = rows or []
        self.fail = fail
        self.calls = 0

    async def query_all(self, sql, params=None):
        self.calls += 1
        if self.fail:
            raise RuntimeError("ch down")
        assert "classification = 'restricted'" in sql and "FINAL" in sql
        assert params == {"org": "clickhouse"}
        return list(self.rows)


def _row(namespace: str, *, restricted: bool = True, closed: bool = False) -> dict:
    return {"namespace": namespace, "restricted": restricted, "closed": closed}


@pytest.fixture(autouse=True)
def _fresh():
    nc._reset_for_tests()
    yield
    nc._reset_for_tests()  # cancels a read a test left under way


@pytest.mark.asyncio
async def test_one_statement_per_org_within_ttl(monkeypatch) -> None:
    import server.core.ch as ch

    client = _Client(rows=[_row("code-example-private"), _row("")])
    monkeypatch.setattr(ch, "get_client", lambda: client)
    assert await nc.restricted_set("clickhouse") == frozenset({"code-example-private"})
    assert await nc.restricted_set("clickhouse") == frozenset({"code-example-private"})
    assert client.calls == 1


@pytest.mark.asyncio
async def test_error_serves_last_good_snapshot(monkeypatch) -> None:
    import server.core.ch as ch

    client = _Client(rows=[_row("tracker-ops-restricted")])
    monkeypatch.setattr(ch, "get_client", lambda: client)
    assert await nc.restricted_set("clickhouse") == frozenset({"tracker-ops-restricted"})
    client.fail = True
    nc._cache["clickhouse"] = (0.0, nc._cache["clickhouse"][1])  # expire
    assert await nc.restricted_set("clickhouse") == frozenset({"tracker-ops-restricted"})


class _Directory:
    """`loom.namespaces` behind the ClickHouse fake: each org's restricted names, or
    `error` raised by every read while `down`."""

    def __init__(self, error: Exception) -> None:
        self.restricted: dict[str, set[str]] = {}
        self.error = error
        self.down = False

    def answer(self, sql: str, params: dict) -> list[dict]:
        if self.down:
            raise self.error
        orgs = {o for v in params.values() for o in (v if isinstance(v, list) else [v])}
        return [
            {"org": org, "namespace": ns, "restricted": True, "closed": False}
            for org in sorted(orgs)
            for ns in sorted(self.restricted.get(org, ()))
        ]


@pytest.fixture(params=["clickhouse", "chdb"])
def directory(request, monkeypatch) -> _Directory:
    """The failure as the ClickHouse server's driver raises it, and as Loom Lite's chDB
    engine does."""
    error = (
        server_error("Timeout exceeded: elapsed 30 seconds", code=159)
        if request.param == "clickhouse"
        else chdb_error("Memory limit exceeded", code=241)
    )
    found = _Directory(error)
    RecordingCH().on("FROM loom.namespaces FINAL", found.answer).install(monkeypatch)
    return found


@pytest.fixture
def clock(monkeypatch) -> ManualClock:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(nc, "time", types.SimpleNamespace(monotonic=clock.monotonic))
    return clock


@pytest.mark.asyncio
async def test_a_failed_read_serves_the_last_snapshot_only_within_the_stale_bound(
    directory, clock
) -> None:
    """Fails when a failed read serves the last good snapshot however old it is: a
    restriction stored after it, `vault-2` here, then stays unenforced (a `*` claim
    reads it) for as long as the reads fail, not for the bound a token check has."""
    bound = settings.jwt_revocation_max_stale_seconds
    directory.restricted["clickhouse"] = {"vault"}
    assert await nc.is_restricted("clickhouse", "vault")
    directory.down = True
    directory.restricted["clickhouse"].add("vault-2")  # stored after the snapshot
    clock.advance(nc._TTL_S)  # lapsed: each call reads again, and fails
    assert not await nc.is_restricted("clickhouse", "vault-2")
    clock.advance(bound - nc._TTL_S - 1)  # the snapshot's read began 1 s short of it
    assert await nc.restricted_set("clickhouse") == {"vault"}
    clock.advance(1)
    for _ in range(2):  # and every later call while the reads fail
        with pytest.raises(ClassificationUnavailable):
            await nc.is_restricted("clickhouse", "vault-2")
    directory.down = False
    assert await nc.is_restricted("clickhouse", "vault-2")


@pytest.mark.asyncio
async def test_a_read_across_orgs_refuses_once_one_snapshot_is_past_the_stale_bound(
    directory, clock
) -> None:
    """Fails when the read of several orgs serves an org's last snapshot however old."""
    bound = settings.jwt_revocation_max_stale_seconds
    directory.restricted = {"acme": {"vault"}, "clickhouse": {"code-private"}}
    assert await nc.restricted_sets(["acme"]) == {"acme": {"vault"}}
    clock.advance(bound / 2)
    assert await nc.restricted_sets(["clickhouse"]) == {"clickhouse": {"code-private"}}
    directory.down = True
    clock.advance(bound / 2 - 1)  # both lapsed; acme's read began 1 s short of the bound
    both = {"acme": {"vault"}, "clickhouse": {"code-private"}}
    assert await nc.restricted_sets(["acme", "clickhouse"]) == both
    clock.advance(1)  # acme's is past it, clickhouse's is not
    with pytest.raises(ClassificationUnavailable):
        await nc.restricted_sets(["acme", "clickhouse"])
    assert await nc.restricted_sets(["clickhouse"]) == {"clickhouse": {"code-private"}}
    directory.down = False
    directory.restricted["acme"].add("vault-2")
    both = {"acme": {"vault", "vault-2"}, "clickhouse": {"code-private"}}
    assert await nc.restricted_sets(["acme", "clickhouse"]) == both


@pytest.mark.asyncio
async def test_past_the_stale_bound_every_namespace_may_be_closed(directory, clock) -> None:
    """Fails when, once the reads have failed past the bound, a refusal's join hint and an
    MCP suggestion still take a namespace as open on the old snapshot's word."""
    bound = settings.jwt_revocation_max_stale_seconds
    directory.restricted["clickhouse"] = {"vault"}
    await nc.restricted_set("clickhouse")
    assert not nc.may_be_closed("clickhouse", "code-open")
    directory.down = True
    clock.advance(bound - 1)
    await nc.restricted_set("clickhouse")  # the old snapshot still stands in
    assert not nc.may_be_closed("clickhouse", "code-open")
    clock.advance(1)
    assert nc.may_be_closed("clickhouse", "code-open")
    directory.down = False
    await nc.restricted_set("clickhouse")
    assert not nc.may_be_closed("clickhouse", "code-open")


def test_a_head_snapshot_past_the_stale_bound_leaves_every_namespace_maybe_closed(
    clock,
) -> None:
    """The Postgres head's snapshot carries when its read began into the same check."""
    from server.core.registry_snapshots import Snapshot

    rules = {"code-closed": (False, True, None)}
    nc._served("clickhouse", Snapshot(rules, began=clock.t, mark=0, expires=clock.t + 30))
    assert nc.may_be_closed("clickhouse", "code-closed")
    assert not nc.may_be_closed("clickhouse", "code-open")
    clock.advance(settings.jwt_revocation_max_stale_seconds)
    assert nc.may_be_closed("clickhouse", "code-open")


class _Held:
    """A directory read that answers the rows from before a write once `release` is set."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def query_all(self, sql, params=None):
        self.started.set()
        await self.release.wait()
        return []


@pytest.mark.asyncio
@pytest.mark.parametrize("several", [False, True])
@pytest.mark.parametrize("held", [False, True])
async def test_a_name_noted_while_a_read_runs_stays_in_the_snapshot_it_keeps(
    monkeypatch, several: bool, held: bool
) -> None:
    """A read that began before `vault` was restricted returns its rows from before the
    write. Fails when that read's snapshot replaces the one `note_restricted` added the
    name to (`held`), or, with none held, is kept without the name, so this process
    serves `vault` as standard until the snapshot lapses."""
    import server.core.ch as ch

    client = _Held()
    monkeypatch.setattr(ch, "get_client", lambda: client)
    if held:
        nc._cache["clickhouse"] = (0.0, frozenset())  # lapsed
    reading = asyncio.create_task(
        nc.restricted_sets(["clickhouse"]) if several else nc.restricted_set("clickhouse")
    )
    await client.started.wait()
    nc.note_restricted("clickhouse", "vault")
    client.release.set()
    answer = await reading
    assert "vault" in (answer["clickhouse"] if several else answer)
    assert nc.is_restricted_cached("clickhouse", "vault")
    assert "clickhouse" not in nc._noted  # the read's collector is gone with it


@pytest.mark.asyncio
async def test_error_without_snapshot_raises(monkeypatch) -> None:
    import server.core.ch as ch

    monkeypatch.setattr(ch, "get_client", lambda: _Client(fail=True))
    with pytest.raises(ClassificationUnavailable):
        await nc.restricted_set("clickhouse")


@pytest.mark.asyncio
async def test_both_reads_refuse_with_the_kind_of_the_failure(monkeypatch) -> None:
    """With no snapshot, the read of one org and the read of several refuse with one
    text, `caller_text` of the failure: for an error that is not Loom's, its kind and
    none of its text."""
    import server.core.ch as ch

    monkeypatch.setattr(ch, "get_client", lambda: _Client(fail=True))
    with pytest.raises(ClassificationUnavailable) as one:
        await nc.restricted_set("clickhouse")
    with pytest.raises(ClassificationUnavailable) as several:
        await nc.restricted_sets(["clickhouse", "acme"])
    assert str(one.value) == str(several.value) == "RuntimeError"


@pytest.mark.asyncio
async def test_is_restricted_consults_config_first(monkeypatch) -> None:
    import server.code.domain.index.repos as repos
    import server.core.ch as ch

    class _Cfg:
        classification = "restricted"

    monkeypatch.setattr(repos, "config_entry", lambda org, ns: _Cfg() if ns == "priv" else None)
    client = _Client(rows=[])
    monkeypatch.setattr(ch, "get_client", lambda: client)
    assert await nc.is_restricted("clickhouse", "priv") is True
    assert client.calls == 0  # config decided without I/O
    assert await nc.is_restricted("clickhouse", "other") is False
    assert client.calls == 1


@pytest.mark.asyncio
async def test_note_restricted_updates_a_live_snapshot(monkeypatch) -> None:
    import server.core.ch as ch

    client = _Client(rows=[])
    monkeypatch.setattr(ch, "get_client", lambda: client)
    assert await nc.restricted_set("clickhouse") == frozenset()
    nc.note_restricted("clickhouse", "new-ns")
    assert "new-ns" in await nc.restricted_set("clickhouse")
    nc.note_restricted("acme", "x")  # no snapshot: nothing to update, no error


@pytest.mark.asyncio
async def test_note_code_join_updates_a_live_snapshot(monkeypatch) -> None:
    """Fails when a code namespace's new join rule waits out the TTL on the process that
    wrote it, whose branch rules would read the old one."""
    import server.core.ch as ch

    row = {**_row("code-app"), "kind": "code", "join_policy": "closed"}
    monkeypatch.setattr(ch, "get_client", lambda: _Client(rows=[row]))
    await nc.restricted_set("clickhouse")
    assert nc.code_join_policy("clickhouse", "code-app") == "closed"
    nc.note_code_join("clickhouse", "code-app", "approval")
    assert nc.code_join_policy("clickhouse", "code-app") == "approval"
    nc.note_code_join("acme", "code-app", "open")  # no snapshot: the next read has the rule
    assert nc.code_join_policy("acme", "code-app") is None


@pytest.mark.asyncio
async def test_the_read_notes_the_closed_rows(monkeypatch) -> None:
    """A closed row may be closed and an open one is not; a row both restricted and
    closed is both. With no snapshot of the org the rule is unknown, and after a failed
    read the last good snapshot still answers."""
    import server.core.ch as ch

    client = _Client(
        rows=[
            _row("code-closed", restricted=False, closed=True),
            _row("code-private", closed=True),
            _row("code-restricted"),
        ]
    )
    monkeypatch.setattr(ch, "get_client", lambda: client)
    assert nc.may_be_closed("clickhouse", "code-open")
    assert await nc.restricted_set("clickhouse") == frozenset({"code-private", "code-restricted"})
    assert [
        nc.may_be_closed("clickhouse", ns)
        for ns in ("code-closed", "code-private", "code-restricted", "code-open")
    ] == [True, True, False, False]
    client.fail = True
    nc._cache["clickhouse"] = (0.0, nc._cache["clickhouse"][1])  # expire
    await nc.restricted_set("clickhouse")
    assert nc.may_be_closed("clickhouse", "code-closed")
    assert not nc.may_be_closed("clickhouse", "code-open")


@pytest.mark.asyncio
async def test_a_process_that_never_connected_holds_no_closed_row(monkeypatch) -> None:
    import server.core.ch as ch

    monkeypatch.setattr(ch, "get_client", lambda: type("_Unconnected", (), {"_client": None})())
    assert await nc.restricted_set("clickhouse") == frozenset()
    assert not nc.may_be_closed("clickhouse", "code-open")


# ---- the read is the process's: who waits for it, and how long -----------------------


class _Slow:
    """A directory client whose every statement takes `takes` seconds of the event loop's
    time, the next ones the seconds of `each` in order, and then answers the restricted
    names its orgs held when it began, or raises `error`. `sent` holds the orgs each
    statement named, `began` when it began, `carried` what its task carried, and `running`
    counts the statements under way."""

    def __init__(self, clock: ManualClock) -> None:
        self.clock = clock
        self.restricted: dict[str, set[str]] = {}
        self.takes = 0.0
        self.each: list[float] = []
        self.error: Exception | None = None
        self.sent: list[list[str]] = []
        self.began: list[float] = []
        self.carried: list[dict[str, Any]] = []
        self.running = 0

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        orgs = [o for v in params.values() for o in (v if isinstance(v, list) else [v])]
        self.sent.append(orgs)
        self.began.append(self.clock.t)
        self.carried.append(
            {
                "deadline": statement_timeout_var.get(),
                "tag": current_query_tag(),
                "quota_key": quota_key_var.get(),
                "tenant": tenant_pool.current_key(),
                "public": public_diagnostics(),
                "decision": decision_reads_var.get(),
            }
        )
        rows = [
            {"org": org, "namespace": ns, "restricted": True, "closed": False}
            for org in orgs
            for ns in sorted(self.restricted.get(org, ()))
        ]
        self.running += 1
        try:
            await asyncio.sleep(self.each.pop(0) if self.each else self.takes)
        finally:
            self.running -= 1
        if self.error is not None:
            raise self.error
        return rows


@pytest.fixture
def slow(monkeypatch, clock) -> _Slow:
    import server.core.ch as ch

    client = _Slow(clock)
    monkeypatch.setattr(ch, "get_client", lambda: client)
    return client


async def _lapsed(slow: _Slow, clock: ManualClock, *orgs: str) -> None:
    """A snapshot of each of `orgs` read now, then `_TTL_S` later: lapsed, and young
    enough to stand in."""
    await nc.restricted_sets(orgs)
    clock.advance(nc._TTL_S)
    slow.sent.clear()
    slow.began.clear()


async def _waited[T](call: Awaitable[T], clock: ManualClock) -> tuple[T | None, float]:
    """What a call is served (None: it is refused), and how long it waited on `clock`.
    Inside `idle_time` the clock moves only while every task waits, so a call served at
    once waited 0 s."""
    began = clock.t
    try:
        return await call, clock.t - began
    except ClassificationUnavailable:
        return None, clock.t - began


async def test_a_read_answered_within_the_wait_bound_is_waited_for_by_every_call(
    slow: _Slow, clock: ManualClock
) -> None:
    """A read takes 1 s under a snapshot that may stand in. The call that starts it and a
    call made while it runs both wait for it, with one statement between them, and are
    served what it read: a restriction stored since the snapshot in hand is enforced for
    each. Fails when a call that finds a read under way is served the lapsed snapshot at
    once."""
    slow.restricted["clickhouse"] = {"vault"}
    await _lapsed(slow, clock, "clickhouse")
    slow.restricted["clickhouse"].add("vault-2")  # stored after the snapshot in hand
    slow.takes = 1
    fresh = {"vault", "vault-2"}
    with idle_time(asyncio.get_running_loop(), clock):
        starter = asyncio.create_task(_waited(nc.restricted_set("clickhouse"), clock))
        await asyncio.sleep(0.25)
        assert await _waited(nc.restricted_set("clickhouse"), clock) == (fresh, 0.75)
        assert await starter == (fresh, 1.0)
    assert slow.sent == [["clickhouse"]]


async def test_a_slow_read_holds_a_call_only_while_the_read_is_under_the_wait_bound_old(
    slow: _Slow, clock: ManualClock
) -> None:
    """A read takes 12 s under a snapshot that may stand in. The call that starts it is
    served that snapshot after `STAND_IN_WAIT_S`, with the read still under way; a call
    made 2 s into the read waits the 3 s the read has left of the bound, and one made
    after it none, each with no statement of its own. A call made after the read ended is
    served what it read, a restriction stored since the snapshot in hand included, and
    the snapshot it kept is as old as the read's start."""
    slow.restricted["clickhouse"] = {"vault"}
    await _lapsed(slow, clock, "clickhouse")
    slow.restricted["clickhouse"].add("vault-2")  # stored after the snapshot in hand
    slow.takes = 12
    with idle_time(asyncio.get_running_loop(), clock):
        began = clock.t
        starter = asyncio.create_task(_waited(nc.restricted_set("clickhouse"), clock))
        await asyncio.sleep(2)
        joined = ({"vault"}, STAND_IN_WAIT_S - 2)
        assert await _waited(nc.restricted_set("clickhouse"), clock) == joined
        assert await starter == ({"vault"}, STAND_IN_WAIT_S)
        assert slow.running == 1
        assert await _waited(nc.restricted_set("clickhouse"), clock) == ({"vault"}, 0.0)
        await asyncio.sleep(8)  # 13 s: the read ended at 12 s
        fresh = ({"vault", "vault-2"}, 0.0)
        assert await _waited(nc.restricted_set("clickhouse"), clock) == fresh
    assert slow.sent == [["clickhouse"]]
    assert nc._read_began["clickhouse"] == began


@pytest.mark.parametrize(
    "short_of_the_bound_s",
    [None, 0.0, 2.0],
    ids=["no snapshot", "past the stale bound", "past the stale bound 2 s into the wait"],
)
@pytest.mark.parametrize("failed", [False, True], ids=["success", "failure"])
async def test_a_call_no_snapshot_may_stand_in_for_waits_for_the_read_past_the_wait_bound(
    slow: _Slow, clock: ManualClock, short_of_the_bound_s: float | None, failed: bool
) -> None:
    """A call is served a snapshot before the read ends only while that snapshot may
    stand in. With none, one whose read began the stale bound ago, or one that passes the
    bound while the call waits, the call waits for the whole read, 12 s here, and a read
    that fails refuses it."""
    slow.restricted["clickhouse"] = {"vault"}
    if short_of_the_bound_s is not None:
        await _lapsed(slow, clock, "clickhouse")
        bound = settings.jwt_revocation_max_stale_seconds
        clock.advance(bound - nc._TTL_S - short_of_the_bound_s)
    slow.takes = 12
    slow.error = ConnectionError("clickhouse away") if failed else None
    with idle_time(asyncio.get_running_loop(), clock):
        served = await _waited(nc.restricted_set("clickhouse"), clock)
    assert served == (None if failed else {"vault"}, 12.0)
    assert slow.sent == [["clickhouse"]]


async def test_a_store_that_does_not_answer_holds_a_call_only_in_the_first_seconds_of_a_read(
    slow: _Slow, clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    """No read is answered: each fails at its statement's deadline, 30 s here. While the
    snapshot may stand in, a call made in a read's first `STAND_IN_WAIT_S` waits what is
    left of them and every other call is served at once. Once the snapshot's read began
    the stale bound ago, a call waits for the read under way and is refused, and so is the
    call that starts the next read. Each read logs its failure once: a warning while the
    snapshot stands in, then an error."""
    slow.restricted["clickhouse"] = {"vault"}
    await _lapsed(slow, clock, "clickhouse")
    slow.takes = 30
    slow.error = BackendTimeoutError(
        "ClickHouse read statement exceeded 30 s", statement_class="read", timeout_s=30.0
    )
    # How long from now the snapshot may still stand in.
    left = settings.jwt_revocation_max_stale_seconds - nc._TTL_S
    served: dict[float, tuple[frozenset[str] | None, float]] = {}

    async def call(at: float) -> None:
        await asyncio.sleep(at)
        served[at] = await _waited(nc.restricted_set("clickhouse"), clock)

    start = clock.t
    with (
        caplog.at_level(logging.WARNING, logger=nc.log.name),
        idle_time(asyncio.get_running_loop(), clock),
    ):
        times = (0, 1, 20, 35, left - 10, left - 2, left + 1, left + 25)
        await asyncio.gather(*(call(at) for at in times))
    assert served == {
        0: ({"vault"}, STAND_IN_WAIT_S),  # starts the first read
        1: ({"vault"}, STAND_IN_WAIT_S - 1),  # the first read is 1 s old
        20: ({"vault"}, 0.0),
        35: ({"vault"}, STAND_IN_WAIT_S),  # the first read failed at 30 s: starts the second
        left - 10: ({"vault"}, STAND_IN_WAIT_S),  # starts the third
        left - 2: ({"vault"}, 0.0),
        left + 1: (None, 19.0),  # waits for the third read, which fails at left + 20
        left + 25: (None, 30.0),  # starts the fourth read and waits for it
    }
    assert [at - start for at in slow.began] == [0, 35, left - 10, left + 25]
    assert [r.levelname for r in caplog.records] == ["WARNING", "WARNING", "ERROR", "ERROR"]


@pytest.mark.parametrize("held", [False, True], ids=["no snapshot", "a snapshot may stand in"])
async def test_a_cancelled_call_leaves_the_read_running_and_its_result_is_kept(
    slow: _Slow, clock: ManualClock, held: bool
) -> None:
    """The call that started a read of 12 s is cancelled 1 s later. The read goes on and
    no call starts a second one: the next call is served the snapshot in hand once the
    read is `STAND_IN_WAIT_S` old, or with none waits for that read, and a call made after
    the read ended is served what it kept."""
    slow.restricted["clickhouse"] = {"vault"}
    if held:
        await _lapsed(slow, clock, "clickhouse")
    slow.restricted["clickhouse"].add("vault-2")
    slow.takes = 12
    fresh = {"vault", "vault-2"}
    with idle_time(asyncio.get_running_loop(), clock):
        starter = asyncio.create_task(nc.restricted_set("clickhouse"))
        await asyncio.sleep(1)
        starter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starter
        assert slow.running == 1
        assert len(nc._noted["clickhouse"]) == 1  # the read's collector: the call's is gone
        after = ({"vault"}, STAND_IN_WAIT_S - 1) if held else (fresh, 11.0)
        assert await _waited(nc.restricted_set("clickhouse"), clock) == after
        await asyncio.sleep(12)
        assert await _waited(nc.restricted_set("clickhouse"), clock) == (fresh, 0.0)
    assert slow.sent == [["clickhouse"]]


@pytest.mark.parametrize("cold", [False, True], ids=["every org has a snapshot", "one has none"])
async def test_a_read_of_several_orgs_holds_its_call_only_for_an_org_with_no_snapshot(
    slow: _Slow, clock: ManualClock, cold: bool
) -> None:
    """A call spans an org whose snapshot is fresh, one whose snapshot lapsed and may
    stand in and, in the second case, one with no snapshot. One statement of 12 s names
    the orgs whose snapshot is not fresh. The call is served the first two orgs'
    snapshots after `STAND_IN_WAIT_S`; with the third org it waits for the read and is
    served what the read kept. A call for the first two made 1 s into the read is served
    once the read is `STAND_IN_WAIT_S` old, and one for the third waits for that same
    read."""
    slow.restricted = {"acme": {"a"}, "globex": {"g"}, "initech": {"i"}}
    await _lapsed(slow, clock, "globex")
    await nc.restricted_sets(["acme"])  # fresh for `_TTL_S` from now
    slow.sent.clear()
    slow.restricted["globex"].add("g-2")  # stored after the snapshot in hand
    slow.takes = 12
    orgs = ["acme", "globex", "initech"] if cold else ["acme", "globex"]
    in_hand = {"acme": {"a"}, "globex": {"g"}}
    with idle_time(asyncio.get_running_loop(), clock):
        call = asyncio.create_task(_waited(nc.restricted_sets(orgs), clock))
        await asyncio.sleep(1)
        joined = (in_hand, STAND_IN_WAIT_S - 1)
        assert await _waited(nc.restricted_sets(["acme", "globex"]), clock) == joined
        if cold:
            assert await _waited(nc.restricted_set("initech"), clock) == ({"i"}, 7.0)
            read = {"acme": {"a"}, "globex": {"g", "g-2"}, "initech": {"i"}}
            assert await call == (read, 12.0)
        else:
            assert await call == (in_hand, STAND_IN_WAIT_S)
        await asyncio.sleep(12)  # the read has ended in either case
        kept = {"acme": {"a"}, "globex": {"g", "g-2"}}
        assert await _waited(nc.restricted_sets(["acme", "globex"]), clock) == (kept, 0.0)
    assert slow.sent == [orgs[1:]]


@pytest.mark.parametrize("several", [False, True], ids=["one org", "several orgs"])
async def test_the_read_takes_nothing_from_the_call_that_starts_it(
    slow: _Slow, several: bool
) -> None:
    """The read is every call's, so it runs in an empty context: the statement deadline,
    the query tag, the quota key, the tenant key and the private work of the call that
    found the snapshot absent do not reach it. Its statement is a decision statement
    under the read's own tag. A read of one org is charged to that org, by the quota key
    its callers share and the tenant key its pool slot counts on, and a read of several
    orgs to none."""

    async def request() -> None:
        set_quota_key("org-1:caller")
        tenant_pool.set_key("org-1")
        with statement_timeout(0.5), query_tag("memory.get req-1"), private_work():
            if several:
                await nc.restricted_sets(["clickhouse", "acme"])
            else:
                await nc.restricted_set("clickhouse")
            assert current_query_tag() == "memory.get req-1"

    await asyncio.create_task(request())  # a task of its own: what it marks ends with it
    charged = ("", tenant_pool.OUTSIDE) if several else ("clickhouse:", "clickhouse")
    assert slow.carried == [
        {
            "deadline": 0.0,
            "tag": "namespace_classification.refresh",
            "quota_key": charged[0],
            "tenant": charged[1],
            "public": True,
            "decision": True,
        }
    ]


async def test_a_name_noted_after_the_starting_call_was_served_is_in_the_snapshot_the_read_keeps(
    slow: _Slow, clock: ManualClock
) -> None:
    """A read of 12 s began before `vault-2` was restricted here, so its rows lack the
    name, and the call that started it was served the snapshot in hand before the write.
    The name joins the snapshot in hand at once, and the one the read keeps when it
    ends."""
    slow.restricted["clickhouse"] = {"vault"}
    await _lapsed(slow, clock, "clickhouse")
    slow.takes = 12
    both = ({"vault", "vault-2"}, 0.0)
    with idle_time(asyncio.get_running_loop(), clock):
        began = clock.t
        in_hand = ({"vault"}, STAND_IN_WAIT_S)
        assert await _waited(nc.restricted_set("clickhouse"), clock) == in_hand
        nc.note_restricted("clickhouse", "vault-2")
        assert await _waited(nc.restricted_set("clickhouse"), clock) == both
        await asyncio.sleep(8)  # 13 s: the read ended at 12 s
        assert await _waited(nc.restricted_set("clickhouse"), clock) == both
    assert nc._read_began["clickhouse"] == began  # the snapshot the read kept
    assert "clickhouse" not in nc._noted  # the read's collector is gone with it
    assert slow.sent == [["clickhouse"]]


@pytest.mark.parametrize("held", [False, True], ids=["no snapshot", "a snapshot may stand in"])
async def test_a_reset_forgets_the_read_under_way_which_still_answers_the_call_that_waits(
    slow: _Slow, clock: ManualClock, held: bool
) -> None:
    """`reset` 1 s into a read of 12 s drops the snapshots and forgets that read without
    cancelling it. The call that waits for it is answered when it ends, since no snapshot
    is left to stand in, and a call made after the reset starts a read of its own, which
    has what was stored since the first began. Fails when a reset made for one org's
    write cancels the reads the calls of every org wait for."""
    slow.restricted["clickhouse"] = {"vault"}
    if held:
        await _lapsed(slow, clock, "clickhouse")
    slow.takes = 12
    with idle_time(asyncio.get_running_loop(), clock):
        began = clock.t
        waiting = asyncio.create_task(_waited(nc.restricted_set("clickhouse"), clock))
        await asyncio.sleep(1)
        nc.reset()
        slow.restricted["clickhouse"].add("vault-2")  # stored after the first read began
        later = asyncio.create_task(_waited(nc.restricted_set("clickhouse"), clock))
        assert await waiting == ({"vault"}, 12.0)
        assert await later == ({"vault", "vault-2"}, 12.0)
    assert slow.began == [began, began + 1]
    assert slow.running == 0
    assert nc._read_began["clickhouse"] == began + 1


async def test_a_name_noted_after_a_reset_is_in_the_snapshot_the_forgotten_read_keeps(
    slow: _Slow, clock: ManualClock
) -> None:
    """A read of 12 s began before `vault` was restricted here, and `reset` forgot it
    before the write. The read still keeps its snapshot when it ends. Fails when the
    reset drops the names the read is noted, so that its snapshot serves `vault` as
    standard until it lapses."""
    slow.takes = 12
    with idle_time(asyncio.get_running_loop(), clock):
        waiting = asyncio.create_task(nc.restricted_set("clickhouse"))
        await asyncio.sleep(1)
        nc.reset()
        nc.note_restricted("clickhouse", "vault")
        assert await waiting == {"vault"}
    assert nc.is_restricted_cached("clickhouse", "vault")
    assert "clickhouse" not in nc._noted  # the read's collector is gone with it


async def test_a_forgotten_read_that_ends_last_replaces_no_later_snapshot(
    slow: _Slow, clock: ManualClock
) -> None:
    """`reset` forgets a read of 12 s, `vault-2` is restricted in another process, and the
    read a later call starts answers with it in 2 s. The first read then ends with the
    rows from before the restriction. The later read's snapshot stays and takes the
    first read's restricted names, here one it was noted and the later read's rows lack,
    and the call that waited for the first read is served the restriction too. Fails
    when the read that ends last replaces the snapshot of one that began after it, which
    serves `vault-2` as standard until that snapshot lapses."""
    slow.restricted["clickhouse"] = {"vault"}
    slow.each = [12, 2]
    with idle_time(asyncio.get_running_loop(), clock):
        began = clock.t
        waiting = asyncio.create_task(_waited(nc.restricted_set("clickhouse"), clock))
        await asyncio.sleep(1)
        nc.reset()
        slow.restricted["clickhouse"].add("vault-2")  # stored after the first read began
        later = asyncio.create_task(_waited(nc.restricted_set("clickhouse"), clock))
        # Noted here before the later read begins: only the first read collects it.
        nc.note_restricted("clickhouse", "vault-3")
        every = {"vault", "vault-2", "vault-3"}
        assert await later == ({"vault", "vault-2"}, 2.0)
        assert await waiting == (every, 12.0)
        assert await _waited(nc.restricted_set("clickhouse"), clock) == (every, 0.0)
    assert slow.began == [began, began + 1]
    assert nc._read_began["clickhouse"] == began + 1  # the later read's snapshot
    assert not nc._started and not nc._reading


async def test_a_call_that_waited_for_another_orgs_read_still_waits_for_a_young_read(
    slow: _Slow, clock: ManualClock
) -> None:
    """A call spans an org with no snapshot, whose read of 1 s another call started just
    before, and an org whose snapshot lapsed and may stand in, whose read of 3 s the call
    starts. Once the first org's read has ended the call still waits for the read it
    started, which is under `STAND_IN_WAIT_S` old, and is served what both read. Fails
    when one wait of any kind ends the bound, so that the lapsed snapshot is served while
    its read is about to answer."""
    slow.restricted = {"globex": {"g"}, "initech": {"i"}}
    await _lapsed(slow, clock, "globex")
    slow.restricted["globex"].add("g-2")  # stored after the snapshot in hand
    slow.each = [1, 3]
    with idle_time(asyncio.get_running_loop(), clock):
        first = asyncio.create_task(nc.restricted_set("initech"))
        await asyncio.sleep(0)  # the first org's read begins
        served = await _waited(nc.restricted_sets(["globex", "initech"]), clock)
        assert served == ({"globex": {"g", "g-2"}, "initech": {"i"}}, 3.0)
        assert await first == {"i"}
    assert slow.sent == [["initech"], ["globex"]]


async def test_a_call_waits_for_no_read_past_the_wait_bound_while_a_younger_one_runs(
    slow: _Slow, clock: ManualClock
) -> None:
    """A read of 12 s of one org is 4 s under way when a call spans that org and one
    whose read of 3 s it starts, a snapshot in hand for both. The call waits the 1 s the
    first read has left of the bound, looks again, and waits for the read it started,
    which is still under the bound: it is served the first org's snapshot in hand and
    what the second read, after 3 s. Fails when the call waits for every read under the
    bound together, which holds it until the first read is 9 s old."""
    slow.restricted = {"globex": {"g"}, "initech": {"i"}}
    await _lapsed(slow, clock, "globex", "initech")
    slow.restricted["globex"].add("g-2")  # stored after the snapshots in hand
    slow.each = [12, 3]
    with idle_time(asyncio.get_running_loop(), clock):
        first = asyncio.create_task(_waited(nc.restricted_set("initech"), clock))
        await asyncio.sleep(4)
        served = await _waited(nc.restricted_sets(["globex", "initech"]), clock)
        assert served == ({"globex": {"g", "g-2"}, "initech": {"i"}}, 3.0)
        assert await first == ({"i"}, STAND_IN_WAIT_S)
        await asyncio.sleep(12)  # the first read has ended
    assert slow.sent == [["initech"], ["globex"]]


@pytest.mark.parametrize("reset", [False, True], ids=["a snapshot in hand", "after a reset"])
async def test_a_name_noted_after_an_orgs_read_ended_is_served_to_a_call_that_still_waits(
    slow: _Slow, clock: ManualClock, reset: bool
) -> None:
    """A call spans two orgs with no snapshot: the first org's read of 1 s another call
    started, and the second's of 3 s it starts. `g-2` is restricted here at 2 s, after
    the first org's read ended and while the call still waits for the second's, in the
    second case after a `reset` that left no snapshot for the name to join. The call is
    served the name with what the reads kept. Fails when the call answers an org from
    its read's result alone."""
    slow.restricted = {"globex": {"g"}, "initech": {"i"}}
    slow.each = [1, 3]
    with idle_time(asyncio.get_running_loop(), clock):
        first = asyncio.create_task(nc.restricted_set("globex"))
        await asyncio.sleep(0)  # the first org's read is started
        call = asyncio.create_task(_waited(nc.restricted_sets(["globex", "initech"]), clock))
        await asyncio.sleep(2)
        if reset:
            nc.reset()
        nc.note_restricted("globex", "g-2")
        assert await call == ({"globex": {"g", "g-2"}, "initech": {"i"}}, 3.0)
        assert await first == {"g"}
    assert slow.sent == [["globex"], ["initech"]]


@pytest.mark.parametrize(
    "held", [False, True], ids=["no snapshot of either org", "snapshots that may stand in"]
)
async def test_a_call_for_one_org_takes_the_failure_of_a_read_of_several_orgs(
    slow: _Slow, clock: ManualClock, caplog: pytest.LogCaptureFixture, held: bool
) -> None:
    """A read of two orgs fails after 3 s, with a call for one of them made 1 s into it.
    The read is that org's read too: the call starts no statement of its own and takes
    the failure, refused with no snapshot and served the one in hand with one that may
    stand in, as the call that spans both orgs is. The read logs one line for its orgs:
    an error when a call is refused, a warning otherwise."""
    slow.restricted = {"acme": {"a"}, "globex": {"g"}}
    if held:
        await _lapsed(slow, clock, "acme", "globex")
    slow.takes = 3
    slow.error = ConnectionError("clickhouse away")
    with (
        caplog.at_level(logging.WARNING, logger=nc.log.name),
        idle_time(asyncio.get_running_loop(), clock),
    ):
        both = asyncio.create_task(_waited(nc.restricted_sets(["acme", "globex"]), clock))
        await asyncio.sleep(1)
        one = await _waited(nc.restricted_set("acme"), clock)
        assert one == ({"a"} if held else None, 2.0)
        assert await both == ({"acme": {"a"}, "globex": {"g"}} if held else None, 3.0)
    assert slow.sent == [["acme", "globex"]]
    line = (
        "namespace classification lookup failed for 2 orgs; serving the last good snapshot "
        f"of each: {log_value(slow.error)}"
        if held
        else "namespace classification lookup failed for 2 orgs, 2 of them with no snapshot "
        f"that may stand in: {log_value(slow.error)}"
    )
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("WARNING" if held else "ERROR", line)
    ]


class _Ticking:
    """A clock whose every reading is 1 s later than the one before."""

    def __init__(self) -> None:
        self.t = 1000.0

    def monotonic(self) -> float:
        self.t += 1.0
        return self.t


@pytest.mark.parametrize("readings_short", [1, 2, 3])
async def test_a_snapshot_that_passes_the_stale_bound_between_two_clock_readings_fails_no_call(
    monkeypatch, readings_short: int
) -> None:
    """A call is made while a read past its first `STAND_IN_WAIT_S` runs, and the snapshot
    in hand passes the stale bound after `readings_short` of that call's readings of the
    clock. Whichever reading that is, the call is served the snapshot at once, or waits
    for the read and is served what it kept. Fails when the wait and the answer read the
    clock apart: a call that found the snapshot short of the bound for its wait and past
    it for its answer asks a read that has not ended for its result."""
    import server.core.ch as ch

    ticking = _Ticking()
    monkeypatch.setattr(nc, "time", types.SimpleNamespace(monotonic=ticking.monotonic))
    held = _Held()
    monkeypatch.setattr(ch, "get_client", lambda: held)
    starter = asyncio.create_task(nc.restricted_set("clickhouse"))
    await held.started.wait()
    nc._started[nc._reading["clickhouse"]] -= 60  # the read is past its first wait bound
    bound = settings.jwt_revocation_max_stale_seconds
    nc._cache["clickhouse"] = (0.0, frozenset({"vault"}))  # lapsed
    nc._read_began["clickhouse"] = ticking.t + readings_short + 0.5 - bound
    call = asyncio.create_task(nc.restricted_set("clickhouse"))
    await asyncio.sleep(0)  # the call runs until it is served or waits
    at_once = call.done()
    held.release.set()
    assert await call == (frozenset({"vault"}) if at_once else frozenset())
    assert await starter == frozenset()


@pytest.mark.parametrize(
    "held", [False, True], ids=["no snapshot of the org", "its snapshot may stand in"]
)
async def test_a_read_of_several_orgs_names_only_the_orgs_with_no_read_running(
    slow: _Slow, clock: ManualClock, held: bool
) -> None:
    """A read of 12 s of one org is 1 s under way when a call spans that org and one
    whose snapshot lapsed and may stand in. The call's statement names the second org
    alone. With no snapshot of the first org the call waits for that org's read, 11 s
    more, and is then served the second org's snapshot in hand, the read it started
    still under way. With one that may stand in it waits `STAND_IN_WAIT_S` for the read
    it started and is served both snapshots in hand."""
    slow.restricted = {"globex": {"g"}, "initech": {"i"}}
    await _lapsed(slow, clock, *(("globex", "initech") if held else ("globex",)))
    slow.takes = 12
    both = {"globex": {"g"}, "initech": {"i"}}
    with idle_time(asyncio.get_running_loop(), clock):
        first = asyncio.create_task(nc.restricted_set("initech"))
        await asyncio.sleep(1)
        served = await _waited(nc.restricted_sets(["globex", "initech"]), clock)
        assert served == (both, STAND_IN_WAIT_S if held else 11.0)
        assert slow.running == (2 if held else 1)
        assert await first == {"i"}
        await asyncio.sleep(13)  # both reads have ended
    assert slow.sent == [["initech"], ["globex"]]


async def test_a_read_that_fails_for_a_call_under_private_work_is_logged(
    slow: _Slow, clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    """The read runs in no call's context, so its failure is logged when the call that
    started it is under private work, which drops that call's own records."""
    slow.restricted["clickhouse"] = {"vault"}
    await _lapsed(slow, clock, "clickhouse")
    slow.error = ConnectionError("clickhouse away")
    with caplog.at_level(logging.WARNING, logger=nc.log.name), private_work():
        nc.log.warning("the call's own record")
        assert await nc.restricted_set("clickhouse") == {"vault"}
    assert [r.getMessage() for r in caplog.records] == [
        "namespace classification lookup failed for org clickhouse; serving the last good "
        f"snapshot (1 restricted): {log_value(slow.error)}"
    ]


def test_the_tests_reset_forgets_a_read_left_on_a_closed_event_loop(monkeypatch) -> None:
    """A test's event loop is not always the last one's. A read still running when its
    loop closed cannot be cancelled there: the tests' reset forgets it, and a call on the
    next loop starts a read of its own."""
    import server.core.ch as ch

    held = _Held()
    monkeypatch.setattr(ch, "get_client", lambda: held)
    loop = asyncio.new_event_loop()
    try:
        call = loop.create_task(nc.restricted_set("clickhouse"))
        loop.run_until_complete(held.started.wait())
        call.cancel()
        loop.run_until_complete(asyncio.gather(call, return_exceptions=True))
        [left] = asyncio.all_tasks(loop)
        assert left.get_name() == "namespace-classification" and not left.done()
        # asyncio logs a pending task when it is collected, which would be inside a later test.
        left._log_destroy_pending = False
    finally:
        loop.close()
    # The read's blocks end here, in its own context: collected later they would end in
    # another one, where the decision block's exit fails and is logged as a failed read.
    left.get_context().run(left.get_coro().close)
    nc._reset_for_tests()
    monkeypatch.setattr(ch, "get_client", lambda: _Client(rows=[_row("vault")]))
    assert asyncio.run(nc.restricted_set("clickhouse")) == {"vault"}
