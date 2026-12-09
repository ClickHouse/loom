"""Helpers for the schema-check run tests: a TCP relay in front of the test's
ClickHouse that a test closes, opens again or stalls, and a database with one table
and a read-only account that holds a grant on that table alone."""

from __future__ import annotations

import contextlib
import socket
import threading
import uuid
from typing import Any

from tests.integration._resources import ch_target


class Relay:
    """A TCP relay on a kernel-assigned local port, run in its own threads so that a
    second process reaches it too. `close` stops listening and drops the open
    connections; `open` listens again on the same port; `stall` accepts and relays
    nothing back. No ClickHouse is stopped."""

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._lock = threading.Lock()
        self._open: list[socket.socket] = []
        self._listener: socket.socket | None = None
        self._stalled = False
        self.port = 0
        self.open()

    def open(self) -> None:
        self._stalled = False
        if self._listener is not None:
            return
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", self.port))
        listener.listen(64)
        self.port = listener.getsockname()[1]
        self._listener = listener
        threading.Thread(target=self._accept, args=(listener,), daemon=True).start()

    def close(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            # A blocked accept returns only on shutdown; close alone leaves it waiting.
            with contextlib.suppress(OSError):
                listener.shutdown(socket.SHUT_RDWR)
            listener.close()
        with self._lock:
            held, self._open = self._open, []
        for sock in held:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()

    def stall(self) -> None:
        self._stalled = True

    def _accept(self, listener: socket.socket) -> None:
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            with self._lock:
                self._open.append(client)
            if self._stalled:
                continue
            try:
                upstream = socket.create_connection(self._target, timeout=10)
            except OSError:
                client.close()
                continue
            with self._lock:
                self._open.append(upstream)
            for source, sink in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pump, args=(source, sink), daemon=True).start()

    @staticmethod
    def _pump(source: socket.socket, sink: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                sink.sendall(data)
        except OSError:
            pass
        finally:
            for sock in (source, sink):
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)


class CheckedSource:
    """The test's ClickHouse as a source: a database `analytics_<suffix>` with a table
    `events (user_id UInt64, ts DateTime, kind String)` and an account that may select
    from that table and holds no grant on `system.query_log`, behind a relay. `drop`
    removes both by their exact names."""

    def __init__(self, ch_client: Any) -> None:
        suffix = uuid.uuid4().hex[:8]
        self.ch = ch_client
        self.database = f"analytics_{suffix}"
        self.account = f"analytics_reader_{suffix}"
        self.password = uuid.uuid4().hex
        target = ch_target()
        self.relay = Relay(str(target["host"]), int(target["port"]))
        ch_client.command(f"CREATE DATABASE {self.database}")
        ch_client.command(
            f"CREATE TABLE {self.database}.events (user_id UInt64, ts DateTime, kind String) "
            "ENGINE = MergeTree ORDER BY ts"
        )
        ch_client.command(
            f"CREATE USER {self.account} IDENTIFIED BY '{self.password}' SETTINGS readonly = 2"
        )
        self.grant()

    def grant(self) -> None:
        self.ch.command(f"GRANT SELECT ON {self.database}.events TO {self.account}")

    def revoke(self) -> None:
        self.ch.command(f"REVOKE SELECT ON {self.database}.events FROM {self.account}")

    def rotate(self) -> None:
        """A new password for the account: the registration is added again with it."""
        self.password = uuid.uuid4().hex
        self.ch.command(f"ALTER USER {self.account} IDENTIFIED BY '{self.password}'")

    def registration(self, name: str = "warehouse") -> dict[str, Any]:
        """The body of a knowledge.query_history.add for schema checks only, through
        the relay."""
        return {
            "name": name,
            "host": "127.0.0.1",
            "port": self.relay.port,
            "secure": False,
            "user": self.account,
            "password": self.password,
            "databases": [self.database],
            "query_log": False,
        }

    def column(self, name: str = "user_id", type: str = "UInt") -> dict[str, str]:
        return {"database": self.database, "table": "events", "column": name, "type": type}

    def statements(self) -> list[str]:
        """Every statement the account ran on the source, oldest first."""
        self.ch.command("SYSTEM FLUSH LOGS query_log")
        rows = self.ch.query(
            "SELECT query FROM system.query_log WHERE user = {user:String} "
            "AND type = 'QueryFinish' AND event_date >= yesterday() "
            "ORDER BY event_time_microseconds",
            parameters={"user": self.account},
        ).result_rows
        return [str(query).strip() for (query,) in rows]

    def drop(self) -> None:
        self.relay.close()
        self.ch.command(f"DROP USER IF EXISTS {self.account}")
        self.ch.command(f"DROP DATABASE IF EXISTS {self.database} SYNC")
