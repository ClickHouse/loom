"""LoomKnowledgeRetriever, LoomMemoryRetriever and LoomCodeRetriever: DSPy retrievers
over a fake Loom agent, the search fields each sends, the passages and sources each
returns, abstention, which agent serves a call and acall, and the ReAct tool.
LoomSaveLesson saves one lesson with memory.set."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import hashlib
import importlib
import json
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import dspy
import httpx
import pytest
from _automatic_fake import RECALL_PINS, automatic_read, automatic_read_sync, recorded
from dspy.utils.dummies import DummyLM
from loom import Agent, LoomError, LoomPerItemWarning, per_item
from loom.code import search_body as code_search_body
from loom.errors import ValidationError
from loom.integrations.dspy import (
    LoomCodeRetriever,
    LoomKnowledgeRetriever,
    LoomMemoryRetriever,
    LoomSaveLesson,
)
from loom.knowledge import SearchHit
from loom.memory import MemorySearchHit, MemorySearchResult
from loom.session_protection import (
    AutomaticCaptureSuppressed,
    SessionProtection,
    observation_scope,
)
from loom.sync import SyncAgent
from pydantic import ValidationError as RequestValidationError


class _FakeSearch:
    def __init__(self, result: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self._result = result

    async def search(self, query: str, **kw: Any) -> Any:
        self.calls.append({"query": query, **kw})
        return self._result


class _SyncSearch(_FakeSearch):
    def search(self, query: str, **kw: Any) -> Any:  # type: ignore[override]
        self.calls.append({"query": query, **kw})
        return self._result


class _Failing:
    def search(self, query: str, **kw: Any) -> Any:
        raise RuntimeError("loom is down")


class _Fake(SimpleNamespace):
    """A fake Loom agent of the fake clients given: they answer its automatic reads."""

    automatic_read = automatic_read


def _agent(**clients: Any) -> SimpleNamespace:
    return _Fake(namespace="support", **clients)


def _sync_agent(**clients: Any) -> SyncAgent:
    """A SyncAgent whose clients are fakes; no loop or transport behind it."""
    agent = object.__new__(SyncAgent)
    agent._agent = SimpleNamespace(namespace="support")
    for name, client in clients.items():
        setattr(agent, name, client)
    agent.automatic_read = functools.partial(automatic_read_sync, agent)  # type: ignore[method-assign]
    return agent


def _chunk(uri: str, idx: int, text: str, sim: float = 0.8, namespace: str = "") -> SearchHit:
    return SearchHit(
        source_uri=uri,
        chunk_idx=idx,
        content=text,
        tags=["policy"],
        distance=1 - sim,
        similarity=sim,
        namespace=namespace,
        section="Refunds",
    )


def _memory(key: str, text: str, sim: float = 0.8, valid_at: str = "") -> MemorySearchHit:
    return MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=text,
        similarity=sim,
        valid_at=valid_at,
    )


def _memories(hits: list[MemorySearchHit], abstain: bool = False) -> MemorySearchResult:
    result = MemorySearchResult(hits)
    result.abstain = abstain
    return result


def test_knowledge_passages_carry_the_chunk_and_where_it_came_from() -> None:
    knowledge = _SyncSearch([_chunk("doc://refunds", 2, "Annual plans refund pro rata.", 0.91234)])
    found = LoomKnowledgeRetriever(_sync_agent(knowledge=knowledge), k=3)("refund policy")
    # namespace_scope is always sent: the server's own default is all_mine
    # The typed client's body, which always names `tags`.
    assert knowledge.calls == [
        {"query": "refund policy", "tags": [], "top_k": 3, "namespace_scope": "this"}
    ]
    assert isinstance(found, dspy.Prediction)
    assert found.passages == ["Annual plans refund pro rata."]
    assert found.sources == ["support/doc://refunds#2"]
    assert found.scores == [0.9123]
    assert found.metadata == [
        {
            "source_uri": "doc://refunds",
            "chunk_idx": 2,
            "similarity": 0.9123,
            "section": "Refunds",
            "namespace": "support",
            "tags": ["policy"],
        }
    ]


def test_a_fanned_out_hit_is_named_by_its_own_namespace() -> None:
    knowledge = _SyncSearch([_chunk("doc://refunds", 0, "text", namespace="billing")])
    found = LoomKnowledgeRetriever(_sync_agent(knowledge=knowledge), namespace_scope="all_mine")(
        "q"
    )
    assert knowledge.calls[0]["namespace_scope"] == "all_mine"
    assert found.sources == ["billing/doc://refunds#0"]


def test_a_knowledge_passage_carries_the_stale_signal_its_hit_carries() -> None:
    guidance: Any = {"next_step": "recheck_source", "reasons": ["code_recheck_needed"]}
    stale = dataclasses.replace(
        _chunk("doc://refunds", 0, "Annual plans refund pro rata."),
        code_state="changed",
        stale_note=" (code_state=changed) (the body of refund_amount changed in 4f1c2a9b0d3e)",
        use_guidance=guidance,
    )
    fresh = dataclasses.replace(_chunk("doc://faq", 1, "text"), code_state="fresh")
    found = LoomKnowledgeRetriever(_sync_agent(knowledge=_SyncSearch([stale, fresh])))("q")
    assert found.metadata[0]["code_state"] == "changed"
    assert found.metadata[0]["stale_note"] == stale.stale_note
    assert found.metadata[0]["use_guidance"] == guidance
    # Only what the hit carries: this one has a state and no note or guidance.
    assert found.metadata[1]["code_state"] == "fresh"
    assert "stale_note" not in found.metadata[1] and "use_guidance" not in found.metadata[1]


def test_knowledge_search_fields_are_sent_only_when_set() -> None:
    knowledge = _SyncSearch([])
    LoomKnowledgeRetriever(
        _sync_agent(knowledge=knowledge),
        k=5,
        search_tags=["policy"],
        uri_prefix=["doc://"],
        search_kwargs={"search_mode": "lexical", "top_k": 99},
    )("q")
    # k wins over a top_k passed through search_kwargs
    assert knowledge.calls == [
        {
            "query": "q",
            "search_mode": "lexical",
            "top_k": 5,
            "tags": ["policy"],
            "uri_prefix": ["doc://"],
            "namespace_scope": "this",
        }
    ]


def test_k_per_call_overrides_the_retrievers_own_and_cuts_extra_hits() -> None:
    hits = [_chunk("doc://a", i, f"chunk {i}") for i in range(3)]
    knowledge = _SyncSearch(hits)
    search = LoomKnowledgeRetriever(_sync_agent(knowledge=knowledge), k=3)
    assert search("q", k=2).passages == ["chunk 0", "chunk 1"]
    assert knowledge.calls[0]["top_k"] == 2


@pytest.mark.parametrize("k", [0, -1, 1.5, True, "3"])
def test_k_must_be_a_positive_int(k: Any) -> None:
    with pytest.raises(ValueError, match="k must be a positive int"):
        LoomKnowledgeRetriever(_sync_agent(knowledge=_SyncSearch([])), k=k)
    search = LoomKnowledgeRetriever(_sync_agent(knowledge=_SyncSearch([])))
    with pytest.raises(ValueError, match="k must be a positive int"):
        search("q", k=k)


def test_an_empty_result_is_an_empty_prediction() -> None:
    found = LoomKnowledgeRetriever(_sync_agent(knowledge=_SyncSearch([])))("q")
    assert (found.passages, found.sources, found.scores, found.metadata) == ([], [], [], [])


def test_a_search_error_is_raised_not_swallowed() -> None:
    search = LoomKnowledgeRetriever(_sync_agent(knowledge=_Failing()))
    with pytest.raises(RuntimeError, match="loom is down"):
        search("q")


def test_memory_passages_carry_the_key_and_score() -> None:
    memory = _SyncSearch(_memories([_memory("prefs/seat", "Alice prefers aisle seats", 0.87654)]))
    found = LoomMemoryRetriever(
        _sync_agent(memory=memory),
        k=2,
        search_tags=["customer"],
        memory_type="preference",
        user_id="alice",
        session_id="s-1",
        run_id="r-1",
        agent_id="bot",
    )("seat")
    assert memory.calls == [
        {
            **RECALL_PINS,
            "query": "seat",
            "top_k": 2,
            "tags": ["customer"],
            "memory_type": "preference",
            "user_id": "alice",
            "session_id": "s-1",
            "run_id": "r-1",
            "agent_id": "bot",
        }
    ]
    assert found.passages == ["Alice prefers aisle seats"]
    assert found.sources == ["support/prefs/seat"]
    assert found.scores == [0.8765]
    assert found.metadata == [
        {
            "namespace": "support",
            "memory_key": "prefs/seat",
            "memory_type": "semantic",
            "similarity": 0.8765,
            "source": "fact",
        }
    ]


def test_memory_metadata_has_valid_at_only_when_the_row_has_one() -> None:
    memory = _SyncSearch(_memories([_memory("k", "text", valid_at="2026-11-01T00:00:00Z")]))
    (metadata,) = LoomMemoryRetriever(_sync_agent(memory=memory))("q").metadata
    assert metadata["valid_at"] == "2026-11-01T00:00:00Z"


def test_memory_abstain_returns_nothing_unless_disabled() -> None:
    weak = _memories([_memory("k", "a weak match", 0.2)], abstain=True)
    strict = LoomMemoryRetriever(_sync_agent(memory=_SyncSearch(weak)))
    assert strict("anything").passages == []
    loose = LoomMemoryRetriever(_sync_agent(memory=_SyncSearch(weak)), honour_abstain=False)
    assert loose("anything").sources == ["support/k"]


def test_memory_below_the_floor_is_left_out_unless_disabled() -> None:
    weak = dataclasses.replace(_memory("k2", "a weak match", 0.2), below_threshold=True)
    # three rows for k=2: the floor is applied before the cut
    result = _memories([_memory("k1", "aisle seats", 0.9), weak, _memory("k3", "vegetarian", 0.8)])
    strict = LoomMemoryRetriever(_sync_agent(memory=_SyncSearch(result)), k=2)
    assert strict("seat").sources == ["support/k1", "support/k3"]
    loose = LoomMemoryRetriever(_sync_agent(memory=_SyncSearch(result)), k=2, honour_abstain=False)
    assert loose("seat").sources == ["support/k1", "support/k2"]


def test_a_call_on_an_async_agent_says_to_await_acall() -> None:
    retriever = LoomMemoryRetriever(_agent(memory=_FakeSearch(_memories([]))))
    with pytest.raises(TypeError, match="acall"):
        retriever("q")


def test_acall_runs_on_an_async_agent_and_on_a_sync_agent() -> None:
    knowledge = _FakeSearch([_chunk("doc://a", 0, "text")])
    found = asyncio.run(LoomKnowledgeRetriever(_agent(knowledge=knowledge)).acall("q", k=1))
    assert found.sources == ["support/doc://a#0"]
    assert knowledge.calls[0]["top_k"] == 1
    sync = _SyncSearch([_chunk("doc://a", 0, "text")])
    # acall on a SyncAgent runs the blocking call off the event loop
    found = asyncio.run(LoomKnowledgeRetriever(_sync_agent(knowledge=sync)).acall("q"))
    assert found.sources == ["support/doc://a#0"]


def test_a_retriever_works_inside_a_dspy_module() -> None:
    class Context(dspy.Module):
        def __init__(self, search: LoomKnowledgeRetriever) -> None:
            super().__init__()
            self.search = search

        def forward(self, question: str) -> dspy.Prediction:
            found = self.search(question)
            return dspy.Prediction(context=found.passages, cited=found.sources)

    knowledge = _SyncSearch([_chunk("doc://refunds", 0, "Annual plans refund pro rata.")])
    out = Context(LoomKnowledgeRetriever(_sync_agent(knowledge=knowledge)))(question="refunds?")
    assert out.context == ["Annual plans refund pro rata."]
    assert out.cited == ["support/doc://refunds#0"]


def test_as_tool_gives_react_one_cited_line_per_hit() -> None:
    knowledge = _SyncSearch([_chunk("doc://refunds", 0, "Annual plans refund pro rata.")])
    tool = LoomKnowledgeRetriever(_sync_agent(knowledge=knowledge), k=2).as_tool()
    assert isinstance(tool, dspy.Tool)
    assert tool.name == "loom_search_documents"
    assert "[source]" in tool.desc
    assert tool.args == {"query": {"type": "string"}}
    assert tool(query="refunds") == ["[support/doc://refunds#0] Annual plans refund pro rata."]


def test_react_calls_the_tool_and_sees_the_cited_passages() -> None:
    knowledge = _SyncSearch([_chunk("doc://refunds", 0, "Annual plans refund pro rata.")])
    tool = LoomKnowledgeRetriever(_sync_agent(knowledge=knowledge)).as_tool()
    # A scripted LM: one turn calls the Loom tool, the next submits the answer.
    lm = DummyLM(
        [
            {
                "next_thought": "look it up",
                "tool_calls": {
                    "tool_calls": [{"name": "loom_search_documents", "args": {"query": "refund"}}]
                },
            },
            {
                "next_thought": "answer",
                "tool_calls": {"tool_calls": [{"name": "submit", "args": {"answer": "Pro rata."}}]},
            },
        ]
    )
    with dspy.context(lm=lm):
        out = dspy.ReAct("question -> answer", tools=[tool])(question="Do annual plans refund?")
    assert out.answer == "Pro rata."
    assert [call["query"] for call in knowledge.calls] == ["refund"]
    first = out.history.messages[0]["tool_calls"].tool_call_results.tool_call_results[0]
    assert (first.name, first.is_error) == ("loom_search_documents", False)
    assert first.value == ["[support/doc://refunds#0] Annual plans refund pro rata."]


def test_as_tool_on_an_async_agent_is_async_and_can_be_renamed() -> None:
    memory = _FakeSearch(_memories([_memory("prefs/seat", "Alice prefers aisle seats")]))
    tool = LoomMemoryRetriever(_agent(memory=memory)).as_tool(name="recall")
    assert tool.name == "recall"
    assert asyncio.run(tool.acall(query="seat")) == [
        "[support/prefs/seat] Alice prefers aisle seats"
    ]


def test_without_dspy_the_import_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "dspy", None)
    monkeypatch.delitem(sys.modules, "loom.integrations.dspy")
    with pytest.raises(ImportError, match=r"clickhouse-loom\[dspy\]"):
        importlib.import_module("loom.integrations.dspy")


# The SDK's own clients, with only the HTTP boundary stubbed: a renamed client
# argument or a changed request body fails here.


class _Wire:
    def __init__(self, reply: dict[str, Any]) -> None:
        self.sent: list[tuple[str, dict[str, Any], httpx.Headers]] = []
        self.reply = reply

    @property
    def posts(self) -> list[tuple[str, dict[str, Any]]]:
        return [(path, body) for path, body, _ in self.sent]


_CHUNK = {
    "source_uri": "doc://refunds",
    "chunk_idx": 0,
    "content": "Annual plans refund pro rata.",
    "tags": [],
    "distance": 0.1,
    "similarity": 0.9,
}
_MEMORY = {
    "memory_key": "prefs/seat",
    "memory_type": "preference",
    "content_excerpt": "Alice prefers aisle seats",
    "distance": 0.1,
    "similarity": 0.9,
}


def _real_agent(wire: _Wire) -> Agent:
    agent = Agent(org="acme", namespace="support", agent="bot", base_url="http://x", api_key="k")
    recorded(agent.transport, wire.reply, wire.sent)
    return agent


def test_the_knowledge_retriever_posts_knowledge_search_through_the_sdk() -> None:
    left_out = {"field": "include_per_item", "reason": "left_out", "left_out": 3}
    wire = _Wire({"results": [_CHUNK], "embedding_model": "m", "applied": [left_out]})
    retriever = LoomKnowledgeRetriever(
        _real_agent(wire), k=2, search_tags=["policy"], uri_prefix=["doc://"]
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(per_item, "_WARNED", set())
        with pytest.warns(LoomPerItemWarning, match="LoomKnowledgeRetriever left out 3"):
            found = asyncio.run(retriever.acall("refunds"))
    ((path, body, headers),) = wire.sent
    assert path == "/v1/knowledge.search"
    # The client's own read: its per-item setting and the mark.
    assert (body["include_per_item"], headers["X-Loom-Read"]) == ("own", "automatic")
    assert body["org"] == "acme" and body["namespace"] == "support"
    assert {k: body[k] for k in ("query", "top_k", "tags", "uri_prefix", "namespace_scope")} == {
        "query": "refunds",
        "top_k": 2,
        "tags": ["policy"],
        "uri_prefix": ["doc://"],
        "namespace_scope": "this",
    }
    assert found.sources == ["support/doc://refunds#0"]


def test_search_kwargs_are_the_typed_search_s_arguments() -> None:
    """A datetime is sent as its ISO text and `order="recent"` with its search mode; an
    answer that did not filter by `contains` raises; a table raises before anything is
    sent."""
    until = datetime(2026, 1, 2, tzinfo=UTC)
    wire = _Wire({"results": []})
    kwargs = {"until": until, "order": "recent", "contains": "E42"}
    asyncio.run(LoomKnowledgeRetriever(_real_agent(wire), search_kwargs=kwargs).acall("refunds"))
    ((_, body, _),) = wire.sent
    assert (body["until"], body["search_mode"]) == (until.isoformat(), "lexical")
    ignored = _Wire({"results": [], "ignored_args": ["contains"]})
    unfiltered = LoomKnowledgeRetriever(_real_agent(ignored), search_kwargs=kwargs)
    with pytest.raises(LoomError, match="does not filter knowledge.search by contains"):
        asyncio.run(unfiltered.acall("refunds"))
    table = LoomKnowledgeRetriever(_real_agent(wire), search_kwargs={"format": "table"})
    with pytest.raises(ValueError, match="SearchHit cannot hold"):
        asyncio.run(table.acall("refunds"))
    assert len(wire.sent) == 1


def test_the_memory_retriever_posts_memory_search_through_the_sdk() -> None:
    wire = _Wire({"results": [_MEMORY]})
    retriever = LoomMemoryRetriever(_real_agent(wire), k=2, user_id="alice")
    found = asyncio.run(retriever.acall("seat"))
    ((path, body, headers),) = wire.sent
    assert path == "/v1/memory.search"
    assert (body["include_per_item"], headers["X-Loom-Read"]) == ("own", "automatic")
    # The typed client's wire defaults, whatever the namespace's retrieval defaults.
    assert {k: body[k] for k in ("query", "top_k", "user_id", *RECALL_PINS)} == {
        **RECALL_PINS,
        "query": "seat",
        "top_k": 2,
        "user_id": "alice",
    }
    assert found.sources == ["support/prefs/seat"]


_UNIT = {
    "path": "src/quota.py",
    "symbol": "enforce",
    "kind": "function",
    "signature": "def enforce(n: int) -> None",
    "body": "def enforce(n: int) -> None:\n    return n",
    "start_line": 10,
    "end_line": 12,
    "score": 0.81234,
}


def test_the_code_retriever_posts_code_search_through_the_sdk() -> None:
    left_out = {"field": "include_per_item", "reason": "left_out", "left_out": 2}
    wire = _Wire({"results": [_UNIT], "applied": [left_out]})
    retriever = LoomCodeRetriever(
        _real_agent(wire),
        k=2,
        path_prefix="src/",
        namespaces=["repo"],
        search_kwargs={"bodies": "none", "include_lessons": False, "top_k": 9},
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(per_item, "_WARNED", set())
        with pytest.warns(LoomPerItemWarning, match="LoomCodeRetriever left out 2"):
            found = asyncio.run(retriever.acall("quotas"))
    ((path, body, headers),) = wire.sent
    assert path == "/v1/code.search"
    assert (body["include_per_item"], headers["X-Loom-Read"]) == ("own", "automatic")
    # Blank org, and no namespace: the server fills the deployment's code namespace.
    assert body["org"] == ""
    assert "namespace" not in body
    expected = code_search_body(
        "quotas",
        top_k=2,
        path_prefix="src/",
        namespaces=["repo"],
        bodies="none",
        include_lessons=False,
    )
    assert {name: body[name] for name in expected} == expected
    assert found.passages == [_UNIT["body"]]
    assert found.sources == ["src/quota.py:10-12#enforce"]
    assert found.scores == [0.8123]
    assert found.metadata[0]["symbol"] == "enforce"
    assert found.metadata[0]["kind"] == "function"


def test_a_code_hit_cites_its_span_and_a_fan_out_namespace() -> None:
    hits = [
        {
            "path": "src/quota.py",
            "symbol": "enforce",
            "namespace": "repo",
            "body": "body",
            "start_line": 4,
            "score": True,
        },
        {"path": "a.py", "signature": "def g():", "score": 0.2},
        {"symbol": "no path"},
    ]
    found = asyncio.run(LoomCodeRetriever(_real_agent(_Wire({"results": hits})), k=5).acall("q"))
    assert found.sources == ["repo/src/quota.py:4#enforce", "a.py"]
    assert found.passages == ["body", "def g():"]
    assert found.scores == [0.0, 0.2]


def test_an_abstaining_code_search_returns_no_passages() -> None:
    strict = LoomCodeRetriever(_real_agent(_Wire({"results": [_UNIT], "abstain": True})))
    assert asyncio.run(strict.acall("q")).passages == []
    loose = LoomCodeRetriever(
        _real_agent(_Wire({"results": [_UNIT], "abstain": True})), honour_abstain=False
    )
    assert asyncio.run(loose.acall("q")).passages == [_UNIT["body"]]


def test_k_on_the_code_call_sets_top_k_and_cuts_the_hits() -> None:
    wire = _Wire({"results": [_UNIT, {"path": "b.py", "body": "two", "score": 0.1}]})
    found = asyncio.run(LoomCodeRetriever(_real_agent(wire), k=5).acall("q", k=1))
    assert wire.sent[0][1]["top_k"] == 1
    assert found.passages == [_UNIT["body"]]


def test_a_search_kwarg_code_search_does_not_take_is_refused() -> None:
    wire = _Wire({"results": []})
    retriever = LoomCodeRetriever(_real_agent(wire), search_kwargs={"not_a_field": 1})
    with pytest.raises(TypeError):
        asyncio.run(retriever.acall("q"))
    assert wire.sent == []


def test_the_code_tool_returns_one_cited_line() -> None:
    wire = _Wire({"results": [_UNIT]})
    with SyncAgent(
        org="acme", namespace="support", agent="bot", base_url="http://x", api_key="k"
    ) as agent:
        recorded(agent.transport, wire.reply, wire.sent)
        tool = LoomCodeRetriever(agent).as_tool()
        assert tool.name == "loom_search_code"
        assert tool(query="quotas") == [
            "[src/quota.py:10-12#enforce] def enforce(n: int) -> None:\n    return n"
        ]


def _lesson_key(text: str, prefix: str = "dspy") -> str:
    return f"{prefix}/{hashlib.sha256(text.encode()).hexdigest()[:20]}"


def test_saving_a_lesson_posts_memory_set() -> None:
    text = "Quota checks live in enforce."
    wire = _Wire({"memory_key": _lesson_key(text), "version": 1, "conflict_verdict": "clear"})
    with SyncAgent(
        org="acme",
        namespace="support",
        agent="bot",
        base_url="http://x",
        api_key="k",
        coalesce_sets=False,
        pacing=False,
        auto_run=False,
        mentor_brief=False,
        retry={"max_attempts": 1},
    ) as agent:
        recorded(agent.transport, wire.reply, wire.sent)
        tool = LoomSaveLesson(agent, tags=["lesson"], user_id="alice").as_tool()
        assert tool.name == "loom_save_lesson"
        first = tool(lesson=f"  {text}  ", files=["src/quota.py"])
        second = tool(lesson=text)
    assert first == f"saved {_lesson_key(text)} clear"
    assert second == first
    assert [path for path, _ in wire.posts] == ["/v1/memory.set", "/v1/memory.set"]
    first_body, second_body = (body for _, body in wire.posts)
    assert first_body["memory_key"] == second_body["memory_key"] == _lesson_key(text)
    assert first_body["value"] == text
    assert first_body["files"] == ["src/quota.py"]
    assert "files" not in second_body
    assert first_body["wait_for_verdict"] is True
    assert first_body["tags"] == ["lesson"]
    assert (first_body["org"], first_body["namespace"], first_body["user_id"]) == (
        "acme",
        "support",
        "alice",
    )
    assert "labels" not in first_body


def test_an_empty_lesson_is_refused_before_a_post() -> None:
    wire = _Wire({"version": 1})
    agent = _real_agent(wire)
    tool = LoomSaveLesson(agent).as_tool()
    with pytest.raises(ValueError, match="lesson must not be empty"):
        asyncio.run(tool.acall(lesson="  "))
    # The tool's own argument schema refuses a path string before a request.
    with pytest.raises(RequestValidationError):
        asyncio.run(tool.acall(lesson="keep", files="src/quota.py"))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="key_prefix must not be empty"):
        LoomSaveLesson(agent, key_prefix="/")
    assert wire.sent == []


def test_a_lesson_refused_for_declaring_nothing_is_sent_with_empty_labels(tmp_path: Path) -> None:
    text = "Quota checks live in enforce."
    seen: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if "labels" not in body:
            return httpx.Response(
                422,
                json={
                    "detail": {
                        "code": "VALIDATION_FAILED",
                        "reason": "derivation_required",
                        "namespaces": [],
                    }
                },
            )
        return httpx.Response(
            200, json={"memory_key": body["memory_key"], "version": 1, "label_checked": True}
        )

    with _native_agent("async", None, respond) as agent:
        receipt = asyncio.run(LoomSaveLesson(agent).as_tool().acall(lesson=text))
    assert receipt == f"saved {_lesson_key(text)}"
    assert len(seen) == 2
    assert "labels" not in seen[0]
    assert seen[1]["labels"] == []
    assert seen[0]["value"] == text
    assert seen[0]["memory_key"] == _lesson_key(text)


def test_a_lesson_refusal_that_names_a_namespace_is_not_retried(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            422,
            json={
                "detail": {
                    "code": "VALIDATION_FAILED",
                    "reason": "derivation_required",
                    "namespaces": ["support"],
                }
            },
        )

    with _native_agent("call", None, respond) as agent:
        with pytest.raises(ValidationError):
            LoomSaveLesson(agent).as_tool()(lesson="A named refusal.")
    assert len(seen) == 1
    assert "labels" not in seen[0]


def test_react_searches_code_and_saves_the_lesson(tmp_path: Path) -> None:
    posts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        posts.append(request.url.path)
        if request.url.path == "/v1/code.search":
            return httpx.Response(200, json={"results": [_UNIT]})
        body = json.loads(request.content)
        return httpx.Response(
            200, json={"memory_key": body["memory_key"], "version": 1, "noop": False}
        )

    with _native_agent("call", None, respond) as agent:
        tools = [LoomCodeRetriever(agent, k=1).as_tool(), LoomSaveLesson(agent).as_tool()]
        lm = DummyLM(
            [
                {
                    "next_thought": "look it up",
                    "tool_calls": {
                        "tool_calls": [{"name": "loom_search_code", "args": {"query": "quotas"}}]
                    },
                },
                {
                    "next_thought": "keep it",
                    "tool_calls": {
                        "tool_calls": [
                            {
                                "name": "loom_save_lesson",
                                "args": {"lesson": "Quota checks live in enforce."},
                            }
                        ]
                    },
                },
                {
                    "next_thought": "answer",
                    "tool_calls": {
                        "tool_calls": [{"name": "submit", "args": {"answer": "enforce"}}]
                    },
                },
            ]
        )
        with dspy.context(lm=lm):
            out = dspy.ReAct("question -> answer", tools=tools)(
                question="Where are quotas checked?"
            )
    assert out.answer == "enforce"
    assert posts == ["/v1/code.search", "/v1/memory.set"]


def test_a_call_on_a_real_sync_agent_posts_through_its_loop() -> None:
    wire = _Wire({"results": [_CHUNK], "embedding_model": "m"})
    with SyncAgent(
        org="acme", namespace="support", agent="bot", base_url="http://x", api_key="k"
    ) as sa:
        recorded(sa.transport, wire.reply, wire.sent)
        search = LoomKnowledgeRetriever(sa)
        assert search("refunds").sources == asyncio.run(search.acall("refunds")).sources
    assert [p for p, _ in wire.posts] == ["/v1/knowledge.search", "/v1/knowledge.search"]


# Session protection, as the other retrievers keep it: contributors bound or ambient
# at construction stay with the retriever after the agent is rebound.


@contextmanager
def _native_agent(
    mode: str,
    family: SessionProtection | None,
    respond: Callable[[httpx.Request], httpx.Response],
) -> Iterator[Agent | SyncAgent]:
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("NO_PROXY", "*")
        environment.setenv("no_proxy", "*")
        agent_type = Agent if mode == "async" else SyncAgent
        agent = agent_type(
            org="acme",
            namespace="support",
            agent="bot",
            base_url="http://inert.invalid",
            api_key="test-token",
            session_protection=family,
            pacing=False,
            coalesce_sets=False,
            auto_run=False,
            mentor_brief=False,
            retry={"max_attempts": 1},
        )
        mock = httpx.MockTransport(respond)
        agent.transport._client._transport = mock
        try:
            yield agent
        finally:
            if isinstance(agent, SyncAgent):
                agent.close()
            else:
                asyncio.run(agent.close())


def _native_call(
    retriever: LoomKnowledgeRetriever | LoomMemoryRetriever | LoomCodeRetriever, mode: str
) -> Any:
    if mode == "call":
        return retriever("seat")
    return asyncio.run(retriever.acall("seat"))


@pytest.mark.parametrize("kind", ["knowledge", "memory", "code"])
@pytest.mark.parametrize("mode", ["async", "call", "thread"])
@pytest.mark.parametrize("constructor", ["bound", "ambient"])
def test_automatic_retrieval_retains_constructor_contributors(
    tmp_path: Path, kind: str, mode: str, constructor: str
) -> None:
    bound = SessionProtection.create(base=tmp_path / "bound")
    ambient = SessionProtection.create(base=tmp_path / "ambient")
    current = SessionProtection.create(base=tmp_path / "current")
    producer = SessionProtection.create(base=tmp_path / "producer")
    posts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        posts.append(request.url.path)
        if request.url.path == "/v1/knowledge.search":
            hit: dict[str, Any] = _CHUNK
        elif request.url.path == "/v1/code.search":
            hit = _UNIT
        else:
            hit = _MEMORY
        return httpx.Response(200, json={"results": [hit]})

    with _native_agent(mode, None if constructor == "ambient" else bound, respond) as agent:
        with observation_scope(() if constructor == "bound" else (ambient,)):
            retriever: LoomKnowledgeRetriever | LoomMemoryRetriever | LoomCodeRetriever
            if kind == "knowledge":
                retriever = LoomKnowledgeRetriever(agent)
            elif kind == "memory":
                retriever = LoomMemoryRetriever(agent)
            else:
                retriever = LoomCodeRetriever(agent)
        agent.transport.session_protection = current
        (bound if constructor == "bound" else ambient).mark()
        with producer.automatic(), pytest.raises(AutomaticCaptureSuppressed):
            _native_call(retriever, mode)
        assert posts == []
        assert not current.protected and not producer.protected


@pytest.mark.parametrize("mode", ["async", "call"])
def test_explicit_retrieval_stays_explicit_and_returns_passages(tmp_path: Path, mode: str) -> None:
    family = SessionProtection.create(base=tmp_path / "family")

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [_CHUNK], "embedding_model": "m"})

    with _native_agent(mode, family, respond) as agent:
        found = _native_call(LoomKnowledgeRetriever(agent), mode)
    assert found.passages == ["Annual plans refund pro rata."]
    assert not family.protected
