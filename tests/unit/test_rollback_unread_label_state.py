"""namespace.rollback writes nothing while its caller's label scope hides rows the caller
may read. An applied rollback answers 503 `label_state_unavailable` before it reads a row
while a failure a read again may clear left the scope short (`removals_unverified`,
`shadows_unread`, `items_unchecked`: `LabelStateUnavailable`) and while the scope is past a
bound that refuses again until the org holds less (`summary_unread` past
`label_removals_max`, a `capped` shadow, `items_past_bound`: `LabelSetsPastBound`), for a
caller a removal hides rows from and for one who reads the namespace whole, and answers the
same whatever rows the namespace holds. A dry run still answers its plan."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from server.auth.namespace_labels import LabelSetsPastBound, LabelStateUnavailable
from server.core import label_scope
from tests.unit._rollback_world import (
    ENTRY,
    NS,
    READS_MINE,
    REMOVED,
    SHADOW,
    World,
    answer,
    pass_done,
    removal_changed,
    rollback,
    seeded_world,
)

pytestmark = pytest.mark.usefixtures("no_blacklisted_values")


def _short(**flags: Any) -> label_scope.LabelScope:
    """The scope of a caller who does not hold the removal, read short as `flags` say."""
    return replace(READS_MINE, unheld={NS: (ENTRY,)}, **flags)


# More removals than one read takes (`label_removals_max`): every row that carries one is
# hidden, whatever the caller holds.
_PAST_REMOVALS = replace(READS_MINE, summary_unread=True)
_CAPPED = frozenset({SHADOW})

_SHORT_SCOPES = [
    # Read short by a failure a read again may clear: the removals unread, the gate that
    # holds a lapsed entry unverified, the shadow's label sets unread, a set's items
    # unchecked.
    pytest.param(
        replace(READS_MINE, summary_unread=True, removals_unverified=True),
        LabelStateUnavailable,
        id="removals-unread",
    ),
    pytest.param(_short(removals_unverified=True), LabelStateUnavailable, id="gate-unverified"),
    pytest.param(_short(shadows_unread=True), LabelStateUnavailable, id="shadows-unread"),
    pytest.param(_short(items_unchecked=True), LabelStateUnavailable, id="items-unchecked"),
    # Past a bound: more removals than one read takes, more label sets in the shadow than
    # one read loads, more item rows than one request checks.
    pytest.param(_PAST_REMOVALS, LabelSetsPastBound, id="removals-past-bound"),
    pytest.param(_short(capped=_CAPPED), LabelSetsPastBound, id="capped-shadow"),
    pytest.param(_short(items_past_bound=True), LabelSetsPastBound, id="items-past-bound"),
]


async def _refused(world: World) -> LabelStateUnavailable:
    """The refusal of an applied rollback in `world`, which must come before the rollback
    reads a row, the wait for the publication of what the caller reads included, and leave
    nothing written, audited or leased once the pass would have ended."""
    with pytest.raises(LabelStateUnavailable) as refused:
        await rollback(dry_run=False)
    assert world.reads == []
    await pass_done()
    assert (world.applied, world.audited, world.leased) == ([], [], [])
    return refused.value


def _told(refused: LabelStateUnavailable) -> tuple[Any, ...]:
    detail = refused.to_detail()
    return type(refused), refused.status_code, detail["reason"], detail["retry_after_s"]


@pytest.mark.parametrize(("scope", "refusal"), _SHORT_SCOPES)
async def test_an_applied_rollback_answers_503_while_its_scope_hides_rows_the_caller_may_read(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, refusal: type
) -> None:
    """A caller whose scope a failed read left short, or which is past a bound, in a
    namespace with a key whose rows carry a removal entry and in one without it. Fails when
    an applied rollback reads, writes or audits anything or spawns a pass before it
    answers, answers other than 503 `label_state_unavailable` of `refusal`, or answers
    otherwise in the two namespaces, or when a dry run does not answer, the same in both."""
    seen = []
    for hidden in (False, True):
        world = seeded_world(monkeypatch, hidden=False, scope=scope)
        if hidden:
            removal_changed(world)
        refused = await _refused(world)
        planned = await rollback(dry_run=True)
        seen.append((_told(refused), str(refused), answer(planned)))
    assert seen[0] == seen[1]
    assert seen[0][0] == (refusal, 503, "label_state_unavailable", 5)
    assert not seen[0][2]["applied"]


@pytest.mark.parametrize(
    ("scope", "refusal"),
    [
        pytest.param(
            replace(READS_MINE, shadows_unread=True), LabelStateUnavailable, id="shadows-unread"
        ),
        pytest.param(
            replace(READS_MINE, items_unchecked=True), LabelStateUnavailable, id="items-unchecked"
        ),
        pytest.param(replace(READS_MINE, capped=_CAPPED), LabelSetsPastBound, id="capped-shadow"),
        pytest.param(
            replace(READS_MINE, items_past_bound=True), LabelSetsPastBound, id="items-past-bound"
        ),
    ],
)
async def test_a_caller_who_reads_the_namespace_whole_answers_503_while_its_shadow_is_read_short(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, refusal: type
) -> None:
    """A caller who holds every removal, so reads the namespace whole, whose shadow's label
    sets could not be read or are past a bound, or whose set of items went unchecked or is
    past one. Fails when an applied rollback is not refused 503 `label_state_unavailable`
    of `refusal` before it reads a row, as a refusal of only the scopes that leave out rows
    of the namespace would let it plan the shadow by a scope that hides rows the caller may
    read, or when a dry run does not answer."""
    assert not scope.leaves_out(NS)
    world = seeded_world(monkeypatch, hidden=False, scope=scope)
    assert _told(await _refused(world)) == (refusal, 503, "label_state_unavailable", 5)
    assert not answer(await rollback(dry_run=True))["applied"]


async def test_past_a_bound_a_key_whose_version_then_alone_is_hidden_is_not_tombstoned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key of the namespace whose version as of the instant alone carries a removal entry
    the caller may read through, under a head that carries none. Past `label_removals_max`
    every row that carries an entry is hidden, so the plan reads the key as one with no
    version then the caller reads: the dry run plans its removal, where a whole read plans
    its reinstatement. Fails when the applied rollback past the bound is not refused
    `LabelSetsPastBound` before it reads a row, or writes, audits or leases anything, as
    the call would then tombstone a key that a whole read sets back, or when the dry run
    does not answer."""
    planned = {}
    for scope in (READS_MINE, _PAST_REMOVALS):
        world = seeded_world(monkeypatch, hidden=False, scope=scope)
        removal_changed(world, now=False)
        if scope is _PAST_REMOVALS:
            assert _told(await _refused(world))[0] is LabelSetsPastBound
        out = answer(await rollback(dry_run=True))
        planned[scope is READS_MINE] = {m["memory_key"]: m["action"] for m in out["sample"]}
    assert (planned[True][REMOVED], planned[False][REMOVED]) == ("reinstate", "remove")
