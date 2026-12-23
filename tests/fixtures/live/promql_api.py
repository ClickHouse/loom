"""A fake Prometheus-compatible query API: `buildinfo`, `query` and `query_range` over a
list of series, each request recorded (method, path, form, headers).

It answers a selector by matching its own reading of the query's `{...}` blocks, and of a
metric name before one, against each series' labels: every matcher of every block must
hold. `vector(1)` answers one sample. A `timeout` or `step` the API's own parser refuses
(a number of seconds, or whole counts of units such as `1m30s`) answers 400 `bad_data`.
Modes:

- `honest`: the matchers are applied;
- `leaky`: they are ignored, so every series is returned;
- `status`: every query answers `status` with `Retry-After: retry_after` when set.

`transport()` serves it to an `httpx` client in-process; `serve()` runs it on a loopback
port in a thread and shuts it down after.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Literal
from urllib.parse import parse_qsl, urlsplit

import httpx

Mode = Literal["honest", "leaky", "status"]

_BLOCK = re.compile(r"([a-zA-Z_:][a-zA-Z0-9_:]*)?\{([^{}]*)\}")
_MATCHER = re.compile(r'\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*(=~|!~|!=|=)\s*"((?:[^"\\]|\\.)*)"\s*,?')
_BARE = re.compile(r"\b([a-zA-Z_:][a-zA-Z0-9_:]*)\b(?!\s*[({])")
# A duration as the API reads one with units: whole counts only, so `9.750s` is refused.
_UNITS = re.compile(
    r"(?:([0-9]+)y)?(?:([0-9]+)w)?(?:([0-9]+)d)?(?:([0-9]+)h)?(?:([0-9]+)m)?"
    r"(?:([0-9]+)s)?(?:([0-9]+)ms)?"
)
_UNIT_S = (31_536_000, 604_800, 86_400, 3_600, 60, 1, 0.001)


def series(n: int, *, name: str = "up", **labels: str) -> list[dict[str, str]]:
    """`n` series of `name`, each with an `instance` of its own and `labels`."""
    return [{"__name__": name, "instance": f"host-{i:03d}", **labels} for i in range(n)]


@dataclass
class Recorded:
    method: str
    path: str
    form: dict[str, str]
    headers: dict[str, str]


def duration_s(text: str) -> float | None:
    """A `timeout` or `step` as the API parses it: a number of seconds first, else whole
    counts of units; None for text it refuses."""
    try:
        return float(text)
    except ValueError:
        pass
    found = _UNITS.fullmatch(text)
    if not text or found is None:
        return None
    return sum(int(n) * size for n, size in zip(found.groups(), _UNIT_S, strict=True) if n)


def _unescape(value: str) -> str:
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t", "r": "\r"}.get(m[1], m[1]), value)


def _holds(labels: Mapping[str, str], label: str, op: str, value: str) -> bool:
    have = labels.get(label, "")
    if op == "=":
        return have == value
    if op == "!=":
        return have != value
    found = re.fullmatch(value, have) is not None
    return found if op == "=~" else not found


def _selected(query: str) -> list[tuple[str, str, str]]:
    """Every matcher of every `{...}` block, and `__name__` for a metric name before one or
    standing alone."""
    out: list[tuple[str, str, str]] = []
    for block in _BLOCK.finditer(query):
        if block.group(1):
            out.append(("__name__", "=", block.group(1)))
        out += [(m[1], m[2], _unescape(m[3])) for m in _MATCHER.finditer(block.group(2))]
    if not out and (bare := _BARE.search(query)) and bare.group(1) not in ("vector", "time"):
        out.append(("__name__", "=", bare.group(1)))
    return out


@dataclass
class FakePromql:
    stored: list[dict[str, str]] = field(default_factory=list)
    mode: Mode = "honest"
    status: int = 200
    retry_after: str | None = None
    # The `errorType` and `error` of an error answer; None answers no query error, as a
    # proxy before the API does.
    error_type: str | None = "bad_data"
    error: str = "upstream says: secret upstream text"
    version: str = "2.53.0"
    # A status of its own for buildinfo; None answers it.
    buildinfo_status: int | None = None
    # The `data` a successful buildinfo answers in place of its own.
    buildinfo_data: Any = None
    # A result type ("matrix" or "vector") the query answers in place of its own, to drift
    # from a spec.
    result_type: str | None = None
    # Bytes appended to a 200 body, to pass a read bound.
    padding: int = 0
    requests: list[Recorded] = field(default_factory=list)
    # Each request an in-process client sent, with its URL and extensions.
    sent: list[httpx.Request] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def queries(self, path: str = "") -> list[Recorded]:
        """The query requests, of `path` when given."""
        return [r for r in self.requests if "query" in r.path and r.path.endswith(path)]

    def _matching(self, query: str) -> list[dict[str, str]]:
        if self.mode == "leaky":
            return list(self.stored)
        wanted = _selected(query)
        return [s for s in self.stored if all(_holds(s, *m) for m in wanted)]

    def answer(
        self, method: str, path: str, form: Mapping[str, str], headers: Mapping[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        """(status, headers, body) of one request, which is recorded."""
        with self._lock:
            self.requests.append(Recorded(method, path, dict(form), dict(headers)))
        if path.endswith("/api/v1/status/buildinfo"):
            if self.buildinfo_status is not None:
                return self.buildinfo_status, {}, b'{"status":"error"}'
            data = self.buildinfo_data
            if data is None:
                data = {"version": self.version, "revision": "abc"}
            return 200, {}, json.dumps({"status": "success", "data": data}).encode()
        if not path.endswith(("/api/v1/query", "/api/v1/query_range")):
            return 404, {}, b"not found"
        for name in ("timeout", "step"):
            if name in form and duration_s(form[name]) is None:
                error = {"status": "error", "errorType": "bad_data", "error": f"invalid {name}"}
                return 400, {}, json.dumps(error).encode()
        if self.status != 200:
            extra = {"Retry-After": self.retry_after} if self.retry_after else {}
            if 300 <= self.status < 400:
                extra["Location"] = "https://elsewhere.example.com/api/v1/query"
            if self.error_type is None:
                return self.status, extra, b"upstream unavailable"
            error = {"status": "error", "errorType": self.error_type, "error": self.error}
            return self.status, extra, json.dumps(error).encode()
        query = form.get("query", "")
        kind = self.result_type or ("matrix" if path.endswith("/query_range") else "vector")
        data = self._range(query, form) if kind == "matrix" else self._instant(query, form)
        body = json.dumps({"status": "success", "data": data}).encode()
        return 200, {}, body + b" " * self.padding

    def _instant(self, query: str, form: Mapping[str, str]) -> dict[str, Any]:
        at = float(form.get("time") or form.get("end") or "1700000000")
        if query.strip() == "vector(1)":
            return {"resultType": "vector", "result": [{"metric": {}, "value": [at, "1"]}]}
        result = [{"metric": s, "value": [at, "1"]} for s in self._matching(query)]
        return {"resultType": "vector", "result": result}

    def _range(self, query: str, form: Mapping[str, str]) -> dict[str, Any]:
        at = form.get("time", "1700000000")
        start, end = float(form.get("start", at)), float(form.get("end", at))
        step = duration_s(form.get("step", "60")) or 60.0
        times = [start + i * step for i in range(int((end - start) // step) + 1)]
        result = [{"metric": s, "values": [[t, "1"] for t in times]} for s in self._matching(query)]
        return {"resultType": "matrix", "result": result}

    # ---- serving

    def transport(self) -> httpx.MockTransport:
        """The fake behind an `httpx` client, in-process."""

        def handle(request: httpx.Request) -> httpx.Response:
            self.sent.append(request)
            form = dict(parse_qsl(request.content.decode())) if request.content else {}
            status, headers, body = self.answer(
                request.method, request.url.path, form, dict(request.headers)
            )
            return httpx.Response(status, headers=headers, content=body)

        return httpx.MockTransport(handle)

    @contextmanager
    def serve(self) -> Iterator[int]:
        """The fake on a loopback port, in a thread, shut down after: its port."""
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode() if length else ""
                status, headers, body = fake.answer(
                    method, urlsplit(self.path).path, dict(parse_qsl(raw)), dict(self.headers)
                )
                self.send_response(status)
                for k, v in {"Content-Type": "application/json", **headers}.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self._reply("GET")

            def do_POST(self) -> None:
                self._reply("POST")

            def log_message(self, *_: Any) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_address[1]
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def matrix_values(answer: Sequence[Any]) -> list[int]:
    """The points of each series of a matrix row list: `[metric, values]` rows."""
    return [len(row[1]) for row in answer]
