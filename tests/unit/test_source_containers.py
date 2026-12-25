"""Each container's own entry in a source's sync state (server/knowledge/domain/
source_containers.py): how a turn's records merge, the source's synced-through time, which
container is behind, the items given up under each, and what a status shows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from server.knowledge.app import source_sync
from server.knowledge.domain import source_containers as containers
from server.knowledge.domain import sync_health
from server.knowledge.domain.source_containers import Seen
from server.knowledge.domain.sources import sync_of

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
EARLIER = "2026-12-13T09:00:00+00:00"
STAMP = "2026-12-13T11:00:00+00:00"


def _seen(health: Any = "ok", *, synced: str | None = None, error: str = "") -> Seen:
    return Seen(name="design", health=health, synced_through=synced, error=error)


def _at(minutes_ago: int) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


def _entry(
    health: str = "ok", *, synced: str = "", since: str = EARLIER, **kw: Any
) -> dict[str, Any]:
    return {
        "name": "",
        "synced_through": synced,
        "health": health,
        "health_since": since,
        "first_seen": EARLIER,
        **kw,
    }


# ---- record -----------------------------------------------------------------------------


def test_a_record_without_a_time_keeps_the_stored_one() -> None:
    first = containers.record(None, _seen(synced=EARLIER), now=STAMP)
    again = containers.record(first, _seen("failing", error="http_503"), now=STAMP)
    assert first["synced_through"] == again["synced_through"] == EARLIER
    assert containers.record(None, _seen(), now=STAMP)["synced_through"] == ""


def test_a_held_record_keeps_the_stored_time_whatever_it_reached() -> None:
    """Fails when a container with an item still waiting advances its time past it."""
    first = containers.record(None, _seen(synced=EARLIER), now=EARLIER)
    held = containers.record(first, _seen(synced=STAMP), now=STAMP, hold=True)
    assert (held["synced_through"], held["health"]) == (EARLIER, "ok")
    assert (
        containers.record(None, _seen(synced=STAMP), now=STAMP, hold=True)["synced_through"] == ""
    )
    merged, _ = containers.merge(
        {"C1": first, "C2": first},
        {"C1": _seen(synced=STAMP), "C2": _seen(synced=STAMP)},
        None,
        now=STAMP,
        held={"C1"},
    )
    assert (merged["C1"]["synced_through"], merged["C2"]["synced_through"]) == (EARLIER, STAMP)


def test_a_change_of_health_starts_health_since_again() -> None:
    first = containers.record(None, _seen(), now=EARLIER)
    assert (first["health_since"], first["first_seen"]) == (EARLIER, EARLIER)
    assert containers.record(first, _seen(synced=STAMP), now=STAMP)["health_since"] == EARLIER
    failing = containers.record(first, _seen("failing"), now=STAMP)
    assert (failing["health_since"], failing["first_seen"]) == (STAMP, EARLIER)


def test_a_container_that_never_completes_a_read_falls_behind_however_its_health_flips() -> None:
    """Fails when a container never read whole is dated from its last change of health:
    one that fails and recovers turn after turn would then never read behind."""
    entry = containers.record(None, _seen(), now=_at(300))
    for minutes_ago, health in ((240, "failing"), (180, "ok"), (120, "failing"), (60, "ok")):
        entry = containers.record(entry, _seen(health), now=_at(minutes_ago))
    assert (entry["synced_through"], entry["health_since"]) == ("", _at(60))
    stored = {"C1": entry}
    assert containers.synced_through(stored) == NOW - timedelta(minutes=300)
    assert containers.behind(stored, lag_bound_s=90 * 60, now=NOW) == [("C1", 300 * 60.0)]


def test_failures_count_the_turns_in_a_row_a_container_failed() -> None:
    entry = containers.record(None, _seen(), now=STAMP)
    counts = []
    for health in ("failing", "failing", "rate_limited", "ok", "failing", "stopped"):
        entry = containers.record(entry, _seen(health), now=STAMP)
        counts.append(entry["failures"])
    assert counts == [1, 2, 3, 0, 1, 0]


# ---- merge ------------------------------------------------------------------------------


def test_merge_keeps_only_the_source_s_containers_now() -> None:
    stored = {"C1": _entry(synced=EARLIER), "C2": _entry(synced=EARLIER)}
    merged, dropped = containers.merge(stored, {"C3": _seen()}, frozenset({"C1", "C3"}), now=STAMP)
    assert sorted(merged) == ["C1", "C3"] and dropped == 0
    assert merged["C1"]["synced_through"] == EARLIER


def test_merge_keeps_an_unreached_container_as_stored_and_first_sees_a_new_one() -> None:
    """Fails when a container the turn did not reach flips to ok, or loses its count of
    failed turns, or when one the source has is left out until a turn reaches it."""
    failing = _entry("failing", synced=EARLIER, failures=2, error="http_503", name="design")
    merged, _ = containers.merge({"C1": failing}, {}, frozenset({"C1", "C2"}), now=STAMP)
    kept, new = merged["C1"], merged["C2"]
    assert (kept["health"], kept["failures"], kept["error"]) == ("failing", 2, "http_503")
    assert (kept["synced_through"], kept["health_since"]) == (EARLIER, EARLIER)
    assert (new["health"], new["synced_through"], new["first_seen"]) == ("ok", "", STAMP)
    # A container never named is shown by its id.
    assert {c["id"]: c["name"] for c in containers.shown(merged)[containers.CONTAINERS]} == {
        "C1": "design",
        "C2": "C2",
    }


def test_merge_keeps_every_stored_entry_when_the_turn_did_not_learn_the_containers() -> None:
    stored = {"C1": _entry(synced=EARLIER), "C2": _entry(synced=EARLIER)}
    merged, _ = containers.merge(stored, {"C1": _seen(synced=STAMP)}, None, now=STAMP)
    assert sorted(merged) == ["C1", "C2"]
    assert (merged["C1"]["synced_through"], merged["C2"]["synced_through"]) == (STAMP, EARLIER)


def test_merge_drops_a_malformed_entry_and_counts_it() -> None:
    stored = {"C1": "x", "C2": {"health": 3}, "C3": _entry(failures="many"), "C" * 300: _entry()}
    merged, dropped = containers.merge(stored, {}, None, now=STAMP)
    assert list(merged) == ["C3"] and dropped == 3
    assert merged["C3"]["failures"] == 0  # a field of the wrong type reads as its default
    assert containers.merge(["not", "a", "map"], {}, None, now=STAMP) == ({}, 0)


# ---- the source's time and the containers behind -----------------------------------------


def test_synced_through_is_the_earliest_live_container() -> None:
    stored = {
        "ok": _entry(synced=_at(10)),
        "failing": _entry("failing", synced=_at(50)),
        "no_access": _entry("no_access", synced=_at(30)),
        "archived": _entry("stopped", synced=_at(900)),  # never holds the source back
        "new": _entry(first_seen=_at(20)),  # never read whole: since first seen
    }
    assert containers.synced_through(stored) == NOW - timedelta(minutes=50)
    del stored["failing"]
    assert containers.synced_through(stored) == NOW - timedelta(minutes=30)
    assert containers.synced_through({}) is None
    assert containers.synced_through({"archived": _entry("stopped", synced=_at(9))}) is None
    assert containers.synced_through(None) is None


def test_behind_lists_the_containers_past_the_bound_oldest_first() -> None:
    stored = {
        "C1": _entry(synced=_at(10)),
        "C2": _entry(synced=_at(90)),
        "C3": _entry("failing", synced=_at(60)),
        "C4": _entry("stopped", synced=_at(600)),
    }
    assert containers.behind(stored, lag_bound_s=45 * 60, now=NOW) == [
        ("C2", 90 * 60.0),
        ("C3", 60 * 60.0),
    ]
    assert containers.behind(stored, lag_bound_s=120 * 60, now=NOW) == []


def test_lagging_names_the_container_behind_longest() -> None:
    stored = {
        "C1": _entry(synced=_at(10), name="general"),
        "C2": _entry("failing", synced=_at(90), name="design"),
    }
    assert containers.lagging(stored, lag_bound_s=45 * 60, now=NOW) == "design"
    stored["C2"]["name"] = ""
    assert containers.lagging(stored, lag_bound_s=45 * 60, now=NOW) == "C2"
    assert containers.lagging(stored, lag_bound_s=120 * 60, now=NOW) == ""
    assert containers.lagging(stored, lag_bound_s=None, now=NOW) == ""


# ---- items given up ---------------------------------------------------------------------


def test_count_failing_counts_given_up_items_of_each_container_read_whole() -> None:
    waits = {
        **{f"d{n}": ["r1", 3, "http_503"] for n in range(7)},
        "w1": ["r1", 2, "http_503"],  # still waiting
        "e1": ["r1", 3, "http_503"],  # under a project this turn could not read
        "x1": "malformed",
    }
    listed = {**{f"d{n}": "P1" for n in range(7)}, "w1": "P1", "x1": "P1"}
    stored = {
        "P1": _entry(synced=EARLIER),
        "P2": _entry("failing", synced=EARLIER, failing_items=4, failing_item_ids=["e0"]),
    }
    seen = {"P1": _seen(synced=STAMP), "P2": _seen("failing")}
    merged, _ = containers.merge(stored, seen, None, now=STAMP)
    containers.count_failing(merged, seen, waits, listed, passes=3)
    assert merged["P1"]["failing_items"] == 7
    assert merged["P1"]["failing_item_ids"] == ["d0", "d1", "d2", "d3", "d4"]
    assert (merged["P2"]["failing_items"], merged["P2"]["failing_item_ids"]) == (4, ["e0"])


# ---- what a status shows ----------------------------------------------------------------


def test_shown_lists_the_failing_first_then_the_oldest_and_counts_every_one() -> None:
    stored: dict[str, Any] = {
        "ok-new": _entry(synced=_at(5)),
        "stopped": _entry("stopped", synced=_at(600)),
        "failing-late": _entry("failing", since=_at(5)),
        "ok-old": _entry(synced=_at(50)),
        "failing-long": _entry("no_access", since=_at(500)),
        # Never read whole: dated from when it was first seen, as `behind` dates it.
        "first-seen": _entry(first_seen=_at(1)),
        "bad": "x",
    }
    block = containers.shown(stored)
    order = [c["id"] for c in block["containers"]]
    assert order == ["failing-long", "failing-late", "ok-old", "ok-new", "first-seen", "stopped"]
    assert block["containers_total"] == 6
    many = {f"C{n:03d}": _entry(synced=_at(n)) for n in range(73)}
    block = containers.shown(many)
    assert len(block["containers"]) == containers.CONTAINERS_SHOWN_MAX
    assert block["containers_total"] == 73 and block["containers"][0]["id"] == "C072"
    assert containers.shown({}) == {} and containers.shown(None) == {}


# ---- a detail written before containers --------------------------------------------------


def _health(detail: dict[str, Any], now: datetime) -> sync_health.SourceHealth:
    return sync_health.source_health(
        detail,
        schedule="pull",
        interval_s=900,
        age_factor=3.0,
        admin_paused=False,
        budget_paused_until=None,
        now=now,
    )


def test_a_detail_without_containers_is_read_as_before() -> None:
    detail = {"status": "ok", "last_synced_at": _at(5)}
    assert "containers" not in sync_of('{"status": "ok"}')
    health = _health(detail, NOW)
    assert (health.state, health.last_synced_at) == ("current", NOW - timedelta(minutes=5))
    # With one container that lags, the source reads from it.
    detail["containers"] = {"C1": _entry("failing", synced=_at(50)), "C2": _entry(synced=_at(1))}
    health = _health(detail, NOW)
    assert (health.state, health.last_synced_at) == ("behind", NOW - timedelta(minutes=50))


def test_a_mirrored_source_s_namespace_row_reads_from_its_containers_time() -> None:
    """Fails when the time a mirrored source's namespace row keeps of its containers, whose
    entries are in its mirror's row, is not its time; a malformed one is no time."""
    row = {"status": "ok", "last_synced_at": _at(5), containers.SYNCED_THROUGH: _at(50)}
    health = _health(row, NOW)
    assert (health.state, health.last_synced_at) == ("behind", NOW - timedelta(minutes=50))
    row[containers.SYNCED_THROUGH] = "not a time"
    assert containers.source_synced_through(NOW, row) == NOW
    assert containers.source_synced_through(None, {}) is None


def test_an_n1_turn_leaves_containers_as_stored() -> None:
    stored = {"C1": _entry(synced=EARLIER, name="design")}
    detail: dict[str, Any] = {"containers": stored}
    source_sync._record_turn(detail, source_sync.TurnResult(), STAMP)
    assert detail["containers"] == stored
