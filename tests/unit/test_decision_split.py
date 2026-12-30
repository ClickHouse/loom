"""How a narrowing splits a kept decision by its versions' live lineage
(`server.memory.domain.decision_split.split`) and what it then does to the collection's
side (`server.memory.domain.decision_removal.narrowing_plan`): a version only the
narrowing items support moves, into one part per item; one another source supports
stays, stated again from that source's words when an item authored it; and the part that
holds every version, the originating item's first, is named to keep the decision's id and
key, which it does when nothing stays."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from server.memory.domain.decision_people import People, PersonRef
from server.memory.domain.decision_removal import moves_row, narrowing_plan
from server.memory.domain.decision_split import split
from server.memory.domain.decision_versions import VersionRead, active_version
from server.memory.domain.lineage import LineageEdge

T0 = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)
NS = "team"
KEY = (NS, "loom-decisions", "-", "-", "decision:storage_retries")
# Two items of the narrowing source and a document of another source, which the whole
# collection still reads.
ITEM_A = (NS, "drive/a")
ITEM_B = (NS, "drive/b")
WIDE = (NS, "wiki/w")
ITEMS = frozenset({ITEM_A, ITEM_B})


def _at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def _edge(
    at: tuple[str, str],
    stance: str,
    record_ids: tuple[str, ...],
    *,
    said: float = 0,
    state: str = "live",
) -> LineageEdge:
    return LineageEdge(
        org="acme",
        key=KEY,
        doc_namespace=at[0],
        source_uri=at[1],
        memory_id="00000000-0000-0000-0000-0000000000a1",
        section="",
        doc_revision=1,
        origin="document",
        item_type="doc",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state=state,
        cause="",
        kept_by="",
        pass_id="",
        record_ids=record_ids,
        stance=stance,
        said_at=_at(said),
    )


def _version(
    rid: str, said: float, *, status: str = "superseded", people: People | None = None
) -> VersionRead:
    return VersionRead(
        version_id=rid,
        said_at=_at(said),
        ingested_at=_at(said),
        status=status,
        current=status == "active",
        texts={"outcome": rid, "scenario": "storage"},
        people=people or People(),
        edges=(),
        memory_versions=(),
    )


def _actions(versions: list[VersionRead], edges: list[LineageEdge]) -> dict:
    plan = split(versions, edges, ITEMS)
    return {v.record_id: v.action for v in plan.versions}


def test_a_version_only_an_item_supports_moves_and_one_a_wide_source_supports_stays() -> None:
    versions = [_version("v1", 1), _version("v2", 2, status="active")]
    edges = [_edge(ITEM_A, "states", ("v1",)), _edge(WIDE, "states", ("v2",))]
    plan = split(versions, edges, ITEMS)
    assert {v.record_id: v.action for v in plan.versions} == {"v1": "move", "v2": "stay"}
    assert (plan.moving, plan.staying, plan.keeper) == (("v1",), ("v2",), None)
    assert [(p.origin, p.record_ids) for p in plan.parts] == [("drive/a", ("v1",))]


def test_a_shared_version_an_item_authored_is_rederived_and_one_it_restated_stays() -> None:
    versions = [_version("v1", 1), _version("v2", 2, status="active")]
    edges = [
        _edge(ITEM_A, "states", ("v1",)),
        _edge(WIDE, "restates", ("v1",)),
        _edge(ITEM_A, "restates", ("v2",)),
        _edge(WIDE, "changes", ("v2",)),
    ]
    plan = split(versions, edges, ITEMS)
    assert {v.record_id: v.action for v in plan.versions} == {"v1": "rederive", "v2": "stay"}
    assert plan.rederived == ("v1",)
    assert plan.versions[0].wide == (WIDE,)
    # The item's part copies both versions it supports: a staying version's text goes to
    # the mirror too, with the item's edge.
    assert [p.record_ids for p in plan.parts] == [("v1", "v2")]


def test_a_version_already_derived_again_is_rederived_whatever_the_items_stance() -> None:
    versions = [replace(_version("v1", 1, status="active"), rederived=True)]
    edges = [_edge(ITEM_A, "restates", ("v1",)), _edge(WIDE, "states", ("v1",))]
    assert _actions(versions, edges) == {"v1": "rederive"}


def test_the_part_holding_every_version_is_named_whatever_may_stay() -> None:
    """A version to state again stays only once a source can state it again: the part
    that holds it is named, so the caller moves it with the id when none can."""
    versions = [_version("v1", 1, status="active")]
    edges = [_edge(ITEM_A, "states", ("v1",)), _edge(WIDE, "restates", ("v1",))]
    plan = split(versions, edges, ITEMS)
    assert (plan.staying, plan.rederived, plan.keeper) == (("v1",), ("v1",), "drive/a")


def test_two_list_origins_give_two_parts_and_the_one_holding_every_version_keeps_the_id() -> None:
    versions = [_version("v1", 1), _version("v2", 2, status="active")]
    edges = [
        _edge(ITEM_A, "states", ("v1",), said=1),
        _edge(ITEM_B, "restates", ("v1",), said=3),
        _edge(ITEM_B, "changes", ("v2",), said=2),
    ]
    plan = split(versions, edges, ITEMS)
    assert plan.moving == ("v1", "v2")
    assert [(p.origin, p.record_ids) for p in plan.parts] == [
        ("drive/a", ("v1",)),
        ("drive/b", ("v1", "v2")),
    ]
    # The originating item's part (A said v1 first) holds v1 alone: B's holds every one.
    assert plan.keeper == "drive/b"


def test_the_originating_items_part_keeps_the_id_when_it_holds_every_version() -> None:
    versions = [_version("v1", 1), _version("v2", 2, status="active")]
    edges = [
        _edge(ITEM_B, "restates", ("v1",), said=2),
        _edge(ITEM_A, "states", ("v1",), said=1),
        _edge(ITEM_A, "changes", ("v2",), said=3),
        _edge(ITEM_B, "changes", ("v2",), said=4),
    ]
    plan = split(versions, edges, ITEMS)
    assert {p.origin for p in plan.parts} == {"drive/a", "drive/b"}
    assert plan.keeper == "drive/a"


def test_no_part_keeps_the_id_when_none_holds_every_version() -> None:
    versions = [_version("v1", 1), _version("v2", 2, status="active")]
    edges = [_edge(ITEM_A, "states", ("v1",)), _edge(ITEM_B, "changes", ("v2",))]
    plan = split(versions, edges, ITEMS)
    assert (plan.staying, plan.keeper) == ((), None)
    assert [p.record_ids for p in plan.parts] == [("v1",), ("v2",)]


def test_each_item_is_a_part_of_its_own_holding_its_edge_alone() -> None:
    """An item is its own list origin at narrowing time: two items that state one version
    are two parts, never merged, each with only its own edge."""
    versions = [_version("v1", 1, status="active")]
    edges = [_edge(ITEM_A, "states", ("v1",), said=1), _edge(ITEM_B, "restates", ("v1",), said=5)]
    plan = split(versions, edges, ITEMS)
    assert [(p.origin, p.record_ids, [e.source_uri for e in p.edges]) for p in plan.parts] == [
        ("drive/a", ("v1",), ["drive/a"]),
        ("drive/b", ("v1",), ["drive/b"]),
    ]


def test_a_decision_no_item_supports_is_not_split_and_a_retired_edge_supports_nothing() -> None:
    versions = [_version("v1", 1, status="active")]
    edges = [_edge(WIDE, "states", ("v1",)), _edge(ITEM_A, "states", ("v1",), state="retired")]
    plan = split(versions, edges, ITEMS)
    assert (plan.affected, plan.versions[0].action) == (False, "stay")


def test_the_collections_side_purges_what_moved_strips_what_is_restated_and_drops_items() -> None:
    owner = People(owner=PersonRef("Ben", ("pk-ben",)), owner_basis="field")
    versions = [
        _version("v1", 1),
        _version("v2", 2, people=owner),
        _version("v3", 3, status="active"),
    ]
    edges = [
        _edge(WIDE, "states", ("v1",)),
        _edge(ITEM_A, "states", ("v2",)),
        _edge(WIDE, "restates", ("v2",)),
        _edge(ITEM_B, "changes", ("v3",)),
    ]
    plan = narrowing_plan(
        versions,
        edges,
        ITEMS,
        moved={"v3"},
        rederived={"v2": (WIDE,)},
        cause="narrowed",
    )
    assert {s.record_id: s.action for s in plan.steps} == {
        "v1": "keep",
        "v2": "rederive",
        "v3": "purge",
    }
    stripped = next(s for s in plan.steps if s.record_id == "v2")
    assert stripped.remaining == (WIDE,)
    assert "owner" in stripped.cleared
    # The latest said of what stays is current, and the row moves off the moved version.
    assert (plan.current, plan.move_row) == ("v2", True)
    assert {e.source_uri for e in plan.dropped} == {"drive/a", "drive/b"}


def test_the_row_stays_when_the_active_version_stays_as_it_is() -> None:
    versions = [_version("v1", 1), _version("v2", 2, status="active")]
    edges = [_edge(ITEM_A, "states", ("v1",)), _edge(WIDE, "states", ("v2",))]
    plan = narrowing_plan(versions, edges, ITEMS, moved={"v1"}, rederived={}, cause="narrowed")
    assert (plan.current, plan.move_row, plan.purged) == ("v2", False, ("v1",))


@pytest.mark.parametrize(
    ("active", "moved", "rederived", "moves"),
    [
        ("v2", {"v1"}, set(), False),
        ("v2", {"v2"}, set(), True),
        ("v2", set(), {"v2"}, True),
        (None, set(), set(), True),
    ],
)
def test_the_row_moves_off_an_active_version_that_leaves_or_is_stripped(
    active: str | None, moved: set[str], rederived: set[str], moves: bool
) -> None:
    """The split's check for a writer's own edit and the settle read this one rule: fails
    when the row reads as staying on a version purged, stripped or missing, or as moving
    off one that stays as it is."""
    versions = [_version("v1", 1), _version("v2", 2, status="active" if active else "superseded")]
    assert moves_row(active_version(versions), moved, rederived) is moves
    plan = narrowing_plan(
        versions, [], ITEMS, moved=moved, rederived=dict.fromkeys(rederived, (WIDE,)), cause="n"
    )
    assert plan.move_row is moves
