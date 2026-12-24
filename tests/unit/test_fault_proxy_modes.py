"""The fault proxy's `delay` and `switch` modes over loopback sockets, and its Postgres
tap, which the fault gate's F2, F1 and F6 use (tests/integration/_fault_proxy.py).

The delays are scaled down from the gate's (requests 5 s apart under an 8 s hold) to keep
the suite fast; what is checked is the same: each held request goes upstream its hold
after its own arrival."""

from __future__ import annotations

import asyncio
import struct
import time

from tests.integration._fault_proxy import FaultProxy, _PgTap

# Slack for the loop's scheduling on a busy runner.
_SLACK = 0.3


class _Upstream:
    """A loopback server that records when each chunk arrived, and answers `ok`."""

    def __init__(self) -> None:
        self.arrivals: list[tuple[float, bytes]] = []
        self.connections = 0
        self.port = 0
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _serve(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            while data := await r.read(65536):
                self.arrivals.append((time.monotonic(), data))
                w.write(b"ok")
                await w.drain()
        except ConnectionError:
            pass
        finally:
            w.close()

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    def arrival(self, payload: bytes) -> float:
        return next(t for t, data in self.arrivals if payload in data)


async def _proxy(upstream: _Upstream) -> FaultProxy:
    proxy = FaultProxy("127.0.0.1", upstream.port)
    await proxy.start()
    return proxy


async def _send(proxy: FaultProxy, payload: bytes) -> tuple[asyncio.StreamWriter, float]:
    _, w = await asyncio.open_connection("127.0.0.1", proxy.port)
    sent = time.monotonic()
    w.write(payload)
    await w.drain()
    return w, sent


async def _until(check, within: float = 5.0) -> None:  # type: ignore[no-untyped-def]
    end = time.monotonic() + within
    while not check():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.01)


async def test_delay_holds_a_matching_request_and_relays_others_at_once() -> None:
    upstream = _Upstream()
    await upstream.start()
    proxy = await _proxy(upstream)
    try:
        proxy.match, proxy.delay_s, proxy.mode = b"INSERT", 0.5, "delay"
        held_w, held_at = await _send(proxy, b"INSERT INTO t")
        other_w, other_at = await _send(proxy, b"SELECT 1")
        await _until(lambda: len(upstream.arrivals) == 2)
        assert proxy.held.is_set() and proxy.delayed == 1
        assert upstream.arrival(b"SELECT") - other_at < _SLACK
        assert upstream.arrival(b"INSERT") - held_at >= 0.5
        for w in (held_w, other_w):
            w.close()
    finally:
        await proxy.stop()
        await upstream.stop()


async def test_each_held_request_goes_upstream_its_hold_after_its_own_arrival() -> None:
    upstream = _Upstream()
    await upstream.start()
    proxy = await _proxy(upstream)
    try:
        proxy.delay_s, proxy.mode = 0.8, "delay"  # no match: every request
        first_w, first_at = await _send(proxy, b"INSERT one")
        await asyncio.sleep(0.5)
        second_w, second_at = await _send(proxy, b"INSERT two")
        await _until(lambda: len(upstream.arrivals) == 2)
        for payload, at in ((b"one", first_at), (b"two", second_at)):
            assert 0.8 <= upstream.arrival(payload) - at < 0.8 + _SLACK
        for w in (first_w, second_w):
            w.close()
    finally:
        await proxy.stop()
        await upstream.stop()


async def test_pass_relays_new_requests_at_once_and_leaves_held_ones_to_their_time() -> None:
    upstream = _Upstream()
    await upstream.start()
    proxy = await _proxy(upstream)
    try:
        proxy.delay_s, proxy.mode = 0.6, "delay"
        held_w, held_at = await _send(proxy, b"INSERT held")
        await _until(proxy.held.is_set)  # the proxy has read it under `delay`
        proxy.mode = "pass"
        new_w, new_at = await _send(proxy, b"INSERT new")
        await _until(lambda: len(upstream.arrivals) == 2)
        assert upstream.arrival(b"new") - new_at < _SLACK
        assert upstream.arrival(b"held") - held_at >= 0.6
        for w in (held_w, new_w):
            w.close()
    finally:
        await proxy.stop()
        await upstream.stop()


async def test_a_held_request_keeps_its_place_on_its_connection() -> None:
    upstream = _Upstream()
    await upstream.start()
    proxy = await _proxy(upstream)
    try:
        proxy.match, proxy.delay_s, proxy.mode = b"INSERT", 0.4, "delay"
        _, w = await asyncio.open_connection("127.0.0.1", proxy.port)
        w.write(b"INSERT first")
        await w.drain()
        await asyncio.sleep(0.05)
        w.write(b"SELECT after")
        await w.drain()
        await _until(lambda: len(upstream.arrivals) >= 1)
        await _until(lambda: b"after" in b"".join(d for _, d in upstream.arrivals))
        joined = b"".join(d for _, d in upstream.arrivals)
        assert joined.index(b"first") < joined.index(b"after")
        w.close()
    finally:
        await proxy.stop()
        await upstream.stop()


async def test_switch_closes_open_connections_and_relays_new_ones_to_the_new_upstream() -> None:
    old, new = _Upstream(), _Upstream()
    await old.start()
    await new.start()
    proxy = await _proxy(old)
    try:
        r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
        w.write(b"before")
        await w.drain()
        assert await r.read(2) == b"ok"
        await proxy.switch("127.0.0.1", new.port)
        assert await asyncio.wait_for(r.read(10), 2.0) == b""  # closed
        w2, _ = await _send(proxy, b"after")
        await _until(lambda: new.arrivals)
        assert new.arrival(b"after") and all(b"after" not in d for _, d in old.arrivals)
        w2.close()
    finally:
        await proxy.stop()
        await old.stop()
        await new.stop()


def _msg(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("!I", len(body) + 4) + body


def test_the_postgres_tap_records_each_held_statement_with_its_outcome() -> None:
    tap = _PgTap()
    startup = struct.pack("!II", 8, 80877103)
    tap.frontend(startup, False)
    assert tap.backend(b"N") == []
    params = struct.pack("!I", 196608) + b"user\0loom\0\0"
    tap.frontend(struct.pack("!I", len(params) + 4) + params, False)
    fenced = b"UPDATE loom.x SET a = 1 WHERE token = $1"
    batch = (
        _msg(b"P", b"s1\0" + fenced + b"\0\0\0")
        + _msg(b"B", b"\0s1\0\0\0\0\0\0\0")
        + _msg(b"E", b"\0\0\0\0\0")
        + _msg(b"S", b"")
    )
    tap.frontend(batch, True)
    tap.frontend(_msg(b"Q", b"SELECT true\0"), False)
    row = struct.pack("!H", 1) + struct.pack("!i", 1) + b"t"
    answers = (
        _msg(b"1", b"")
        + _msg(b"2", b"")
        + _msg(b"C", b"UPDATE 0\0")
        + _msg(b"Z", b"I")
        + _msg(b"D", row)
        + _msg(b"C", b"SELECT 1\0")
        + _msg(b"Z", b"I")
    )
    assert tap.backend(answers[:7]) == []  # a message split across reads waits for the rest
    assert tap.backend(answers[7:]) == [(fenced.decode(), "UPDATE 0")]
