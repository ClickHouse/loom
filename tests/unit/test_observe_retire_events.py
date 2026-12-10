"""The observe_extract pass retires the transition events an earlier build wrote."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.workers import observe_extract as ox


class _CH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.queries: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.queries.append((" ".join(sql.split()), dict(params or {})))
        return list(self.rows)


@pytest.fixture
def pass_over(monkeypatch):
    """`run_pass` over one ClickHouse that has no session to distil; the tombstones the
    pass writes land in the returned list as (org, namespace, memory ids, update, skip)."""
    tombstoned: list[tuple[str, str, list[str], Any, Any]] = []

    async def no_sessions(cfg: Any, ch: Any, **_: Any) -> list[Any]:
        return []

    async def cascade(org, ids, *, when, namespace, update=None, ch=None, skip=None):
        tombstoned.append((org, namespace, list(ids), update, skip))
        return [{"memory_id": mid, "version": 9} for mid in ids]

    async def announce(changes):
        tombstoned.append(("announced", "", [c["memory_id"] for _, c in changes], None, None))

    monkeypatch.setattr(ox, "find_ready_sessions", no_sessions)
    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", announce)

    def run(ch: _CH, cfg: ox.ObserveExtractConfig | None = None):
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
        return asyncio.run(ox.run_pass(cfg))

    return run, tombstoned


def test_the_pass_tombstones_the_event_rows_it_finds_with_the_reason_on_each(pass_over) -> None:
    run, tombstoned = pass_over
    ch = _CH(
        [
            {"org": "o", "namespace": "a", "memory_id": "m1"},
            {"org": "o", "namespace": "a", "memory_id": "m2"},
            {"org": "p", "namespace": "b", "memory_id": "m3"},
        ]
    )
    result = run(ch)
    # one cascade per org and namespace, then one announcement of the rows it tombstoned
    assert [(t[0], t[1], t[2]) for t in tombstoned if t[0] != "announced"] == [
        ("o", "a", ["m1", "m2"]),
        ("p", "b", ["m3"]),
    ]
    reason = tombstoned[0][3](SimpleNamespace())["expire_reason"]
    assert reason.startswith("transition event retired")
    assert [t[2] for t in tombstoned if t[0] == "announced"] == [["m1", "m2"], ["m3"]]
    assert result.events_retired == 3 and not result.failures
    sql, params = ch.queries[-1]
    assert "startsWith(source_trace, {trace:String})" in sql and "has(tags, {event:String})" in sql
    assert "tombstoned_at IS NULL" in sql and params["trace"] == "observe.extract:event"
    assert params["event"] == "event" and params["lim"] == 500


def test_the_pass_reads_no_more_event_rows_than_its_cap(pass_over) -> None:
    run, _ = pass_over
    ch = _CH([])
    run(ch, ox.ObserveExtractConfig(max_events_retired_per_pass=7))
    assert ch.queries[-1][1]["lim"] == 7


def test_the_pass_stays_inside_the_scope_it_is_given(pass_over) -> None:
    run, _ = pass_over
    ch = _CH([])
    run(ch, ox.ObserveExtractConfig(org_filter="o", namespace_filter="a"))
    sql, params = ch.queries[-1]
    assert "org = {org_f:String}" in sql and "namespace = {ns_f:String}" in sql
    assert (params["org_f"], params["ns_f"]) == ("o", "a")


def test_a_pass_with_no_event_rows_writes_nothing(pass_over) -> None:
    run, tombstoned = pass_over
    result = run(_CH([]))
    assert tombstoned == [] and result.events_retired == 0


def test_a_head_that_is_no_longer_a_plain_event_row_is_left_alone(pass_over) -> None:
    run, tombstoned = pass_over
    run(_CH([{"org": "o", "namespace": "a", "memory_id": "m1"}]))
    skip = tombstoned[0][4]

    def head(**kw: Any) -> SimpleNamespace:
        fields: dict[str, Any] = {
            "memory_type": "semantic",
            "tags": ["event", "from_observation"],
            "source_trace": "observe.extract:event:o1>o2",
            "pinned": False,
            "lock_mode": "",
            "lock_until": None,
            "agent": "cc",
            "user_id": "u",
            "session_id": "s",
        }
        return SimpleNamespace(**{**fields, **kw})

    assert skip(head()) is False
    assert skip(head(pinned=True)) is True  # a person pinned it
    assert skip(head(lock_mode="no_delete")) is True
    assert skip(head(tags=["from_observation"])) is True  # rewritten since
    assert skip(head(source_trace="memory.set")) is True


def test_a_failed_retirement_is_a_failure_of_the_pass_and_not_a_crash(
    pass_over, monkeypatch
) -> None:
    run, _ = pass_over

    async def boom(*a: Any, **k: Any):
        raise RuntimeError("ch down")

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", boom)
    result = run(_CH([{"org": "o", "namespace": "a", "memory_id": "m1"}]))
    assert result.events_retired == 0
    assert len(result.failures) == 1 and "events" in result.failures[0]


def test_a_namespace_that_fails_leaves_the_next_one_to_retire(pass_over, monkeypatch) -> None:
    run, tombstoned = pass_over

    async def cascade(org, ids, *, when, namespace, update=None, ch=None, skip=None):
        if namespace == "a":
            raise RuntimeError("ch down")
        tombstoned.append((org, namespace, list(ids), update, skip))
        return [{"memory_id": mid, "version": 9} for mid in ids]

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", cascade)
    result = run(
        _CH(
            [
                {"org": "o", "namespace": "a", "memory_id": "m1"},
                {"org": "p", "namespace": "b", "memory_id": "m2"},
            ]
        )
    )
    assert [(t[1], t[2]) for t in tombstoned if t[0] != "announced"] == [("b", ["m2"])]
    assert result.events_retired == 1
    assert len(result.failures) == 1 and "events" in result.failures[0]


def _event_reads(ch: _CH) -> int:
    return sum(params.get("trace") == "observe.extract:event" for _, params in ch.queries)


def test_a_listing_shorter_than_the_cap_ends_the_scan_for_its_scope(pass_over) -> None:
    run, _ = pass_over
    ch = _CH([{"org": "o", "namespace": "a", "memory_id": "m1"}])
    scoped = ox.ObserveExtractConfig(org_filter="o")
    run(ch, scoped)
    run(ch, scoped)
    assert _event_reads(ch) == 1
    run(ch)  # another scope still reads
    assert _event_reads(ch) == 2


def test_a_full_listing_keeps_the_scan_going(pass_over) -> None:
    run, _ = pass_over
    ch = _CH([{"org": "o", "namespace": "a", "memory_id": "m1"}])
    cfg = ox.ObserveExtractConfig(max_events_retired_per_pass=1)
    run(ch, cfg)
    run(ch, cfg)
    assert _event_reads(ch) == 2


def test_a_namespace_that_failed_keeps_the_scan_going(pass_over, monkeypatch) -> None:
    run, _ = pass_over

    async def boom(*a: Any, **k: Any):
        raise RuntimeError("ch down")

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", boom)
    ch = _CH([{"org": "o", "namespace": "a", "memory_id": "m1"}])
    run(ch)
    run(ch)
    assert _event_reads(ch) == 2
