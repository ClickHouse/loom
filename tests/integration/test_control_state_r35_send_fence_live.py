"""R35 live: the lease and write-deadline checks run on every HTTP send, the driver's own
resend included (review 4987627528). The session's `request` is replaced as the reviewer did:
the first send of the write is not forwarded, the lease (or deadline) ends, and
`aiohttp.ConnectionTimeoutError` is raised, which clickhouse-connect answers by sending again
whatever `query_retries` says. The resend must be refused, the key must stay absent, and what
the check raised must come out of the call."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from yarl import URL

from server.core import write_deadline
from server.core.control_state import Change, ControlStore, KeeperControlState, keep, mutate, write
from server.core.errors import RequestDeadlineError
from server.core.leases import LeaseLost
from tests.integration.test_control_state_live_ch import _key

pytestmark = pytest.mark.asyncio


class _Wire:
    """The session's `request`, counting the sends of one key's write and ending the lease
    (`ended`) as the first one times out."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, key: str, *, timeout_first: bool = True):
        self.key = key
        self.ended = False
        self.timed_out = 0
        self.forwarded = 0
        self.timeout_first = timeout_first
        self.on_timeout: Callable[[], None] = lambda: None
        original = aiohttp.ClientSession.request
        wire = self

        async def _request(session: Any, method: str, url: Any, **kw: Any) -> Any:
            body = kw.get("data")
            raw = body.getvalue() if hasattr(body, "getvalue") else body
            text = raw.decode() if isinstance(raw, bytes | bytearray) else str(raw or "")
            text = (text + str(kw.get("params") or "")).strip()
            lead = text.lstrip().upper()
            write_to_key = wire.key in text and ("INSERT" in lead[:12] or "UPDATE" in lead[:40])
            if not write_to_key:
                return await original(session, method, url, **kw)
            if wire.timeout_first and wire.timed_out == 0:
                wire.timed_out = 1
                wire.on_timeout()
                raise aiohttp.ConnectionTimeoutError("injected before the first send")
            response = await original(session, method, url, **kw)
            wire.forwarded += 1  # only a send that went out and was answered
            return response

        self._original = original
        self._monkeypatch = monkeypatch
        monkeypatch.setattr(aiohttp.ClientSession, "request", _request)

    def restore(self) -> None:
        self._monkeypatch.setattr(aiohttp.ClientSession, "request", self._original)

    def end_lease(self) -> None:
        self.ended = True


def _lease(wire: _Wire) -> Callable[[], None]:
    def before_write() -> None:
        if wire.ended:
            raise LeaseLost("injected")

    return before_write


async def _decide_new(cur: Any) -> Change[str]:
    return write({"n": "a"}, "w") if cur is None else keep("w")


async def _decide_change(cur: Any) -> Change[str]:
    return write({"n": "b"}, "w")


@pytest.fixture
def real(ch_client: Any) -> Any:
    return ch_client


async def _connected(ch_client: Any) -> Any:
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    return client


async def test_a_lease_that_ends_before_the_first_send_refuses_the_driver_resend_of_a_create(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = await _connected(ch_client)
    try:
        store: ControlStore = KeeperControlState()
        key = _key()
        wire = _Wire(monkeypatch, key)
        wire.on_timeout = wire.end_lease
        with pytest.raises(LeaseLost):
            await mutate(store, key, _decide_new, before_write=_lease(wire))
        wire.restore()
        assert wire.timed_out == 1 and wire.forwarded == 0, "the resend was sent"
        assert await store.read(key) is None
    finally:
        await client.disconnect()


async def test_a_write_deadline_that_passes_before_the_first_send_refuses_the_resend(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = await _connected(ch_client)
    try:
        store = KeeperControlState()
        key = _key()
        wire = _Wire(monkeypatch, key)
        monkeypatch.setattr(write_deadline, "left_s", lambda: -1.0 if wire.ended else 100.0)
        wire.on_timeout = wire.end_lease
        with pytest.raises(RequestDeadlineError):
            await store.create(key, {"n": "a"})
        wire.restore()
        assert wire.timed_out == 1 and wire.forwarded == 0, "the resend was sent"
        assert await store.read(key) is None
    finally:
        await client.disconnect()


async def test_a_lease_that_ends_before_the_first_send_refuses_the_resend_of_a_cas(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = await _connected(ch_client)
    try:
        store = KeeperControlState()
        key = _key()
        assert await store.create(key, {"n": "a"}) == 1
        wire = _Wire(monkeypatch, key)
        wire.on_timeout = wire.end_lease
        with pytest.raises(LeaseLost):
            await mutate(store, key, _decide_change, before_write=_lease(wire))
        wire.restore()
        assert wire.timed_out == 1 and wire.forwarded == 0, "the resend was sent"
        got = await store.read(key)
        assert got is not None and got.rev == 1 and got.body == {"n": "a"}
    finally:
        await client.disconnect()


async def test_a_lease_still_held_lets_the_driver_resend_and_the_write_lands_once(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = await _connected(ch_client)
    try:
        store = KeeperControlState()
        key = _key()
        wire = _Wire(monkeypatch, key)
        done = await mutate(store, key, _decide_new, before_write=_lease(wire))
        wire.restore()
        assert done.rev == 1
        assert wire.timed_out == 1 and wire.forwarded == 1
        got = await store.read(key)
        assert got is not None and got.rev == 1 and got.body == {"n": "a"}
    finally:
        await client.disconnect()


class _Redirect:
    """A local HTTP server in front of ClickHouse for one key's write: `/first` runs `on_first`
    and answers `status` to `/second`, which counts its POSTs and forwards body and query."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, key: str, status: int) -> None:
        self.status = status
        self.second = 0
        self.on_first: Callable[[], None] = lambda: None
        self._target: tuple[str, dict[str, str]] = ("", {})
        self._original = original = aiohttp.ClientSession.request
        here = self

        async def _request(session: Any, method: str, url: Any, **kw: Any) -> Any:
            body = kw.get("data")
            raw = body.getvalue() if hasattr(body, "getvalue") else body
            text = raw.decode() if isinstance(raw, bytes | bytearray) else str(raw or "")
            text += str(kw.get("params") or "")
            if here._target[0] or key not in text or "INSERT" not in text.upper()[:40]:
                return await original(session, method, url, **kw)
            here._target = (str(url), dict(kw.get("headers") or {}))
            return await original(session, method, f"{here.base}/first", **kw)

        monkeypatch.setattr(aiohttp.ClientSession, "request", _request)

    async def __aenter__(self) -> _Redirect:
        app = web.Application()
        app.router.add_post("/first", self._first)
        app.router.add_post("/second", self._second)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = self._runner.addresses[0][1]
        self.base = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self._runner.cleanup()

    async def _first(self, request: web.Request) -> web.Response:
        await request.read()
        self.on_first()
        where = f"/second?{request.rel_url.raw_query_string}"
        return web.Response(status=self.status, headers={"Location": where})

    async def _second(self, request: web.Request) -> web.Response:
        self.second += 1
        url, headers = self._target
        target = URL(f"{url}?{request.rel_url.raw_query_string}", encoded=True)
        async with aiohttp.ClientSession(auto_decompress=False) as s:
            answer = await self._original(
                s, "POST", target, data=await request.read(), headers=headers
            )
            return web.Response(status=answer.status, body=await answer.read())


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("held", [False, True], ids=["lease-ended", "lease-held"])
async def test_a_redirect_of_a_fenced_write_is_followed_only_while_the_lease_is_held(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, status: int, held: bool
) -> None:
    """Review 4987878405: aiohttp follows a 307 or 308 inside one request, so the check at the
    request's start does not see the second POST."""
    client = await _connected(ch_client)
    try:
        store = KeeperControlState()
        key = _key()
        ended = {"v": False}

        def before_write() -> None:
            if ended["v"]:
                raise LeaseLost("injected")

        async with _Redirect(monkeypatch, key, status) as hop:
            if held:
                assert (await mutate(store, key, _decide_new, before_write=before_write)).rev == 1
            else:
                hop.on_first = lambda: ended.update(v=True)
                with pytest.raises(LeaseLost):
                    await mutate(store, key, _decide_new, before_write=before_write)
            assert hop.second == (1 if held else 0)
        got = await store.read(key)
        assert (got is not None and got.rev == 1) if held else got is None
    finally:
        await client.disconnect()


async def test_a_statement_outside_a_checked_block_is_resent_as_before(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = await _connected(ch_client)
    try:
        sends = {"n": 0}
        original = aiohttp.ClientSession.request

        async def _request(session: Any, method: str, url: Any, **kw: Any) -> Any:
            sends["n"] += 1
            if sends["n"] == 1:
                raise aiohttp.ConnectionTimeoutError("injected")
            return await original(session, method, url, **kw)

        monkeypatch.setattr(aiohttp.ClientSession, "request", _request)
        await client.execute("SELECT 1")
        monkeypatch.setattr(aiohttp.ClientSession, "request", original)
        assert sends["n"] == 2
    finally:
        await client.disconnect()


async def test_refusals_beyond_the_pool_size_release_the_slot_and_the_driver_lease(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.ch import get_client
    from server.settings import settings

    client = get_client()
    await client.connect()
    await client.disconnect()
    monkeypatch.setattr(settings, "ch_pool_maxsize", 2)
    await client.connect()
    try:
        store = KeeperControlState()
        for _ in range(8):  # more refusals than the pool has slots
            key = _key()
            wire = _Wire(monkeypatch, key)
            wire.on_timeout = wire.end_lease
            with pytest.raises(LeaseLost):
                await mutate(store, key, _decide_new, before_write=_lease(wire))
            wire.restore()
        assert await client.query_one("SELECT 1 AS one") == {"one": 1}
        key = _key()
        assert (await mutate(store, key, _decide_new)).rev == 1
        backend = client.client._backend
        assert backend.session_lease._inflight == 0
    finally:
        await client.disconnect()
