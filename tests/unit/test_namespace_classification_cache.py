"""The classification lookup is an authorization input: one
statement per org, a short TTL, the last good snapshot on error while it is younger
than the stale bound, and a raise — never an empty set — when there is nothing to
serve. The same statement notes the org's closed rows, which a refusal's join hint
leaves out."""

from __future__ import annotations

import asyncio
import types

import pytest

import server.identity.app.namespace_classification as nc
from server.auth.directory import ClassificationUnavailable
from server.settings import settings
from tests.unit.ch_fake import RecordingCH, chdb_error, server_error
from tests.unit.clock_fake import ManualClock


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
    nc.reset()
    yield
    nc.reset()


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
