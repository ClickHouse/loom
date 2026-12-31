"""The org identity source's flattening of nested groups and the re-keying of its rows for
the sources that read them (`server.knowledge.domain.org_identity`)."""

from __future__ import annotations

import random
from collections import deque
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.app import org_identity as app
from server.knowledge.domain import org_identity as domain
from server.knowledge.domain.group_cap import CAP_GROUP
from server.knowledge.domain.org_identity import (
    ORG_NAMESPACE,
    ORG_SOURCE_ID,
    Nesting,
    as_declared,
    cut_edges,
    evidence_routes,
    heights,
    join_members,
)


def _cuts(edges: dict[str, list[str]], bound: int) -> tuple[int, int]:
    return cut_edges(Nesting.of(edges, bound))


@pytest.mark.parametrize(("bound", "depth_cut"), [(3, 0), (2, 1), (1, 2)])
def test_each_edge_past_the_depth_bound_below_some_group_is_counted_once(
    bound: int, depth_cut: int
) -> None:
    """Fails when an edge the bound cuts below some group goes uncounted, or is counted
    for each group whose walk crosses it: at a bound of 1, eng's walk cuts backend to db
    and backend's walk cuts db to oncall."""
    edges = {"eng": ["backend", "frontend"], "backend": ["db"], "db": ["oncall"]}
    edges |= {"frontend": [], "oncall": []}
    assert _cuts(edges, bound) == (depth_cut, 0)


def test_a_cycle_is_counted_once_and_cut_by_depth_only_past_the_bound() -> None:
    """Fails when a cycle is counted for each group on it, or when its edges count as depth
    cuts while every group's walk reaches every group of the cycle: at a bound of 1, each
    group's walk stops one edge short of the third group."""
    assert _cuts({"a": ["b"], "b": ["c"], "c": ["a"]}, 10) == (0, 1)
    assert _cuts({"a": ["b"], "b": ["c"], "c": ["a"]}, 1) == (3, 1)
    # A group holding itself.
    assert _cuts({"a": ["a"]}, 10) == (0, 1)


def test_an_edge_another_path_reaches_within_the_bound_is_no_depth_cut() -> None:
    """Fails when an edge at the bound below one path counts while a shorter path reaches
    the group it holds: every group's walk reaches d and e within 2 levels."""
    edges = {"a": ["b", "d"], "b": ["c", "d"], "c": ["d"], "d": ["e"], "e": []}
    assert _cuts(edges, 2) == (0, 0)


def test_an_edge_a_walk_around_a_cycle_stops_before_is_a_depth_cut() -> None:
    """Fails when an edge cut by a walk that enters a cycle goes uncounted: c's walk at a
    bound of 2 is c, a and b, so y, held by b alone, is not c's."""
    edges = {"a": ["b"], "b": ["c", "y"], "c": ["a"], "y": []}
    assert _cuts(edges, 2) == (1, 1)


def test_a_group_reached_twice_is_no_cycle() -> None:
    assert _cuts({"a": ["b", "c"], "b": ["d"], "c": ["d"], "d": []}, 10) == (0, 0)


def test_an_edge_to_a_group_the_turn_did_not_list_cuts_nothing() -> None:
    assert _cuts({"a": ["gone"]}, 1) == (0, 0)
    assert _cuts({}, 10) == (0, 0)


def test_many_holders_of_one_group_count_its_cuts_once() -> None:
    """Fails when a cycle or a path past the bound below a group many groups hold is
    counted once for each holder, or a pass of walks loses one: 10,000 holders, about ten
    passes, of a group whose subtree holds one cycle and one path past the bound."""
    edges: dict[str, list[str]] = {f"h{i}": ["all"] for i in range(10_000)}
    edges |= {"all": ["t0", "loop"], "loop": ["all"]}
    edges |= {f"t{i}": [f"t{i + 1}"] for i in range(9)} | {"t9": []}
    assert _cuts(edges, 10) == (1, 1)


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


def _reached(edges: dict[str, list[str]], root: str, depth: int) -> dict[str, int]:
    """The groups a breadth-first walk from `root` reaches within `depth` levels, each
    once with its level, `root` first."""
    seen = {root: 0}
    queue = deque([root])
    while queue:
        group = queue.popleft()
        if seen[group] < depth:
            for child in edges.get(group, ()):
                if child not in seen:
                    seen[child] = seen[group] + 1
                    queue.append(child)
    return seen


def _depth_cut(edges: dict[str, list[str]], depth: int) -> int:
    """The edges some group's breadth-first walk reaches at its last level and does not
    follow to a listed group it reaches by no other path, each once."""
    cut: set[tuple[str, str]] = set()
    for root in edges:
        level = _reached(edges, root, depth)
        cut |= {
            (group, child)
            for group, at in level.items()
            if at == depth
            for child in edges.get(group, ())
            if child in edges and child not in level
        }
    return len(cut)


def _acyclic(edges: dict[str, list[str]]) -> bool:
    """Whether no group of `edges` holds itself through the groups `edges` names."""
    holders = {g: 0 for g in edges}
    for children in edges.values():
        for child in children:
            if child in holders:
                holders[child] += 1
    ready = [g for g, n in holders.items() if not n]
    for group in ready:
        for child in edges[group]:
            if child in holders:
                holders[child] -= 1
                if not holders[child]:
                    ready.append(child)
    return len(ready) == len(edges)


def _breadth_first(
    edges: dict[str, list[str]], complete: dict[str, bool], own: dict[str, Any], depth: int
) -> dict[str, list[str] | None]:
    """Each group's members by its breadth-first walk: None when it reaches a group not
    read whole or with no stored row, or names more than `GROUP_MEMBERS_MAX`."""
    out: dict[str, list[str] | None] = {}
    for root in edges:
        listed = [g for g in _reached(edges, root, depth) if g in edges]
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
    breadth-first walk reaches within the bound, when a group read again across pages,
    of any size or cut short by their members, loses its members or is read twice, when
    the cuts count a cycle in a directory with none, or when the depth cuts, in passes of
    any size, are not the edges the breadth-first walks cut."""
    rng = random.Random(seed)
    edges, complete, own = _directory(rng)
    depth = rng.randint(1, 4)
    monkeypatch.setattr(app, "GROUP_MEMBERS_MAX", rng.choice([3, 6, 100]))
    monkeypatch.setattr(domain, "WALKS_PER_PASS", rng.choice([1, 2, 1024]))
    monkeypatch.setattr(app, "PAGE", rng.randint(1, 5))
    monkeypatch.setattr(app, "IDENTITY_MEMBERS_MAX", rng.choice([1, 4, 50_000]))
    reads: list[str] = []

    async def direct_members(org: str, groups: Any, read_at: datetime) -> dict[str, Any]:
        reads.extend(groups)
        return {g: own[g] for g in groups if g in own}

    monkeypatch.setattr(app.store, "direct_members", direct_members)
    nesting = Nesting.of(edges, depth)
    walks = app._Walks("acme", datetime(2026, 3, 4, tzinfo=UTC), nesting, complete)
    found: dict[str, list[str] | None] = {}
    while not walks.done:
        found |= await walks.page()
    assert found == _breadth_first(edges, complete, own, depth)
    assert len(reads) == len(set(reads))
    depth_cut, cycle_cut = cut_edges(nesting)
    assert (cycle_cut == 0) == _acyclic(edges)
    assert depth_cut == _depth_cut(edges, depth)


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
