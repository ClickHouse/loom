"""The pure rules of a vocabulary entry's code refs: which changes are material and of
what kind, what readers are told, how stale rows group per entry, and the member lines
a reviewer compares."""

from __future__ import annotations

from datetime import datetime

import pytest

from server.code.domain.anchor import Definition
from server.code.domain.symbol_prints import Prints
from server.identity.domain import ontology_refs as d

BASE = Prints(sig="s", doc_blind="db", own="o", body="b", members_sig="m")
T0, T1 = datetime(2026, 1, 1), datetime(2026, 1, 2)


def _now(**changed: str) -> Prints:
    return BASE._replace(doc_blind="db2", **changed)


@pytest.mark.parametrize(
    ("symbol_kind", "def_kind", "now", "material"),
    [
        # a docstring or a comment alone: the doc-blind print is equal
        ("function", "leaf", BASE._replace(body="b2"), False),
        ("class", "container", BASE._replace(body="b2"), False),
        # a line break moved in a head (a C# base list joined onto its class's line):
        # the head print moves, the doc-blind print does not
        ("class", "container", BASE._replace(sig="s2", body="b2"), False),
        # a method body: the head is equal
        ("method", "leaf", _now(), False),
        ("method", "leaf", _now(sig="s2"), True),
        # a container: a member's body alone is quiet; its head, own statements or a
        # member's name or head are not
        ("class", "container", _now(), False),
        ("class", "container", _now(sig="s2"), True),
        ("class", "container", _now(own="o2"), True),
        ("class", "container", _now(members_sig="m2"), True),
        # a data leaf and a Markdown section change with their text
        ("table", "leaf", _now(), True),
        ("model", "leaf", _now(), True),
        ("section", "leaf", _now(), True),
        # a file ref never changes
        ("", "file", _now(sig="s2"), False),
    ],
)
def test_material_change(symbol_kind: str, def_kind: str, now: Prints, material: bool) -> None:
    assert d.material_change(symbol_kind, def_kind, BASE, now) is material


def test_change_kind_names_the_head_then_columns_then_members() -> None:
    assert d.change_kind("class", BASE, _now(sig="s2", members_sig="m2")) == "signature"
    assert d.change_kind("table", BASE, _now()) == "columns"
    assert d.change_kind("view", BASE, _now()) == "columns"
    assert d.change_kind("class", BASE, _now(members_sig="m2")) == "members"
    assert d.change_kind("model", BASE, _now()) == "members"
    assert d.change_kind("section", BASE, _now()) == "members"


def test_settled_state_reads_the_new_prints() -> None:
    assert d.settled_state("method", "leaf", BASE, _now(sig="s2"), at_anchored_place=True) == (
        "changed"
    )
    assert d.settled_state("method", "leaf", BASE, _now(), at_anchored_place=True) == "fresh"
    assert d.settled_state("method", "leaf", BASE, _now(), at_anchored_place=False) == "moved"


@pytest.mark.parametrize(
    ("state", "name", "anchored", "shown"),
    [
        ("fresh", "a::Customer", "a::Customer", "current"),
        # a move under the same bare name only moved file
        ("moved", "b::Customer", "a::Customer", "current"),
        ("moved", "a::Client", "a::Customer", "renamed"),
        ("changed", "a::Customer", "a::Customer", "changed"),
        ("missing", "a::Customer", "a::Customer", "missing"),
        ("unresolved", "", "", "unresolved"),
        ("pending", "", "", "pending"),
        ("anything else", "", "", "unresolved"),
    ],
)
def test_shown_state(state: str, name: str, anchored: str, shown: str) -> None:
    assert d.shown_state(state, qualified_name=name, anchored_name=anchored) == shown


def test_carried_since_keeps_the_time_while_the_state_stays() -> None:
    assert d.carried_since("changed", "changed", T0, T1) == T0
    assert d.carried_since("current", "changed", T0, T1) == T1


def test_worst_and_by_entry_group_stale_rows_per_entry() -> None:
    assert d.worst(["renamed", "changed"]) == "changed"
    assert d.worst(["renamed", "missing", "changed"]) == "missing"
    assert d.worst(["current", "pending"]) == ""
    rows = [
        {"kind": "entity_type", "name": "customer", "shown_state": "renamed", "state_since": T1},
        {"kind": "entity_type", "name": "customer", "shown_state": "changed", "state_since": T0},
        {"kind": "attribute", "name": "plan", "shown_state": "renamed", "state_since": T1},
        {"kind": "attribute", "name": "tier", "shown_state": "current", "state_since": T0},
    ]
    assert d.by_entry(rows) == {
        ("entity_type", "customer"): d.Stale("changed", T0),
        ("attribute", "plan"): d.Stale("renamed", T1),
    }


def test_direct_members_on_a_grammar_lane_are_the_parsed_member_lines() -> None:
    lines = tuple(f"def m{i}(self): ..." for i in range(40))
    cls = Definition("a.py", "a::C", "C", start_line=1, end_line=50, member_lines=lines)
    assert d.direct_members(cls, [cls], [], "python") == list(lines[: d.MEMBERS_MAX])


def test_direct_members_without_a_grammar_are_children_heads_or_own_lines() -> None:
    text = [
        "message Customer {",
        "  // the account id",
        "  string id = 1;",
        "  int64 balance = 2; // cents",
        "}",
    ]
    message = Definition("a.proto", "Customer", "Customer", start_line=1, end_line=5)
    assert d.direct_members(message, [message], text, "proto") == [
        "string id = 1;",
        "int64 balance = 2;",
    ]
    # a block comment over several lines, a commented-out field among them, names nothing
    commented = [*text[:3], "  /* retired:", "  int32 legacy = 3;", "  */", *text[3:]]
    whole = Definition("a.proto", "Customer", "Customer", start_line=1, end_line=8)
    assert d.direct_members(whole, [whole], commented, "proto") == [
        "string id = 1;",
        "int64 balance = 2;",
    ]
    long = "x" * 200
    child = Definition("a.proto", "Customer.id", "id", start_line=3, end_line=3)
    assert d.direct_members(message, [message, child], [*text[:2], long, *text[3:]], "proto") == [
        long[: d.MEMBER_CHARS]
    ]


@pytest.mark.parametrize(
    ("before", "now", "shown"),
    [
        # one line between equal ones: it and a line on each side
        (["a", "b", "c", "d"], ["a", "B", "c", "d"], (["a", "b", "c"], ["a", "B", "c"])),
        # lines added at the end, or to a section that had none
        (["a", "b"], ["a", "b", "c"], (["b"], ["b", "c"])),
        ([], ["a"], ([], ["a"])),
        # a change wider than MEMBERS_MAX: from its start, cut at MEMBERS_MAX
        (
            [f"x{i}" for i in range(50)],
            [f"y{i}" for i in range(50)],
            ([f"x{i}" for i in range(30)], [f"y{i}" for i in range(30)]),
        ),
    ],
)
def test_around_change_holds_the_lines_that_differ(
    before: list[str], now: list[str], shown: tuple[list[str], list[str]]
) -> None:
    assert d.around_change(before, now) == shown


def test_section_lines_fold_each_line_and_cut_none() -> None:
    """A section's lines after its heading, subsections included; a long one in pieces
    of MEMBER_CHARS, not cut at it."""
    long = "word " * 40
    lines = ["# Guide", "", "Intro   text.", "## Part", long, "", "# Next"]
    section = Definition("r.md", "r::Guide", "Guide", start_line=1, end_line=6, kind="section")
    pieces = d.section_lines(section, lines, "doc")
    assert pieces[:2] == ["Intro text.", "## Part"]
    assert pieces[2:] == [long.strip()[: d.MEMBER_CHARS], long.strip()[d.MEMBER_CHARS :]]


def test_stale_phrase() -> None:
    assert d.stale_phrase("missing", "", "Customer", confirmed=False) == (
        "Customer was removed since this was accepted"
    )
    assert d.stale_phrase("changed", "signature", "Customer", confirmed=True) == (
        "Customer's signature changed since this was last confirmed"
    )
    assert d.stale_phrase("changed", "members", "Customer", confirmed=False) == (
        "Customer changed since this was accepted"
    )
    assert d.stale_phrase("renamed", "", "Customer", confirmed=False) == ""
