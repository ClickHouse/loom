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
from collections.abc import Callable, Iterator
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
_CLOSE_TIMEOUT_S = 5.0  # not a setting: best-effort session close on stdio EOF
_CONNECT_TIMEOUT_S = 10.0  # not a setting: loopback connect bound for the stdio bridge
_WRITE_TIMEOUT_S = 30.0  # not a setting: loopback write bound for the stdio bridge
_POOL_TIMEOUT_S = 10.0  # not a setting: loopback pool bound for the stdio bridge

# Stateless (2026-07-28) methods whose `Mcp-Name` header repeats a body field.
_MODERN_NAMED_BY = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}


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
        "Accept": "application/json",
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
    root = base_url.rstrip("/")
    endpoint = f"{root}/mcp?{query}" if query else f"{root}/mcp"
    close_url = f"{root}/mcp"
    timeout = httpx.Timeout(
        connect=_CONNECT_TIMEOUT_S,
        read=_REQUEST_TIMEOUT_S,
        write=_WRITE_TIMEOUT_S,
        pool=_POOL_TIMEOUT_S,
    )
    session_id = ""
    protocol_version = ""

    with client_factory(timeout=timeout, follow_redirects=False) as client:
        try:
            while True:
                if tick is not None and (code := tick()) is not None:
                    return code
                got, raw = stdin_lines.next_line(_POLL_S)
                if not got:
                    continue
                if raw is None:
                    return 0
                stripped = raw.strip()
                if not stripped:
                    continue

                parsed = _try_parse_json(stripped)
                headers, modern = _request_headers(
                    parsed,
                    session_id=session_id,
                    protocol_version=protocol_version,
                    token=token,
                )

                try:
                    resp = client.post(endpoint, content=stripped, headers=headers)
                except httpx.HTTPError as exc:
                    print(
                        f"! loom lite --stdio: MCP request failed: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                    if isinstance(parsed, dict) and "id" in parsed:
                        _write_frame(
                            rpc_out,
                            _err(parsed.get("id"), SERVER_ERROR, f"Loom Lite unreachable: {exc}"),
                        )
                    if tick is not None and (code := tick()) is not None:
                        return code
                    continue

                if not modern and (sid := resp.headers.get("mcp-session-id")):
                    session_id = sid

                if resp.status_code == 202 or not resp.content.strip():
                    continue

                try:
                    body = json.loads(resp.content)
                except (ValueError, UnicodeDecodeError):
                    print(
                        f"! loom lite --stdio: unexpected non-JSON HTTP {resp.status_code} "
                        f"from {endpoint}",
                        file=sys.stderr,
                        flush=True,
                    )
                    if isinstance(parsed, dict) and "id" in parsed:
                        _write_frame(
                            rpc_out,
                            _err(
                                parsed.get("id"),
                                SERVER_ERROR,
                                f"Loom Lite returned HTTP {resp.status_code}",
                            ),
                        )
                    continue

                if (
                    not modern
                    and isinstance(parsed, dict)
                    and parsed.get("method") == "initialize"
                    and isinstance(body, dict)
                ):
                    result = body.get("result")
                    if isinstance(result, dict) and isinstance(result.get("protocolVersion"), str):
                        protocol_version = result["protocolVersion"]

                try:
                    _write_frame(rpc_out, body)
                except (BrokenPipeError, OSError):
                    return 0
        finally:
            if session_id:
                close_headers = {"Mcp-Session-Id": session_id}
                if token:
                    close_headers["Authorization"] = f"Bearer {token}"
                with contextlib.suppress(httpx.HTTPError, OSError):
                    client.delete(close_url, headers=close_headers, timeout=_CLOSE_TIMEOUT_S)
