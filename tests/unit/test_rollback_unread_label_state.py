"""namespace.rollback writes nothing while its caller's label state could not be read
whole: an applied rollback whose scope a failure a read again may clear left short
(`removals_unverified`, `shadows_unread`, `items_unchecked`) answers 503
`label_state_unavailable` before it reads a row, for a caller a removal hides rows from and
for one who reads the namespace whole, and answers the same whatever rows the namespace
holds. A scope past a bound no read again clears is not refused, and rolls back by the rows
it admits."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from server.core import label_scope
from tests.unit._rollback_world import (
    NS,
    PREFIX,
    SHADOW,
    World,
    answer,
    audit,
    pass_done,
    rollback,
    seeded_world,
    served,
)

pytestmark = pytest.mark.usefixtures("no_blacklisted_values")

# A removal entry that lapsed: a row that carries it is hidden from a caller who does not
# hold it, though the row is stored in the namespace itself.
_ENTRY = "src#1:everyone"
_HOLDS = label_scope.LabelScope(targets=(NS,), shadows={SHADOW: (1,)})
# The key of the namespace whose rows carry the removal.
_REMOVED = f"{PREFIX}removed"


def _removed(world: World) -> None:
    """A key of the namespace changed after the instant, both of its rows carrying the
    removal."""
    world.changed(NS, _REMOVED)
    for rows in (world.at, world.heads):
        rows[NS, _REMOVED] = rows[NS, _REMOVED].model_copy(update={"reach_removed": [_ENTRY]})


def _by_call(world: World) -> list[tuple[str, list[str]]]:
    """The moves the call wrote, by name: the request counts its writes, not the pass's."""
    return [(ns, keys) for ns, keys, counted in world.applied if counted]


def _short(**flags: Any) -> label_scope.LabelScope:
    """The scope of a caller who does not hold the removal, read short as `flags` say."""
    return label_scope.LabelScope(
        targets=(NS,), shadows={SHADOW: (1,)}, unheld={NS: (_ENTRY,)}, **flags
    )


# Read short by a failure a read again may clear: the removals unread, the gate that holds a
# lapsed entry unverified, the shadow's label sets unread, a set's items unchecked.
_CLEARED_BY_A_READ = [
    pytest.param(
        label_scope.LabelScope(
            targets=(NS,), shadows={SHADOW: (1,)}, summary_unread=True, removals_unverified=True
        ),
        id="removals-unread",
    ),
    pytest.param(_short(removals_unverified=True), id="gate-unverified"),
    pytest.param(_short(shadows_unread=True), id="shadows-unread"),
    pytest.param(_short(items_unchecked=True), id="items-unchecked"),
]
# Past a bound no read again clears: more removals than one read takes
# (`label_removals_max`), which hides every removal entry, and more item rows than one
# request checks (`items_past_bound`), a flag the condition does not read.
_PAST_A_BOUND = [
    pytest.param(
        label_scope.LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, summary_unread=True),
        id="removals-past-bound",
    ),
    pytest.param(_short(items_past_bound=True), id="items-past-bound"),
]


async def _refused(world: World) -> tuple[int, dict[str, Any]]:
    """The status and detail of an applied rollback in `world`, which must be refused
    `LabelStateUnavailable` before it reads a row, and write, audit and lease nothing."""
    from server.auth.namespace_labels import LabelStateUnavailable

    with pytest.raises(LabelStateUnavailable) as refused:
        await rollback(dry_run=False)
    assert world.reads == []
    await pass_done()
    assert (world.applied, world.audited, world.leased) == ([], [], [])
    return refused.value.status_code, refused.value.to_detail()


def _unavailable(status: int, detail: dict[str, Any]) -> bool:
    return (status, detail["reason"], detail["retry_after_s"]) == (
        503,
        "label_state_unavailable",
        5,
    )


@pytest.mark.parametrize("scope", _CLEARED_BY_A_READ)
async def test_an_applied_rollback_answers_503_while_the_label_state_is_read_short(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope
) -> None:
    """A caller whose scope was read short by a failure a read again may clear, in a
    namespace with a key whose rows carry a removal entry and in one without it. Fails
    when an applied rollback reads, writes or audits anything or spawns a pass before it
    answers, answers other than 503 `label_state_unavailable`, or answers otherwise in the
    two namespaces, or when a dry run does not answer, the same in both."""
    seen = []
    for hidden in (False, True):
        world = seeded_world(monkeypatch, hidden=False, scope=scope)
        if hidden:
            _removed(world)
        refusal = await _refused(world)
        planned = await rollback(dry_run=True)
        seen.append((refusal, answer(planned)))
    assert seen[0] == seen[1]
    assert _unavailable(*seen[0][0])


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param(replace(_HOLDS, shadows_unread=True), id="shadows-unread"),
        pytest.param(replace(_HOLDS, items_unchecked=True), id="items-unchecked"),
    ],
)
async def test_a_caller_who_reads_the_namespace_whole_answers_503_while_its_shadow_is_read_short(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope
) -> None:
    """A caller who holds every removal, so reads the namespace whole, whose shadow's label
    sets could not be read or whose set of items went unchecked. Fails when an applied
    rollback is not refused 503 `label_state_unavailable` before it reads a row, as a
    refusal of only the scopes that leave out rows of the namespace would let it plan the
    shadow by a scope that hides rows the caller may read, or when a dry run does not
    answer."""
    assert not scope.leaves_out(NS)
    world = seeded_world(monkeypatch, hidden=False, scope=scope)
    assert _unavailable(*await _refused(world))
    assert not answer(await rollback(dry_run=True))["applied"]


@pytest.mark.parametrize("scope", _PAST_A_BOUND)
async def test_a_scope_past_a_bound_rolls_back_by_the_rows_it_admits(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope
) -> None:
    """A caller whose scope is past a bound no read again clears, in a namespace with a key
    whose rows carry a removal entry it does not hold and in one without it: the org holds
    more removals than one read takes, which hides every removal entry, or
    `items_past_bound`, which changes no condition, so that case pins only that the
    rollback is not refused. Fails when the applied rollback is refused, or when its
    answer, the audit rows the caller is served, the reads the request counts or the keys
    the call writes differ with that key; the pass still writes it after the answer."""
    seen = []
    for hidden in (False, True):
        world = seeded_world(monkeypatch, hidden=False, scope=scope)
        if hidden:
            _removed(world)
        out = await rollback(dry_run=False)
        seen.append(
            (answer(out), audit(await served(world.audited)), world.counted(), _by_call(world))
        )
    assert seen[0] == seen[1]
    assert seen[0][0]["applied"]
    assert (NS, [f"{PREFIX}plain"]) in seen[0][3]
    assert world.heads[NS, _REMOVED].value == f"{_REMOVED} then"
