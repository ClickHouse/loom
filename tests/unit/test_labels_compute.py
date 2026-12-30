"""A write's label from what it read and declared (`server.memory.domain.labels.compute`):
every row of `label_cases.py`, and the rules stay pure."""

from __future__ import annotations

import asyncio

import pytest

from server.core import ch
from server.core.label_scope import entry_namespace, entry_parts, removal_parts
from server.memory.domain.labels import Evidence, LabelSet, Refusal, TargetFacts, compute
from tests.unit.label_cases import CASES, Case


@pytest.mark.parametrize("case", [pytest.param(c, id=c.id) for c in CASES])
def test_each_case(case: Case) -> None:
    got = compute(
        case.evidence,
        case.target,
        case.rule,
        case.kind,
        max_namespaces=case.max,
        family=case.family,
    )
    assert got == case.expect


def test_compute_is_pure(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_io(*_: object, **__: object) -> None:
        raise AssertionError("the label rules read nothing")

    monkeypatch.setattr(ch, "get_client", no_io)
    monkeypatch.setattr(asyncio, "get_running_loop", no_io)
    monkeypatch.setattr(asyncio, "new_event_loop", no_io)
    for case in CASES:
        args = (case.evidence, case.target, case.rule, case.kind)
        first = compute(*args, max_namespaces=case.max, family=case.family)
        assert compute(*args, max_namespaces=case.max, family=case.family) == first


def test_a_namespace_an_item_already_removed_adds_nothing() -> None:
    """`labels: [<target>]` reads as `labels: []`: the target is never in its own label."""
    declared = compute(
        Evidence(declared=("c#0",), labels_given=True),
        TargetFacts("c"),
        "bot",
        "registered_bot",
        max_namespaces=16,
        family="sa:x",
    )
    empty = compute(
        Evidence(labels_given=True),
        TargetFacts("c"),
        "bot",
        "registered_bot",
        max_namespaces=16,
        family="sa:x",
    )
    assert declared == empty


def test_a_label_names_its_entries_and_their_set() -> None:
    label = LabelSet(("r2#3", "r1#0", "user:ana@example.com"), (), "bot", "registered_bot")
    assert label.names == ("r1", "r2", "user:ana@example.com")
    assert label.label_set_id != 0
    assert LabelSet((), (), "bot", "registered_bot").label_set_id == 0
    assert entry_namespace("team#12") == "team"
    assert entry_namespace("user:ana@example.com") == "user:ana@example.com"
    assert entry_parts("team#12") == ("team", 12)
    assert entry_parts("user:ana@example.com") == ("user:ana@example.com", 0)
    assert removal_parts("code-a#0:org_readable") == ("code-a", 0, "org_readable")


MIRROR = "acl-" + "ab" * 12


@pytest.mark.parametrize(
    ("recorded", "declared", "expect"),
    [
        pytest.param(True, (), None, id="carried"),
        pytest.param(False, (), "items_unrecorded", id="unrecorded"),
        pytest.param(False, (f"{MIRROR}#0",), "derived_from_mirror", id="declared"),
    ],
)
def test_a_mirror_read_is_carried_by_its_items_once_they_are_recorded(
    recorded: bool, declared: tuple[str, ...], expect: str | None
) -> None:
    """Fails when a write that carries items keeps a mirror its run read out of its label
    before every live replica records item entries, since no item would then carry it:
    it is refused `items_unrecorded`, which waits for the rollout, while a whole mirror its
    `labels` declare is refused `derived_from_mirror` either way."""
    got = compute(
        Evidence(run=(f"{MIRROR}#0", "r1#0"), run_recorded=True, declared=declared),
        TargetFacts("c", mirrors=frozenset({MIRROR})),
        "bot",
        "registered_bot",
        max_namespaces=16,
        family="sa:x",
        item_mirrors=frozenset(),
        items_recorded=recorded,
    )
    if expect is None:
        assert isinstance(got, LabelSet) and got.entries == ("r1#0",)
    else:
        assert isinstance(got, Refusal) and got.reason == expect
        assert got.namespaces == (MIRROR,)


def test_a_computed_label_names_the_entries_its_writer_read() -> None:
    """Fails when a label holds a namespace as read that the writer only declared without
    reading it, or took from a run it cited, or leaves out one its own run read or it
    declared and reads: the write's pin guard holds the writer to have read `read`
    (`conflict_candidates._holds`)."""
    got = compute(
        Evidence(
            run=("r1#0",),
            run_recorded=True,
            cited_run=("r4#0",),
            cited=True,
            declared=("r2#0", "r3#0"),
            labels_given=True,
            unread=("r3#0",),
        ),
        TargetFacts("c"),
        "bot",
        "registered_bot",
        max_namespaces=16,
        family="sa:x",
    )
    assert isinstance(got, LabelSet)
    assert (got.entries, got.read) == (("r1#0", "r2#0", "r3#0", "r4#0"), ("r1#0", "r2#0"))
