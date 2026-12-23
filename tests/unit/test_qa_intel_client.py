"""The tracker clients: read-only, bounded, one
breaker per credential that opens after consecutive failures and probes
after cooldown, one credential for every namespace, and a client that follows the
source map: built again when its source's address or credential changes, closed when
the source leaves the map."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import server.tracker.store.source.qa_intel as qi
from server.core import shielded
from server.settings import settings
from server.tracker.app import registry_sources
from server.tracker.domain import sources
from tests.unit._hosts import resolves
from tests.unit._tracker_config import tracker_credentials_json, tracker_sources_json


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    qi.reset_for_tests()
    monkeypatch.setattr(settings, "tracker_circuit_failure_threshold", 2)
    monkeypatch.setattr(settings, "tracker_circuit_cooldown_s", 1.0)
    yield
    qi.reset_for_tests()


def test_breaker_opens_after_threshold_and_half_opens_after_cooldown(monkeypatch) -> None:
    assert qi.circuit_allow()
    qi.circuit_record(False)
    assert qi.circuit_status()["state"] == "CLOSED"
    qi.circuit_record(False)
    assert qi.circuit_status()["state"] == "OPEN" and not qi.circuit_allow()
    import time

    monkeypatch.setattr(time, "monotonic", lambda: qi._slot(qi.CREDENTIAL).breaker.opened_at + 5.0)
    assert qi.circuit_allow() and qi.circuit_status()["state"] == "HALF_OPEN"
    qi.circuit_record(True)
    assert qi.circuit_status()["state"] == "CLOSED"


@pytest.mark.asyncio
async def test_query_rows_records_outcome_and_raises_when_open(monkeypatch) -> None:
    monkeypatch.setattr(settings, "tracker_sources_json", tracker_sources_json(org="acme"))

    class _Res:
        column_names = ["n"]
        result_rows = [(3,)]

    class _Client:
        def __init__(self) -> None:
            self.fail = False

        async def query(self, sql, parameters=None, settings=None):
            self.last_settings = settings
            if self.fail:
                raise RuntimeError("boom")
            return _Res()

    client = _Client()

    async def _get(credential=qi.CREDENTIAL):
        return client

    monkeypatch.setattr(qi, "_get_client", _get)
    assert await qi.query_rows("SELECT 3 AS n") == [{"n": 3}]
    assert client.last_settings == {}  # an interactive read keeps the session ceiling
    # a read with its own budget carries a matching server-side ceiling
    await qi.query_rows("SELECT 3 AS n", max_execution_s=6.0)
    assert client.last_settings == {"max_execution_time": 6.0}
    client.fail = True
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await qi.query_rows("SELECT 1")
    with pytest.raises(qi.QaIntelUnavailable):
        await qi.query_rows("SELECT 1")  # breaker open: no call reaches the client


@pytest.mark.asyncio
async def test_a_password_that_waits_for_the_sealing_root_logs_in_nowhere(monkeypatch) -> None:
    """A source whose stored password has not opened answers 503 with no login and no
    failure on its breaker, so it serves as soon as the key manager answers."""
    from server.core.secrets_at_rest import SealingUnavailable

    monkeypatch.setattr(settings, "tracker_sources_json", tracker_sources_json(org="acme"))
    monkeypatch.setattr(settings, "tracker_credentials_json", tracker_credentials_json())
    monkeypatch.setattr(sources, "credential_waits", lambda key: key == qi.CREDENTIAL)

    async def no_login(*_: object, **__: object) -> None:
        raise AssertionError("logged in with the empty password")

    monkeypatch.setattr(qi, "connect", no_login)
    for _ in range(3):
        with pytest.raises(SealingUnavailable):
            await qi.query_rows("SELECT 1")
    assert qi.circuit_status() == {"state": "CLOSED", "consecutive_failures": 0}


@pytest.mark.asyncio
async def test_unconfigured_raises_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(settings, "tracker_sources_json", "")
    assert not qi.configured()
    with pytest.raises(qi.QaIntelUnavailable):
        await qi.query_rows("SELECT 1")
    assert (await qi.probe())["configured"] is False


@pytest.mark.asyncio
async def test_client_is_read_only_and_bounded(monkeypatch) -> None:
    monkeypatch.setattr(settings, "tracker_sources_json", tracker_sources_json(org="acme"))
    monkeypatch.setattr(settings, "tracker_credentials_json", tracker_credentials_json())
    monkeypatch.setattr(settings, "tracker_live_timeout_s", 1.5)
    captured = {}

    async def _fake_get_async_client(**kw):
        captured.update(kw)
        return object()

    import clickhouse_connect

    monkeypatch.setattr(clickhouse_connect, "get_async_client", _fake_get_async_client)
    await qi._get_client(qi.CREDENTIAL)
    # readonly=2: the remoteSecure-backed views refuse readonly=1
    assert captured["settings"] == {"readonly": 2, "max_execution_time": 1.5}
    # the socket outlives the widest read budget (the 6 s bisect scan), so a
    # slow statement ends as the server's TIMEOUT_EXCEEDED
    # (the daily roll-up statements carry a 60 s budget, so 65 s)
    assert captured["send_receive_timeout"] == 65 and captured["secure"] is True
    assert captured["database"] == "qa_intelligence"
    assert captured["username"] == "ro" and captured["password"] == "pw"
    assert captured["client_name"] == "loom-tracker-live-qa"


@pytest.mark.asyncio
async def test_one_credential_serves_every_namespace(monkeypatch) -> None:
    """There is no private credential; an unset user makes the
    plane unconfigured, and the one breaker is the plane's breaker."""
    monkeypatch.setattr(settings, "tracker_sources_json", tracker_sources_json(org="acme"))
    monkeypatch.setattr(settings, "tracker_credentials_json", tracker_credentials_json())
    assert sources.credential_configured(qi.CREDENTIAL) and qi.CREDENTIALS == (qi.CREDENTIAL,)
    monkeypatch.setattr(settings, "tracker_credentials_json", "")
    assert not sources.credential_configured(qi.CREDENTIAL)
    with pytest.raises(qi.QaIntelUnavailable):
        await qi.query_rows("SELECT 1")
    qi.circuit_record(False)
    qi.circuit_record(False)
    assert qi.circuit_status()["state"] == "OPEN"


class _Built:
    """A client the builder answered: what it was built with, and how often it was closed."""

    def __init__(self, **kw: Any) -> None:
        self.kw = kw
        self.closes = 0

    @property
    def closed(self) -> bool:
        return self.closes > 0

    async def close(self) -> None:
        await asyncio.sleep(0)  # a real close waits for the reads in flight
        self.closes += 1


@pytest.fixture
def built(monkeypatch) -> list[_Built]:
    """Every client built, in order, with the operator's source configured."""
    monkeypatch.setattr(settings, "tracker_sources_json", tracker_sources_json(org="acme"))
    monkeypatch.setattr(settings, "tracker_credentials_json", tracker_credentials_json())
    clients: list[_Built] = []

    async def build(**kw: Any) -> _Built:
        await asyncio.sleep(0)  # a real build waits on the network: reads can interleave
        clients.append(_Built(**kw))
        return clients[-1]

    import clickhouse_connect

    monkeypatch.setattr(clickhouse_connect, "get_async_client", build)
    return clients


async def _closes(clients: list[_Built]) -> list[int]:
    """How often each client was closed, once every close a read or a registry read
    started has ended."""
    assert await shielded.drain() == []
    return [client.closes for client in clients]


@pytest.mark.asyncio
async def test_reads_share_one_client_until_the_sources_credential_changes(
    built, monkeypatch
) -> None:
    """Fails when a read keeps the client of a credential the source map no longer holds:
    a rotation another process served would then reach this one only at its restart."""
    first = await qi._get_client(qi.CREDENTIAL)
    assert await qi._get_client(qi.CREDENTIAL) is first and len(built) == 1
    qi.circuit_record(False)
    rotated = tracker_credentials_json(password="pw2")
    monkeypatch.setattr(settings, "tracker_credentials_json", rotated)
    second = await qi._get_client(qi.CREDENTIAL)
    assert second is not first and await _closes(built) == [1, 0]
    assert [c.kw["password"] for c in built] == ["pw", "pw2"]
    assert await qi._get_client(qi.CREDENTIAL) is second and len(built) == 2
    # The breaker is the source's, not the client's: a rotation keeps it, its count too.
    assert qi.circuit_status() == {"state": "CLOSED", "consecutive_failures": 1}
    # The slot holds the password it was built from, and shows none.
    assert "pw2" not in repr(qi._slot(qi.CREDENTIAL))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "moved", [{"host": "qa2.example"}, {"port": 9440}, {"secure": False}, {"database": "other"}]
)
async def test_a_changed_address_builds_the_client_again(built, monkeypatch, moved) -> None:
    first = await qi._get_client(qi.CREDENTIAL)
    monkeypatch.setattr(settings, "tracker_sources_json", tracker_sources_json(org="acme", **moved))
    second = await qi._get_client(qi.CREDENTIAL)
    assert second is not first and await _closes(built) == [1, 0]
    (name,) = moved
    assert second.kw[name] == moved[name]


@pytest.mark.asyncio
async def test_a_map_change_that_moves_no_address_or_credential_keeps_the_client(
    built, monkeypatch
) -> None:
    first = await qi._get_client(qi.CREDENTIAL)
    other = tracker_sources_json({"acme/app": "eng"}, org="acme")
    monkeypatch.setattr(settings, "tracker_sources_json", other)
    assert await qi._get_client(qi.CREDENTIAL) is first
    assert await _closes(built) == [0]


@pytest.mark.asyncio
async def test_a_credential_that_no_longer_builds_leaves_no_client(built, monkeypatch) -> None:
    """The stale client leaves its slot before the build is tried, so a source whose
    credential is gone serves no read with the one it had."""
    await qi._get_client(qi.CREDENTIAL)
    monkeypatch.setattr(settings, "tracker_credentials_json", "")
    with pytest.raises(qi.QaIntelUnavailable):
        await qi._get_client(qi.CREDENTIAL)
    assert await _closes(built) == [1]
    monkeypatch.setattr(settings, "tracker_credentials_json", tracker_credentials_json())
    assert await qi._get_client(qi.CREDENTIAL) is built[1] and not built[1].closed


@pytest.mark.asyncio
async def test_no_read_waits_for_the_reads_in_flight_on_a_replaced_client(
    built, monkeypatch
) -> None:
    """Fails when the read that replaces a client awaits the stale client's close, which
    waits for the reads in flight on it: the read's own deadline would cut that close,
    which ends those reads as failures of the source, and every other read of the source
    would queue behind it."""
    first = await qi._get_client(qi.CREDENTIAL)
    in_flight = asyncio.Event()
    close = first.close

    async def drained() -> None:
        await in_flight.wait()
        await close()

    first.close = drained
    rotated = tracker_credentials_json(password="pw2")
    monkeypatch.setattr(settings, "tracker_credentials_json", rotated)
    try:
        second = await asyncio.wait_for(qi._get_client(qi.CREDENTIAL), timeout=1)
        assert second.kw["password"] == "pw2" and not first.closed
    finally:
        in_flight.set()  # a failure above leaves no close waiting on the shared loop
    assert await _closes(built) == [1, 0]


@pytest.mark.asyncio
async def test_a_client_built_while_its_credential_changed_again_is_closed(
    built, monkeypatch
) -> None:
    """Fails when a client whose build was in flight as the source's credential changed
    is given to the read or kept: it signed in with a credential the map no longer holds."""
    await qi._get_client(qi.CREDENTIAL)
    build = qi._build_client

    async def rotated_meanwhile(credential: str) -> Any:
        client = await build(credential)
        third = tracker_credentials_json(password="pw3")
        monkeypatch.setattr(settings, "tracker_credentials_json", third)
        return client

    monkeypatch.setattr(qi, "_build_client", rotated_meanwhile)
    second = tracker_credentials_json(password="pw2")
    monkeypatch.setattr(settings, "tracker_credentials_json", second)
    with pytest.raises(qi.QaIntelUnavailable, match="changed while its client was built"):
        await qi._get_client(qi.CREDENTIAL)
    monkeypatch.setattr(qi, "_build_client", build)
    assert await qi._get_client(qi.CREDENTIAL) is built[2]
    assert [c.kw["password"] for c in built] == ["pw", "pw2", "pw3"]
    assert await _closes(built) == [1, 1, 0]


@pytest.mark.asyncio
async def test_reads_that_arrive_together_after_a_change_build_one_client(
    built, monkeypatch
) -> None:
    await qi._get_client(qi.CREDENTIAL)
    rotated = tracker_credentials_json(password="pw2")
    monkeypatch.setattr(settings, "tracker_credentials_json", rotated)
    got = await asyncio.gather(*(qi._get_client(qi.CREDENTIAL) for _ in range(5)))
    assert len(built) == 2 and all(client is built[1] for client in got)
    assert await _closes(built) == [1, 0]


def _registered(name: str, **changed: Any) -> sources.DbSource:
    stored = {
        "org": "acme",
        "name": name,
        "host": f"{name}.example.com",
        "port": 8443,
        "secure": True,
        "database": "record",
        "user": "reader",
        "password": "pw",
        "namespaces": {name: {}},
    }
    return sources.DbSource(**{**stored, **changed})


async def _no_rows(client: Any) -> list[dict[str, Any]]:
    return []


@pytest.mark.asyncio
async def test_the_registry_refresh_closes_the_client_of_a_source_it_no_longer_holds(
    built, monkeypatch
) -> None:
    """Fails when the client of a source another process removed stays open in this one,
    or when the refresh closes the client of a source the map still holds."""
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    resolves(monkeypatch, lambda host: ["3.16.142.177"])
    kept, gone = _registered("kept"), _registered("gone")
    registry_sources.reset_for_tests([kept, gone])
    try:
        keys = {name: sources.registry_key("acme", name) for name in ("kept", "gone")}
        clients = {name: await qi._get_client(key) for name, key in keys.items()}
        operator = await qi._get_client(qi.CREDENTIAL)

        async def rows(client: Any) -> list[dict[str, Any]]:
            return [{"name": "kept", "host": kept.host}]

        monkeypatch.setattr(registry_sources, "_read_rows", rows)
        monkeypatch.setattr(registry_sources, "row_to_source", lambda row: kept)
        await registry_sources.refresh_db_sources(force=True, ch=object())
        assert keys["gone"] not in qi._slots
        assert await _closes([clients["kept"], clients["gone"], operator]) == [0, 1, 0]
        assert await qi._get_client(keys["kept"]) is clients["kept"]
        with pytest.raises(qi.QaIntelUnavailable):
            await qi._get_client(keys["gone"])
    finally:
        registry_sources.reset_for_tests()


@pytest.mark.asyncio
async def test_a_forced_read_of_the_registry_drops_a_removed_source_without_waiting(
    built, monkeypatch
) -> None:
    """Fails when the read a source change decides from (`read_registry`) waits for a
    client's close after it installs its snapshot. Its callers look the snapshot up with
    no await after the read, and the close waits for the reads in flight on the client,
    which would count against the change's claim."""
    import server.core.ch as ch_mod

    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    monkeypatch.setattr(ch_mod, "get_client", object)
    resolves(monkeypatch, lambda host: ["3.16.142.177"])
    registry_sources.reset_for_tests([_registered("gone")])
    try:
        key = sources.registry_key("acme", "gone")
        client = await qi._get_client(key)
        monkeypatch.setattr(registry_sources, "_read_rows", _no_rows)
        assert await registry_sources.read_registry()
        assert key not in qi._slots and not client.closed
        assert await _closes([client]) == [1]
    finally:
        registry_sources.reset_for_tests()


@pytest.mark.asyncio
async def test_a_second_sweep_closes_no_client_again(built, monkeypatch) -> None:
    """Fails when a registry read that follows another closes again the client of a
    slot the first one dropped."""
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    resolves(monkeypatch, lambda host: ["3.16.142.177"])
    registry_sources.reset_for_tests([_registered("one"), _registered("two")])
    try:
        keys = [sources.registry_key("acme", name) for name in ("one", "two")]
        clients = [await qi._get_client(key) for key in keys]
        registry_sources.reset_for_tests()
        qi.close_removed()
        qi.close_removed()
        assert not set(keys) & set(qi._slots)
        assert await _closes(clients) == [1, 1]
    finally:
        registry_sources.reset_for_tests()


@pytest.mark.asyncio
async def test_a_client_built_while_its_source_is_removed_is_closed(built, monkeypatch) -> None:
    """Fails when a client whose build was in flight as a registry read dropped its source
    stays open on a slot nothing reaches, or when a read that waited for that build is
    given a client."""
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    resolves(monkeypatch, lambda host: ["3.16.142.177"])
    registry_sources.reset_for_tests([_registered("gone")])
    try:
        key = sources.registry_key("acme", "gone")
        build = qi._build_client

        async def removed_meanwhile(credential: str) -> Any:
            client = await build(credential)
            registry_sources.reset_for_tests()
            qi.close_removed()
            return client

        monkeypatch.setattr(qi, "_build_client", removed_meanwhile)
        refused = await asyncio.gather(
            qi._get_client(key), qi._get_client(key), return_exceptions=True
        )
        assert [type(e) for e in refused] == [qi.QaIntelUnavailable] * 2
        assert await _closes(built) == [1] and key not in qi._slots
    finally:
        registry_sources.reset_for_tests()


@pytest.mark.asyncio
async def test_a_client_built_with_no_password_goes_once_the_stored_one_does_not_open(
    built, monkeypatch
) -> None:
    """Fails when a source registered with no password keeps its client after a rotation
    stored a password this process cannot open: the map holds the same user and an empty
    password as before, and a build would refuse."""
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    resolves(monkeypatch, lambda host: ["3.16.142.177"])
    registry_sources.reset_for_tests([_registered("bare", password="")])
    try:
        key = sources.registry_key("acme", "bare")
        first = await qi._get_client(key)
        assert first.kw["password"] == "" and await qi._get_client(key) is first
        rotated = _registered("bare", password="", password_enc="sealed-under-another-root")
        registry_sources.reset_for_tests([rotated])
        assert sources.credential_unopened(key)
        with pytest.raises(qi.QaIntelUnavailable, match="stored password does not open with"):
            await qi._get_client(key)
        assert await _closes(built) == [1]
    finally:
        registry_sources.reset_for_tests()


@pytest.mark.asyncio
async def test_a_close_that_fails_still_replaces_or_drops_its_client(built, monkeypatch) -> None:
    """Fails when a client whose close raises stays in its slot, or when the close lets
    its error out of the task that runs it."""
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    resolves(monkeypatch, lambda host: ["3.16.142.177"])
    registry_sources.reset_for_tests([_registered("gone")])

    async def fails() -> None:
        raise OSError("connection reset")

    try:
        key = sources.registry_key("acme", "gone")
        gone, first = await qi._get_client(key), await qi._get_client(qi.CREDENTIAL)
        gone.close = first.close = fails
        rotated = tracker_credentials_json(password="pw2")
        monkeypatch.setattr(settings, "tracker_credentials_json", rotated)
        assert (await qi._get_client(qi.CREDENTIAL)).kw["password"] == "pw2"
        monkeypatch.setattr(registry_sources, "_read_rows", _no_rows)
        await registry_sources.refresh_db_sources(force=True, ch=object())
        assert key not in qi._slots and await shielded.drain() == []
        await qi._close(gone)  # what the held task runs: it lets no error out
    finally:
        registry_sources.reset_for_tests()


@pytest.mark.asyncio
async def test_a_close_that_never_returns_is_given_up(built, monkeypatch) -> None:
    """Fails when the close of a replaced client waits without a bound: a read the driver
    never counted as ended would keep the process from reporting its held tasks done."""
    first = await qi._get_client(qi.CREDENTIAL)

    async def hangs() -> None:
        await asyncio.Event().wait()

    first.close = hangs
    monkeypatch.setattr(qi, "_socket_wait_s", lambda: 0.01)
    rotated = tracker_credentials_json(password="pw2")
    monkeypatch.setattr(settings, "tracker_credentials_json", rotated)
    await qi._get_client(qi.CREDENTIAL)
    assert await shielded.drain(timeout_s=2) == []


@pytest.mark.asyncio
async def test_a_read_that_waited_on_a_dropped_slot_is_given_no_client(built, monkeypatch) -> None:
    """Fails when the slot a registry read drops keeps its client: a read that waited on
    the slot's lock while the client was built would be handed a client whose close is
    already scheduled, or schedule a second close of it."""
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    resolves(monkeypatch, lambda host: ["3.16.142.177"])
    registry_sources.reset_for_tests([_registered("gone")])
    try:
        key = sources.registry_key("acme", "gone")
        client = await qi._get_client(key)
        slot = qi._slot(key)
        built_from = slot.built_from
        async with slot.building:  # held as by the read that builds the client
            slot.client, slot.built_from = None, ()
            waiter = asyncio.ensure_future(qi._get_client(key))
            await asyncio.sleep(0)  # the waiter reaches the lock
            slot.client, slot.built_from = client, built_from
        # The lock is free and the waiter has not run: the source leaves the map first.
        registry_sources.reset_for_tests()
        qi.close_removed()
        with pytest.raises(qi.QaIntelUnavailable):
            await waiter
        assert slot.client is None and await _closes([client]) == [1]
    finally:
        registry_sources.reset_for_tests()


@pytest.mark.asyncio
async def test_the_sweep_keeps_the_slot_of_an_operator_source_that_is_not_configured(
    monkeypatch,
) -> None:
    """The operator's source has a slot from the start, also where its configuration is
    absent: its breaker is read by name, so a registry read does not drop it."""
    monkeypatch.setattr(settings, "tracker_sources_json", "")
    qi.close_removed()
    assert qi.CREDENTIAL in qi._slots
    assert qi.circuit_status()["state"] == "CLOSED"


def test_host_accepts_a_url_or_a_bare_hostname() -> None:
    """The deployment wrote the host as a URL; both forms name the service."""
    assert sources.host_of("https://x.us-east-2.aws.example.com/") == "x.us-east-2.aws.example.com"
    assert (
        sources.host_of("http://x.example.com:8443/?a=1") == "x.example.com"
    )  # the port is its own setting
    assert sources.host_of("x.example.com") == "x.example.com" and sources.host_of("  ") == ""


def test_host_drops_userinfo_from_a_url() -> None:
    """A credential typed into the host never becomes part of the stored host."""
    assert sources.host_of("https://user:pw@x.example.com:8443/") == "x.example.com"
    assert sources.host_of("tok@x.example.com") == "x.example.com"
    assert sources.host_of("x.example.com#@y.example.com") == "x.example.com"


@pytest.mark.asyncio
async def test_an_upstream_quota_refusal_is_unavailable_but_leaves_the_breaker_closed(
    monkeypatch,
) -> None:
    """The build-history views proxy a playground whose quota
    rations queries per statement shape; a refusal is not an outage."""
    monkeypatch.setattr(settings, "tracker_sources_json", tracker_sources_json(org="acme"))
    monkeypatch.setattr(settings, "tracker_circuit_failure_threshold", 1)
    qi.reset_for_tests()

    class _Client:
        async def query(self, sql, parameters=None, settings=None):
            raise RuntimeError(
                "Code: 201. DB::Exception: Quota for user `play` for 3600s has been exceeded:"
                " queries_per_normalized_hash = 101/100 (QUOTA_EXCEEDED)"
            )

    async def _fake_get_client(credential):
        return _Client()

    monkeypatch.setattr(qi, "_get_client", _fake_get_client)
    with pytest.raises(qi.QaIntelUnavailable, match="quota"):
        await qi.query_rows("SELECT 1")
    assert qi.circuit_allow(qi.CREDENTIAL)  # one real failure would have opened it
    assert qi.is_quota_error(RuntimeError("Code: 201. x")) and not qi.is_quota_error(
        RuntimeError("Code: 60.")
    )


def test_socket_timeout_outlives_every_read_budget(monkeypatch) -> None:
    """A read timeout equal to the bisect scan's own 6 s budget would end
    the scan as a socket error, so the socket waits past the largest budget a
    reader may carry."""
    monkeypatch.setattr(settings, "tracker_live_budget_ms", 300)
    monkeypatch.setattr(settings, "tracker_live_text_budget_ms", 900)
    monkeypatch.setattr(settings, "tracker_live_bisect_budget_ms", 6000)
    # the checks history and daily roll-up budgets are in the set too
    monkeypatch.setattr(settings, "tracker_live_checks_budget_ms", 300)
    monkeypatch.setattr(settings, "tracker_test_daily_budget_ms", 300)
    assert qi.largest_budget_s() == 6.0
    assert qi.socket_timeout_s(1.5) == 11
    monkeypatch.setattr(settings, "tracker_live_bisect_budget_ms", 20000)
    assert qi.socket_timeout_s(1.5) == 25
    # a session ceiling wider than every budget still wins
    assert qi.socket_timeout_s(30.0) == 35
    monkeypatch.setattr(settings, "tracker_test_daily_budget_ms", 60000)
    assert qi.socket_timeout_s(1.5) == 65  # the daily roll-up's statements


@pytest.mark.asyncio
async def test_server_side_budget_timeout_does_not_count_on_the_breaker(monkeypatch) -> None:
    """A statement the upstream ended at the `max_execution_time`
    we sent (code 159) is our budget; a transport or upstream error is theirs."""
    monkeypatch.setattr(settings, "tracker_sources_json", tracker_sources_json(org="acme"))

    class _Client:
        error: Exception | None = None

        async def query(self, sql, parameters=None, settings=None):
            raise self.error

    client = _Client()

    async def _get(credential=qi.CREDENTIAL):
        return client

    monkeypatch.setattr(qi, "_get_client", _get)
    client.error = RuntimeError(
        "Received ClickHouse exception, code: 159, server response: Code: 159. "
        "DB::Exception: Timeout exceeded: elapsed 6001 ms, maximum: 6000 ms. (TIMEOUT_EXCEEDED)"
    )
    for _ in range(5):
        with pytest.raises(RuntimeError):
            await qi.query_rows("SELECT 1", max_execution_s=6.0)
    assert qi.circuit_status()["consecutive_failures"] == 0 and qi.circuit_allow()
    client.error = RuntimeError("Network Error: connection refused")
    for _ in range(3):
        with pytest.raises(RuntimeError):
            await qi.query_rows("SELECT 1")
    assert qi.circuit_status()["state"] == "OPEN"
    assert qi.is_budget_timeout(RuntimeError("x (TIMEOUT_EXCEEDED)")) and not qi.is_budget_timeout(
        RuntimeError("code: 210 NETWORK_ERROR")
    )


@pytest.mark.asyncio
async def test_a_missing_table_does_not_open_the_shared_breaker(monkeypatch) -> None:
    """A read of a table this tracker lacks
    (qa_intelligence.release_health_snapshot, code 60) must not count: three in
    a row would open the breaker every tracker read shares and code.backport_gap
    would answer tracker_unavailable for every caller. A statement-shape error is
    raised to its caller and never counted; a real outage still opens it."""
    monkeypatch.setattr(settings, "tracker_sources_json", tracker_sources_json(org="acme"))

    class _Client:
        error: Exception | None = None

        async def query(self, sql, parameters=None, settings=None):
            raise self.error

    client = _Client()

    async def _get(credential=qi.CREDENTIAL):
        return client

    monkeypatch.setattr(qi, "_get_client", _get)
    shape_errors = [
        "Received ClickHouse exception, code: 60, server response: Code: 60. DB::Exception: "
        "Unknown table expression identifier 'qa_intelligence.release_health_snapshot' in scope "
        "SELECT computed_at FROM qa_intelligence.release_health_snapshot. (UNKNOWN_TABLE)",
        "Code: 47. DB::Exception: Unknown expression identifier `severity_level`. (UNKNOWN_IDENTIFIER)",
        "Code: 46. DB::Exception: Unknown function foo. (UNKNOWN_FUNCTION)",
        "Code: 62. DB::Exception: Syntax error: failed at position 1. (SYNTAX_ERROR)",
    ]
    for text in shape_errors * 2:
        client.error = RuntimeError(text)
        with pytest.raises(RuntimeError):
            await qi.query_rows("SELECT 1")
    assert qi.circuit_status()["consecutive_failures"] == 0 and qi.circuit_allow()
    client.error = RuntimeError("Network Error: connection refused")
    for _ in range(3):
        with pytest.raises(RuntimeError):
            await qi.query_rows("SELECT 1")
    assert qi.circuit_status()["state"] == "OPEN"
    assert qi.is_shape_error(RuntimeError(shape_errors[0]))
    assert not qi.is_shape_error(RuntimeError("Code: 210. DB::Exception: NETWORK_ERROR"))
    assert not qi.is_shape_error(RuntimeError("Code: 241. DB::Exception: MEMORY_LIMIT_EXCEEDED"))


def _open_then_cool(monkeypatch) -> None:
    """Open the default breaker, then move the clock past its cooldown."""
    import time

    qi.circuit_record(False)
    qi.circuit_record(False)
    assert qi.circuit_status()["state"] == "OPEN"
    opened = qi._slot(qi.CREDENTIAL).breaker.opened_at
    monkeypatch.setattr(time, "monotonic", lambda: opened + 5.0)


def test_half_open_lets_exactly_one_probe_through(monkeypatch) -> None:
    """HALF_OPEN admits one caller until that probe's outcome is recorded; a
    failed probe re-opens, a successful one closes for everyone."""
    _open_then_cool(monkeypatch)
    assert qi.circuit_allow() and qi.circuit_status()["state"] == "HALF_OPEN"
    assert not qi.circuit_allow() and not qi.circuit_allow()
    qi.circuit_record(False)
    assert qi.circuit_status()["state"] == "OPEN" and not qi.circuit_allow()
    _open_then_cool(monkeypatch)
    assert qi.circuit_allow() and not qi.circuit_allow()
    qi.circuit_record(True)
    assert qi.circuit_status()["state"] == "CLOSED"
    assert all(qi.circuit_allow() for _ in range(3))


@pytest.mark.asyncio
async def test_half_open_fan_out_sends_one_read_upstream(monkeypatch) -> None:
    """A brief fans out twelve reads; after the cooldown only one may reach a
    service that may still be down, and the probe slot is freed whatever
    ends it — an uncounted error, a cancellation, or its recorded outcome."""
    import asyncio

    monkeypatch.setattr(settings, "tracker_sources_json", tracker_sources_json(org="acme"))

    class _Res:
        column_names = ["n"]
        result_rows = [(1,)]

    class _Client:
        def __init__(self) -> None:
            self.calls = 0
            self.gate = asyncio.Event()
            self.error: Exception | None = None

        async def query(self, sql, parameters=None, settings=None):
            self.calls += 1
            await self.gate.wait()
            if self.error is not None:
                raise self.error
            return _Res()

    client = _Client()

    async def _get(credential=qi.CREDENTIAL):
        return client

    monkeypatch.setattr(qi, "_get_client", _get)
    _open_then_cool(monkeypatch)

    # an uncounted (shape) error ends the probe without a verdict: the slot frees
    client.error = RuntimeError("Code: 60. DB::Exception: x. (UNKNOWN_TABLE)")
    client.gate.set()
    with pytest.raises(RuntimeError):
        await qi.query_rows("SELECT 1")
    assert qi.circuit_status()["state"] == "HALF_OPEN"

    # a cancelled probe frees the slot too
    client.gate = asyncio.Event()
    client.error = None
    probe = asyncio.create_task(qi.query_rows("SELECT 1"))
    await asyncio.sleep(0)
    probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe

    # twelve-way fan-out: one read goes upstream, eleven are refused
    client.calls = 0
    tasks = [asyncio.create_task(qi.query_rows("SELECT 1")) for _ in range(12)]
    await asyncio.sleep(0)
    client.gate.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert client.calls == 1
    assert sum(r == [{"n": 1}] for r in results) == 1
    assert sum(isinstance(r, qi.QaIntelUnavailable) for r in results) == 11
    assert qi.circuit_status()["state"] == "CLOSED"


def test_budget_timeout_matches_the_server_code_in_the_body() -> None:
    """ClickHouse writes `Code: 159.`; an error parsed from the response body
    (a mid-stream failure) carries only that, not the driver's `code: 159,`."""
    assert qi.is_budget_timeout(
        RuntimeError("Code: 159. DB::Exception: Timeout exceeded: elapsed 6001 ms")
    )
    assert qi.is_budget_timeout(RuntimeError("Received ClickHouse exception, code: 159, x"))
    assert not qi.is_budget_timeout(RuntimeError("Code: 1590. DB::Exception: other"))


@pytest.mark.parametrize(
    ("clause", "label"),
    [
        # a table name has no credential to hide
        ("qa.checks", "qa.checks"),
        ("`db`.`checks`", "`db`.`checks`"),
        ('"db"."checks"', '"db"."checks"'),
        ("", ""),
        (
            "remoteSecure('play.example.com', 'default', 'checks', 'play', 's3cr\\'t')",
            "remoteSecure('play.example.com', 'default', 'checks', ...)",
        ),
        ("remote('h:9000', 'db.t', 'u', 'secret')", "remote('h:9000', 'db.t', ...)"),
        (
            "remoteSecure('h:9440', default.checks, 'play', 'secret')",
            "remoteSecure('h:9440', default.checks, ...)",
        ),
        (
            "remoteSecure('h:9440', default, checks, 'play', 'secret')",
            "remoteSecure('h:9440', default, checks, ...)",
        ),
        (
            "remote('h:9000', 'db', 'checks', 'play', 'secret', rand())",
            "remote('h:9000', 'db', 'checks', ...)",
        ),
        (
            "remoteSecure('h:9440', 'default', 'checks', $$play$$, $tag$secret$tag$)",
            "remoteSecure('h:9440', 'default', 'checks', ...)",
        ),
        (
            "remoteSecure('h', 'db', 't', 'play', # it's\n 'secret')",
            "remoteSecure('h', 'db', 't', ...)",
        ),
        (
            "remoteSecure('h', 'db', 'a', 'u', 'p') AS a JOIN remoteSecure('h', 'db', 'b', 'play', 'secret') AS b USING (x)",
            "remoteSecure('h', 'db', 'a', ...)",
        ),
        ("remote('h', 'db', 'checks')", "remote('h', 'db', 'checks')"),
        ("remote('h', db.t)", "remote('h', db.t)"),
        ("remote('h', db.t, 'play')", "remote('h', db.t, ...)"),
        # any other shape is named by its function alone
        ("remote('h', 'db')", "remote(...)"),
        ("remoteSecure('h:9440', view(SELECT 1 FROM db.t), 'play', 'secret')", "remoteSecure(...)"),
        ("remoteSecure(my_collection, user = play, password = secret)", "remoteSecure(...)"),
        ("mysql('h:3306', 'db', 'checks', 'play', 'secret')", "mysql(...)"),
        ("s3('https://b.example.com/k', 'play', $$secret", "s3(...)"),
        ("(SELECT * FROM remoteSecure('h', 'db', 'checks', 'play', 'secret'))", "(...)"),
    ],
)
def test_the_checks_clause_label_is_built_from_parts_without_a_credential(
    clause: str, label: str
) -> None:
    """Only a table name, or a remote call's address and table, is shown; the
    user, the password and anything not recognised never are."""
    assert qi.redact_table_function(clause) == label


def test_printable_endpoint_masks_checks_from() -> None:
    from server.tracker.domain.sources import TrackerEndpoint

    ep = TrackerEndpoint(
        name="x",
        host="h",
        database="d",
        checks_from="remoteSecure('h', 'default', 'checks', 'u', 'secret')",
    )
    out = qi._printable_endpoint(ep)
    assert "secret" not in out["checks_from"] and out["host"] == "h"
    assert ep.checks_from.endswith("'secret')")  # the endpoint itself is untouched
