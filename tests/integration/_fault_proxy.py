"""A TCP proxy that injects faults between Loom's ClickHouse client and the server.

Standard library only: the hosted fault gate's sidecar image holds this file and its entry
point (scripts/gates/fault_proxy_sidecar.py) and nothing else."""

from __future__ import annotations

import asyncio
import ipaddress
import random
import socket
import ssl
import struct
import time


class FaultProxy:
    """TCP relay 127.0.0.1:<port> → upstream. `mode`: `pass` relays;
    `drop_response` relays the request, then closes the client side the
    moment the first response byte arrives (once, then back to `pass`);
    `stall` relays the request and never relays the response; `hold` relays the
    request and holds the first response for `hold_s` seconds (once, then back
    to `pass`), setting `held` when the hold starts; `cut` closes the client
    side when a request arrives, before the server sees it; `delay` holds each
    request before it goes upstream for `delay_s` from its own arrival, per
    connection in arrival order, for as long as the mode is set, setting `held`
    when it first holds one (setting `pass` again holds no new request and leaves
    each held one to its own time). With `match` set, `drop_response`, `hold`,
    `cut` and `delay` act only on a request whose bytes hold it, and relay every
    other. `switch(host, port)` closes the open connections and relays new ones
    to that upstream. With `tap`, the proxy reads the Postgres protocol of each
    connection and records each statement `delay` held, with its outcome, in
    `released`. With `resolver` (a nameserver, `host` or `host:port`) an upstream
    given by name is looked up there at each new connection, not in the hosts
    file: the name as given, then under each domain of `search`. With `tls` the
    proxy opens TLS to the upstream under its name, so the client speaks plain
    text to the proxy and `match` can read its requests."""

    def __init__(
        self,
        upstream_host: str,
        upstream_port: int,
        *,
        tap: bool = False,
        resolver: str = "",
        search: tuple[str, ...] = (),
        tls: ssl.SSLContext | None = None,
    ) -> None:
        self.upstream = (upstream_host, upstream_port)
        self.resolver = resolver
        self.search = search
        self.tls = tls
        self.mode = "pass"
        self.drops = 0
        self.stalled = 0
        self.cuts = 0
        self.delayed = 0
        self.match = b""
        self.hold_s = 0.0
        self.delay_s = 0.0
        self.held = asyncio.Event()
        self.port = 0
        self.tap = tap
        # (statement text, outcome) of each statement `delay` held, once it completed.
        self.released: list[tuple[str, str]] = []
        self._server: asyncio.AbstractServer | None = None
        self._stalls: list[asyncio.Event] = []
        self._open: set[asyncio.StreamWriter] = set()

    async def start(self, port: int = 0) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for ev in self._stalls:
            ev.set()
        if self._server is not None:
            self._server.close()
            # wait_closed waits for every open connection to end, so end them first.
            for w in list(self._open):
                w.transport.abort()
            await self._server.wait_closed()

    async def switch(self, host: str, port: int) -> None:
        """Relay new connections to (host, port) and close the open ones, as a failover
        moves a service's address."""
        self.upstream = (host, port)
        for w in list(self._open):
            w.transport.abort()

    async def _dial(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        host, port = self.upstream
        address = host
        if self.resolver and not _is_address(host):
            address = await asyncio.to_thread(resolve, host, self.resolver, self.search)
        if self.tls is None:
            return await asyncio.open_connection(address, port)
        return await asyncio.open_connection(address, port, ssl=self.tls, server_hostname=host)

    async def _handle(self, cr: asyncio.StreamReader, cw: asyncio.StreamWriter) -> None:
        try:
            ur, uw = await self._dial()
        except OSError:
            cw.close()
            return
        self._open.update((cw, uw))
        # Whether the request in flight on this connection is one the fault acts on.
        hit = False
        tap = _PgTap() if self.tap else None
        # Bytes on their way upstream, each with the time it may go.
        outbound: asyncio.Queue[tuple[float, bytes, bool] | None] = asyncio.Queue()

        async def c2u() -> None:
            nonlocal hit
            try:
                while True:
                    data = await cr.read(65536)
                    if not data:
                        break
                    hit = not self.match or self.match in data or hit
                    if self.mode == "cut" and hit:
                        self.cuts += 1
                        cw.transport.abort()
                        return
                    due, held = time.monotonic(), False
                    if self.mode == "delay" and (not self.match or self.match in data):
                        due, held = due + self.delay_s, True
                        self.delayed += 1
                        self.held.set()
                    await outbound.put((due, data, held))
            except (ConnectionError, asyncio.CancelledError):
                pass
            finally:
                await outbound.put(None)

        async def pump() -> None:
            try:
                while (item := await outbound.get()) is not None:
                    due, data, held = item
                    wait = due - time.monotonic()
                    if wait > 0:
                        await asyncio.sleep(wait)
                    if tap is not None:
                        tap.frontend(data, held)
                    uw.write(data)
                    await uw.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass
            finally:
                try:
                    uw.write_eof()
                except Exception:  # noqa: BLE001 — peer may be gone
                    pass

        async def u2c() -> None:
            nonlocal hit
            try:
                while True:
                    data = await ur.read(65536)
                    if not data:
                        break
                    if tap is not None:
                        self.released += tap.backend(data)
                    acts, hit = hit, False
                    if self.mode == "drop_response" and acts:
                        self.mode = "pass"
                        self.drops += 1
                        cw.transport.abort()  # RST: the client sees a peer close
                        return
                    if self.mode == "stall":
                        self.stalled += 1
                        ev = asyncio.Event()
                        self._stalls.append(ev)
                        await ev.wait()  # hold the response until told otherwise
                        return
                    if self.mode == "hold" and acts:
                        self.mode = "pass"
                        self.held.set()
                        await asyncio.sleep(self.hold_s)
                    cw.write(data)
                    await cw.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass

        t1 = asyncio.create_task(c2u())
        t2 = asyncio.create_task(u2c())
        t3 = asyncio.create_task(pump())
        try:
            # The relay ends when the server or the client side does, once every byte the
            # client sent before closing went upstream.
            await asyncio.wait({t2, t3}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (t1, t2, t3):
                t.cancel()
            for w in (cw, uw):
                self._open.discard(w)
                try:
                    w.close()
                except Exception:  # noqa: BLE001 — the socket may be closed already
                    pass


def _is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def nameserver(path: str = "/etc/resolv.conf") -> str:
    """The first nameserver resolv.conf names."""
    with open(path) as conf:
        for line in conf:
            fields = line.split()
            if len(fields) >= 2 and fields[0] == "nameserver":
                return fields[1]
    raise OSError(f"{path} names no nameserver")


def search_domains(path: str = "/etc/resolv.conf") -> tuple[str, ...]:
    """The search list resolv.conf names, which turns a short in-cluster name into the
    service's full one."""
    with open(path) as conf:
        for line in conf:
            fields = line.split()
            if fields and fields[0] == "search":
                return tuple(fields[1:])
    return ()


def resolve(name: str, server: str, search: tuple[str, ...] = (), timeout: float = 2.0) -> str:
    """The first IPv4 address `server` (`host` or `host:port`) answers for `name`, or for
    `name` under each domain of `search` in turn, each asked with one A query over UDP. A
    pod's hosts file can map a name to the pod itself, which is how Loom dials a sidecar
    under the store's name; the sidecar asks DNS instead."""
    names = [name] if name.endswith(".") else [name, *(f"{name}.{d}" for d in search)]
    for candidate in names[:-1]:
        try:
            return _ask(candidate, server, timeout)
        except OSError:
            continue
    return _ask(names[-1], server, timeout)


def _ask(name: str, server: str, timeout: float) -> str:
    host, port = server, 53
    if server.count(":") == 1:
        host, _, given = server.partition(":")
        port = int(given)
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    qid = random.getrandbits(16)
    question = b"".join(bytes([len(p)]) + p.encode("idna") for p in name.rstrip(".").split("."))
    query = struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0) + question + b"\0\0\1\0\1"
    with socket.socket(family, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(query, (host, port))
        while True:
            data = s.recv(4096)
            if len(data) >= 12 and struct.unpack("!H", data[:2])[0] == qid:
                break
    count = struct.unpack("!H", data[6:8])[0]
    offset = _skip_name(data, 12) + 4
    for _ in range(count):
        offset = _skip_name(data, offset)
        kind, _, _, size = struct.unpack("!HHIH", data[offset : offset + 10])
        offset += 10
        if kind == 1 and size == 4:
            return socket.inet_ntoa(data[offset : offset + 4])
        offset += size
    raise OSError(f"{server} has no address for {name}")


def _skip_name(data: bytes, offset: int) -> int:
    """The offset past a name in a DNS message: labels ending in a zero byte, or in a
    two-byte pointer to a name earlier in the message."""
    while True:
        size = data[offset]
        if size == 0:
            return offset + 1
        if size >= 0xC0:
            return offset + 2
        offset += 1 + size


# Postgres frontend request codes sent before the startup message, which the server
# answers with one byte.
_SSL_REQUEST = 80877103
_GSS_REQUEST = 80877104


class _PgTap:
    """The Postgres protocol of one connection, read as it passes: which statement each
    Execute or simple Query ran, and its outcome (the CommandComplete tag, `ERROR`, or a
    SELECT's first value), for the statements sent while held."""

    def __init__(self) -> None:
        self._fe = b""
        self._be = b""
        self._started = False
        self._one_byte_answers = 0
        self._off = False
        self._named: dict[bytes, str] = {}
        self._bound = ""
        # Statements awaiting their outcome: [text, held, first value].
        self._pending: list[list[str | bool]] = []

    def frontend(self, data: bytes, held: bool) -> None:
        if self._off:
            return
        self._fe += data
        while True:
            if not self._started:
                if len(self._fe) < 8:
                    return
                (size, code) = struct.unpack("!II", self._fe[:8])
                if len(self._fe) < size:
                    return
                self._fe = self._fe[size:]
                if code in (_SSL_REQUEST, _GSS_REQUEST):
                    self._one_byte_answers += 1
                else:
                    self._started = True
                continue
            if len(self._fe) < 5:
                return
            kind, size = self._fe[:1], struct.unpack("!I", self._fe[1:5])[0]
            if len(self._fe) < 1 + size:
                return
            body, self._fe = self._fe[5 : 1 + size], self._fe[1 + size :]
            self._message(kind, body, held)

    def _message(self, kind: bytes, body: bytes, held: bool) -> None:
        if kind == b"P":
            name, rest = body.split(b"\0", 1)
            self._named[name] = rest.split(b"\0", 1)[0].decode(errors="replace")
        elif kind == b"B":
            statement = body.split(b"\0", 2)[1]
            self._bound = self._named.get(statement, "")
        elif kind == b"E":
            self._pending.append([self._bound, held, ""])
        elif kind == b"Q":
            self._pending.append([body.split(b"\0", 1)[0].decode(errors="replace"), held, ""])

    def backend(self, data: bytes) -> list[tuple[str, str]]:
        done: list[tuple[str, str]] = []
        if self._off:
            return done
        self._be += data
        while self._one_byte_answers and self._be:
            answer, self._be = self._be[:1], self._be[1:]
            self._one_byte_answers -= 1
            if answer != b"N":
                self._off = True  # encrypted from here
                return done
        while len(self._be) >= 5:
            kind, size = self._be[:1], struct.unpack("!I", self._be[1:5])[0]
            if len(self._be) < 1 + size:
                break
            body, self._be = self._be[5 : 1 + size], self._be[1 + size :]
            if not self._pending:
                continue
            head = self._pending[0]
            if kind == b"D" and not head[2]:
                head[2] = _first_value(body)
            elif kind in (b"C", b"E", b"I"):
                outcome = "ERROR" if kind == b"E" else body.split(b"\0", 1)[0].decode()
                if kind == b"C" and outcome.startswith("SELECT") and head[2]:
                    outcome = str(head[2])
                self._pending.pop(0)
                if head[1]:
                    done.append((str(head[0]), outcome))
            elif kind == b"Z":
                self._pending.clear()  # the rest of the batch was skipped after an error
        return done


def _first_value(body: bytes) -> str:
    """The first column of a DataRow, as `t`/`f` for a boolean in either format."""
    if len(body) < 6:
        return ""
    (size,) = struct.unpack("!i", body[2:6])
    if size < 0:
        return "null"
    value = body[6 : 6 + size]
    if value in (b"\x01", b"t"):
        return "t"
    if value in (b"\x00", b"f"):
        return "f"
    return value.decode(errors="replace")[:40]
