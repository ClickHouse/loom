"""The tools an agent arm offers and how its calls reach Loom.

An isolated arm offers a fixed set of Loom ops as Anthropic tools. Each tool is built
from the descriptor the MCP listing serves for the op, so the model reads what an MCP
client reads, minus the fields the harness fills on every call. `HttpDispatcher` serves
the calls over HTTP with those fields forced, and renders each result as the MCP
transport renders it for a model (the lean shape), so an arm sees what an MCP client
sees. A tool outside the arm is refused before anything is sent.

The text probes at the end read refs, memory keys and chunk ids out of the text the
model read; the treatment proofs and the decomposition count them.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import httpx

from bench._gate import measurement_fields
from bench._http import apost
from bench.agent_loop import ToolOutcome
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport.lean_results import keep_coverage, mcp_op_result
from server.transport.mcp_op import _purpose
from server.transport.mcp_schemas import (
    _shape_schema,
    _strip_blob_fields_from_knowledge,
    _strip_org_from_input_schema,
    compact_descriptor,
    model_schema,
    strip_model_docstring,
)
from server.transport.mcp_tools import _curated_description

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

# Characters of a failed call's body kept in its trace and shown to the model.
ERROR_EXCERPT_CHARS = 400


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


def forced_args(op: str, observation_date: str, *, credit: bool = False) -> dict[str, Any]:
    """The arguments the harness sends on every call of `op`, over the model's own."""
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

    async def call(self, name: str, args: dict[str, Any]) -> ToolOutcome:
        op = self.allowed.get(name)
        if op is None:
            return ToolOutcome(f"Unknown tool: {name}", is_error=True)
        forced = forced_args(op, self.observation_date, credit=self.credit)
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


def _refused_fields(response: httpx.Response) -> list[str]:
    """The body field names of a 422's `loc` entries, in Loom's shape
    ({"detail": {"errors": [{"loc": [...]}]}}) or FastAPI's ({"detail": [{"loc": [...]}]})."""
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return []
    errors = detail.get("errors") if isinstance(detail, dict) else detail
    fields = []
    for err in errors if isinstance(errors, list) else []:
        loc = [p for p in (err.get("loc") or []) if isinstance(p, str) and p != "body"]
        if loc and loc[0] not in fields:
            fields.append(loc[0])
    return fields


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
