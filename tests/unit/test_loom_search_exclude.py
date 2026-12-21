"""`search.query`'s `exclude` sends each ref to the section that serves it: a document
hit's ref to the knowledge search, a catalogue card hit's ref to the catalogue section,
a conversation turn's ref to the conversation section, any other ref to the memory
search as a key, the scoped repository's searches included; and `dedupe` and
`collapse_documents` reach the knowledge search."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.evidence import card_ref, hit_ref
from server.knowledge.api.models_conversations import CONVERSATION_TOP_K_MAX, _ConversationHit
from server.knowledge.api.models_docset import EXCLUDE_WIRE_MAX
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.memory.api.models_loom_search import SearchInput
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput
from server.memory.app.loom_search import fanout, handler, repo_decisions
from server.memory.app.loom_search import plan as loom_plan
from server.memory.app.loom_search.sections import Seen
from server.settings import Settings
from tests.unit._search_plan import plan_of, search_plan, turns_found

DOC = hit_ref("home", "handbook.md", 0, 1)
CARD = card_ref("home", "source", "handbook")
TURN = "session:s-1#3"


def _input(**fields: Any) -> SearchInput:
    return SearchInput(org="acme", namespace="home", query="deploy day", **fields)


def _plan(repo_namespace: str = "", **fields: Any) -> Any:
    input = _input(**fields)
    plan = plan_of(input, repo_namespace=repo_namespace)
    return dataclasses.replace(plan, exclude=loom_plan.seen_refs(input.exclude))


def _turn(ref: str) -> _ConversationHit:
    return _ConversationHit(
        ref=ref,
        thread_id="s-1",
        said="user",
        ts=datetime(2026, 1, 1, tzinfo=UTC),
        content_excerpt="deploy day",
        match="lexical",
    )


@pytest.mark.parametrize(
    ("refs", "seen"),
    [
        ([], Seen()),
        ([DOC], Seen(documents=(DOC,))),
        ([TURN], Seen(turns=frozenset({TURN}))),
        (["prefs/editor"], Seen(keys=("prefs/editor",))),
        # A doc: prefix without a digest's form is no hit's ref.
        (["doc:handbook"], Seen(keys=("doc:handbook",))),
        (["session:s-1"], Seen(keys=("session:s-1",))),
        ([CARD], Seen(cards=frozenset({CARD}))),
        # A card: prefix without a digest's form is no card hit's ref.
        (["card:handbook"], Seen(keys=("card:handbook",))),
        (
            [DOC, TURN, "k", DOC, "k", CARD],
            Seen((DOC,), frozenset({TURN}), ("k",), frozenset({CARD})),
        ),
    ],
    ids=[
        "none",
        "document",
        "turn",
        "key",
        "doc-word",
        "no-turn",
        "card",
        "card-word",
        "mixed-once",
    ],
)
def test_each_ref_goes_to_the_section_that_serves_it(refs: list[str], seen: Seen) -> None:
    # Fails when a document or card ref reaches the memory search as a key, a turn ref
    # is sent to the knowledge search, or a ref repeated is excluded twice.
    assert loom_plan.seen_refs(refs) == seen


async def test_the_knowledge_search_takes_the_document_refs_and_the_fold_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the plan sends the knowledge search a ref of another section, or routes
    # the refs once for the plan and otherwise for the knowledge search.
    from server.knowledge.app.source_access import ReadPlan

    asked: list[KnowledgeSearchInput] = []

    async def knowledge(input: KnowledgeSearchInput, repo_namespace: str, _scope: Any) -> Any:
        asked.append(input)
        return None, ReadPlan(input.org)

    async def fanned(org: str, namespace: str, scope: str) -> tuple[list[str], list[str]]:
        return [namespace], []

    monkeypatch.setattr(loom_plan, "_prepare_knowledge", knowledge)
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", fanned)
    plan = await search_plan(
        org="acme",
        namespace="home",
        query="deploy day",
        exclude=[TURN, DOC, "prefs/editor"],
        collapse_documents=True,
    )
    [know] = asked
    assert (know.exclude, know.dedupe, know.collapse_documents) == ([DOC], True, True)
    assert plan.exclude == Seen((DOC,), frozenset({TURN}), ("prefs/editor",))
    plain = loom_plan.knowledge_input(_input(dedupe=False), "this", order="relevance")
    assert (plain.exclude, plain.dedupe, plain.collapse_documents) == ([], False, False)


def test_search_folds_copies_by_default_and_a_knowledge_search_does_not() -> None:
    # A knowledge search answers each hit it ranked unless asked; the unified search
    # serves a passage once.
    assert _input().dedupe is True
    bare = KnowledgeSearchInput(org="acme", namespace="home", query="q")
    assert bare.dedupe is False and bare.exclude == [] and bare.collapse_documents is False


def test_the_memory_search_takes_the_other_refs_as_keys() -> None:
    asked = fanout._memory_input(_plan(exclude=["prefs/editor", DOC, TURN, "a-key"]))
    assert asked.exclude_keys == ["a-key", "prefs/editor"]
    assert fanout._memory_input(_plan()).exclude_keys == []


async def test_a_search_at_another_time_leaves_out_the_excluded_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a search with a time field, which the memory search alone answers,
    # serves again a key the caller has already seen.
    from server.memory.app.search import past_time

    asked: list[MemorySearchInput] = []

    class _Asked(Exception):
        pass

    async def search_at(inp: MemorySearchInput, *_args: Any, **_kwargs: Any) -> Any:
        asked.append(inp)
        raise _Asked

    monkeypatch.setattr(past_time, "search_at", search_at)
    at = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(_Asked):
        await handler.handle_search(_input(known_as_of=at, exclude=["prefs/editor", DOC, TURN]))
    assert [i.exclude_keys for i in asked] == [["prefs/editor"]]


async def test_the_scoped_repositorys_searches_leave_out_what_the_caller_has_seen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the scoped repository's documents or decisions are searched without the
    # refs `exclude` sends their section: a document or a decision the caller has already
    # seen would come back through the repository's search.
    from server.knowledge.app import repo_docs

    plan = _plan(
        repo_namespace="code-kj", exclude=[DOC, "prefs/editor", TURN], collapse_documents=True
    )
    documents: list[KnowledgeSearchInput] = []

    async def resolve_search(inp: KnowledgeSearchInput, scope: Any = None) -> Any:
        documents.append(inp)
        return SimpleNamespace(namespaces=(inp.namespace,))

    monkeypatch.setattr("server.knowledge.app.knowledge_search.resolve_search", resolve_search)
    know = loom_plan.knowledge_input(
        plan.input, "this", order="relevance", exclude=plan.exclude.documents
    )
    await repo_docs.resolve_repo_search(know, repo_namespace=plan.repo_namespace)
    assert [(i.namespace, i.exclude, i.dedupe, i.collapse_documents) for i in documents] == [
        ("home", [DOC], True, True),
        ("code-kj", [DOC], True, True),
    ]
    memories: list[MemorySearchInput] = []

    async def memory_search(inp: MemorySearchInput) -> MemorySearchOutput:
        memories.append(inp)
        return MemorySearchOutput(results=[], embedding_model="fake", abstain=True)

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", memory_search)
    await repo_decisions.memory_with_repo_decisions(
        fanout._memory_input(plan), repo_namespace=plan.repo_namespace
    )
    assert sorted((i.namespace, i.exclude_keys) for i in memories) == [
        ("code-kj", ["prefs/editor"]),
        ("home", ["prefs/editor"]),
    ]


def test_the_conversation_section_asks_for_a_turn_more_per_excluded_turn() -> None:
    assert fanout._conversation_input(_plan(top_k=5, exclude=[TURN, DOC])).top_k == 6
    assert fanout._conversation_input(_plan(top_k=5)).top_k == 5
    many = [f"session:s-1#{n}" for n in range(1, 31)]
    capped = fanout._conversation_input(_plan(top_k=190, exclude=many))
    assert capped.top_k == CONVERSATION_TOP_K_MAX


def test_an_excluded_turn_is_left_out_and_the_section_is_cut_at_its_top_k() -> None:
    # Fails when a turn the caller has seen comes back, or the turn asked for in its
    # place is served past the section's page.
    plan = _plan(top_k=2, exclude=[TURN])
    found = turns_found([_turn("session:s-1#1"), _turn(TURN), _turn("session:s-1#4")])
    assert [h.ref for h in fanout._unseen_turns(found, plan).hits] == [
        "session:s-1#1",
        "session:s-1#4",
    ]
    more = turns_found([_turn(f"session:s-1#{n}") for n in (1, 2, 4)])
    assert len(fanout._unseen_turns(more, plan).hits) == 2


def test_a_section_whose_every_turn_is_excluded_says_why_it_is_empty() -> None:
    # Fails when the section comes back with no turn and no sentence saying why.
    plan = _plan(exclude=[TURN])
    left = fanout._unseen_turns(turns_found([_turn(TURN)]), plan)
    assert (left.hits, left.empty_note) == ([], fanout.SEEN_TURNS_NOTE)
    # A search that found nothing keeps its own sentence.
    empty = turns_found([]).model_copy(update={"empty_note": "No past-session turn matched."})
    assert fanout._unseen_turns(empty, plan).empty_note == "No past-session turn matched."


def test_without_excluded_turns_the_section_is_served_as_found() -> None:
    found = turns_found([_turn(TURN)])
    assert fanout._unseen_turns(found, _plan(exclude=[DOC])) is found


def test_the_wire_bound_is_the_settings_own() -> None:
    # Fails when a request the setting's highest value allows is refused at the wire, or
    # the wire lets through more than any deployment serves.
    bound = next(
        m.le for m in Settings.model_fields["search_exclude_max"].metadata if hasattr(m, "le")
    )
    assert bound == EXCLUDE_WIRE_MAX
    for model in (SearchInput, KnowledgeSearchInput, MemorySearchInput):
        field = "exclude_keys" if model is MemorySearchInput else "exclude"
        lengths = [
            m.max_length for m in model.model_fields[field].metadata if hasattr(m, "max_length")
        ]
        assert lengths == [EXCLUDE_WIRE_MAX], model.__name__
