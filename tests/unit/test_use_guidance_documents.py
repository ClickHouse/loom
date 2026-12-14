"""The guidance of a document built from others: `freshness.source` reads the state of its
sources, the worse of it and a sync state when the document has both.

A defect these fail on: a page whose source was revised read as unchanged (an agent uses
it as current); a synced copy's `not_syncing` hiding a deleted source, or a fresh build
hiding a sync that stopped; a document built from nothing given a built-from state."""

from __future__ import annotations

import pytest

from server.memory.domain.use_guidance import document_guidance, worse_source_state


@pytest.mark.parametrize(
    ("built_from", "source"),
    [("unchanged", "unchanged"), ("changed", "changed"), ("missing", "missing")],
)
def test_built_from_sets_the_source_freshness(built_from: str, source: str) -> None:
    g = document_guidance("derived", built_from=built_from)  # type: ignore[arg-type]
    assert g.freshness.source == source


def test_a_changed_source_asks_to_recheck_it() -> None:
    g = document_guidance("derived", built_from="changed")
    assert g.next_step == "recheck_source"
    assert document_guidance("derived", built_from="unchanged").next_step != "recheck_source"


@pytest.mark.parametrize(
    ("synced", "built_from", "expected"),
    [
        ("not_syncing", "missing", "missing"),
        ("not_syncing", "unchanged", "not_syncing"),
        ("unchanged", "changed", "changed"),
        ("missing", "changed", "missing"),
        ("unknown", "unchanged", "unknown"),
    ],
)
def test_the_worse_of_a_sync_state_and_the_sources(
    synced: str, built_from: str, expected: str
) -> None:
    g = document_guidance("imported", synced, built_from=built_from)  # type: ignore[arg-type]
    assert g.freshness.source == expected
    assert worse_source_state(built_from, synced) == expected  # type: ignore[arg-type]


def test_a_document_built_from_nothing_keeps_its_own_source_state() -> None:
    assert document_guidance("asserted").freshness.source == "not_applicable"
    assert document_guidance("imported").freshness.source == "unknown"
