"""ClickHouse Loom as a Semantic Kernel plugin.

``loom_plugin`` returns a ``KernelPlugin`` named ``Loom``. Its kernel functions are
the memory verbs from ``loom.tools.AgentTools``, a document search over
``knowledge.search``, and, when ``code_namespace`` is set, the code index tool
``loom_code_lookup``. Add the plugin to a kernel or pass it as ``plugins`` on a
``ChatCompletionAgent``::

    from semantic_kernel.agents import ChatCompletionAgent

    from loom import Agent
    from loom.integrations.semantic_kernel import loom_plugin

    async with Agent(org="acme", namespace="support") as loom_agent:
        plugin = loom_plugin(loom_agent, user_id="alice", code_namespace="repo")
        assistant = ChatCompletionAgent(
            service=service,
            name="helper",
            plugins=[plugin],
        )

Semantic Kernel's vector store keeps records the caller writes and searches them
by a vector the caller computed. ClickHouse Loom embeds on the server and answers
memory, documents and the code index through its own operations, so the adapter is
the kernel plugin an agent calls as tools. Install with
``pip install 'clickhouse-loom[semantic-kernel]'``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from inspect import Parameter, Signature
from typing import TYPE_CHECKING, Annotated, Any

from loom.errors import LoomError
from loom.integrations._stale_signal import stale_signal
from loom.knowledge import SearchHit, search_body, search_hits
from loom.sync import SyncAgent
from loom.tools import LOOM_TOOL_SPECS, AgentTools, ToolSource, framework_tools

if TYPE_CHECKING:
    from loom.agent import Agent

try:
    from semantic_kernel.functions import KernelFunctionFromMethod, KernelPlugin, kernel_function
    from semantic_kernel.functions.kernel_function import KernelFunction
except ImportError as e:
    raise ImportError(
        "loom.integrations.semantic_kernel needs semantic-kernel: "
        "pip install 'clickhouse-loom[semantic-kernel]'"
    ) from e

_PLUGIN = "Loom"
_DOCUMENT = "loom_search_documents"
_MEMORY = frozenset(spec["name"] for spec in LOOM_TOOL_SPECS) | {"loom_update"}
DOCUMENT_SPEC: dict[str, Any] = {
    "name": _DOCUMENT,
    "description": (
        "Search stored documents. Returns matching passages with their source, so you can "
        "cite them. A result too long to return leaves out its lowest-ranked passages and "
        "counts them in omitted. A passage with code_state or stale_note may no longer "
        "match the code it describes."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "What you want to find, as a question or phrase",
            },
            "top_k": {
                "type": "integer",
                "description": "How many passages to return (default 5)",
                "minimum": 1,
                "maximum": 20,
            },
        },
        "required": ["query"],
        "additionalProperties": False,
    },
}


class _Searches:
    """Document search bound to one agent and scope, capped like the memory tools."""

    def __init__(
        self,
        agent: Agent,
        user_id: str | None,
        session_id: str | None,
        run_id: str | None,
        limit: int,
    ) -> None:
        self._agent = agent
        self._user_id = user_id
        self._session_id = session_id
        self._run_id = run_id
        self._limit = limit

    async def search_documents(self, arguments: Mapping[str, Any]) -> str:
        query = arguments.get("query")
        if not isinstance(query, str) or not query:
            raise LoomError("tool argument query is required and must be a non-empty string")
        sent = search_body(query, top_k=_top_k(arguments.get("top_k", 5)))
        answer = await self._agent.call(
            "knowledge.search",
            sent,
            user_id=self._user_id,
            session_id=self._session_id,
            run_id=self._run_id,
        )
        documents = [_document(hit, self._agent.namespace) for hit in search_hits(sent, answer)]
        return _fit({"documents": documents}, self._limit)


class _Offered:
    """Memory tools plus the document search, under one execute."""

    def __init__(self, source: ToolSource, documents: _Searches | None) -> None:
        self._source = source
        self._documents = documents

    def definitions(self) -> list[dict[str, Any]]:
        specs = list(self._source.definitions())
        if self._documents is not None:
            specs.append(DOCUMENT_SPEC)
        return specs

    async def execute(self, name: str, arguments: Mapping[str, Any]) -> str:
        if self._documents is not None and name == _DOCUMENT:
            return await self._documents.search_documents(arguments)
        return await self._source.execute(name, arguments)


def loom_plugin(
    agent: Agent,
    *,
    user_id: str | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
    code_namespace: str | None = None,
    only: Iterable[str] | None = None,
    max_result_chars: int | None = None,
    tools: ToolSource | None = None,
) -> KernelPlugin:
    """A ``KernelPlugin`` of ClickHouse Loom tools for one agent and scope.

    ``user_id``, ``session_id`` and ``run_id`` bind every call. ``only`` keeps a
    subset (``loom_update`` is offered only when named, and needs a real ``user_id``).
    ``max_result_chars`` (8,000 by default) caps each result. ``code_namespace`` adds
    ``loom_code_lookup`` for that indexed repository. ``tools`` replaces the verbs
    with a loaded toolset and rejects a scope or limit beside it, including
    ``code_namespace``. A ``SyncAgent`` is refused: the functions await the agent.
    """
    if isinstance(agent, SyncAgent):
        raise TypeError("loom_plugin needs a loom.Agent: its tools await the agent's calls")
    if tools is not None and code_namespace is not None:
        raise LoomError(
            "code_namespace applies to Loom's code lookup; tools carries its own scope and limits"
        )
    chosen = None if only is None else list(only)
    documents: _Searches | None = None
    if tools is None:
        memory = AgentTools(
            agent,
            user_id=user_id,
            session_id=session_id,
            run_id=run_id,
            only=_without_documents(chosen),
            max_result_chars=max_result_chars,
            code_namespace=code_namespace,
        )
        if chosen is None or _DOCUMENT in chosen:
            documents = _Searches(agent, user_id, session_id, run_id, memory.max_result_chars)
        source: ToolSource = memory
    else:
        source = framework_tools(
            agent,
            user_id=user_id,
            session_id=session_id,
            run_id=run_id,
            only=chosen,
            max_result_chars=max_result_chars,
            tools=tools,
        )
    offered = _Offered(source, documents)
    specs = offered.definitions()
    return KernelPlugin(
        name=_PLUGIN,
        description=_description(str(spec["name"]) for spec in specs),
        functions=[_function(offered, spec) for spec in specs],
    )


def _without_documents(only: list[str] | None) -> list[str] | None:
    if only is None:
        return None
    return [name for name in only if name != _DOCUMENT]


def _description(names: Iterable[str]) -> str:
    held = set(names)
    pieces: list[str] = []
    if held & _MEMORY:
        pieces.append("memory")
    if _DOCUMENT in held:
        pieces.append("document search")
    if "loom_code_lookup" in held:
        pieces.append("the code index")
    if not pieces:
        return "ClickHouse Loom tools."
    if len(pieces) == 1:
        return f"ClickHouse Loom {pieces[0]}."
    return f"ClickHouse Loom {', '.join(pieces[:-1])} and {pieces[-1]}."


def _function(offered: _Offered, spec: Mapping[str, Any]) -> KernelFunction:
    name = str(spec["name"])

    async def run(**arguments: Any) -> str:
        try:
            return await offered.execute(name, arguments)
        except LoomError as exc:
            return f"{name} failed: {exc}"

    run.__name__ = name
    run.__signature__ = _signature(spec)  # type: ignore[attr-defined]
    marked = kernel_function(name=name, description=str(spec["description"]))(run)
    return KernelFunctionFromMethod(method=marked, plugin_name=_PLUGIN)


def _signature(spec: Mapping[str, Any]) -> Signature:
    schema = spec["parameters"]
    required = set(schema.get("required") or [])
    return Signature(
        [
            Parameter(
                name,
                Parameter.KEYWORD_ONLY,
                default=Parameter.empty if name in required else None,
                annotation=_annotation(prop),
            )
            for name, prop in schema["properties"].items()
        ],
        return_annotation=str,
    )


def _annotation(prop: Mapping[str, Any]) -> Any:
    description = str(prop.get("description") or "")
    return Annotated[_py_type(prop), description, {"schema_data": dict(prop)}]


def _py_type(prop: Mapping[str, Any]) -> Any:
    kind = prop.get("type")
    if kind == "integer":
        return int
    if kind == "number":
        return float
    if kind == "boolean":
        return bool
    if kind == "array":
        items = prop.get("items") or {}
        if isinstance(items, Mapping) and items.get("type") == "integer":
            return list[int]
        return list[str]
    return str


def _top_k(value: object) -> int:
    if value in (None, ""):
        value = 5
    number: object = value
    if isinstance(value, str) and value.strip():
        try:
            number = float(value)
        except ValueError:
            number = value
    if isinstance(number, float) and number.is_integer():
        number = int(number)
    if isinstance(number, bool) or not isinstance(number, int):
        shown = json.dumps(value, default=str)
        raise LoomError(f"tool argument top_k must be an integer, got {shown}")
    bounds = DOCUMENT_SPEC["parameters"]["properties"]["top_k"]
    lo, hi = bounds["minimum"], bounds["maximum"]
    if number < lo or number > hi:
        raise LoomError(f"tool argument top_k must be within {lo}..{hi}, got {number}")
    return number


def _document(hit: SearchHit, namespace: str) -> dict[str, Any]:
    source_namespace = hit.namespace or namespace
    row: dict[str, Any] = {
        "source": f"{source_namespace}/{hit.source_uri}#{hit.chunk_idx}",
        "content": hit.content,
        "similarity": round(float(hit.similarity or 0.0), 4),
    }
    if hit.section:
        row["section"] = hit.section
    if hit.namespace:
        row["namespace"] = hit.namespace
    if hit.tags:
        row["tags"] = list(hit.tags)
    row.update(stale_signal(hit))
    return row


def _fit(payload: dict[str, Any], limit: int) -> str:
    documents = payload["documents"]
    omitted = 0

    def dump() -> str:
        body = payload if omitted == 0 else {**payload, "omitted": omitted}
        return json.dumps(body, ensure_ascii=False, default=str, separators=(",", ":"))

    text = dump()
    while documents and len(text) > limit:
        documents.pop()
        omitted += 1
        text = dump()
    if len(text) <= limit:
        return text
    return json.dumps({"insufficient": True, "reason": "max_result_chars"}, separators=(",", ":"))
