"""The hosted fault gate's control endpoint: the mode of each group of fault proxy sidecars
in the cell (scripts/gates/fault_proxy_sidecar.py), which every sidecar polls each second.

A group is `ch` (every ClickHouse sidecar) or `pg` (every Postgres sidecar), and one pod's
sidecar of a group can be given a mode of its own. Each change moves the group's
generation; a sidecar applies its mode when the generation it polls differs from the one
it applied, and its next poll acknowledges it with its proxy's state (its mode, `held` and
its counts). So the gate times a window from the last acknowledgement of the pods running
when it opened, and a sidecar that starts during it polls before it relays its first byte,
so it joins the window. A sidecar that lost the gate past its grace goes back to `pass`
and forgets its generation, so it counts as not holding the mode until it applies it
again.

Every poll carries the sidecars' bearer token, compared in constant time.
"""

from __future__ import annotations

import hmac
import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

GROUPS = ("ch", "pg")
# Modes a proxy leaves for `pass` by itself once it acted on a request.
ONCE = ("hold", "drop_response")


@dataclass
class Seen:
    """A sidecar's last poll: the generation it had applied and its proxy's state."""

    applied: int
    at: float
    state: dict[str, Any] = field(default_factory=dict)


class Control:
    def __init__(self, token: str, *, host: str = "127.0.0.1", port: int = 0) -> None:
        if not token:
            raise ValueError("the control endpoint needs the sidecars' token")
        self.token = token
        self._lock = threading.Lock()
        self.generations = dict.fromkeys(GROUPS, 0)
        # (group, pod) -> mode; pod "" is the group's.
        self._modes: dict[tuple[str, str], dict[str, Any]] = {}
        self.seen: dict[tuple[str, str], Seen] = {}
        control = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                given = self.headers.get("Authorization", "").removeprefix("Bearer ")
                if not hmac.compare_digest(given.encode(), control.token.encode()):
                    self._answer(401, {"error": "a bearer token is required"})
                    return
                if self.path != "/poll":
                    self._answer(404, {"error": f"no POST {self.path}"})
                    return
                size = int(self.headers.get("Content-Length") or 0)
                try:
                    poll = json.loads(self.rfile.read(size) or b"{}")
                    self._answer(200, control.poll(poll))
                except (ValueError, KeyError) as e:
                    self._answer(400, {"error": str(e)})

            def _answer(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer((host, port), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        # shutdown() waits for serve_forever, which a gate that failed before start() never
        # ran.
        if self._thread.is_alive():
            self._server.shutdown()
        self._server.server_close()

    def set(self, group: str, mode: str = "pass", *, pod: str = "", **params: Any) -> int:
        """Give `group`, or one pod's sidecar of it, a mode; the group's new generation. A
        mode for the whole group drops the pods' own."""
        if group not in GROUPS:
            raise ValueError(f"unknown group {group!r}")
        with self._lock:
            if not pod:
                for key in [k for k in self._modes if k[0] == group]:
                    del self._modes[key]
            self._modes[(group, pod)] = {"mode": mode, **params}
            self.generations[group] += 1
            return self.generations[group]

    def poll(self, poll: dict[str, Any]) -> dict[str, Any]:
        group, pod = str(poll["group"]), str(poll.get("pod", ""))
        if group not in GROUPS:
            raise ValueError(f"unknown group {group!r}")
        with self._lock:
            state = {k: v for k, v in poll.items() if k not in ("group", "pod", "applied")}
            self.seen[(group, pod)] = Seen(int(poll.get("applied", 0)), time.time(), state)
            mode = self._modes.get((group, pod)) or self._modes.get((group, "")) or {}
            return {"generation": self.generations[group], "mode": mode or {"mode": "pass"}}

    def missing(self, group: str, generation: int, pods: list[str]) -> list[str]:
        """The pods of `pods` whose `group` sidecar has not acknowledged `generation`, or
        reports a mode other than the one it was given."""
        with self._lock:
            return [p for p in pods if not self._holds(group, p, generation)]

    def _holds(self, group: str, pod: str, generation: int) -> bool:
        seen = self.seen.get((group, pod))
        if seen is None or seen.applied < generation:
            return False
        given = self._modes.get((group, pod)) or self._modes.get((group, "")) or {}
        mode = given.get("mode", "pass")
        return mode in ONCE or seen.state.get("mode") == mode

    def states(self, group: str) -> dict[str, dict[str, Any]]:
        """Each pod's last reported proxy state for `group`."""
        with self._lock:
            return {pod: dict(s.state) for (g, pod), s in self.seen.items() if g == group}
