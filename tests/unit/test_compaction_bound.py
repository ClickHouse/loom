"""The compaction bound of a content shard (`server/erasure/domain/compaction_bound.py`,
docs/architecture/content-shards.md#the-compaction-bound): an org's bound from its metered
bytes, a shard's from its orgs', when a pass rewrites, and when it rewrites with a writer
replica down."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from server.erasure.domain import compaction_bound as bound
from server.settings.catalog import ErasureSettings, KnowledgeSettings

PB = 150_675_000_000_000  # `content_source_pb_bytes`' default: a PB of source
NOW = datetime(2026, 6, 1, tzinfo=UTC)


def test_the_content_bound_setting_takes_1_to_336_hours_and_leaves_the_cells_alone() -> None:
    content = KnowledgeSettings()
    assert content.content_compaction_interval_hours == 24
    assert content.content_compaction_pb_a_day == 12
    assert content.content_source_pb_bytes == PB
    assert ErasureSettings().erasure_compaction_interval_hours == 24
    for hours in (1, 336):
        taken = KnowledgeSettings.model_validate({"content_compaction_interval_hours": hours})
        assert taken.content_compaction_interval_hours == hours
    for hours in (0, 337):
        with pytest.raises(ValidationError):
            KnowledgeSettings.model_validate({"content_compaction_interval_hours": hours})


@pytest.mark.parametrize(
    ("interval", "source_pb", "hours"),
    [
        # At 24 hours an org keeps the interval up to 12 PB of source, then its PB ÷ 12 days.
        (24, 0, 24),
        (24, 12, 24),
        (24, 13, 26),
        (24, 50, 100),
        # The ceiling falls at 360 PB.
        (24, 360, 720),
        (24, 361, 720),
        (24, 5_000, 720),
        # At 168 hours the interval holds up to 84 PB.
        (168, 12, 168),
        (168, 84, 168),
        (168, 85, 170),
        (168, 360, 720),
        (168, 400, 720),
    ],
)
def test_an_orgs_bound_is_the_larger_of_the_interval_and_its_pb_over_12_days(
    interval: int, source_pb: int, hours: int
) -> None:
    assert bound.org_hours(interval, source_pb * PB, PB, 12) == hours


def test_a_bound_rounds_a_part_of_an_hour_up() -> None:
    """Fails when an org just past a threshold keeps the shorter bound."""
    assert bound.org_hours(24, 12 * PB + 1, PB, 12) == 25


def test_a_shard_takes_the_shortest_bound_of_its_orgs() -> None:
    stored = {1: 50 * PB, 2: 0}
    assert bound.shard_hours(24, [1], stored, PB, 12) == 100
    assert bound.shard_hours(24, [1, 2], stored, PB, 12) == 24
    # An org with no metered bytes counts as none, and a shard with no org takes the interval.
    assert bound.shard_hours(24, [1, 3], stored, PB, 12) == 24
    assert bound.shard_hours(48, [], stored, PB, 12) == 48


@pytest.mark.parametrize(
    ("bound_h", "since_h", "due"),
    [(24, 0, True), (100, 75, False), (100, 76, True), (720, 695, False), (720, 696, True)],
)
def test_a_rewrite_is_due_one_interval_before_the_bound(
    bound_h: int, since_h: int, due: bool
) -> None:
    """A pass starts every interval, so one rewrite due an interval before the bound keeps
    every masked row's wait within it."""
    last = NOW - timedelta(hours=since_h)
    assert bound.due(last, NOW, bound_h, 24) is due


@pytest.mark.parametrize(
    ("bound_h", "since_h", "overdue"),
    [(24, 47, False), (24, 48, True), (100, 123, False), (100, 124, True), (720, 744, True)],
)
def test_a_rewrite_is_overdue_one_interval_past_the_bound(
    bound_h: int, since_h: int, overdue: bool
) -> None:
    """Past it the rewrite runs with a writer replica down: at the default interval a bound
    of one interval would otherwise let a down replica hold no rewrite back at all."""
    ends = NOW - timedelta(hours=since_h) + timedelta(hours=bound_h)
    assert bound.overdue(ends, NOW, 24) is overdue
