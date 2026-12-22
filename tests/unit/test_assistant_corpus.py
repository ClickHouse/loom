"""Corpus mode: an answer whose namespace's catalogue holds a document source or a
repository's document set plans one search of memory and documents, is offered the same
tools whatever it asks, and reads a long document a page at a time. A namespace without
one, or a catalogue the answer could not read, keeps the plan and the tools `context`
gives."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from typing import Any

import pytest

from server.assistant.app import agent, catalogue, ledger_facts, runtime, tools
from server.assistant.domain import context, corpus
from server.core.errors import AssistantUpstreamError
from server.llm import agent as model
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import ASSISTANT_OP_INPUTS, MCP_ASSISTANT_OPS
from server.settings import settings
from server.transport.mcp_context import CONTEXT_FIXED_SETS
from tests.unit._assistant_script import Turn, run_answer

SOURCE = {"type": "source", "namespace": "handbook", "name": "wiki", "kind": "web"}
REGISTRATION = {"type": "registration", "namespace": "handbook", "name": "tickets"}
REPOSITORY_SET = {"type": "repository_set", "namespace": "handbook", "name": "acme/api"}
QUESTION = "what is the refund policy?"
# What a call is sent as its reply budget.
BUDGET = settings.assistant_max_tool_result_chars - tools.RESULT_HEADROOM_CHARS
# The most prompt tokens the corpus tools' definitions take, counted as
# `test_mcp_listing_budget.py` counts a listing: four characters a token.
CORPUS_TOOL_TOKENS = 6_000
# The largest minimum, in tokens, a provider's model sets on a prefix it caches: a shorter
# one is sent marked and never cached.
CACHED_PREFIX_MIN_TOKENS = 4_096

# What the agent read surface lists for each tool and an answer is never offered, with
# the reason. `ASSISTANT_OP_INPUTS` is the other half: the two cover every option the
# surface lists that the op takes.
_WITHHELD: dict[str, dict[str, str]] = {
    "search.query": {
        "reply_chars": "every call is sent the tool result bound as its reply budget",
        "fields": "the citation check reads each hit whole",
        "format": "the citation check reads each hit whole",
        "snippet_chars": "the citation check reads each hit whole",
        "live": "a live read is the request's option, not the model's",
        "namespaces": "the answer reads its own namespace alone",
        "linked_to": "an answer cites a document or a memory, never a link between them",
        "not_linked": "an answer cites a document or a memory, never a link between them",
        "facets": "an answer counts with the SQL tool, whose statement is its citation",
        "facet_counts": "an answer counts with the SQL tool, whose statement is its citation",
    },
    "knowledge.get": {
        "namespace": "the answer reads its own namespace alone",
        "fresh": "a live read is the request's option, not the model's",
        "fields": "the citation check reads the document whole",
        "items": "the citation check reads one document a reply",
        "links": "an answer cites a document or a memory, never a link between them",
    },
}


class Seam:
    """The answer's catalogue reply (or the error its read raises), and what its tools and
    reads were sent; each tool call is answered by `answer`."""

    def __init__(self) -> None:
        self.catalogue: dict[str, Any] | Exception = {"sources": [SOURCE], "truncated": False}
        self.reads: list[tuple[str, dict[str, Any]]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answer: Callable[[str, dict[str, Any]], dict[str, Any]] = lambda *_: {}


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> Seam:
    seam = Seam()
    for name, value in {
        "assistant_enabled": True,
        "assistant_provider": "fake",
        "assistant_model": "",
        "assistant_price_model": "",
        "assistant_max_context_bytes": 200_000,
        "assistant_max_tokens": 1_000_000,
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: True)

    async def affordable(*_: Any) -> None:
        return None

    async def read_op(
        self: tools.Tools, op: str, body: dict[str, Any], *, max_bytes: int
    ) -> dict[str, Any]:
        seam.reads.append((op, body))
        if isinstance(seam.catalogue, Exception):
            raise seam.catalogue
        return seam.catalogue

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        seam.calls.append((name, args))
        return seam.answer(name, args)

    monkeypatch.setattr(runtime, "_afford", affordable)
    monkeypatch.setattr(tools.Tools, "read_op", read_op)
    monkeypatch.setattr(tools.Tools, "_request", request)
    return seam


class Replay:
    """A model that makes one call a turn, each from the turn's messages, then answers;
    it keeps the tools and the system block each turn was sent."""

    def __init__(self, *calls: Callable[[list[dict[str, Any]]], tuple[str, Any]]) -> None:
        self.calls = calls
        self.offered: list[list[dict[str, Any]]] = []
        self.system: list[str] = []

    async def stream(
        self, messages: list[dict[str, Any]], descriptors: list, maximum: int, turn: model.Turn
    ) -> Any:
        self.offered.append(descriptors)
        self.system.append(messages[0]["content"] if messages[0]["role"] == "system" else "")
        turn.sent = turn.usage_complete = True
        turn.usage = model.Usage(100, 10)
        step = len(self.offered) - 1
        if step < len(self.calls):
            name, args = self.calls[step](messages)
            turn.stop = "tool_calls"
            turn.calls = [model.ToolCall(f"call-{step}", name, json.dumps(args))]
            return
        turn.stop, turn.text = "stop", "Nothing stored in Loom answers this."
        yield turn.text


def _run(monkeypatch: pytest.MonkeyPatch, question: str, replay: Replay | None = None) -> Any:
    played = replay or Replay()
    monkeypatch.setattr(model, "model_for", lambda *_: played)

    async def answer() -> agent.State:
        state = agent.State()
        history = [{"role": "user", "content": question}]
        async for _ in agent.run("acme", "handbook", "answer-token", "viewer", history, state):
            pass
        return state

    return asyncio.run(answer())


def _names(descriptors: list[dict[str, Any]]) -> set[str]:
    return {d["function"]["name"] for d in descriptors}


def _tool_names(ops: frozenset[str]) -> set[str]:
    return {OPERATIONS_BY_NAME[op].mcp_tool_name for op in ops}


@pytest.mark.parametrize(
    ("question", "ops"),
    [
        ("how do I get access to the build server?", ["search.query"]),
        ("how do I set LOOM_MCP_TOOLSET?", ["search.query", "help.search"]),
        ("does Loom keep old versions?", ["search.query", "help.search"]),
        ("how many tickets per month?", ["search.query", "insights.catalog"]),
        ("hi", []),
        ("Thanks!", []),
        # The search refuses a query with no word, which would end the answer.
        ("?", []),
        ("... !!", []),
    ],
)
def test_the_plan_follows_the_question(question: str, ops: list[str]) -> None:
    planned = corpus.plan(question)
    assert [op for op, _ in planned] == ops
    if planned:
        assert planned[0][1] == {"query": question, "top_k": 5, "bodies": "excerpt"}
    for op, args in planned[1:]:
        if op == "help.search":
            assert args == {"query": question, "limit": 3}


def test_the_plan_searches_the_item_a_dashboard_line_names_and_not_its_page() -> None:
    planned = corpus.plan("Context: Documents page, kb://acme/guide.md\n\nWhat changed?")
    assert planned == [
        (
            "search.query",
            {"query": "kb://acme/guide.md\nWhat changed?", "top_k": 5, "bodies": "excerpt"},
        )
    ]
    assert len(corpus.plan("x" * 2_000)[0][1]["query"]) == 500
    # The item holds the words the search needs when the question holds none.
    assert corpus.plan("Context: Documents page, kb://acme/guide.md\n\n?")[0][1]["query"] == (
        "kb://acme/guide.md\n?"
    )


def test_the_corpus_roster_is_assistant_reads_with_the_read_surface_tools() -> None:
    assert {"loom_search", "loom_fetch", "loom_code_search", "loom_code_symbol"} <= _tool_names(
        corpus.ROSTER
    )
    for op in corpus.ROSTER:
        assert op in MCP_ASSISTANT_OPS and OPERATIONS_BY_NAME[op].read_only, op
        assert op in context.DESCRIPTIONS, op
    # The plane searches the search replaces stay out of a corpus answer, and the search
    # stays out of any other.
    assert not corpus.ROSTER & {"memory.search", "knowledge.search", "knowledge.grep"}
    assert "search.query" not in context.ROSTER


def test_a_corpus_answer_is_offered_the_same_tools_whatever_it_asks(
    offline: Seam, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: True)
    sent = []
    for question in ("where is `parse_ref` defined?", QUESTION):
        replay = Replay()
        _run(monkeypatch, question, replay)
        sent.append(json.dumps(replay.offered[0]))
    assert sent[0] == sent[1]
    assert _names(json.loads(sent[0])) == _tool_names(corpus.ROSTER)


@pytest.mark.parametrize("sql", [True, False])
def test_the_tools_offered_in_and_outside_corpus_mode(
    offline: Seam, monkeypatch: pytest.MonkeyPatch, sql: bool
) -> None:
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: sql)
    withheld = set() if sql else {"loom_insights_query"}
    in_corpus = Replay()
    _run(monkeypatch, QUESTION, in_corpus)
    assert _names(in_corpus.offered[0]) == _tool_names(corpus.ROSTER) - withheld
    offline.catalogue = {"sources": [REGISTRATION], "truncated": False}
    outside = Replay()
    _run(monkeypatch, QUESTION, outside)
    assert _names(outside.offered[0]) == _tool_names(context.ROSTER) - withheld
    # `loom_fetch` pages a long document and reads a cited revision in either mode.
    fetch = [
        next(d for d in replay.offered[0] if d["function"]["name"] == "loom_fetch")
        for replay in (in_corpus, outside)
    ]
    assert fetch[0] == fetch[1]
    assert {"source_uri", "chars", "lines", "revision"} <= set(
        fetch[1]["function"]["parameters"]["properties"]
    )


@pytest.mark.parametrize("sql", [True, False])
@pytest.mark.parametrize("cards", [[SOURCE], [REGISTRATION]], ids=["corpus", "default"])
def test_the_system_block_names_only_tools_the_answer_is_offered(
    offline: Seam, monkeypatch: pytest.MonkeyPatch, sql: bool, cards: list[dict[str, Any]]
) -> None:
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: sql)
    offline.catalogue = {"sources": cards, "truncated": False}
    replay = Replay()
    _run(monkeypatch, QUESTION, replay)
    named = set(re.findall(r"\bloom_[a-z_]+", replay.system[0]))
    offered = _names(replay.offered[0])
    assert "loom_namespace_inventory" in named
    assert named <= offered, named - offered


@pytest.mark.parametrize(
    ("reply", "corpus_mode"),
    [
        ({"sources": [SOURCE]}, True),
        ({"sources": [], "repository_sets": [REPOSITORY_SET]}, True),
        ({"sources": [REGISTRATION]}, False),
        ({"sources": []}, False),
    ],
)
def test_the_catalogue_cards_decide_corpus_mode(
    offline: Seam, monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any], corpus_mode: bool
) -> None:
    offline.catalogue = reply
    state = _run(monkeypatch, QUESTION)
    assert state.corpus is corpus_mode
    # A registration is kept as served, though it decides nothing.
    assert state.catalogue.cards == (*reply["sources"], *reply.get("repository_sets", []))
    initial = [op for op, _ in context.initial([QUESTION])]
    assert state.planned == (["search.query"] if corpus_mode else initial)
    assert [name for name, _ in offline.calls] == [
        OPERATIONS_BY_NAME[op].mcp_tool_name for op in state.planned
    ]
    facts = ledger_facts.facts(state)
    assert facts["catalogue_read"] == "ok"
    assert facts["corpus_mode"] == str(corpus_mode).lower()
    assert facts["planned_ops"] == ",".join(state.planned)


def test_an_unread_catalogue_plans_outside_corpus_mode(
    offline: Seam, monkeypatch: pytest.MonkeyPatch
) -> None:
    offline.catalogue = AssistantUpstreamError(
        "an assistant read was refused", reason="tool_failed"
    )
    state = _run(monkeypatch, QUESTION)
    assert state.catalogue.failed and state.catalogue.cards == () and not state.corpus
    assert state.planned == [op for op, _ in context.initial([QUESTION])]
    assert "loom_search" not in {name for name, _ in offline.calls}
    assert [op for op, _ in offline.reads] == ["knowledge.catalog"]
    # The ledger tells the failed read from a namespace without a corpus.
    facts = ledger_facts.facts(state)
    assert (facts["catalogue_read"], facts["corpus_mode"]) == ("failed", "false")


def _read(
    monkeypatch: pytest.MonkeyPatch, namespaces: list[str], replies: list[Any]
) -> tuple[catalogue.CatalogueRead, list[dict[str, Any]]]:
    bodies: list[dict[str, Any]] = []

    async def read_op(
        self: tools.Tools, op: str, body: dict[str, Any], *, max_bytes: int
    ) -> dict[str, Any]:
        assert op == "knowledge.catalog"
        bodies.append(body)
        reply = replies[len(bodies) - 1]
        if isinstance(reply, Exception):
            raise reply
        return dict(reply)

    monkeypatch.setattr(tools.Tools, "read_op", read_op)
    answer = tools.Tools("acme", namespaces[0], "answer-token", "run-1")
    return asyncio.run(catalogue.read(answer, namespaces)), bodies


def test_the_catalogue_read_names_each_namespace_once(monkeypatch: pytest.MonkeyPatch) -> None:
    validate = OPERATIONS_BY_NAME["knowledge.catalog"].input_model.model_validate
    read, bodies = _read(monkeypatch, ["handbook"], [{"sources": [SOURCE]}])
    assert bodies == [
        {
            "org": "acme",
            "namespace": "handbook",
            "namespaces": [],
            "include_items": False,
            "fields": ["items"],
        }
    ]
    validate(bodies[0])
    assert read == catalogue.CatalogueRead((SOURCE,), more=False, failed=False)

    names = [f"team-{n}" for n in range(1, 26)]
    replies = [{"sources": [SOURCE]}, {"sources": [], "truncated": True}]
    read, bodies = _read(monkeypatch, names, replies)
    assert [(b["namespace"], b["namespaces"]) for b in bodies] == [
        (names[0], names[1:21]),
        (names[21], names[22:]),
    ]
    for body in bodies:
        validate(body)
    assert read.more and not read.failed and read.cards == (SOURCE,)


def test_a_failed_request_fails_the_whole_catalogue_read(monkeypatch: pytest.MonkeyPatch) -> None:
    names = [f"team-{n}" for n in range(1, 26)]
    refused = AssistantUpstreamError("an assistant read was refused", reason="tool_failed")
    read, bodies = _read(monkeypatch, names, [{"sources": [SOURCE]}, refused])
    assert len(bodies) == 2
    assert read == catalogue.CatalogueRead((), more=False, failed=True)
    assert not catalogue.corpus_of(read)


def test_the_host_search_is_the_listed_tool_in_the_answers_namespace(
    offline: Seam, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(monkeypatch, QUESTION)
    assert offline.calls[0] == (
        "loom_search",
        {
            "query": QUESTION,
            "top_k": 5,
            "bodies": "excerpt",
            "namespace_scope": "this",
            "namespaces": [],
            "explain": False,
            "reply_chars": BUDGET,
            "org": "acme",
        },
    )


@pytest.mark.parametrize("op", sorted(_WITHHELD))
def test_offered_and_withheld_arguments_cover_the_read_surface(op: str) -> None:
    tool = OPERATIONS_BY_NAME[op].mcp_tool_name
    offered, withheld = ASSISTANT_OP_INPUTS[op], set(_WITHHELD[op])
    fields = set(OPERATIONS_BY_NAME[op].input_model.model_fields)
    # A listed option the op does not take yet is neither offered nor sent; once the op
    # takes it, this fails until it is offered or withheld.
    unplaced = (set(CONTEXT_FIXED_SETS[tool]) & fields) - offered - withheld
    assert not unplaced, unplaced
    assert not offered & withheld
    assert offered <= fields, offered - fields


def test_the_offered_search_names_the_identifier_filters_and_no_budget() -> None:
    offered = {
        d["function"]["name"]: set(d["function"]["parameters"]["properties"])
        for d in tools.Tools("acme", "handbook", "t", "r").descriptors(corpus.ROSTER)
    }
    assert {"contains", "contains_whole", "literal", "uri_prefix"} <= offered["loom_search"]
    for name in ("loom_search", "loom_fetch"):
        never = {"reply_chars", "fields", "format", "namespace", "namespaces", "namespace_scope"}
        assert not offered[name] & never, name


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("loom_search", {"query": "q", "fields": ["source_uri"]}),
        ("loom_search", {"query": "q", "format": "markdown"}),
        ("loom_search", {"query": "q", "live": True}),
        ("loom_fetch", {"source_uri": "kb://acme/guide.md", "fields": ["content"]}),
    ],
)
def test_a_withheld_argument_is_refused(offline: Seam, tool: str, args: dict[str, Any]) -> None:
    answer = tools.Tools("acme", "handbook", "answer-token", "run-1")
    with pytest.raises(AssistantUpstreamError, match="outside its bounded schema"):
        asyncio.run(answer.call(tool, args, origin="model_tool"))
    assert offline.calls == []


def test_a_reply_budget_the_model_names_is_replaced_by_the_bound(offline: Seam) -> None:
    answer = tools.Tools("acme", "handbook", "answer-token", "run-1")
    asyncio.run(
        answer.call("loom_search", {"query": "q", "reply_chars": 10**6}, origin="model_tool")
    )
    assert offline.calls[0][1]["reply_chars"] == BUDGET
    # The search reads the answer's namespace: none is sent for the connection to drop.
    assert "namespace" not in offline.calls[0][1]


def test_a_namespace_set_the_model_names_is_replaced_by_none(offline: Seam) -> None:
    """The connection forces `namespaces` empty, as it forces the scope, so a set the
    model names never widens the search past the answer's namespace."""
    answer = tools.Tools("acme", "handbook", "answer-token", "run-1")
    other = {"query": "q", "namespaces": ["other"], "namespace_scope": "all_mine"}
    asyncio.run(answer.call("loom_search", other, origin="model_tool"))
    sent = offline.calls[0][1]
    assert (sent["namespaces"], sent["namespace_scope"]) == ([], "this")


def test_a_search_of_the_planned_query_with_other_options_is_no_repeat(offline: Seam) -> None:
    """The model searches the host plan's query again for an identifier: its options
    choose other hits, so the call runs; the same call again is a repeat."""
    answer = tools.Tools("acme", "handbook", "answer-token", "run-1")
    planned = {"query": QUESTION, "top_k": 5, "bodies": "excerpt"}
    asyncio.run(answer.call("loom_search", planned, origin="host_context"))
    exact = {"query": QUESTION, "contains": "OPS-12", "contains_whole": True}
    asyncio.run(answer.call("loom_search", exact, origin="model_tool"))
    assert len(offline.calls) == 2
    with pytest.raises(AssistantUpstreamError, match="repeated a completed tool request"):
        asyncio.run(answer.call("loom_search", exact, origin="model_tool"))


def test_an_identifier_search_reaches_the_tool_as_the_model_sent_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, dict[str, Any]]] = []
    catalogued: list[dict[str, Any]] = []

    def answer(name: str, args: dict[str, Any]) -> dict[str, Any]:
        sent.append((name, args))
        return {"memory": {"results": []}, "knowledge": {"results": []}}

    def reads(op: str, body: dict[str, Any]) -> dict[str, Any]:
        catalogued.append(body)
        return {"sources": [SOURCE], "truncated": False}

    identifier = {"query": "E-4012", "contains": "E-4012", "contains_whole": True}
    done, _ = run_answer(
        monkeypatch,
        "Where is error E-4012 described?",
        turns=[Turn(calls=[("loom_search", identifier)]), "Nothing stored describes it."],
        tools_answer=answer,
        reads=reads,
    )
    assert catalogued[0]["namespace"] == "acme-handbook"
    assert done.state is not None and done.state.corpus
    searches = [args for name, args in sent if name == "loom_search"]
    assert len(searches) == 2
    assert {k: searches[1][k] for k in identifier} == identifier
    assert "".join(done.text) == "Nothing stored describes it."


def test_a_corpus_answer_to_a_question_with_no_word_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A question that is punctuation alone plans no search, which would be refused and
    end the answer: the model answers from no read."""
    sent: list[str] = []

    def answer(name: str, args: dict[str, Any]) -> dict[str, Any]:
        sent.append(name)
        return {}

    done, _ = run_answer(
        monkeypatch,
        "?",
        turns=["What would you like to know?"],
        tools_answer=answer,
        reads=lambda *_: {"sources": [SOURCE], "truncated": False},
    )
    assert done.state is not None and done.state.corpus and done.state.planned == []
    assert sent == []
    assert "".join(done.text) == "What would you like to know?"


def test_the_corpus_tools_fit_their_prompt_budget(
    offline: Seam, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The corpus tools take no more of the prompt than the default ones, and the prefix
    they lead, with the system block after them, stays long enough for any provider's
    model to cache it."""
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: True)
    answer = tools.Tools("acme", "handbook", "answer-token", "run-1")
    replay = Replay()
    _run(monkeypatch, QUESTION, replay)

    def chars(descriptors: list[dict[str, Any]]) -> int:
        return len(json.dumps(descriptors, separators=(",", ":")))

    offered = replay.offered[0]
    assert "loom_insights_query" in _names(offered)
    assert chars(offered) // 4 <= CORPUS_TOOL_TOKENS
    assert chars(offered) <= chars(answer.descriptors(context.ROSTER))
    assert (chars(offered) + len(replay.system[0])) // 4 >= CACHED_PREFIX_MIN_TOKENS


def test_a_long_document_is_read_a_page_at_a_time(
    offline: Seam, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = "kb://acme/handbook.md"
    follow = {"source_uri": uri, "reply_offset": 18_000, "reply_set": "a" * 32}

    def answer(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name != "loom_fetch":
            return {"memory": {"results": []}, "knowledge": {"results": []}}
        if "reply_offset" in args:
            return {"found": True, "source_uri": uri, "content": "the rest", "complete": True}
        return {
            "found": True,
            "source_uri": uri,
            "content": "x" * 18_000,
            "complete": False,
            "body_total": 200_000,
            "cut": {"reason": "reply_budget", "next": {"tool": "loom_fetch", "arguments": follow}},
        }

    def following(messages: list[dict[str, Any]]) -> tuple[str, Any]:
        nxt = json.loads(messages[-1]["content"])["cut"]["next"]
        return nxt["tool"], nxt["arguments"]

    offline.answer = answer
    state = _run(
        monkeypatch, QUESTION, Replay(lambda _: ("loom_fetch", {"source_uri": uri}), following)
    )
    pages = [receipt for receipt in state.receipts if receipt.op == "knowledge.get"]
    assert [receipt.result["complete"] for receipt in pages] == [False, True]
    assert pages[1].arguments == {
        **follow,
        "reply_chars": BUDGET,
        "namespace": "handbook",
        "org": "acme",
    }
    assert state.turns == 3
