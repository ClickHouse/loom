"""A framework store, session or chat memory reads back its own scope: every read it makes of
the rows it keeps (LangGraph's store, the OpenAI Agents session, Strands' memory store, Agno's
database, Haystack's document store and `loom.Session`) is a read the client makes on its own
(`Agent.automatic_read`), but for Haystack's get of a document by its URI. It sends the client's `automatic_per_item` as `include_per_item` and
`X-Loom-Read: automatic`, and a save the answer kept where the store does not read it back
warns with `LoomKeptWriteWarning`. The OpenAI Agents session saves with
`memory.append_batch`, which keeps no entry, so it warns of none.

The scan reads every function of every integration module and of `loom.session`, the
module-level helpers a store calls included: a read of its own scope through a typed client
method (`agent.memory.get`) or a plain `call` would send no mark and read as a deliberate read
does, so only the reads `UNMARKED` lists may take that path. It reads
the n8n nodes and the Java chat memories with `ConversationWindow` the same way: the n8n chat
memory reads its turns through its marked reader with its Per-Item Content setting, and the
Java ones read their thread only through `automaticRead`."""

from __future__ import annotations

import ast
import asyncio
import json
import re
import warnings
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import Agent, LoomKeptWriteWarning, SyncAgent, per_item
from loom.integrations import langgraph as lg
from loom.integrations.strands import LoomMemoryStore

from tests.unit._sdk_scan import Function, functions, methods_of, reader

ROOT = Path(__file__).resolve().parents[2]
MODULES = [
    *sorted((ROOT / "sdk/python/loom/integrations").glob("*.py")),
    ROOT / "sdk/python/loom/session.py",
]

# Every store class: (file, class, the ops it reads its own scope with).
STORES: list[tuple[str, str, frozenset[str]]] = [
    (
        "sdk/python/loom/integrations/langgraph.py",
        "LoomStore",
        frozenset({"memory.get", "memory.list", "memory.search", "memory.bulk_get"}),
    ),
    (
        "sdk/python/loom/integrations/openai_agents.py",
        "LoomSession",
        frozenset({"memory.list", "memory.get"}),
    ),
    ("sdk/python/loom/integrations/strands.py", "LoomMemoryStore", frozenset({"memory.search"})),
    (
        "sdk/python/loom/integrations/agno.py",
        "LoomMemoryDb",
        frozenset({"memory.list", "memory.get"}),
    ),
    (
        "sdk/python/loom/integrations/haystack.py",
        "LoomDocumentStore",
        frozenset({"knowledge.list"}),
    ),
    ("sdk/python/loom/session.py", "Session", frozenset({"context.pack", "conversation.get"})),
]
# The stores that save with `memory.append_batch`, which keeps no entry: nothing to warn of.
APPENDS = frozenset({"LoomSession"})

# The functions that read their own scope unmarked, and why: the reads a model or a person
# chooses, which read as deliberate reads do, and Haystack's get of a document by its URI.
UNMARKED: dict[tuple[str, str], str] = {
    ("autogen.py", "LoomMemory.query"): "AutoGen's query, a search its caller asks for",
    ("claude_memory.py", "AsyncLoomMemoryTool._under"): "a memory tool command the model runs",
    ("claude_memory.py", "AsyncLoomMemoryTool._text"): "a memory tool command the model runs",
    ("haystack.py", "LoomDocumentStore._get"): (
        "the SDK raises when a server a release behind leaves include_per_item of a "
        "knowledge.get unapplied"
    ),
}

OWN_SCOPE_READS = frozenset(
    {
        "memory.get",
        "memory.list",
        "memory.search",
        "memory.bulk_get",
        "memory.keys",
        "conversation.get",
        "conversation.threads",
        "knowledge.get",
        "knowledge.list",
        "knowledge.search",
    }
)


def _unmarked(path: Path) -> Iterator[tuple[str, str]]:
    """(module, function) for each function of `path` that reads its own scope unmarked: a
    typed client read (`<agent>.memory.get`, `<agent>.conversations.get`) or a plain call."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    read = reader(tree, OWN_SCOPE_READS)
    for name, fn in functions(tree):
        if any(kind != "automatic" for kind, _, _ in read([fn])):
            yield path.name, name


def _class(path: str, cls: str) -> tuple[list[Function], ast.Module]:
    """The methods of `cls` with those of its related classes, but those `UNMARKED` lists."""
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    methods = methods_of(tree, cls)
    assert methods, f"{path}: class {cls} is gone: update STORES"
    listed = {name for (module, name) in UNMARKED if module == Path(path).name}
    return [
        fn for name, fns in methods.items() if f"{cls}.{name}" not in listed for fn in fns
    ], tree


def test_only_listed_reads_read_their_own_scope_unmarked() -> None:
    unmarked = {found for path in MODULES for found in _unmarked(path)}
    assert unmarked == set(UNMARKED), (
        f"Reads of their own scope without the automatic mark: {sorted(unmarked - set(UNMARKED))}"
        f"; UNMARKED entries that read marked or are gone: {sorted(set(UNMARKED) - unmarked)}"
    )


@pytest.mark.parametrize(("path", "cls", "ops"), STORES, ids=[c for _, c, _ in STORES])
def test_every_store_reads_its_own_scope_through_automatic_read(
    path: str, cls: str, ops: frozenset[str]
) -> None:
    fns, tree = _class(path, cls)
    found = list(reader(tree, OWN_SCOPE_READS)(fns))
    wrong = [(kind, line) for kind, _, line in found if kind != "automatic"]
    assert not wrong, f"{cls} reads its own scope without the automatic mark at lines {wrong}"
    sent = set().union(*(named for _, named, _ in found if named))
    assert sent == ops, f"{cls} reads {sorted(sent)}, not {sorted(ops)}"


@pytest.mark.parametrize(("path", "cls", "ops"), STORES, ids=[c for _, c, _ in STORES])
def test_every_store_warns_of_a_save_it_does_not_read_back(
    path: str, cls: str, ops: frozenset[str]
) -> None:
    fns, _ = _class(path, cls)
    calls = {
        node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
        for fn in fns
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
    }
    if cls in APPENDS:
        assert "warn_kept" not in calls, f"{cls} warns of a save Loom never keeps"
    else:
        assert "warn_kept" in calls, f"{cls} does not warn of a save it does not read back"


def test_the_scan_sees_typed_reads_plain_calls_wrappers_and_module_helpers(
    tmp_path: Path,
) -> None:
    source = tmp_path / "store.py"
    source.write_text(
        "def helper(agent):\n"
        "    return agent.call('memory.list', {})\n"
        "class S:\n"
        "    def a(self):\n"
        "        self.agent.memory.get('k')\n"
        "        self.agent.conversation.threads()\n"
        "        self.agent.conversations.get('t')\n"
        "        self.agent.call('memory.list', {})\n"
        "        self._capture_call('conversation.get', {})\n"
        "        self.agent.call('memory.set', {})\n"
        "        self._read('memory.bulk_get', keys=[])\n"
        "        self._run(self.agent.automatic_read, 'memory.search', {})\n"
        "    def b(self):\n"
        "        return self._read('memory.get', key='k')\n"
        "    def c(self):\n"
        "        return self._read_at('memory.list', 'own', prefix='p')\n"
        "    def _read(self, op, **body):\n"
        "        return self.agent.automatic_read(op, body)\n"
        "    def _read_at(self, op, setting, /, **body):\n"
        "        return self.agent.automatic_read(op, body)\n"
    )
    tree = ast.parse(source.read_text())
    methods = methods_of(tree, "S")
    fns = [fn for found in methods.values() for fn in found]
    found = reader(tree, OWN_SCOPE_READS)(fns)
    assert sorted((kind, sorted(named or ())) for kind, named, _ in found) == [
        ("automatic", []),
        ("automatic", []),
        ("automatic", ["memory.bulk_get"]),
        ("automatic", ["memory.get"]),
        ("automatic", ["memory.list"]),
        ("automatic", ["memory.search"]),
        ("plain", ["conversation.get"]),
        ("plain", ["memory.list"]),
        ("typed", ["conversation.get"]),
        ("typed", ["conversation.threads"]),
        ("typed", ["memory.get"]),
    ]
    assert set(_unmarked(source)) == {("store.py", "helper"), ("store.py", "S.a")}


# ---------------------------------------------------------------- n8n and Java

N8N = ROOT / "integrations/n8n/nodes"
# The Loom node's searches, which the workflow's author picks.
N8N_DELIBERATE = {"Loom/Loom.node.ts": {"memory.search", "knowledge.search"}}
# The chat memory's history and the ops it reads its turns with.
N8N_HISTORY = ("LoomMemory/LoomChatHistory.ts", {"memory.list", "memory.get"})
# `<receiver>.call("<op>", { ... })`: the last group is set when the body, an object with no
# object inside, spreads the history's setting.
_TS_READ = re.compile(
    r'([\w.]+)\.(?:call|callRaw|callWithResponse|automaticRead)\(\s*"([a-z_.]+)",\s*'
    r"(\{[^{}]*?\.\.\.this\.perItem\(\))?"
)
# The Agent's typed reads, and the client's group reads (`client.memory.get(...)`).
_TS_TYPED_READ = re.compile(
    r"\.(?:recall|contextPack|ask"
    r"|(?:memory|knowledge|conversation)\s*\.\s*(?:get|list|search|bulkGet|keys|threads))\("
)

JAVA = [
    ROOT / "sdk/java/src/main/java/com/clickhouse/loom/ConversationWindow.java",
    *sorted(ROOT.glob("sdk/java/spring-ai/src/main/**/*.java")),
    *sorted(ROOT.glob("sdk/java/langchain4j/src/main/**/*.java")),
]
# The window's reads of its thread; the chat memories read through the window.
JAVA_AUTOMATIC = {"ConversationWindow.java": {"conversation.get", "conversation.threads"}}
# The Java client's reads that send no mark.
JAVA_TYPED_READS = {"get", "search", "conversationGet", "conversationThreads"}


def _n8n_reads(text: str) -> Iterator[tuple[str, str, bool]]:
    """(receiver, op, whether its body sends the history's setting) of each read of its own
    scope a node's source makes, a typed read counting as an unmarked one of `-`."""
    for receiver, op, per_item_body in _TS_READ.findall(text):
        if op in OWN_SCOPE_READS:
            yield receiver, op, bool(per_item_body)
    for _ in _TS_TYPED_READ.finditer(text):
        yield "", "-", False


def _java_reads(text: str) -> tuple[set[str], set[str]]:
    """The reads a Java source makes through a Java client: one it types `LoomClient`, or the
    one `withAutomaticCapture()` or `withRun(...)` returns. The unmarked ones (a typed read,
    a `call` of a read), and the ops of its `automaticRead`s."""
    names = sorted(set(re.findall(r"\bLoomClient\s+(\w+)\b", text)))
    receiver = "|".join([r"withAutomaticCapture\(\)", r"withRun\([^)]*\)", *names])
    # A lookahead, so `client.withRun(r).get(` is read at both receivers.
    calls = re.findall(rf'(?=\b(?:{receiver})\s*\.\s*(\w+)\(\s*(?:"([a-z_.]+)")?)', text)
    unmarked = {
        method
        for method, op in calls
        if method in JAVA_TYPED_READS or (method == "call" and op in OWN_SCOPE_READS)
    }
    unmarked |= set(re.findall(r"\.(conversationGet|conversationThreads)\(", text))
    return unmarked, {op for method, op in calls if method == "automaticRead"}


def test_the_n8n_chat_memory_reads_its_turns_marked_with_its_setting() -> None:
    history, ops = N8N_HISTORY
    for path in sorted(N8N.rglob("*.ts")):
        name = path.relative_to(N8N).as_posix()
        reads = list(_n8n_reads(path.read_text(encoding="utf-8")))
        if name != history:
            assert {op for _, op, _ in reads} == N8N_DELIBERATE.get(name, set()), name
            continue
        assert {op for _, op, _ in reads} == ops
        # The history's reader marks every request; the body carries the Per-Item Content.
        assert all(r == "this.reads.reader" and setting for r, _, setting in reads), reads
    assert "include_per_item: this.reads.perItem" in (N8N / history).read_text(encoding="utf-8")
    client = (N8N / "client.ts").read_text(encoding="utf-8")
    assert 'READ_HEADER = "X-Loom-Read"' in client
    assert re.search(r'reader: new Agent\([^)]*\[READ_HEADER\]: "automatic"', client)


@pytest.mark.parametrize("path", JAVA, ids=[p.name for p in JAVA])
def test_the_java_chat_memories_read_their_thread_as_automatic_reads(path: Path) -> None:
    unmarked, automatic = _java_reads(path.read_text(encoding="utf-8"))
    assert not unmarked, f"{path.name} reads its own scope without the mark: {sorted(unmarked)}"
    assert automatic == JAVA_AUTOMATIC.get(path.name, set())


def test_the_n8n_and_java_scans_see_every_unmarked_read() -> None:
    assert {p.name for p in JAVA} >= {
        "ConversationWindow.java",
        "LoomChatMemoryRepository.java",
        "LoomChatMemoryStore.java",
    }
    assert sorted(
        _n8n_reads(
            'this.reads.reader.call("memory.list", { ...this.perItem(), limit: 1 }, s);\n'
            'this.agent.call("memory.get", { memory_key: k }, s);\n'
            'this.reads.reader.call(\n  "memory.get",\n  { memory_key: k, ...this.perItem() });\n'
            'this.agent.call("memory.set", {}); this.agent.recall("q");\n'
            "this.agent.client.memory\n  .get({ memory_key: k }); this.agent.client.memory.set({});"
        )
    ) == [
        ("", "-", False),
        ("", "-", False),
        ("this.agent", "memory.get", False),
        ("this.reads.reader", "memory.get", True),
        ("this.reads.reader", "memory.list", True),
    ]
    unmarked, automatic = _java_reads(
        "private final LoomClient client;\nprivate final LoomClient writer;\n"
        'client.conversationGet("t"); writer.get("k"); b.client.call("memory.list", m);\n'
        'client.withRun("r").search("q", 3); other.conversationThreads(m);\n'
        'client.automaticRead("conversation.get", m); window.get(0); client.call("memory.set", m);\n'
    )
    assert unmarked == {"call", "conversationGet", "conversationThreads", "get", "search"}
    assert automatic == {"conversation.get"}


# ---------------------------------------------------------------- over the wire

Answer = dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]]
Sent = list[tuple[str, dict[str, Any], str | None]]


# How every client here is built, but its `automatic_per_item`.
_CLIENT: dict[str, Any] = {
    "org": "acme",
    "namespace": "support",
    "agent": "bot",
    "base_url": "http://x",
    "api_key": "k",
    "coalesce_sets": False,
    "pacing": False,
    "mentor_brief": False,
    "auto_run": False,
    "retry": {"max_attempts": 1},
}


def _mock(answers: dict[str, Answer]) -> tuple[httpx.AsyncClient, Sent]:
    """An HTTP client whose server answers each op with its entry of `answers`, `{}` for the
    rest, and the requests it is sent."""
    sent: Sent = []

    def respond(request: httpx.Request) -> httpx.Response:
        op = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        sent.append((op, body, request.headers.get("X-Loom-Read")))
        answer = answers.get(op, {})
        return httpx.Response(200, json=answer(body) if callable(answer) else answer)

    return httpx.AsyncClient(base_url="http://x", transport=httpx.MockTransport(respond)), sent


def _agent(setting: per_item.AutomaticPerItem, answers: dict[str, Answer]) -> tuple[Agent, Sent]:
    agent = Agent(automatic_per_item=setting, **_CLIENT)
    agent.transport._client, sent = _mock(answers)
    return agent, sent


def _marks(sent: Sent) -> list[tuple[str, str | None, object]]:
    """Each request's op, its read mark and the `include_per_item` it sent (`-` for none)."""
    return [(op, mark, body.get("include_per_item", "-")) for op, body, mark in sent]


_ROW = {
    "found": True,
    "memory_key": "lg/u/k",
    "value": {"seat": "aisle"},
    "created_at": "2026-09-16T10:00:00Z",
}


@pytest.mark.parametrize("setting", ["own", False, True])
def test_the_langgraph_store_reads_every_row_as_an_automatic_read(
    setting: per_item.AutomaticPerItem,
) -> None:
    agent, sent = _agent(
        setting,
        {
            "memory.get": _ROW,
            "memory.list": {"entries": [{"memory_key": "lg/u/k"}], "truncated": False},
            "memory.bulk_get": {"results": {"lg/u/k": _ROW}},
            "memory.search": {"results": [{"memory_key": "lg/u/k", "similarity": 0.9}]},
            "memory.set": {"persisted": True},
        },
    )

    async def go() -> None:
        store = lg.LoomStore(agent)
        await store.aput(("u",), "k", {"seat": "aisle"})
        assert (await store.aget(("u",), "k")).value == {"seat": "aisle"}
        assert [i.key for i in await store.asearch(("u",))] == ["k"]
        assert [i.score for i in await store.asearch(("u",), query="seat")] == [0.9]
        assert await store.alist_namespaces() == [("u",)]
        await agent.close()

    asyncio.run(go())
    read = ("automatic", setting)
    assert _marks(sent) == [
        ("memory.set", None, "-"),
        ("memory.get", *read),
        ("memory.list", *read),
        ("memory.bulk_get", *read),
        ("memory.search", *read),
        ("memory.bulk_get", *read),
        ("memory.list", *read),
    ]
    search = next(body for op, body, _ in sent if op == "memory.search")
    # It ranks the rows bulk_get reads: the bound agent's, in this namespace.
    assert (search["agent"], search["namespace_scope"]) == ("bot", "this")
    # Ranked as the typed search ranks, whatever the namespace's search defaults.
    assert (search["search_mode"], search["auto_touch"]) == ("rrf", True)
    # Keys and scores alone: bulk_get reads the values.
    assert (search["bodies"], search["explain"]) == ("none", False)


@pytest.mark.parametrize("setting", ["own", False, True])
def test_the_strands_store_searches_as_an_automatic_read(
    setting: per_item.AutomaticPerItem,
) -> None:
    hit = {
        "memory_key": "strands/k",
        "memory_type": "semantic",
        "content_excerpt": "Alice prefers aisle seats",
        "distance": 0.1,
        "similarity": 0.9,
    }
    agent, sent = _agent(setting, {"memory.search": {"results": [hit]}})

    async def go() -> None:
        store = LoomMemoryStore(agent)
        await store.add("Alice prefers aisle seats")
        [entry] = await store.search("seat")
        assert entry.content == "Alice prefers aisle seats"
        await agent.close()

    asyncio.run(go())
    assert _marks(sent) == [("memory.set", None, "-"), ("memory.search", "automatic", setting)]
    search = sent[-1][1]
    assert (search["search_mode"], search["auto_touch"], search["bodies"]) == ("rrf", True, "full")
    # It reads the namespace it adds to, whatever the deployment's search default.
    assert search["namespace_scope"] == "this"


@pytest.mark.parametrize("setting", ["own", False, True])
def test_a_session_resumes_and_reads_back_its_transcript_as_automatic_reads(
    setting: per_item.AutomaticPerItem,
) -> None:
    turn = {"role": "user", "content": "hi"}
    agent, sent = _agent(
        setting,
        {
            "context.pack": {"rendered": "plan"},
            "conversation.get": {"found": True, "messages": [turn]},
        },
    )

    async def go() -> None:
        session = agent.session("thread-1", user_id="alice", flush_every=1)
        await session.append(turn)
        resumed = await session.resume(query="plan")
        assert (resumed.system, resumed.messages) == ("plan", [turn])
        # The pack takes the client's setting: a value handed to it is refused, unsent.
        with pytest.raises(TypeError, match="automatic_per_item"):
            await session.resume(include_per_item=not setting)
        await agent.close()

    asyncio.run(go())
    assert _marks(sent) == [
        ("conversation.create", None, "-"),
        ("conversation.append", None, "-"),
        ("memory.set_from_messages", None, "-"),
        ("context.pack", "automatic", setting),
        ("conversation.get", "automatic", setting),
    ]
    for _, read, _ in sent[-2:]:
        assert (read["user_id"], read["session_id"]) == ("alice", "thread-1")
    assert sent[-1][1]["thread_id"] == "thread-1"


# ---------------------------------------------------------------- the kept warning


def _withheld(namespace: str = "personal", user_id: str = "alice", **more: Any) -> dict[str, Any]:
    return {"kept_in": {"namespace": namespace, "user_id": user_id}, **more}


@pytest.mark.parametrize(
    ("answer", "user_id", "count"),
    [
        ({"withheld": _withheld()}, None, 1),
        # A write of many rows names each row's own.
        ({"written": [{"withheld": _withheld()}, {}, {"withheld": _withheld()}]}, None, 2),
        # Kept in the namespace the store reads, it is read back.
        ({"withheld": _withheld("support")}, None, 0),
        ({"written": [{"withheld": _withheld("support")}]}, None, 0),
        # A store whose reads name a user reads back only the rows kept under it; one whose
        # reads name none reads the namespace's under any user.
        ({"withheld": _withheld("support", "alice@example.com")}, "alice", 1),
        ({"withheld": _withheld("support", "alice@example.com")}, None, 0),
        ({"withheld": _withheld("support", "alice")}, "alice", 0),
        ({"withheld": _withheld("support", "-")}, "-", 0),
        # An answer without the field, or with another shape, says nothing.
        ({}, None, 0),
        ({"persisted": True, "written": []}, "alice", 0),
        ({"withheld": {"reason": "x"}}, "alice", 0),
        ({"withheld": "x", "written": ["x", {"withheld": {"kept_in": "x"}}]}, None, 0),
    ],
)
def test_kept_elsewhere_names_each_row_kept_where_the_store_does_not_read(
    answer: dict[str, Any], user_id: str | None, count: int
) -> None:
    assert len(per_item.kept_elsewhere(answer, "support", "own", user_id)) == count
    assert len(per_item.kept_elsewhere(answer, "support", True, user_id)) == count


@pytest.mark.parametrize(
    ("answer", "count"),
    [
        ({"withheld": _withheld()}, 1),
        ({"withheld": _withheld("support", "alice")}, 1),
        ({"written": [{"withheld": _withheld("support")}, {}, {"withheld": _withheld()}]}, 2),
        ({}, 0),
        ({"withheld": {"reason": "x"}}, 0),
    ],
)
def test_at_false_kept_elsewhere_names_every_kept_row(answer: dict[str, Any], count: int) -> None:
    """A kept row carries the items it was drawn from, and no read at `False` serves one,
    under any user."""
    assert len(per_item.kept_elsewhere(answer, "support", False, "alice")) == count
    assert len(per_item.kept_elsewhere(answer, "support", False)) == count


def test_the_message_names_the_rows_where_they_are_kept_and_the_ways_forward() -> None:
    kept: list[Mapping[str, Any]] = [
        _withheld(
            ways_forward=[
                {"route": "label_person_writes", "change": "label the person's writes"},
                {"route": "publish_in_dashboard", "link": "https://example.com/publish"},
            ]
        ),
        _withheld(
            ways_forward=[{"route": "label_person_writes", "change": "label the person's writes"}]
        ),
    ]
    assert per_item.kept_message("LoomStore", kept) == (
        "LoomStore: 2 saved rows were kept in namespace 'personal' under user 'alice', a scope "
        "it does not read back; ways forward: label_person_writes (label the person's writes), "
        "publish_in_dashboard (https://example.com/publish)"
    )
    assert per_item.kept_message("LoomStore", [_withheld()]) == (
        "LoomStore: 1 saved row was kept in namespace 'personal' under user 'alice', a scope it "
        "does not read back"
    )
    # Rows kept in different places name each place once.
    assert per_item.kept_message(
        "LoomStore", [_withheld(), _withheld(user_id="bob"), _withheld()]
    ) == (
        "LoomStore: 3 saved rows were kept in namespace 'personal' under user 'alice' and "
        "namespace 'personal' under user 'bob', scopes it does not read back"
    )
    with pytest.raises(ValueError, match="kept_elsewhere"):
        per_item.kept_message("LoomStore", [])


def _kept_saves(
    one: dict[str, Any],
    many: dict[str, Any],
    user_id: str | None = None,
    *,
    setting: per_item.AutomaticPerItem,
) -> list[str]:
    """The stores that warn of a kept save when each write of one row (a LangGraph put, a
    Strands add) answers `one` and a session's flush answers `many`, the session scoped to
    `user_id`, on clients at `setting`."""
    turn = {"role": "user", "content": "hi"}
    agent, _ = _agent(setting, {"memory.set": one})
    flushing, _ = _agent(setting, {"memory.set_from_messages": many})

    async def go() -> None:
        await lg.LoomStore(agent).aput(("u",), "k", {"seat": "aisle"})
        await LoomMemoryStore(agent).add("Alice prefers aisle seats")
        flushes = flushing.session("thread-1", user_id=user_id, transcript=False, flush_every=1)
        await flushes.append(turn)
        await agent.close()
        await flushing.close()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        asyncio.run(go())
    found = [str(w.message) for w in caught if w.category is LoomKeptWriteWarning]
    assert all(": 1 saved row was kept in namespace " in message for message in found), found
    return [message.split(":")[0] for message in found]


@pytest.mark.parametrize("setting", ["own", True])
def test_a_save_kept_where_the_store_does_not_read_warns(
    setting: per_item.AutomaticPerItem,
) -> None:
    one = {"withheld": _withheld()}
    many = {"written": [{"memory_key": "k"}, {"memory_key": "k2", "withheld": _withheld()}]}
    assert _kept_saves(one, {}, setting=setting) == ["LoomStore", "LoomMemoryStore"]
    assert _kept_saves({}, many, setting=setting) == ["Session"]
    # Kept in the namespace under a person's user: the LangGraph store's reads, made on the
    # client's own, serve the token's own kept rows whatever user they name, and a search
    # and a session that name no user read every user's.
    person = {"withheld": _withheld("support", "alice@example.com")}
    assert _kept_saves(person, {"written": [person]}, setting=setting) == []
    # A session that names a user: `resume()`'s pack reads its flush's memories under that
    # user alone. `-` names none.
    assert _kept_saves(person, {"written": [person]}, "alice", setting=setting) == ["Session"]
    alice = {"withheld": _withheld("support", "alice")}
    assert _kept_saves(alice, {"written": [alice]}, "alice", setting=setting) == []
    assert _kept_saves(person, {"written": [person]}, "-", setting=setting) == []


def test_at_false_every_store_warns_of_each_kept_save() -> None:
    """A kept row carries the items it was drawn from, and no read at `False` serves one,
    whatever namespace and user it is kept under and the store reads."""
    every = ["LoomStore", "LoomMemoryStore", "Session"]
    for namespace, user in [("personal", "alice"), ("support", "alice"), ("support", "-")]:
        kept = {"withheld": _withheld(namespace, user)}
        assert _kept_saves(kept, {"written": [kept]}, setting=False) == every
        assert _kept_saves(kept, {"written": [kept]}, user, setting=False) == every


def test_a_kept_warning_names_the_first_line_outside_the_sdk() -> None:
    # Saves that run at different depths below this test, one on the LangGraph store's own
    # event loop: each warning names this file.
    kept = {"withheld": _withheld()}
    answers: dict[str, Answer] = {
        "memory.set": kept,
        "memory.set_from_messages": {"written": [kept]},
    }
    put = lg.PutOp(("u",), "k", {"seat": "aisle"})
    turn = {"role": "user", "content": "hi"}
    agent, _ = _agent("own", answers)

    async def go() -> None:
        await lg.LoomStore(agent).abatch([put])
        await LoomMemoryStore(agent).add("Alice prefers aisle seats")
        await agent.session("thread-1", transcript=False, flush_every=1).append(turn)
        held = agent.session("thread-2", transcript=False, flush_every=0)
        await held.append(turn)
        await held.flush()
        await held.append(turn)
        await held.close()
        await agent.close()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        asyncio.run(go())
        store = lg.LoomStore(_agent("own", answers)[0])
        store.batch([put])
        store.close()
    found = [w.filename for w in caught if w.category is LoomKeptWriteWarning]
    assert found == [__file__] * 6


def test_a_sync_agent_raises_a_kept_warning_in_the_thread_that_called() -> None:
    # The flush runs on the SyncAgent's loop thread, whose stack holds no line of this file:
    # this thread raises the warning once the call returns, as an error under that filter.
    turn = {"role": "user", "content": "hi"}
    client, sent = _mock({"memory.set_from_messages": {"written": [{"withheld": _withheld()}]}})
    with warnings.catch_warnings(record=True) as caught, SyncAgent(**_CLIENT) as agent:
        warnings.simplefilter("always")
        agent.transport._client = client
        with agent.session("thread-1", transcript=False, flush_every=1) as session:
            session.append(turn)
            with warnings.catch_warnings():
                warnings.simplefilter("error", LoomKeptWriteWarning)
                with pytest.raises(LoomKeptWriteWarning):
                    session.append(turn)
            assert session.buffered == []
    assert [w.filename for w in caught if w.category is LoomKeptWriteWarning] == [__file__]
    assert [op for op, _, _ in sent] == ["memory.set_from_messages"] * 2


def test_a_kept_warning_raised_as_an_error_resends_no_flush() -> None:
    kept = {"withheld": _withheld()}
    agent, sent = _agent("own", {"memory.set_from_messages": {"written": [kept]}})
    turn = {"role": "user", "content": "hi"}

    async def go() -> None:
        session = agent.session("thread-1", flush_every=0)
        await session.append(turn)
        with pytest.raises(LoomKeptWriteWarning):
            await session.flush()
        assert session.buffered == []
        assert await session.flush() is None
        await agent.close()

    with warnings.catch_warnings():
        warnings.simplefilter("error", LoomKeptWriteWarning)
        asyncio.run(go())
    assert [op for op, _, _ in sent] == [
        "conversation.create",
        "conversation.append",
        "memory.set_from_messages",
    ]
