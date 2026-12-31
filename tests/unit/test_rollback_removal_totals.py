"""namespace.rollback tells its caller nothing of a row of the namespace itself that a
removal entry it does not hold hides from it, as of a row of the derived shadow it does
not read: the answer, its counts, the `as_of` bounds, the audit rows it is served, the
statements the request counts and its ledger row are those of a namespace without the
row, while the rollback still returns the row to its version as of the instant, after it
answered. Under the Postgres authority the call waits for the publication of the
revisions the caller reads alone, so one it does not read that ClickHouse lacks answers
no 503, and the pass waits for the rest before it reads them."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.memory.store as store
from server.core import audit_label, label_scope, pg, request_work, unconfirmed
from server.core.diagnostics import codes_only
from server.core.errors import ChecksRequiredError, ValidationError
from server.core.past_time import record_bound_ns
from server.identity.api.models import NamespaceRollbackInput
from server.identity.app import namespace_rollback as handler
from server.memory.app import blacklist_guard
from server.memory.app import namespace_rollback as memory_rollback
from server.memory.app.pg_admission import ProjectionBehindError
from server.memory.app.search import pg_validation
from server.memory.store import key_slices, pg_memory
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.clock_fake import ManualClock
from tests.unit.test_rollback_readable_totals import (
    _GONE,
    _MINE,
    _NS,
    _PLAIN,
    _PREFIX,
    _SHADOW,
    _THEIRS,
    _answer,
    _Applied,
    _audit,
    _memory_rows,
    _rollback,
    _row,
    _served,
    _World,
    _world,
)

pytestmark = pytest.mark.usefixtures("no_blacklisted_values")

# The call's check of the rows it reinstates, which the fixture turns off.
_ENFORCE_ROWS = blacklist_guard.enforce_rows
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# A removal entry that lapsed: a row that carries it is hidden from a caller who does not
# hold it, though the row is stored in the namespace itself.
_ENTRY = "src#1:everyone"
_HIDES = label_scope.LabelScope(targets=(_NS,), shadows={_SHADOW: (1,)}, unheld={_NS: (_ENTRY,)})
_HOLDS = label_scope.LabelScope(targets=(_NS,), shadows={_SHADOW: (1,)})
# The key of the namespace whose rows carry the removal.
_REMOVED = f"{_PREFIX}removed"


def _carries(row: Any) -> Any:
    return row.model_copy(update={"reach_removed": [_ENTRY]})


def _removed(world: _World, key: str = _REMOVED, *, then: bool = True, now: bool = True) -> None:
    """A key of the namespace changed after the instant, its version then and its head
    carrying the removal as asked."""
    world.changed(_NS, key)
    if then:
        world.at[_NS, key] = _carries(world.at[_NS, key])
    if now:
        world.heads[_NS, key] = _carries(world.heads[_NS, key])


_CALLS = [
    pytest.param({}, id="every-key"),
    pytest.param({"memory_keys": [_REMOVED]}, id="the-hidden-key-named"),
    pytest.param({"max_keys": 2}, id="bound-of-two"),
]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("over", _CALLS)
async def test_a_row_of_the_namespace_a_removal_hides_changes_nothing_the_call_reports(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool, over: dict[str, Any]
) -> None:
    """Fails when the answer of a dry run or of an applied rollback (its counts, sample,
    `truncated` and `held_total`), the audit rows the caller is served, or the statements
    the request counts differ with a row of the namespace itself, stored there with a
    removal entry the caller does not hold, that changed after the instant: its key
    counted, named or filling the bound tells the caller that a row it may not read exists
    and changed."""
    seen = []
    for hidden in (False, True):
        world = _world(monkeypatch, hidden=False, scope=_HIDES)
        if hidden:
            _removed(world)
        out = await _rollback(dry_run=dry_run, **over)
        seen.append((_answer(out), _audit(await _served(world.audited)), world.counted()))
    assert seen[0] == seen[1]
    answer, _, _ = seen[1]
    assert _REMOVED not in str(answer)


@pytest.mark.parametrize("over", _CALLS)
async def test_a_held_row_a_removal_hides_holds_nothing_it_is_told(
    monkeypatch: pytest.MonkeyPatch, over: dict[str, Any]
) -> None:
    """A required suite holds every text. Fails when `held`, `held_total`, the 409 of an
    apply or its message count the row of the namespace a removal hides from the caller,
    when the reads the request counts differ with it, or when the row is written."""
    seen = []
    for hidden in (False, True):
        world = _world(monkeypatch, hidden=False, scope=_HIDES)
        if hidden:
            _removed(world)
        world.required = True
        out = await _rollback(dry_run=True, **over)
        refused: Any = None
        try:
            await _rollback(dry_run=False, **over)
        except ChecksRequiredError as e:
            refused = (e.message, e.extra)
        seen.append((_answer(out), refused, world.counted(), world.applied))
    assert seen[0] == seen[1]
    assert _REMOVED not in str(seen[1][:2])
    assert seen[1][3] == []


async def test_a_row_a_removal_hides_that_a_pattern_refuses_is_left_and_tells_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A blacklist pattern matches the text the row's version as of the instant holds.
    Fails when the row refuses the apply (422 `BLACKLISTED`), when the answer, the audit
    rows the caller is served or the reads the request counts differ with it, when it is
    written, or when the pattern counts a hit, which whoever reads the blacklist reads."""
    seen = []
    for hidden in (False, True):
        world = _world(monkeypatch, hidden=False, scope=_HIDES)
        if hidden:
            _removed(world)
        text = f"{_REMOVED} then"
        hit = blacklist_guard.BlacklistPattern("p-1", "o", _NS, text, "substring", "org", "no")
        matched = AsyncMock(
            side_effect=lambda hit=hit, text=text, **kw: hit if text in kw["value"] else None
        )
        note_hit = AsyncMock()
        monkeypatch.setattr(blacklist_guard, "enforce_rows", _ENFORCE_ROWS)
        monkeypatch.setattr(blacklist_guard, "find_match", matched)
        monkeypatch.setattr(blacklist_guard, "note_hit", note_hit)
        out = await _rollback(dry_run=False)
        counted = [(ns, keys) for ns, keys, by_call in world.applied if by_call]
        seen.append((_answer(out), _audit(await _served(world.audited)), world.counted(), counted))
        assert not note_hit.await_count
        assert all(_REMOVED not in keys for _, keys, _ in world.applied)
        if hidden:
            # The pass read the row's version then and left the key as it was.
            assert matched.await_count
            assert world.heads[_NS, _REMOVED].value == f"{_REMOVED} now"
    assert seen[0] == seen[1]


async def test_a_caller_who_holds_the_removal_has_the_row_counted_named_and_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row is left out of the answer, or out of the call's own writes, for
    a caller who holds the removal: its scope reads the namespace whole."""
    world = _world(monkeypatch, hidden=False, scope=_HOLDS)
    _removed(world)
    out = await _rollback(dry_run=True)
    assert (out.reinstate, out.remove) == (3, 1)
    assert _REMOVED in [m["memory_key"] for m in out.sample]
    await _rollback(dry_run=False)
    assert world.applied[0] == (_NS, [f"{_PREFIX}plain", _REMOVED], True)


async def test_the_row_a_removal_hides_is_rolled_back_after_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An applied rollback returns the row to its version as of the instant, by the
    namespace's own history, once it answered, as work the request does not count. Fails
    when it is written with the caller's keys, left, or written by a dry run."""
    world = _world(monkeypatch, hidden=False, scope=_HIDES)
    _removed(world)
    await _rollback(dry_run=True)
    assert world.applied == []
    out = await _rollback(dry_run=False)
    assert world.applied == [
        (_NS, [f"{_PREFIX}plain"], True),
        (_SHADOW, [f"{_PREFIX}mine", f"{_PREFIX}new"], True),
        (_NS, [_REMOVED], False),
    ]
    assert world.heads[_NS, _REMOVED].value == f"{_REMOVED} then"
    assert (out.reinstate, out.remove) == (2, 1)
    caller, written = world.audited
    assert (caller["reinstate"], written["reinstate"], written["apart"]) == (2, 1, True)
    assert await _served(world.audited) == [caller]


async def test_the_earliest_version_of_the_namespace_is_read_from_the_rows_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace holds only the versions of a key that carry the removal. Fails when
    the refusal of a namespace with no history, or of an instant before it, is not the
    same as for a namespace without that key, or when the read of it is counted: the
    namespace's own read takes every row stored under its name."""
    seen = []
    for hidden in (False, True):
        world = _World(monkeypatch, _HIDES)
        if hidden:
            _removed(world)
        with pytest.raises(ValidationError) as refused:
            await _rollback(dry_run=True)
        seen.append((str(refused.value), world.counted()))
    assert seen[0] == seen[1]
    assert "has no version history to roll back to" in seen[0][0]

    seen.clear()
    as_of = datetime.now(UTC) - timedelta(days=1)
    for hidden in (False, True):
        world = _World(monkeypatch, _HIDES)
        # Every version of the caller's key is after the instant; the hidden key's first
        # is before it.
        later = record_bound_ns(as_of) + 1_000
        world.changed(_NS, f"{_PREFIX}plain")
        world.at[_NS, f"{_PREFIX}plain"] = world.at[_NS, f"{_PREFIX}plain"].model_copy(
            update={"version": later}
        )
        world.heads[_NS, f"{_PREFIX}plain"] = world.heads[_NS, f"{_PREFIX}plain"].model_copy(
            update={"version": later + 1}
        )
        if hidden:
            _removed(world)
        with pytest.raises(ValidationError) as refused:
            await handler.handle_namespace_rollback(
                NamespaceRollbackInput(org="o", namespace=_NS, as_of=as_of)
            )
        seen.append((str(refused.value), world.counted()))
    assert seen[0] == seen[1]
    assert "predates this namespace's version history" in seen[0][0]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("max_keys", [1, None], ids=["bound-of-one", "no-bound"])
async def test_a_key_of_the_namespace_that_goes_out_of_the_callers_reads_answers_as_one_created_since(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    dry_run: bool,
    max_keys: int | None,
) -> None:
    """`a/x` holds a head the caller reads over a version then that carries the removal,
    and `b/y` was created after the instant; the call names both. Fails when the answer,
    the audit rows the caller is served, the call's own audit row as stored, the reads the
    request counts, what the caller reads afterwards, the store parts of `Server-Timing`,
    the request's ledger row (its statement columns, `ARGS_WITHHELD`, `touched_labelled`)
    or the lines the call logs differ from those of a namespace where `a/x` was created
    since too."""
    from server.observability.event_args import request_work_columns

    keys = ["a/x", "b/y"]
    over: dict[str, Any] = {"memory_keys": keys} | ({"max_keys": max_keys} if max_keys else {})
    seen = []
    for one_row in (False, True):
        world = _World(monkeypatch, _HIDES)
        if one_row:
            _removed(world, "a/x", now=False)
        else:
            world.changed(_NS, "a/x", born=True)
        world.changed(_NS, "b/y", born=True)
        caplog.clear()
        try:
            work = request_work.begin()
            with caplog.at_level(logging.INFO):
                out = await _rollback(dry_run=dry_run, **over)
            withheld = request_work.store_parts_withheld()
            ledger = (
                request_work_columns(work),
                request_work.args_withheld("o"),
                request_work.touched_labelled(),
            )
        finally:
            request_work._current.set(None)
        logged = [
            (r.name, r.getMessage())
            for r in caplog.records
            if "namespace.rollback" in r.getMessage()
        ]
        audited = _audit(await _served(world.audited))
        own = _audit([r for r in world.audited if not r.get("apart")])
        live = [world.heads[_NS, k] for k in keys]
        shown = [None if h.tombstoned_at or not world._reads(h) else h.value for h in live]
        seen.append((_answer(out), audited, own, world.counted(), shown, withheld, ledger, logged))
    assert seen[0] == seen[1]
    answer, _, _, _, _, withheld, ledger, _ = seen[1]
    assert withheld is not dry_run
    sample = [m["memory_key"] for m in answer["sample"]]
    assert (answer["remove"], answer["truncated"], sample) == (
        (1, True, ["a/x"]) if max_keys else (2, False, keys)
    )
    assert ledger[1:] == ((False, False) if dry_run else (True, True))


async def test_a_version_hidden_under_a_readable_head_is_the_calls_in_both_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`a/x` of the namespace holds a head the caller reads over a version then that
    carries the removal, and `b/y` of the shadow a head of the caller's over a version
    kept for another person then. Fails when the answer, the audit rows the caller is
    served, the rows the rollback writes and who writes them, what the caller reads
    afterwards or the `memory.revision` rows it is served of those writes differ from
    those of a namespace where both keys were created since: the call counts both under
    `remove` and tombstones each under its head's label, and the pass writes neither."""
    keys = [(_NS, "a/x"), (_SHADOW, "b/y")]
    seen = []
    for hidden in (False, True):
        world = _World(monkeypatch, _HIDES)
        if hidden:
            _removed(world, "a/x", now=False)
            world.changed(_SHADOW, "b/y", _THEIRS, now=_MINE)
        else:
            world.changed(_NS, "a/x", born=True)
            world.changed(_SHADOW, "b/y", _MINE, born=True)
        out = await _rollback(dry_run=False)
        heads = [world.heads[k] for k in keys]
        stored = [
            (h.value, h.label_set_id, list(h.reach_removed), bool(h.tombstoned_at)) for h in heads
        ]
        shown = [None if h.tombstoned_at or not world._reads(h) else h.value for h in heads]
        audited = _audit(await _served(world.audited))
        revisions = await world.revisions(_HIDES)
        seen.append((_answer(out), audited, world.applied, stored, shown, revisions))
    assert seen[0] == seen[1]
    answer, _, applied, stored, _, revisions = seen[1]
    assert (answer["reinstate"], answer["remove"], answer["skipped_already_gone"]) == (0, 2, 0)
    assert applied == [(_NS, ["a/x"], True), (_SHADOW, ["b/y"], True)]
    assert stored == [("a/x now", 0, [], True), ("b/y now", _MINE[0], [], True)]
    assert [(r["memory_key"], r["tombstoned"]) for r in revisions] == [
        ("a/x", True),
        ("b/y", True),
    ]


@pytest.mark.parametrize(
    ("scope", "apart", "left"),
    [(_HIDES, False, True), (_HOLDS, False, False), (_HIDES, True, True), (_HOLDS, True, True)],
    ids=["unheld", "held", "unheld-in-the-pass", "held-in-the-pass"],
)
async def test_the_removes_of_the_namespace_leave_a_head_written_since_under_a_removal(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, apart: bool, left: bool
) -> None:
    """The apply of the namespace's removes: `out`, whose version then carries the removal
    and whose head was written since the plan carrying it too, and `kept`, whose head is the
    one the plan read. Fails when the call of a caller who does not hold the removal has
    `out` tombstoned, a write over a head it does not read that would carry the removal
    too, or is not answered it as gone already, as for the shadow; when the call of a
    caller who holds the removal, and so reads the namespace whole, has that head left; or
    when the pass (`apart`) writes over a head other than the one its plan read, whatever
    the scope it finds."""
    from server.identity.api.models import NamespaceRollbackOutput

    world = _Applied(monkeypatch)
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))
    plan = memory_rollback.svc.RollbackPlan()
    for key, version in (("out", 301), ("kept", 300)):
        head = _row(_NS, key, version, f"{key} now")
        world.heads[key] = _carries(head) if key == "out" else head
        plan.remove.append(memory_rollback.svc.RollbackAction("a", "-", "-", key, "remove", 300, 0))
    applied = memory_rollback.Applied(labels=[])
    at = datetime(2026, 2, 1)
    await memory_rollback.apply_rollback(
        "o",
        _NS,
        plan,
        applied_at=at,
        ch=world.ch,
        applied=applied,
        checked=memory_rollback.Checked({}, 0),
        apart=apart,
    )
    tombstoned = sorted(r["memory_key"] for r in world.inserted if r["tombstoned_at"] == at)
    assert tombstoned == (["kept"] if left else ["kept", "out"])
    if apart:
        return
    out = NamespaceRollbackOutput(
        dry_run=False, as_of=datetime(2026, 1, 3), version_at=0, reinstate=0, remove=2
    )
    handler._count_applied(out, applied, seen_reinstate=0, applied_at=at)
    assert (out.remove, out.skipped_already_gone) == ((1, 1) if left else (2, 0))


def _moved(monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope) -> tuple[Any, Any]:
    """The apply of a plan of the namespace made at version 300: `back` and `kept_back` to
    reinstate their version at 200, `out` and `kept_out` to remove. The heads of `back` and
    `out` are now a version 301 that carries the removal the caller does not hold."""
    world = _Applied(monkeypatch)
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))
    plan = memory_rollback.svc.RollbackPlan()
    for n, key in enumerate(("back", "kept_back", "out", "kept_out")):
        moved = key in ("back", "out")
        head = _row(_NS, key, 301 if moved else 300, f"{key} since" if moved else f"{key} now")
        world.heads[key] = _carries(head) if moved else head
        if key.endswith("back"):
            then = _row(_NS, key, 200, f"{key} then")
            world.versions[key, 200] = then.model_copy(update={"memory_id": f"{n:08d}-0000"})
            action = memory_rollback.svc.RollbackAction("a", "-", "-", key, "reinstate", 300, 200)
            plan.reinstate.append(action)
        else:
            plan.remove.append(
                memory_rollback.svc.RollbackAction("a", "-", "-", key, "remove", 300, 0)
            )
    return world, plan


async def _apply_and_count(world: Any, plan: Any) -> Any:
    """The call's apply of `plan` and the counts it answers."""
    from server.identity.api.models import NamespaceRollbackOutput

    applied = memory_rollback.Applied(labels=[])
    at = datetime(2026, 2, 1)
    await memory_rollback.apply_rollback(
        "o",
        _NS,
        plan,
        applied_at=at,
        ch=world.ch,
        applied=applied,
        checked=memory_rollback.Checked({}, 0),
    )
    out = NamespaceRollbackOutput(
        dry_run=False,
        as_of=datetime(2026, 1, 3),
        version_at=0,
        reinstate=len(plan.reinstate),
        remove=len(plan.remove),
    )
    handler._count_applied(out, applied, seen_reinstate=0, applied_at=at)
    return out


@pytest.mark.parametrize("postgres", [False, True], ids=["written-since-the-plan", "unpublished"])
@pytest.mark.parametrize(
    ("scope", "exact"), [(_HIDES, True), (_HOLDS, False)], ids=["unheld", "held"]
)
async def test_the_calls_moves_of_the_namespace_leave_a_head_they_did_not_plan_from(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, exact: bool, postgres: bool
) -> None:
    """`back` and `out` hold a head the plan did not read, carrying the removal the caller
    does not hold: on ClickHouse written between the plan and the apply, or under Postgres a
    revision ClickHouse did not publish before the call, which the apply reads from the
    authority. Fails when the call of a caller who does not hold the removal writes over
    either head, a reinstate as a remove, or does not count both as gone already; when its
    writes do not check the heads again (`exact`); or when the call of a caller who holds the
    removal, and so reads the namespace whole, leaves them."""
    from server.memory.store import reads

    world, plan = _moved(monkeypatch, scope)
    if postgres:
        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(
            store, "memory_rows_by_identity_keys", reads.memory_rows_by_identity_keys
        )

        async def _authority(keys: list, **_k: object) -> dict:
            heads = {k: world.heads.get(k[-1]) for k in keys}
            return {k: store.build_memory_version_row(h) for k, h in heads.items() if h}

        async def _held(org: str, namespace: str, read: list) -> dict:
            return {(str(h.memory_id), h.version): h for h in read}

        monkeypatch.setattr(pg_memory, "heads_by_keys", _authority)
        monkeypatch.setattr(pg_memory, "revisions_at", _held)
    writes: list[tuple[list[tuple[str, int]], bool]] = []

    async def _insert(
        rows: list[dict[str, Any]],
        read: list[Any],
        *,
        landed: Callable[[], Any] | None = None,
        on_commit: Callable[[], None] | None = None,
        exact: bool = False,
        **_k: object,
    ) -> int:
        writes.append(
            ([(r["memory_key"], h.version) for r, h in zip(rows, read, strict=True)], exact)
        )
        if on_commit is not None:
            on_commit()
        if landed is not None:
            await landed()
        return 0

    monkeypatch.setattr(store, "insert_versions_over_heads", _insert)
    out = await _apply_and_count(world, plan)
    if exact:
        assert writes == [([("kept_back", 300)], True), ([("kept_out", 300)], True)]
        assert (out.reinstate, out.remove, out.skipped_already_gone) == (1, 1, 2)
    else:
        assert writes == [
            ([("back", 301), ("kept_back", 300)], False),
            ([("out", 301), ("kept_out", 300)], False),
        ]
        assert (out.reinstate, out.remove, out.skipped_already_gone) == (2, 2, 0)
    assert out.skipped_no_head == 0


@pytest.mark.parametrize(
    ("scope", "exact"), [(_HIDES, True), (_HOLDS, False)], ids=["unheld", "held"]
)
async def test_a_head_written_after_the_apply_read_it_is_left_by_the_calls_exact_write(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, exact: bool
) -> None:
    """On ClickHouse: `kept_out`'s head is the one the plan read when the apply reads it,
    and a write carrying the removal lands before the call's tombstone. Fails when the
    call of a caller who does not hold the removal writes the tombstone over that write, or
    answers 503 where its fenced check of the heads refuses the batch and the batch read
    again leaves the key as gone already, or when the call of a caller who reads the
    namespace whole checks it."""
    world, plan = _moved(monkeypatch, scope)
    plan.reinstate.clear()
    plan.remove[:] = [a for a in plan.remove if a.memory_key == "kept_out"]
    read = store.memory_rows_by_identity_keys

    async def _then_written(keys: list, **kw: object) -> dict:
        heads = await read(keys, **kw)
        world.heads["kept_out"] = _carries(_row(_NS, "kept_out", 301, "kept_out since"))
        return heads

    monkeypatch.setattr(store, "memory_rows_by_identity_keys", _then_written)
    if exact:
        out = await _apply_and_count(world, plan)
        assert world.inserted == []
        assert (out.remove, out.skipped_already_gone) == (0, 1)
    else:
        out = await _apply_and_count(world, plan)
        assert (out.remove, [r["memory_key"] for r in world.inserted]) == (1, ["kept_out"])


@pytest.mark.parametrize(
    ("scope", "exact"), [(_HIDES, True), (_HOLDS, False)], ids=["unheld", "held"]
)
async def test_a_head_deleted_after_the_apply_read_it_has_the_batch_written_again(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, exact: bool
) -> None:
    """On ClickHouse: `kept_back`'s head is the one the plan read when the apply reads it,
    and is deleted before the call writes its version then back. Fails when the call
    answers 503 where the Postgres commit refuses the deleted head first and the batch is
    written again from a fresh read: for a caller who does not hold the removal that read
    leaves the key, counted as gone already, and for one who reads the namespace whole it
    writes the version back over the delete."""
    world, plan = _moved(monkeypatch, scope)
    plan.remove.clear()
    plan.reinstate[:] = [a for a in plan.reinstate if a.memory_key == "kept_back"]
    read = store.memory_rows_by_identity_keys
    deleted: list[Any] = []

    async def _then_deleted(keys: list, **kw: object) -> dict:
        heads = await read(keys, **kw)
        if not deleted:
            head = world.heads["kept_back"]
            deleted.append(head.model_copy(update={"version": 301, "tombstoned_at": _GONE}))
            world.heads["kept_back"] = deleted[0]
        return heads

    monkeypatch.setattr(store, "memory_rows_by_identity_keys", _then_deleted)
    out = await _apply_and_count(world, plan)
    written = [(r["memory_key"], r["tombstoned_at"]) for r in world.inserted]
    if exact:
        assert written == []
        assert (out.reinstate, out.skipped_already_gone, out.skipped_no_head) == (0, 1, 0)
    else:
        assert written == [("kept_back", None)]
        assert (out.reinstate, out.skipped_already_gone) == (1, 0)


@pytest.mark.parametrize("check", ["pattern", "suite-over-the-text-then", "suite-over-a-delete"])
@pytest.mark.parametrize(
    ("scope", "checked"),
    [(_HIDES, ["kept_back"]), (_HOLDS, ["back", "kept_back"])],
    ids=["unheld", "held"],
)
async def test_the_checks_before_writes_leave_out_a_key_the_apply_leaves(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, checked: list[str], check: str
) -> None:
    """`back`'s head is no longer the one the plan read and carries the removal the caller
    does not hold; under a required suite that has no results for either version then, it
    serves `back`'s text then, or deletes the key. Fails when the checks before any write
    of a caller who does not hold the removal judge `back`, which the apply leaves: a
    pattern that matches its row would refuse the rollback, counted and not named, where
    the same rollback without that head names the key, and the suite would hold it or not
    by whether that head serves the text then, so `held_total` and the 409 would tell the
    caller what the head it does not read holds. Fails too when those of a caller who reads
    the namespace whole leave it out."""
    from server.knowledge.domain import suites
    from server.memory.domain.suite_gate import Check, SuiteAnswer
    from server.memory.store import suite_gate

    world, plan = _moved(monkeypatch, scope)
    plan.remove.clear()
    seen: list[str] = []
    if check == "pattern":

        async def _enforce(rows: list[dict[str, Any]], **_k: object) -> None:
            seen.extend(r["memory_key"] for r in rows)

        monkeypatch.setattr(blacklist_guard, "enforce_rows", _enforce)
        monkeypatch.setattr(blacklist_guard, "capture_policy", AsyncMock(return_value={}))
        await memory_rollback.refuse_before_writes(
            "o", [(_NS, plan)], applied_at=datetime(2026, 2, 1), ch=world.ch
        )
        assert seen == checked
        return
    then = world.versions["back", 200]
    moved = world.heads["back"]
    world.heads["back"] = (
        moved.model_copy(update={"value": then.value, "content_sha256": then.content_sha256})
        if check == "suite-over-the-text-then"
        else moved.model_copy(update={"tombstoned_at": datetime(2026, 1, 20)})
    )
    cover = suites.coverage([("s", ["back", "kept_back"], [])])

    async def _reader(org: str, namespace: str, pairs: list, ch: object) -> SuiteAnswer:
        seen.extend(key for key, _ in pairs)
        named = [(org, namespace, key, sha) for key, sha in pairs]
        return SuiteAnswer(frozenset(named), {p: Check("s", 4, "missing") for p in named})

    monkeypatch.setattr(
        memory_rollback.suite_holds,
        "required_cover",
        AsyncMock(return_value=memory_rollback.suite_holds.Cover(cover, frozenset({"s"}))),
    )
    monkeypatch.setattr(suite_gate, "_reader", _reader)
    held = await memory_rollback.held_by_suite("o", _NS, plan, ch=world.ch)
    assert sorted(seen) == checked
    # Of a caller who reads the namespace whole, `back` is held unless its head serves the
    # text it goes back to.
    whole = check == "suite-over-a-delete" and scope is _HOLDS
    assert [h.identity[-1] for h in held] == (["back", "kept_back"] if whole else ["kept_back"])


@pytest.mark.parametrize("scope", [_HIDES, _HOLDS], ids=["unheld", "held"])
async def test_a_shadow_key_is_held_over_a_namespace_row_of_its_key_the_caller_does_not_read(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope
) -> None:
    """`notes/k` of the shadow goes back to its text then, which a required suite holds,
    and the namespace holds a live row of the same key, unchanged since the instant, that
    carries the removal and serves that text. Fails when, for a caller who does not hold
    the removal, `held`, `held_total`, the 409 of an apply, its message or the reads the
    request counts differ from those of a namespace without that row: whether the key is
    held would tell the caller whether a row it does not read serves the text. Fails too
    when, for a caller who holds the removal, the key is held or not set back: the commit
    takes a row of the shadow whose text the namespace serves."""
    key = f"{_PREFIX}k"
    seen = []
    for hidden in (False, True):
        world = _World(monkeypatch, scope)
        world.required = True
        world.changed(_SHADOW, key, _MINE)
        if hidden:
            row = _carries(_row(_NS, key, 250, world.at[_SHADOW, key].value))
            world.at[_NS, key] = world.heads[_NS, key] = row
        out = await _rollback(dry_run=True)
        refused: Any = None
        try:
            await _rollback(dry_run=False)
        except ChecksRequiredError as e:
            refused = (e.message, e.extra)
        seen.append((_answer(out), refused, world.counted(), world.applied))
    if scope is _HIDES:
        assert seen[0] == seen[1]
    answer, refused, _, applied = seen[1]
    if scope is _HIDES:
        assert ([h["memory_key"] for h in answer["held"]], answer["held_total"]) == ([key], 1)
        assert refused is not None
        assert applied == []
    else:
        assert (answer["held"], answer["held_total"], refused) == ([], 0, None)
        assert applied == [(_SHADOW, [key], True)]


def _unread_by_the_change_read(monkeypatch: pytest.MonkeyPatch, world: _World, head: Any) -> None:
    """`head` written over the namespace's head of its key, which the change read does not
    find: it finds the head it was written over."""
    key = (_NS, head.memory_key)
    published, world.heads[key] = world.heads[key], head
    changes = store.rollback_change_rows

    async def _published(*a: Any, **k: Any) -> Any:
        world.heads[key] = published
        try:
            return await changes(*a, **k)
        finally:
            world.heads[key] = head

    monkeypatch.setattr(store, "rollback_change_rows", _published)


async def _authority_holds(org: str, namespace: str, read: list) -> dict:
    """The versions `read` as the Postgres authority holds them: unchanged."""
    return {(str(h.memory_id), h.version): h for h in read}


@pytest.mark.parametrize("postgres", [False, True], ids=["written-since-the-plan", "unpublished"])
async def test_the_suite_hold_of_a_dry_run_counts_no_read_by_a_head_the_caller_does_not_read(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """A dry run naming `notes/k`, a key of the namespace a required suite covers, whose
    version then the caller reads. Its live row is one the caller reads, or one the change
    read did not find that carries the removal: on ClickHouse written after that read, or
    under Postgres a revision ClickHouse has not published, which the suite hold reads from
    the authority. Fails when the reads the request counts, the store parts of
    `Server-Timing` or the ledger row's statement columns differ between the two: the hold
    leaves that key out and reads no suite for it, so the counts would tell the caller a row
    it does not read was written."""
    from server.observability.event_args import request_work_columns

    key = f"{_PREFIX}k"
    if postgres:
        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg_memory, "revisions_at", _authority_holds)
    seen = []
    for moved in (False, True):
        world = _World(monkeypatch, _HIDES)
        world.required = True
        world.changed(_NS, key)
        if moved:
            since = _row(_NS, key, 301, f"{key} since").model_copy(
                update={"memory_id": "22222222-2222-2222-2222-222222222222"}
            )
            _unread_by_the_change_read(monkeypatch, world, _carries(since))
        try:
            work = request_work.begin()
            await _rollback(dry_run=True, memory_keys=[key])
            counted = (request_work_columns(work), request_work.store_parts_withheld())
        finally:
            request_work._current.set(None)
        seen.append((world.counted(), counted))
    assert seen[0] == seen[1]
    assert ("suite", _NS) not in seen[1][0]


async def test_a_key_of_the_namespace_that_comes_into_the_callers_reads_is_counted_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`a/x` holds a head that carries the removal over a version then the caller reads.
    Fails when the dry run does not count and name it as reinstated with no version it
    replaces, or when the pass does not write it back."""
    world = _World(monkeypatch, _HIDES)
    _removed(world, "a/x", then=False)
    planned = await _rollback(dry_run=True)
    assert (planned.reinstate, planned.remove) == (1, 0)
    assert planned.sample == [
        {
            "memory_key": "a/x",
            "agent": "a",
            "action": "reinstate",
            "version_from": 0,
            "version_to": 200,
        }
    ]
    await _rollback(dry_run=False)
    assert world.applied == [(_NS, ["a/x"], False)]
    assert world.heads[_NS, "a/x"].value == "a/x then"


async def test_a_named_key_of_the_namespace_the_pass_writes_labels_the_calls_audit_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`a/x`, named, holds a version then that carries a removal entry the caller holds,
    under a head that carries the one it does not hold, so the pass writes it; or under a
    head the caller reads, so the call writes it. Fails when the call's audit row as stored
    does not carry the version's entry in the first, as it does in the second, where the
    call notes the row it writes: a reader who lacks that entry would be served it."""
    held = "src#2:everyone"
    labels = []
    for head_hidden in (True, False):
        world = _World(monkeypatch, _HIDES)
        world.changed(_NS, "a/x")
        world.at[_NS, "a/x"] = world.at[_NS, "a/x"].model_copy(update={"reach_removed": [held]})
        if head_hidden:
            world.heads[_NS, "a/x"] = _carries(world.heads[_NS, "a/x"])
        try:
            request_work.begin()
            out = await _rollback(dry_run=False, memory_keys=["a/x"])
        finally:
            request_work._current.set(None)
        assert (out.reinstate, out.remove) == (1, 0)
        (own,) = [r for r in world.audited if not r.get("apart")]
        labels.append(own[audit_label.FIELD])
        writer = [w for ns, keys, w in world.applied if keys == ["a/x"]]
        assert writer == [not head_hidden]
        assert world.heads[_NS, "a/x"].value == "a/x then"
    assert labels[0] == labels[1]
    assert [list(e["reach_removed"]) for e in labels[0]] == [[held]]


async def test_the_pass_waits_for_the_publication_of_the_names_it_writes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The call waits for the revisions the caller reads alone, so the pass waits for every
    revision of the names it reads before its first read, as private work, on a deadline of
    its own: no request waits on it. Fails when the pass reads without that wait, waits on
    the request's budget or past its lease, writes a key once the wait failed, or when that
    failure changes the call's answer or the audit rows the caller is served, is not
    logged, or leaves no audit row that says the pass wrote nothing and did not complete."""
    seen = []
    for fails in (False, True):
        world = _world(monkeypatch, hidden=True, scope=_HIDES)
        _removed(world)
        waits: list[tuple[list[str], bool, float]] = []

        async def _admit(
            org: str,
            namespaces: Any,
            *_a: Any,
            deadline: float,
            fails: bool = fails,
            waits: list = waits,
            **_k: Any,
        ) -> bool:
            waits.append((list(namespaces), codes_only(), deadline - time.monotonic()))
            if fails:
                raise ProjectionBehindError("behind")
            return False

        monkeypatch.setattr(pg_validation, "admit", _admit)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            out = await _rollback(dry_run=False)
        seen.append((_answer(out), _audit(await _served(world.audited))))
        ((names, private, left_s),) = waits
        assert (names, private) == ([_NS, _SHADOW], True)
        wait_s = memory_rollback._PUBLISH_WAIT_S
        assert wait_s - 5 < left_s <= wait_s <= memory_rollback._LEASE_TTL_S
        assert wait_s > settings.pg_projection_wait_ms / 1000
        apart = [(ns, keys) for ns, keys, counted in world.applied if not counted]
        assert apart == ([] if fails else [(_NS, [_REMOVED]), (_SHADOW, [f"{_PREFIX}k"])])
        left = [r.getMessage() for r in caplog.records if "as they were" in r.getMessage()]
        assert bool(left) is fails
        written = world.audited[-1]
        assert written["apart"] is True
        if fails:
            assert {k: written[k] for k in ("reinstate", "remove", "left", "completed")} == {
                "reinstate": 0,
                "remove": 0,
                "left": 0,
                "completed": False,
            }
            assert written[audit_label.FIELD] == [audit_label.unread_entry(_NS)]
    assert seen[0] == seen[1]


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param(_HIDES, id="a-removal-it-does-not-hold"),
        pytest.param(_HOLDS, id="the-namespace-read-whole"),
        pytest.param(
            label_scope.LabelScope(targets=(_NS,), shadows={_SHADOW: (1, 2, 3)}),
            id="every-set-of-the-shadow",
        ),
    ],
)
async def test_the_row_of_a_pass_that_wrote_nothing_is_served_to_no_reader(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope
) -> None:
    """Whether the pass's wait for publication ended turns on revisions its caller may not
    read. Fails when a reader is served the row it writes when the wait did not end."""
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))
    row = {"apart": True, "completed": False, audit_label.FIELD: [audit_label.unread_entry(_NS)]}
    assert await _served([row]) == []
    assert await _served([{"apart": True, "completed": False}]) != []


def _first_page_end_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        key_slices, "slice_end", AsyncMock(side_effect=ConnectionError("no replica answered"))
    )


def _first_change_read_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = store.rollback_change_rows

    async def _fails(*a: Any, page: Any = None, **k: Any) -> list[dict[str, Any]]:
        if page is not None:  # the pass's read alone
            raise ConnectionError("no replica answered")
        return await reads(*a, page=page, **k)

    monkeypatch.setattr(store, "rollback_change_rows", _fails)


def _every_page_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    applies = memory_rollback.apply_rollback

    async def _fails(*a: Any, **k: Any) -> Any:
        if codes_only():  # the pass's writes alone
            raise ConnectionError("no replica answered")
        return await applies(*a, **k)

    monkeypatch.setattr(memory_rollback, "_PAGE", 1)
    monkeypatch.setattr(memory_rollback, "apply_rollback", _fails)


@pytest.mark.parametrize(
    "fails",
    [
        pytest.param(_first_page_end_fails, id="the-first-page-end-read"),
        pytest.param(_first_change_read_fails, id="the-first-change-read"),
        pytest.param(_every_page_fails, id="every-page"),
    ],
)
async def test_a_pass_that_fails_before_it_writes_is_audited_as_not_completed(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fails: Callable[[pytest.MonkeyPatch], None],
) -> None:
    """A pass whose first read fails, or each of whose pages fails, writes nothing and does
    not complete. Fails when it leaves no audit row that says so, when a reader is served
    that row, or when the failure changes the call's answer or the audit rows its caller is
    served."""
    seen = []
    for failing in (False, True):
        world = _world(monkeypatch, hidden=True, scope=_HIDES)
        _removed(world)
        if failing:
            fails(monkeypatch)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            out = await _rollback(dry_run=False)
        seen.append((_answer(out), _audit(await _served(world.audited))))
        apart = [(ns, keys) for ns, keys, counted in world.applied if not counted]
        written = [a for a in world.audited if a.get("apart")]
        if not failing:
            assert apart == [(_NS, [_REMOVED]), (_SHADOW, [f"{_PREFIX}k"])]
            assert [a["completed"] for a in written] == [True]
            continue
        assert apart == []
        assert "as they were" in caplog.text
        (row,) = written
        assert {k: row[k] for k in ("reinstate", "remove", "left", "completed")} == {
            "reinstate": 0,
            "remove": 0,
            "left": 0,
            "completed": False,
        }
        assert row[audit_label.FIELD] == [audit_label.unread_entry(_NS)]
    assert seen[0] == seen[1]


def _keeps_every_key_protected(monkeypatch: pytest.MonkeyPatch, world: _World) -> None:
    """The pass's apply keeps every key it is handed, as one whose head turned protected
    since its read, and notes the head's label; the call's apply writes."""
    applies = memory_rollback.apply_rollback

    async def _apply(org: str, namespace: str, plan: Any, *, applied: Any, **k: Any) -> None:
        if not codes_only():
            return await applies(org, namespace, plan, applied=applied, **k)
        applied.reinstate_protected += len(plan.reinstate)
        applied.remove_protected += len(plan.remove)
        applied.noted(*(world.heads[namespace, a.memory_key] for a in plan.reinstate + plan.remove))
        return None

    monkeypatch.setattr(memory_rollback, "apply_rollback", _apply)


@pytest.mark.parametrize("stopped", [False, True], ids=["completed", "stopped-after-a-name"])
async def test_a_pass_that_only_keeps_protected_keys_audits_them_under_their_labels(
    monkeypatch: pytest.MonkeyPatch, stopped: bool
) -> None:
    """A pass whose every key turned protected since its read writes none: completed, or
    stopped by a failed read of the shadow once it kept the namespace's key. Fails when its
    row is missing, does not count the kept keys in `skipped_protected`, or carries the
    entry no label scope admits in place of the labels of the rows it kept, so that a row
    under that entry counts a key, or a reader who reads every kept row is not served it."""
    world = _world(monkeypatch, hidden=True, scope=_HIDES)
    _removed(world)
    _keeps_every_key_protected(monkeypatch, world)
    kept = [(_NS, _REMOVED)] if stopped else [(_NS, _REMOVED), (_SHADOW, f"{_PREFIX}k")]
    if stopped:
        reads = store.rollback_change_rows

        async def _shadow_fails(*a: Any, page: Any = None, **k: Any) -> list[dict[str, Any]]:
            if page is not None and a[1] == _SHADOW:
                raise ConnectionError("no replica answered")
            return await reads(*a, page=page, **k)

        monkeypatch.setattr(store, "rollback_change_rows", _shadow_fails)
    await _rollback(dry_run=False)
    assert [(ns, keys) for ns, keys, counted in world.applied if not counted] == []
    (row,) = [a for a in world.audited if a.get("apart")]
    assert {k: row[k] for k in ("reinstate", "remove", "left", "skipped_protected")} == {
        "reinstate": 0,
        "remove": 0,
        "left": 0,
        "skipped_protected": len(kept),
    }
    assert row["completed"] is not stopped
    labels = [audit_label.label_of(world.heads[key]) for key in kept]
    assert row[audit_label.FIELD] == labels
    assert await _served([row]) == []
    reads_every_kept_row = label_scope.LabelScope(targets=(_NS,), shadows={_SHADOW: (1, 2)})
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=reads_every_kept_row))
    assert await _served([row]) == [row]


class _Published:
    """The Postgres side of a publication wait: the revisions ClickHouse lacks, each
    (name, seq, label row or None for a journal row not found), and the markers of those
    it may not show on every replica yet, each (id, name, seq, label row, table), a direct
    write's with no seq and no journal row. The read of what a wait over chosen revisions
    waits for keeps, as its statement does, the delivered revisions whose rows the scope
    admits or whose journal row is not found. A send publishes nothing, so a wait for a
    revision it lacks runs out."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope) -> None:
        from server.memory.app import pg_delivery

        self.owed: list[tuple[str, int, dict[str, Any] | None]] = []
        self.markers: list[tuple[int, str, int | None, dict[str, Any] | None, str]] = []
        self.listing: Any = None
        self.confirmed: list[Any] = []

        async def _barrier(org: str, namespaces: Any, owed: int, **_k: Any) -> Any:
            behind = {ns: seq for ns, seq, _ in self.owed if ns in namespaces}
            marked = max((m for m, ns, *_ in self.markers if ns in namespaces), default=0)
            return pg_memory.Barrier(behind, marked=marked)

        async def _backlog(
            org: str, ns: str, through: int, owed: int, *, seqs: Any = None, **_k: Any
        ) -> bool:
            return any(
                n == ns and s <= through and (seqs is None or s in seqs) for n, s, _ in self.owed
            )

        def kept(row: dict[str, Any] | None, judged: label_scope.LabelScope) -> bool:
            return row is None or label_scope.admits(row, judged, table="loom.memory")

        async def _any(org: str, namespaces: Any, owed: int, *, marked: bool, **_k: Any) -> bool:
            return any(ns in namespaces for ns, _, _ in self.owed) or (
                marked and any(ns in namespaces for _, ns, *_ in self.markers)
            )

        async def _unpublished(
            org: str, namespaces: Any, owed: int, *, marked: bool, scope: Any, parked: Any = None
        ) -> pg_memory.Pending | None:
            found = [
                pg_memory.Unpublished(ns, s, 0)
                for ns, s, row in self.owed
                if ns in namespaces and kept(row, scope)
            ]
            if marked:
                found += [
                    pg_memory.Unpublished(ns, s, m)
                    for m, ns, s, row, table in self.markers
                    if ns in namespaces
                    and s is not None
                    and table in unconfirmed.DELIVERED
                    and kept(row, scope)
                ]
            if len(found) > pg_memory.UNPUBLISHED_MAX:
                return None
            return pg_memory.Pending(found, False)

        def unshown(asked: list[int]) -> None:
            # The markers a wait is asked to confirm, none of which a replica shows.
            self.confirmed.append(asked)
            if asked:
                raise ProjectionBehindError("not on every replica")

        async def _confirm(org: str, namespaces: Any, *_a: Any, **_k: Any) -> None:
            unshown([m for m, ns, *_ in self.markers if ns in (namespaces or ())])

        async def _kept(org: str, which: Any, listing: Any, *, deadline: float) -> None:
            unshown(
                [
                    m
                    for m, ns, s, _, table in self.markers
                    if table in unconfirmed.DELIVERED
                    and s is not None
                    and (m in which.ids.get(ns, ()) or s in which.seqs.get(ns, ()))
                ]
            )

        async def _nothing(*_a: Any, **_k: Any) -> int:
            return 0

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "unstorable", lambda *_a: False)
        monkeypatch.setattr(unconfirmed, "listing", AsyncMock(side_effect=lambda: self.listing))
        monkeypatch.setattr(pg_memory, "barrier", _barrier)
        monkeypatch.setattr(pg_memory, "search_backlog", _backlog)
        monkeypatch.setattr(pg_memory, "unpublished_any", _any)
        monkeypatch.setattr(pg_memory, "unpublished", _unpublished)
        monkeypatch.setattr(pg_validation, "wait_confirmed", _confirm)
        monkeypatch.setattr(pg_validation, "wait_kept", _kept)
        monkeypatch.setattr(pg_delivery, "deliver_namespace", _nothing)
        monkeypatch.setattr(settings, "pg_projection_wait_ms", 20)
        monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))

    async def outcome(self) -> str:
        """What a rollback's wait answers: `published`, or the 503's code."""
        try:
            await memory_rollback.wait_published("o", _NS, documents=True)
        except ProjectionBehindError as e:
            return e.code
        return "published"


def _label(name: str, label: Any = _PLAIN, removed: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "namespace": name,
        "label_set_id": label[0],
        "input_namespaces": list(label[1]),
        "reach_removed": list(removed),
        "actor": "",
    }


Write = Callable[["_Published", bool], None]


def _revision(name: str, row: dict[str, Any] | None) -> Write:
    """A revision of `name` whose journal row is `row`: owed, or published and marked."""

    def write(published: _Published, marker: bool) -> None:
        if marker:
            published.markers.append((7, name, 41, row, "memory"))
        else:
            published.owed.append((name, 41, row))

    return write


def _direct(name: str) -> Write:
    """A direct write to `name`, a captured chunk: no delivery, and on self-managed replicas
    a marker that names no revision."""

    def write(published: _Published, marker: bool) -> None:
        published.markers.append((7, name, None, None, "memory_chunks"))

    return write


_UNREAD = [
    *(
        pytest.param(scope, write, marker, id=f"{what}-{how}")
        for scope, write, what in (
            (
                _HOLDS,
                _revision(_SHADOW, _label(_SHADOW, _THEIRS)),
                "the-shadow-another-persons-row",
            ),
            (_HIDES, _revision(_NS, _label(_NS, removed=(_ENTRY,))), "the-namespace-a-removed-row"),
        )
        for marker, how in ((False, "owed"), (True, "on-a-replica"))
    ),
    # A direct write owes no delivery: only its marker on a self-managed replica is found.
    pytest.param(_HOLDS, _direct(_SHADOW), True, id="a-direct-write-to-the-shadow-on-a-replica"),
]


@pytest.mark.parametrize(("scope", "write", "marker"), _UNREAD)
async def test_a_revision_the_caller_does_not_read_holds_no_wait_for_publication(
    monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, write: Write, marker: bool
) -> None:
    """Under the Postgres authority, a revision of the shadow kept for another person, one
    of the namespace that carries a removal the caller does not hold, that ClickHouse lacks
    or a self-managed replica may not show, or a direct write's marker in the shadow, which
    a rollback reads nothing of. Fails when the rollback answers 503 for it where a
    namespace without it answers, or waits for it."""
    seen = []
    for hidden in (False, True):
        published = _Published(monkeypatch, scope)
        if marker:
            published.listing = unconfirmed.Listing("c", False, {})
        if hidden:
            write(published, marker)
        seen.append((await published.outcome(), published.confirmed))
    assert seen[0] == seen[1] == ("published", [])


async def test_a_wait_that_finds_more_revisions_than_it_reads_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a wait whose read finds more revisions the caller reads than it takes
    answers, rather than reading again until its deadline and answering 503
    PROJECTION_BEHIND: it would wait for some of them alone."""
    published = _Published(monkeypatch, _HOLDS)
    monkeypatch.setattr(pg_memory, "UNPUBLISHED_MAX", 2)
    monkeypatch.setattr(pg_memory, "search_backlog", AsyncMock(return_value=False))
    published.owed += [(_SHADOW, seq, _label(_SHADOW, _MINE)) for seq in (1, 2)]
    assert await published.outcome() == "published"
    published.owed.append((_SHADOW, 3, _label(_SHADOW, _MINE)))
    assert await published.outcome() == ProjectionBehindError.code


@pytest.mark.parametrize(
    ("scope", "name", "row"),
    [
        pytest.param(_HOLDS, _NS, _label(_NS), id="the-namespace-read-whole"),
        pytest.param(_HIDES, _NS, _label(_NS), id="a-namespace-row-the-caller-reads"),
        pytest.param(_HOLDS, _SHADOW, _label(_SHADOW, _MINE), id="the-callers-shadow-row"),
        pytest.param(_HIDES, _NS, None, id="a-revision-whose-row-is-not-found"),
        pytest.param(_HOLDS, _SHADOW, None, id="a-shadow-revision-whose-row-is-not-found"),
    ],
)
@pytest.mark.parametrize("marker", [False, True], ids=["owed", "on-a-replica"])
async def test_a_revision_the_caller_reads_is_waited_for_and_answers_503(
    monkeypatch: pytest.MonkeyPatch,
    scope: label_scope.LabelScope,
    name: str,
    row: dict[str, Any] | None,
    marker: bool,
) -> None:
    """Fails when a revision the caller reads, or one whose row the wait cannot read,
    that ClickHouse lacks or a self-managed replica may not show, does not hold the
    rollback at the wait and answer 503 past it: the plan would miss what the caller just
    wrote."""
    published = _Published(monkeypatch, scope)
    if marker:
        published.listing = unconfirmed.Listing("c", False, {})
    _revision(name, row)(published, marker)
    assert await published.outcome() == ProjectionBehindError.code


async def test_the_call_waits_one_budget_for_both_names_and_the_read_is_not_charged_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace, read whole, owes a revision whose wait ends just inside the budget;
    the read that finds the shadow's revision the caller reads takes a while, and the wait
    for that revision runs out. Fails when the call answers later than one
    LOOM_PG_PROJECTION_WAIT_MS and that read after it was made, as each wait on a budget of
    its own would, or when the read is taken from the budget: revisions the caller does not
    read make that read slower, so they would shorten the wait."""
    clock = ManualClock(t=1000.0)
    budget_s, read_s = 1.0, 0.25
    published = _Published(monkeypatch, _HOLDS)
    monkeypatch.setattr(settings, "pg_projection_wait_ms", int(budget_s * 1000))
    monkeypatch.setattr(pg_validation, "time", clock)
    monkeypatch.setattr(memory_rollback, "time", clock)
    published.owed += [(_NS, 5, _label(_NS)), (_SHADOW, 6, _label(_SHADOW, _MINE))]
    finds = pg_memory.unpublished
    waits: list[tuple[str, float]] = []

    async def _unpublished(*a: Any, **k: Any) -> pg_memory.Pending | None:
        clock.advance(read_s)
        return await finds(*a, **k)

    async def _searchable(
        org: str, namespace: str, through: int, *, deadline: float, **_k: Any
    ) -> None:
        waits.append((namespace, deadline - clock.t))
        if namespace == _NS:
            clock.advance(max(0.0, deadline - clock.t - 0.01))
            return
        clock.advance(max(0.0, deadline - clock.t))
        raise ProjectionBehindError("behind")

    monkeypatch.setattr(pg_memory, "unpublished", _unpublished)
    monkeypatch.setattr(pg_validation, "wait_searchable", _searchable)
    assert await published.outcome() == ProjectionBehindError.code
    assert waits == [(_NS, pytest.approx(1.0)), (_SHADOW, pytest.approx(0.01))]
    assert clock.t - 1000.0 == pytest.approx(budget_s + read_s)


@needs_clickhouse
async def test_the_change_read_of_the_namespace_leaves_out_the_rows_a_removal_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the tables: the namespace's own rows, some carrying the removal the caller does
    not hold. Fails when a key whose rows all carry it is the caller's, when one of which
    the caller reads one row is not counted as coming into its reads or going out of them,
    or when the pass's read does not take every key whose head the caller does not read
    and those alone: a key whose head it reads is the call's."""
    removed = {"reach_removed": [_ENTRY]}
    now = {"content_sha256": "now"}
    history = [
        (_NS, "a/plain", 100, _PLAIN),
        (_NS, "b/removed", 100, _PLAIN, removed),
        # Read then, removed now: it comes back into the caller's reads.
        (_NS, "c/removed_since", 100, _PLAIN),
        # Removed then, read now: it goes out of them.
        (_NS, "d/read_since", 100, _PLAIN, removed),
    ]
    heads = [
        (_NS, "a/plain", 300, _PLAIN, now),
        (_NS, "b/removed", 300, _PLAIN, {**now, **removed}),
        (_NS, "c/removed_since", 300, _PLAIN, {**now, **removed}),
        (_NS, "d/read_since", 300, _PLAIN, now),
    ]
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        _memory_rows("memory_versions", history + heads),
        _memory_rows("memory", heads),
    )
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=_HIDES))
    terms = await memory_rollback.label_terms("o", _NS)

    async def read(**kw: Any) -> list[tuple[Any, ...]]:
        rows = await store.rollback_change_rows("o", _NS, 200, ch=ch, **kw)
        return [(r["memory_key"], r["seen_now"], r["seen_at"]) for r in rows]

    assert await read(terms=terms) == [
        ("a/plain", 1, 1),
        ("d/read_since", 1, 0),
        ("c/removed_since", 0, 1),
    ]
    assert await read(terms=terms.others(), page=memory_rollback.svc.Page()) == [
        ("b/removed", 0, 0),
        ("c/removed_since", 0, 1),
    ]
    # A caller who holds the removal reads every key whole.
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=_HOLDS))
    whole = await memory_rollback.label_terms("o", _NS)
    assert [k for k, *_ in await read(terms=whole)] == [
        "a/plain",
        "b/removed",
        "c/removed_since",
        "d/read_since",
    ]


@needs_clickhouse
async def test_the_earliest_version_of_the_namespace_judges_each_version_by_its_removals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the tables: fails when the oldest version of the namespace a caller who does
    not hold the removal reads counts a version that carries it, or leaves out one it
    reads, or when a caller who holds it is not given the oldest of all."""
    rows = [(_NS, "b/removed", 5, _PLAIN, {"reach_removed": [_ENTRY]}), (_NS, "a/plain", 9, _PLAIN)]
    ch = LocalCH(ddl("memory_versions"), _memory_rows("memory_versions", rows))
    now = datetime.now(UTC)
    for scope, oldest in ((_HIDES, 9), (_HOLDS, 5)):
        monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))
        found = await memory_rollback.earliest_version(
            "o", _NS, retention_days=None, now=now, ch=ch
        )
        assert found == oldest
