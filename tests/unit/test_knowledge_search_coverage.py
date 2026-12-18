"""The coverage of a knowledge.search answer: a render's documents leg, the leg once every
read ended (`knowledge_leg`), the block a merged answer keeps (`merged_coverage`) and the
finished block with its sources and withheld copies (`_covered`)."""

from __future__ import annotations

from typing import Any

from server.core.read_envelope import ABSENCE_SENTENCE, SourceCoverage
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, KnowledgeSearchOutput
from server.knowledge.app import coverage_tally
from server.knowledge.app.coverage_sources import SourcesUnread
from server.knowledge.app.knowledge_search import (
    _covered,
    _sourced,
    knowledge_leg,
    merged_coverage,
    searched_coverage,
)

CURRENT = SourceCoverage(name="wiki", kind="web", state="current")
BEHIND = SourceCoverage(name="archive", kind="web", state="behind")


def _input(**fields: Any) -> KnowledgeSearchInput:
    return KnowledgeSearchInput(org="acme", namespace="team", query="q", **fields)


def _output(**fields: Any) -> KnowledgeSearchOutput:
    return KnowledgeSearchOutput(results=[], embedding_model="m", **fields)


def test_a_render_that_read_a_sample_is_partly_searched() -> None:
    capped = searched_coverage("capped", hits=3)
    [leg] = capped.legs
    assert (leg.state, leg.reason, leg.hits, leg.lexical) == (
        "partial",
        "lexical_capped",
        3,
        "capped",
    )
    assert not capped.complete and capped.summary.endswith(ABSENCE_SENTENCE)
    whole = searched_coverage("exhaustive", hits=1)
    assert whole.complete and whole.legs[0].state == "searched"
    assert searched_coverage(None, hits=0).legs[0].lexical is None


def test_a_merged_answer_keeps_the_block_that_read_least() -> None:
    capped, pruned = searched_coverage("capped", hits=1), searched_coverage("pruned", hits=2)
    assert merged_coverage(pruned, None, capped) is capped
    assert merged_coverage(None, pruned) is pruned
    assert merged_coverage(None, None) is None


def test_the_namespace_limit_decides_first_then_the_sample_then_the_states() -> None:
    capped = searched_coverage("capped", hits=1)
    cut = knowledge_leg(capped, ["ns-9"], sources_unread=True, hits=1)
    assert (cut.state, cut.reason, cut.namespaces) == ("partial", "fanout_limit", ["ns-9"])
    assert cut.lexical == "capped"
    sampled = knowledge_leg(capped, [], sources_unread=True, hits=1)
    assert (sampled.state, sampled.reason) == ("partial", "lexical_capped")
    unread = knowledge_leg(searched_coverage("pruned", hits=1), [], sources_unread=True)
    assert (unread.state, unread.reason, unread.lexical) == ("partial", "sources_unread", "pruned")
    whole = knowledge_leg(None, [], sources_unread=False, hits=0)
    assert (whole.state, whole.reason, whole.hits) == ("searched", None, 0)


def test_the_answer_lists_its_sources_and_the_copies_it_withheld() -> None:
    output = _sourced(_output(coverage=searched_coverage("exhaustive", hits=0)), [BEHIND, CURRENT])
    with coverage_tally.collect():
        coverage_tally.add_withheld("unverified_copy", [("team", "a"), ("team", "a")])
        full = _covered(_input(coverage="full"), output)
        summary = _covered(_input(), output)
    assert full.sources == [BEHIND, CURRENT] and full.withheld == {"unverified_copy": 1}
    assert not full.complete and full.summary.endswith(ABSENCE_SENTENCE)
    assert summary.sources == [BEHIND] and summary.sources_current == 1


def test_unread_states_leave_the_documents_leg_partial() -> None:
    output = _sourced(_output(), SourcesUnread(ConnectionError("down")))
    cov = _covered(_input(), output)
    assert [(leg.state, leg.reason) for leg in cov.legs] == [("partial", "sources_unread")]
    assert cov.sources == [] and not cov.complete


def test_a_whole_search_of_current_sources_is_complete() -> None:
    output = _sourced(_output(coverage=searched_coverage("pruned", hits=0)), [CURRENT])
    cov = _covered(_input(coverage="full"), output)
    assert cov.complete and cov.sources == [CURRENT] and cov.withheld == {}
    assert cov.summary.endswith(ABSENCE_SENTENCE)  # the answer is empty
