"""The per-reader group cap of a mirrored source: who its over-cap row names, and how one
membership statement's rows admit or cap a reader."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from server.knowledge.domain.group_cap import (
    ALL_READERS,
    CAP_GROUP,
    GROUP_MEMBERS_MAX,
    admission,
    cap_members,
    member_counts,
)

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
SOURCE = ("acl-team", "s1")


def test_the_cap_names_only_readers_past_it() -> None:
    counts = member_counts([["Ana@example.com ", "ben@example.com"], ["ana@example.com"], [""]])
    assert counts == {"ana@example.com": 2, "ben@example.com": 1}
    assert cap_members(counts, 2) == []
    assert cap_members(counts, 1) == ["ana@example.com"]
    assert cap_members(counts, 0) == ["ana@example.com", "ben@example.com"]


def test_more_readers_past_the_cap_than_one_row_holds_cap_everyone() -> None:
    counts = {f"r{n}@example.com": 3 for n in range(GROUP_MEMBERS_MAX + 1)}
    assert cap_members(counts, 2) == [ALL_READERS]
    assert len(cap_members(dict(list(counts.items())[:GROUP_MEMBERS_MAX]), 2)) == GROUP_MEMBERS_MAX


def _row(
    group: str,
    *,
    age_s: int = 0,
    deleted: bool = False,
    holds: bool = False,
    everyone: bool = False,
) -> dict[str, Any]:
    """One row of the group read: `holds` when it names the reader, `everyone` when it is
    an over-cap row that names every reader."""
    return {
        "namespace": SOURCE[0],
        "source_id": SOURCE[1],
        "group": group,
        "read_at": NOW - timedelta(seconds=age_s),
        "deleted": deleted,
        "holds": holds,
        "everyone": everyone,
    }


def _judge(*rows: dict[str, Any], keep_stale: bool = False) -> Any:
    requested = [(*SOURCE, "eng@example.com"), (*SOURCE, CAP_GROUP)]
    return admission(
        rows,
        requested=requested,
        bound_s=lambda key: 600 if key == SOURCE else 0,
        now=NOW,
        keep_stale=keep_stale,
    )


ENG = _row("eng@example.com", holds=True)


def test_a_group_admits_its_members_within_the_sources_bound() -> None:
    assert _judge(ENG).admitting() == {SOURCE: {"eng@example.com": ENG["read_at"]}}
    stale = _row("eng@example.com", age_s=601, holds=True)
    assert _judge(stale).admitting() == {}
    assert _judge(stale, keep_stale=True).groups == {SOURCE: {"eng@example.com": stale["read_at"]}}
    assert _judge(_row("eng@example.com")).admitting() == {}


def test_an_over_cap_row_that_names_the_reader_drops_the_sources_groups() -> None:
    judged = _judge(ENG, _row(CAP_GROUP, holds=True))
    assert judged.capped == {SOURCE} and judged.uncounted == frozenset()
    assert judged.admitting() == {}
    # The groups stay known, for an explanation to say the cap held the reader.
    assert judged.groups == {SOURCE: {"eng@example.com": ENG["read_at"]}}


def test_an_over_cap_row_of_every_reader_drops_the_sources_groups_uncounted() -> None:
    """Fails when the over-cap row that stands in before a source's first count, or after
    a count that failed, admits a reader by a group, or reads as naming them."""
    judged = _judge(ENG, _row(CAP_GROUP, everyone=True))
    assert judged.uncounted == {SOURCE} and judged.capped == frozenset()
    assert judged.admitting() == {}
    assert judged.groups == {SOURCE: {"eng@example.com": ENG["read_at"]}}
    assert _judge(ENG, _row(CAP_GROUP, everyone=True, deleted=True)).uncounted == frozenset()


def test_a_stale_over_cap_row_leaves_the_sources_groups_stale() -> None:
    """Fails when an over-cap row past the bound, which names nobody, admits a reader by
    a fresh group, or caps them, so a read that keeps stale evidence loses the group."""
    stale_cap = _row(CAP_GROUP, age_s=601, holds=False)
    judged = _judge(ENG, stale_cap)
    assert judged.capped == frozenset() and judged.admitting() == {}
    kept = _judge(ENG, stale_cap, keep_stale=True)
    assert kept.capped == frozenset()
    assert kept.admitting() == {SOURCE: {"eng@example.com": stale_cap["read_at"]}}
    # A fresh over-cap row keeps each group's own read time.
    older = _row("eng@example.com", age_s=30, holds=True)
    assert _judge(older, _row(CAP_GROUP, holds=False)).admitting() == {
        SOURCE: {"eng@example.com": older["read_at"]}
    }


def test_a_stale_over_cap_row_that_names_the_reader_still_caps_them() -> None:
    judged = _judge(ENG, _row(CAP_GROUP, age_s=601, holds=True), keep_stale=True)
    assert judged.capped == {SOURCE} and judged.admitting() == {}


def test_no_over_cap_row_and_a_deleted_one_cap_nobody() -> None:
    assert _judge(ENG).capped == frozenset()
    assert _judge(ENG, _row(CAP_GROUP, deleted=True, holds=True)).capped == frozenset()
    assert _judge(ENG, _row(CAP_GROUP, holds=False)).admitting() == {
        SOURCE: {"eng@example.com": ENG["read_at"]}
    }


def test_a_row_the_statement_was_not_asked_for_counts_for_nothing() -> None:
    other = _row("ops@example.com", holds=True)
    assert _judge(other).admitting() == {}
