"""`loom lite --stdio` / `clickhouse-loom-lite --stdio`:

1. CLI flag wiring, port defaults, and refusal on non-serving / service modes.
2. Stdio-to-HTTP JSON-RPC bridge: session headers, negotiated protocol version,
   stateless 2026-07-28 headers, notification suppression, error replies, and
   session close (`DELETE /mcp`) on EOF.
3. Real-process cold start & proxy to an already-running Lite on the same data
   directory: stdout carries pure newline-delimited JSON-RPC only, early frames
   sent during boot are preserved, stdin EOF stops a supervised server cleanly,
   and proxying to an existing Lite opens no second store and leaves it running.
4. `lite/Dockerfile` and release workflow wiring for `ghcr.io/clickhouse/loom-lite`.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from server.cli import _lite_stdio, lite
from server.core.file_lock import lock_exclusive

ROOT = Path(__file__).resolve().parents[2]
_WAIT_S = 30.0


# ---------------------------------------------------------------------------
# 1. CLI flags & port selection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["--stdio", "--restore-cleanup"],
        ["--stdio", "--move", "--to-clickhouse", "https://u@ch:8443"],
        ["--stdio", "--export", "--out", "bundle"],
        ["--stdio", "service", "install"],
    ],
)
def test_stdio_is_refused_with_non_serving_modes_and_service(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    from server.cli import app, lite_service

    ran: list[argparse.Namespace] = []
    monkeypatch.setattr(lite, "run", lambda args: ran.append(args) or 0)
    for mode in ("restore_cleanup", "move", "export"):
        monkeypatch.setattr(lite, mode, lambda args: ran.append(args) or 0)
    monkeypatch.setattr(lite_service, "_manager", lambda: pytest.fail("a service was reached"))
    assert app.main(["lite", *argv]) == 2 and ran == []
    assert "--stdio" in capsys.readouterr().err


def test_stdio_flag_uses_free_port_unless_explicitly_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import app

    ran: list[argparse.Namespace] = []
    monkeypatch.setattr(lite, "run", lambda args: ran.append(args) or 0)
    assert app.main(["lite", "--stdio"]) == 0
    assert app.main(["lite", "--stdio", "--port", "7788"]) == 0
    assert [(a.stdio, lite.port_of(a)) for a in ran] == [(True, 0), (True, 7788)]


def test_stdio_never_prompts_for_local_llm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lite, "_on_terminal", lambda: True)
    monkeypatch.setattr(lite.local_llm_preset, "ollama_answers", lambda: True)
    args = argparse.Namespace(ephemeral=False, stop_on_stdin_close=False, stdio=True)
    assert lite._offered_local_llm(args, tmp_path, tmp_path / lite.SETTINGS_FILE) is False


def test_stdio_token_forwarded_only_when_auth_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOM_API_KEY", "secret-jwt")

    class _Settings:
        def __init__(self, auth: bool) -> None:
            self._auth = auth

        def auth_actually_required(self) -> bool:
            return self._auth

    assert lite._stdio_token(_Settings(False)) == ""
    assert lite._stdio_token(_Settings(True)) == "secret-jwt"


# ---------------------------------------------------------------------------
# 2. Bridge unit tests (in-process via httpx MockTransport)
# ---------------------------------------------------------------------------


def _run_bridge(
    lines: list[str],
    handler: Any,
    *,
    token: str = "",
    tick: Any = None,
) -> tuple[int, list[dict[str, Any]]]:
    stream = io.BytesIO("".join(f"{line}\n" for line in lines).encode("utf-8"))
    out = io.BytesIO()
    stdin_lines = _lite_stdio.StdinLines(stream)
    transport = httpx.MockTransport(handler)
    code = _lite_stdio.bridge_stdio(
        "http://127.0.0.1:7777",
        stdin_lines=stdin_lines,
        rpc_out=out,
        tick=tick,
        token=token,
        client_factory=lambda **kw: httpx.Client(transport=transport, **kw),
    )
    raw_lines = [ln for ln in out.getvalue().decode("utf-8").splitlines() if ln.strip()]
    return code, [json.loads(ln) for ln in raw_lines]


def test_bridge_forwards_coding_compact_session_headers_and_closes_on_eof() -> None:
    seen: list[tuple[str, str, dict[str, str], bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), dict(request.headers), request.content))
        if request.method == "DELETE":
            return httpx.Response(200, json={"session_id": "sess-1", "run_closed": True})
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "sess-1"},
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "protocolVersion": "2025-11-25",
                        "serverInfo": {"name": "loom", "version": "1.0"},
                    },
                },
            )
        if method == "notifications/initialized":
            return httpx.Response(202, content=b"")
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"tools": [{"name": "loom_search"}]},
                },
            )
        return httpx.Response(
            404,
            json={
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "error": {"code": -32601, "message": "not found"},
            },
        )

    code, replies = _run_bridge(
        [
            "",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25"},
                }
            ),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        ],
        handler,
        token="tok-123",
    )
    assert code == 0
    assert [r["id"] for r in replies] == [1, 2]
    assert replies[1]["result"]["tools"] == [{"name": "loom_search"}]

    assert [s[0] for s in seen] == ["POST", "POST", "POST", "DELETE"]
    for _method, url, hdrs, _ in seen[:3]:
        assert url == "http://127.0.0.1:7777/mcp?toolset=coding&schema_profile=compact"
        assert hdrs["authorization"] == "Bearer tok-123"
    # Session id & protocol version captured from initialize and echoed on subsequent calls.
    assert "mcp-session-id" not in seen[0][2]
    assert seen[1][2]["mcp-session-id"] == "sess-1"
    assert seen[1][2]["mcp-protocol-version"] == "2025-11-25"
    assert seen[2][2]["mcp-session-id"] == "sess-1"
    assert seen[2][2]["mcp-protocol-version"] == "2025-11-25"
    # Session closed via DELETE /mcp on EOF.
    assert seen[3][1] == "http://127.0.0.1:7777/mcp"
    assert seen[3][2]["mcp-session-id"] == "sess-1"


def test_bridge_sets_modern_stateless_headers_without_session_id() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.headers))
        body = json.loads(request.content)
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}}
        )

    req = {
        "jsonrpc": "2.0",
        "id": "m1",
        "method": "tools/call",
        "params": {
            "name": "loom_memory_get",
            "arguments": {},
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    }
    code, replies = _run_bridge([json.dumps(req)], handler)
    assert code == 0 and len(replies) == 1
    assert seen[0]["mcp-protocol-version"] == "2026-07-28"
    assert seen[0]["mcp-method"] == "tools/call"
    assert seen[0]["mcp-name"] == "loom_memory_get"
    assert "mcp-session-id" not in seen[0]


def test_bridge_returns_jsonrpc_error_on_transport_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    code, replies = _run_bridge(
        [
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/list"}),
        ],
        handler,
    )
    assert code == 0
    assert len(replies) == 1
    assert replies[0]["id"] == 9
    assert replies[0]["error"]["code"] == -32000


def _listen_request(req_id: Any = "sub-1") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "subscriptions/listen",
        "params": {
            "notifications": {"toolsListChanged": True},
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    }


def test_bridge_streams_subscriptions_listen_frames_from_mcp_listen() -> None:
    """SSE frames produced by `mcp_listen.listen_frames` are forwarded one JSON-RPC frame
    per line while keep-alive comments are skipped."""
    from server.transport import mcp_listen

    now = [0.0]
    digests = iter(["v1", "v1", "v2"])

    async def _collect() -> list[str]:
        async def digest(_name: str) -> str:
            return next(digests)

        async def ended() -> bool:
            return False

        async def disconnected() -> bool:
            return False

        async def sleep(dt: float) -> None:
            # First tick triggers keepalive (>= KEEPALIVE_S), second triggers list_changed,
            # third reaches LISTEN_MAX_S to emit the final result frame.
            if now[0] == 0.0:
                now[0] += mcp_listen.KEEPALIVE_S
            elif now[0] < mcp_listen.KEEPALIVE_S + 1.0:
                now[0] += 1.0
            else:
                now[0] += mcp_listen.LISTEN_MAX_S

        out: list[str] = []
        async for chunk in mcp_listen.listen_frames(
            "sub-1",
            {"toolsListChanged": True},
            digest=digest,
            ended=ended,
            disconnected=disconnected,
            clock=lambda: now[0],
            sleep=sleep,
        ):
            out.append(chunk)
        return out

    sse_chunks = asyncio.run(_collect())
    assert any(chunk.startswith(": keepalive") for chunk in sse_chunks)
    payload = "".join(sse_chunks).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["mcp-method"] == "subscriptions/listen"
        assert "text/event-stream" in request.headers["accept"]
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream; charset=utf-8"},
            content=payload,
        )

    code, replies = _run_bridge([json.dumps(_listen_request("sub-1"))], handler)
    assert code == 0
    assert len(replies) == 3
    assert replies[0]["method"] == "notifications/subscriptions/acknowledged"
    assert replies[0]["params"]["notifications"] == {"toolsListChanged": True}
    assert replies[1]["method"] == "notifications/tools/list_changed"
    assert replies[2]["id"] == "sub-1" and "result" in replies[2]


def test_bridge_services_second_request_while_subscription_is_open() -> None:
    """A long-lived `subscriptions/listen` SSE stream must not block subsequent stdin
    requests; frames from both arrive as separate newline-delimited JSON-RPC messages."""
    from server.transport import mcp_listen

    second_handled = threading.Event()
    ack_written = threading.Event()
    second_written = threading.Event()
    all_frames: list[dict[str, Any]] = []
    frames_lock = threading.Lock()

    class _StreamOut:
        def write(self, data: bytes) -> int:
            for ln in data.decode("utf-8").splitlines():
                if not ln.strip():
                    continue
                msg = json.loads(ln)
                with frames_lock:
                    all_frames.append(msg)
                if msg.get("method") == "notifications/subscriptions/acknowledged":
                    ack_written.set()
                elif msg.get("id") == "req-2":
                    second_written.set()
            return len(data)

        def flush(self) -> None:
            pass

    class _QueueInput:
        def __init__(self) -> None:
            self._q: queue.Queue[bytes] = queue.Queue()

        def push(self, line: bytes) -> None:
            self._q.put(line)

        def readline(self) -> bytes:
            return self._q.get()

    class _LiveListenStream(httpx.SyncByteStream):
        def __iter__(self) -> Any:
            tag = {"io.modelcontextprotocol/subscriptionId": "sub-1"}
            yield mcp_listen._frame(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/subscriptions/acknowledged",
                    "params": {"notifications": {"toolsListChanged": True}, "_meta": tag},
                }
            ).encode("utf-8")
            assert second_handled.wait(timeout=5.0), "second request was blocked by subscription"
            yield b": keepalive\n\n"
            yield mcp_listen._frame(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/tools/list_changed",
                    "params": {"_meta": tag},
                }
            ).encode("utf-8")
            yield mcp_listen._frame(
                {"jsonrpc": "2.0", "id": "sub-1", "result": {"_meta": tag}}
            ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("method") == "subscriptions/listen":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=_LiveListenStream(),
            )
        assert body["id"] == "req-2" and body["method"] == "tools/list"
        second_handled.set()
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": "req-2", "result": {"tools": [{"name": "loom_search"}]}},
        )

    stdin_q = _QueueInput()
    out = _StreamOut()
    transport = httpx.MockTransport(handler)
    result_code: list[int] = []

    def _run() -> None:
        result_code.append(
            _lite_stdio.bridge_stdio(
                "http://127.0.0.1:7777",
                stdin_lines=_lite_stdio.StdinLines(stdin_q),
                rpc_out=out,
                client_factory=lambda **kw: httpx.Client(transport=transport, **kw),
            )
        )

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    stdin_q.push((json.dumps(_listen_request("sub-1")) + "\n").encode("utf-8"))
    assert ack_written.wait(timeout=5.0), "subscription ack never arrived"

    # Send a second request while the subscription stream is still open and waiting.
    second_req = {
        "jsonrpc": "2.0",
        "id": "req-2",
        "method": "tools/list",
        "params": {
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            }
        },
    }
    stdin_q.push((json.dumps(second_req) + "\n").encode("utf-8"))
    assert second_written.wait(timeout=5.0), "second request reply never arrived"

    # Close stdin; subscription finishes emitting list_changed + final result cleanly.
    stdin_q.push(b"")
    worker.join(timeout=5.0)
    assert not worker.is_alive() and result_code == [0]

    with frames_lock:
        frames = list(all_frames)
    assert len(frames) == 4
    assert frames[0]["method"] == "notifications/subscriptions/acknowledged"
    assert frames[1]["id"] == "req-2"
    assert frames[2]["method"] == "notifications/tools/list_changed"
    assert frames[3]["id"] == "sub-1" and "result" in frames[3]


def test_bridge_closes_active_subscription_on_eof_and_forwards_json_errors() -> None:
    """An open subscription stream is closed on EOF without hanging, and JSON refusals
    from `subscriptions/listen` (e.g. HTTP 400) are forwarded as JSON-RPC error frames."""
    stream_closed = threading.Event()

    class _NeverEndingStream(httpx.SyncByteStream):
        def __iter__(self) -> Any:
            yield (
                b'data: {"jsonrpc":"2.0","method":"notifications/subscriptions/acknowledged",'
                b'"params":{"notifications":{"toolsListChanged":true}}}\n\n'
            )
            stream_closed.wait(timeout=10.0)

        def close(self) -> None:
            stream_closed.set()

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("id") == "bad-sub":
            return httpx.Response(
                400,
                json={
                    "jsonrpc": "2.0",
                    "id": "bad-sub",
                    "error": {"code": -32602, "message": "notifications must be an object"},
                },
            )
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=_NeverEndingStream()
        )

    bad_req = {
        "jsonrpc": "2.0",
        "id": "bad-sub",
        "method": "subscriptions/listen",
        "params": {
            "notifications": "not-an-object",
            "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"},
        },
    }
    started = time.monotonic()
    code, replies = _run_bridge(
        [json.dumps(_listen_request("open-sub")), json.dumps(bad_req)], handler
    )
    elapsed = time.monotonic() - started
    assert code == 0 and elapsed < 2.0
    assert stream_closed.is_set()
    assert any(r.get("method") == "notifications/subscriptions/acknowledged" for r in replies)
    assert any(r.get("id") == "bad-sub" and r["error"]["code"] == -32602 for r in replies)


def test_bridge_caps_concurrent_listeners_and_keeps_serving_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Excess `subscriptions/listen` requests past `_MAX_LISTENERS` return a JSON-RPC
    error while active listeners stay open and subsequent normal requests keep working."""
    monkeypatch.setattr(_lite_stdio, "_MAX_LISTENERS", 2)
    ack_count = 0
    both_acked = threading.Event()
    excess_replied = threading.Event()
    normal_replied = threading.Event()
    frames_lock = threading.Lock()
    all_frames: list[dict[str, Any]] = []
    closed_events: list[threading.Event] = []
    listen_calls = 0

    class _StreamOut:
        def write(self, data: bytes) -> int:
            nonlocal ack_count
            for ln in data.decode("utf-8").splitlines():
                if not ln.strip():
                    continue
                msg = json.loads(ln)
                with frames_lock:
                    all_frames.append(msg)
                    if msg.get("method") == "notifications/subscriptions/acknowledged":
                        ack_count += 1
                        if ack_count == 2:
                            both_acked.set()
                    elif msg.get("id") == "sub-3":
                        excess_replied.set()
                    elif msg.get("id") == "req-4":
                        normal_replied.set()
            return len(data)

        def flush(self) -> None:
            pass

    class _QueueInput:
        def __init__(self) -> None:
            self._q: queue.Queue[bytes] = queue.Queue()

        def push(self, line: bytes) -> None:
            self._q.put(line)

        def readline(self) -> bytes:
            return self._q.get()

    class _HeldStream(httpx.SyncByteStream):
        def __init__(self, sub_id: str, closed: threading.Event) -> None:
            self._sub_id = sub_id
            self._closed = closed

        def __iter__(self) -> Any:
            payload = {
                "jsonrpc": "2.0",
                "method": "notifications/subscriptions/acknowledged",
                "params": {
                    "notifications": {"toolsListChanged": True},
                    "_meta": {"io.modelcontextprotocol/subscriptionId": self._sub_id},
                },
            }
            yield f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()
            self._closed.wait(timeout=10.0)

        def close(self) -> None:
            self._closed.set()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal listen_calls
        body = json.loads(request.content)
        if body.get("method") == "subscriptions/listen":
            listen_calls += 1
            closed = threading.Event()
            closed_events.append(closed)
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=_HeldStream(str(body["id"]), closed),
            )
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": []}},
        )

    stdin_q = _QueueInput()
    transport = httpx.MockTransport(handler)
    result_code: list[int] = []

    def _run() -> None:
        result_code.append(
            _lite_stdio.bridge_stdio(
                "http://127.0.0.1:7777",
                stdin_lines=_lite_stdio.StdinLines(stdin_q),
                rpc_out=_StreamOut(),
                client_factory=lambda **kw: httpx.Client(transport=transport, **kw),
            )
        )

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    stdin_q.push((json.dumps(_listen_request("sub-1")) + "\n").encode("utf-8"))
    stdin_q.push((json.dumps(_listen_request("sub-2")) + "\n").encode("utf-8"))
    assert both_acked.wait(timeout=5.0)

    # Third concurrent listener exceeds the cap and gets a JSON-RPC error without hitting HTTP.
    stdin_q.push((json.dumps(_listen_request("sub-3")) + "\n").encode("utf-8"))
    assert excess_replied.wait(timeout=5.0)

    # Normal requests still succeed while both allowed listeners stay open.
    normal_req = {"jsonrpc": "2.0", "id": "req-4", "method": "tools/list", "params": {}}
    stdin_q.push((json.dumps(normal_req) + "\n").encode("utf-8"))
    assert normal_replied.wait(timeout=5.0)

    stdin_q.push(b"")
    worker.join(timeout=5.0)
    assert not worker.is_alive() and result_code == [0]
    assert listen_calls == 2
    assert len(closed_events) == 2 and all(ev.is_set() for ev in closed_events)

    with frames_lock:
        by_id = {f["id"]: f for f in all_frames if "id" in f}
    assert by_id["sub-3"]["error"]["code"] == -32000
    assert "concurrent subscriptions" in by_id["sub-3"]["error"]["message"]
    assert by_id["req-4"]["result"] == {"tools": []}


def test_bridge_survives_listener_thread_start_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """When `Thread.start()` raises `RuntimeError`, the failed listener is not tracked,
    returns a JSON-RPC error, and subsequent requests plus clean EOF shutdown succeed."""
    orig_start = threading.Thread.start

    def _fail_listener_start(self: threading.Thread) -> None:
        if self.name == "loom-lite-stdio-listen":
            raise RuntimeError("can't start new thread")
        orig_start(self)

    monkeypatch.setattr(threading.Thread, "start", _fail_listener_start)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}}
        )

    code, replies = _run_bridge(
        [
            json.dumps(_listen_request("sub-fail")),
            json.dumps({"jsonrpc": "2.0", "id": "req-ok", "method": "tools/list", "params": {}}),
        ],
        handler,
    )
    assert code == 0
    assert len(replies) == 2
    assert replies[0]["id"] == "sub-fail" and replies[0]["error"]["code"] == -32000
    assert replies[1] == {"jsonrpc": "2.0", "id": "req-ok", "result": {"ok": True}}


# ---------------------------------------------------------------------------
# 3. Real-process end-to-end tests (cold start, proxy to running Lite, boot EOF)
# ---------------------------------------------------------------------------

_STAND_IN_SERVER = """
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        ready = self.path != "/v1/health/ready" or os.environ.get("STAND_IN_READY", "1") == "1"
        body = {"status": "ok", "instance": f"stand-in:{os.getpid()}", "failing": []}
        self.send_response(200 if ready else 503)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        msg = json.loads(raw)
        method = msg.get("method")
        if method == "notifications/initialized":
            self.send_response(202)
            self.end_headers()
            return
        if method == "initialize":
            res = {"protocolVersion": "2025-11-25", "serverInfo": {"name": "loom", "version": "test"}}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Mcp-Session-Id", f"sid-{os.getpid()}")
            self.end_headers()
            self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": res}).encode())
            return
        if method == "tools/list":
            res = {
                "tools": [{"name": "loom_memory_set"}, {"name": "loom_memory_search"}],
                "toolset": qs.get("toolset", [""])[0],
                "schema_profile": qs.get("schema_profile", [""])[0],
                "session": self.headers.get("Mcp-Session-Id", ""),
                "server_pid": os.getpid(),
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": res}).encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"echo": method}}).encode())

    def do_DELETE(self):
        if log := os.environ.get("STAND_IN_DELETE_LOG"):
            with open(log, "a") as f:
                f.write(self.headers.get("Mcp-Session-Id", "") + "\\n")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"run_closed":true}')

    def log_message(self, *args):
        pass

server = HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler)
# Deliberately print noisy output on stdout to prove --stdio isolates child stdout to stderr.
print(f"NOISY_SERVER_BANNER pid={os.getpid()}", flush=True)
server.serve_forever()
"""

_STAND_IN_LITE = """
import os, subprocess, sys
from server.cli import app, lite

def child(module, args, env, **kwargs):
    assert module == "server.cli", module
    port = args[args.index("--port") + 1]
    server = subprocess.Popen(
        [sys.executable, sys.argv[1], port], env=env, start_new_session=True, **kwargs
    )
    if pid_file := os.environ.get("STAND_IN_SERVER_PID_FILE"):
        with open(pid_file, "a") as f:
            f.write(f"{server.pid}\\n")
    return server

lite._child = child
raise SystemExit(app.main(["lite", *sys.argv[2:]]))
"""


def _base_env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    kept = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
    return kept | {
        "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "sdk" / "python")]),
        "HOME": str(home),
        "LOOM_ENV_FILE": "",
        "LOOM_EMBEDDING_MODEL": "fake-ngram-1024",
        "LOOM_DOCUMENT_EXTRACTOR_URL": "http://127.0.0.1:9",
        "LOOM_LOCAL_LLM_BASE_URL": "http://127.0.0.1:9/v1",
        "LOOM_ASSISTANT_ENABLED": "false",
        "OTEL_SDK_DISABLED": "true",
    }


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _cleanup_pids(pid_file: Path) -> None:
    if not pid_file.exists():
        return
    for raw in pid_file.read_text().splitlines():
        if raw.strip().isdigit():
            with contextlib.suppress(OSError):
                os.kill(int(raw.strip()), signal.SIGKILL)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process signals")
def test_stdio_cold_start_speaks_pure_jsonrpc_and_stops_server_on_eof(tmp_path: Path) -> None:
    server_script = tmp_path / "stand_in_server.py"
    lite_script = tmp_path / "stand_in_lite.py"
    server_script.write_text(_STAND_IN_SERVER)
    lite_script.write_text(_STAND_IN_LITE)
    data_dir = tmp_path / "data"
    pid_file = tmp_path / "server.pids"
    delete_log = tmp_path / "deletes.log"
    env = _base_env(tmp_path) | {
        "STAND_IN_SERVER_PID_FILE": str(pid_file),
        "STAND_IN_DELETE_LOG": str(delete_log),
    }

    messages = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            }
        )
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        + "\n"
    ).encode("utf-8")

    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                str(lite_script),
                str(server_script),
                "--stdio",
                "--path",
                str(data_dir),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        # Send all frames immediately (while Lite is still booting) and close stdin.
        stdout_bytes, stderr_bytes = proc.communicate(input=messages, timeout=_WAIT_S)
        assert proc.returncode == 0, stderr_bytes.decode(errors="replace")

        # Every stdout line must be pure JSON-RPC — zero banner or child server noise.
        out_lines = [ln for ln in stdout_bytes.decode("utf-8").splitlines() if ln.strip()]
        assert len(out_lines) == 2, (
            f"stdout={out_lines!r}\nstderr={stderr_bytes.decode(errors='replace')}"
        )
        init_resp, list_resp = [json.loads(ln) for ln in out_lines]
        assert init_resp["id"] == 1
        assert list_resp["id"] == 2
        assert list_resp["result"]["toolset"] == "coding"
        assert list_resp["result"]["schema_profile"] == "compact"
        assert list_resp["result"]["session"].startswith("sid-")

        # Child's noisy banner was redirected to stderr, never stdout.
        assert "NOISY_SERVER_BANNER" in stderr_bytes.decode("utf-8", errors="replace")
        # Session was closed on EOF, running file removed, and supervised server stopped.
        assert delete_log.read_text().strip().startswith("sid-")
        assert not (data_dir / lite.RUNNING_FILE).exists()
        server_pids = [int(p) for p in pid_file.read_text().splitlines() if p.strip()]
        assert len(server_pids) == 1
        assert not _alive(server_pids[0])
    finally:
        _cleanup_pids(pid_file)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process signals")
def test_stdio_proxies_to_already_running_lite_without_starting_or_stopping_it(
    tmp_path: Path,
) -> None:
    server_script = tmp_path / "stand_in_server.py"
    lite_script = tmp_path / "stand_in_lite.py"
    server_script.write_text(_STAND_IN_SERVER)
    lite_script.write_text(_STAND_IN_LITE)
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    pid_file = tmp_path / "unexpected_server.pids"
    delete_log = tmp_path / "deletes.log"

    # Simulate an already-running Lite holding the directory lock and lite.json.
    port = lite._free_port()
    existing_env = _base_env(tmp_path) | {"STAND_IN_DELETE_LOG": str(delete_log)}
    existing = subprocess.Popen(
        [sys.executable, str(server_script), str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=existing_env,
        start_new_session=True,
    )
    lock_fd = os.open(data_dir / lite.LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    lock_exclusive(lock_fd)
    try:
        # Wait for the pre-existing stand-in server to listen.
        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + _WAIT_S
        while lite._running(url) is None:
            assert existing.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        (data_dir / lite.RUNNING_FILE).write_text(
            json.dumps({"pid": os.getpid(), "server_pid": existing.pid, "port": port, "url": url})
        )

        env = _base_env(tmp_path) | {"STAND_IN_SERVER_PID_FILE": str(pid_file)}
        messages = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25"},
                }
            )
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}})
            + "\n"
        ).encode("utf-8")

        proc = subprocess.Popen(
            [
                sys.executable,
                str(lite_script),
                str(server_script),
                "--stdio",
                "--path",
                str(data_dir),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        stdout_bytes, stderr_bytes = proc.communicate(input=messages, timeout=_WAIT_S)
        assert proc.returncode == 0, stderr_bytes.decode(errors="replace")

        out_lines = [ln for ln in stdout_bytes.decode("utf-8").splitlines() if ln.strip()]
        assert len(out_lines) == 2
        init_resp, list_resp = [json.loads(ln) for ln in out_lines]
        assert init_resp["id"] == 10
        assert list_resp["result"]["server_pid"] == existing.pid
        assert list_resp["result"]["toolset"] == "coding"
        assert list_resp["result"]["schema_profile"] == "compact"
        # No second server was ever started, and the existing Lite is still alive.
        assert not pid_file.exists()
        assert existing.poll() is None
        assert delete_log.read_text().strip() == f"sid-{existing.pid}"
    finally:
        os.close(lock_fd)
        existing.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            existing.wait(timeout=5)
        if existing.poll() is None:
            existing.kill()
        _cleanup_pids(pid_file)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process signals")
def test_stdio_aborts_cleanly_when_stdin_closes_during_boot(tmp_path: Path) -> None:
    server_script = tmp_path / "stand_in_server.py"
    lite_script = tmp_path / "stand_in_lite.py"
    server_script.write_text(_STAND_IN_SERVER)
    lite_script.write_text(_STAND_IN_LITE)
    data_dir = tmp_path / "data"
    pid_file = tmp_path / "server.pids"
    env = _base_env(tmp_path) | {
        "STAND_IN_READY": "0",
        "STAND_IN_SERVER_PID_FILE": str(pid_file),
    }

    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                str(lite_script),
                str(server_script),
                "--stdio",
                "--path",
                str(data_dir),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        stdout_bytes, stderr_bytes = proc.communicate(input=b"", timeout=_WAIT_S)
        assert proc.returncode == 0, stderr_bytes.decode(errors="replace")
        assert stdout_bytes == b""
        assert not (data_dir / lite.RUNNING_FILE).exists()
        if pid_file.exists():
            for raw in pid_file.read_text().splitlines():
                if raw.strip().isdigit():
                    assert not _alive(int(raw.strip()))
    finally:
        _cleanup_pids(pid_file)


# ---------------------------------------------------------------------------
# 4. Container image, release workflow, and docs contracts
# ---------------------------------------------------------------------------


def test_lite_dockerfile_and_release_wiring() -> None:
    root_df = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    lite_df = (ROOT / "lite/Dockerfile").read_text(encoding="utf-8")

    # Every FROM image in lite/Dockerfile is pinned by digest, matching root Dockerfile.
    from_lines = [ln.strip() for ln in lite_df.splitlines() if ln.strip().startswith("FROM ")]
    assert from_lines
    for line in from_lines:
        if " AS " in line and line.split()[1] in ("py-builder", "local-models"):
            continue
        assert "@sha256:" in line, line
    root_py = re.search(r"FROM (python:3\.12-slim@sha256:[0-9a-f]+)", root_df)
    assert root_py is not None and root_py.group(1) in lite_df

    assert 'VOLUME ["/home/loom/.loom/lite"]' in lite_df
    assert "LOOM_CHDB_PATH=/home/loom/.loom/lite" in lite_df
    assert "COPY --from=local-models --chown=loom:loom /models /models" in lite_df
    assert lite_df.index("useradd") < lite_df.index(
        "COPY --from=local-models --chown=loom:loom /models /models"
    )
    assert "USER loom" in lite_df
    assert 'ENTRYPOINT ["clickhouse-loom-lite"]' in lite_df
    assert 'CMD ["--stdio"]' in lite_df
    assert "chdb-core" in lite_df

    release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    release_check = yaml.safe_load((ROOT / ".github/workflows/release-check.yml").read_text())
    assert "ghcr.io/clickhouse/loom-lite" in release["env"]["IMAGES"].split()
    assert (
        "ghcr.io/clickhouse/loom-lite"
        in release_check["jobs"]["signatures"]["steps"][2]["env"]["IMAGES"].split()
    )
    lite_entries = [
        e
        for e in release["jobs"]["docker"]["strategy"]["matrix"]["include"]
        if e.get("artifact") == "lite"
    ]
    assert len(lite_entries) == 1
    assert lite_entries[0]["image"] == "ghcr.io/clickhouse/loom-lite"
    assert lite_entries[0]["file"] == "lite/Dockerfile"

    mcp_docs = (ROOT / "docs/features/integrations/mcp-clients.md").read_text(encoding="utf-8")
    assert '"clickhouse-loom-lite", "--stdio"' in mcp_docs
    assert "ghcr.io/clickhouse/loom-lite" in mcp_docs
