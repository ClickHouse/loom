"""The fault proxy's `delay` and `switch` modes over loopback sockets, and its Postgres
tap, which the fault gate's F2, F1 and F6 use (tests/integration/_fault_proxy.py); its
resolver, which a sidecar in a hosted cell's pod dials the store's name through; and the
sidecar (scripts/gates/fault_proxy_sidecar.py): its token and its poll of the gate's
control endpoint, which it takes its modes from alone.

The delays are scaled down from the gate's (requests 5 s apart under an 8 s hold) to keep
the suite fast; what is checked is the same: each held request goes upstream its hold
after its own arrival."""

from __future__ import annotations

import asyncio
import socket
import struct
import threading
import time
from pathlib import Path

import pytest

from scripts.gates import fault_proxy_sidecar
from scripts.gates.testsupport.fault_gate.control import Control
from tests.integration._fault_proxy import FaultProxy, _PgTap, resolve, search_domains

# Slack for the loop's scheduling on a busy runner.
_SLACK = 0.3


class _Upstream:
    """A loopback server that records when each chunk arrived, and answers `ok`."""

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.host = host
        self.arrivals: list[tuple[float, bytes]] = []
        self.connections = 0
        self.port = 0
        self._server: asyncio.AbstractServer | None = None

    async def start(self, port: int = 0) -> None:
        self._server = await asyncio.start_server(self._serve, self.host, port)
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


class _Nameserver:
    """A loopback DNS server answering one A record for every name, or only for `names`
    when given, the address of which the test can change; it records the queries it got."""

    def __init__(self, address: str, names: frozenset[str] = frozenset()) -> None:
        self.address = address
        self.names = names
        self.queries: list[str] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                data, peer = self._sock.recvfrom(512)
            except OSError:
                return
            labels, i = [], 12
            while data[i]:
                labels.append(data[i + 1 : i + 1 + data[i]].decode())
                i += 1 + data[i]
            question = data[12 : i + 5]
            name = ".".join(labels)
            self.queries.append(name)
            if self.names and name not in self.names:
                header = data[:2] + struct.pack("!HHHHH", 0x8183, 1, 0, 0, 0)
                self._sock.sendto(header + question, peer)
                continue
            header = data[:2] + struct.pack("!HHHHH", 0x8180, 1, 1, 0, 0)
            answer = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 30, 4)
            self._sock.sendto(header + question + answer + socket.inet_aton(self.address), peer)

    def close(self) -> None:
        self._sock.close()


async def test_an_upstream_name_is_dialled_where_the_resolver_answers_at_each_connection() -> None:
    """The hosts file maps `localhost` to 127.0.0.1; the resolver's answer wins, and is
    asked again for each new connection, as a failover that moves the name needs."""
    first = _Upstream("127.0.0.2")
    await first.start()
    second = _Upstream("127.0.0.3")
    await second.start(first.port)
    dns = _Nameserver("127.0.0.2")
    proxy = FaultProxy("localhost", first.port, resolver=f"127.0.0.1:{dns.port}")
    await proxy.start()
    try:
        w1, _ = await _send(proxy, b"one")
        await _until(lambda: first.arrivals)
        dns.address = "127.0.0.3"
        w2, _ = await _send(proxy, b"two")
        await _until(lambda: second.arrivals)
        assert first.arrival(b"one") and all(b"two" not in d for _, d in first.arrivals)
        assert second.arrival(b"two")
        assert dns.queries == ["localhost", "localhost"]
        for w in (w1, w2):
            w.close()
    finally:
        await proxy.stop()
        await first.stop()
        await second.stop()
        dns.close()


def test_a_short_name_is_looked_up_under_each_search_domain_in_turn(tmp_path: Path) -> None:
    """A store named the short in-cluster way (`loom-clickhouse`) resolves under
    resolv.conf's search list, as the pod's own resolver would resolve it."""
    conf = tmp_path / "resolv.conf"
    conf.write_text("nameserver 10.0.0.10\nsearch cell.svc.cluster.local svc.cluster.local\n")
    search = search_domains(str(conf))
    assert search == ("cell.svc.cluster.local", "svc.cluster.local")
    dns = _Nameserver("127.0.0.2", frozenset({"loom-clickhouse.cell.svc.cluster.local"}))
    try:
        server = f"127.0.0.1:{dns.port}"
        assert resolve("loom-clickhouse", server, search) == "127.0.0.2"
        assert dns.queries == ["loom-clickhouse", "loom-clickhouse.cell.svc.cluster.local"]
        with pytest.raises(OSError, match="no address for other.svc.cluster.local"):
            resolve("other", server, search)
        # A name ending in a dot is the full name alone.
        dns.queries.clear()
        with pytest.raises(OSError):
            resolve("loom-clickhouse.", server, search)
        assert dns.queries == ["loom-clickhouse"]
    finally:
        dns.close()


def _sidecar_env(tmp_path: Path, upstream: int, **extra: str) -> dict[str, str]:
    token = tmp_path / "token"
    token.write_text("s3cret-token\n")
    return {
        "FAULT_PROXY_GROUP": "ch",
        "FAULT_PROXY_LISTEN_PORT": "0",
        "FAULT_PROXY_UPSTREAM": f"127.0.0.1:{upstream}",
        "FAULT_PROXY_TOKEN_FILE": str(token),
        "POD_NAME": "loom-web-0",
        **extra,
    }


def test_the_sidecar_refuses_to_start_without_a_token(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _sidecar_env(tmp_path, 1)
    (tmp_path / "token").write_text("  \n")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert fault_proxy_sidecar.main() == 2
    assert "token" in capsys.readouterr().err
    monkeypatch.delenv("FAULT_PROXY_TOKEN_FILE")
    assert fault_proxy_sidecar.main() == 2


async def test_the_sidecar_takes_the_gates_mode_by_poll_and_acknowledges_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate's control endpoint holds each group's mode under a generation; a sidecar
    applies a generation it has not, and its next poll acknowledges it with its state. A
    poll without the token is refused, and a sidecar that loses the gate goes back to
    pass."""
    control = Control("s3cret-token")
    control.start()
    url = f"http://127.0.0.1:{control.port}"
    sidecar = fault_proxy_sidecar.Sidecar(_sidecar_env(tmp_path, 1, FAULT_PROXY_POLL_URL=url))
    try:
        generation = control.set("ch", "cut", match="DELETE FROM")
        control.set("pg", "delay", delay_s=20.0)
        assert control.missing("ch", generation, ["loom-web-0"]) == ["loom-web-0"]
        await sidecar.poll()
        assert (sidecar.proxy.mode, sidecar.proxy.match) == ("cut", b"DELETE FROM")
        await sidecar.poll()
        assert control.missing("ch", generation, ["loom-web-0"]) == []
        assert control.states("ch")["loom-web-0"]["mode"] == "cut"
        # A pod's own mode wins over its group's until the group is set again.
        generation = control.set("ch", "hold", pod="loom-web-0", match="x", hold_s=3.0)
        await sidecar.poll()
        assert (sidecar.proxy.mode, sidecar.proxy.hold_s) == ("hold", 3.0)
        control.set("ch", "pass")
        await sidecar.poll()
        assert sidecar.proxy.mode == "pass"
        stranger = fault_proxy_sidecar.Sidecar(
            _sidecar_env(tmp_path, 1, FAULT_PROXY_POLL_URL=url, POD_NAME="stranger")
        )
        stranger.token = "not-the-token"
        await stranger.poll()
        assert ("ch", "stranger") not in control.seen and stranger.generation == 0
        control.set("ch", "cut")
        await sidecar.poll()
        assert sidecar.proxy.mode == "cut"
    finally:
        control.stop()
    monkeypatch.setattr(fault_proxy_sidecar, "POLL_GRACE_S", 0.0)
    await sidecar.poll()
    assert sidecar.proxy.mode == "pass"


async def test_a_sidecar_back_from_its_grace_takes_the_gates_mode_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sidecar that lost the gate past its grace passes everything and forgets the
    generation it applied, so the gate counts it as missing the mode until the next poll
    the gate answers applies that mode again."""
    control = Control("s3cret-token")
    control.start()
    url = f"http://127.0.0.1:{control.port}"
    env = _sidecar_env(tmp_path, 1, FAULT_PROXY_POLL_URL=url)
    sidecar = fault_proxy_sidecar.Sidecar(env)
    pods = ["loom-web-0"]
    try:
        generation = control.set("ch", "cut")
        await sidecar.poll()
        await sidecar.poll()
        assert sidecar.proxy.mode == "cut" and control.missing("ch", generation, pods) == []
        sidecar.poll_url = "http://127.0.0.1:1"  # the gate goes silent
        monkeypatch.setattr(fault_proxy_sidecar, "POLL_GRACE_S", 0.0)
        await sidecar.poll()
        assert sidecar.proxy.mode == "pass"
        sidecar.poll_url = url  # and answers again, at the same generation
        await sidecar.poll()
        # That poll reported the fallback, and took the mode again.
        assert control.missing("ch", generation, pods) == pods
        assert sidecar.proxy.mode == "cut"
        await sidecar.poll()
        assert control.missing("ch", generation, pods) == []
    finally:
        control.stop()


def test_a_sidecar_reporting_another_mode_is_missing_but_a_spent_once_mode_is_held() -> None:
    """The gate counts a pod as holding the window's mode only when it reports that mode,
    except a mode the proxy leaves for pass once it acted (hold, drop_response)."""
    control = Control("s3cret-token")
    pods = ["loom-web-0"]
    generation = control.set("ch", "delay", delay_s=8.0)
    poll = {"group": "ch", "pod": "loom-web-0", "applied": generation}
    control.poll({**poll, "mode": "pass"})
    assert control.missing("ch", generation, pods) == pods
    control.poll({**poll, "mode": "delay"})
    assert control.missing("ch", generation, pods) == []
    generation = control.set("ch", "drop_response", match="x")
    control.poll({**poll, "applied": generation, "mode": "pass"})
    assert control.missing("ch", generation, pods) == []
    control.stop()
