"""A `knowledge.get` answer carries the shared coverage block: one `knowledge` leg that
counts the documents found, read partly when the item cap or the reply budget cut the
answer, the live source of a fresh entity read, named once however many items read it,
or the past-time block of a read at another time."""

from __future__ import annotations

import itertools

import pytest

from server.core.read_envelope import Coverage, LegCoverage
from server.knowledge.api.models_knowledge import KnowledgeGetOutput
from server.knowledge.app import fetch_items
from server.knowledge.app.document_reads import answer_coverage
from server.knowledge.domain.fetch_coverage import fetch_coverage

ABSENCE = "An empty result is not evidence of absence."


def test_one_document_found_is_complete() -> None:
    cov = fetch_coverage(found=1)
    assert cov.complete
    assert [(leg.leg, leg.state, leg.hits) for leg in cov.legs] == [("knowledge", "searched", 1)]
    assert cov.summary == "Searched documents."


def test_a_document_not_found_answers_the_absence_sentence() -> None:
    # A missing address and one out of reach answer alike through the handlers
    # (test_document_reads_withheld.py, test_knowledge_get_items.py).
    missing = answer_coverage(KnowledgeGetOutput(found=False, source_uri="handbook/missing.md"))
    assert missing.model_dump() == fetch_coverage(found=0).model_dump()
    assert [(leg.leg, leg.state, leg.hits) for leg in missing.legs] == [
        ("knowledge", "searched", 0)
    ]
    assert missing.summary.endswith(ABSENCE)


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


@pytest.mark.parametrize("n", [1, 9, 10, 20])
def test_the_room_held_for_a_read_of_several_fits_every_block_it_can_answer(n: int) -> None:
    """Fails when a block a read of `n` items can answer, the absence sentence of one that
    found nothing included, takes more room than the one `fetch_items._held` reserves."""
    held = fetch_items._coverage_chars(fetch_items._widest_coverage(n))
    for found in range(n + 1):
        for deferred in range(n - found + 1):
            for capped, paged in itertools.product((False, True), repeat=2):
                cov = fetch_coverage(found=found, deferred=deferred, capped=capped, paged=paged)
                assert fetch_items._coverage_chars(cov) <= held, (found, deferred, capped, paged)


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


def test_items_that_read_one_live_source_name_it_once() -> None:
    """Fails when an item whose live source was read hides another item's failed read of
    the same source, when a source another item read is said not searched, when a request
    that narrowed one item's read hides another's failed read, or when the source's entry
    counts the hits of one item alone."""
    read = LegCoverage(leg="live:acme/issues", state="searched", hits=2)
    pages = LegCoverage(leg="live:acme/pages", state="searched", hits=1)
    cut = LegCoverage(leg="live:acme/issues", state="partial", reason="hits", hits=3)
    down = LegCoverage(leg="live:acme/issues", state="unavailable", reason="upstream_error")
    narrowed = LegCoverage(leg="live:acme/issues", state="skipped", reason="owner")
    cov = fetch_coverage(found=4, fresh_legs=[read, pages, cut, down, read])
    assert not cov.complete
    assert [(leg.leg, leg.state, leg.reason, leg.hits) for leg in cov.legs] == [
        ("knowledge", "searched", None, 4),
        ("live:acme/issues", "partial", "upstream_error", 7),
        ("live:acme/pages", "searched", None, 1),
    ]
    assert "Partly searched: live source acme/issues (the source answered with" in cov.summary
    assert "Not searched" not in cov.summary

    def held(*legs: LegCoverage) -> tuple[str, str | None, int | None]:
        leg = fetch_coverage(found=2, fresh_legs=legs).legs[1]
        return leg.state, leg.reason, leg.hits

    # Partly read beside read whole: the partial read stands for the source.
    assert held(read, cut) == ("partial", "hits", 5)
    # Not read by any item: not searched.
    assert held(down, down) == ("unavailable", "upstream_error", None)
    # Narrowed away for one item: the other item's read stands, whichever came first.
    assert held(narrowed, down) == held(down, narrowed) == ("unavailable", "upstream_error", None)
    assert held(narrowed, read) == ("searched", None, 2)
    both = fetch_coverage(found=2, fresh_legs=[read, read])
    assert both.complete and [leg.hits for leg in both.legs] == [2, 4]


def test_a_past_time_block_is_returned_as_it_is() -> None:
    past = Coverage(complete=True, summary="Read as recorded.", known_as_of="2026-01-01T00:00:00Z")
    assert fetch_coverage(found=1, deferred=1, past=past) is past
    then = KnowledgeGetOutput(found=True, source_uri="handbook/refunds.md", history_coverage=past)
    assert answer_coverage(then) is past
