"""How a source's sync state reads in a search's coverage (`coverage_state.source_state`):
the first rule that matches decides, a source with no sync time never reads current, and
a worker's source is judged as its copies are."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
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
    Judged,
    source_state,
)
from server.knowledge.domain.sources import BUDGET_UNAVAILABLE, KnowledgeSource

NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
INTERVAL = 600
FULL_INTERVAL = 86_400
KNOWLEDGE = Path(__file__).resolve().parents[2] / "server" / "knowledge"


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


def _judged(
    src: KnowledgeSource, detail: dict[str, Any] | None, *, full_interval_s: int = FULL_INTERVAL
) -> Judged:
    return source_state(
        src, detail, now=NOW, sync_interval_s=INTERVAL, full_interval_s=full_interval_s
    )


def test_a_source_synced_within_twice_its_interval_is_current() -> None:
    assert _judged(_plain(), {"status": "ok", "last_synced_at": _ago(2 * INTERVAL)}) == (
        "current",
        NOW - timedelta(seconds=2 * INTERVAL),
        2 * INTERVAL,
    )


def test_a_second_past_twice_the_interval_reads_behind() -> None:
    state, _at, bound = _judged(
        _plain(), {"status": "ok", "last_synced_at": _ago(2 * INTERVAL + 1)}
    )
    assert (state, bound) == ("behind", 2 * INTERVAL)


def test_a_source_that_never_synced_is_behind_never_current() -> None:
    """A first import still running has no sync time: it reads behind."""
    assert _judged(_plain(), {"status": "importing"})[0] == "behind"
    assert _judged(_plain(), {})[0] == "behind"


@pytest.mark.parametrize("status", ["provider_removed", BUDGET_UNAVAILABLE, "rate_limited"])
def test_a_turn_that_did_not_fail_is_judged_by_its_sync_time(status: str) -> None:
    """A recording its provider removed, a budget store that did not answer and a rate
    limit leave the source syncing: current while recent, behind once old."""
    assert _judged(_plain(), {"status": status, "last_synced_at": _ago(1)})[0] == "current"
    old = {"status": status, "last_synced_at": _ago(2 * INTERVAL + 1)}
    assert _judged(_plain(), old)[0] == "behind"


@pytest.mark.parametrize("status", sorted(NOT_SYNCING_STATUSES))
def test_a_stopped_status_reads_not_syncing_however_recent(status: str) -> None:
    state, _at, bound = _judged(_plain(), {"status": status, "last_synced_at": _ago(1)})
    assert (state, bound) == ("not_syncing", None)


def test_governance_that_blocks_the_source_reads_not_syncing() -> None:
    detail = {"status": "ok", "last_synced_at": _ago(1), "blocked": ["held"]}
    assert _judged(_plain(), detail)[0] == "not_syncing"


def test_a_status_this_build_does_not_know_reads_unknown() -> None:
    assert _judged(_plain(), {"status": "later_word", "last_synced_at": _ago(1)})[0] == "unknown"


def test_a_missing_state_reads_unknown() -> None:
    assert _judged(_plain(), None) == ("unknown", None, None)


def test_the_status_sets_do_not_overlap() -> None:
    assert not NOT_SYNCING_STATUSES & SYNCING_STATUSES


def test_every_status_a_worker_turn_leaves_is_placed() -> None:
    assert schedule.NEEDS_PERSON | {schedule.FAILED} <= NOT_SYNCING_STATUSES
    assert schedule.HEALTHY <= SYNCING_STATUSES


def test_every_status_a_sync_turn_writes_is_placed() -> None:
    """A turn ends with `TurnResult.fail(status, error)`, most with the status as text:
    each one is in a set, so a renamed or a new status fails here instead of reading
    `unknown` in every search's coverage."""
    written: set[str] = set()
    for path in KNOWLEDGE.rglob("*.py"):
        text = path.read_text()
        if ".fail(" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "fail"
                and len(node.args) == 2
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                written.add(node.args[0].value)
    assert {"credential_invalid", "rate_limited"} <= written  # the scan finds the turns
    assert written - NOT_SYNCING_STATUSES - SYNCING_STATUSES == set()


def test_a_paused_assignment_reads_paused_whatever_its_state() -> None:
    detail = {"status": "failed", "verified_at": _ago(1)}
    assert _judged(_assigned(paused=True), detail) == ("paused", None, None)
    assert _judged(_assigned(paused=True), None) == ("paused", None, None)


def test_a_worker_source_verified_within_a_day_is_current() -> None:
    """Its lag bound is the silence its state is judged by: current up to it."""
    detail = {"status": "ok", "verified_at": _ago(schedule.SILENT_SECONDS)}
    assert _judged(_assigned(), detail) == (
        "current",
        NOW - timedelta(seconds=schedule.SILENT_SECONDS),
        schedule.SILENT_SECONDS,
    )


def test_a_worker_source_silent_past_a_day_is_not_syncing() -> None:
    detail = {"status": "ok", "verified_at": _ago(schedule.SILENT_SECONDS + 1)}
    assert _judged(_assigned(), detail) == (
        "not_syncing",
        NOW - timedelta(seconds=schedule.SILENT_SECONDS + 1),
        schedule.SILENT_SECONDS,
    )


def test_the_full_listing_interval_moves_no_state_or_bound() -> None:
    """A worker's source is bounded by the silence its copies are judged by, and one Loom
    syncs by its sync interval: the full listing interval changes neither."""
    worker = {"status": "ok", "verified_at": _ago(schedule.SILENT_SECONDS + 1)}
    synced = {"status": "ok", "last_synced_at": _ago(2 * INTERVAL + 1)}
    for src, detail in ((_assigned(), worker), (_plain(), synced)):
        judged = _judged(src, detail)
        for full in (900, 3 * schedule.SILENT_SECONDS):
            assert _judged(src, detail, full_interval_s=full) == judged


def test_a_worker_source_that_failed_or_needs_a_person_is_not_syncing() -> None:
    assert _judged(_assigned(), {"status": "failed", "verified_at": _ago(1)})[0] == "not_syncing"
    assert _judged(_assigned(), {"status": schedule.NEEDS_RECONNECT})[0] == "not_syncing"


def test_a_worker_source_never_verified_reads_unknown() -> None:
    """The worker rule decides before the time since the last sync: a worker's source
    with a sync time but no verified turn is not current."""
    detail = {"status": "ok", "last_synced_at": _ago(1)}
    assert _judged(_assigned(), detail)[0] == "unknown"
