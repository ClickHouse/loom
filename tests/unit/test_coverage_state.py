"""How a source's sync state reads in a search's coverage (`coverage_state.source_state`):
the first rule that matches decides, a source with no sync time never reads current, and
a worker's source is judged as its copies are."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.coverage_state import (
    NOT_SYNCING_STATUSES,
    SYNCING_STATUSES,
    source_state,
)
from server.knowledge.domain.sources import KnowledgeSource

NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
INTERVAL = 600


def _plain(name: str = "handbook") -> KnowledgeSource:
    return KnowledgeSource(org="acme", namespace="team", name=name, kind="web", source_id="s-1")


def _assigned(*, paused: bool = False) -> KnowledgeSource:
    config = AssignedSourceConfig(
        version=1,
        reader="pages",
        ref="notes-1",
        generation=1,
        profile_digest="ab" * 32,
        selection="selected",
        changed_since=False,
        max_documents=100,
        paused=paused,
    )
    return encode_assigned_source(
        org="acme",
        namespace="team",
        name="notes",
        source_id="22222222-2222-4333-8444-555555555555",
        worker_subject="sa:worker",
        registrant="sa:control",
        config=config,
        items=(AssignedItem(id="page-1"),),
    )


def _ago(seconds: float) -> str:
    return (NOW - timedelta(seconds=seconds)).isoformat()


def _judged(src: KnowledgeSource, detail: dict[str, Any] | str | None) -> Any:
    text = detail if detail is None or isinstance(detail, str) else json.dumps(detail)
    return source_state(src, text, now=NOW, sync_interval_s=INTERVAL)


def test_a_source_synced_within_twice_its_interval_is_current() -> None:
    got = _judged(_plain(), {"status": "ok", "last_synced_at": _ago(2 * INTERVAL)})
    assert (got.state, got.lag_bound_s) == ("current", 2 * INTERVAL)
    assert got.last_synced_at == NOW - timedelta(seconds=2 * INTERVAL)
    assert (got.name, got.kind) == ("handbook", "web")


def test_a_second_past_twice_the_interval_reads_behind() -> None:
    got = _judged(_plain(), {"status": "ok", "last_synced_at": _ago(2 * INTERVAL + 1)})
    assert (got.state, got.lag_bound_s) == ("behind", 2 * INTERVAL)


def test_a_source_that_never_synced_is_behind_never_current() -> None:
    """A first import still running has no sync time: it reads behind."""
    assert _judged(_plain(), {"status": "importing"}).state == "behind"
    assert _judged(_plain(), {}).state == "behind"


@pytest.mark.parametrize("status", sorted(NOT_SYNCING_STATUSES))
def test_a_stopped_status_reads_not_syncing_however_recent(status: str) -> None:
    got = _judged(_plain(), {"status": status, "last_synced_at": _ago(1)})
    assert got.state == "not_syncing"
    assert got.lag_bound_s is None


def test_governance_that_blocks_the_source_reads_not_syncing() -> None:
    detail = {"status": "ok", "last_synced_at": _ago(1), "blocked": ["held"]}
    assert _judged(_plain(), detail).state == "not_syncing"


def test_a_status_this_build_does_not_know_reads_unknown() -> None:
    got = _judged(_plain(), {"status": "later_word", "last_synced_at": _ago(1)})
    assert got.state == "unknown"


@pytest.mark.parametrize("detail", [None, "not json", "[1, 2]", "{"])
def test_a_missing_or_unreadable_state_reads_unknown(detail: str | None) -> None:
    got = _judged(_plain(), detail)
    assert (got.state, got.last_synced_at, got.lag_bound_s) == ("unknown", None, None)


def test_the_status_sets_do_not_overlap() -> None:
    assert not NOT_SYNCING_STATUSES & SYNCING_STATUSES


def test_a_paused_assignment_reads_paused_whatever_its_state() -> None:
    detail = {"status": "failed", "verified_at": _ago(1)}
    assert _judged(_assigned(paused=True), detail).state == "paused"
    assert _judged(_assigned(paused=True), None).state == "paused"


def test_a_worker_source_verified_within_a_day_is_current() -> None:
    got = _judged(_assigned(), {"status": "ok", "verified_at": _ago(schedule.SILENT_SECONDS)})
    assert (got.state, got.lag_bound_s) == ("current", schedule.SILENT_SECONDS)
    assert got.last_synced_at == NOW - timedelta(seconds=schedule.SILENT_SECONDS)


def test_a_worker_source_silent_past_a_day_is_not_syncing() -> None:
    got = _judged(_assigned(), {"status": "ok", "verified_at": _ago(schedule.SILENT_SECONDS + 1)})
    assert got.state == "not_syncing"


def test_a_worker_source_that_failed_or_needs_a_person_is_not_syncing() -> None:
    assert _judged(_assigned(), {"status": "failed", "verified_at": _ago(1)}).state == (
        "not_syncing"
    )
    assert _judged(_assigned(), {"status": schedule.NEEDS_RECONNECT}).state == "not_syncing"


def test_a_worker_source_never_verified_reads_unknown() -> None:
    """The worker rule decides before the time since the last sync: a worker's source
    with a sync time but no verified turn is not current."""
    detail = {"status": "ok", "last_synced_at": _ago(1)}
    assert _judged(_assigned(), detail).state == "unknown"
