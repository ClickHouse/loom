"""A `knowledge.get` answer carries the shared coverage block: one `knowledge` leg that
counts the documents found, read partly when the item cap or the reply budget cut the
answer, the live source of a fresh entity read, named once however many items read it,
or the past-time block of a read at another time."""

from __future__ import annotations

from server.core.read_envelope import Coverage, LegCoverage
from server.knowledge.api.models_knowledge import KnowledgeGetOutput
from server.knowledge.app.document_reads import answer_coverage
from server.knowledge.domain.fetch_coverage import fetch_coverage

ABSENCE = "An empty result is not evidence of absence."


def test_one_document_found_is_complete() -> None:
    cov = fetch_coverage(found=1)
    assert cov.complete
    assert [(leg.leg, leg.state, leg.hits) for leg in cov.legs] == [("knowledge", "searched", 1)]
    assert cov.summary == "Searched documents."


def test_a_missing_address_and_one_out_of_reach_answer_the_same_block() -> None:
    # Both reach the answer as a document not found, whatever address was asked.
    missing = KnowledgeGetOutput(found=False, source_uri="handbook/missing.md")
    unreadable = KnowledgeGetOutput(found=False, source_uri="handbook/other-team.md")
    assert answer_coverage(missing).model_dump() == answer_coverage(unreadable).model_dump()
    assert answer_coverage(missing).model_dump() == fetch_coverage(found=0).model_dump()
    assert answer_coverage(missing).summary.endswith(ABSENCE)
    assert answer_coverage(missing).legs[0].hits == 0


def test_deferred_items_cut_the_read() -> None:
    cov = fetch_coverage(found=3, deferred=2)
    assert not cov.complete
    assert [(leg.state, leg.reason, leg.hits) for leg in cov.legs] == [("partial", "bytes", 3)]
    assert cov.summary.startswith("Partly searched: documents (size cap reached).")


def test_items_past_the_cap_cut_the_read_by_count() -> None:
    cov = fetch_coverage(found=20, deferred=10, capped=True)
    assert not cov.complete
    assert [(leg.state, leg.reason, leg.hits) for leg in cov.legs] == [("partial", "hits", 20)]
    assert cov.summary.startswith("Partly searched: documents (result cap reached).")


def test_a_paged_body_cuts_the_read() -> None:
    assert not fetch_coverage(found=1, paged=True).complete
    paged = KnowledgeGetOutput(found=True, source_uri="handbook/refunds.md", truncated=True)
    assert answer_coverage(paged).model_dump() == fetch_coverage(found=1, paged=True).model_dump()


def test_a_live_source_not_read_leaves_the_block_incomplete() -> None:
    fresh = LegCoverage(leg="issues", state="unavailable", reason="upstream_error")
    cov = fetch_coverage(found=1, fresh_legs=[fresh])
    assert not cov.complete
    assert [leg.leg for leg in cov.legs] == ["knowledge", "issues"]
    output = KnowledgeGetOutput(found=True, source_uri="issue:acme/42")
    output._fresh_leg = fresh
    assert answer_coverage(output).model_dump() == cov.model_dump()


def test_items_that_read_one_live_source_name_it_once_as_read_least() -> None:
    """Fails when an item whose live source was read hides another item's failed read of
    the same source, or the source's entry counts the hits of one item alone."""
    read = LegCoverage(leg="live:acme/issues", state="searched", hits=2)
    pages = LegCoverage(leg="live:acme/pages", state="searched", hits=1)
    cut = LegCoverage(leg="live:acme/issues", state="partial", reason="hits", hits=3)
    down = LegCoverage(leg="live:acme/issues", state="unavailable", reason="upstream_error")
    cov = fetch_coverage(found=4, fresh_legs=[read, pages, cut, down, read])
    assert not cov.complete
    assert [(leg.leg, leg.state, leg.reason, leg.hits) for leg in cov.legs] == [
        ("knowledge", "searched", None, 4),
        ("live:acme/issues", "unavailable", "upstream_error", 7),
        ("live:acme/pages", "searched", None, 1),
    ]
    assert "Not searched: live source acme/issues (unavailable:" in cov.summary
    # Partly read beside read whole: the partial read stands for the source.
    held = fetch_coverage(found=2, fresh_legs=[read, cut]).legs[1]
    assert (held.state, held.reason, held.hits) == ("partial", "hits", 5)
    both = fetch_coverage(found=2, fresh_legs=[read, read])
    assert both.complete and [leg.hits for leg in both.legs] == [2, 4]


def test_a_past_time_block_is_returned_as_it_is() -> None:
    past = Coverage(complete=True, summary="Read as recorded.", known_as_of="2026-01-01T00:00:00Z")
    assert fetch_coverage(found=1, deferred=1, past=past) is past
    then = KnowledgeGetOutput(found=True, source_uri="handbook/refunds.md", history_coverage=past)
    assert answer_coverage(then) is past
