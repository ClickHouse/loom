"""namespace.rollback plans and writes nothing while its caller's label scope hides rows
the caller may read. A rollback, a dry run as an applied one, answers 503
`label_state_unavailable` before it reads a memory row while a failure a read again may
clear left the scope short (`removals_unverified`, `shadows_unread`, `items_unchecked`:
`LabelStateUnavailable`) and while the scope is past a bound that refuses again until the
org holds less (`summary_unread` past `label_removals_max`, a `capped` shadow,
`items_past_bound`: `LabelSetsPastBound`), for a caller a removal hides rows from and for
one who reads the namespace whole. The refusal is decided from the label state alone, so
in two namespaces whose label state is the same it is the same whatever rows they hold.
Over HTTP it answers `retryable` true, as nothing ran, though the op is not idempotent."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth.namespace_labels import LabelSetsPastBound, LabelStateUnavailable
from server.core import label_scope
from server.core.errors import register_exception_handler
from server.memory.app import namespace_rollback as memory_rollback
from tests.unit._rollback_world import (
    HIDES,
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
from tests.unit.mcp_probe import FLAT_PATH, serve_probe

pytestmark = pytest.mark.usefixtures("no_blacklisted_values")


def _short(**flags: Any) -> label_scope.LabelScope:
    """The scope of a caller who does not hold the removal, read short as `flags` say."""
    return replace(HIDES, **flags)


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


async def _refused(world: World, *, dry_run: bool) -> LabelStateUnavailable:
    """The refusal of a rollback in `world`, a dry run or an applied one, which must come
    before the rollback reads a row, the wait for the publication of what the caller reads
    included, and leave nothing written, audited or leased once the pass would have ended."""
    with pytest.raises(LabelStateUnavailable) as refused:
        await rollback(dry_run=dry_run)
    assert world.reads == []
    await pass_done()
    assert (world.applied, world.audited, world.leased) == ([], [], [])
    return refused.value


def _told(refused: LabelStateUnavailable) -> tuple[Any, ...]:
    detail = refused.to_detail()
    return type(refused), refused.status_code, detail["reason"], detail["retry_after_s"]


async def _both_refused(world: World) -> tuple[Any, ...]:
    """What a dry run and an applied rollback in `world` were refused with, the same."""
    planned, applied = [await _refused(world, dry_run=dry_run) for dry_run in (True, False)]
    assert (_told(planned), str(planned)) == (_told(applied), str(applied))
    return _told(applied), str(applied)


@pytest.mark.parametrize(("scope", "refusal"), _SHORT_SCOPES)
async def test_a_rollback_answers_503_while_its_scope_hides_rows_the_caller_may_read(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, refusal: type
) -> None:
    """A caller whose scope a failed read left short, or which is past a bound, in a
    namespace with a key whose rows carry a removal entry and in one without it. Fails when
    a dry run or an applied rollback reads, writes or audits anything or spawns a pass
    before it answers, answers other than 503 `label_state_unavailable` of `refusal`, or
    answers otherwise in the two namespaces."""
    seen = []
    for hidden in (False, True):
        world = seeded_world(monkeypatch, hidden=False, scope=scope)
        if hidden:
            removal_changed(world)
        seen.append(await _both_refused(world))
    assert seen[0] == seen[1]
    assert seen[0][0] == (refusal, 503, "label_state_unavailable", 5)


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
    past one. Fails when a dry run or an applied rollback is not refused 503
    `label_state_unavailable` of `refusal` before it reads a row, as a refusal of only the
    scopes that leave out rows of the namespace would let it plan the shadow by a scope
    that hides rows the caller may read."""
    assert not scope.leaves_out(NS)
    world = seeded_world(monkeypatch, hidden=False, scope=scope)
    told, _ = await _both_refused(world)
    assert told == (refusal, 503, "label_state_unavailable", 5)


async def test_past_a_bound_a_key_whose_version_then_alone_is_hidden_is_not_planned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key of the namespace whose version as of the instant alone carries a removal entry
    the caller may read through, under a head that carries none: a whole read plans its
    reinstatement. Past `label_removals_max` every row that carries an entry is hidden, so
    a plan would read the key as one with no version then the caller reads, and remove it.
    Fails when a dry run or an applied rollback past the bound is not refused
    `LabelSetsPastBound` before it reads a memory row, or writes, audits or leases
    anything, as the dry run would then count the key under `remove` and the apply
    tombstone a key that a whole read sets back."""
    whole = seeded_world(monkeypatch, hidden=False, scope=READS_MINE)
    removal_changed(whole, now=False)
    out = answer(await rollback(dry_run=True))
    assert {m["memory_key"]: m["action"] for m in out["sample"]}[REMOVED] == "reinstate"
    past = seeded_world(monkeypatch, hidden=False, scope=_PAST_REMOVALS)
    removal_changed(past, now=False)
    told, _ = await _both_refused(past)
    assert told[0] is LabelSetsPastBound


@pytest.mark.parametrize(
    ("scope", "remedy"),
    [
        pytest.param(_short(removals_unverified=True), False, id="read-short"),
        pytest.param(_PAST_REMOVALS, True, id="past-a-bound"),
    ],
)
def test_the_refusal_answers_over_http_as_safe_to_resend(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, remedy: bool
) -> None:
    """The refusal as HTTP answers it for an op that is not idempotent, as
    namespace.rollback is, whose handler's 5xx otherwise answers `retryable` false. Fails
    when the body is not 503 `BACKEND_UNAVAILABLE` with `reason` `label_state_unavailable`,
    `retry_after_s` 5 (and `Retry-After` 5) and `retryable` true, as it is raised before the
    rollback ran, so a client would read it as a write that may have landed; or when the
    message of a refusal past a bound does not name its remedy, or that of a failed read
    names it."""

    async def _rollback(_inp: Any) -> Any:
        await memory_rollback.refuse_short_scope("acme", "team")

    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))
    client = serve_probe(monkeypatch, _rollback)["http"]
    register_exception_handler(client.app)  # type: ignore[arg-type]
    r = client.post(
        FLAT_PATH,
        json={"org": "acme", "namespace": "team"},
        headers={"Authorization": "Bearer alice"},
    )
    detail = r.json()["detail"]
    assert (r.status_code, r.headers["retry-after"], detail["code"], detail["reason"]) == (
        503,
        "5",
        "BACKEND_UNAVAILABLE",
        "label_state_unavailable",
    )
    assert (detail["retry_after_s"], detail["retryable"]) == (5, True)
    assert ("is refused again" in detail["message"]) is remedy
    assert ("LOOM_LABEL_REMOVALS_MAX" in detail["message"]) is remedy
