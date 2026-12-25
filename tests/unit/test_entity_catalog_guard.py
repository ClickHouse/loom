"""The removal guard of an entity catalogue (`server/knowledge/domain/entity_catalog.py`):
which partitions a run applies and which it holds, agreeing runs, a namespace admin's
confirmation and its preview, and when a removed catalogue's records are past the history
window, and a held partition across a rewrite by a build that does not know the guard."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from server.core.datetimes import iso_utc_ms
from server.knowledge.domain import entity_catalog as ec
from server.knowledge.domain.catalogue_declaration import CatalogueDeclaration
from server.knowledge.domain.entity_catalog import CatalogState, HeldPartition, PartitionState

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)
DECL = CatalogueDeclaration.model_validate(
    {"operation": "services", "entity_kind": "service", "columns": {"key": "id"}}
)


def _state(**baselines: int) -> CatalogState:
    """A fresh catalogue whose partitions were last accepted at these counts."""
    partitions = {
        p: PartitionState(rows=n, baseline=n, accepted_at=iso_utc_ms(NOW))
        for p, n in baselines.items()
    }
    return CatalogState(
        state="fresh", rows=sum(baselines.values()), partitions=partitions, spec_digest="d1"
    )


def _projected(**counts: int) -> ec.Projected:
    return ec.Projected([], dict(counts))


def _applied(state: CatalogState, outcome: ec.GuardOutcome, **kept: int) -> CatalogState:
    return ec.after_success(state, _projected(**kept), {}, outcome, LATER, "d1", DECL)


def test_a_partition_that_shrank_past_the_ratio_is_held_and_the_others_apply() -> None:
    """Fails when a shrink past the keep ratio is applied, or holds the partitions beside it."""
    state = _state(a=100, b=100, c=100)
    outcome = ec.guard({"a": 100, "b": 30, "c": 100}, state, 0.5, 0, NOW)
    assert outcome.accepted == {"a", "c"}
    assert outcome.held == {"b": HeldPartition(proposed=30, first_held_at=iso_utc_ms(NOW))}
    assert outcome.auto == frozenset()


@pytest.mark.parametrize(
    ("count", "accepted"),
    [(50, True), (49, False), (0, False), (150, True)],
    ids=["at-the-ratio", "below", "vanished", "grew"],
)
def test_the_ratio_is_rounded_up_against_the_baseline(count: int, accepted: bool) -> None:
    outcome = ec.guard({"a": count}, _state(a=100), 0.5, 0, NOW)
    assert ("a" in outcome.accepted) is accepted
    assert outcome.counts == {"a": count}


@pytest.mark.parametrize(
    ("ratio", "baseline", "share"), [(0.07, 100, 7), (0.14, 100, 14), (0.29, 100, 29)]
)
def test_a_count_of_exactly_the_share_is_accepted(ratio: float, baseline: int, share: int) -> None:
    """Fails when the share is taken from the product `ratio * baseline`, which rounds above
    the whole count (0.07 * 100 is 7.000000000000001), so a count of exactly that share is
    held."""
    state = _state(a=baseline)
    assert ec.guard({"a": share}, state, ratio, 0, NOW).accepted == {"a"}
    assert ec.guard({"a": share - 1}, state, ratio, 0, NOW).held.keys() == {"a"}


def test_a_vanished_partition_counts_0_and_a_0_baseline_or_a_new_one_is_accepted() -> None:
    state = _state(gone=100, empty=0)
    outcome = ec.guard({"new": 5}, state, 0.5, 0, NOW)
    assert outcome.accepted == {"new", "empty"}
    assert outcome.held == {"gone": HeldPartition(proposed=0, first_held_at=iso_utc_ms(NOW))}
    assert outcome.counts == {"empty": 0, "gone": 0, "new": 5}


def test_a_keep_ratio_of_0_accepts_every_count_and_1_holds_any_shrink() -> None:
    state = _state(a=100)
    assert ec.guard({}, state, 0.0, 0, NOW).accepted == {"a"}
    assert ec.guard({"a": 99}, state, 1.0, 0, NOW).held.keys() == {"a"}


def test_an_agreeing_run_counts_once_more_and_another_count_restarts_the_hold() -> None:
    """Fails when a later run that returns the same shrunk count starts the hold again, or
    one that returns another count keeps the old proposal."""
    state = _applied(_state(a=1000), ec.guard({"a": 300}, _state(a=1000), 0.5, 0, NOW))
    again = ec.guard({"a": 303}, state, 0.5, 0, LATER)
    assert again.held == {
        "a": HeldPartition(proposed=300, first_held_at=iso_utc_ms(NOW), agreeing_runs=1)
    }
    other = ec.guard({"a": 310}, state, 0.5, 0, LATER)
    assert other.held == {"a": HeldPartition(proposed=310, first_held_at=iso_utc_ms(LATER))}


@pytest.mark.parametrize(
    ("n", "proposed", "agrees"),
    [(300, 300, True), (303, 300, True), (304, 300, False), (1, 0, True), (2, 0, False)],
)
def test_a_count_agrees_within_1_percent_or_one_row(n: int, proposed: int, agrees: bool) -> None:
    assert ec.agrees(n, proposed) is agrees


def test_enough_agreeing_runs_confirm_a_hold_only_when_the_setting_allows() -> None:
    held = _state(a=100).model_copy(
        update={
            "held": {
                "a": HeldPartition(proposed=30, first_held_at=iso_utc_ms(NOW), agreeing_runs=1)
            }
        }
    )
    assert ec.guard({"a": 30}, held, 0.5, 0, LATER).held["a"].agreeing_runs == 2
    assert ec.guard({"a": 30}, held, 0.5, 3, LATER).held["a"].agreeing_runs == 2
    outcome = ec.guard({"a": 30}, held, 0.5, 2, LATER)
    assert (outcome.accepted, outcome.auto, outcome.held) == ({"a"}, {"a"}, {})
    after = _applied(held, outcome, a=30)
    assert after.partitions["a"] == PartitionState(
        rows=30, baseline=30, accepted_at=iso_utc_ms(LATER)
    )
    assert after.held == {} and after.state == "fresh"
    assert [(c.partition, c.by, c.proposed) for c in after.confirmations] == [("a", "auto", 30)]


def test_an_applied_run_takes_the_snapshot_count_as_baseline_and_the_stored_as_rows() -> None:
    """Fails when records the write refused lower the baseline the next run is judged by."""
    state = _state(a=100, b=50)
    outcome = ec.guard({"a": 90, "b": 0}, state, 0.0, 0, LATER)
    after = _applied(state, outcome, a=85)
    assert after.partitions == {
        "a": PartitionState(rows=85, baseline=90, accepted_at=iso_utc_ms(LATER))
    }
    assert after.rows == 85


def test_a_held_partition_keeps_its_entry_and_the_catalogue_reads_held() -> None:
    state = _state(a=100, b=100)
    outcome = ec.guard({"a": 100, "b": 10}, state, 0.5, 0, LATER)
    after = _applied(state, outcome, a=100, b=10)
    assert after.partitions["b"] == state.partitions["b"]
    assert after.state == "held" and set(after.held) == {"b"}
    assert after.last_accepted_at == iso_utc_ms(LATER)


def test_a_confirmation_lowers_the_baseline_asks_for_a_refresh_and_keeps_the_rows() -> None:
    """Fails when a confirm changes the shown rows before a run applies, or leaves the
    baseline the next agreeing run would be held against."""
    state = _applied(
        _state(a=100, b=100), ec.guard({"a": 30, "b": 20}, _state(a=100, b=100), 0.5, 0, NOW)
    )
    after = ec.confirmed(state, "a", LATER, "req-1")
    assert after.partitions["a"] == PartitionState(
        rows=100, baseline=30, accepted_at=iso_utc_ms(NOW)
    )
    assert after.requested and set(after.held) == {"b"} and after.state == "held"
    assert [(c.partition, c.by, c.request_id) for c in after.confirmations] == [
        ("a", "admin", "req-1")
    ]
    assert ec.guard({"a": 30, "b": 100}, after, 0.5, 0, LATER).accepted == {"a", "b"}
    last = ec.confirmed(after, "b", LATER, "req-2")
    assert last.state == "fresh" and last.held == {}


def test_a_stale_catalogue_stays_stale_after_a_confirmation() -> None:
    state = _applied(_state(a=100), ec.guard({"a": 30}, _state(a=100), 0.5, 0, NOW))
    stale = ec.after_failure(
        ec.after_failure(state, "timeout", NOW, "d1", "service"), "timeout", NOW, "d1", "service"
    )
    assert ec.confirmed(stale, "a", LATER, "").state == "stale"


def test_the_state_keeps_the_last_confirmations_only() -> None:
    many = [
        ec.Confirmation(partition=f"p{i}", at=iso_utc_ms(NOW), proposed=i, by="admin")
        for i in range(ec.CONFIRMATIONS_KEPT)
    ]
    state = _state(a=100).model_copy(
        update={
            "confirmations": many,
            "held": {"a": HeldPartition(proposed=1, first_held_at=iso_utc_ms(NOW))},
        }
    )
    after = ec.confirmed(state, "a", LATER, "")
    assert len(after.confirmations) == ec.CONFIRMATIONS_KEPT
    assert after.confirmations[-1].partition == "a" and after.confirmations[0].partition == "p1"


def test_the_preview_names_its_counts_and_its_hash_changes_with_them() -> None:
    state = _applied(_state(a=100), ec.guard({"a": 30}, _state(a=100), 0.5, 0, NOW))
    plan = ec.confirm_plan(state, "directory", "accounts", "a")
    assert (plan.accepted_rows, plan.proposed_rows, plan.would_retire) == (100, 30, 70)
    assert plan.preview_sha256 == ec.confirm_preview_sha256("directory", "accounts", "a", 100, 30)
    assert len(plan.preview_sha256) == 64
    others = {
        ec.confirm_preview_sha256("directory", "accounts", "a", 100, 31),
        ec.confirm_preview_sha256("directory", "accounts", "a", 99, 30),
        ec.confirm_preview_sha256("directory", "accounts", "b", 100, 30),
        ec.confirm_preview_sha256("other", "accounts", "a", 100, 30),
    }
    assert plan.preview_sha256 not in others and len(others) == 4
    with pytest.raises(KeyError):
        ec.confirm_plan(state, "directory", "accounts", "b")


def test_a_removal_clears_the_holds_and_purges_once_past_the_history_window() -> None:
    """Fails when a removed catalogue keeps the baselines of the records it retired: once
    declared again, its first run would be held against them while those records wait
    out the history window."""
    held = _applied(_state(a=100), ec.guard({"a": 30}, _state(a=100), 0.5, 0, NOW))
    first = ec.after_miss(held, NOW, 3600)
    assert first is not None
    removed = ec.after_miss(first, LATER, 3600)
    assert removed is not None
    assert (removed.state, removed.held, removed.removed_at) == ("removed", {}, iso_utc_ms(LATER))
    assert (removed.rows, removed.partitions) == (0, {})
    assert not ec.purge_due(removed, LATER + timedelta(days=179), 180)
    assert ec.purge_due(removed, LATER + timedelta(days=180), 180)
    assert not ec.purge_due(
        removed.model_copy(update={"purged": True}), LATER + timedelta(days=200), 180
    )
    assert not ec.purge_due(held, LATER + timedelta(days=200), 180)
    # A catalogue declared again starts as a first run: every partition is accepted.
    outcome = ec.guard({"a": 30}, removed, 0.5, 0, LATER)
    assert (outcome.accepted, outcome.held) == (frozenset({"a"}), {})
    back = _applied(removed, outcome, a=30)
    assert (back.state, back.removed_at, back.purged) == ("fresh", "", False)
    assert back.partitions["a"].baseline == 30


def test_a_removal_that_retired_nothing_is_made_again() -> None:
    """A catalogue marked removed with no removal time, by a build that retired nothing on
    removal, is removed again on the next miss, so its records retire; one removed with
    its time is left as it is."""
    marked = _state(a=100).model_copy(update={"state": "removed", "missing_since": iso_utc_ms(NOW)})
    again = ec.after_miss(marked, LATER, 3600)
    assert again is not None
    assert (again.state, again.removed_at, again.partitions) == ("removed", iso_utc_ms(LATER), {})
    assert ec.after_miss(again, LATER + timedelta(days=1), 3600) is None


@pytest.mark.parametrize("state", ["stale", "fresh"], ids=["failed", "applied"])
def test_a_removal_time_kept_into_another_state_is_removed_again(state: str) -> None:
    """Fails when a catalogue declared again after its removal keeps its old `removed_at`
    into another state, as the runs of a build that keeps the key leave it, and is then
    never removed again once undeclared: its records stay live, or retired and never
    deleted, since only a removed state is purged."""
    kept = CatalogState(state=state, entity_kind="service", removed_at=iso_utc_ms(NOW))
    first = ec.after_miss(kept, LATER, 3600)
    assert first is not None and first.missing_since == iso_utc_ms(LATER)
    removed = ec.after_miss(first, LATER + timedelta(hours=1), 3600)
    assert removed is not None
    assert (removed.state, removed.removed_at) == (
        "removed",
        iso_utc_ms(LATER + timedelta(hours=1)),
    )
    assert ec.purge_due(removed, LATER + timedelta(days=181), 180)


def _removed(**update: Any) -> CatalogState:
    """A catalogue removed at NOW, its records retired, after a run before it."""
    return CatalogState(
        state="removed",
        entity_kind="service",
        last_attempt_at=iso_utc_ms(NOW - timedelta(hours=1)),
        removed_at=iso_utc_ms(NOW),
    ).model_copy(update=update)


def test_a_removed_catalogue_that_fails_a_run_is_a_first_run_removed_again() -> None:
    """Fails when a removed catalogue, declared again, keeps `removed` after one failed run:
    the run may have written records part way, and once undeclared again the catalogue
    would count as removed already, so they would stay live and its purge would mark it
    done over them."""
    failed = ec.after_failure(_removed(), "timeout", LATER, "d2", "service")
    assert (failed.state, failed.removed_at, failed.purged) == ("first_run", "", False)
    first = ec.after_miss(failed, LATER, 3600)
    assert first is not None
    removed = ec.after_miss(first, LATER + timedelta(hours=1), 3600)
    assert removed is not None
    assert (removed.state, removed.removed_at) == (
        "removed",
        iso_utc_ms(LATER + timedelta(hours=1)),
    )


def test_a_removed_catalogue_run_by_a_build_that_keeps_removed_is_removed_again() -> None:
    """A rolling upgrade: a build whose failed run keeps the state `removed` still stamps
    its attempt, which a removal reads as a run since."""
    assert ec.after_miss(_removed(), LATER, 3600) is None
    ran = _removed(last_attempt_at=iso_utc_ms(LATER), failures=1)
    first = ec.after_miss(ran, LATER, 3600)
    assert first is not None and first.missing_since == iso_utc_ms(LATER)
    again = ec.after_miss(first, LATER + timedelta(hours=1), 3600)
    assert again is not None and again.removed_at == iso_utc_ms(LATER + timedelta(hours=1))


def test_a_catalogue_keeps_the_kind_its_records_are_of() -> None:
    """Fails when a catalogue declared with another kind runs while records of its old
    kind remain: a run, a retirement and a removal each read one kind, so nothing would
    retire the old records."""
    fresh = _state(a=10).model_copy(update={"entity_kind": "service"})
    assert not ec.kind_changed(None, "host")
    assert not ec.kind_changed(fresh, "service")
    assert ec.kind_changed(fresh, "host")
    # Removed, its records retired and waiting out the window: still of its kind.
    assert ec.kind_changed(_removed(), "host")
    purged = _removed(purged=True)
    assert ec.records_kind(purged) == "" and not ec.kind_changed(purged, "host")
    # A refused run keeps the kind its records are of; a run of a catalogue with none
    # takes the declared kind, which a write cut part way may have stored.
    refused = ec.after_failure(fresh, "kind_changed", LATER, "d2", "host")
    assert refused.entity_kind == "service"
    failed = ec.after_failure(purged, "timeout", LATER, "d2", "host")
    assert failed.entity_kind == "host" and not ec.kind_changed(failed, "host")
    assert ec.after_failure(CatalogState(), "timeout", LATER, "d1", "host").entity_kind == "host"


def test_a_state_a_build_without_the_guard_rewrites_keeps_its_holds() -> None:
    """A rolling upgrade: a replica of the build before the guard reads a state row that
    holds a partition, rewrites it as its own run does, and this build still holds the
    partition against the same baseline."""

    class Before(BaseModel):
        """The state row as that build reads it: none of the guard's keys, every other
        key kept."""

        model_config = ConfigDict(extra="allow")
        state: str = "first_run"
        failures: int = 0
        partitions: dict[str, dict[str, Any]] = {}

    accepted = _state(a=100, b=10)
    held = _applied(accepted, ec.guard({"a": 30, "b": 10}, accepted, 0.5, 0, NOW), b=10)
    by_admin = ec.Confirmation(partition="c", at=iso_utc_ms(NOW), proposed=5, by="admin")
    held = held.model_copy(update={"confirmations": [by_admin]})
    old = Before.model_validate_json(held.model_dump_json())
    # Its run applies every partition it returned and never lowers a baseline.
    partitions = {
        p: {**v, "rows": 30 if p == "a" else v["rows"]} for p, v in old.partitions.items()
    }
    rewritten = old.model_copy(update={"state": "fresh", "failures": 0, "partitions": partitions})
    back = CatalogState.model_validate_json(rewritten.model_dump_json())
    assert back.held == held.held and back.confirmations == held.confirmations
    assert back.partitions["a"].baseline == 100
    outcome = ec.guard({"a": 30, "b": 10}, back, 0.5, 0, LATER)
    assert set(outcome.held) == {"a"} and outcome.held["a"].agreeing_runs == 1


def test_the_origin_of_a_state_key_is_the_one_its_records_are_owned_by() -> None:
    key = ec.catalogue_key("directory", "accounts")
    assert key == "directory:accounts"
    assert ec.split_key(key) == ("directory", "accounts")
    assert ec.origin_of(key) == "catalog:directory/accounts"
