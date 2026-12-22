"""Answer-owned calls through the existing authenticated MCP transport."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Coroutine
from collections.abc import Set as AbstractSet
from dataclasses import KW_ONLY, dataclass
from typing import Any, Final

import httpx

from server.assistant.domain import context
from server.assistant.domain.searched import page_handle, search_filters
from server.clients._http import new_client
from server.core import request_work, shielded
from server.core.errors import AssistantUpstreamError
from server.core.read_envelope import RESUME_ARGS
from server.llm import endpoint_posture
from server.observability.cost_accumulator import CostWatch, watch_costs
from server.operations.toolsets import (
    ASSISTANT_DROPPED_ARGS,
    ASSISTANT_FORCED_ARGS,
    ASSISTANT_OP_INPUTS,
    assistant_ops,
    cap_assistant_lists,
    capped_list_properties,
    namespace_from_connection,
)
from server.settings import settings

_app: Any = None

# What a call of an op without an `ASSISTANT_OP_INPUTS` row may name, from the model or
# the host's plan. A name in it that the MCP listing hides (`MCP_HIDDEN`) is accepted and
# not offered to the model (`Tools.descriptors`).
_INPUTS = frozenset(
    {
        "query",
        "question",
        "memory_key",
        "name",
        "symbol_id",
        "path",
        "section",
        "anchor",
        "source_uri",
        "sql",
        "top_k",
        "limit",
        "agent",
        "user_id",
        "session_id",
        "include_body",
        "include_history",
        "include_examples",
        "lead",
        "kinds",
    }
)
# What a cut result's `cut.next` names so the model can read on: accepted as it is sent on
# an op whose input declares it, and never offered to the model. `reply_chars` is always
# the host's bound (`Tools.call`); `page` reads the hits a cut search reply left out,
# `cursor` the rows after those a cut `knowledge.list` reply kept, and the `reply_*`
# position the rest of any other cut reply.
_CONTINUED = frozenset({"reply_chars", *RESUME_ARGS, "page", "cursor"})
# The inputs of a search that read on past the hits a call already served.
_PAGES = ("cursor", "reply_offset", "reply_item_offset")
# What a code read's call carries that the host or the connection set, so the `cut.next`
# of its cut reply repeats it: the code plane's namespace and the memory home its lessons
# read, which the connection fills, and the token budget the host sets (`Tools.call`).
_CODE_SET = frozenset({"namespace", "lesson_namespaces", "token_budget"})
# The reply budget a call is sent with is the result bound less this many characters: the
# most the MCP transport adds after fitting: ignored_args, request_id, a degraded note.
RESULT_HEADROOM_CHARS: Final = 512


def set_app(app: Any) -> None:
    global _app
    _app = app


@dataclass
class Receipt:
    op: str
    arguments: dict[str, Any]
    result: dict[str, Any]
    origin: str
    duration_ms: int
    cost_usd: float = 0.0
    _: KW_ONLY
    # The (org, namespace) pairs whose stored text `result` may hold beyond the answer's
    # namespace, and the kinds of record whose namespace the call named, noted inside the
    # call (`endpoint_posture.watch_quotes`).
    quoted: frozenset[tuple[str, str]] = frozenset()
    quoted_records: frozenset[endpoint_posture.RecordKind] = frozenset()

    @property
    def refused(self) -> bool:
        """Whether the result is a refusal the model acts on (`_answered_refusal`): the
        call read nothing."""
        return "tool_error" in self.result


class Tools:
    def __init__(self, org: str, namespace: str, token: str, run_id: str) -> None:
        self.org, self.namespace, self.token, self.run_id = org, namespace, token, run_id
        # Without a ClickHouse user per statement there is no analyst user to run SQL
        # as, so the model is not handed a tool that always refuses.
        sql = settings.ch_users_per_statement()
        ops = assistant_ops()
        self.operations = {op.mcp_tool_name: op for op in ops if sql or op.name != "insights.query"}
        self._tool_names = {op.name: op.mcp_tool_name for op in ops}
        self.receipts: list[Receipt] = []
        # Each completed request's signature, mapped to the signature of the search it
        # reads a page of (its own for any other request).
        self.seen: dict[str, str] = {}
        # Each page handle a reply's `cut.next` named, mapped to the signature of the
        # search it continues: a page call carries no filters to sign that search by.
        self.pages: dict[str, str] = {}
        # The signature of each call a reply's `cut.next` named.
        self.handed: set[str] = set()

    def name_of(self, op: str) -> str:
        """The tool name an assistant op is called by, as the MCP listing names it."""
        return self._tool_names[op]

    def descriptors(self, names: AbstractSet[str]) -> list[dict[str, Any]]:
        """The offered tools among `names`, in registry order, so the same names give the
        same descriptors, byte for byte."""
        tools: list[dict[str, Any]] = []
        for name, op in self.operations.items():
            if op.name not in names:
                continue
            schema = op.input_model.model_json_schema()
            listed = ASSISTANT_OP_INPUTS.get(op.name)
            inputs = _INPUTS if listed is None else listed
            hidden = {
                "org",
                "namespace",
                "consumer",
                *ASSISTANT_DROPPED_ARGS,
                *ASSISTANT_FORCED_ARGS.get(op.name, {}),
            }
            # Present the task's useful inputs, without provider overrides, secondary
            # synthesis knobs or a shared input the MCP listing hides (`MCP_HIDDEN`), which
            # a call may still name; an op's own row is offered whole, without the
            # listing's mark. Validation still uses the registry model.
            schema["properties"] = capped_list_properties(
                op.name,
                {
                    k: {f: x for f, x in v.items() if f != "x-mcp-hidden"}
                    for k, v in schema.get("properties", {}).items()
                    if k not in hidden
                    and k in inputs
                    and (listed is not None or not v.get("x-mcp-hidden"))
                },
            )
            schema["required"] = [
                k for k in schema.get("required", []) if k in schema["properties"]
            ]
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": context.DESCRIPTIONS[op.name],
                        "parameters": schema,
                    },
                }
            )
        return tools

    def code_scope(self) -> tuple[str, str]:
        """The (org, namespace) a code read finds its text in: the default code namespace
        a call naming none reads, in the answer's org (`call` sends no namespace);
        `endpoint_posture.UNNAMED` where that default is refused or not read yet."""
        from server.code.domain.index.repos import RegistryUnread, default_code_namespace
        from server.core.errors import ValidationError
        from server.llm.endpoint_posture import UNNAMED

        try:
            return self.org, default_code_namespace(self.org) or UNNAMED
        except (RegistryUnread, ValidationError):
            return self.org, UNNAMED

    async def call(self, name: str, raw: dict[str, Any], *, origin: str) -> Receipt:
        op = self.operations.get(name)
        if op is None:
            raise AssistantUpstreamError(
                "this answer cannot call that tool", reason="tool_outside_plan"
            )
        code = op.name.startswith("code.")
        # A call a reply's `cut.next` named is sent with every argument it carries, which the
        # server built from a call this answer made (what the input's validators set
        # included), and a code read without what the host and the connection set on the
        # call it continues, which they set again. Any other call is checked as sent: an
        # argument outside the tool's schema is refused, and another namespace changes the
        # scope.
        handed = _signature(name, raw) in self.handed
        reset = _CODE_SET if code and handed else frozenset()
        dropped = ASSISTANT_DROPPED_ARGS | reset
        hidden = {"org", "namespace", "consumer", *dropped, *ASSISTANT_FORCED_ARGS.get(op.name, {})}
        # An input the schema does not offer is outside the plan: copied text can name one
        # as readily as a tool.
        inputs = ASSISTANT_OP_INPUTS.get(op.name, _INPUTS)
        if (
            not handed
            and set(raw) - inputs - (_CONTINUED & op.input_model.model_fields.keys()) - hidden
        ):
            raise AssistantUpstreamError(
                "a tool requested an input outside its bounded schema", reason="tool_outside_plan"
            )
        if len(self.receipts) >= settings.assistant_max_tool_calls:
            raise AssistantUpstreamError(
                "the answer exceeded its tool budget", reason="tool_budget"
            )
        if any(
            k in raw and k not in reset and raw[k] != v
            for k, v in (("org", self.org), ("namespace", self.namespace))
        ):
            raise AssistantUpstreamError(
                "a tool cannot change this answer's scope", reason="tool_outside_plan"
            )
        args = {k: v for k, v in raw.items() if k not in dropped}
        if _connection_namespace(op.name):
            args.pop("namespace", None)
        if code:
            # Code estimates four characters per token. Leave half the result for metadata.
            args["token_budget"] = settings.assistant_max_tool_result_chars // 8
        # A list the call left out is sent as an empty one, so the receipt records it.
        if cap_assistant_lists(op.name, args) is not None:
            raise AssistantUpstreamError(
                "a tool requested an input outside its bounded schema", reason="tool_outside_plan"
            )
        # A long answer comes back cut within the result bound, with the call that reads
        # on. The bound replaces any `reply_chars` the call names, a `cut.next`'s
        # included, so the model never raises it.
        args.pop("reply_chars", None)
        if op.read_only and "reply_chars" in op.input_model.model_fields:
            args["reply_chars"] = settings.assistant_max_tool_result_chars - RESULT_HEADROOM_CHARS
        args.update(ASSISTANT_FORCED_ARGS.get(op.name, {}))
        args.update(
            {
                k: v
                for k, v in (("org", self.org), ("namespace", self.namespace))
                if k in op.input_model.model_fields
                and (k != "namespace" or not _connection_namespace(op.name))
            }
        )
        search, signature = self._keys(op.name, args)
        if signature in self.seen:
            raise AssistantUpstreamError(
                "the answer repeated a completed tool request", reason="model_failed"
            )
        self.seen[signature] = search
        started = time.monotonic()

        # The tool's cost and its waits on model providers are the answer's too.
        async def requested() -> tuple[dict[str, Any], CostWatch, endpoint_posture.Quotes]:
            with (
                watch_costs() as watch,
                request_work.watch_provider_waits(),
                endpoint_posture.watch_quotes() as quoted,
            ):
                result = await self._request(name, args)
            return result, watch, quoted

        result, watch, quoted = await _isolated(requested())
        if watch.unknown:
            raise AssistantUpstreamError(
                "an assistant tool used an unpriced model", reason="tool_failed"
            )
        receipt = Receipt(
            op.name,
            args,
            result,
            origin,
            int((time.monotonic() - started) * 1000),
            watch.cost_usd,
            quoted=frozenset(quoted.scopes),
            quoted_records=frozenset(quoted.records),
        )
        self.receipts.append(receipt)
        self._settle(search, result)
        return receipt

    def _keys(self, op: str, args: dict[str, Any]) -> tuple[str, str]:
        """The signature of the search a call runs or continues, which an expired page
        frees, and the call's own, which a repeat matches. A plane search (an op named
        `<plane>.search`) is signed by its normalized query and the filters it sets
        (`search_filters`), whatever its other arguments, and a cursor or reply position
        past its first hits adds it. A page of its hits runs no search and serves the one
        whose reply named it, whatever else the call carries, so it is signed by its handle
        alone, under that search. Any other call is signed by all its arguments,
        `search.query` included, whose `contains`, `order` and `sections` choose its hits as
        its filters do."""
        if handle := page_handle(args):
            own = _signature(op, {"page": handle})
            return self.pages.get(handle, own), own
        if not op.endswith(".search") or not isinstance(args.get("query"), str):
            own = _signature(op, args)
            return own, own
        key = {"query": " ".join(args["query"].casefold().split()), **search_filters(op, args)}
        search = _signature(op, key)
        if read_on := {k: args[k] for k in _PAGES if args.get(k)}:
            return search, _signature(op, {**key, **read_on})
        return search, search

    def _settle(self, search: str, result: dict[str, Any]) -> None:
        """Keep the call `result`'s `cut.next` names, and the page handle it names under
        `search`, the search it continues. An expired page names that search to run again,
        whose pages may carry the same handles while its hits have not changed
        (`search_pages.store_page`): neither the search nor any of its pages is a completed
        request any more."""
        if handed := _next_call(result):
            self.handed.add(handed)
        if parked := _next_page(result):
            self.pages[parked] = search
        if result.get("reason") == "page_expired":
            self.seen = {s: of for s, of in self.seen.items() if of != search}

    async def read_op(
        self, op: str, body: dict[str, Any], *, max_bytes: int
    ) -> tuple[dict[str, Any], int]:
        """`op`'s answer to `body` and its size in bytes, posted to `/v1/<op>` under the
        answer's token and run: a read the host makes for itself, which the model is never
        offered and which leaves no receipt. A refusal, an answer over `max_bytes` or one
        that is no object raises."""

        async def requested() -> httpx.Response:
            async with self._client() as client:
                return await client.post(f"/v1/{op}", json=body)

        response = await _isolated(requested())
        if response.status_code != 200:
            raise AssistantUpstreamError("an assistant read was refused", reason="tool_failed")
        if len(response.content) > max_bytes:
            raise AssistantUpstreamError(
                "an assistant read exceeded its response bound", reason="result_bound"
            )
        try:
            answer = response.json()
        except ValueError as e:
            raise AssistantUpstreamError(
                "an assistant read returned a malformed answer", reason="tool_failed"
            ) from e
        if not isinstance(answer, dict):
            raise AssistantUpstreamError(
                "an assistant read returned a malformed answer", reason="tool_failed"
            )
        return answer, len(response.content)

    def _client(self) -> httpx.AsyncClient:
        """A client of the server's own app, under the answer's token and run."""
        return new_client(
            transport=httpx.ASGITransport(app=_app, raise_app_exceptions=False),
            # A host the auth-off DNS-rebinding check accepts (`server.main.web_refusal`), and
            # loopback, which the egress check never refuses.
            base_url="http://localhost",
            headers={
                "Authorization": f"Bearer {self.token}",
                "X-Loom-Run-Id": self.run_id,
                "Accept": "application/json, text/event-stream",
            },
        )

    async def _request(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        async with self._client() as client:
            response = await client.post(
                "/mcp?toolset=assistant",
                json={
                    "jsonrpc": "2.0",
                    "id": len(self.receipts) + 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
        if response.status_code != 200:
            raise AssistantUpstreamError("an assistant tool was refused", reason="tool_failed")
        if len(response.content) > settings.assistant_max_tool_result_chars * 4:
            raise AssistantUpstreamError(
                "a tool exceeded its response bound", reason="result_bound"
            )
        try:
            envelope = response.json()
            result = envelope["result"]
            if result.get("isError") and (answered := _answered_refusal(result)) is not None:
                return answered
            if result.get("isError") or envelope.get("error"):
                raise AssistantUpstreamError(
                    "an assistant tool failed or was refused", reason="tool_failed"
                )
            structured = result["structuredContent"]
            if not isinstance(structured, dict):
                raise ValueError("not an object")
            if (
                len(json.dumps(structured, ensure_ascii=False))
                > settings.assistant_max_tool_result_chars
            ):
                raise AssistantUpstreamError(
                    "a tool exceeded its response bound", reason="result_bound"
                )
            return structured
        except (ValueError, TypeError, KeyError) as e:
            raise AssistantUpstreamError(
                "an assistant tool returned a malformed result", reason="tool_failed"
            ) from e


async def _isolated[T](request: Coroutine[Any, Any, T]) -> T:
    """`request`'s result, awaited in a child task. An ASGI request binds fresh auth, work
    and cost context, and the task keeps its ContextVars from replacing the answer's after
    the request returns. However the wait ends, the task is joined, cancelled first if it
    is still running."""
    task = asyncio.create_task(request)
    try:
        return await task
    finally:

        async def joined() -> None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        await shielded.to_its_end(joined(), name="assistant.tool.close")


def _connection_namespace(op: str) -> bool:
    """Whether the connection, not the call, names `op`'s namespace. A code read reads
    MCP's configured plane target under the caller's grants: a memory namespace would
    point it at another, empty index. `loom_search` reads the answer token's one
    namespace (`namespace_from_connection`)."""
    return op.startswith("code.") or namespace_from_connection(op)


def _signature(op: str, arguments: dict[str, Any]) -> str:
    """The key a request is compared by to the answer's completed ones."""
    return json.dumps([op, arguments], sort_keys=True, separators=(",", ":"))


def _cut_next(result: dict[str, Any]) -> dict[str, Any]:
    """`result`'s `cut.next`, {} for none."""
    cut = result.get("cut")
    then = cut.get("next") if isinstance(cut, dict) else None
    return then if isinstance(then, dict) else {}


def _next_call(result: dict[str, Any]) -> str:
    """The signature of the call `result`'s `cut.next` names, '' for none."""
    then = _cut_next(result)
    tool, arguments = then.get("tool"), then.get("arguments")
    if not isinstance(tool, str) or not isinstance(arguments, dict):
        return ""
    return _signature(tool, arguments)


def _next_page(result: dict[str, Any]) -> str:
    """The page handle `result`'s `cut.next` names, '' for none."""
    arguments = _cut_next(result).get("arguments")
    handle = arguments.get("page") if isinstance(arguments, dict) else None
    return handle if isinstance(handle, str) else ""


def _answered_refusal(result: dict[str, Any]) -> dict[str, Any] | None:
    """An `isError` result the model acts on as the tool's answer, as its text and reason:
    a reply past its budget, which names how to narrow the call, and an expired page,
    which names the fresh search to run. None for any other, which ends the answer."""
    structured = result.get("structuredContent")
    if not isinstance(structured, dict):
        return None
    if structured.get("reason") == "reply_budget_too_small":
        reason = "reply_budget_too_small"
    elif structured.get("abstain_code") == "page_expired":
        reason = "page_expired"
    else:
        return None
    text = " ".join(
        str(c.get("text") or "") for c in result.get("content") or [] if isinstance(c, dict)
    )
    return {"tool_error": text, "reason": reason}
