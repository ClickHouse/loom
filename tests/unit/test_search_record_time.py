"""`search.query` at a record time: its knowledge section reads the addressed
namespace's documents as `knowledge.search` with the same `known_as_of` does, and the
answer's coverage merges that block with the memory section's. Each search is stood in
and records what it was asked."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from server.core.past_time import Instants, KindCoverage, build_coverage
from server.core.read_envelope import Coverage, LegCoverage
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, KnowledgeSearchOutput
from server.memory.app.loom_search import fanout, handler
from server.memory.app.loom_search.plan import knowledge_input
from tests.unit._search_plan import knowledge_plan

T = datetime(2026, 1, 5, tzinfo=UTC)
INSTANTS = Instants(clock="record", record_ns=1_767_571_200_000_000_000)
NOT_READ = "this search does not read this kind at a past time"


def _block(*kinds: KindCoverage) -> Coverage:
    return build_coverage(
        INSTANTS, namespace="home", kinds=list(kinds), gaps=[], todays=[], retention_days=None
    )


async def test_the_knowledge_section_serves_the_document_search_at_that_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the knowledge section at a record time searches today's documents,
    hands the answer's coverage the `none` entries of every kind a document read leaves
    out, which the memory section's block names for the search, or drops the tier of the
    search's vector reads from its leg."""
    from server.knowledge.app import knowledge_search

    asked: list[KnowledgeSearchInput] = []
    documents = KindCoverage(kind="documents", level="exact")

    async def search(inp: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        asked.append(inp)
        block = _block(documents, KindCoverage(kind="memory", level="none", reason="one kind"))
        found = KnowledgeSearchOutput(results=[], embedding_model="fake", coverage=block)
        found._tier = "cold"
        return found

    monkeypatch.setattr(knowledge_search, "handle_knowledge_search", search)
    plan = knowledge_plan(known_as_of=T)
    result = await fanout._knowledge_at(
        plan, knowledge_input(plan.input, "this", order="relevance", known_as_of=T)
    )
    assert [(a.known_as_of, a.namespace_scope) for a in asked] == [(T, "this")]
    assert (result.leg.state, result.leg.tier) == ("searched", "cold")
    assert "coverage" not in result.value
    assert result.past is not None and result.past.kinds == [documents]


def test_the_answers_coverage_carries_the_merged_block_and_its_legs() -> None:
    """Fails when an answer at a record time loses the legs' states, the past-time
    fields of the merged block, or calls itself complete beside a leg that failed."""
    from server.core.past_time import merged_coverage

    memory = _block(
        KindCoverage(kind="memory", level="exact"),
        KindCoverage(kind="conversations", level="none", reason=NOT_READ),
    )
    documents = _block(KindCoverage(kind="documents", level="identified"))
    past = merged_coverage(INSTANTS, [memory, documents], namespace="home")
    legs = Coverage(
        complete=True,
        summary="",
        legs=[
            LegCoverage(leg="memory", state="searched", hits=1),
            LegCoverage(leg="knowledge", state="searched"),
            LegCoverage(leg="conversations", state="skipped", reason="not_at_record_time"),
        ],
    )
    out = handler._at_a_time(legs, past, empty=False, view="full")
    assert (out.clock, out.namespace, out.known_as_of) == ("record", "home", past.known_as_of)
    assert [k.kind for k in out.kinds or []] == ["memory", "conversations", "documents"]
    assert [leg.leg for leg in out.legs] == ["memory", "knowledge", "conversations"]
    assert out.complete
    assert out.summary.startswith(past.summary)

    # A leg that failed leaves the answer incomplete.
    broken = legs.model_copy(
        update={"legs": [LegCoverage(leg="memory", state="unavailable", reason="INTERNAL_ERROR")]}
    )
    assert not handler._at_a_time(broken, past, empty=True, view="full").complete
