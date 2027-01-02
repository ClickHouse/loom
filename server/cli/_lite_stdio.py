"""MCP stdio bridge for `loom lite --stdio` / `clickhouse-loom-lite --stdio`.

Speaks newline-delimited JSON-RPC 2.0 on standard input and output and forwards
each message over loopback HTTP to `<base_url>/mcp?toolset=coding&schema_profile=compact`.

Standard output is reserved exclusively for JSON-RPC frames: `reserve_stdout`
duplicates the original stdout file descriptor for framed replies and points file
descriptor 1 (along with `sys.stdout`) at stderr so neither Lite's own notices nor
child processes or C extensions can corrupt the MCP stream.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import queue
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

import httpx

from server.transport.mcp_config import (
    SERVER_ERROR,
    _err,
    requested_meta_version,
)

# Default MCP query parameters for Lite stdio connections: coding toolset with compact
# schemas, matching `loom install` for coding clients.
STDIO_MCP_QUERY = "toolset=coding&schema_profile=compact"

_POLL_S = 0.25  # not a setting: how often the stdio loop checks child health and stop signals
_REQUEST_TIMEOUT_S = 600.0  # not a setting: one stdio MCP request's wait on local Lite
_STREAM_READ_TIMEOUT_S = 630.0  # not a setting: slightly above LISTEN_MAX_S for SSE streams
_STREAM_DRAIN_S = 0.25  # not a setting: brief drain for finishing SSE streams on stdio EOF
_STREAM_CLOSE_JOIN_S = 0.05  # not a setting: short join after closing active SSE streams
_CLOSE_TIMEOUT_S = 5.0  # not a setting: best-effort session close on stdio EOF
_CONNECT_TIMEOUT_S = 10.0  # not a setting: loopback connect bound for the stdio bridge
_WRITE_TIMEOUT_S = 30.0  # not a setting: loopback write bound for the stdio bridge
_POOL_TIMEOUT_S = 10.0  # not a setting: loopback pool bound for the stdio bridge

# Stateless (2026-07-28) methods whose `Mcp-Name` header repeats a body field.
_MODERN_NAMED_BY = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}
_LISTEN_METHOD = "subscriptions/listen"
_MAX_LISTENERS = 8  # not a setting: cap on concurrent subscriptions/listen worker threads


@dataclass(frozen=True)
class StdioSession:
    """Active stdio transport streams shared across Lite boot and bridging."""

    stdin_lines: StdinLines
    rpc_out: Any


@contextlib.contextmanager
def reserve_stdout() -> Iterator[Any]:
    """Reserve stdout exclusively for JSON-RPC frames, routing all other stdout
    writes (including child processes and C extensions) to stderr."""
    try:
        out_fd = sys.stdout.fileno()
        err_fd = sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        # Captured or virtual streams (e.g. pytest capsys / StringIO).
        target = getattr(sys.stdout, "buffer", sys.stdout)
        with contextlib.redirect_stdout(sys.stderr):
            yield target
        return

    sys.stdout.flush()
    sys.stderr.flush()
    saved_out = os.dup(out_fd)
    rpc_fd = os.dup(saved_out)
    os.dup2(err_fd, out_fd)
    rpc_out = os.fdopen(rpc_fd, "wb", buffering=0)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            yield rpc_out
    finally:
        with contextlib.suppress(OSError, ValueError):
            sys.stdout.flush()
        with contextlib.suppress(OSError, ValueError):
            rpc_out.close()
        with contextlib.suppress(OSError):
            os.dup2(saved_out, out_fd)
        with contextlib.suppress(OSError):
            os.close(saved_out)


class StdinLines:
    """Background line reader over stdin.

    Reading on a daemon thread keeps early JSON-RPC frames buffered in memory while
    Lite finishes booting, and lets boot waits notice stdin EOF immediately without
    consuming or discarding frames that arrived before EOF.
    """

    def __init__(self, stream: Any | None = None) -> None:
        self._stream = stream if stream is not None else getattr(sys.stdin, "buffer", sys.stdin)
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self._eof = threading.Event()
        self._lock = threading.Lock()
        self._pending = 0
        self._thread = threading.Thread(target=self._read_loop, name="loom-lite-stdin", daemon=True)
        self._thread.start()

    def _read_loop(self) -> None:
        try:
            while True:
                line = self._stream.readline()
                if not line:
                    break
                raw = line if isinstance(line, bytes) else line.encode("utf-8")
                if raw.strip():
                    with self._lock:
                        self._pending += 1
                    self._queue.put(raw)
        except (OSError, ValueError):
            pass
        finally:
            self._eof.set()
            self._queue.put(None)

    def closed(self) -> bool:
        """Whether stdin reached EOF with no unread JSON-RPC messages remaining."""
        with self._lock:
            return self._eof.is_set() and self._pending == 0

    def next_line(self, timeout: float = _POLL_S) -> tuple[bool, bytes | None]:
        """Wait up to `timeout` seconds for the next line.

        Returns `(True, line)` for a line, `(True, None)` on EOF, or `(False, None)`
        when no input arrived before `timeout`.
        """
        try:
            item = self._queue.get(timeout=timeout)
        except queue.Empty:
            return False, None
        if item is not None:
            with self._lock:
                self._pending = max(0, self._pending - 1)
        return True, item


def _write_frame(rpc_out: Any, payload: Any) -> None:
    """Write one compact, newline-delimited JSON-RPC frame to `rpc_out`."""
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n"
    if hasattr(rpc_out, "mode") and "b" not in str(rpc_out.mode):
        rpc_out.write(encoded)
    elif isinstance(rpc_out, (bytes, bytearray)):
        raise TypeError("rpc_out must be a writable stream")
    else:
        try:
            rpc_out.write(encoded.encode("utf-8"))
        except TypeError:
            rpc_out.write(encoded)
    with contextlib.suppress(AttributeError, OSError):
        rpc_out.flush()


def _try_parse_json(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None


def _header_value(value: str) -> str:
    """Encode a header value as visible ASCII, using RFC-style base64 marker when needed."""
    if all(0x20 <= ord(ch) <= 0x7E for ch in value):
        return value
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    return f"=?base64?{encoded}?="


def _request_headers(
    parsed: Any,
    *,
    session_id: str,
    protocol_version: str,
    token: str,
) -> tuple[dict[str, str], bool]:
    """HTTP headers for one outgoing JSON-RPC message and whether it is stateless."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    modern_version = requested_meta_version(parsed) if isinstance(parsed, dict) else None
    if modern_version is not None:
        headers["MCP-Protocol-Version"] = modern_version
        method = parsed.get("method")
        if isinstance(method, str):
            headers["Mcp-Method"] = method
            field = _MODERN_NAMED_BY.get(method)
            params = parsed.get("params")
            named = params.get(field) if field and isinstance(params, dict) else None
            if isinstance(named, str):
                headers["Mcp-Name"] = _header_value(named)
        return headers, True

    if session_id:
        headers["Mcp-Session-Id"] = session_id
    is_init = isinstance(parsed, dict) and parsed.get("method") == "initialize"
    if protocol_version and not is_init:
        headers["MCP-Protocol-Version"] = protocol_version
    return headers, False


def _is_event_stream(resp: httpx.Response) -> bool:
    """Whether `resp` carries an SSE (`text/event-stream`) payload."""
    media_type = str(resp.headers.get("content-type", "")).split(";", 1)[0].strip().lower()
    return media_type == "text/event-stream"


def _is_listen_request(parsed: Any) -> bool:
    """Whether `parsed` is a JSON-RPC `subscriptions/listen` request."""
    return isinstance(parsed, dict) and parsed.get("method") == _LISTEN_METHOD and "id" in parsed


def _iter_sse_events(lines: Iterable[str]) -> Iterator[str]:
    """Yield each SSE event's `data` payload from `lines`, skipping comments and blanks."""
    data: list[str] = []
    for line in lines:
        if not line:
            if data:
                yield "\n".join(data)
                data.clear()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            value = line[5:]
            data.append(value[1:] if value.startswith(" ") else value)
    if data:
        yield "\n".join(data)


class _Bridge:
    """Stateful stdio-to-HTTP MCP bridge supporting concurrent SSE subscription streams."""

    def __init__(
        self,
        base_url: str,
        *,
        rpc_out: Any,
        token: str,
        query: str,
        client_factory: Callable[..., httpx.Client],
    ) -> None:
        root = base_url.rstrip("/")
        self.endpoint = f"{root}/mcp?{query}" if query else f"{root}/mcp"
        self.close_url = f"{root}/mcp"
        self.rpc_out = rpc_out
        self.token = token
        self.client_factory = client_factory
        self.timeout = httpx.Timeout(
            connect=_CONNECT_TIMEOUT_S,
            read=_REQUEST_TIMEOUT_S,
            write=_WRITE_TIMEOUT_S,
            pool=_POOL_TIMEOUT_S,
        )
        self.stream_timeout = httpx.Timeout(
            connect=_CONNECT_TIMEOUT_S,
            read=_STREAM_READ_TIMEOUT_S,
            write=_WRITE_TIMEOUT_S,
            pool=_POOL_TIMEOUT_S,
        )
        self.session_id = ""
        self.protocol_version = ""
        self._write_lock = threading.Lock()
        self._stream_lock = threading.Lock()
        self._active_streams: set[httpx.Response] = set()
        self._threads: list[threading.Thread] = []
        self.broken = threading.Event()
        self._closing = threading.Event()

    def write(self, payload: Any) -> bool:
        with self._write_lock:
            if self.broken.is_set():
                return False
            try:
                _write_frame(self.rpc_out, payload)
            except (BrokenPipeError, OSError):
                self.broken.set()
                return False
            return True

    def _emit_error(self, parsed: Any, message: str) -> bool:
        if isinstance(parsed, dict) and "id" in parsed:
            return self.write(_err(parsed.get("id"), SERVER_ERROR, message))
        return True

    def _forward_sse(self, resp: httpx.Response, parsed: Any) -> bool:
        for raw_event in _iter_sse_events(resp.iter_lines()):
            if self._closing.is_set():
                return True
            try:
                frame = json.loads(raw_event)
            except (ValueError, UnicodeDecodeError):
                print(
                    f"! loom lite --stdio: unexpected non-JSON SSE event from {self.endpoint}",
                    file=sys.stderr,
                    flush=True,
                )
                return self._emit_error(parsed, "Loom Lite returned malformed SSE event")
            if not self.write(frame):
                return False
        return True

    def _forward_json(self, resp: httpx.Response, parsed: Any, *, modern: bool) -> bool:
        if resp.status_code == 202 or not resp.content.strip():
            return True
        try:
            body = json.loads(resp.content)
        except (ValueError, UnicodeDecodeError):
            print(
                f"! loom lite --stdio: unexpected non-JSON HTTP {resp.status_code} "
                f"from {self.endpoint}",
                file=sys.stderr,
                flush=True,
            )
            return self._emit_error(parsed, f"Loom Lite returned HTTP {resp.status_code}")
        if (
            not modern
            and isinstance(parsed, dict)
            and parsed.get("method") == "initialize"
            and isinstance(body, dict)
        ):
            result = body.get("result")
            if isinstance(result, dict) and isinstance(result.get("protocolVersion"), str):
                self.protocol_version = result["protocolVersion"]
        return self.write(body)

    def _start_listen(
        self, stripped: bytes, parsed: Any, headers: dict[str, str], *, modern: bool
    ) -> bool:
        self._threads = [t for t in self._threads if t.is_alive()]
        if len(self._threads) >= _MAX_LISTENERS:
            return self._emit_error(
                parsed,
                f"Too many concurrent subscriptions (limit {_MAX_LISTENERS}); close one and retry",
            )
        thread = threading.Thread(
            target=self._run_listen,
            args=(stripped, parsed, headers, modern),
            name="loom-lite-stdio-listen",
            daemon=True,
        )
        try:
            thread.start()
        except RuntimeError as exc:
            print(
                f"! loom lite --stdio: cannot start subscription worker: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return self._emit_error(parsed, f"Cannot start subscription listener: {exc}")
        self._threads.append(thread)
        return True

    def _run_listen(
        self, stripped: bytes, parsed: Any, headers: dict[str, str], modern: bool
    ) -> None:
        try:
            with (
                self.client_factory(
                    timeout=self.stream_timeout, follow_redirects=False
                ) as stream_client,
                stream_client.stream(
                    "POST", self.endpoint, content=stripped, headers=headers
                ) as resp,
            ):
                with self._stream_lock:
                    if self._closing.is_set():
                        return
                    self._active_streams.add(resp)
                try:
                    if _is_event_stream(resp):
                        self._forward_sse(resp, parsed)
                    else:
                        resp.read()
                        self._forward_json(resp, parsed, modern=modern)
                finally:
                    with self._stream_lock:
                        self._active_streams.discard(resp)
        except (httpx.HTTPError, OSError, ValueError) as exc:
            if self._closing.is_set() or self.broken.is_set():
                return
            print(
                f"! loom lite --stdio: MCP subscription failed: {exc}",
                file=sys.stderr,
                flush=True,
            )
            self._emit_error(parsed, f"Loom Lite unreachable: {exc}")

    def handle_message(self, client: httpx.Client, stripped: bytes) -> tuple[bool, bool]:
        """Forward one JSON-RPC line. Returns `(keep_going, transport_failed)`."""
        parsed = _try_parse_json(stripped)
        headers, modern = _request_headers(
            parsed,
            session_id=self.session_id,
            protocol_version=self.protocol_version,
            token=self.token,
        )
        if _is_listen_request(parsed):
            return self._start_listen(stripped, parsed, headers, modern=modern), False
        try:
            with client.stream("POST", self.endpoint, content=stripped, headers=headers) as resp:
                if not modern and (sid := resp.headers.get("mcp-session-id")):
                    self.session_id = sid
                if _is_event_stream(resp):
                    return self._forward_sse(resp, parsed), False
                resp.read()
                return self._forward_json(resp, parsed, modern=modern), False
        except httpx.HTTPError as exc:
            print(
                f"! loom lite --stdio: MCP request failed: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return self._emit_error(parsed, f"Loom Lite unreachable: {exc}"), True

    def shutdown_streams(self, *, drain: bool) -> None:
        if drain:
            deadline = time.monotonic() + _STREAM_DRAIN_S
            for thread in list(self._threads):
                if (remaining := deadline - time.monotonic()) > 0:
                    thread.join(timeout=remaining)
        self._closing.set()
        with self._stream_lock:
            active = list(self._active_streams)
        for resp in active:
            with contextlib.suppress(Exception):
                resp.close()
        for thread in list(self._threads):
            thread.join(timeout=_STREAM_CLOSE_JOIN_S)

    def close_http_session(self, client: httpx.Client) -> None:
        if not self.session_id:
            return
        close_headers = {"Mcp-Session-Id": self.session_id}
        if self.token:
            close_headers["Authorization"] = f"Bearer {self.token}"
        with contextlib.suppress(httpx.HTTPError, OSError):
            client.delete(self.close_url, headers=close_headers, timeout=_CLOSE_TIMEOUT_S)


def bridge_stdio(
    base_url: str,
    *,
    stdin_lines: StdinLines,
    rpc_out: Any,
    tick: Callable[[], int | None] | None = None,
    token: str = "",
    query: str = STDIO_MCP_QUERY,
    client_factory: Callable[..., httpx.Client] = httpx.Client,
) -> int:
    """Forward newline-delimited MCP JSON-RPC between `stdin_lines`/`rpc_out` and `base_url`.

    Stops cleanly (exit 0) when `stdin_lines` reaches EOF. If `tick` is supplied, it is
    called periodically while idle and may raise `KeyboardInterrupt` (stop signal) or
    return an integer exit code (owned server exited).
    """
    bridge = _Bridge(
        base_url, rpc_out=rpc_out, token=token, query=query, client_factory=client_factory
    )
    drain = False
    with client_factory(timeout=bridge.timeout, follow_redirects=False) as client:
        try:
            while True:
                if bridge.broken.is_set():
                    return 0
                if tick is not None and (code := tick()) is not None:
                    return code
                got, raw = stdin_lines.next_line(_POLL_S)
                if not got:
                    continue
                if raw is None:
                    drain = True
                    return 0
                if not (stripped := raw.strip()):
                    continue
                keep_going, failed = bridge.handle_message(client, stripped)
                if not keep_going:
                    return 0
                if failed and tick is not None and (code := tick()) is not None:
                    return code
        finally:
            bridge.shutdown_streams(drain=drain)
            bridge.close_http_session(client)
