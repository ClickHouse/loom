"""loom_search's past-session turns: `phrase` reaches the conversation leg, a search for
exact text (a phrase or the `verbatim` recipe) ranks turns by words alone and keeps every
turn beside a leading home fact, which otherwise keeps two, and the text prints the turns
under the one past-session header, closed by the call that reads more, or says why a
search the agent cannot judge from an empty answer found none."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.app.loom_search.fanout as fanout
from server.knowledge.api.models_conversations import (
    ConversationSearchInput,
    ConversationSearchOutput,
    _ConversationHit,
)
from server.knowledge.api.models_knowledge import KnowledgeSearchOutput
from server.knowledge.app import knowledge_search, source_access
from server.knowledge.app.session_search import NO_MATCH_NOTE
from server.knowledge.domain.session_refs import (
    CONVERSATIONS_HEADER,
    MINE_NOTE,
    MORE_TURNS,
    TOKEN_NOTE,
)
from server.memory.api.models_search import MemorySearchOutput, _MemorySearchHit
from server.transport.mcp_tools import search_answer

HOME = "alice"


def _turn(n: int, text: str = "the deploy failed with ECONNRESET") -> _ConversationHit:
    return _ConversationHit(
        ref=f"session:s-{n}#4",
        thread_id=f"s-{n}",
        msg_id=f"m{n}",
        said="user",
        ts=datetime(2026, 12, n, 9, 30, tzinfo=UTC),
        content_excerpt=text,
        match="lexical",
    )


def _home_fact() -> _MemorySearchHit:
    return _MemorySearchHit(
        memory_key="deploy_rule",
        memory_type="semantic",
        content_excerpt="Deploys retry once on a connection reset.",
        distance=0.1,
        similarity=0.9,
        rank_score=0.9,
        namespace=HOME,
    )


@pytest.fixture
def legs(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The fan-out over fakes: no knowledge, profile or tracker hit, a memory leg that
    serves `legs["memory"]`, and a conversation search that records its input in
    `legs["asked"]` and answers three turns of three sessions."""
    legs: dict[str, Any] = {"memory": [], "asked": []}

    async def memory(*_args: Any, **_kwargs: Any) -> MemorySearchOutput:
        return MemorySearchOutput(results=legs["memory"], embedding_model="fake")

    async def resolve(inp: Any) -> knowledge_search.SearchRequest:
        return knowledge_search.SearchRequest(inp.model_copy(deep=True), (inp.namespace,), ())

    async def prepare(org: str, namespaces: Any) -> source_access.ReadPlan:
        return source_access.ReadPlan(org)

    async def knowledge(request: Any, plan: Any) -> knowledge_search.CheckedSearch:
        output = KnowledgeSearchOutput(results=[], embedding_model="fake")
        return knowledge_search.CheckedSearch(output, None, SimpleNamespace(marked=False), [], 0)

    async def namespaces(org: str, namespace: str, *_args: Any) -> tuple[list[str], list[str]]:
        return [namespace], []

    async def nothing(*_args: Any, **_kwargs: Any) -> Any:
        return None

    async def profile(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def conversations(inp: ConversationSearchInput) -> ConversationSearchOutput:
        legs["asked"].append(inp)
        return ConversationSearchOutput(hits=[_turn(1), _turn(2), _turn(3)])

    monkeypatch.setattr(knowledge_search, "resolve_search", resolve)
    monkeypatch.setattr(knowledge_search, "run_checked_search", knowledge)
    monkeypatch.setattr(fanout, "prepare", prepare)
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", namespaces)
    monkeypatch.setattr(fanout, "memory_with_repo_decisions", memory)
    monkeypatch.setattr(fanout, "search_profile", profile)
    monkeypatch.setattr(fanout, "tracker_leg", nothing)
    monkeypatch.setattr(fanout, "request_scope", lambda: SimpleNamespace(narrowed=False))
    monkeypatch.setattr(
        "server.knowledge.app.conversations.handle_conversation_search", conversations
    )
    monkeypatch.setattr("server.memory.app.loom_search.answer_first.precision_floor", lambda: 0.0)
    return legs


def _sections(**kw: Any) -> dict[str, Any]:
    return asyncio.run(
        fanout.search_sections(
            **{
                "org": "acme",
                "namespace": HOME,
                "agent": "claude-code",
                "query": "deploy failure",
                "top_k": 5,
                "tags": [],
                "kinds_first": [],
                "namespace_scope": "this",
                "recipe": "",
                "bodies": "excerpt",
                "page": "",
                "explain": False,
                "repo_namespace": "",
                "tracker_plan": None,
                **kw,
            }
        )
    )


def test_phrase_passes_to_the_leg(legs: dict[str, Any]) -> None:
    # Fails when the phrase stays with the other sections, or the leg ranks by meaning.
    _sections(phrase="ECONNRESET")
    (asked,) = legs["asked"]
    assert (asked.query, asked.phrase, asked.search_mode) == (
        "deploy failure",
        "ECONNRESET",
        "lexical",
    )
    assert (asked.namespace, asked.agent) == (HOME, "*")


@pytest.mark.parametrize(
    ("phrase", "recipe", "mode"),
    [(None, "", "hybrid"), (None, "fast", "hybrid"), (None, "verbatim", "lexical")],
)
def test_the_leg_ranks_by_words_alone_for_exact_text(
    legs: dict[str, Any], phrase: str | None, recipe: str, mode: str
) -> None:
    _sections(phrase=phrase, recipe=recipe)
    assert [a.search_mode for a in legs["asked"]] == [mode]


def test_a_phrase_finds_turns_without_query_words(legs: dict[str, Any]) -> None:
    # Fails when a query of blanks leaves the leg unrun although the phrase names turns.
    _sections(query="  ", phrase="ECONNRESET")
    assert [a.phrase for a in legs["asked"]] == ["ECONNRESET"]


def test_a_leading_home_fact_keeps_two_turns(legs: dict[str, Any]) -> None:
    # Fails when the lead withholds every turn (the reason why the fact holds) or none.
    legs["memory"] = [_home_fact()]
    payload = _sections()
    assert [h["thread_id"] for h in payload["conversations"]["results"]] == ["s-1", "s-2"]
    assert payload["withheld"] == {
        "conversations": 1,
        "reason": "home_fact_leads",
        "lead": "deploy_rule",
    }


@pytest.mark.parametrize(("phrase", "recipe"), [("ECONNRESET", ""), (None, "verbatim")])
def test_exact_text_keeps_every_turn_beside_a_lead(
    legs: dict[str, Any], phrase: str | None, recipe: str
) -> None:
    legs["memory"] = [_home_fact()]
    payload = _sections(phrase=phrase, recipe=recipe)
    assert len(payload["conversations"]["results"]) == 3
    assert "withheld" not in payload


def _answer(conversations: ConversationSearchOutput, arguments: dict[str, Any]) -> list[str]:
    """The lines of loom_search's text for a payload whose only section is `conversations`."""
    payload = {
        "memory": {"results": []},
        "knowledge": {"results": []},
        "profile": {"results": []},
        "conversations": fanout._conversations_section(conversations),
    }
    out = search_answer(payload, {"query": "deploy failure", **arguments}, HOME, "")
    return out["content"][0]["text"].splitlines()


def test_turns_print_under_the_shared_header_and_end_with_more_turns() -> None:
    teammate = _turn(2, "reset by peer")
    teammate = teammate.model_copy(update={"by": "bob", "namespace": "team", "said": "assistant"})
    lines = _answer(ConversationSearchOutput(hits=[_turn(1), teammate]), {"phrase": "ECONNRESET"})
    at = lines.index(CONVERSATIONS_HEADER)
    assert lines[at - 1] == ""  # the section starts on a line of its own
    assert lines[at + 1 :] == [
        "  - [session:s-1#4 2026-12-01] the deploy failed with ECONNRESET",
        "  - [session:s-2#4 2026-12-02 said=assistant by=bob ns=team] reset by peer",
        "  " + MORE_TURNS,
    ]
    call = json.loads(lines[-1].split("loom_op ", 1)[1])
    assert call["op"] == "conversation.search" and "phrase" in call["arguments"]


@pytest.mark.parametrize("arguments", [{"phrase": "ECONNRESET"}, {"recipe": "verbatim"}])
def test_empty_phrase_section_prints_note(arguments: dict[str, Any]) -> None:
    # Fails when an exact search that found nothing says nothing: the agent would read
    # "Loom has no such turn" without the reason.
    empty = ConversationSearchOutput(hits=[], empty_note=NO_MATCH_NOTE)
    assert _answer(empty, arguments)[-2:] == ["", f"Past-session turns: {NO_MATCH_NOTE}"]


@pytest.mark.parametrize("note", [TOKEN_NOTE, MINE_NOTE])
def test_empty_section_prints_token_note(note: str) -> None:
    # Fails when a search limited to the caller's own sessions reads as one that found
    # nothing anywhere.
    empty = ConversationSearchOutput(hits=[], empty_note=note.format(ns=HOME))
    assert _answer(empty, {})[-1] == f"Past-session turns: {note.format(ns=HOME)}"


def test_an_empty_section_with_no_reason_to_speak_prints_nothing() -> None:
    empty = ConversationSearchOutput(hits=[], empty_note=NO_MATCH_NOTE)
    assert not any("Past-session turns" in line for line in _answer(empty, {}))


def test_loom_search_with_a_phrase_answers_with_the_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MCP call `loom_search {"query": "deploy failure", "phrase": "ECONNRESET"}`: the
    phrase reaches the fan-out, the text holds the header, the turn and the "More turns"
    call, and the structured hit keeps its ref without the ranking's fields."""
    from server.memory.app.loom_search import handler
    from tests.unit.test_loom_search_mcp_render import _make_harness

    call, _ = _make_harness(monkeypatch)
    asked: list[dict[str, Any]] = []

    async def sections(**kw: Any) -> dict[str, Any]:
        asked.append(kw)
        return {
            "memory": {"results": []},
            "knowledge": {"results": []},
            "profile": {"results": []},
            "conversations": fanout._conversations_section(
                ConversationSearchOutput(hits=[_turn(1)])
            ),
        }

    monkeypatch.setattr(handler, "search_sections", sections)
    result = call("s1", {"query": "deploy failure", "phrase": "ECONNRESET"}, "unused")
    assert asked[0]["phrase"] == "ECONNRESET"
    lines = result["content"][0]["text"].splitlines()
    at = lines.index(CONVERSATIONS_HEADER)
    assert lines[at + 1 : at + 3] == [
        "  - [session:s-1#4 2026-12-01] the deploy failed with ECONNRESET",
        "  " + MORE_TURNS,
    ]
    (hit,) = result["structuredContent"]["conversations"]["results"]
    assert hit["ref"] == "session:s-1#4"
    assert not {"source", "match", "msg_id"} & set(hit)
    # a blank phrase is no phrase, not a refusal
    call("s1", {"query": "deploy failure", "phrase": " "}, "unused")
    assert asked[1]["phrase"] is None
