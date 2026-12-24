"""The org identity source's flattening of nested groups and the re-keying of its rows for
the sources that read them (`server.knowledge.domain.org_identity`)."""

from __future__ import annotations

from server.knowledge.domain.group_cap import CAP_GROUP
from server.knowledge.domain.org_identity import (
    ORG_NAMESPACE,
    ORG_SOURCE_ID,
    Flat,
    as_declared,
    evidence_routes,
    flatten,
    flatten_all,
    union_members,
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


def test_flatten_all_flattens_each_root() -> None:
    edges = {"a": ["b"]}
    assert flatten_all(edges, ["a", "b"], 5) == {"a": Flat(("a", "b")), "b": Flat(("b",))}


def test_the_members_are_the_union_of_the_groups_own_members() -> None:
    flat = Flat(("eng", "backend", "absent"))
    members = {"eng": ["ann@example.com"], "backend": ["bob@example.com", "ann@example.com"]}
    assert union_members(flat, members, 10) == ["ann@example.com", "bob@example.com"]


def test_a_group_read_incomplete_or_past_the_bound_admits_nobody() -> None:
    flat = Flat(("eng", "backend"))
    assert union_members(flat, {"eng": ["ann@example.com"], "backend": None}, 10) is None
    members = {"eng": ["ann@example.com"], "backend": ["bob@example.com"]}
    assert union_members(flat, members, 1) is None
    assert union_members(flat, members, 2) == ["ann@example.com", "bob@example.com"]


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
