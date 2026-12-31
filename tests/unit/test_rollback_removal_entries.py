"""namespace.rollback tells its caller nothing of a row of the namespace itself that a
removal entry it does not hold hides from it, as of a row of the derived shadow it does
not read: the plan, the answer, its counts, the `as_of` bounds, the checks, the audit rows
it is served, the statements the request counts and the call's own writes are those of a
namespace without the row, under either memory authority, while the row is still returned
to its version as of the instant by the pass that runs after the answer."""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.memory.store as store
from server.core import label_scope, pg, request_work
from server.core.errors import ChecksRequiredError, ValidationError
from server.core.past_time import record_bound_ns
from server.identity.api.models import NamespaceRollbackInput, NamespaceRollbackOutput
from server.identity.app import namespace_rollback as handler
from server.memory.app import blacklist_guard
from server.memory.app import namespace_rollback as memory_rollback
from server.memory.domain import rollback as svc
from server.memory.store import pg_memory
from server.memory.store.pg_memory import HeadChangedError
from tests.unit._rollback_world import (
    NS,
    PREFIX,
    SHADOW,
    THEIRS,
    ApplyWorld,
    World,
    answer,
    audit,
    memory_row,
    pass_done,
    rollback,
    seeded_world,
    served,
)
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.usefixtures("no_blacklisted_values")

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# The call's check of the rows it reinstates, which the module's fixture turns off.
_ENFORCE_ROWS = blacklist_guard.enforce_rows
# A removal entry that lapsed: a row that carries it is hidden from a caller who does not
# hold it, though the row is stored in the namespace itself.
_ENTRY = "src#1:everyone"
_HIDES = label_scope.LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, unheld={NS: (_ENTRY,)})
_HOLDS = label_scope.LabelScope(targets=(NS,), shadows={SHADOW: (1,)})
# The key of the namespace whose rows carry the removal.
_REMOVED = f"{PREFIX}removed"

_AUTHORITIES = pytest.mark.parametrize("authority", ["clickhouse", "postgres"])


def _carries(row: Any) -> Any:
    return row.model_copy(update={"reach_removed": [_ENTRY]})


def _removed(world: World, key: str = _REMOVED, *, born: bool = False) -> None:
    """A key of the namespace changed after the instant, each of its rows carrying the
    removal: over a version then, or, `born`, with none."""
    world.changed(NS, key, born=born)
    if not born:
        world.at[NS, key] = _carries(world.at[NS, key])
    world.heads[NS, key] = _carries(world.heads[NS, key])


def _under(monkeypatch: pytest.MonkeyPatch, world: World, authority: str) -> None:
    """Run the rollback under `authority`. Under Postgres the reinstated versions are read
    as the authority holds them (`pg_memory.revisions_at`), and each key of `world` takes a
    memory id of its own, as each key holds one."""
    if authority != "postgres":
        return
    for rows in (world.at, world.heads):
        for (ns, key), row in rows.items():
            rows[ns, key] = row.model_copy(
                update={"memory_id": uuid.uuid5(uuid.NAMESPACE_URL, key)}
            )

    async def held(org: str, namespace: str, rows: list[Any]) -> dict[tuple[str, int], Any]:
        return {(str(r.memory_id), r.version): r for r in rows}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "revisions_at", held)


def _by_call(world: World) -> list[tuple[str, list[str]]]:
    """The moves the call wrote, by name: the request counts its writes, not the pass's."""
    return [(ns, keys) for ns, keys, counted in world.applied if counted]


_CALLS = [
    pytest.param({}, id="every-key"),
    pytest.param({"memory_keys": [_REMOVED]}, id="the-hidden-key-named"),
    pytest.param({"max_keys": 2}, id="bound-of-two"),
]


@_AUTHORITIES
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("over", _CALLS)
@pytest.mark.parametrize("born", [False, True], ids=["changed", "born"])
async def test_a_row_of_the_namespace_a_removal_hides_changes_nothing_the_call_reports(
    monkeypatch: pytest.MonkeyPatch, authority: str, dry_run: bool, over: dict[str, Any], born: bool
) -> None:
    """A key of the namespace whose rows carry a removal entry the caller does not hold,
    changed or born after the instant. Fails when the answer of a dry run or of an applied
    rollback (its counts, sample, `truncated` and `held_total`), the audit rows the caller
    is served, the statements the request counts or the keys the call writes differ with
    that key: its key counted, named, filling the bound or written by the call tells the
    caller that a row it may not read exists and changed."""
    seen = []
    for hidden in (False, True):
        world = seeded_world(monkeypatch, hidden=False, scope=_HIDES)
        if hidden:
            _removed(world, born=born)
        _under(monkeypatch, world, authority)
        out = await rollback(dry_run=dry_run, **over)
        seen.append(
            (answer(out), audit(await served(world.audited)), world.counted(), _by_call(world))
        )
    assert seen[0] == seen[1]
    assert _REMOVED not in str(seen[1][0])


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
# Past a bound no read again clears, each with what its refusal names and the authority it
# runs under: more removals than one read takes (`label_removals_max`), which hides every
# removal entry; more sets that carry items, or item rows, than one request checks
# (`items_past_bound`), a flag the condition does not read; and a shadow whose sets one read
# loaded in part (`capped`), on ClickHouse, whose term reads no set that carries items past
# the cut, and under the Postgres authority, whose term binds only the sets read (no
# `admit`).
_PAST_A_BOUND = [
    pytest.param(
        label_scope.LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, summary_unread=True),
        "LOOM_LABEL_REMOVALS_MAX",
        "clickhouse",
        id="removals-past-bound",
    ),
    pytest.param(_short(items_past_bound=True), "carry items", "clickhouse", id="items-past-bound"),
    pytest.param(
        replace(_HIDES, capped=frozenset({SHADOW}), admit=label_scope.AdmitContext()),
        "read in part",
        "clickhouse",
        id="sets-capped-on-clickhouse",
    ),
    pytest.param(
        replace(_HIDES, capped=frozenset({SHADOW})),
        "read in part",
        "postgres",
        id="sets-capped-under-postgres",
    ),
]


async def _refused(world: World) -> tuple[int, dict[str, Any]]:
    """The status and detail of an applied rollback in `world`, which must be refused
    `LabelStateUnavailable` before it reads a row, and write, audit and lease nothing."""
    from server.auth.namespace_labels import LabelSetsPastBound, LabelStateUnavailable

    with pytest.raises(LabelStateUnavailable) as refused:
        await rollback(dry_run=False)
    # Refused as a read again may clear it, not as past a bound.
    assert not isinstance(refused.value, LabelSetsPastBound)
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


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(("scope", "bound", "authority"), _PAST_A_BOUND)
async def test_a_scope_past_a_bound_refuses_the_rollback_before_it_reads_a_row(
    monkeypatch: pytest.MonkeyPatch,
    scope: label_scope.LabelScope,
    bound: str,
    authority: str,
    dry_run: bool,
) -> None:
    """A caller whose scope is past a bound no read again clears, in a namespace with a key
    whose rows carry a removal entry it does not hold and in one without it. Such a scope
    hides rows the caller may read, so a key whose head it hides would be the pass's, set
    back to a version the caller may not read, and once its reads are whole again its
    history would show that head end with no delete. Fails when a dry run or an applied
    rollback is not refused `LabelSetsPastBound` naming the bound, when it waits for the
    publication, reads a row, writes, audits, takes a mark or a lease or spawns a pass, when
    the hidden key is written, or when the refusal differs with that key."""
    from server.auth.namespace_labels import LabelSetsPastBound

    seen = []
    for hidden in (False, True):
        world = seeded_world(monkeypatch, hidden=False, scope=scope)
        if hidden:
            _removed(world)
        _under(monkeypatch, world, authority)
        waited = AsyncMock()
        monkeypatch.setattr(memory_rollback, "wait_published", waited)
        with pytest.raises(LabelSetsPastBound) as refused:
            await rollback(dry_run=dry_run)
        # A pass spawned before the refusal would have run by now.
        await pass_done()
        assert (world.reads, waited.await_count) == ([], 0)
        assert (world.applied, world.audited, world.leased, world.marks) == ([], [], [], {})
        if hidden:
            assert world.heads[NS, _REMOVED].value == f"{_REMOVED} now"
        seen.append((refused.value.status_code, refused.value.to_detail()))
    assert seen[0] == seen[1]
    status, detail = seen[0]
    assert (status, detail["reason"]) == (503, "label_state_unavailable")
    assert bound in detail["message"] and "nothing was rolled back" in detail["message"]


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_a_shadow_the_loader_capped_with_no_set_loaded_refuses_the_rollback(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The scope the loader builds (`namespace_labels._with_shadows`) over a shadow that a
    read of several shadows, as the kept count's is, capped at its first set. No process
    keeps such a copy and a rollback reads its one shadow alone, so this pins the refusal
    as a second line of defence. Fails when that scope drops `capped`, so a dry run or an
    applied rollback runs past the bound and its pass writes the keys whose head the scope
    hides."""
    from server.auth import authz, namespace_labels
    from server.auth.namespace_labels import (
        LabelSetsPastBound,
        NamespaceLabelFacts,
        ShadowSets,
        _OrgState,
    )

    world = seeded_world(monkeypatch, hidden=False, scope=_HOLDS)
    _removed(world)
    _under(monkeypatch, world, authority)

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {s: ShadowSets(capped=True) for s in shadows}

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        return True

    async def state(org: str) -> _OrgState:
        return _OrgState(settings={}, labelled=frozenset())

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    async def loaded(org: str, targets: Any) -> label_scope.LabelScope:
        held = label_scope.LabelScope(targets=tuple(sorted(targets)))
        return await namespace_labels._with_shadows(org, held)

    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_labels, "_state", state)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(label_scope, "scope", loaded)
    for dry_run in (True, False):
        with pytest.raises(LabelSetsPastBound):
            await rollback(dry_run=dry_run)
        await pass_done()
    assert (world.reads, world.applied, world.audited, world.leased) == ([], [], [], [])
    assert world.heads[NS, _REMOVED].value == f"{_REMOVED} now"


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param(_short(items_past_bound=True, removals_unverified=True), id="items-gate"),
        pytest.param(
            label_scope.LabelScope(
                targets=(NS,), shadows={SHADOW: (1,)}, summary_unread=True, shadows_unread=True
            ),
            id="removals-shadows-unread",
        ),
        pytest.param(
            replace(_HIDES, capped=frozenset({SHADOW}), items_unchecked=True),
            id="capped-items-unchecked",
        ),
    ],
)
async def test_a_failure_a_read_again_may_clear_refuses_an_apply_before_a_bound_does(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope
) -> None:
    """A scope read short by a failure a read again may clear and past a bound at once.
    Fails when the applied rollback is refused for the bound, which a resend meets again,
    and not with the 503 of the short read, or when the dry run, which a short read alone
    does not refuse, is not refused for the bound; or when either reads or writes a row."""
    from server.auth.namespace_labels import LabelSetsPastBound

    world = seeded_world(monkeypatch, hidden=False, scope=scope)
    _removed(world)
    assert _unavailable(*await _refused(world))
    with pytest.raises(LabelSetsPastBound):
        await rollback(dry_run=True)
    await pass_done()
    assert (world.reads, world.applied, world.audited) == ([], [], [])


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("caller_kind", ["other", "dashboard"])
@pytest.mark.parametrize("automatic", [False, True])
def test_a_rollback_reads_every_per_item_row_for_no_audience(
    transport: Any, caller_kind: Any, automatic: bool
) -> None:
    """The rollback's scope leaves out no row the caller may read for a per-item mode, a
    collection limit or an audience, so a key whose head only those would hide never
    reaches the pass. Fails when `namespace.rollback` takes an `include_per_item`, gets a
    census class, is read under another mode than `admitted` with no clamp, or answers
    content, for which the gate resolves an audience (`gates.audience`)."""
    from server.core import per_item_scope
    from server.operations.content import returns_content
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["namespace.rollback"]
    assert per_item_scope.FIELD not in NamespaceRollbackInput.model_fields
    assert op.census_class is None
    assert not returns_content(op)
    facts = per_item_scope.RequestFacts(
        op=op.name, transport=transport, caller_kind=caller_kind, automatic=automatic
    )
    read = per_item_scope.resolve(op.census_class, None, facts)
    assert (read.items, read.rows, read.clamp) == (
        per_item_scope.Items.ADMITTED,
        per_item_scope.Rows.ADMITTED,
        frozenset(),
    )


@_AUTHORITIES
@pytest.mark.parametrize("over", _CALLS)
async def test_a_held_row_a_removal_hides_holds_nothing_it_is_told(
    monkeypatch: pytest.MonkeyPatch, authority: str, over: dict[str, Any]
) -> None:
    """A required suite holds every text. Fails when `held`, `held_total`, the 409 of an
    apply or its message count the row of the namespace a removal hides from the caller,
    when the reads the request counts differ with it, or when anything is written."""
    seen = []
    for hidden in (False, True):
        world = seeded_world(monkeypatch, hidden=False, scope=_HIDES)
        if hidden:
            _removed(world)
        _under(monkeypatch, world, authority)
        world.required = True
        out = await rollback(dry_run=True, **over)
        refused: Any = None
        try:
            await rollback(dry_run=False, **over)
        except ChecksRequiredError as e:
            refused = (e.message, e.extra)
        seen.append((answer(out), refused, world.counted(), world.applied))
    assert seen[0] == seen[1]
    assert _REMOVED not in str(seen[1][:2])
    assert seen[1][3] == []


@_AUTHORITIES
async def test_a_row_a_removal_hides_that_a_pattern_refuses_is_left_and_tells_nothing(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A blacklist pattern matches the text the hidden row's version as of the instant
    holds. Fails when the row refuses the apply (422 `BLACKLISTED`), when the answer, the
    audit rows the caller is served, the reads the request counts or the call's writes
    differ with it, when it is written, or when the pattern counts a hit, which whoever
    reads the blacklist reads."""
    seen = []
    for hidden in (False, True):
        world = seeded_world(monkeypatch, hidden=False, scope=_HIDES)
        if hidden:
            _removed(world)
        _under(monkeypatch, world, authority)
        text = f"{_REMOVED} then"
        hit = blacklist_guard.BlacklistPattern("p-1", "o", NS, text, "substring", "org", "no")
        matched = AsyncMock(
            side_effect=lambda hit=hit, text=text, **kw: hit if text in kw["value"] else None
        )
        note_hit = AsyncMock()
        monkeypatch.setattr(blacklist_guard, "enforce_rows", _ENFORCE_ROWS)
        monkeypatch.setattr(blacklist_guard, "find_match", matched)
        monkeypatch.setattr(blacklist_guard, "note_hit", note_hit)
        out = await rollback(dry_run=False)
        seen.append(
            (answer(out), audit(await served(world.audited)), world.counted(), _by_call(world))
        )
        assert not note_hit.await_count
        assert all(_REMOVED not in keys for _, keys, _ in world.applied)
        if hidden:
            # The pass read the row's version then and left the key as it was.
            assert matched.await_count
            assert world.heads[NS, _REMOVED].value == f"{_REMOVED} now"
    assert seen[0] == seen[1]


async def test_a_caller_who_holds_the_removal_has_the_row_counted_named_and_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row is left out of the answer, or out of the call's own writes, for
    a caller who holds the removal: its scope reads the namespace whole."""
    world = seeded_world(monkeypatch, hidden=False, scope=_HOLDS)
    _removed(world)
    out = await rollback(dry_run=True)
    assert (out.reinstate, out.remove) == (3, 1)
    assert _REMOVED in [m["memory_key"] for m in out.sample]
    await rollback(dry_run=False)
    assert world.applied[0] == (NS, [f"{PREFIX}plain", _REMOVED], True)


async def test_the_row_a_removal_hides_is_rolled_back_after_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An applied rollback returns the row to its version as of the instant, by the
    namespace's own history, once it answered, as work the request does not count, and
    audits it on a row the caller is not served. Fails when it is written with the
    caller's keys, left, or written by a dry run."""
    world = seeded_world(monkeypatch, hidden=False, scope=_HIDES)
    _removed(world)
    await rollback(dry_run=True)
    assert world.applied == []
    out = await rollback(dry_run=False)
    assert world.applied == [
        (NS, [f"{PREFIX}plain"], True),
        (SHADOW, [f"{PREFIX}mine", f"{PREFIX}new"], True),
        (NS, [_REMOVED], False),
    ]
    assert world.heads[NS, _REMOVED].value == f"{_REMOVED} then"
    assert (out.reinstate, out.remove) == (2, 1)
    caller, apart = world.audited
    assert (apart["reinstate"], apart["apart"]) == (1, True)
    assert [a["reinstate"] for a in await served(world.audited)] == [caller["reinstate"]]


async def test_a_key_of_the_namespace_the_caller_reads_one_row_of_counts_as_it_sees_it_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key whose version then carries the removal and whose head does not goes out of
    the caller's reads; one whose head carries it and whose version then does not comes
    into them. Fails when the first is not removed by the call as a key created since,
    under its head, or when the second is not counted under `reinstate` with no version it
    replaces and written by the pass."""
    world = World(monkeypatch, _HIDES)
    away, back = f"{PREFIX}away", f"{PREFIX}back"
    world.changed(NS, away)
    world.at[NS, away] = _carries(world.at[NS, away])
    world.changed(NS, back)
    world.heads[NS, back] = _carries(world.heads[NS, back])
    planned = await rollback(dry_run=True)
    assert (planned.reinstate, planned.remove) == (1, 1)
    assert {m["memory_key"]: (m["action"], m["version_from"]) for m in planned.sample} == {
        away: ("remove", 300),
        back: ("reinstate", 0),
    }
    applied = await rollback(dry_run=False)
    assert answer(applied) == answer(planned) | {"dry_run": False, "applied": True}
    assert world.applied == [(NS, [away], True), (NS, [back], False)]
    head = world.heads[NS, away]
    assert (head.value, head.reach_removed, bool(head.tombstoned_at)) == (f"{away} now", [], True)
    assert world.heads[NS, back].value == f"{back} then"


async def test_the_earliest_version_of_the_namespace_is_read_from_the_rows_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace's only version before the instant carries the removal. Fails when
    the refusal of an instant before the history, or of a namespace with none, is not the
    same as for a namespace without that row."""
    seen = []
    for hidden in (False, True):
        world = World(monkeypatch, _HIDES)
        if hidden:
            _removed(world)
        with pytest.raises(ValidationError) as refused:
            await rollback(dry_run=True)
        seen.append((str(refused.value), world.counted()))
    assert seen[0] == seen[1]
    assert "has no version history to roll back to" in seen[0][0]

    seen.clear()
    as_of = datetime.now(UTC) - timedelta(days=1)
    for hidden in (False, True):
        world = World(monkeypatch, _HIDES)
        later = record_bound_ns(as_of) + 1_000
        key = f"{PREFIX}plain"
        world.at[NS, key] = memory_row(NS, key, later, "x")
        world.heads[NS, key] = memory_row(NS, key, later + 1, "y")
        if hidden:
            _removed(world)
        with pytest.raises(ValidationError) as refused:
            await handler.handle_namespace_rollback(
                NamespaceRollbackInput(org="o", namespace=NS, as_of=as_of)
            )
        seen.append((str(refused.value), world.counted()))
    assert seen[0] == seen[1]
    assert "predates this namespace's version history" in seen[0][0]


# The heads written since the plan: one carrying the removal, and one the caller reads.
_SINCE = pytest.mark.parametrize("since", [True, False], ids=["carries-it", "plain"])


@_SINCE
async def test_the_calls_writes_of_the_namespace_leave_a_head_written_since_the_plan(
    monkeypatch: pytest.MonkeyPatch, since: bool
) -> None:
    """The call's apply of the namespace for a caller a removal hides rows from: a key to
    reinstate and a key to remove, each with a head written since the plan, carrying the
    removal or not, and each with the head the plan read. Fails when a key written since
    is written over, when the labels the request notes for the call's audit row
    (`request_work.row_labels`) take that head's removal, when the answer does not count
    those keys as gone already, or when any of it depends on whether that head carries the
    removal."""
    world = ApplyWorld(monkeypatch)
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=_HIDES))
    plan = svc.RollbackPlan()
    for key, action, head in (
        ("back/moved", "reinstate", 301),
        ("back/kept", "reinstate", 300),
        ("gone/moved", "remove", 301),
        ("gone/kept", "remove", 300),
    ):
        then = 200 if action == "reinstate" else 0
        if then:
            world.versions[key, then] = memory_row(NS, key, then, f"{key} then")
        written = memory_row(NS, key, head, f"{key} now")
        world.heads[key] = _carries(written) if head == 301 and since else written
        target = plan.reinstate if then else plan.remove
        target.append(svc.RollbackAction("a", "-", "-", key, action, 300, then))
    try:
        request_work.begin()
        applied = memory_rollback.Applied(labels=[])
        await memory_rollback.apply_rollback(
            "o",
            NS,
            plan,
            applied_at=datetime(2026, 2, 1),
            ch=world.ch,
            applied=applied,
            checked=memory_rollback.Checked({}, 0),
        )
        noted = request_work.row_labels() or {}
    finally:
        request_work._current.set(None)
    assert sorted(
        (r["memory_key"], json.loads(r["value"]), r["tombstoned_at"] is not None)
        for r in world.inserted
    ) == [("back/kept", "back/kept then", False), ("gone/kept", "gone/kept now", True)]
    assert (applied.reinstated, applied.removed, applied.reinstate_moved) == (1, 1, 1)
    assert not noted
    assert applied.labels == []
    out = NamespaceRollbackOutput(
        dry_run=False, as_of=datetime(2026, 1, 3), version_at=0, reinstate=2, remove=2
    )
    handler._count_applied(out, applied, seen_reinstate=0, applied_at=datetime(2026, 2, 1))
    assert (out.reinstate, out.remove, out.skipped_already_gone, out.skipped_no_head) == (
        1,
        1,
        2,
        0,
    )


@_SINCE
@pytest.mark.parametrize("apart", [False, True], ids=["call", "pass"])
@pytest.mark.parametrize("action", ["reinstate", "remove"])
@pytest.mark.parametrize("refused", ["by-the-commit", "by-a-suite"])
async def test_a_namespace_head_written_between_the_applys_read_and_its_write_is_left(
    monkeypatch: pytest.MonkeyPatch, since: bool, apart: bool, action: str, refused: str
) -> None:
    """The apply, of the call or of the pass, of two keys of the namespace to reinstate or
    to remove for a caller a removal hides rows from: the first key's head is written,
    carrying the removal or not, after the batch read it, and the commit refuses the batch
    over that head (`HeadChangedError`), or a required suite refuses it at admission while
    that head is moved. Fails when that head is written over, when the refusal reaches the
    caller or ends the apply rather than the batch reading its heads again, which leaves
    that key, or when the key is not counted as written since: as for the shadow, nothing
    the call writes or counts may depend on what that head carries."""
    world = ApplyWorld(monkeypatch)
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=_HIDES))
    then = 200 if action == "reinstate" else 0
    plan = svc.RollbackPlan()
    moves = plan.reinstate if then else plan.remove
    for key in ("raced", "later"):
        if then:
            world.versions[key, then] = memory_row(NS, key, then, f"{key} then")
        world.heads[key] = memory_row(NS, key, 300, f"{key} now")
        moves.append(svc.RollbackAction("a", "-", "-", key, action, 300, then))
    since_head = memory_row(NS, "raced", 301, "raced since")
    since_head = _carries(since_head) if since else since_head
    commits: list[list[str]] = []
    refusals: list[type[Exception]] = []
    if refused == "by-the-commit":
        read = store.memory_rows_by_identity_keys
        insert = store.insert_versions_over_heads

        async def _raced(keys: list, **k: object) -> dict:
            # The batch's read, then a write of the key before the write's fenced check.
            found = await read(keys, **k)
            world.heads["raced"] = since_head
            return found

        async def _checked(*a: Any, **k: Any) -> int:
            try:
                return await insert(*a, **k)
            except Exception as e:
                refusals.append(type(e))
                raise

        monkeypatch.setattr(store, "memory_rows_by_identity_keys", _raced)
        monkeypatch.setattr(store, "insert_versions_over_heads", _checked)
    else:

        async def _commit(rows: list, read: list, *, landed: Any, on_commit: Any, **_k: Any) -> int:
            commits.append([r["memory_key"] for r in rows])
            if len(commits) == 1:
                world.heads["raced"] = since_head
                raise ChecksRequiredError([])
            world.inserted.extend(rows)
            on_commit()
            await landed()
            return len(rows)

        monkeypatch.setattr(store, "insert_versions_over_heads", _commit)
    applied = memory_rollback.Applied(labels=[])
    await memory_rollback.apply_rollback(
        "o",
        NS,
        plan,
        applied_at=datetime(2026, 2, 1),
        ch=world.ch,
        applied=applied,
        checked=memory_rollback.Checked({}, 0),
        apart=apart,
    )
    assert [r["memory_key"] for r in world.inserted] == ["later"]
    assert world.heads["raced"] == since_head
    if refused == "by-a-suite":
        assert commits == [["raced", "later"], ["later"]]
    else:
        assert refusals == [HeadChangedError]
    if then:
        assert (applied.reinstated, applied.reinstate_moved) == (1, 1)
    else:
        assert (applied.removed, applied.reinstate_moved) == (1, 0)
    assert applied.labels == []


@pytest.mark.parametrize("action", ["reinstate", "remove"])
@pytest.mark.parametrize("refusal", ["head", "policy", "head-once-landed"])
async def test_a_namespace_batch_is_read_again_only_for_a_head_moved_before_it_landed(
    monkeypatch: pytest.MonkeyPatch, refusal: str, action: str
) -> None:
    """The call's apply of two keys of the namespace to reinstate or to remove, for a
    caller a removal hides rows from, whose commit is refused at every read: for a head
    moved since the read (`HeadChangedError`), for a write policy changed since its check,
    or for a moved head once the batch is in. Fails when a moved head is read again other
    than LOOM_PG_ADMISSION_ROUNDS times past the first, when a changed policy, which no read
    clears, or a batch in already is committed a second time, or when the refusal does not
    reach the caller as 503 `ADMISSION_CONTENDED`."""
    from server.settings import settings

    world = ApplyWorld(monkeypatch)
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=_HIDES))
    then = 200 if action == "reinstate" else 0
    plan = svc.RollbackPlan()
    moves = plan.reinstate if then else plan.remove
    for key in ("raced", "later"):
        if then:
            world.versions[key, then] = memory_row(NS, key, then, f"{key} then")
        world.heads[key] = memory_row(NS, key, 300, f"{key} now")
        moves.append(svc.RollbackAction("a", "-", "-", key, action, 300, then))
    commits: list[list[str]] = []

    async def _commit(rows: list, read: list, *, on_commit: Any, **_k: Any) -> int:
        commits.append([r["memory_key"] for r in rows])
        if refusal == "policy":
            raise pg_memory.AdmissionContendedError("the write policy changed while it was checked")
        if refusal == "head-once-landed":
            on_commit()
        raise HeadChangedError("the memory changed while it was read")

    monkeypatch.setattr(store, "insert_versions_over_heads", _commit)
    with pytest.raises(pg_memory.AdmissionContendedError) as refused:
        await memory_rollback.apply_rollback(
            "o",
            NS,
            plan,
            applied_at=datetime(2026, 2, 1),
            ch=world.ch,
            applied=memory_rollback.Applied(labels=[]),
            checked=memory_rollback.Checked({}, 0),
        )
    runs = 1 + settings.pg_admission_rounds if refusal == "head" else 1
    assert commits == [["raced", "later"]] * runs
    assert world.inserted == []
    assert (refused.value.status_code, refused.value.to_detail()["code"]) == (
        503,
        "ADMISSION_CONTENDED",
    )


async def test_a_pass_stopped_in_the_namespaces_pages_does_not_go_on_to_the_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pass of a whole rollback for a caller a removal hides rows from, one key a page:
    two keys of the namespace whose head carries the removal, and a key of the shadow kept
    for another person. A later pass takes the mark once the namespace's first page is
    written. Fails when the pass writes past that page, the namespace's second key or the
    shadow's key, or reads the mark again for a page of the shadow."""
    world = World(monkeypatch, _HIDES)
    for key in (f"{PREFIX}a", f"{PREFIX}b"):
        world.changed(NS, key)
        world.heads[NS, key] = _carries(world.heads[NS, key])
    world.changed(SHADOW, f"{PREFIX}c", THEIRS)
    monkeypatch.setattr(memory_rollback, "_PAGE", 1)
    asked = 0

    async def _later(org: str, namespace: str, bound: int) -> bool:
        nonlocal asked
        asked += 1
        return asked > 1

    monkeypatch.setattr(memory_rollback, "_overtaken", _later)
    await rollback(dry_run=False)
    assert world.applied == [(NS, [f"{PREFIX}a"], False)]
    assert asked == 2
    assert [world.heads[NS, f"{PREFIX}{k}"].value for k in "ab"] == [
        f"{PREFIX}a then",
        f"{PREFIX}b now",
    ]
    assert world.heads[SHADOW, f"{PREFIX}c"].value == f"{PREFIX}c now"


@_SINCE
async def test_an_answer_names_no_key_of_the_namespace_whose_head_was_written_since_the_plan(
    monkeypatch: pytest.MonkeyPatch, since: bool
) -> None:
    """The keys of the namespace an answer may name (`sample`, `held`) for a caller a
    removal hides rows from, among moves whose head and version then it reads: a key to
    reinstate and a key to remove, each with a head written since the plan, carrying the
    removal or not, and each with the head the plan read. Fails when a key written since is
    named, so whether it is depends on that head's removal, or when the checks before the
    first write judge it."""
    world = World(monkeypatch, _HIDES)
    world.required = True
    checked_rows: list[str] = []

    async def _enforce(rows: Any, **_k: object) -> dict:
        checked_rows.extend(r["memory_key"] for r in rows)
        return {}

    async def _not_forgotten(ch: object, items: list, rows: list) -> tuple[list, list]:
        return list(items), []

    monkeypatch.setattr(blacklist_guard, "enforce_rows", _enforce)
    monkeypatch.setattr(memory_rollback.refusals, "without_forgotten", _not_forgotten)
    plan = svc.RollbackPlan()
    for key, action, head in (
        (f"{PREFIX}back/moved", "reinstate", 301),
        (f"{PREFIX}back/kept", "reinstate", 300),
        (f"{PREFIX}gone/moved", "remove", 301),
        (f"{PREFIX}gone/kept", "remove", 300),
    ):
        then = 200 if action == "reinstate" else 0
        if then:
            world.at[NS, key] = memory_row(NS, key, then, f"{key} then")
        written = memory_row(NS, key, head, f"{key} now")
        world.heads[NS, key] = _carries(written) if head == 301 and since else written
        target = plan.reinstate if then else plan.remove
        target.append(svc.RollbackAction("a", "-", "-", key, action, 300, then))
    moves = plan.reinstate + plan.remove
    named = await handler._named(
        "o",
        [(NS, plan), (SHADOW, svc.RollbackPlan())],
        [memory_rollback.identity("o", NS, a) for a in moves],
        object(),
    )
    assert sorted(k[-1] for k in named) == [f"{PREFIX}back/kept", f"{PREFIX}gone/kept"]
    held = await memory_rollback.held_by_suite("o", NS, plan, ch=object())
    assert [h.memory_key for h in held] == [f"{PREFIX}back/kept"]
    await memory_rollback.refuse_before_writes(
        "o", [(NS, plan), (SHADOW, svc.RollbackPlan())], applied_at=datetime(2026, 2, 1), ch=None
    )
    assert checked_rows == [f"{PREFIX}back/kept"]


def _removal_rows(table: str, rows: list[tuple[Any, ...]]) -> str:
    """An insert of `rows`, (key, version, removals[, deleted]), into `table`, all of the
    namespace and unlabelled, each with other text than every other version of its key."""
    values = []
    for key, version, removed, *deleted in rows:
        gone = "'2026-01-02 00:00:00'" if deleted and deleted[0] else "NULL"
        values.append(
            f"('o', '{NS}', 'a', '-', '-', '{key}', '{uuid.uuid5(uuid.NAMESPACE_URL, key)}',"
            f" {version}, {list(removed)!r}, 'v{version}', '2026-01-01 00:00:00',"
            f" '2026-01-01 00:00:00', {gone})"
        )
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, version, reach_removed, content_sha256, created_at, last_reinforced_at,"
        f" tombstoned_at) VALUES {', '.join(values)}"
    )


@needs_clickhouse
async def test_the_change_read_of_the_namespace_leaves_out_the_rows_a_removal_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the tables, for a caller a removal entry hides rows of the namespace from: a key
    every row of which it reads, one every row of which carries the removal, one that
    comes into its reads and one that goes out of them. Fails when the caller's read takes
    the hidden key, or reads either side of a key otherwise than the removal says, or when
    the pass's read does not take the keys whose head it does not read."""
    history = [
        ("a/plain", 100, []),
        ("b/hidden", 100, [_ENTRY]),
        ("c/back", 100, []),
        ("d/away", 100, [_ENTRY]),
    ]
    heads = [
        ("a/plain", 300, []),
        ("b/hidden", 300, [_ENTRY]),
        ("c/back", 300, [_ENTRY]),
        ("d/away", 300, []),
        ("e/born_hidden", 300, [_ENTRY]),
    ]
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        _removal_rows("memory_versions", history + heads),
        _removal_rows("memory", heads),
    )
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=_HIDES))
    assert await memory_rollback.leaves_out("o", NS)
    terms = await memory_rollback.label_terms("o", NS)

    async def read(t: Any, **kw: Any) -> list[tuple[Any, ...]]:
        rows = await store.rollback_change_rows("o", NS, 200, terms=t, ch=ch, **kw)
        return [(r["memory_key"], r["seen_now"], r["seen_at"]) for r in rows]

    assert await read(terms) == [("a/plain", 1, 1), ("d/away", 1, 0), ("c/back", 0, 1)]
    assert await read(terms.others(), page=svc.Page()) == [
        ("b/hidden", 0, 0),
        ("c/back", 0, 1),
        ("e/born_hidden", 0, 0),
    ]
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=_HOLDS))
    assert not await memory_rollback.leaves_out("o", NS)


@needs_clickhouse
async def test_the_earliest_version_of_the_namespace_judges_each_version_by_its_removals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the tables: the namespace's oldest version carries the removal. Fails when it
    bounds the instant for a caller who does not hold the removal, or does not for one who
    does."""
    ch = LocalCH(
        ddl("memory_versions"),
        _removal_rows("memory_versions", [("a/hidden", 5, [_ENTRY]), ("b/plain", 9, [])]),
    )
    now = datetime.now(UTC)
    for scope, oldest in ((_HIDES, 9), (_HOLDS, 5)):
        monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))
        found = await memory_rollback.earliest_version("o", NS, retention_days=None, now=now, ch=ch)
        assert found == oldest
