"""The lapse rule over a grant or setting change (`label_scope.with_change`,
`newly_lapsed`, `lapse_reason`): every row of `label_cases.LAPSE_CASES` holds before its
change and lapses after it, or does not, for the reason it names."""

from __future__ import annotations

from dataclasses import replace

import pytest

from server.core import label_scope
from server.core.label_scope import GrantChange, Primitives, Removal
from tests.unit.label_cases import LAPSE_CASES, LAPSE_WORLD, LapseCase


def _lapsed(entry: Removal, p: Primitives) -> bool:
    facts = label_scope.grant_facts(entry.target, {entry.namespace}, p)
    return entry.entry in label_scope.lapsed([entry], facts)


@pytest.mark.parametrize("case", LAPSE_CASES, ids=lambda c: c.id)
def test_each_change_lapses_what_it_names(case: LapseCase) -> None:
    """Fails when a change lapses an entry it leaves standing, or leaves one it lapses, or
    when the entry did not hold before its change."""
    if case.change is None:
        assert _lapsed(case.entry, case.world) is case.lapses
        return
    after = label_scope.with_change(case.world, case.change)
    assert not _lapsed(case.entry, case.world)
    assert _lapsed(case.entry, after) is case.lapses
    newly = label_scope.newly_lapsed([case.entry], case.world, after)
    assert newly == ({case.entry.target: [case.entry]} if case.lapses else {})


@pytest.mark.parametrize("case", [c for c in LAPSE_CASES if c.lapses], ids=lambda c: c.id)
def test_each_lapse_gives_its_reason(case: LapseCase) -> None:
    after = case.world if case.change is None else label_scope.with_change(case.world, case.change)
    facts = label_scope.grant_facts(case.entry.target, {case.entry.namespace}, after)
    assert label_scope.lapse_reason(case.entry, facts, after) == case.reason


def test_an_entry_holds_again_once_its_grant_is_restored() -> None:
    entry = Removal("t", "n", 0, "everyone")
    revoked = label_scope.with_change(LAPSE_WORLD, GrantChange("revoke", "n", subject="everyone"))
    restored = replace(revoked, everyone_direct=revoked.everyone_direct | {"n"})
    assert _lapsed(entry, revoked)
    assert not _lapsed(entry, restored)


def test_a_change_never_writes_the_facts_it_was_built_from() -> None:
    """Fails when `with_change` mutates the cached primitives or a map they hold."""
    world = replace(LAPSE_WORLD, parent=dict(LAPSE_WORLD.parent))
    parent_before = dict(world.parent)
    labels_before = dict(world.default_label)
    for case in LAPSE_CASES:
        if case.change is not None:
            label_scope.with_change(world, case.change)
    assert dict(world.parent) == parent_before
    assert dict(world.default_label) == labels_before
    assert world == replace(LAPSE_WORLD, parent=parent_before)


def test_newly_lapsed_leaves_out_what_had_lapsed_already() -> None:
    erased = Removal("t", "n", 0, "everyone")
    world = replace(LAPSE_WORLD, incarnations={"n": 1})
    after = label_scope.with_change(world, GrantChange("revoke", "n", subject="everyone"))
    assert label_scope.newly_lapsed([erased], world, after) == {}


def test_newly_lapsed_groups_by_target() -> None:
    entries = [
        Removal("t", "n", 0, "everyone"),
        Removal("u", "n", 0, "everyone", est_rows=7),
        Removal("u", "c", 0, "public"),
    ]
    after = label_scope.with_change(LAPSE_WORLD, GrantChange("revoke", "n", subject="everyone"))
    assert label_scope.newly_lapsed(entries, LAPSE_WORLD, after) == {
        "t": [entries[0]],
        "u": [entries[1]],
    }
