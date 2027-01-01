"""The reads a client makes on its own: every framework recall callback and knowledge reader
of the Python SDK posts through `Agent.automatic_read`, which sends the client's
`automatic_per_item` as `include_per_item` and `X-Loom-Read: automatic`, and a knowledge
reader whose answer left out per-item documents the caller may read warns once per process.

The scan reads each callback's source with the methods of its class it reaches: a callback
that read through a typed client method (`agent.memory.search`) or a plain `call` would
send no mark and be served as a deliberate read. Every other content read of the
integrations is classified in `NOT_AUTOMATIC`, so a new one fails until it is."""

from __future__ import annotations

import ast
import asyncio
import json
import warnings
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import Agent, Datapack, LoomError, LoomPerItemWarning, SyncAgent, per_item
from loom.knowledge import search_body, search_hits
from loom.memory import recall_body
from loom.ops import OPS

from server.core.per_item_scope import CensusClass
from server.operations.content import CENSUS
from tests.unit._sdk_scan import Function, functions, methods_of, reader

ROOT = Path(__file__).resolve().parents[2]
INTEGRATIONS = ROOT / "sdk/python/loom/integrations"

# Every recall callback and knowledge reader: (module, class, methods, the ops it reads).
CALLBACKS: list[tuple[str, str, tuple[str, ...], frozenset[str]]] = [
    ("crewai", "LoomCrewMemory", ("recall",), frozenset({"memory.search"})),
    ("crewai", "LoomSearchDocumentsTool", ("_run",), frozenset({"knowledge.search"})),
    ("autogen", "LoomMemory", ("update_context",), frozenset({"memory.search"})),
    ("ag2", "LoomRecallPolicy", ("apply",), frozenset({"memory.search"})),
    ("agent_framework", "LoomContextProvider", ("before_run",), frozenset({"memory.search"})),
    ("pipecat", "LoomMemoryService", ("_recall",), frozenset({"memory.search"})),
    (
        "llamaindex",
        "LoomRetriever",
        ("_retrieve", "_aretrieve"),
        frozenset({"knowledge.search"}),
    ),
    ("llamaindex", "LoomMemoryBlock", ("_aget",), frozenset({"memory.search"})),
    (
        "dspy",
        "_LoomRetriever",
        ("_sync_search", "acall"),
        frozenset({"knowledge.search", "memory.search", "code.search"}),
    ),
    (
        "langchain",
        "_LoomRetriever",
        ("_sync_search", "_aget_relevant_documents"),
        frozenset({"knowledge.search", "memory.search"}),
    ),
    # It reads each hit its search chose as the store reads its own documents
    # (`LoomDocumentStore._get`, in NOT_AUTOMATIC).
    ("haystack", "LoomRetriever", ("run",), frozenset({"knowledge.search"})),
    (
        "google_adk",
        "LoomMemoryService",
        ("search_memory",),
        frozenset({"memory.search", "knowledge.search"}),
    ),
]

# The knowledge readers, and the code retriever, which warn when an answer left out
# per-item documents.
WARNS: list[tuple[str, str]] = [
    ("llamaindex", "LoomRetriever"),
    ("dspy", "LoomKnowledgeRetriever"),
    ("dspy", "LoomCodeRetriever"),
    ("langchain", "LoomKnowledgeRetriever"),
    ("haystack", "LoomRetriever"),
    ("google_adk", "LoomMemoryService"),
    ("crewai", "LoomSearchDocumentsTool"),
]

# Every other content read of the integrations, by module and function, and why it sends
# no mark. A read anywhere else fails until it goes through `automatic_read` or is listed.
TOOL = "a tool the model calls"
DIRECT = "a method the application calls itself"
NOT_AUTOMATIC: dict[tuple[str, str], str] = {
    ("autogen", "LoomMemory.query"): DIRECT,
    ("claude_memory", "AsyncLoomMemoryTool._text"): TOOL,
    ("claude_memory", "AsyncLoomMemoryTool._under"): TOOL,
    ("crewai", "LoomSearchCodeTool._run"): TOOL,
    ("semantic_kernel", "_Searches.search_documents"): TOOL,
    ("haystack", "LoomDocumentStore._get"): (
        "a get of the store's own document by its URI: the SDK raises when a server a "
        "release behind leaves include_per_item of a knowledge.get unapplied"
    ),
}

# The ops that read content, each of which takes `include_per_item`: a typed client method
# of one (`<agent>.memory.search`) sends no mark.
CONTENT_READS = frozenset(
    op for op, kind in CENSUS.items() if kind is not CensusClass.RENDERED and OPS[op].read_only
)


def _tree(module: str) -> ast.Module:
    return ast.parse((INTEGRATIONS / f"{module}.py").read_text(encoding="utf-8"))


def _closure(start: list[Function], methods: dict[str, list[Function]]) -> list[Function]:
    """`start` and every method of the class it reaches through `self.<name>`."""
    seen: list[Function] = []
    todo = list(start)
    while todo:
        fn = todo.pop()
        if any(fn is s for s in seen):
            continue
        seen.append(fn)
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "self"
                and node.attr in methods
            ):
                todo += methods[node.attr]
    return seen


@pytest.mark.parametrize(
    ("module", "cls", "names", "ops"),
    CALLBACKS,
    ids=[f"{m}.{c}" for m, c, _, _ in CALLBACKS],
)
def test_every_recall_callback_reads_through_automatic_read(
    module: str, cls: str, names: tuple[str, ...], ops: frozenset[str]
) -> None:
    tree = _tree(module)
    methods = methods_of(tree, cls)
    for name in names:
        assert name in methods, f"{module}.{cls}.{name} is gone: update CALLBACKS"
        fns = _closure(methods[name], methods)
        reads = list(reader(tree, CONTENT_READS)(fns))
        where = f"{module}.{cls}.{name}"
        wrong = [(kind, line) for kind, _, line in reads if kind != "automatic"]
        assert not wrong, f"{where} reads without the automatic mark at lines {wrong}"
        sent: set[str] = set()
        for _, op, line in reads:
            assert op is not None, f"{where}: the op of the read at line {line} is not named"
            sent |= op
        assert sent == ops, f"{where} reads {sorted(sent)}, not {sorted(ops)}"


@pytest.mark.parametrize(("module", "cls"), WARNS, ids=[f"{m}.{c}" for m, c in WARNS])
def test_every_knowledge_reader_warns_of_what_it_left_out(module: str, cls: str) -> None:
    tree = _tree(module)
    methods = methods_of(tree, cls, subclasses=False)
    calls = {
        node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
        for fns in methods.values()
        for fn in fns
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
    }
    assert "warn_left_out" in calls, f"{module}.{cls} does not warn of what it left out"


def test_the_scan_sees_a_typed_read_and_a_plain_call() -> None:
    """The scan itself: a callback that reads through the typed client (a method named for
    its op, a hand-written one or a generated one of a three-part op), `call`, a helper
    that posts its op through `call`, or a handed `call` fails, and a write is no read."""
    tree = ast.parse(
        "class R:\n"
        "    def a(self):\n"
        "        return self._b()\n"
        "    def _b(self):\n"
        "        self.agent.memory.search('q')\n"
        "        self.agent.knowledge.search_page('q')\n"
        "        self.agent.client.memory.user_corrections_list()\n"
        "        self.agent.call('knowledge.search', {})\n"
        "        self.agent.automatic_read('memory.search', {})\n"
        "        self._post('memory.list')\n"
        "        self._run(self.agent.call, 'memory.get')\n"
        "        self.agent.call('memory.set', {})\n"
        "    def _post(self, op):\n"
        "        return self.agent.call(op, {})\n"
    )
    methods = methods_of(tree, "R")
    reads = reader(tree, CONTENT_READS)(_closure(methods["a"], methods))
    assert sorted((kind, sorted(ops or ())) for kind, ops, _ in reads) == [
        ("automatic", ["memory.search"]),
        ("plain", ["knowledge.search"]),
        ("plain", ["memory.get"]),
        ("plain", ["memory.list"]),
        ("typed", ["knowledge.search"]),
        ("typed", ["memory.search"]),
        ("typed", ["memory.user_corrections.list"]),
    ]


def _not_automatic() -> dict[tuple[str, str], set[str]]:
    """Each function of the integrations that reads content other than through
    `automatic_read`, with the ops it reads."""
    found: dict[tuple[str, str], set[str]] = {}
    for path in sorted(INTEGRATIONS.glob("*.py")):
        tree = _tree(path.stem)
        read = reader(tree, CONTENT_READS)
        for name, fn in functions(tree):
            for kind, ops, _ in read([fn]):
                if kind != "automatic":
                    found.setdefault((path.stem, name), set()).update(ops or ())
    return found


def test_every_other_content_read_of_the_integrations_is_classified() -> None:
    """A read added anywhere in the integrations, a new adapter's recall callback or a new
    reader of an existing module, goes through `automatic_read` or is listed with why."""
    found = _not_automatic()
    unlisted = {
        f"{m}.{f}": sorted(ops) for (m, f), ops in found.items() if (m, f) not in NOT_AUTOMATIC
    }
    assert not unlisted, (
        f"reads without the automatic mark: {unlisted}; send them through automatic_read, "
        "or list them in NOT_AUTOMATIC with why they are not automatic"
    )
    assert set(NOT_AUTOMATIC) <= set(found), (
        f"NOT_AUTOMATIC lists functions that no longer read: {sorted(set(NOT_AUTOMATIC) - set(found))}"
    )


# ---------------------------------------------------------------- Agent.automatic_read


def _wired(transport: Any, answer: dict[str, Any] | None = None) -> list[httpx.Request]:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=answer or {"results": []})

    transport._client = httpx.AsyncClient(
        base_url="http://x", transport=httpx.MockTransport(handler)
    )
    return sent


def _agent(**options: Any) -> Agent:
    return Agent("acme", "support", "bot", base_url="http://x", api_key="k", **options)


@pytest.mark.parametrize("setting", ["own", False, True])
def test_automatic_read_sends_the_setting_and_the_mark(setting: per_item.AutomaticPerItem) -> None:
    async def go() -> list[httpx.Request]:
        agent = _agent(automatic_per_item=setting)
        sent = _wired(agent.transport)
        # The client's setting replaces a value the body names.
        await agent.automatic_read(
            "memory.search", {"query": "q", "include_per_item": not setting}, user_id="alice"
        )
        await agent.call("memory.search", {"query": "q"})
        await agent.close()
        return sent

    marked, plain = asyncio.run(go())
    body = json.loads(marked.content)
    assert marked.url.path == "/v1/memory.search"
    assert marked.headers["X-Loom-Read"] == "automatic"
    assert body["include_per_item"] == setting
    assert (body["org"], body["namespace"], body["query"]) == ("acme", "support", "q")
    # Every agent's rows, as the server's default for the op reads them.
    assert (body["agent"], body["user_id"]) == ("*", "alice")
    # A deliberate call carries neither.
    assert "X-Loom-Read" not in plain.headers
    assert "include_per_item" not in json.loads(plain.content)


def test_the_setting_defaults_to_own_and_reaches_every_client_kind() -> None:
    assert _agent().transport.automatic_per_item == "own"
    pack = Datapack("acme", "support", base_url="http://x", api_key="k", automatic_per_item=False)
    assert pack.agent("bot").transport.automatic_per_item is False
    with SyncAgent(
        "acme", "support", "bot", base_url="http://x", api_key="k", automatic_per_item=True
    ) as sa:
        sent = _wired(sa.transport)
        sa.automatic_read("knowledge.search", {"query": "q"})
    [request] = sent
    assert json.loads(request.content)["include_per_item"] is True
    assert request.headers["X-Loom-Read"] == "automatic"


@pytest.mark.parametrize("setting", ["all", "OWN", 1, 0, None, "true"])
def test_another_setting_is_refused_when_the_client_is_built(setting: object) -> None:
    with pytest.raises(LoomError, match="automatic_per_item must be True, False or 'own'"):
        _agent(automatic_per_item=setting)


def _typed_and_automatic(op: str, typed: Any, body: dict[str, Any]) -> list[dict[str, Any]]:
    """The bodies `typed(agent)` and `agent.automatic_read(op, body)` send."""

    async def go() -> list[httpx.Request]:
        agent = _agent()
        sent = _wired(agent.transport)
        await typed(agent)
        await agent.automatic_read(op, body, user_id="alice" if op == "memory.search" else None)
        await agent.close()
        return sent

    return [json.loads(request.content) for request in asyncio.run(go())]


def test_a_recall_body_is_what_the_typed_search_sends() -> None:
    """A recall callback's `memory.search` sends the typed client's wire defaults, so
    neither a namespace's retrieval defaults nor the server's choice of mode changes it."""
    knobs: dict[str, Any] = {"top_k": 3, "tags": ["travel"], "namespace_scope": "this"}
    typed, automatic = _typed_and_automatic(
        "memory.search",
        lambda agent: agent.memory.search(
            "seat", user_id="alice", bodies="full", explain=False, **knobs
        ),
        recall_body("seat", **knobs),
    )
    assert automatic.pop("include_per_item") == "own"
    # The identity's unset session and run, which the server reads as unset.
    assert automatic == {**typed, "session_id": "-", "run_id": "-"}
    pinned = ("search_mode", "alpha", "scope", "auto_touch", "bodies", "explain")
    assert [automatic[k] for k in pinned] == ["rrf", 0.5, "private", True, "full", False]
    # A caller that reads only keys and scores asks for no bodies.
    assert recall_body("seat", top_k=3, bodies="none")["bodies"] == "none"


def test_a_knowledge_reader_body_is_what_the_typed_search_sends() -> None:
    """A knowledge reader's `search_kwargs` take the typed search's arguments: a datetime
    is sent as its ISO text, `order="recent"` with its search mode, and `tags` always."""
    since = datetime(2026, 1, 2, 9, 30, tzinfo=UTC)
    kwargs: dict[str, Any] = {"top_k": 2, "since": since, "order": "recent", "rerank": "builtin"}
    typed, automatic = _typed_and_automatic(
        "knowledge.search",
        lambda agent: agent.knowledge.search("refunds", **kwargs),
        search_body("refunds", **kwargs),
    )
    assert {k: automatic[k] for k in typed} == typed
    assert (automatic["since"], automatic["search_mode"], automatic["tags"]) == (
        since.isoformat(),
        "lexical",
        [],
    )


@pytest.mark.parametrize("shaping", [{"fields": ["content"]}, {"format": "columns"}])
def test_a_knowledge_reader_body_refuses_a_shape_its_hits_cannot_hold(
    shaping: dict[str, Any],
) -> None:
    """Built on each search, so a reader's `search_kwargs` set after it was built are
    checked too."""
    with pytest.raises(ValueError, match="SearchHit cannot hold"):
        search_body("refunds", **shaping)
    assert search_body("refunds", format="objects")["format"] == "objects"


@pytest.mark.parametrize(
    ("field", "value"), [("cursor", "c-2"), ("match", "all"), ("contains", "E42")]
)
def test_a_knowledge_reader_refuses_an_answer_that_ignored_a_filter(field: str, value: str) -> None:
    sent = search_body("refunds", **{field: value})
    assert search_hits(sent, {"results": [], "ignored_args": ["machine_authored"]}) == []
    with pytest.raises(LoomError, match="this server does not"):
        search_hits(sent, {"results": [], "ignored_args": [field]})


# ---------------------------------------------------------------- the warning


def _applied(**entry: Any) -> dict[str, Any]:
    return {"applied": [{"field": "include_per_item", "requested": "own", **entry}]}


@pytest.mark.parametrize(
    ("answer", "count"),
    [
        (_applied(reason="left_out", left_out=3), 3),
        (_applied(reason="left_out", left_out=0), 0),
        # A count that failed, or content a collection limit left out, is not counted.
        (_applied(reason="left_out", left_out=None), 0),
        (_applied(reason="clamped", setting="recall_per_item", left_out=4), 0),
        ({"applied": [{"field": "top_k", "reason": "left_out", "left_out": 2}]}, 0),
        ({}, 0),
    ],
)
def test_left_out_counts_only_what_the_request_left_out(answer: dict[str, Any], count: int) -> None:
    assert per_item.left_out(answer) == count


def test_a_reader_warns_once_per_process_for_its_class(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(per_item, "_WARNED", set())

    class Reader:
        pass

    class Other:
        pass

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        per_item.warn_left_out(Reader(), {})
        per_item.warn_left_out(Reader(), _applied(reason="left_out", left_out=2))
        per_item.warn_left_out(Reader(), _applied(reason="left_out", left_out=5))
        per_item.warn_left_out(Other(), _applied(reason="left_out", left_out=1))
    assert [w.category for w in caught] == [LoomPerItemWarning, LoomPerItemWarning]
    first, second = (str(w.message) for w in caught)
    assert first.startswith("Reader left out 2 documents you may read")
    assert "set automatic_per_item=True on the client" in first
    assert second.startswith("Other left out 1 document you may read")
