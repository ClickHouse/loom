"""One past-time block for an answer whose reads each answered at the time asked
(`merged_coverage`): per kind the better-answered entry, the gaps and today's stand-ins
once each, and `complete` from the merged gaps."""

from __future__ import annotations

from datetime import UTC, datetime

from server.core.past_time import (
    Gap,
    Instants,
    KindCoverage,
    build_coverage,
    merged_coverage,
)
from server.core.read_envelope import Coverage

INSTANTS = Instants(clock="record", record_ns=1_767_571_200_000_000_000)
NS = "acme-docs"


def _block(
    kinds: list[KindCoverage], gaps: list[Gap], *, retention_days: int | None = None
) -> Coverage:
    return build_coverage(
        INSTANTS,
        namespace=NS,
        kinds=kinds,
        gaps=gaps,
        todays=[],
        retention_days=retention_days,
        searched=True,
    )


def test_each_kind_takes_the_entry_of_the_read_that_answered_it() -> None:
    """Fails when documents stay at `none`, as the memory read names them, though the
    document read answered them, or memory loses its exact entry."""
    memory = _block(
        [
            KindCoverage(kind="memory", level="exact"),
            KindCoverage(kind="documents", level="none", reason="not read"),
        ],
        [],
    )
    documents = _block(
        [
            KindCoverage(kind="documents", level="identified", reason="today's text"),
            KindCoverage(kind="memory", level="none", reason="not read"),
        ],
        [],
    )
    merged = merged_coverage(INSTANTS, [memory, documents], namespace=NS)
    assert {k.kind: k.level for k in merged.kinds or []} == {
        "memory": "exact",
        "documents": "identified",
    }
    assert [k.kind for k in merged.kinds or []] == ["memory", "documents"]
    assert merged.complete


def test_the_gaps_unite_once_and_decide_completeness() -> None:
    """Fails when a gap both reads name is counted twice, one read's gap is lost, or
    the merged block calls itself complete beside a gap."""
    shared = Gap(kind="memory", reason="pending")
    memory = _block([KindCoverage(kind="memory", level="exact")], [shared], retention_days=90)
    documents = _block(
        [KindCoverage(kind="documents", level="exact")],
        [shared, Gap(kind="documents", reason="retention_window", count=2)],
        retention_days=30,
    )
    merged = merged_coverage(INSTANTS, [memory, documents], namespace=NS)
    assert merged.gaps == [shared, Gap(kind="documents", reason="retention_window", count=2)]
    assert not merged.complete
    assert merged.retention_days == 30
    assert merged.known_as_of is not None
    assert merged.known_as_of <= datetime(2026, 1, 5, tzinfo=UTC)
