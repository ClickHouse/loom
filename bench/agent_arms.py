"""The tools an agent arm offers and how its calls reach Loom.

An isolated arm offers a fixed set of Loom ops as Anthropic tools. Each tool is built
from the descriptor the MCP listing serves for the op, so the model reads what an MCP
client reads, minus the fields the harness fills on every call. `HttpDispatcher` serves
the calls over HTTP with those fields forced, and renders each result as the MCP
transport renders it for a model (the lean shape), so an arm sees what an MCP client
sees. A tool outside the arm is refused before anything is sent.

The text probes read refs, memory keys and chunk ids out of the text the model read;
the treatment proofs and the decomposition count them.

A shipped arm is Claude Code's own Loom surface instead: the plugin's MCP listing behind
Claude Code's tool search, served by `McpDispatcher`, and the context the plugin's hooks
add, which the hook runner gets by running the hooks themselves.

An ablation arm is a Loom arm with one lever of the read surface off (`ABLATIONS`): its
`McpDispatcher` sets the arm's switch on every call it forwards (`apply_switch`), the
fan-out arm's refuses a call that would fan out on the server and offers a listing
without it (`fanout_off_listing`), the snippet arm's reads each document hit whole, and
the decision-fields arm's removes each decision hit's people fields
(`strip_decision_people`).

A replayed arm calls a cohort's own per-system tools, and `RecordedDispatcher` answers
them from recordings taken at one snapshot: a request the recordings lack fails.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import hashlib
import json
import os
import re
import shutil
import signal
import time
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, get_args, get_origin

import httpx
from pydantic import BaseModel

from bench._gate import measurement_fields
from bench._http import apost
from bench.agent_loop import TOOL_SEARCH, Dispatcher, ToolOutcome
from server.core.naming import DECLARED_ID
from server.knowledge.api.models_knowledge import KNOWLEDGE_HIT_FIELDS, DocumentAnswer
from server.memory.api.models_loom_search import SEARCH_HIT_FIELDS
from server.operations.base import Operation
from server.operations.read_projection import wire_names
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport.lean_results import keep_coverage, mcp_op_result
from server.transport.mcp_op import _purpose, op_of
from server.transport.mcp_schemas import (
    _shape_schema,
    _strip_blob_fields_from_knowledge,
    _strip_org_from_input_schema,
    compact_descriptor,
    model_schema,
    strip_model_docstring,
)
from server.transport.mcp_tools import _curated_description
from server.transport.reply_shaping import tabulate_items

SYSTEM_PROMPT = (
    "You answer questions about your earlier conversations with this user. The "
    "conversations are stored in Loom; use the tools to find what you need before you "
    "answer. Answer in one or two sentences. If the conversations do not hold the answer, "
    "say that you do not know."
)

ISOLATED_OPS: dict[str, tuple[str, ...]] = {
    "extracted": ("memory.search",),
    "raw_sessions": ("conversation.search", "conversation.get"),
    "both": ("memory.search", "conversation.search", "conversation.get"),
}
# The A/A copy: the same arm run again on a sample, to measure the noise band.
ISOLATED_OPS["raw_sessions_aa"] = ISOLATED_OPS["raw_sessions"]

# Filled by the harness on every call; never shown to the model.
HARNESS_FIELDS = frozenset(
    {
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "run_id",
        "consumer",
        "namespace_scope",
        "auto_touch",
        "reinforce",
        "rerank",
        "observation_date",
    }
)

# memory.search at the product defaults of a namespace with no retrieval defaults: every
# leg and no cap on verbatim chunks.
SEARCH_LEGS = ["memory", "sessions"]
# The fields that ask memory.search for another time. Such a read ranks with its own two
# legs, and the server refuses `legs` beside one (422 PAST_TIME_UNSUPPORTED).
TIME_FIELDS = ("as_of", "known_as_of")

# Characters of a failed call's body kept in its trace and shown to the model.
ERROR_EXCERPT_CHARS = 400

# The input schema of a tool that lists none. Shared, never mutated: the listing hashes
# read it in place of a missing schema.
EMPTY_INPUT_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}


def listed_descriptor(op_name: str) -> dict[str, Any]:
    """The op's descriptor as the MCP listing builds it for a coding client with the
    compact (plugin) profile: the shaped input schema without `org` and without the
    fields MCP hides, the curated description or the op's purpose line."""
    op = OPERATIONS_BY_NAME[op_name]
    custom = _curated_description("coding", op_name)
    schema = _strip_blob_fields_from_knowledge(
        op_name, _strip_org_from_input_schema(_shape_schema(model_schema(op.input_model)), op_name)
    )
    if custom:
        schema = strip_model_docstring(schema)
    return compact_descriptor(
        {"name": op.mcp_tool_name, "description": custom or _purpose(op), "inputSchema": schema}
    )


def op_tool(op_name: str) -> dict[str, Any]:
    """The Anthropic tool for one op: its listed descriptor without the harness fields
    and without the fields the harness forces, which a model's value could not move."""
    d = listed_descriptor(op_name)
    schema = d["inputSchema"]
    hidden = HARNESS_FIELDS | set(forced_args(op_name, ""))
    props = {k: v for k, v in schema.get("properties", {}).items() if k not in hidden}
    required = [k for k in schema.get("required", []) if k not in hidden]
    input_schema: dict[str, Any] = {"type": "object", "properties": props, "required": required}
    if "$defs" in schema:
        input_schema["$defs"] = schema["$defs"]
    return {"name": d["name"], "description": d["description"], "input_schema": input_schema}


def arm_tools(arm: str) -> list[dict[str, Any]]:
    return [op_tool(op) for op in ISOLATED_OPS[arm]]


def tool_ops(arm: str) -> dict[str, str]:
    """Tool name -> op name for an isolated arm."""
    return {OPERATIONS_BY_NAME[op].mcp_tool_name: op for op in ISOLATED_OPS[arm]}


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def tools_sha256(tools: Sequence[dict[str, Any]]) -> str:
    return hashlib.sha256(canonical_json(list(tools)).encode()).hexdigest()


def definition_sha256(descriptors: Sequence[Mapping[str, Any]]) -> str:
    """sha256 of a tool listing as its client fetched it: `{name, description,
    input_schema}` per tool in listing order, as canonical JSON, from MCP descriptors
    (`inputSchema`) or model tools (`input_schema`). A client's name prefix is not part
    of it: hash the descriptors the server listed, not the prefixed model tools."""
    return tools_sha256(
        [
            {
                "name": str(d["name"]),
                "description": str(d.get("description") or ""),
                "input_schema": d.get("inputSchema") or d.get("input_schema") or EMPTY_INPUT_SCHEMA,
            }
            for d in descriptors
        ]
    )


def forced_args(op: str, observation_date: str, *, credit: bool = False) -> dict[str, Any]:
    """The arguments the harness sends on every call of `op`, over the model's own (a
    memory.search at another time goes without `legs`: `HttpDispatcher.call`)."""
    if op == "memory.search":
        forced: dict[str, Any] = {
            **measurement_fields("search", credit=credit),
            "namespace_scope": "this",
            "rerank": "none",
            "legs": list(SEARCH_LEGS),
            "chunk_max_share": 1.0,
        }
        if observation_date:
            forced["observation_date"] = observation_date
        return forced
    if op == "conversation.search":
        return {"namespace_scope": "this"}
    return {}


class HttpDispatcher:
    """Serves an isolated arm's tool calls over HTTP. Never raises: a refused or failed
    call comes back as an error result the model reads."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        token: str,
        *,
        org: str,
        namespace: str,
        allowed: Mapping[str, str],  # tool name -> op name
        observation_date: str,  # Question.date_iso: YYYY-MM-DD or ""
        credit: bool = False,
        ingest_inflight: Callable[[], int] = lambda: 0,
    ) -> None:
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.identity = {"org": org, "namespace": namespace, "agent": "*", "user_id": "-"}
        self.allowed = dict(allowed)
        self.observation_date = observation_date
        self.credit = credit
        self.ingest_inflight = ingest_inflight

    async def call(self, name: str, args: dict[str, Any], *, call_id: str = "") -> ToolOutcome:
        op = self.allowed.get(name)
        if op is None:
            return ToolOutcome(f"Unknown tool: {name}", is_error=True)
        forced = forced_args(op, self.observation_date, credit=self.credit)
        if any(args.get(f) is not None for f in TIME_FIELDS):
            # The model never sees `legs`, so it cannot leave it out of a read at another
            # time: the harness does.
            forced.pop("legs", None)
        body = {k: v for k, v in args.items() if k not in HARNESS_FIELDS}
        body.update(self.identity)
        body.update(forced)
        trace: dict[str, Any] = {"ingest_inflight": self.ingest_inflight()}
        if op == "conversation.search":
            trace["search_mode"] = str(args.get("search_mode") or "default")
        try:
            r = await apost(
                self.client, f"{self.base_url}/v1/{op}", body, token=self.token, attempts=3
            )
            data = r.json()
        except httpx.HTTPStatusError as e:
            return _error_outcome(op, e.response, forced, trace)
        except (httpx.HTTPError, ValueError) as e:
            excerpt = f"{type(e).__name__}: {e}"[:ERROR_EXCERPT_CHARS]
            trace.update(error_code="transport", excerpt=excerpt)
            return ToolOutcome(f"{op} failed: {excerpt}", is_error=True, op=op, trace=trace)
        matches: dict[str, str] = {}
        if op == "conversation.search" and isinstance(data, dict):
            for hit in data.get("hits") or []:
                if isinstance(hit, dict) and hit.get("ref") and hit.get("match"):
                    matches[str(hit["ref"])] = str(hit["match"])
        output_model = OPERATIONS_BY_NAME[op].output_model
        leaned = keep_coverage(
            output_model, data, mcp_op_result(op, data, args, None, toolset="coding")
        )
        text = json.dumps(leaned, separators=(",", ":"), ensure_ascii=False, default=str)
        return ToolOutcome(text, is_error=False, op=op, matches=matches, trace=trace)


def _error_outcome(
    op: str, response: httpx.Response, forced: Mapping[str, Any], trace: dict[str, Any]
) -> ToolOutcome:
    """A refused call as the model reads it: the status and the server's message, so it
    can fix its arguments. A 422 names the fields it refused; one the harness forced is
    the harness's fault, never the model's."""
    excerpt = response.text[:ERROR_EXCERPT_CHARS]
    trace.update(error_code=str(response.status_code), excerpt=excerpt)
    if response.status_code == 422:
        fields = _refused_fields(response)
        trace["refused_fields"] = fields
        trace["forced_field_refused"] = any(f in forced for f in fields)
    return ToolOutcome(
        f"{op} failed ({response.status_code}): {excerpt}", is_error=True, op=op, trace=trace
    )


# The fields a past-time refusal names: "<op> cannot combine a time field with legs, page:
# ..." (`server.memory.app.past_time.instants_of`).
PAST_TIME_FIELDS_RE = re.compile(r"cannot combine a time field with ([\w, ]+):")


def _refused_fields(response: httpx.Response) -> list[str]:
    """The body field names a 422 refused: those a past-time refusal's message names, else
    those of its `loc` entries, in Loom's shape ({"detail": {"errors": [{"loc": [...]}]}})
    or FastAPI's ({"detail": [{"loc": [...]}]})."""
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return []
    if isinstance(detail, dict) and detail.get("code") == "PAST_TIME_UNSUPPORTED":
        named = PAST_TIME_FIELDS_RE.search(str(detail.get("message") or ""))
        return named.group(1).split(", ") if named else []
    return _loc_fields(detail.get("errors") if isinstance(detail, dict) else detail)


def _loc_fields(errors: Any) -> list[str]:
    """The field names of pydantic validation errors' `loc` entries, each once."""
    return list(dict.fromkeys(loc[0] for loc in _loc_paths(errors) if loc))


def _loc_paths(errors: Any) -> list[tuple[str, ...]]:
    """The field path of each pydantic validation error's `loc`, without the `body` root
    or list indexes: `("calls", "format")` for `["body", "calls", 0, "format"]`."""
    return [
        tuple(p for p in (err.get("loc") or []) if isinstance(p, str) and p != "body")
        for err in (errors if isinstance(errors, list) else [])
        if isinstance(err, dict)
    ]


# ---------------------------------------------------------------- text probes

REF_RE = re.compile(r"session:[^\s#\]\"']+#\d+")  # a turn's ref: session:<thread_id>#<turn>
MEMORY_KEY_RE = re.compile(r"\[memory:[^/\s\]]+/([^\s\]]+)|\"memory_key\":\s*\"([^\"]+)\"")
CHUNK_ID_RE = re.compile(r"chunk:([^:\s\"]+):\d+")  # a verbatim chunk id names its session


def refs_in(text: str) -> set[str]:
    return set(REF_RE.findall(text))


def memory_keys_in(text: str) -> set[str]:
    return {a or b for a, b in MEMORY_KEY_RE.findall(text)}


def chunk_sessions_in(text: str) -> set[str]:
    return set(CHUNK_ID_RE.findall(text))


def key_kind(key: str) -> str:
    """`chunk`, `summary` or `fact`, from a memory.search hit's key."""
    if key.startswith("chunk:"):
        return "chunk"
    if key.startswith("summary:"):
        return "summary"
    return "fact"


def hit_kinds(op: str, result: Any) -> Counter[str]:
    """Hit kinds of a parsed memory.search result: `chunk` for a verbatim chunk, `summary`
    for a session summary, else `fact`. Empty for any other op."""
    kinds: Counter[str] = Counter()
    if op != "memory.search" or not isinstance(result, dict):
        return kinds
    for hit in result.get("results") or []:
        if not isinstance(hit, dict):
            continue
        key = str(hit.get("memory_key") or "")
        kinds["chunk" if hit.get("source") == "chunk" else key_kind(key)] += 1
    return kinds


# ---------------------------------------------------------------- shipped arms
#
# A shipped arm is Claude Code's Loom surface: the plugin's MCP listing behind Claude
# Code's tool search, and the context the plugin's SessionStart and UserPromptSubmit
# hooks add. Everything Claude Code itself decides (the tool search tool, where the hook
# context and the MCP instructions sit, the request headers, how a tool result is
# rendered, the hooks' environment, how a long hook text is cut) is read from a recording
# of a real Claude Code run, `bench/fixtures/claude_code_request.json`
# (`bench/record_claude_code_request.py`).

REPO = Path(__file__).resolve().parents[1]
FIXTURE_PATH = REPO / "bench" / "fixtures" / "claude_code_request.json"
PLUGIN_ROOT = REPO / "integrations" / "claude-code-plugin"
# Names no tool: whether the model reaches for Loom is what the shipped arms measure.
SHIPPED_SYSTEM_PROMPT = (
    "Answer the user's question in one or two sentences. If you do not know, say that "
    "you do not know."
)
WRITE_REFUSAL = "This session is read-only: nothing was saved."
TOOL_SEARCH_DESCRIPTION_CHARS = 4096  # the part of a description a keyword search reads
EVENT_TIMEOUT_S = {"SessionStart": 600.0, "UserPromptSubmit": 30.0}  # Claude Code's defaults
HOOK_PREVIEW_CHARS = 10_000  # Claude Code shows a longer hook text as a preview
HOOK_PREVIEW_KEPT = 2_000  # the preview's length, ended at a newline past half of it
# Variables Claude Code gave the hooks that the runner leaves out: a secret and process
# handles of the recorded Claude Code process, which no other run can reuse.
HOOK_VARIABLES_LEFT_OUT = frozenset(
    {
        "CLAUDE_CODE_MESSAGING_TOKEN",
        "CLAUDE_CODE_MESSAGING_SOCKET",
        "CLAUDE_CODE_CHILD_NOTES_DIR",
        "CLAUDE_PID",
    }
)
# Fields the shipped dispatcher sets on every call whose op reads them.
SHIPPED_FORCED = ("namespace", "namespace_scope")


@functools.cache
def claude_code() -> dict[str, Any]:
    """The recorded Claude Code request (read once)."""
    data: dict[str, Any] = json.loads(FIXTURE_PATH.read_text())
    return data


def fixture_sha256() -> str:
    return hashlib.sha256(FIXTURE_PATH.read_bytes()).hexdigest()


def anthropic_tools(descriptors: Sequence[Mapping[str, Any]], prefix: str) -> list[dict[str, Any]]:
    """MCP descriptors as Claude Code sends them: the prefixed name, the description, the
    input schema, and `defer_loading` unless the server marks the tool to load upfront."""
    tools = []
    for d in descriptors:
        tool: dict[str, Any] = {
            "name": prefix + str(d["name"]),
            "description": str(d.get("description") or ""),
            "input_schema": d.get("inputSchema") or EMPTY_INPUT_SCHEMA,
        }
        if not (d.get("_meta") or {}).get("anthropic/alwaysLoad"):
            tool["defer_loading"] = True
        tools.append(tool)
    return tools


@dataclass(frozen=True)
class Listing:
    """A shipped arm's Loom tools, in the form Claude Code sends them."""

    tools: list[dict[str, Any]]
    instructions: str = ""  # the initialize result's instructions ("" offline)

    @property
    def tool_hashes(self) -> dict[str, str]:
        """Tool name -> sha256 of the tool: the plan's `listing_tools`."""
        return {
            t["name"]: hashlib.sha256(canonical_json(t).encode()).hexdigest() for t in self.tools
        }

    @property
    def sha256(self) -> str:
        return tools_sha256(self.tools)

    def with_tool(self, op_name: str) -> Listing:
        """The same listing plus one op's listed descriptor, deferred."""
        added = anthropic_tools([listed_descriptor(op_name)], claude_code()["tool_prefix"])
        return Listing([*self.tools, *added], self.instructions)

    def offered(self) -> list[dict[str, Any]]:
        """The tools of the first request: the tool search tool, the tools the server marks
        to load upfront, and Claude Code's placeholder that keeps deferred loading on."""
        request = claude_code()["request"]
        upfront = [t for t in self.tools if not t.get("defer_loading")]
        return [request["tool_search_tool"], *upfront, request["placeholder_tool"]]

    def deferred(self) -> list[dict[str, Any]]:
        """The tools a tool search can load: those the server does not load upfront."""
        return [t for t in self.tools if t.get("defer_loading")]

    def deferred_names(self) -> list[str]:
        return [t["name"] for t in self.deferred()]


def listing_diff(planned: Mapping[str, str], live: Mapping[str, str]) -> str:
    """Which tools moved between two `tool_hashes` maps, "" when they are equal."""
    prefix = claude_code()["tool_prefix"]
    parts = [
        (word, sorted(n.removeprefix(prefix) for n in names))
        for word, names in (
            ("changed", [n for n in planned.keys() & live.keys() if planned[n] != live[n]]),
            ("added", live.keys() - planned.keys()),
            ("removed", planned.keys() - live.keys()),
        )
    ]
    return ", ".join(f"{word} {', '.join(names)}" for word, names in parts if names)


def plugin_descriptors() -> list[dict[str, Any]]:
    """The MCP `tools/list` this checkout's server answers the plugin with, built without a
    server. It reads the server's settings, so it needs the server's env file
    (LOOM_ENV_FILE)."""
    from server.transport.mcp_schemas import set_tool_loading
    from server.transport.mcp_tools import _tools_descriptor

    def build() -> list[dict[str, Any]]:
        set_tool_loading("on-demand")  # a new thread's context: the setting does not leak
        return asyncio.run(_tools_descriptor(schema_profile="plugin", toolset="coding"))

    # A thread of its own, so a caller inside an event loop (a paid run's plan check) can
    # build it too.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(build).result()


def render_listing_offline() -> Listing:
    """The plugin listing as Claude Code would send it, built without a server."""
    return Listing(anthropic_tools(plugin_descriptors(), claude_code()["tool_prefix"]))


def tool_search_result(args: Mapping[str, Any], tools: Sequence[Mapping[str, Any]]) -> ToolOutcome:
    """Claude Code's tool search over the deferred tools. `select:a,b` names tools, with or
    without the MCP prefix; any other query ranks the tools by its words found in the
    name, then in the first 4,096 characters of the description. Found tools come back
    as `tool_reference` blocks and are loaded for the next request; nothing found is the
    recorded no-match text, which Claude Code does not mark as an error."""
    recorded = claude_code()
    prefix = recorded["tool_prefix"]
    query = str(args.get("query") or "").strip()
    by_name = {str(t["name"]): t for t in tools}
    if query.startswith("select:"):
        wanted = [n.strip() for n in query.removeprefix("select:").split(",") if n.strip()]
        hits = [by_name.get(n) or by_name.get(prefix + n) for n in wanted]
        found = [t for t in hits if t]
        kind = "select"
    else:
        words = re.findall(r"\w+", query.lower())

        def score(t: Mapping[str, Any]) -> tuple[int, int]:
            name = str(t["name"]).lower()
            text = str(t.get("description") or "")[:TOOL_SEARCH_DESCRIPTION_CHARS].lower()
            return sum(w in name for w in words), sum(w in text for w in words)

        found = sorted((t for t in tools if any(score(t))), key=score, reverse=True)
        found = found[: _max_results(args.get("max_results"))]
        kind = "keyword"
    trace = {"tool_search": kind, "found": len(found), "loaded": [str(t["name"]) for t in found]}
    if not found:
        return ToolOutcome(recorded["tool_search"]["no_match_text"], is_error=False, trace=trace)
    references = [{"type": "tool_reference", "tool_name": t["name"]} for t in found]
    return ToolOutcome(
        references,
        is_error=False,
        loads=[dict(t) for t in found],
        note=recorded["tool_search"]["loaded_note"],
        trace=trace,
    )


def _max_results(value: Any) -> int:
    schema = claude_code()["request"]["tool_search_tool"]["input_schema"]
    default = int(schema["properties"]["max_results"].get("default", 5))
    try:
        return max(1, int(value)) if value is not None else default
    except (TypeError, ValueError):
        return default


def as_claude_code_json(value: Any) -> str:
    """Compact JSON as Claude Code writes an MCP result for the model: JavaScript's
    `JSON.stringify`, which prints a whole float without its `.0`."""
    return json.dumps(_js_numbers(value), separators=(",", ":"), ensure_ascii=False)


def _js_numbers(value: Any) -> Any:
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e21:
        return int(value)
    if isinstance(value, dict):
        return {k: _js_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_js_numbers(v) for v in value]
    return value


class McpError(Exception):
    """A JSON-RPC error answer."""


def mcp_text(result: Mapping[str, Any]) -> str:
    """The text blocks of an MCP tool result, one a line."""
    return "\n".join(
        str(c.get("text") or "") for c in result.get("content") or [] if c.get("type") == "text"
    )


def mcp_error(op: str, code: str, text: str, trace: dict[str, Any]) -> ToolOutcome:
    """A failed MCP call as the model reads it: the start of `text`, kept with `code` in
    the call's trace."""
    excerpt = text[:ERROR_EXCERPT_CHARS]
    trace.update(error_code=code, excerpt=excerpt)
    return ToolOutcome(excerpt or f"{op or 'call'} failed", is_error=True, op=op, trace=trace)


class McpSession:
    """One MCP connection to the plugin endpoint, opened as Claude Code opens it.
    `endpoint_query` and `headers` mount another client's profile in place of the
    recorded plugin's endpoint query and `x-loom-*` headers."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        token: str,
        *,
        name: str,
        endpoint_query: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.client = client
        recorded = claude_code()["mcp"]
        query = recorded["endpoint_query"] if endpoint_query is None else endpoint_query
        self.url = f"{base_url.rstrip('/')}/mcp" + (f"?{query}" if query else "")
        # The plugin's own headers (its loading header and the tool-call headers).
        self.plugin_headers = (
            {k: v for k, v in recorded["headers"].items() if k.lower().startswith("x-loom-")}
            if headers is None
            else dict(headers)
        )
        self.token = token
        self.name = name  # clientInfo.name: the server reads it as the caller's agent
        self.session_id = ""
        self.instructions = ""
        self._next_id = 0

    async def open(self) -> str:
        """`initialize` (keeping the Mcp-Session-Id) and `notifications/initialized`;
        returns the server's instructions."""
        params = dict(claude_code()["mcp"]["initialize"])
        params["clientInfo"] = {**params["clientInfo"], "name": self.name}
        result = await self.rpc("initialize", params)
        self.instructions = str(result.get("instructions") or "")
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self.instructions

    async def rpc(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        answer = await self._post(
            {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": dict(params)}
        )
        if "error" in answer:
            error = answer["error"] or {}
            raise McpError(f"{error.get('code')}: {error.get('message')}")
        result: dict[str, Any] = answer.get("result") or {}
        return result

    async def list_tools(self) -> list[dict[str, Any]]:
        descriptors: list[dict[str, Any]] = []
        cursor = None
        while True:
            page = await self.rpc("tools/list", {"cursor": cursor} if cursor else {})
            descriptors += page.get("tools") or []
            cursor = page.get("nextCursor")
            if not cursor:
                return descriptors

    async def close(self) -> None:
        """End the session with `DELETE`, as the Streamable HTTP transport lets a client
        do, so the server closes the session's run now instead of when it goes idle."""
        if self.session_id:
            with contextlib.suppress(httpx.HTTPError):
                await self.client.delete(self.url, headers=self._headers(), timeout=30.0)

    def _headers(self) -> dict[str, str]:
        headers = {
            **self.plugin_headers,
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self.token}",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
            headers["MCP-Protocol-Version"] = claude_code()["mcp"]["initialize"]["protocolVersion"]
        return headers

    async def _post(self, message: Mapping[str, Any]) -> dict[str, Any]:
        r = await self.client.post(
            self.url, json=dict(message), headers=self._headers(), timeout=120.0
        )
        r.raise_for_status()
        self.session_id = r.headers.get("mcp-session-id") or self.session_id
        if not r.content:
            return {}
        if r.headers.get("content-type", "").startswith("text/event-stream"):
            data = [line[5:].strip() for line in r.text.splitlines() if line.startswith("data:")]
            return json.loads(data[-1]) if data else {}
        answer: dict[str, Any] = r.json()
        return answer


async def fetch_listing(session: McpSession) -> Listing:
    """The live plugin listing: `initialize`, then every page of `tools/list`."""
    instructions = await session.open()
    tools = anthropic_tools(await session.list_tools(), claude_code()["tool_prefix"])
    return Listing(tools, instructions)


# ---------------------------------------------------------------- ablation switches


@dataclass(frozen=True, slots=True)
class Ablation:
    """A Loom arm with one lever of the read surface off: the switch its dispatcher sets
    on every call it forwards, field by value, whether it refuses a call that fans out on
    the server, whether it replaces each document hit's snippet by the whole record, and
    whether it removes each decision hit's people fields before the model reads the reply.
    A reply whose `ignored_args` names a switched field fails the arm's proof."""

    switch: Mapping[str, Any]
    fanout_guard: bool = False
    whole_records: bool = False
    strip_decision_people: bool = False


# The answer fields the evidence arm asks for, beside those every read always returns.
MINIMAL_FIELDS: Final = ("title", "content")
ABLATIONS: Final[Mapping[str, Ablation]] = {
    "b_rank": Ablation({"search_mode": "lexical"}),
    "b_table": Ablation({"format": "table"}),
    "b_evidence": Ablation({"fields": MINIMAL_FIELDS}),
    "b_snippet": Ablation({}, whole_records=True),
    "b_fanout": Ablation({}, fanout_guard=True),
    "b_decision_fields": Ablation({}, strip_decision_people=True),
}
# The names `fields` takes on each op that keeps answer fields: a search's hit fields and
# a document read's answer fields. A `live.query` call's `fields` names its operation's
# columns, which no switch knows, so it keeps the model's.
ANSWER_FIELDS: Final[Mapping[str, frozenset[str]]] = {
    "search.query": SEARCH_HIT_FIELDS,
    "knowledge.search": KNOWLEDGE_HIT_FIELDS,
    "knowledge.get": wire_names(DocumentAnswer),
}
# The ops each switched field reaches. Every op that takes `search_mode` ranks by it, the
# conversation searches and an ask as well as the read surface's searches. `format` and
# `fields` are the read surface's levers on its searches, live queries and document
# reads alone: a render's `format` or a listing's `fields` is another lever of the same
# name, and any op a field does not reach goes as the model sent it.
SWITCHED_OPS: Final[Mapping[str, frozenset[str]]] = {
    "search_mode": frozenset(
        name
        for name, op in OPERATIONS_BY_NAME.items()
        if "search_mode" in op.input_model.model_fields
    ),
    "format": frozenset({"search.query", "knowledge.search", "live.query"}),
    "fields": frozenset(ANSWER_FIELDS),
}


def switch_value(op_name: str, field: str, value: Any) -> Any:
    """The value a switched `field` takes on a call of `op_name`, None where it is not
    set: `fields` keeps the names the op serves, in order, and is not set on an op that
    serves none of them."""
    if field != "fields":
        return value
    known = ANSWER_FIELDS.get(op_name, frozenset())
    return [name for name in value if name in known] or None


def apply_switch(
    op: Operation, target: Mapping[str, Any], ablation: Ablation, trace: dict[str, Any]
) -> tuple[dict[str, Any], list[tuple[str, ...]]]:
    """`target` with the arm's switch set for a call of `op`, and the path of each field
    it set: `("format",)` at the top level, `("calls", "format")` on each item of
    `calls`. A field is set only on the ops it reaches (`SWITCHED_OPS`) and only where the
    op takes it: on each item of a list the call sends whose item model declares the
    field (each of `live.query`'s `calls`), else at the top level, so `live.query` takes
    `format` there only to page a `handle`. A value the model sent is replaced, and the
    field is listed in trace["switch_overrode"]."""
    switched = dict(target)
    declared = op.input_model.model_fields
    overrode: list[str] = []
    paths: list[tuple[str, ...]] = []

    def put(into: Mapping[str, Any], field: str, value: Any) -> dict[str, Any]:
        if field in into and into[field] != value and field not in overrode:
            overrode.append(field)
        return {**into, field: value}

    for field, wanted in ablation.switch.items():
        value = switch_value(op.name, field, wanted)
        if value is None or op.name not in SWITCHED_OPS[field]:
            continue
        lists = [
            name
            for name, info in declared.items()
            if field in _item_fields(info.annotation) and isinstance(target.get(name), list)
        ]
        for name in lists:
            switched[name] = [
                put(i, field, value) if isinstance(i, dict) else i for i in switched[name]
            ]
            paths.append((name, field))
        if not lists and field in declared:
            switched = put(switched, field, value)
            paths.append((field,))
    if overrode:
        trace["switch_overrode"] = overrode
    return switched, paths


def _item_fields(annotation: Any) -> Collection[str]:
    """The fields of the model a `list[Model]` field holds, optional or not; () for any
    other field."""
    for arg in (annotation, *get_args(annotation)):
        if get_origin(arg) is list:
            (item,) = get_args(arg)
            return (
                item.model_fields if isinstance(item, type) and issubclass(item, BaseModel) else ()
            )
    return ()


# What the fan-out arm's guard answers the model instead of forwarding the call, by op.
FANOUT_REFUSALS: Final[Mapping[str, str]] = {
    "search.query": (
        "Live legs are off in this arm: call loom_query once per source instead of setting live."
    ),
    "knowledge.search": (
        "Live sources are off in this arm: call loom_query once per source instead of "
        "setting live_sources."
    ),
    "live.query": (
        "One call per loom_query in this arm: send `calls` with a single item, one "
        "loom_query per source."
    ),
}


def fanout_refusal(op_name: str, target: Mapping[str, Any]) -> str:
    """The guard's answer to a call that would fan out on the server, '' for one that
    does not: a search that asks for live legs, a document search that names live
    sources, or a live query of more than one call."""
    calls = target.get("calls")
    fans_out = (
        (op_name == "search.query" and bool(target.get("live")))
        or (op_name == "knowledge.search" and bool(target.get("live_sources")))
        or (op_name == "live.query" and isinstance(calls, list) and len(calls) > 1)
    )
    return FANOUT_REFUSALS[op_name] if fans_out else ""


def fanout_off_listing(descriptors: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """`descriptors`, a listing as the server lists it (before a client's prefix, MCP or
    model-tool form), without server-side fan-out: `live` and the deadline of its sources
    (`live_deadline_ms`) removed from the search tool's input schema, its properties and
    `required`, and the live query tool's `calls` capped at one item. Raises ValueError
    when either tool or `live` or `calls` is absent: the arm cannot be built on that
    listing."""
    tools = [copy.deepcopy(dict(d)) for d in descriptors]
    search = _listed_schema(tools, "search.query", "live")
    dropped = ("live", "live_deadline_ms")
    for name in dropped:
        search["properties"].pop(name, None)
    if "required" in search:
        search["required"] = [name for name in search["required"] if name not in dropped]
    _listed_schema(tools, "live.query", "calls")["properties"]["calls"]["maxItems"] = 1
    return tools


# A decision's people fields as a hit serves them: who made it, who owns it and when it is
# due, each with how it is known and the person's address. Who said it is the speaker of
# the hit's quote, which stays.
DECISION_PEOPLE_FIELDS: Final = (
    "decision_maker",
    "decision_maker_basis",
    "decision_maker_address",
    "owner",
    "owner_basis",
    "owner_address",
    "due",
    "due_basis",
)
# Where a reply serves decision rows, which carry no `memory_type`, by op: dotted paths,
# each step into a list read item by item.
DECISION_ROWS: Final[Mapping[str, tuple[str, ...]]] = {
    "decision.precedents": ("precedents",),
    "decision.review_queue": ("rows",),
    "memory.chain": ("seed_decision",),
    "run.get": ("decisions",),
    "code.why": ("runs.decisions",),
    "code.review_brief": ("runs.decisions",),
    "code.catch_up": ("groups.prs.runs.decisions",),
}


def strip_decision_people(op_name: str, structured: dict[str, Any]) -> int:
    """Removes every `DECISION_PEOPLE_FIELDS` name from each decision hit of a reply, in
    place, and returns how many it removed. A decision hit is an object at any depth
    whose `memory_type` is `decision`, or a decision row where the op serves one
    (`DECISION_ROWS`); any other object, a hit's quote and origin included, stays."""
    hits = [o for o in _objects(structured) if o.get("memory_type") == "decision"]
    for path in DECISION_ROWS.get(op_name, ()):
        level = [structured]
        for step in path.split("."):
            level = list(_dicts(o.get(step) for o in level))
        hits += level
    removed = 0
    for hit in hits:
        for name in DECISION_PEOPLE_FIELDS:
            if name in hit:
                del hit[name]
                removed += 1
    return removed


def _dicts(values: Iterable[Any]) -> Iterator[dict[str, Any]]:
    """The objects among `values`, a list read item by item."""
    for value in values:
        if isinstance(value, dict):
            yield value
        elif isinstance(value, list):
            yield from (item for item in value if isinstance(item, dict))


def _objects(value: Any) -> Iterator[dict[str, Any]]:
    """Every object a JSON value holds, itself first."""
    if isinstance(value, dict):
        yield value
        for inner in value.values():
            yield from _objects(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _objects(inner)


# not a setting: a bench guard
SNIPPET_HITS_MAX: Final = 50  # the document hits one call's whole records are read for
# not a setting: a bench guard
SNIPPET_PAGES_MAX: Final = 64  # the pages one whole record is read in
# What a page read's entry keeps of the page's own trace.
PAGE_TRACE_KEYS: Final = ("ignored_args", "error_code", "forced_field_refused")


@dataclass(slots=True)
class WholeRecord:
    """One document as the runner read it, page by page: each page's call id and trace,
    its text and its length as the last page gave them, and why the read stopped short
    ("" for a read that reached the end)."""

    call_ids: list[str]
    pages: list[dict[str, Any]]
    text: str = ""
    body_total: int | None = None
    broken: str = ""


def document_section(op_name: str, structured: dict[str, Any]) -> dict[str, Any] | None:
    """The part of a search answer that holds its document hits: `knowledge.search`'s
    answer, `search.query`'s knowledge section; None for another op or no section."""
    if op_name == "knowledge.search":
        return structured
    section = structured.get("knowledge") if op_name == "search.query" else None
    return section if isinstance(section, dict) else None


def document_hits(section: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The hits of a document section as objects: its `results`, or under `format:
    "table"` one object per row, its cells by column beside the table's `constants`."""
    if not is_table(section):
        results = section.get("results")
        return [h for h in results if isinstance(h, dict)] if isinstance(results, list) else []
    constants = section.get("constants") or {}
    return [
        {**constants, **dict(zip(section["columns"], row, strict=True))} for row in section["rows"]
    ]


def is_table(section: Mapping[str, Any]) -> bool:
    """Whether a section sends its hits as a table (`server.transport.reply_shaping`):
    `columns`, a row of as many cells per hit, and `constants` an object when present."""
    columns, rows = section.get("columns"), section.get("rows")
    return (
        isinstance(columns, list)
        and isinstance(rows, list)
        and isinstance(section.get("constants", {}), dict)
        and all(isinstance(row, list) and len(row) == len(columns) for row in rows)
    )


def _listed_schema(tools: list[dict[str, Any]], op_name: str, prop: str) -> dict[str, Any]:
    """The input schema of `op_name`'s tool in `tools`, which must list `prop`."""
    name = OPERATIONS_BY_NAME[op_name].mcp_tool_name
    for tool in tools:
        schema = tool.get("inputSchema") or tool.get("input_schema") or {}
        if tool.get("name") == name and prop in (schema.get("properties") or {}):
            return schema
    raise ValueError(f"the listing has no {name} that takes {prop}; the fan-out arm needs it")


class McpDispatcher:
    """Serves a shipped arm's Loom calls over MCP, as Claude Code does. Raises only for a
    call id the ledger would not record.

    A write is refused before anything is sent: it would land in the item's namespace and
    change what later arms read. The session's token is the item's own, whose default
    namespace is the item's (`raw_sessions.ItemToken`): `loom_search` drops a `namespace`
    argument and searches the token's default. Every op that reads `namespace` or
    `namespace_scope` also gets the item's namespace and `this`, so a model that names
    another namespace still reads the item's.

    `meta` holds ids a run declares on every call (`prompt_id` and the benchmark ids);
    with it each call also declares its tool_use id as `tool_call_id`, in
    `params._meta.loom`, where the server's ledger reads them; an id outside
    `DECLARED_ID` raises ValueError. Without it a call goes as Claude Code sends it.
    A reply's `ignored_args` are kept in the call's trace.

    `ablation` sets its switch on every call over the forced fields, which the switched
    fields join, and its fan-out guard answers a call that would fan out without sending
    it (trace `guard_refused`). With `whole_records`, each document hit's content is the
    whole record, in a list of hits or a table's rows alike, each record read once page
    by page through `knowledge.get` and its `next` under the ids
    `<tool_use id>.x<k>.p<n>`, `k` the record's number: the trace lists each page
    (`sub_calls`) and each record with the hits it served (`expanded`), and a read that
    crosses a bound or fails names why in `expansion_broken`, leaving the answer as
    served. With `strip_decision_people`, each decision hit of a reply loses its people
    fields before the model reads it, and the trace counts them (`fields_removed`)."""

    def __init__(
        self,
        session: McpSession,
        *,
        namespace: str,
        meta: Mapping[str, str] | None = None,
        ablation: Ablation | None = None,
    ) -> None:
        self.session = session
        self.namespace = namespace
        self.meta = dict(meta or {})
        self.ablation = ablation
        self.writes_refused = 0

    async def call(self, name: str, args: dict[str, Any], *, call_id: str = "") -> ToolOutcome:
        started = time.perf_counter()
        outcome, structured = await self._send(
            name.removeprefix(claude_code()["tool_prefix"]), args, call_id
        )
        ablation = self.ablation
        if ablation is None or outcome.is_error or not isinstance(structured, dict):
            return outcome
        if ablation.strip_decision_people and (
            removed := strip_decision_people(outcome.op, structured)
        ):
            outcome.trace["fields_removed"] = removed
            outcome.text = as_claude_code_json(structured)
        section = document_section(outcome.op, structured) if ablation.whole_records else None
        if section is None:
            return outcome
        hits = document_hits(section)
        if await self._whole_records(hits, call_id, outcome.trace, started):
            if is_table(section):
                # The whole records tabulated again, as the server tabulates a hit list.
                section.update(tabulate_items({"results": hits}, ["results"]))
            outcome.text = as_claude_code_json(structured)
        return outcome

    async def _whole_records(
        self, hits: list[dict[str, Any]], call_id: str, trace: dict[str, Any], started: float
    ) -> bool:
        """Replaces the content of each hit that names a record by the whole record, and
        drops the `next` and `snippet_truncated` that pointed at the rest. Each record is
        read once, however many hits name it, and the records are read together, so the
        call waits for the longest one. False when no hit names a record, or, with the
        reason in trace["expansion_broken"], when a bound or a page read stops it."""
        served: dict[str, list[int]] = {}
        for k, hit in enumerate(hits, 1):
            if isinstance(uri := hit.get("source_uri"), str):
                served.setdefault(uri, []).append(k)
        if not served:
            return False
        if sum(map(len, served.values())) > SNIPPET_HITS_MAX:
            trace["expansion_broken"] = "expansion bound"
            return False
        reads = await asyncio.gather(
            *(self._read_whole(uri, f"{call_id}.x{n}", started) for n, uri in enumerate(served, 1))
        )
        trace.setdefault("sub_calls", []).extend(page for read in reads for page in read.pages)
        if broken := next((read.broken for read in reads if read.broken), ""):
            trace["expansion_broken"] = broken
            return False
        records = []
        for n, ((uri, positions), read) in enumerate(zip(served.items(), reads, strict=True), 1):
            for k in positions:
                hit = hits[k - 1]
                hit["content"] = read.text
                hit.pop("next", None)
                hit.pop("snippet_truncated", None)
            records.append(
                {
                    "k": n,
                    "source_uri": uri,
                    "hits": positions,
                    "call_ids": read.call_ids,
                    "chars": len(read.text),
                    "body_total": read.body_total,
                    "pages": len(read.call_ids),
                }
            )
        trace["expanded"] = records
        return True

    async def _read_whole(self, source_uri: str, prefix: str, started: float) -> WholeRecord:
        """One document read page by page through `knowledge.get` and its `next`, each page
        declared as `<prefix>.p<n>`."""
        read = WholeRecord([], [])
        parts: list[str] = []
        tool = OPERATIONS_BY_NAME["knowledge.get"].mcp_tool_name
        args: dict[str, Any] = {"source_uri": source_uri}
        while True:
            page_id = f"{prefix}.p{len(read.call_ids) + 1}"
            read.call_ids.append(page_id)
            begun = time.perf_counter()
            page, got = await self._send(tool, args, page_id)
            ended = time.perf_counter()
            read.pages.append(
                {
                    "tool_call_id": page_id,
                    "tool": tool,
                    "op": page.op,
                    "latency_ms": round((ended - begun) * 1000),
                    "end_ms": round((ended - started) * 1000),
                    "is_error": page.is_error,
                    **{key: page.trace[key] for key in PAGE_TRACE_KEYS if key in page.trace},
                }
            )
            if page.is_error or not isinstance(got, dict):
                read.broken = "a page read failed"
                return read
            parts.append(str(got.get("content") or ""))
            if got.get("complete") is True:
                read.text, read.body_total = "".join(parts), got.get("body_total")
                return read
            after = (got.get("cut") or {}).get("next")
            if not isinstance(after, dict) or not isinstance(after.get("arguments"), dict):
                read.broken = "no next before complete"
                return read
            if len(read.call_ids) == SNIPPET_PAGES_MAX:
                read.broken = "expansion bound"
                return read
            tool, args = str(after.get("tool") or ""), after["arguments"]

    async def _send(self, tool: str, args: dict[str, Any], call_id: str) -> tuple[ToolOutcome, Any]:
        """One `tools/call` of an unprefixed tool, and the reply's structured content
        (None for none or an error)."""
        op, target = op_of({"params": {"name": tool, "arguments": args}})
        op_name = op.name if op else ""
        trace: dict[str, Any] = {}
        if op is not None and not op.read_only:
            self.writes_refused += 1
            trace["write_refused"] = True
            return ToolOutcome(WRITE_REFUSAL, is_error=True, op=op_name, trace=trace), None
        sent = dict(args)
        forced: list[tuple[str, ...]] = []
        # The server reads an empty `arguments` as none; a `loom_op` whose `arguments` is
        # any other non-object goes as sent, and the server refuses it.
        target = target or {}
        guarded = self.ablation is not None and self.ablation.fanout_guard
        if guarded and isinstance(target, dict) and (refusal := fanout_refusal(op_name, target)):
            trace["guard_refused"] = True
            return ToolOutcome(refusal, is_error=True, op=op_name, trace=trace), None
        if op is not None and isinstance(target, dict):
            arguments = self._forced(op, target, trace)
            forced = [(f,) for f in SHIPPED_FORCED if f in op.input_model.model_fields]
            if self.ablation is not None:
                arguments, switched = apply_switch(op, arguments, self.ablation, trace)
                forced += switched
            if tool == "loom_op":
                sent["arguments"] = arguments
            else:
                sent = arguments
        params: dict[str, Any] = {"name": tool, "arguments": sent}
        if self.meta:
            if not DECLARED_ID.fullmatch(call_id):
                raise ValueError(f"tool call id {call_id!r} is one the ledger would not record")
            params["_meta"] = {"loom": {**self.meta, "tool_call_id": call_id}}
        try:
            result = await self.session.rpc("tools/call", params)
        except McpError as e:
            return mcp_error(op_name, "jsonrpc", str(e), trace), None
        except httpx.HTTPStatusError as e:
            return mcp_error(op_name, str(e.response.status_code), e.response.text, trace), None
        except (httpx.HTTPError, ValueError) as e:
            return mcp_error(op_name, "transport", f"{type(e).__name__}: {e}", trace), None
        structured = result.get("structuredContent")
        ignored = structured.get("ignored_args") if isinstance(structured, dict) else None
        if isinstance(ignored, list) and ignored:
            trace["ignored_args"] = [str(a) for a in ignored]
        if result.get("isError") or structured is None:
            text = mcp_text(result)
            if result.get("isError"):
                # A validation refusal names its fields; one the dispatcher forced, at
                # the top level or on each item of a list, is the harness's fault, never
                # the model's.
                errors = structured.get("errors") if isinstance(structured, dict) else None
                trace["refused_fields"] = _loc_fields(errors)
                trace["forced_field_refused"] = any(
                    loc[: len(path)] == path for loc in _loc_paths(errors) for path in forced
                )
                return mcp_error(op_name, "isError", text, trace), None
            return ToolOutcome(text, is_error=False, op=op_name, trace=trace), None
        outcome = ToolOutcome(
            as_claude_code_json(structured), is_error=False, op=op_name, trace=trace
        )
        return outcome, structured

    def _forced(self, op: Any, target: Mapping[str, Any], trace: dict[str, Any]) -> dict[str, Any]:
        fields = op.input_model.model_fields
        forced = dict(target)
        if "namespace" in fields:
            if target.get("namespace") not in (None, self.namespace):
                trace["namespace_overridden"] = True
            forced["namespace"] = self.namespace
        if "namespace_scope" in fields:
            forced["namespace_scope"] = "this"
        return forced


class SearchedDispatcher:
    """A client's tool search: `ToolSearch` is answered here over the `deferred` tools,
    every other call goes to `inner` (Loom over MCP for a shipped arm)."""

    def __init__(self, inner: Dispatcher, deferred: Sequence[Mapping[str, Any]]) -> None:
        self.inner = inner
        self.deferred = list(deferred)

    async def call(self, name: str, args: dict[str, Any], *, call_id: str = "") -> ToolOutcome:
        if name == TOOL_SEARCH:
            return tool_search_result(args, self.deferred)
        return await self.inner.call(name, args, call_id=call_id)


# ---------------------------------------------------------------- replayed arms

# What a call the recordings lack answers: the call fails, and its trial is a broken run.
RECORDING_MISS: Final = (
    "Recording miss: this request was not recorded at the snapshot; the call fails."
)
RECORDED_ERROR_KINDS: Final = ("", "quota", "upstream")


@dataclass(frozen=True, slots=True)
class SystemTool:
    """One of a cohort's per-system tools, as its model sees it."""

    system: str
    kind: str  # read, write, or lookup (a read before a write)
    tool: dict[str, Any]  # {name, description, input_schema}

    @property
    def name(self) -> str:
        return str(self.tool["name"])


class RecordingError(ValueError):
    """A recordings file that cannot serve a replay; names the file, the line and the tool."""


@dataclass(frozen=True, slots=True)
class Recording:
    tool: str
    args: dict[str, Any]
    text: str
    is_error: bool = False
    error_kind: str = ""  # RECORDED_ERROR_KINDS: an upstream error replayed as recorded
    latency_ms: int = 0  # replayed: the call takes as long as it did at the snapshot


def normalized_args(args: Any) -> Any:
    """Arguments as recordings key them: None values and empty strings dropped at every
    level, strings NFC-normalised and stripped; key order is canonical JSON's."""
    if isinstance(args, Mapping):
        pairs = ((str(k), normalized_args(v)) for k, v in args.items())
        return {k: v for k, v in pairs if v is not None and v != ""}
    if isinstance(args, list | tuple):
        values = (normalized_args(v) for v in args)
        return [v for v in values if v is not None and v != ""]
    if isinstance(args, str):
        return unicodedata.normalize("NFC", args).strip()
    return args


def recording_key(tool: str, args: Mapping[str, Any]) -> str:
    return hashlib.sha256(f"{tool}\n{canonical_json(normalized_args(args))}".encode()).hexdigest()


def load_recordings(path: Path, *, tools: Collection[str]) -> dict[str, Recording]:
    """Recording key -> Recording, from JSONL rows `{tool, args, text, is_error?,
    error_kind?, latency_ms?}`. A tool outside `tools`, a bad row, or two rows of one
    request with different results raise RecordingError: one snapshot answers each
    request once. Rows of one request with one result collapse into the first."""
    where = f"recordings: {path.name}"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as e:
        raise RecordingError(f"{where}: {e.strerror or e}") from e
    recordings: dict[str, Recording] = {}
    first_line: dict[str, int] = {}
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        rec = _recording(line, f"{where}: line {n}", tools)
        key = recording_key(rec.tool, rec.args)
        held = recordings.get(key)
        if held is None:
            recordings[key], first_line[key] = rec, n
        elif (held.text, held.is_error, held.error_kind) != (
            rec.text,
            rec.is_error,
            rec.error_kind,
        ):
            raise RecordingError(
                f"{where}: lines {first_line[key]} and {n}: tool {rec.tool} answers one "
                "request with two results; one snapshot answers each request once"
            )
    return recordings


def _recording(line: str, where: str, tools: Collection[str]) -> Recording:
    try:
        row = json.loads(line)
    except ValueError as e:
        raise RecordingError(f"{where}: not JSON") from e
    if not isinstance(row, dict):
        raise RecordingError(f"{where}: not a JSON object")
    tool, args, text = row.get("tool"), row.get("args", {}), row.get("text")
    if not isinstance(tool, str) or tool not in tools:
        raise RecordingError(f"{where}: tool {tool} is not one of the cohort's per-system tools")
    if not isinstance(args, dict) or not isinstance(text, str):
        raise RecordingError(f"{where}: tool {tool}: args is not an object or text not a string")
    is_error, error_kind = row.get("is_error", False), row.get("error_kind", "")
    latency_ms = row.get("latency_ms", 0)
    if (
        not isinstance(is_error, bool)
        or error_kind not in RECORDED_ERROR_KINDS
        or isinstance(latency_ms, bool)
        or not isinstance(latency_ms, int)
        or latency_ms < 0
    ):
        kinds = ", ".join(map(repr, RECORDED_ERROR_KINDS))
        raise RecordingError(
            f"{where}: tool {tool}: is_error (true or false), error_kind ({kinds}) or "
            "latency_ms (whole ms) is malformed"
        )
    return Recording(tool, args, text, is_error or bool(error_kind), error_kind, latency_ms)


class RecordedDispatcher:
    """Serves per-system tools from recordings keyed by the normalised request. Never
    raises: a request with no recording answers RECORDING_MISS as an error, marked
    `recording_miss` in its trace, which makes the trial a broken run. Holds nothing per
    trial, so one serves a cohort's every trial."""

    def __init__(
        self,
        recordings: Mapping[str, Recording],
        *,
        tools: Mapping[str, SystemTool],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.recordings = recordings
        self.tools = tools
        self.sleep = sleep

    async def call(self, name: str, args: dict[str, Any], *, call_id: str = "") -> ToolOutcome:
        spec = self.tools.get(name)
        if spec is None:
            return ToolOutcome(f"Unknown tool: {name}", is_error=True)
        trace: dict[str, Any] = {"system": spec.system, "kind": spec.kind}
        rec = self.recordings.get(recording_key(name, args))
        if rec is None:
            return ToolOutcome(
                RECORDING_MISS, is_error=True, trace={**trace, "recording_miss": True}
            )
        await self.sleep(rec.latency_ms / 1000)
        trace.update(recorded_latency_ms=rec.latency_ms, error_kind=rec.error_kind)
        return ToolOutcome(rec.text, is_error=rec.is_error, trace=trace)


def context_message(*, primer: str, listing: Listing, recall: str) -> dict[str, Any]:
    """The message Claude Code sends after the question, with only its Loom parts (the
    SessionStart context, the deferred tool names, the MCP instructions and the
    UserPromptSubmit context) in the recorded order and wrapping; an empty part is left
    out, as Claude Code leaves out a hook that printed nothing."""
    recorded = claude_code()["context_message"]
    deferred = next(s for s in recorded["sections"] if s["kind"] == "deferred_tools")
    texts = {
        "session_start": primer,
        # Claude Code lists the deferred tools by name, in sorted order.
        "deferred_tools": deferred["joiner"].join(sorted(listing.deferred_names())),
        "mcp_instructions": listing.instructions,
        "prompt_submit": recall,
    }
    parts = [
        s["prefix"] + texts[s["kind"]]
        for s in recorded["sections"]
        if s["kind"] in texts and texts[s["kind"]]
    ]
    return {
        "role": recorded["role"],
        "content": [{"type": "text", "text": recorded["joiner"].join(parts)}],
    }


# ---------------------------------------------------------------- hook runner


@dataclass(frozen=True)
class HookEnv:
    home: Path  # a fresh, empty developer machine per question
    base_url: str
    token: str
    org: str
    namespace: str
    agent: str  # the harness's writer label (LOOM_AGENT)
    session_id: str

    @property
    def work(self) -> Path:
        """The project folder Claude Code runs in; its name is the primer's project."""
        return self.home / "work"


@dataclass
class HookOutput:
    text: str = ""
    ms: int = 0
    timed_out: bool = False
    previewed: bool = False  # longer than Claude Code shows whole (HOOK_PREVIEW_CHARS)


def fresh_home(root: Path, name: str) -> Path:
    home = root / name
    shutil.rmtree(home, ignore_errors=True)
    for folder in (home / "work", home / "tmp"):
        folder.mkdir(parents=True)
    return home


def hook_commands(event: str) -> list[tuple[list[str], float]]:
    """The command lines `hooks/hooks.json` registers for `event`, read now, so a hook the
    plugin adds reaches the bench unchanged; each with its timeout."""
    spec = json.loads((PLUGIN_ROOT / "hooks" / "hooks.json").read_text())
    commands = []
    for entry in spec["hooks"].get(event, []):
        for hook in entry["hooks"]:
            argv = (
                [hook["command"], *hook["args"]]
                if "args" in hook
                else ["sh", "-c", hook["command"]]
            )
            argv = [a.replace("${CLAUDE_PLUGIN_ROOT}", str(PLUGIN_ROOT)) for a in argv]
            commands.append((argv, float(hook.get("timeout") or EVENT_TIMEOUT_S[event])))
    return commands


def hook_variables(env: HookEnv, event: str) -> dict[str, str]:
    """What the hooks of `event` start with: the variables Claude Code gave them in the
    recording (paths moved into this home, the session id replaced), then the bench's
    own. Nothing else: in particular no Anthropic key."""
    fill = {
        "<home>": str(env.home),
        "<plugin_root>": str(PLUGIN_ROOT),
        "<session_id>": env.session_id,
    }
    variables = {}
    for name, value in claude_code()["hooks"][event]["values"].items():
        for marker, real in fill.items():
            value = value.replace(marker, real)
        variables[name] = value
        if value.startswith(str(env.home)):  # Claude Code creates these before a hook runs
            folder = Path(value).parent if name.endswith("_FILE") else Path(value)
            folder.mkdir(parents=True, exist_ok=True)
    return {
        **variables,
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(env.home),
        "TMPDIR": str(env.home / "tmp"),
        "LOOM_BASE_URL": env.base_url,
        "LOOM_API_KEY": env.token,
        "LOOM_ORG": env.org,
        "LOOM_NAMESPACE": env.namespace,
        "LOOM_AGENT": env.agent,
        "LOOM_CLIENT": "claude-code",
        "LOOM_RUN_LEDGER": "off",  # the run ledger hook writes; off, it does nothing
    }


def hook_text(stdout: str) -> str:
    """The context a hook's stdout adds: `hookSpecificOutput.additionalContext` of a JSON
    answer (a `systemMessage` is shown to the person, never to the model), else the text."""
    text = stdout.strip()
    try:
        answer = json.loads(text)
    except ValueError:
        return text
    if not isinstance(answer, dict):
        return text
    return str((answer.get("hookSpecificOutput") or {}).get("additionalContext") or "")


async def run_event(
    env: HookEnv, event: str, payload: Mapping[str, Any], sem: asyncio.Semaphore
) -> HookOutput:
    """Run every hook registered for `event` side by side, as Claude Code does, and join
    their texts in registration order. A hook past its timeout is killed and adds nothing."""
    variables = hook_variables(env, event)
    body = json.dumps({"session_id": env.session_id, "cwd": str(env.work), **payload}).encode()
    start = time.perf_counter()
    async with sem:
        outs = await asyncio.gather(
            *(
                _run_hook(argv, timeout, variables, env.work, body)
                for argv, timeout in hook_commands(event)
            )
        )
    texts = [t for t, _ in outs if t]
    return HookOutput(
        text="\n".join(hook_preview(t, env, event) for t in texts),
        ms=round((time.perf_counter() - start) * 1000),
        timed_out=any(late for _, late in outs),
        previewed=any(len(t) > HOOK_PREVIEW_CHARS for t in texts),
    )


def hook_preview(text: str, env: HookEnv, event: str) -> str:
    """One hook's text as Claude Code shows it: whole up to HOOK_PREVIEW_CHARS, else the
    recorded pointer to the file it saved the text in, then the text's first
    HOOK_PREVIEW_KEPT characters, ended at the last newline when that is past half."""
    if len(text) <= HOOK_PREVIEW_CHARS:
        return text
    recorded = claude_code()["hook_preview"]
    kept = text[:HOOK_PREVIEW_KEPT]
    newline = kept.rfind("\n")
    if newline > HOOK_PREVIEW_KEPT // 2:
        kept = kept[:newline]
    fill = {
        "<size>": f"{len(text) / 1024:.1f}KB",
        "<home>": str(env.home),
        "<project>": re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(env.work)),
        "<session_id>": env.session_id,
        "<event>": event,
    }
    head = str(recorded["head"])
    for marker, real in fill.items():
        head = head.replace(marker, real)
    return f"{head}{kept}{recorded['closing']}"


async def _run_hook(
    argv: list[str], limit_s: float, variables: Mapping[str, str], cwd: Path, body: bytes
) -> tuple[str, bool]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=dict(variables),
        cwd=cwd,
        start_new_session=True,  # its own process group, so a timeout ends its children too
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(body), limit_s)
    except TimeoutError:
        # A child still holding stdout would keep the wait open: end the whole group.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        return "", True
    return hook_text(out.decode("utf-8", "replace")), False
