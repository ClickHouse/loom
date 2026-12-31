"""A server's MCP toolset as the model's tools.

`agent.tools(toolset="context")` lists the tools the server's MCP listing carries on
that toolset, as the listing gives them, and runs each call over MCP, so a model sees
the same names, descriptions, schemas and result text as an MCP client of the same
connection::

    async with bot.tools(toolset="context", user_id="u1") as tools:
        defs = tools.definitions("anthropic")
        # ... the model returns a tool call {name, arguments} ...
        result = await tools.execute(call.name, call.arguments)

The server cuts a long result to the connection's reply budget and says how to read
the rest. Only an explicit `compact_paths` callback can shorten the model text.
A field the server answered without raises
`NotAppliedError` whatever `raise_errors` says.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any, Final

from loom._canonical_json import canonical_json
from loom._logging import logger
from loom._mcp_client import MCP_PATH, McpSession, mcp_agent, refusal_error
from loom._not_applied import AUDIENCE, check_applied
from loom._toolsets import canonical_toolset
from loom.audience import scoped_audience
from loom.errors import LoomError
from loom.ops import (
    APPLIED_FIELDS,
    LOOM_OP_HELP,
    MCP_TOOL_OPS,
    NO_DEFAULT_NAMESPACE_OPS,
    OPS,
    REPLY_CHARS_MAX,
    TOOLSET_MAX_CHARS,
)
from loom.run import current_run_id, run_header, stamp_write
from loom.tools import ToolFormat, ToolSource, _parse_args, _shaped
from loom.transport import check_header_value

if TYPE_CHECKING:
    from loom.agent import Agent

__all__ = ["ToolSource", "ToolsetTools"]

# The tool that runs an op it names.
_LOOM_OP = "loom_op"
#: The `X-Loom-Client` a toolset's calls send unless the caller names one.
DEFAULT_CLIENT: Final = "loom-sdk"


def _path_lines(answer: dict[str, Any], text: str) -> str | None:
    """Only the complete, low-risk shortlist can leave its receipt with the host."""
    if answer.keys() - {
        "results",
        "retrieval_risk",
        "retrieval_confidence",
        "as_of",
        "trace_run_id",
        "note",
    }:
        return None
    confidence, revision = answer.get("retrieval_confidence"), answer.get("as_of")
    trace, rows = answer.get("trace_run_id"), answer.get("results")
    if (
        answer.get("retrieval_risk") != "low"
        or isinstance(confidence, bool)
        or not isinstance(confidence, (float, int))
        or not 0 <= confidence <= 1
        or not isinstance(revision, dict)
        or revision.keys() != {"commit"}
        or not isinstance(revision["commit"], str)
        or not re.fullmatch("[0-9a-f]{7,64}", revision["commit"])
        or not isinstance(trace, str)
        or not re.fullmatch("[0-9a-f]{32}", trace)
        or ("note" in answer and answer["note"] != "More hits with bodies=auto.")
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= 5
    ):
        return None
    lines: list[str] = []
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"path"}:
            return None
        path = row["path"]
        if (
            not isinstance(path, str)
            or not re.fullmatch(r"[A-Za-z0-9_@.$+/-]{1,1024}", path)
            or path.startswith("-")
            or any(part in ("", ".", "..") for part in path.split("/"))
            or path in lines
        ):
            return None
        lines.append(path)
    # No allowed key or value contains a colon. An extra member separator
    # catches duplicate keys that a JSON decoder would silently collapse.
    expected = canonical_json(answer)
    if text.count(":") != expected.count(":"):
        return None
    try:
        if canonical_json(json.loads(text)) != expected:
            return None
    except (ValueError, RecursionError):
        return None
    if "note" in answer:
        lines.append(answer["note"])
    return "\n".join(lines)


class ToolsetTools:
    """The tools a server lists on one MCP toolset, bound to one Agent and scope.

    `load()` (or `async with`) opens the connection and reads the listing once. The
    connection runs as the Agent: its name is the MCP client name, which the server takes as
    the connection's agent, and its namespace goes into each call of an op this SDK knows
    that names none, but a search, code or tracker call's. `user_id` and `session_id` go
    into each call's arguments the model left them out of. `run_id`, else an enclosing
    `run_scope`'s run, goes into a write's arguments that name no run, as over HTTP, and is
    sent as `X-Loom-Run-Id`, the run each call claims: the server files a call that names no
    run, or names that one, under it when it is an active run of the caller in the token's
    default namespace, and under the MCP session's own run otherwise. An Agent whose
    namespace is not the token's default begins its runs in its own, so its calls are filed
    under the session's run. The Agent's audience, that of the innermost `with_audience`
    block around a call else the one it was built with, goes into the `audience` argument of
    each call of an op that answers content, as MCP takes it; a call that names another
    audience raises `LoomError`, and a content answer that does not echo it raises
    `NotAppliedError`. With an audience, a call that runs no op this SDK knows, such as
    `loom_activate` or a newer op by its own tool or through `loom_op`, and `instructions`
    raise `LoomError`: nothing shows that what they answer is kept to the audience. A
    `loom_op` help call still goes. `reply_chars` is the connection's reply budget in
    characters, from 1 to `REPLY_CHARS_MAX`. With `raise_errors`, a refusal raises its typed
    error instead of returning its text. `client` is sent as `X-Loom-Client`."""

    def __init__(
        self,
        agent: Agent,
        *,
        toolset: str,
        user_id: str | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        raise_errors: bool = False,
        reply_chars: int | None = None,
        client: str = DEFAULT_CLIENT,
    ) -> None:
        if not isinstance(toolset, str) or not 0 < len(toolset) <= TOOLSET_MAX_CHARS:
            raise LoomError(
                f"toolset must name an MCP listing in 1 to {TOOLSET_MAX_CHARS} characters, "
                "such as context or core+context"
            )
        if reply_chars is not None and (
            isinstance(reply_chars, bool)
            or not isinstance(reply_chars, int)
            or not 1 <= reply_chars <= REPLY_CHARS_MAX
        ):
            raise LoomError(f"reply_chars must be a whole number from 1 to {REPLY_CHARS_MAX:,}")
        self.agent = agent
        self.toolset = canonical_toolset(toolset)
        if not self.toolset:
            raise LoomError("toolset must name an MCP listing, such as context or core+context")
        self.scope: dict[str, str | None] = {
            "user_id": user_id,
            "session_id": session_id,
            "run_id": run_id,
        }
        self.raise_errors = raise_errors
        if (served_as := mcp_agent(agent.agent)) != agent.agent:
            logger.warning(
                "loom: agent name %r is not an MCP agent id; a toolset's calls write and are "
                "ledgered as %r while this Agent's HTTP calls use %r — name the Agent in "
                "lower-case letters, digits and hyphens, and not as a client name the server "
                "aliases, to keep one agent id",
                agent.agent,
                served_as or "the server's default MCP agent",
                agent.agent,
            )
        self._session = McpSession(
            agent.transport,
            toolset=self.toolset,
            reply_chars=reply_chars,
            client=client,
            agent=agent.agent,
        )
        self._listing: list[dict[str, Any]] | None = None
        self._names: frozenset[str] = frozenset()
        self._loading = asyncio.Lock()

    async def load(self) -> ToolsetTools:
        """Open the connection and read the listing, once; later calls return at once. A
        load that fails or is cancelled ends the session it opened: `async with` runs no
        `close()` after an entry that raised."""
        async with self._loading:
            if self._listing is None:
                try:
                    listing = await self._session.tools()
                except BaseException:  # a cancelled load too
                    await self._session.close()
                    raise
                self._listing = listing
                self._names = frozenset(t["name"] for t in listing)
        return self

    def definitions(self, fmt: ToolFormat = "generic") -> list[dict[str, Any]]:
        """The listed tools in a provider's shape, names, descriptions and schemas as the
        server sent them."""
        return _shaped(
            [
                {"name": t["name"], "description": t["description"], "parameters": t["inputSchema"]}
                for t in self._loaded("definitions()")
            ],
            fmt,
        )

    def has(self, name: str) -> bool:
        self._loaded("has()")
        return name in self._names

    @property
    def instructions(self) -> str:
        """The instructions the server's `initialize` answered with ('' for none): how to
        use the toolset's tools and, for a caller with a token, the caller's authored
        profile, which the server records as read. An MCP client's host gives them to its
        model; put them in the model's system prompt. An Agent with an audience gets
        `LoomError`: the profile is the caller's own, which no audience narrows."""
        self._loaded("instructions")
        if audience := self._audience():
            raise LoomError(
                "instructions hold the caller's own profile, which no audience narrows, and "
                f"this Agent's calls are read for {audience!r}"
            )
        return self._session.instructions

    def listing_sha256(self) -> str:
        """The SHA-256 of the listing as a model reads it: each tool's name, description
        and input schema, in listing order, as `canonical_json`. The server's hash of the
        same listing is equal."""
        listing = self._loaded("listing_sha256()")
        rows = [[t["name"], t["description"], t["inputSchema"]] for t in listing]
        return hashlib.sha256(canonical_json(rows).encode("utf-8")).hexdigest()

    async def execute(
        self,
        name: str,
        args: str | Mapping[str, Any] | None,
        *,
        prompt_id: str | None = None,
        tool_call_id: str | None = None,
        compact_paths: Callable[[str], Awaitable[None] | None] | None = None,
    ) -> str:
        """Run one tool call over MCP; the result is the text an MCP client of the same
        connection reads. `prompt_id` and `tool_call_id` name the model turn and the tool
        call on the call's ledger row. The call waits for its answer as long as an HTTP
        call of its op does.

        For a low-risk `code.search` with `bodies="paths"`, `compact_paths` accepts
        the full text for the application before this returns file names and any
        shortlist note to the model. Other replies keep their full text. A callback
        failure propagates without repeating the search."""
        # Sent as headers: a value one cannot carry is refused by its argument's name.
        if prompt_id:
            check_header_value(MCP_PATH, prompt_id, "prompt_id")
        if tool_call_id:
            check_header_value(MCP_PATH, tool_call_id, "tool_call_id")
        await self.load()
        a = _parse_args(args)
        if not self.has(name):
            raise LoomError(f"{name} is not listed on toolset {self.toolset}")
        op, inner = self._addressed(name, a)
        op_path = f"/v1/{op}" if op else MCP_PATH
        # The bound or the scope's run goes into a write first, as over HTTP, so the
        # automatic run's hook leaves the write's run as it is: the write and its header
        # name the same run.
        stamp_write(op_path, inner, self.scope["run_id"] or current_run_id())
        headers = await self.agent.transport.call_headers(op_path, inner)
        headers.update(run_header(self.scope["run_id"]))
        if prompt_id:
            headers["x-loom-prompt-id"] = prompt_id
        if tool_call_id:
            headers["x-loom-tool-call-id"] = tool_call_id
        reply = await self._session.call(name, a, headers, timeout_of=op_path)
        result = reply.result
        text = "\n".join(c["text"] for c in result.get("content") or () if c.get("type") == "text")
        structured = result.get("structuredContent")
        answer = structured if isinstance(structured, dict) else {}
        if result.get("isError"):
            if self.raise_errors:
                raise refusal_error({**answer, "message": text}, reply.request_id)
            return text
        check_applied(op, inner, answer, headers=headers, request_id=reply.request_id, status=200)
        if (
            compact_paths is not None
            and op == "code.search"
            and inner.get("bodies") == "paths"
            and not inner.get("explain")
            and result.get("isError", False) is False
            and result.keys() <= {"content", "structuredContent", "isError"}
            and result.get("content") == [{"type": "text", "text": text}]
        ):
            lines = _path_lines(answer, text)
            if lines is not None:
                pending = compact_paths(text)
                if inspect.isawaitable(pending):
                    await pending
                return lines
        return text

    async def close(self) -> None:
        """End the MCP session on the server. A failure to end it is logged, not raised."""
        await self._session.close()

    async def __aenter__(self) -> ToolsetTools:
        return await self.load()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    def _loaded(self, member: str) -> list[dict[str, Any]]:
        if self._listing is None:
            raise LoomError(f"call `await tools.load()` before {member}")
        return self._listing

    def _audience(self) -> str:
        """The audience this call is read for: the innermost `Agent.with_audience` block
        around it, else the Agent's own ('' for none)."""
        transport = self.agent.transport
        return scoped_audience(transport) or transport.audience

    def _addressed(self, name: str, a: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """The op a call of `name` runs ('' for none) and the arguments that op reads, with
        the scope's `user_id` and `session_id` and, for an op this SDK knows but a search,
        code or tracker op, the Agent's namespace added where the call left them out, and
        the Agent's audience for an op that answers content. A `loom_op` call names its op
        and carries its arguments under `arguments`. With an audience, a call that runs no
        op this SDK knows raises `LoomError`."""
        if name != _LOOM_OP:
            op, inner = MCP_TOOL_OPS.get(name, ""), a
        else:
            named = str(a.get("op") or "").strip()
            if named.lower() in LOOM_OP_HELP:  # a help call reads only `op` and `query`
                return "", {}
            # As the server reads it: `memory_get` names `memory.get` too.
            op = next((n for n in (named, named.replace("_", ".", 1)) if n in OPS), named)
            # As the server reads it: an empty value ("", [], 0, false) is no arguments.
            given = a.get("arguments") or {}
            if not isinstance(given, Mapping):  # refused by the server, which says why
                return op, {}
            # A copy: the caller's arguments are left as they were.
            inner = a["arguments"] = dict(given)
        for key in ("user_id", "session_id"):
            if self.scope[key] is not None:
                inner.setdefault(key, self.scope[key])
        # An op newer than this SDK gets none: the server may fill none into it.
        if op in OPS and op not in NO_DEFAULT_NAMESPACE_OPS and self.agent.namespace:
            inner.setdefault("namespace", self.agent.namespace)
        audience = self._audience()
        if audience and op not in OPS:
            # `loom_activate` answers the primer, which holds the caller's own profile (the
            # server refuses it to a token bound to an audience), and an op newer than this
            # SDK, by its own tool or through `loom_op`, has no applied check to show its
            # answer kept to one.
            runs = f"{name} names {op!r}," if op else f"{name} runs"
            raise LoomError(
                f"{runs} no op this SDK can keep to an audience, and this Agent's calls are "
                f"read for {audience!r}"
            )
        if audience and AUDIENCE in APPLIED_FIELDS.get(op, ()):
            # As HTTP refuses a field that names another audience than the header.
            asked = str(inner.get(AUDIENCE) or "").strip()
            if asked and asked.lower() != audience.lower():
                raise LoomError(
                    f"{name} names audience {asked!r}, but this Agent's calls are read for "
                    f"{audience!r}: send the call without an audience"
                )
            inner[AUDIENCE] = audience
        return op, inner
