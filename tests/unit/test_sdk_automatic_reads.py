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
import functools
import json
import warnings
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import Agent, Datapack, LoomError, LoomPerItemWarning, SyncAgent, per_item
from loom.knowledge import search_body, search_hits
from loom.memory import recall_body
from loom.ops import OPS

from scripts.codegen.op_reach_census import sdk_index
from scripts.codegen.sdk_py_client_gen import split_op
from server.core.per_item_scope import CensusClass
from server.operations.content import CENSUS

ROOT = Path(__file__).resolve().parents[2]
INTEGRATIONS = ROOT / "sdk/python/loom/integrations"

# Every recall callback and knowledge reader: (module, class, methods, the ops it reads).
CALLBACKS: list[tuple[str, str, tuple[str, ...], frozenset[str]]] = [
    ("crewai", "LoomCrewMemory", ("recall",), frozenset({"memory.search"})),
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
        frozenset({"knowledge.search", "memory.search"}),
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

# The knowledge readers, which warn when an answer left out per-item documents.
WARNS: list[tuple[str, str]] = [
    ("llamaindex", "LoomRetriever"),
    ("dspy", "LoomKnowledgeRetriever"),
    ("langchain", "LoomKnowledgeRetriever"),
    ("haystack", "LoomRetriever"),
    ("google_adk", "LoomMemoryService"),
]

# Every other content read of the integrations, by module and function, and why it sends
# no mark. A read anywhere else fails until it goes through `automatic_read` or is listed.
STORE = "a framework store or session reading its own scope back"
TOOL = "a tool the model calls"
DIRECT = "a method the application calls itself"
NOT_AUTOMATIC: dict[tuple[str, str], str] = {
    ("agno", "LoomMemoryDb._rows"): STORE,
    ("agno", "LoomMemoryDb.get_user_memory"): STORE,
    ("autogen", "LoomMemory.query"): DIRECT,
    ("claude_memory", "AsyncLoomMemoryTool._text"): TOOL,
    ("claude_memory", "AsyncLoomMemoryTool._under"): TOOL,
    ("haystack", "LoomDocumentStore._documents"): STORE,
    ("haystack", "LoomDocumentStore._get"): STORE,
    ("langgraph", "LoomStore._get"): STORE,
    ("langgraph", "LoomStore._items"): STORE,
    ("langgraph", "LoomStore._key_pages"): STORE,
    ("langgraph", "LoomStore._search"): STORE,
    ("openai_agents", "LoomSession._latest"): STORE,
    ("openai_agents", "LoomSession._value"): STORE,
    ("strands", "LoomMemoryStore.search"): STORE,
}

# The ops that read content, each of which takes `include_per_item`: a typed client method
# of one (`<agent>.memory.search`) sends no mark.
CONTENT_READS = frozenset(
    op for op, kind in CENSUS.items() if kind is not CensusClass.RENDERED and OPS[op].read_only
)


@functools.cache
def _typed_reads() -> dict[tuple[str, str], frozenset[str]]:
    """(attribute, method) → the content reads a typed client method posts: the generated
    method of each op (`agent.client.memory.user_corrections_list`) and each method of a
    hand-written client that posts one (`agent.knowledge.search_page`)."""
    typed: dict[tuple[str, str], set[str]] = {}
    for op in CONTENT_READS:
        typed.setdefault(split_op(op), set()).add(op)
    classes, attrs = sdk_index(ROOT)
    for attr, cls in attrs.items():
        for method, ops in classes.get(cls, {}).items():
            if ops & CONTENT_READS:
                typed.setdefault((attr, method), set()).update(ops & CONTENT_READS)
    return {name: frozenset(ops) for name, ops in typed.items()}


# The senders that post the op they are given as it is, and the one that marks it.
PLAIN_CALLS = frozenset({"call", "_call", "call_with_meta", "post", "post_with_meta"})
AUTOMATIC_READ = frozenset({"automatic_read"})


def _tree(module: str) -> ast.Module:
    return ast.parse((INTEGRATIONS / f"{module}.py").read_text(encoding="utf-8"))


def _classes(tree: ast.Module) -> dict[str, ast.ClassDef]:
    return {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}


def _methods(
    tree: ast.Module, name: str, *, subclasses: bool = True
) -> dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]]:
    """The methods of class `name` and of its bases in the module, by name, and with
    `subclasses` those of every class there that derives from one of them: a base's method
    may call one a subclass defines."""
    classes = _classes(tree)
    bases = {
        cls.name: {b.id for b in cls.bases if isinstance(b, ast.Name)} & classes.keys()
        for cls in classes.values()
    }
    related = {name}
    while True:
        grown = related | {base for cls in related for base in bases[cls]}
        if subclasses:
            grown |= {cls for cls, of in bases.items() if of & grown}
        if grown == related:
            break
        related = grown
    found: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    for cls_name in sorted(related):
        for node in classes[cls_name].body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.setdefault(node.name, []).append(node)
    return found


def _class_ops(tree: ast.Module) -> set[str]:
    """Every class-level `op = "<op>"` of the module."""
    return {
        node.value.value
        for cls in _classes(tree).values()
        for node in cls.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "op" for t in node.targets)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }


def _senders(tree: ast.Module, through: frozenset[str]) -> frozenset[str]:
    """`through` and the module's functions and methods that post their first parameter
    through one of them (`haystack.LoomDocumentStore._read` through `automatic_read`)."""
    found = set(through)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params = [a.arg for a in node.args.args if a.arg != "self"]
        for call in ast.walk(node):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr in through
                and call.args
                and isinstance(call.args[0], ast.Name)
                and params
                and call.args[0].id == params[0]
            ):
                found.add(node.name)
    return frozenset(found)


def _functions(tree: ast.Module) -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Each function of the module by name, a method as `Class.method`; a function defined
    inside one is part of it."""
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.name, node
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield f"{node.name}.{item.name}", item


def _closure(
    start: list[ast.FunctionDef | ast.AsyncFunctionDef],
    methods: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]],
) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """`start` and every method of the class it reaches through `self.<name>`."""
    seen: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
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


def _op_of(node: ast.expr, class_ops: set[str]) -> set[str] | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    is_self_op = (
        isinstance(node, ast.Attribute)
        and node.attr == "op"
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    )
    return set(class_ops) if is_self_op else None


def _reads(
    fns: list[ast.FunctionDef | ast.AsyncFunctionDef],
    class_ops: set[str],
    tree: ast.Module,
) -> Iterator[tuple[str, set[str] | None, int]]:
    """(kind, ops, line) for each content read the functions make: `automatic` through
    `automatic_read` or a function of the module that posts its op through it, `typed`
    through a typed client method, called or handed on, and `plain` through `call` and its
    kin or a function that posts its op through one."""
    automatic, plain = _senders(tree, AUTOMATIC_READ), _senders(tree, PLAIN_CALLS)
    typed_reads = _typed_reads()
    for fn in fns:
        for node in ast.walk(fn):
            # A typed client read, called or handed on (`self._run(agent.memory.search, ...)`).
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute):
                typed = typed_reads.get((node.value.attr, node.attr))
                if typed:
                    yield "typed", set(typed), node.lineno
            if not isinstance(node, ast.Call):
                continue
            attr = node.func.attr if isinstance(node.func, ast.Attribute) else None
            # `self._run(self.agent.automatic_read, "memory.search", ...)` hands a sender on.
            handed = [
                (i, arg.attr)
                for i, arg in enumerate(node.args)
                if isinstance(arg, ast.Attribute) and arg.attr in automatic | plain
            ]
            if attr in automatic:
                yield (
                    "automatic",
                    (_op_of(node.args[0], class_ops) if node.args else None),
                    node.lineno,
                )
            elif handed and len(node.args) > handed[0][0] + 1:
                (at, sender), *_ = handed
                ops = _op_of(node.args[at + 1], class_ops)
                if sender in automatic:
                    yield "automatic", ops, node.lineno
                elif ops and ops & CONTENT_READS:
                    yield "plain", ops, node.lineno
            elif attr in plain and node.args:
                ops = _op_of(node.args[0], class_ops)
                if ops and ops & CONTENT_READS:
                    yield "plain", ops, node.lineno


@pytest.mark.parametrize(
    ("module", "cls", "names", "ops"),
    CALLBACKS,
    ids=[f"{m}.{c}" for m, c, _, _ in CALLBACKS],
)
def test_every_recall_callback_reads_through_automatic_read(
    module: str, cls: str, names: tuple[str, ...], ops: frozenset[str]
) -> None:
    tree = _tree(module)
    methods = _methods(tree, cls)
    for name in names:
        assert name in methods, f"{module}.{cls}.{name} is gone: update CALLBACKS"
        fns = _closure(methods[name], methods)
        reads = list(_reads(fns, _class_ops(tree), tree))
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
    methods = _methods(tree, cls, subclasses=False)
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
    methods = _methods(tree, "R")
    reads = _reads(_closure(methods["a"], methods), set(), tree)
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
        class_ops = _class_ops(tree)
        for name, fn in _functions(tree):
            for kind, ops, _ in _reads([fn], class_ops, tree):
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
