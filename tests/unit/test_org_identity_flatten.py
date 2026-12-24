"""The org identity source's flattening of nested groups and the re-keying of its rows for
the sources that read them (`server.knowledge.domain.org_identity`)."""

from __future__ import annotations

import random
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.app import org_identity as app
from server.knowledge.domain.group_cap import CAP_GROUP
from server.knowledge.domain.org_identity import (
    ORG_NAMESPACE,
    ORG_SOURCE_ID,
    Flat,
    Nesting,
    as_declared,
    evidence_routes,
    flatten,
    heights,
    join_members,
)


def test_a_group_holds_the_groups_within_the_depth_bound_breadth_first() -> None:
    edges = {"eng": ["backend", "frontend"], "backend": ["db"], "db": ["oncall"]}
    assert flatten(edges, "eng", 2) == Flat(("eng", "backend", "frontend", "db"), depth_cut=1)
    assert flatten(edges, "eng", 3) == Flat(("eng", "backend", "frontend", "db", "oncall"))
    assert flatten(edges, "eng", 1) == Flat(("eng", "backend", "frontend"), depth_cut=1)


def test_a_cycle_is_walked_once_and_counted() -> None:
    edges = {"a": ["b"], "b": ["c"], "c": ["a"]}
    assert flatten(edges, "a", 10) == Flat(("a", "b", "c"), cycle_cut=1)
    # A group holding itself.
    assert flatten({"a": ["a"]}, "a", 10) == Flat(("a",), cycle_cut=1)


def test_a_group_reached_twice_counts_once_and_is_no_cycle() -> None:
    edges = {"a": ["b", "c"], "b": ["d"], "c": ["d"]}
    assert flatten(edges, "a", 10) == Flat(("a", "b", "c", "d"))


def test_a_held_group_the_directory_does_not_name_holds_nothing_more() -> None:
    assert flatten({"a": ["gone"]}, "a", 10) == Flat(("a", "gone"))
    assert flatten({}, "solo", 10) == Flat(("solo",))


def test_a_height_is_the_longest_run_below_and_a_cycle_passes_the_bound() -> None:
    edges = {"eng": ["backend", "frontend"], "backend": ["db"], "db": [], "frontend": ["gone"]}
    assert heights(edges, 3) == {"eng": 2, "backend": 1, "db": 0, "frontend": 1}
    # Past the bound, a cycle, and a group holding one that reaches a cycle.
    assert heights(edges, 1)["eng"] == 2
    assert heights({"a": ["b"], "b": ["a"], "c": ["a"]}, 5) == {"a": 6, "b": 6, "c": 6}
    assert heights({"a": ["a"]}, 5) == {"a": 6}


def test_a_group_many_hold_is_one_walk_and_a_cycle_a_walk_per_depth() -> None:
    hub = Nesting.of({"h1": ["hub"], "h2": ["hub"], "hub": ["leaf"], "leaf": []}, 10)
    assert hub.order(["h1", "h2", "hub", "leaf"]) == [
        ("leaf", 0),
        ("hub", 1),
        ("h1", 2),
        ("h2", 2),
    ]
    cycle = Nesting.of({"a": ["b"], "b": ["a"]}, 2)
    assert cycle.order(["a"]) == [("a", 0), ("b", 1), ("a", 2)]
    assert not cycle.shallow("a") and hub.shallow("h1")


def test_a_walk_joins_its_own_members_and_its_held_walks_within_the_bound() -> None:
    held = [frozenset({"bob@example.com"}), frozenset({"ann@example.com"})]
    assert join_members(["ann@example.com"], held, 2) == {"ann@example.com", "bob@example.com"}
    assert join_members(["ann@example.com"], held, 1) is None
    assert join_members(None, held, 10) is None


def _directory(rng: random.Random) -> tuple[dict[str, list[str]], dict[str, bool], dict[str, Any]]:
    """A small directory: groups holding listed and unlisted groups, cycles included, some
    not read whole, some with no stored row, each with up to three own members."""
    groups = [f"g{i}" for i in range(rng.randint(1, 12))]
    held = [*groups, "gone"]
    edges = {
        g: sorted(set(rng.sample(held, rng.randint(0, min(3, len(held))))) - {g}) for g in groups
    }
    complete = {g: rng.random() > 0.1 for g in groups}
    own: dict[str, Any] = {
        g: [f"p{rng.randint(0, 9)}@example.com" for _ in range(rng.randint(0, 3))]
        for g in groups
        if rng.random() > 0.05
    }
    return edges, complete, own


def _breadth_first(
    edges: dict[str, list[str]], complete: dict[str, bool], own: dict[str, Any], depth: int
) -> dict[str, list[str] | None]:
    """Each group's members by its breadth-first walk: None when it reaches a group not
    read whole or with no stored row, or names more than `GROUP_MEMBERS_MAX`."""
    out: dict[str, list[str] | None] = {}
    for root in edges:
        listed = [g for g in flatten(edges, root, depth).groups if g in edges]
        if not all(complete[g] and g in own for g in listed):
            out[root] = None
            continue
        members = sorted({m for g in listed for m in own[g]})
        out[root] = members if len(members) <= app.GROUP_MEMBERS_MAX else None
    return out


@pytest.mark.parametrize("seed", range(200))
async def test_each_walk_admits_what_its_breadth_first_walk_does(
    monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    """Fails when a group's joined walks name other members than the groups its
    breadth-first walk reaches within the bound, when a group read again across pages
    loses its members, or when a group whose walk is within its height cuts a path."""
    rng = random.Random(seed)
    edges, complete, own = _directory(rng)
    depth = rng.randint(1, 4)
    monkeypatch.setattr(app, "GROUP_MEMBERS_MAX", rng.choice([3, 6, 100]))
    reads: list[str] = []

    async def direct_members(org: str, groups: Any, read_at: datetime) -> dict[str, Any]:
        reads.extend(groups)
        return {g: own[g] for g in groups if g in own}

    monkeypatch.setattr(app.store, "direct_members", direct_members)
    nesting = Nesting.of(edges, depth)
    walks = app._Walks("acme", datetime(2026, 3, 4, tzinfo=UTC), nesting, complete)
    found: dict[str, list[str] | None] = {}
    page = rng.randint(1, 5)
    for at in range(0, len(walks.order), page):
        found |= await walks.page(walks.order[at : at + page])
    assert found == _breadth_first(edges, complete, own, depth)
    assert len(reads) == len(set(reads))
    for group in edges:
        if nesting.shallow(group):
            flat = flatten(edges, group, depth)
            assert (flat.depth_cut, flat.cycle_cut) == (0, 0)


def test_an_entry_reads_its_id_and_for_an_authoritative_source_its_addresses() -> None:
    wanted = [("m1", "s1", "g-1"), ("m1", "s1", "eng@example.com"), ("m2", "s2", "eng@example.com")]
    by_email = {"eng@example.com": ["g-1"]}
    routes = evidence_routes(wanted, {("m1", "s1")}, by_email)
    assert routes == {
        "g-1": {("m1", "s1", "g-1"), ("m1", "s1", "eng@example.com")},
        "eng@example.com": {("m1", "s1", "eng@example.com"), ("m2", "s2", "eng@example.com")},
    }


def _row(namespace: str, source_id: str, group: str, members: list[str]) -> dict[str, object]:
    return {"namespace": namespace, "source_id": source_id, "group": group, "members": members}


def test_org_rows_are_rekeyed_for_each_source_that_reads_them() -> None:
    org = _row(ORG_NAMESPACE, ORG_SOURCE_ID, "g-1", ["ann@example.com"])
    cap = _row(ORG_NAMESPACE, ORG_SOURCE_ID, CAP_GROUP, [])
    own = _row("m1", "s1", "local", ["bob@example.com"])
    routes = {"g-1": [("m2", "s2", "eng@example.com"), ("m1", "s1", "g-1")]}
    out = as_declared([org, cap, own], routes, [("m2", "s2"), ("m1", "s1"), ("m1", "s1")])
    assert out == [
        _row("m1", "s1", "g-1", ["ann@example.com"]),
        _row("m2", "s2", "eng@example.com", ["ann@example.com"]),
        _row("m1", "s1", CAP_GROUP, []),
        _row("m2", "s2", CAP_GROUP, []),
        own,
    ]


def test_an_org_row_no_entry_names_is_dropped() -> None:
    org = _row(ORG_NAMESPACE, ORG_SOURCE_ID, "g-unused", ["ann@example.com"])
    assert as_declared([org], {}, [("m1", "s1")]) == []
