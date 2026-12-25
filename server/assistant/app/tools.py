"""Answer-owned calls through the existing authenticated MCP transport."""

from __future__ import annotations

import asyncio
import json
import math
import time
from dataclasses import KW_ONLY, dataclass
from typing import TYPE_CHECKING, Any

import httpx

from server.assistant.domain import context, live_cites
from server.clients._http import new_client
from server.core import request_work, shielded
from server.core.errors import AssistantUpstreamError
from server.live.api.models import LiveCallIn
from server.llm import endpoint_posture
from server.observability.cost_accumulator import CostWatch, watch_costs
from server.operations.toolsets import (
    ASSISTANT_DROPPED_ARGS,
    ASSISTANT_FORCED_ARGS,
    ASSISTANT_SET_MEMBER_OPS,
    ASSISTANT_SET_SEARCH_OPS,
    assistant_ops,
    cap_assistant_lists,
    capped_list_properties,
)
from server.settings import settings

if TYPE_CHECKING:
    from server.operations.base import Operation

_app: Any = None

# What a call may name, from the model or the host's plan. A name in it that the MCP
# listing hides (`MCP_HIDDEN`) is accepted and not offered to the model (`Tools.descriptors`).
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
        # A cut result's `cut.next` names these, so the model can read on; `reply_chars`
        # is always the host's bound (`Tools.call`).
        "reply_chars",
        "reply_offset",
        "reply_set",
        # `live.query`'s calls, each checked before it is sent (`Tools._live_refusal`).
        "calls",
    }
)

# The live op, whose calls each count as one tool call of the answer.
LIVE_OP = "live.query"
# The input the host sets on every live request: how long it may wait (`Tools.call`).
_LIVE_DEADLINE = "deadline_ms"
# A live call's keys that would run a statement of the caller's own: an answer runs
# approved operations only. Every other key of a call is the operation's own.
_AD_HOC_KEYS = frozenset({"source", "sql", "promql"})
_CALL_KEYS = frozenset(LiveCallIn.model_fields) - _AD_HOC_KEYS
# not a setting: the least time before the answer's end worth sending a live call in;
# with less left, the call is refused
LIVE_MIN_DEADLINE_MS = 1000
# A whole live request refused for load or availability: the model is told and answers
# without it, as from a partial read. Any other op's refusal ends the answer. A 429 comes
# back as an `isError` result and a 503 as a JSON-RPC error, each with its code and retry
# hint in its body (`server.transport.mcp_refusals`).
_LIVE_REFUSALS = {
    "RATE_LIMITED": "live operations are rate limited: answer without them, or say when",
    "OVERLOADED": "live operations are overloaded: answer without them",
    "BACKEND_UNAVAILABLE": "live operations are unavailable: answer without them",
}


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
    # A refusal the model reads as the call's result (`Refusal`, `Tools._refused`): no
    # step of the answer, and no read its support counts.
    refused: bool = False


class Refusal(dict[str, Any]):
    """A tool's refusal answered as its result, for the model to act on: what it reads,
    marked so the receipt is never taken for a read (`Receipt.refused`)."""


class Tools:
    def __init__(
        self,
        org: str,
        namespace: str,
        token: str,
        run_id: str,
        members: tuple[str, ...] = (),
        *,
        ends_at: float | None = None,
    ) -> None:
        self.org, self.namespace, self.token, self.run_id = org, namespace, token, run_id
        # The answer's set, the home namespace first: what its token reads.
        self.members = members or (namespace,)
        # When the answer ends, in the event loop's time; None for no end.
        self.ends_at = ends_at
        # The tool calls the budget counts: one per call sent or refused here, one per
        # live call of a `live.query` request.
        self.calls_used = 0
        # Without a ClickHouse user per statement there is no analyst user to run SQL
        # as, so the model is not handed a tool that always refuses.
        sql = settings.ch_users_per_statement()
        self.operations = {
            op.mcp_tool_name: op for op in assistant_ops() if sql or op.name != "insights.query"
        }
        self.receipts: list[Receipt] = []
        self.seen: set[str] = set()

    def allowed(self, op: str) -> tuple[str, ...]:
        """The namespaces a call of `op` may name: any of the answer's set for an op that
        reads one namespace of it, the home namespace for every other op."""
        return self.members if op in ASSISTANT_SET_MEMBER_OPS else (self.namespace,)

    def forced(self, op: str) -> dict[str, object]:
        """The arguments a call of `op` carries whatever the model sent: the op's own, and
        on the set's search the rest of the set, so that one call reads all of it."""
        out = dict(ASSISTANT_FORCED_ARGS.get(op, {}))
        if op in ASSISTANT_SET_SEARCH_OPS and len(self.members) > 1:
            out["namespaces"] = list(self.members[1:])
        return out

    def _time_left_ms(self) -> int | None:
        """The time left before the answer ends; None for an answer with no end."""
        if self.ends_at is None:
            return None
        return int((self.ends_at - asyncio.get_running_loop().time()) * 1000)

    def _live_refusal(self, raw: dict[str, Any], left_ms: int | None) -> tuple[str, str] | None:
        """Why a `live.query` request is refused before it is sent, as the code and message
        the model reads, or None to send it; `left_ms` is the answer's time left. A call
        of a namespace outside the answer's set ends the answer; the other refusals the
        model can act on."""
        entries = live_cites.calls(raw)
        if any(_AD_HOC_KEYS & c.keys() for c in entries):
            return "NAMED_OPERATIONS_ONLY", "this answer runs named operations only"
        if any(set(c) - _CALL_KEYS or not isinstance(c.get("op"), str) for c in entries):
            raise AssistantUpstreamError(
                "a tool requested an input outside its bounded schema", reason="model_failed"
            )
        if any(c["op"].split("/", 1)[0] not in self.members for c in entries):
            # Names only what the answer may read, never the namespace the model sent.
            raise AssistantUpstreamError(
                "a tool named a namespace outside this answer's set; it may read "
                + ", ".join(self.members),
                reason="namespace_not_in_set",
            )
        left = settings.assistant_max_tool_calls - self.calls_used
        if _counted(raw) > left:
            return "TOOL_BUDGET", f"the answer has {left} tool calls left"
        if left_ms is not None and left_ms < LIVE_MIN_DEADLINE_MS:
            return "NO_TIME_LEFT", "no time is left for a live operation"
        return None

    def _refused(
        self, op: str, raw: dict[str, Any], origin: str, code: str, message: str
    ) -> Receipt:
        """A call refused before it is sent, answered with the refusal for the model to act
        on: one tool call of the budget, and the answer goes on."""
        self.calls_used += 1
        result = {"error": {"code": code, "message": message}}
        receipt = Receipt(op, dict(raw), result, origin, 0, refused=True)
        self.receipts.append(receipt)
        return receipt

    def _hidden(self, op: str) -> set[str]:
        """The inputs the host sets: never offered, and a call naming one is checked."""
        hidden = {"org", "namespace", "consumer", *ASSISTANT_DROPPED_ARGS, *self.forced(op)}
        if op == LIVE_OP:
            hidden.add(_LIVE_DEADLINE)
        return hidden

    def descriptors(self, names: set[str]) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        for name, op in self.operations.items():
            if op.name not in names:
                continue
            schema = op.input_model.model_json_schema()
            hidden = self._hidden(op.name)
            # Present the task's useful inputs, without provider overrides, secondary
            # synthesis knobs or an input the MCP listing hides (`MCP_HIDDEN`), which a
            # call may still name. Validation still uses the registry model.
            schema["properties"] = capped_list_properties(
                op.name,
                {
                    k: v
                    for k, v in schema.get("properties", {}).items()
                    if k not in hidden and k in _INPUTS and not v.get("x-mcp-hidden")
                },
            )
            schema["required"] = [
                k for k in schema.get("required", []) if k in schema["properties"]
            ]
            if len(allowed := self.allowed(op.name)) > 1:
                # In set order, so the same set offers the same bytes.
                schema["properties"]["namespace"] = {
                    "type": "string",
                    "enum": list(allowed),
                    "default": self.namespace,
                    "description": (
                        "The namespace of this answer's set to read; the home namespace "
                        "when omitted."
                    ),
                }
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

    def _operation(self, name: str, raw: dict[str, Any]) -> Operation:
        """The op a call of tool `name` runs, refused when the answer does not offer it or
        `raw` names an input outside its bounded schema."""
        op = self.operations.get(name)
        if op is None:
            raise AssistantUpstreamError("this answer cannot call that tool", reason="model_failed")
        if set(raw) - _INPUTS - self._hidden(op.name):
            raise AssistantUpstreamError(
                "a tool requested an input outside its bounded schema", reason="model_failed"
            )
        return op

    def _namespace(self, op: Operation, raw: dict[str, Any]) -> str:
        """The namespace a call of `op` reads, refused outside the answer's org or the
        namespaces the op may name."""
        if "org" in raw and raw["org"] != self.org:
            raise AssistantUpstreamError(
                "a tool cannot change this answer's scope", reason="model_failed"
            )
        # One of `allowed` once checked, so a string.
        namespace: str = raw.get("namespace", self.namespace)
        if namespace not in (allowed := self.allowed(op.name)):
            # Names only what the tool may read, never the namespace the model sent.
            raise AssistantUpstreamError(
                "a tool named a namespace outside this answer's set; it may read "
                + ", ".join(allowed),
                reason="namespace_not_in_set",
            )
        return namespace

    def signature(self, name: str, raw: dict[str, Any]) -> str | None:
        """The key `call` refuses a repeat of this request by, worked out without running
        it; None for a request whose tool, inputs or scope `call` refuses."""
        try:
            op = self._operation(name, raw)
            args = self._sent(op, raw, self._namespace(op, raw), None)
        except AssistantUpstreamError:
            return None
        return _signature(op.name, args)

    async def call(self, name: str, raw: dict[str, Any], *, origin: str) -> Receipt:
        op = self._operation(name, raw)
        if self.calls_used >= settings.assistant_max_tool_calls:
            raise AssistantUpstreamError(
                "the answer exceeded its tool budget", reason="tool_budget"
            )
        namespace = self._namespace(op, raw)
        live = op.name == LIVE_OP
        # Read once: the refusal and the deadline sent judge the same time left.
        left_ms = self._time_left_ms() if live else None
        if live and (refusal := self._live_refusal(raw, left_ms)):
            return self._refused(op.name, raw, origin, *refusal)
        args = self._sent(op, raw, namespace, left_ms)
        signature = _signature(op.name, args)
        if signature in self.seen:
            raise AssistantUpstreamError(
                "the answer repeated a completed tool request", reason="model_failed"
            )
        self.seen.add(signature)
        self.calls_used += _counted(args) if live else 1
        started = time.monotonic()

        # ASGI requests bind fresh auth, work and cost context. A child task prevents
        # their ContextVars replacing those of the answer after the request returns. The
        # tool's cost and its waits on model providers are the answer's too.
        async def requested() -> tuple[dict[str, Any], CostWatch, endpoint_posture.Quotes]:
            with (
                watch_costs() as watch,
                request_work.watch_provider_waits(),
                endpoint_posture.watch_quotes() as quoted,
            ):
                result = await self._request(name, args)
            return result, watch, quoted

        task = asyncio.create_task(requested())
        try:
            result, watch, quoted = await task
        finally:

            async def joined() -> None:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

            await shielded.to_its_end(joined(), name="assistant.tool.close")
        if watch.unknown:
            raise AssistantUpstreamError(
                "an assistant tool used an unpriced model", reason="tool_failed"
            )
        refused = isinstance(result, Refusal)
        if live and not refused:
            # After the result bounds, which hold the result as it came: the receipt and
            # the model read the same marked calls.
            result = live_cites.annotate(result)
        receipt = Receipt(
            op.name,
            args,
            result,
            origin,
            int((time.monotonic() - started) * 1000),
            watch.cost_usd,
            quoted=frozenset(quoted.scopes),
            quoted_records=frozenset(quoted.records),
            refused=refused,
        )
        self.receipts.append(receipt)
        return receipt

    def _sent(
        self, op: Operation, raw: dict[str, Any], namespace: str, left_ms: int | None
    ) -> dict[str, Any]:
        """The arguments a call of `op` sends for `raw` to `namespace`: the host's bounds
        and forced inputs set, a live request's wait cut to `left_ms`, the time left."""
        args = {k: v for k, v in raw.items() if k not in ASSISTANT_DROPPED_ARGS}
        # Code reads use MCP's configured plane target and existing caller grants.
        # A memory namespace would point them at a different, empty index.
        if op.name.startswith("code."):
            args.pop("namespace", None)
            # Code estimates four characters per token. Leave half the result for metadata.
            args["token_budget"] = settings.assistant_max_tool_result_chars // 8
        # A list the call left out is sent as an empty one, so the receipt records it.
        if cap_assistant_lists(op.name, args) is not None:
            raise AssistantUpstreamError(
                "a tool requested an input outside its bounded schema", reason="model_failed"
            )
        # A long answer comes back cut to the result bound, with the call that reads on.
        # The bound replaces any `reply_chars` the call names, a `cut.next`'s included,
        # so the model never raises it.
        args.pop("reply_chars", None)
        if op.read_only and "reply_chars" in op.input_model.model_fields:
            args["reply_chars"] = settings.assistant_max_tool_result_chars
        args.update(self.forced(op.name))
        if op.name == LIVE_OP:
            args[_LIVE_DEADLINE] = _live_deadline_ms(left_ms)
        args.update(
            {
                k: v
                for k, v in (("org", self.org), ("namespace", namespace))
                if k in op.input_model.model_fields
                and (k != "namespace" or not op.name.startswith("code."))
            }
        )
        return args

    async def _request(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        async with new_client(
            transport=httpx.ASGITransport(app=_app, raise_app_exceptions=False),
            # A host the auth-off DNS-rebinding check accepts (`server.main.web_refusal`), and
            # loopback, which the egress check never refuses.
            base_url="http://localhost",
            headers={
                "Authorization": f"Bearer {self.token}",
                "X-Loom-Run-Id": self.run_id,
                "Accept": "application/json, text/event-stream",
            },
        ) as client:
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
            op = self.operations.get(name)
            if op is not None and op.name == LIVE_OP and (answered := _live_refused(envelope)):
                return answered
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


def _signature(op: str, args: dict[str, Any]) -> str:
    """What makes two requests of `op` one: a search's folded query alone, else the
    arguments sent, a live request's but its wait."""
    dedup = args
    if op.endswith(".search") and isinstance(args.get("query"), str):
        dedup = {"query": " ".join(args["query"].casefold().split())}
    elif op == LIVE_OP:
        # The wait shrinks as the answer runs: the same request is a repeat whatever it
        # may wait.
        dedup = {k: v for k, v in args.items() if k != _LIVE_DEADLINE}
    return json.dumps([op, dedup], sort_keys=True, separators=(",", ":"))


def _counted(args: dict[str, Any]) -> int:
    """The tool calls a `live.query` request counts: one per call, and one for a request
    without a list of calls."""
    calls = args.get("calls")
    return max(1, len(calls)) if isinstance(calls, list) else 1


def _live_deadline_ms(left_ms: int | None) -> int:
    """The longest a live request may wait: `live_query_deadline_s`, and never past the
    answer's end, `left_ms` away (None for no end)."""
    most = max(1, int(settings.live_query_deadline_s * 1000))
    return most if left_ms is None else min(most, left_ms)


def _live_refused(envelope: dict[str, Any]) -> Refusal | None:
    """A whole live request refused for load or availability, as the model reads it: its
    code, a fixed message and, when the refusal names one, when to ask again. The body is
    an `isError` result's (a 429) or a JSON-RPC error's `data` (a 503). None for any other
    answer."""
    result, error = envelope.get("result"), envelope.get("error")
    if isinstance(result, dict) and result.get("isError"):
        body = result.get("structuredContent")
    else:
        body = error.get("data") if isinstance(error, dict) else None
    if not isinstance(body, dict):
        return None
    code = body.get("code")
    if not isinstance(code, str) or (message := _LIVE_REFUSALS.get(code)) is None:
        return None
    refused: dict[str, Any] = {"code": code, "message": message}
    wait = body.get("retry_after_s")
    if isinstance(wait, int | float) and not isinstance(wait, bool) and wait >= 0:
        refused["retry_after_s"] = math.ceil(wait)
    return Refusal(error=refused)


def _answered_refusal(result: dict[str, Any]) -> Refusal | None:
    """An `isError` result the model acts on as the tool's answer, as its text and reason:
    a reply past its budget, which names how to narrow the call. None for any other, which
    ends the answer. An expired page is an answer, not an error, and needs nothing here."""
    structured = result.get("structuredContent")
    if not isinstance(structured, dict) or structured.get("reason") != "reply_budget_too_small":
        return None
    text = " ".join(
        str(c.get("text") or "") for c in result.get("content") or [] if isinstance(c, dict)
    )
    return Refusal(tool_error=text, reason="reply_budget_too_small")
