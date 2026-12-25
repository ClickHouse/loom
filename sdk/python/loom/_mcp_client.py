"""A minimal MCP client of one Loom server: the handshake, the listing and tool calls.

`McpSession` speaks JSON-RPC over the Agent's `Transport` to `POST /mcp`, so a call
carries the Agent's credential, its 401 refresh and its 429 pacing, and nothing else of
the HTTP surface. It reads JSON replies only. The session keeps no state but its
`Mcp-Session-Id`."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from loom._logging import logger
from loom._not_applied import not_applied_error
from loom._version import __version__
from loom.errors import LoomError, NotFound, from_response
from loom.ops import MCP_AGENT_ALIASES, MCP_AGENT_MAX_CHARS
from loom.transport import Transport, check_header_value

#: The MCP protocol version this client speaks.
PROTOCOL_VERSION: Final = "2025-11-25"
#: The most `tools/list` pages one listing may take.
MAX_LIST_PAGES: Final = 20
#: The route MCP is served on.
MCP_PATH: Final = "/mcp"
_SESSION_HEADER: Final = "Mcp-Session-Id"
# What the server folds an MCP client name to for its agent id.
_NOT_SLUG: Final = re.compile(r"[^a-z0-9]+")


def mcp_agent(name: str) -> str:
    """The agent id the server makes of the MCP client name `name`: lower-cased, each run
    of characters other than ASCII letters and digits made one hyphen, trimmed of hyphens
    and cut to `MCP_AGENT_MAX_CHARS` characters ('' when nothing is left, which the server
    replaces with its default), then taken as the id `MCP_AGENT_ALIASES` gives it, if any."""
    slug = _NOT_SLUG.sub("-", name.lower()).strip("-")[:MCP_AGENT_MAX_CHARS]
    return MCP_AGENT_ALIASES.get(slug, slug)


@dataclass(frozen=True, slots=True)
class McpReply:
    """A JSON-RPC answer's `result`, and the request id the server echoed."""

    result: dict[str, Any]
    request_id: str


class McpSession:
    """One MCP connection on `/mcp?toolset=<toolset>[&reply_chars=<n>]`.

    The handshake runs once, on first use: `initialize`, whose `_meta.loom` must echo the
    toolset this session asked for and, when it sent one, the connection's reply ceiling,
    then `notifications/initialized`. `instructions` holds the instructions `initialize`
    answered with ('' for none). `agent` is the `clientInfo.name` of `initialize`,
    which the server takes as the connection's agent: the one its writes and ledger rows
    name. `client` is sent as `X-Loom-Client` on every request, beside
    `x-loom-caller-type: sdk`; one a header cannot carry raises here."""

    def __init__(
        self,
        transport: Transport,
        *,
        toolset: str,
        reply_chars: int | None,
        client: str,
        agent: str,
    ) -> None:
        check_header_value(MCP_PATH, client, "client")
        self._transport = transport
        self._client_info = {"name": agent, "version": __version__}
        self._toolset = toolset
        self._params: dict[str, Any] = {"toolset": toolset}
        if reply_chars is not None:
            self._params["reply_chars"] = reply_chars
        self._headers = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
            "X-Loom-Client": client,
            "x-loom-caller-type": "sdk",
        }
        self._session_id: str | None = None
        self.instructions = ""
        self._open = False
        self._lock = asyncio.Lock()
        self._next_id = 0

    async def tools(self) -> list[dict[str, Any]]:
        """The listing, every page of it, each tool as the server sent it. Raises
        `LoomError` for a listing that does not end within `MAX_LIST_PAGES` pages, one that
        lists no tool and a tool without its name, description or input schema."""
        await self._handshake()
        listed: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_LIST_PAGES):
            page = (await self._rpc("tools/list", {"cursor": cursor} if cursor else {})).result
            listed.extend(page.get("tools") or ())
            cursor = page.get("nextCursor")
            if not cursor:
                break
        else:
            raise LoomError(f"tools/list did not end within {MAX_LIST_PAGES} pages")
        if not listed:
            raise LoomError(f"toolset {self._toolset} lists no tools on this server")
        for tool in listed:
            if not (
                isinstance(tool, dict)
                and isinstance(tool.get("name"), str)
                and isinstance(tool.get("description"), str)
                and isinstance(tool.get("inputSchema"), dict)
            ):
                raise LoomError(
                    "tools/list answered a tool without its name, description or schema"
                )
        return listed

    async def call(
        self,
        name: str,
        arguments: dict[str, Any],
        headers: Mapping[str, str],
        *,
        timeout_of: str | None = None,
    ) -> McpReply:
        """`tools/call` once, its read bounded by the declared timeout of the op
        `timeout_of` names (`/v1/<op>`), as an HTTP call of that op is. A 404 is the MCP
        transport's answer for a session the server no longer knows, which a Loom server,
        taking any session id, never sends: the session is opened again and the call sent
        once more, as the transport asks of a client. Nothing else is resent, since a write
        routed by `loom_op` is not idempotent."""
        await self._handshake()
        params = {"name": name, "arguments": arguments}
        expired = self._session_id
        try:
            return await self._rpc("tools/call", params, headers, timeout_of=timeout_of)
        except NotFound:
            await self._handshake(expired=expired)
            return await self._rpc("tools/call", params, headers, timeout_of=timeout_of)

    async def close(self) -> None:
        """End the session on the server (`DELETE /mcp`) and forget it. A failure is logged,
        not raised: the server ends an idle session itself, and a close in a block's exit
        must not replace the error the block raised."""
        async with self._lock:
            session, self._session_id, self._open = self._session_id, None, False
        if not session:
            return
        try:
            await self._transport.request(
                "DELETE", MCP_PATH, params=self._params, headers=self._sent({}, session)
            )
        except Exception as e:  # noqa: BLE001 — ending a session never fails the caller
            logger.warning(
                "loom: ending the MCP session failed; the server ends it once idle: %s", e
            )

    async def _handshake(self, *, expired: str | None = None) -> None:
        """Open the session unless it is open; with `expired`, open it again when the
        session the server refused is still the current one."""
        async with self._lock:
            if self._open and (expired is None or self._session_id != expired):
                return
            self._session_id, self._open = None, False
            body = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": self._client_info,
            }
            reply = await self._rpc("initialize", body)
            version = reply.result.get("protocolVersion")
            if version != PROTOCOL_VERSION:
                raise LoomError(f"server speaks MCP {version}; this SDK speaks {PROTOCOL_VERSION}")
            echo = (reply.result.get("_meta") or {}).get("loom") or {}
            if echo.get("toolset") != self._toolset:
                raise not_applied_error("MCP initialize", ["toolset"], stored=False)
            if "reply_chars" in self._params and not _is_int(echo.get("reply_chars")):
                raise not_applied_error("MCP initialize", ["reply_chars"], stored=False)
            instructions = reply.result.get("instructions")
            self.instructions = instructions if isinstance(instructions, str) else ""
            await self._notify("notifications/initialized")
            self._open = True

    async def _rpc(
        self,
        method: str,
        params: dict[str, Any],
        headers: Mapping[str, str] | None = None,
        *,
        timeout_of: str | None = None,
    ) -> McpReply:
        self._next_id += 1
        rpc = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
        resp = await self._transport.request(
            "POST",
            MCP_PATH,
            json=rpc,
            params=self._params,
            headers=self._sent(headers or {}),
            timeout_of=timeout_of,
        )
        request_id = resp.headers.get("X-Request-Id", "")
        if "json" not in resp.headers.get("content-type", "").lower():
            raise LoomError("the server answered MCP as a stream; this SDK reads JSON replies")
        if method == "initialize" and (session := resp.headers.get(_SESSION_HEADER)):
            self._session_id = session
        try:
            answer = resp.json()
        except ValueError as e:
            raise LoomError(f"{method}: the server's MCP answer is not JSON") from e
        error = answer.get("error") if isinstance(answer, dict) else None
        if isinstance(error, dict):
            raise _rpc_error(error, request_id)
        result = answer.get("result") if isinstance(answer, dict) else None
        if not isinstance(result, dict):
            raise LoomError(f"{method}: the server's MCP answer holds no result")
        return McpReply(result, request_id)

    async def _notify(self, method: str) -> None:
        """A notification, which the server answers 202 with no body."""
        await self._transport.request(
            "POST",
            MCP_PATH,
            json={"jsonrpc": "2.0", "method": method},
            params=self._params,
            headers=self._sent({}),
        )

    def _sent(self, headers: Mapping[str, str], session: str | None = None) -> dict[str, str]:
        """The headers of one request: the call's own, then the session's."""
        sent = {**headers, **self._headers}
        if session := session or self._session_id:
            sent[_SESSION_HEADER] = session
        return sent


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def refusal_error(detail: Mapping[str, Any], request_id: str) -> LoomError:
    """The typed error of a coded MCP answer `detail`: the class its code names, else its
    status, carrying the wait the server put in `retry_after_s`, since MCP has no
    Retry-After header."""
    status, wait = detail.get("status"), detail.get("retry_after_s")
    if isinstance(wait, bool) or not isinstance(wait, int | float):
        wait = None
    return from_response(
        {"detail": dict(detail)},
        status if _is_int(status) else None,
        request_id=request_id,
        retry_after_s=wait,
    )


def _rpc_error(error: Mapping[str, Any], request_id: str) -> LoomError:
    """The error for a JSON-RPC `error`: the typed Loom error when its `data` names a
    Loom code (a 5xx or 401 the server raised), else `LoomError`. Either keeps the RPC
    code as `detail["rpc_code"]` and the message."""
    code, message = error.get("code"), str(error.get("message") or "")
    data = error.get("data")
    detail = {**data} if isinstance(data, dict) else {}
    detail.setdefault("message", message)
    detail["rpc_code"] = code
    if detail.get("code"):
        return refusal_error(detail, request_id)
    err = LoomError(f"MCP error {code}: {message}")
    err.detail = detail
    err.request_id = request_id
    return err
