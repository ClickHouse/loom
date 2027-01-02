"""The erasure steps on content namespaces (server/knowledge/app/content_erasure.py) without
stores: the namespace step's order, its hold reads and its failures, its order under a hold,
the user step's entries, pages and held documents, and the steps' place in the saga.
tests/integration/test_content_erasure_pg.py runs both steps on Postgres and ClickHouse."""

from __future__ import annotations

import contextlib
import dataclasses
import itertools
import random
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import content_directory, content_placement, org_registry, pg
from server.core.content_directory import Entry as Directory
from server.core.content_directory import ShardRange, ShardRefused
from server.core.errors import (
    BackendUnavailableError,
    ErasureRunningError,
    HoldsUnreadableError,
    MoveHoldsWriters,
)
from server.erasure.app import saga, saga_steps, speaker_saga
from server.erasure.domain.scopes import ERASED
from server.erasure.store import mutations, steps_pg
from server.knowledge.app import content_erasure as ce
from server.knowledge.app import (
    content_holds,
    content_move_abort,
    content_speaker,
    content_writer,
    removal_requests,
)
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.content_holds import ShardHolds
from server.knowledge.store import (
    content_moves,
    permission_feeds,
    shard_erasure,
    shard_holds,
    shard_writes,
    source_keys,
)
from server.settings import settings
from server.workers import pass_context
from tests.unit.clock_fake import ManualClock

TEAM = Directory(
    org="acme",
    namespace="team",
    org_id=7,
    ns_id=11,
    shards=(ShardRange(0, 0, 1),),
    state="active",
    generation=3,
    writer_buckets=2,
    models=("m",),
)
FRESH = Directory(**{**TEAM.__dict__, "ns_id": 12, "generation": 1})
FOREVER = float("inf")
RESTORE_REFUSAL_ENDS = "is being restored: the erasure runs again once the restore ends"


class _Fakes:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.entries = [TEAM]
        # How many active holds each hold read finds, in turn; -1: they cannot be read.
        self.holds = [0, 0]
        self.placed: dict[int, content_placement.Placed] = {}
        self.renumbered = (TEAM, FRESH)
        self.take_fails: int | None = None
        # The namespace whose holds keep each one, where it is not itself.
        self.owners: dict[str, str] = {}
        # Whether the holds a read finds have targets that apply to the namespace.
        self.targets = True
        # The buckets and source shards of the namespace's flipped move, the move an abort
        # sets `aborted`, and the namespace's open move.
        self.draining: list[ShardRange] = []
        self.aborted: content_moves.Move | None = None
        self.open: content_moves.Move | None = None
        # What each read of an aborted move's announced write finds, and the state of its
        # target shard.
        self.sending: list[datetime | None] = []
        self.target_state = "active"
        # The row the key step finds under its lock, when not the one the step read.
        self.locked: Directory | None = None
        # Whether each lease take was told its caller waited out the writers, in turn.
        self.waited: list[bool] = []


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> _Fakes:
    f = _Fakes()

    async def org_entries(_org: str, names: Any = None) -> list[Directory]:
        return [e for e in f.entries if names is None or e.namespace in names]

    async def take(
        _org: str, ns: str, bucket: int, *, entry: Any = None, waited: bool = False
    ) -> None:
        f.waited.append(waited)
        if bucket == f.take_fails:
            raise content_writer.WriterStarting(1)
        # Without the row as read, the take reads it for a write, which refuses `dropping`.
        row = entry or next(e for e in f.entries if e.namespace == ns)
        if entry is None and row.state == "dropping":
            raise ErasureRunningError("an erasure of this namespace is running")
        f.calls.append(f"take:{bucket}")

    async def hand_back(_org: str, _ns: str, buckets: Any) -> None:
        f.calls.extend(f"hand_back:{b}" for b in buckets)

    @contextlib.asynccontextmanager
    async def claim(_org: str, ns: str) -> AsyncIterator[None]:
        f.calls.append(f"claim:{ns}")
        yield

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[Any]:
        yield content_directory.Writing("conn")

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[str]:
        f.calls.append("transaction")
        yield "conn"

    async def owner_of(entry: Directory) -> str:
        return f.owners.get(entry.namespace, entry.namespace)

    def holds(entry: Directory, owner: str) -> content_holds.Holds:
        f.calls.append(f"holds:{owner}")
        n = f.holds.pop(0)
        if n < 0:
            raise content_holds.unreadable(entry.namespace)
        tags = tuple(("source:s", h) for h in range(1, n + 1)) if f.targets else ()
        return content_holds.Holds(owner, tuple(range(1, n + 1)), ShardHolds(tags=tags))

    async def read_on(_conn: Any, entry: Directory, owner: str) -> content_holds.Holds:
        return holds(entry, owner)

    async def read(entry: Directory) -> content_holds.Holds:
        return holds(entry, await owner_of(entry))

    async def set_state(_w: Any, _org: str, _ns: str, state: str) -> None:
        f.calls.append(f"state:{state}")

    async def write_held_keys(entry: Directory, held: content_holds.Holds, leases: Any) -> int:
        f.calls.append("held_keys")
        return 0

    async def kept_source_keys(entry: Directory, held: content_holds.Holds) -> list[Any]:
        f.calls.append("kept")
        return []

    async def rewrap(conn: Any, entry: Directory, held: content_holds.Holds, kept: Any) -> int:
        f.calls.append(f"rewrap:{','.join(map(str, held.numbers))}")
        return 0

    async def apply_rule(entry: Directory, held: content_holds.Holds) -> int:
        f.calls.append("rule")
        return 0

    async def begin_key_step(_w: Any, entry: Directory) -> Directory:
        f.calls.append("key_step")
        return f.locked or entry

    async def end_key_step(_w: Any, entry: Directory) -> None:
        f.calls.append("key_step cleared")

    async def writer_client(shard_id: int) -> str:
        return f"shard{shard_id}"

    async def insert(_c: Any, placed: Any) -> None:
        for p in placed:
            f.calls.append(f"placement:{p.ns_id}:{p.state}:{p.generation}")
            f.placed[p.ns_id] = p

    async def rows(_c: Any, _org_id: int, ns_ids: Any) -> dict[int, Any]:
        return {n: f.placed[n] for n in ns_ids if n in f.placed}

    async def renumber(_w: Any, _org: str, ns: str) -> tuple[Directory, Directory]:
        f.calls.append("renumber")
        old = next(e for e in f.entries if e.namespace == ns)
        return f.renumbered if old is TEAM else (old, Directory(**{**old.__dict__, "ns_id": 99}))

    async def delete_keys(_conn: Any, _org: str, names: Any, saga: str) -> int:
        f.calls.append(f"keys:{','.join(names)}:{saga}")
        return 1

    async def delete_feeds(_conn: Any, _org: str, names: Any) -> None:
        f.calls.append(f"feeds:{','.join(names)}")

    async def insert_placement(entries: Any) -> None:
        for e in entries:
            f.calls.append(f"placement:{e.ns_id}:active:{e.generation}")

    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(content_writer, "take_for_operation", take)
    monkeypatch.setattr(content_writer, "hand_back", hand_back)
    monkeypatch.setattr(ce, "account_change", claim)
    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "connection", transaction)
    monkeypatch.setattr(content_holds, "owner_of", owner_of)
    monkeypatch.setattr(content_holds, "read_on", read_on)
    monkeypatch.setattr(content_holds, "read", read)
    monkeypatch.setattr(content_directory, "set_state", set_state)
    monkeypatch.setattr(content_holds, "write_held_keys", write_held_keys)
    monkeypatch.setattr(content_holds, "kept_source_keys", kept_source_keys)
    monkeypatch.setattr(content_holds, "rewrap", rewrap)
    monkeypatch.setattr(content_holds, "apply_rule", apply_rule)
    monkeypatch.setattr(content_directory, "begin_key_step", begin_key_step)
    monkeypatch.setattr(content_directory, "end_key_step", end_key_step)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_placement, "insert", insert)
    monkeypatch.setattr(content_placement, "rows", rows)
    monkeypatch.setattr(content_directory, "renumber", renumber)
    monkeypatch.setattr(source_keys, "delete_namespace_keys", delete_keys)
    monkeypatch.setattr(permission_feeds, "delete_namespaces", delete_feeds)
    monkeypatch.setattr(content_placement, "insert_placement", insert_placement)

    async def draining(_org: str, _ns: str, _ns_id: int) -> list[ShardRange]:
        return f.draining

    async def abort_move(_w: Any, _org: str, ns: str, _ns_id: int) -> None:
        f.calls.append("abort_move")
        f.entries = [
            Directory(**{**e.__dict__, "state": "active", "target": ()}) for e in f.entries
        ]

    async def abort(_conn: Any, _org: str, _ns: str, _ns_id: int) -> None:
        f.calls.append("abort")
        f.open = f.aborted

    async def open_move(_org: str, _ns: str) -> content_moves.Move | None:
        return f.open

    async def sending_until(_org: str, _move_id: Any) -> datetime | None:
        f.calls.append("sending?")
        return f.sending.pop(0) if f.sending else None

    async def end_aborted(move: content_moves.Move) -> None:
        f.calls.append(f"ended:{move.step}")
        f.open = None

    async def end_renumbered(_conn: Any, _org: str, _ns: str, ns_id: int) -> None:
        f.calls.append(f"moves_ended:{ns_id}")

    async def read_shard(shard_id: int) -> content_directory.Shard:
        return content_directory.Shard(shard_id, "pooled", "", "w", "db", f.target_state, 1)

    monkeypatch.setattr(content_directory, "read_shard", read_shard)
    monkeypatch.setattr(content_moves, "draining", draining)
    monkeypatch.setattr(content_directory, "abort_move", abort_move)
    monkeypatch.setattr(content_moves, "abort", abort)
    monkeypatch.setattr(content_moves, "open_move", open_move)
    monkeypatch.setattr(content_moves, "sending_until", sending_until)
    monkeypatch.setattr(content_moves, "end_aborted", end_aborted)
    monkeypatch.setattr(content_moves, "end_renumbered", end_renumbered)
    return f


def _marker(f: _Fakes) -> ce.Mark:
    async def mark(conn: Any) -> None:
        f.calls.append(f"mark:{conn}")

    return mark


# -- the namespace step ------------------------------------------------------------------


async def test_a_namespace_step_stops_the_writers_then_drops_the_old_id_and_renumbers(
    fakes: _Fakes,
) -> None:
    assert await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes), saga="s1") == 1
    assert fakes.calls == [
        "take:0",
        "take:1",
        # Its holds read with the key step marked, under the placement's lock.
        "claim:team",
        "holds:team",
        "key_step",
        # The old id dropping one generation up, read back.
        "placement:11:dropping:4",
        # The holds read again; the fresh id, the old id's flipped move ended, the step's
        # mark, the permission feeds and the keys, last.
        "claim:team",
        "holds:team",
        "renumber",
        "moves_ended:11",
        "mark:conn",
        "feeds:team",
        "keys:team:s1",
        "placement:12:active:1",
        "hand_back:0",
        "hand_back:1",
    ]


async def test_a_held_namespace_keeps_its_id_and_ends_what_no_hold_keeps(
    fakes: _Fakes,
) -> None:
    fakes.holds = [1, 1]
    assert await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes), saga="s1") == 1
    assert fakes.calls == [
        "take:0",
        "take:1",
        "claim:team",
        "holds:team",
        "key_step",
        # Reads leave the namespace out while the step runs.
        "claim:team",
        "state:dropping",
        # The document targets' kept keys on the shard, then the others' source keys.
        "held_keys",
        "kept",
        # The holds read again; the re-wrap, the mark, the permission feeds and the keys,
        # last, in one transaction.
        "claim:team",
        "holds:team",
        "rewrap:1",
        "key_step cleared",
        "mark:conn",
        "feeds:team",
        "keys:team:s1",
        # Then the rule on the heads, and the namespace readable again: no fresh id.
        "rule",
        "claim:team",
        "state:active",
        "hand_back:0",
        "hand_back:1",
    ]


async def test_unreadable_holds_leave_the_namespace_whole_and_clear_the_key_step(
    fakes: _Fakes,
) -> None:
    fakes.holds = [-1]
    with pytest.raises(HoldsUnreadableError):
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    # The refusing read clears a key step an earlier attempt left, in its transaction.
    assert fakes.calls == [
        "take:0",
        "take:1",
        "claim:team",
        "holds:team",
        "key_step cleared",
        "hand_back:0",
        "hand_back:1",
    ]


async def test_a_hold_placed_between_the_held_steps_reads_deletes_nothing(
    fakes: _Fakes,
) -> None:
    fakes.holds = [1, 2]
    with pytest.raises(BackendUnavailableError) as e:
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert e.value.extra["reason"] == "holds_changed"
    assert not [c for c in fakes.calls if c.startswith(("rewrap", "mark", "feeds", "keys", "rule"))]
    assert fakes.calls[-4:] == _CLEARED


async def test_a_hold_found_by_the_unheld_steps_second_read_deletes_nothing(
    fakes: _Fakes,
) -> None:
    fakes.holds = [0, 1]
    with pytest.raises(BackendUnavailableError):
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert "placement:11:dropping:4" in fakes.calls
    assert not [c for c in fakes.calls if c.startswith(("renumber", "mark", "feeds", "keys"))]
    # The shards' rows are dropping: no read serves the namespace, so the key step stays and
    # placements keep answering ERASURE_RUNNING until the step runs again.
    assert fakes.calls[-4:] == ["claim:team", "holds:team", "hand_back:0", "hand_back:1"]


async def test_a_namespace_a_held_step_left_dropping_runs_the_step_again(
    fakes: _Fakes,
) -> None:
    # The leases are taken on the `dropping` row as read, which a writer's read refuses.
    fakes.entries = [Directory(**{**TEAM.__dict__, "state": "dropping"})]
    fakes.holds = [1, 1]
    assert await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes)) == 1
    assert fakes.calls[:2] == ["take:0", "take:1"]
    assert "state:dropping" not in fakes.calls and fakes.calls[-3:] == [
        "state:active",
        "hand_back:0",
        "hand_back:1",
    ]
    # With every hold released since, the unheld step gives the name a fresh id.
    fakes.calls.clear()
    fakes.holds = [0, 0]
    assert await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes)) == 1
    assert "renumber" in fakes.calls and "state:active" not in fakes.calls


async def test_holds_whose_targets_do_not_apply_leave_the_unheld_step(fakes: _Fakes) -> None:
    # A mirror under document and repository targets alone: none applies to it.
    fakes.targets = False
    fakes.holds = [2, 2]
    assert await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes)) == 1
    assert "renumber" in fakes.calls
    assert not [c for c in fakes.calls if c.startswith(("state:", "held_keys", "rewrap"))]


async def test_a_target_the_held_steps_second_read_finds_deletes_nothing(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An update that added a target to a hold the first read found: the same numbers,
    another target."""
    reads = [
        ShardHolds(tags=(("source:s", 1),)),
        ShardHolds(tags=(("source:s", 1),), docs=((b"d" * 16, 1),)),
    ]

    async def read_on(_conn: Any, entry: Directory, owner: str) -> content_holds.Holds:
        fakes.calls.append(f"holds:{owner}")
        return content_holds.Holds(owner, (1,), reads.pop(0))

    monkeypatch.setattr(content_holds, "read_on", read_on)
    with pytest.raises(BackendUnavailableError) as e:
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert e.value.extra["reason"] == "holds_changed"
    assert not [c for c in fakes.calls if c.startswith(("rewrap", "mark", "keys", "rule"))]


def test_a_step_on_unreadable_holds_runs_again_without_counting_its_attempt() -> None:
    held = content_holds.unreadable(TEAM.namespace)
    assert isinstance(held, HoldsUnreadableError) and held.code == "HOLDS_UNREADABLE"
    assert saga._gives_back_attempt(saga_steps.ErasureStepError("content_shards.drop", held))


async def test_a_shadow_or_a_mirror_is_dropped_under_its_owners_claim_and_holds(
    fakes: _Fakes,
) -> None:
    mirror = Directory(**{**TEAM.__dict__, "namespace": "team-mirror", "writer_buckets": 1})
    fakes.entries = [mirror]
    fakes.owners = {"team-mirror": "team"}
    assert await ce.drop_namespaces("acme", ["team-mirror"], mark=_marker(fakes)) == 1
    assert [c for c in fakes.calls if c.startswith(("claim", "holds"))] == [
        "claim:team",
        "holds:team",
    ] * 2


async def test_the_step_is_marked_with_the_last_namespaces_keys_alone(
    fakes: _Fakes,
) -> None:
    lab = Directory(**{**TEAM.__dict__, "namespace": "lab", "ns_id": 21, "writer_buckets": 1})
    fakes.entries = [lab, TEAM]
    fakes.holds = [0] * 4
    assert await ce.drop_namespaces("acme", ["lab", "team"], mark=_marker(fakes), saga="s") == 2
    keys = [c for c in fakes.calls if c.startswith(("keys", "mark"))]
    # A restore that keeps the mark keeps both namespaces' drops.
    assert keys == ["keys:lab:s", "mark:conn", "keys:team:s"]
    # The last namespace's hold fails the step: the first is dropped, and nothing marked.
    fakes.calls.clear()
    fakes.holds = [0, 0, 0, 1]
    with pytest.raises(BackendUnavailableError):
        await ce.drop_namespaces("acme", ["lab", "team"], mark=_marker(fakes))
    assert "keys:lab:" in fakes.calls and "mark:conn" not in fakes.calls


# The calls of a step that failed after it marked the key step: cleared under the claim.
_CLEARED = ["claim:team", "key_step cleared", "hand_back:0", "hand_back:1"]


async def test_a_namespace_renumbered_since_the_first_read_deletes_nothing(
    fakes: _Fakes,
) -> None:
    other = Directory(**{**TEAM.__dict__, "ns_id": 10})
    fakes.renumbered = (other, FRESH)
    with pytest.raises(ShardRefused):
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert not [c for c in fakes.calls if c.startswith(("mark", "keys"))]
    assert fakes.calls[-3:] == ["renumber", "hand_back:0", "hand_back:1"]


async def test_a_shard_that_does_not_read_back_the_dropping_row_fails_the_step(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def lost(_c: Any, placed: Any) -> None:
        fakes.calls.append("placement lost")

    monkeypatch.setattr(content_placement, "insert", lost)
    with pytest.raises(BackendUnavailableError):
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert "renumber" not in fakes.calls
    # The saga may give the step up: no hold placement waits for it.
    assert fakes.calls[-4:] == _CLEARED


async def test_a_key_step_left_marked_leaves_the_steps_own_failure_raised(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unanswered(_w: Any, _entry: Directory) -> None:
        raise ConnectionError("postgres is gone")

    monkeypatch.setattr(content_directory, "end_key_step", unanswered)
    fakes.holds = [1, 2]
    # The step's own refusal is the one raised.
    with pytest.raises(BackendUnavailableError):
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert fakes.calls[-3:] == ["claim:team", "hand_back:0", "hand_back:1"]


async def test_a_failed_take_hands_back_every_lease_taken_and_changes_nothing(
    fakes: _Fakes,
) -> None:
    fakes.take_fails = 1
    with pytest.raises(content_writer.WriterStarting):
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert fakes.calls == ["take:0", "hand_back:0"]


def _aborted(target: int = 2) -> content_moves.Move:
    return content_moves.Move("acme", uuid.uuid4(), "team", 11, TEAM.shards, target, "aborted")


async def test_a_moving_namespace_has_its_move_aborted_then_its_target_copy_dropped(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    moving = Directory(**{**TEAM.__dict__, "state": "moving", "target": (ShardRange(0, 1, 2),)})
    fakes.entries = [moving]
    fakes.aborted = _aborted()
    # The write the run announced is still running at the first read, answered at the next.
    fakes.sending = [datetime.now(UTC) + timedelta(seconds=30), None]
    monkeypatch.setattr(content_move_abort, "POLL_S", 0.0)
    assert await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes), saga="s1") == 1
    assert fakes.calls[:10] == [
        # Under the namespace's leases, which the move's run holds from its handover on.
        "take:0",
        "take:1",
        "abort_move",
        "abort",
        "hand_back:0",
        "hand_back:1",
        # The run's last write waited for without the leases, then the target's copy
        # dropping, which its masking pass drops, and the move ended.
        "sending?",
        "sending?",
        "placement:11:dropping:4",
        "ended:aborted",
    ]
    # Then the namespace drops as any active one does.
    assert fakes.calls[10:13] == ["take:0", "take:1", "claim:team"]
    assert "renumber" in fakes.calls


async def test_an_aborted_moves_drop_waits_no_longer_than_its_callers_time(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org deletion's drop of an aborted move waits for the move's last write
    past the org's share of the pass, where the pass's cancel loses what the step did, or
    when a drop cut short writes the target's row or ends the move: the next call finishes
    it. With the time to wait, it drops as a namespace erasure's does."""
    fakes.open = _aborted()
    fakes.sending = [datetime.now(UTC) + timedelta(seconds=60)]
    with pytest.raises(content_move_abort.StillSending):
        await ce.stop_move(TEAM, left_s=lambda: 5.0)
    assert fakes.calls == ["sending?"]  # read once, no wait, nothing written
    assert fakes.open is not None and not fakes.placed
    monkeypatch.setattr(content_move_abort, "POLL_S", 0.0)
    fakes.sending = [datetime.now(UTC) + timedelta(seconds=60), None]
    fakes.calls.clear()
    assert await ce.stop_move(TEAM, left_s=lambda: 120.0) == TEAM
    assert fakes.calls == ["sending?", "sending?", "placement:11:dropping:4", "ended:aborted"]


async def test_a_move_abort_waits_out_each_take_or_leaves_the_move_to_a_later_call(
    fakes: _Fakes,
) -> None:
    """Fails when a move's abort takes the leases with no take wait: a move run that stopped
    unheard may still have its flip's `placement` row on the way to the target, which can
    land after the drop's mark, at the same generation, and keep the copy for good. Fails
    too when an org deletion whose time left is shorter than the takes may run
    (`content_writer.operation_wait_bound_s`) takes the leases at all, or aborts the move:
    its next pass does it."""
    moving = Directory(**{**TEAM.__dict__, "state": "moving", "target": (ShardRange(0, 1, 2),)})
    fakes.entries = [moving]
    fakes.aborted = _aborted()
    take_s = content_writer.take_wait_s(None)
    wait_s = content_writer.operation_wait_bound_s()
    for short in (take_s, content_writer.operation_take_bound_s(), wait_s - 1):
        with pytest.raises(content_move_abort.StillSending):
            await ce.stop_move(moving, left_s=lambda short=short: short)
    assert fakes.calls == [] and fakes.waited == []
    await ce.stop_move(moving, left_s=lambda: wait_s)
    assert fakes.calls[:4] == ["take:0", "take:1", "abort_move", "abort"]
    assert fakes.waited == [False, False]


async def test_a_move_an_earlier_attempt_aborted_has_its_target_copy_dropped_first(
    fakes: _Fakes,
) -> None:
    fakes.open = _aborted()
    assert await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes), saga="s1") == 1
    assert fakes.calls[:4] == ["sending?", "placement:11:dropping:4", "ended:aborted", "take:0"]
    # A copy already dropping is left as it is: the move only ends.
    fakes.calls.clear()
    fakes.holds = [0, 0]
    fakes.open = _aborted()
    fakes.placed[11] = content_placement.Placed(7, 11, 4, "dropping", 0, "acme", "team")
    assert await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes), saga="s1") == 1
    assert fakes.calls[:3] == ["sending?", "ended:aborted", "take:0"]


async def test_an_aborted_move_whose_target_a_restore_replaced_only_ends(
    fakes: _Fakes,
) -> None:
    """No pass reaches a replaced shard, nor any write the move announced to it: the move
    ends without the wait and without a row on the lost shard, and the step goes on."""
    fakes.open = _aborted()
    fakes.target_state = content_directory.REPLACED
    fakes.sending = [datetime.now(UTC) + timedelta(hours=1)]

    async def lost(shard_id: int) -> str:
        assert shard_id != 2, "the lost target was reached"
        return f"shard{shard_id}"

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(content_directory, "writer_client", lost)
        assert await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes), saga="s1") == 1
    assert fakes.calls[:2] == ["ended:aborted", "take:0"]
    assert fakes.open is None and "sending?" not in fakes.calls


async def test_a_namespace_moved_away_drops_its_source_copy_too_until_the_moves_drop(
    fakes: _Fakes,
) -> None:
    fakes.draining = [ShardRange(0, 1, 5)]
    assert await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes), saga="s1") == 1
    assert fakes.calls.count("placement:11:dropping:4") == 2


async def test_a_move_that_flipped_while_the_step_waited_for_the_leases_drops_the_target(
    fakes: _Fakes,
) -> None:
    """The key step's read under the leases, not the first one, places the namespace: one
    that flipped meanwhile is dropped one generation above its flip, on its target and its
    draining source copy."""
    fakes.locked = Directory(**{**TEAM.__dict__, "shards": (ShardRange(0, 1, 2),), "generation": 4})
    fakes.draining = [ShardRange(0, 1, 1)]
    assert await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes), saga="s1") == 1
    assert fakes.calls.count("placement:11:dropping:5") == 2
    assert "placement:11:dropping:4" not in fakes.calls


async def test_a_namespace_restored_meanwhile_is_dropped_on_a_later_run(
    fakes: _Fakes,
) -> None:
    """The refusal does not count the saga's attempt: a restore of any length never abandons
    the erasure."""
    fakes.entries = [Directory(**{**TEAM.__dict__, "state": "restoring"})]
    with pytest.raises(BackendUnavailableError) as e:
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert (e.value.extra["reason"], e.value.extra["retry_after_s"]) == ("namespace_restoring", 30)
    assert e.value.message.endswith(RESTORE_REFUSAL_ENDS)
    assert saga._gives_back_attempt(saga_steps.ErasureStepError("content_shards.drop", e.value))
    assert fakes.calls == []


async def test_a_move_started_since_the_abort_refuses_the_namespace_step(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move that starts between the abort and the step's check refuses the step before it
    takes a lease, and the saga runs it again, counting the attempt: its next run aborts the
    move."""
    moving = Directory(**{**TEAM.__dict__, "state": "moving", "target": (ShardRange(0, 1, 2),)})

    async def stop_move(_entry: Directory) -> Directory:
        return moving

    monkeypatch.setattr(ce, "stop_move", stop_move)
    with pytest.raises(BackendUnavailableError) as e:
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert (e.value.extra["reason"], e.value.extra["retry_after_s"]) == ("namespace_moving", 30)
    assert e.value.message.endswith("is moving: the erasure runs again")
    assert not saga._gives_back_attempt(saga_steps.ErasureStepError("content_shards.drop", e.value))
    assert fakes.calls == []


async def test_a_scope_with_no_namespace_on_a_content_shard_marks_the_step_alone(
    fakes: _Fakes,
) -> None:
    assert await ce.drop_namespaces("acme", ["elsewhere"], mark=_marker(fakes)) == 0
    assert fakes.calls == ["transaction", "mark:conn"]


# -- the user step -----------------------------------------------------------------------


def _naming(n: int, *, writer: bool = True, named: tuple[str, ...] = ()) -> shard_erasure.Naming:
    return shard_erasure.Naming(11, b"k%d" % n, n, f"doc://{n}", writer, named)


async def test_a_user_step_ends_the_users_versions_and_scrubs_the_others_page_by_page(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_erasure_page_versions", 2)
    pages = [
        [_naming(1), _naming(2, writer=False, named=("published_by", "protected_by"))],
        [_naming(3)],
    ]
    asked: list[tuple[Any, ...]] = []
    sent: list[list[cb.Entry]] = []

    async def naming(
        c: Any, org_id: int, ns_ids: Any, user_id: str, names: Any, limit: int, **kw: Any
    ) -> list[shard_erasure.Naming]:
        asked.append((c, org_id, ns_ids, user_id, list(names), limit, kw["after"]))
        return pages.pop(0)

    async def submit(entry: Directory, entries: Any) -> list[None]:
        assert entry is TEAM
        sent.append(list(entries))
        return [None] * len(entries)

    monkeypatch.setattr(shard_erasure, "naming", naming)
    monkeypatch.setattr(content_writer, "submit", submit)
    dropping = Directory(**{**TEAM.__dict__, "namespace": "gone", "ns_id": 9, "state": "dropping"})
    fakes.entries = [TEAM, dropping]
    assert await ce.erase_user("acme", "ann", ["Ann@Example.com", "ann"]) == 3
    # The dropping namespace is the namespace step's; the names are compared lower-cased.
    names = ["ann", "ann@example.com"]
    # Each page starts past the last version of the one before.
    assert asked == [
        ("shard1", 7, [11], "ann", names, 2, shard_erasure.START),
        ("shard1", 7, [11], "ann", names, 2, (11, b"k2", 2)),
    ]
    [first, second] = sent
    assert [(e.op, e.content_version, e.erasure) for e in first] == [
        (cb.Op.ERASE, 1, True),
        (cb.Op.SCRUB, 2, True),
    ]
    assert first[1].head == {"published_by": ERASED, "protected_by": ERASED}
    assert [(e.op, e.source_uri) for e in second] == [(cb.Op.ERASE, "doc://3")]
    assert fakes.calls == ["holds:team"]


async def test_a_user_step_fails_on_unreadable_holds_or_a_refused_entry(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[Any] = []

    async def naming(*_a: Any, **_kw: Any) -> list[shard_erasure.Naming]:
        return [_naming(1)]

    async def refused(entry: Directory, entries: Any) -> list[Any]:
        sent.append(entries)
        return [cb.Refusal.ABSENT]

    monkeypatch.setattr(shard_erasure, "naming", naming)
    monkeypatch.setattr(content_writer, "submit", refused)
    fakes.holds = [-1]
    with pytest.raises(HoldsUnreadableError):
        await ce.erase_user("acme", "ann", ["ann"])
    assert sent == []
    fakes.holds = [0]
    with pytest.raises(BackendUnavailableError):
        await ce.erase_user("acme", "ann", ["ann"])
    assert len(sent) == 1


async def test_a_user_step_skips_a_held_document_with_a_wait_per_hold_through_its_writer(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The waits go first, as a carry of the held document through its writer, so the
    batch log a restore replays holds them; the erasure's own entries follow in a batch of
    their own. Two versions of one held document carry its waits once."""
    sent: list[list[cb.Entry]] = []
    refused: list[cb.Refusal | None] = [None]

    async def naming(*_a: Any, **_kw: Any) -> list[shard_erasure.Naming]:
        return [_naming(1), shard_erasure.Naming(11, b"k1", 5, "doc://1", True, ()), _naming(2)]

    async def submit(entry: Directory, entries: Any) -> list[Any]:
        sent.append(list(entries))
        return refused * len(entries)

    async def named(c: Any, org_id: int, ns_id: int, holds: Any, doc_keys: Any) -> dict[bytes, Any]:
        assert (org_id, ns_id, set(doc_keys)) == (7, 11, {b"k1", b"k2"})
        return {b"k1": (1, 2)}

    async def no_direct_waits(_c: Any, rows: Any) -> None:
        raise AssertionError("a wait goes through the writer")

    monkeypatch.setattr(shard_erasure, "naming", naming)
    monkeypatch.setattr(content_writer, "submit", submit)
    monkeypatch.setattr(shard_holds, "named", named)
    monkeypatch.setattr(shard_holds, "insert_waits", no_direct_waits)
    fakes.holds = [2]
    saga_id = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
    assert await ce.erase_user("acme", "ann", ["ann"], saga=saga_id) == 1
    [[carry], changes] = sent
    assert (carry.op, carry.source_uri, carry.content_version) == (cb.Op.CARRY, "doc://1", 1)
    waits = carry.rows["hold_waits"]
    assert [(w["hold"], w["doc_key"], str(w["erasure"]), w["done"]) for w in waits] == [
        (1, b"k1", saga_id, 0),
        (2, b"k1", saga_id, 0),
    ]
    assert {w["user_id"] for w in waits} == {"ann"}
    assert [(e.op, e.source_uri) for e in changes] == [(cb.Op.ERASE, "doc://2")]
    # A wait the writer refuses fails the step before any version of the page is ended.
    sent.clear()
    refused[0] = cb.Refusal.ABSENT
    fakes.holds = [2]
    with pytest.raises(BackendUnavailableError):
        await ce.erase_user("acme", "ann", ["ann"], saga=saga_id)
    assert [[e.op for e in part] for part in sent] == [[cb.Op.CARRY]]


async def test_a_user_step_reads_on_each_shard_the_documents_its_buckets_there_hold(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a shard's read takes every row it holds: from a split's flip to its drop
    the source copy keeps the moved buckets' rows, whose heads only the target changes. A
    namespace on one shard keeps every key there."""
    spread = Directory(
        **{
            **TEAM.__dict__,
            "namespace": "spread",
            "ns_id": 21,
            "writer_buckets": 4,
            "shards": (ShardRange(0, 1, 1), ShardRange(2, 3, 2)),
        }
    )
    fakes.entries = [TEAM, spread]
    asked: dict[str, tuple[list[int], Any]] = {}

    async def naming(
        c: Any, org_id: int, ns_ids: Any, user_id: str, names: Any, limit: int, **kw: Any
    ) -> list[shard_erasure.Naming]:
        asked[c] = (sorted(ns_ids), kw["owned"])
        return []

    monkeypatch.setattr(shard_erasure, "naming", naming)
    assert await ce.erase_user("acme", "ann", ["ann"]) == 0
    assert asked == {
        "shard1": ([11, 21], {21: content_directory.bucket_keys(0, 1, 4)}),
        "shard2": ([21], {21: content_directory.bucket_keys(2, 3, 4)}),
    }


async def test_a_user_step_that_a_flip_or_a_restore_changed_since_its_read_writes_nothing(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page writes from what it read of a shard that a flip took the documents
    from since the step read the namespace's row: the source copy's heads and tags are as
    they were at the flip, so the step would end a version another writer changed on the
    target, or one a hold names there. Fails too when a page writes after a restore of its
    namespace started: the restore keeps the shards and the generation until it ends, and
    its leases would refuse the writes at the writer, after their waits and with a reason
    that does not name the restore. The restore's refusal counts no saga attempt, a flip's
    does. A move started since, on the same shards, and a row an erasure renumbered since
    leave the page to write."""
    sent: list[list[cb.Entry]] = []
    flipped = Directory(**{**TEAM.__dict__, "shards": (ShardRange(0, 1, 2),), "generation": 4})
    moving = Directory(**{**TEAM.__dict__, "state": "moving", "target": flipped.shards})
    restoring = Directory(**{**TEAM.__dict__, "state": "restoring"})
    # The row as it is once the page's read returns.
    now = [flipped]

    async def naming(*_a: Any, **_kw: Any) -> list[shard_erasure.Naming]:
        fakes.entries = list(now)
        return [_naming(1)]

    async def submit(entry: Directory, entries: Any) -> list[None]:
        sent.append(list(entries))
        return [None] * len(entries)

    monkeypatch.setattr(shard_erasure, "naming", naming)
    monkeypatch.setattr(content_writer, "submit", submit)
    for since, reason, retry, ending in (
        (flipped, "namespace_moved", 1, "read it: the erasure runs again"),
        (restoring, "namespace_restoring", 30, RESTORE_REFUSAL_ENDS),
    ):
        now[:] = [since]
        fakes.entries, fakes.holds = [TEAM], [0]
        with pytest.raises(BackendUnavailableError) as e:
            await ce.erase_user("acme", "ann", ["ann"])
        assert (e.value.extra["reason"], e.value.extra["retry_after_s"]) == (reason, retry)
        assert e.value.message.endswith(ending)
        step = saga_steps.ErasureStepError("content_shards.erase_by_user", e.value)
        assert saga._gives_back_attempt(step) is (since is restoring)
    assert sent == []
    for since in (moving, FRESH):
        now[:] = [since]
        fakes.entries, fakes.holds = [TEAM], [0]
        assert await ce.erase_user("acme", "ann", ["ann"]) == 1
    assert len(sent) == 2


async def test_a_user_step_whose_writers_a_move_holds_runs_again_without_counting_its_attempt(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page whose writers a move holds, from its step 4 to its flip, fails the step with
    MoveHoldsWriters, whose attempt the saga gives back: a split holds them for its range's
    `term_df` recount, longer than a saga's attempts last. The writer's same answer for a
    namespace no move holds is raised as it is, and counts."""
    moving = Directory(**{**TEAM.__dict__, "state": "moving", "target": (ShardRange(0, 1, 2),)})
    now = [moving]

    async def naming(*_a: Any, **_kw: Any) -> list[shard_erasure.Naming]:
        fakes.entries = list(now)
        return [_naming(1)]

    async def held(_entry: Directory, _entries: Any) -> list[None]:
        raise content_writer.WriterStarting(30)

    monkeypatch.setattr(shard_erasure, "naming", naming)
    monkeypatch.setattr(content_writer, "submit", held)
    fakes.entries, fakes.holds = [TEAM], [0]
    with pytest.raises(MoveHoldsWriters) as e:
        await ce.erase_user("acme", "ann", ["ann"])
    assert (e.value.extra["reason"], e.value.extra["retry_after_s"]) == ("move_holds_writers", 30)
    assert isinstance(e.value.__cause__, content_writer.WriterStarting)
    step = "content_shards.erase_by_user"
    assert saga._gives_back_attempt(saga_steps.ErasureStepError(step, e.value))

    now[:] = [TEAM]
    fakes.entries, fakes.holds = [TEAM], [0]
    with pytest.raises(content_writer.WriterStarting) as starting:
        await ce.erase_user("acme", "ann", ["ann"])
    assert not isinstance(starting.value, MoveHoldsWriters)
    assert not saga._gives_back_attempt(saga_steps.ErasureStepError(step, starting.value))


async def test_a_speaker_wait_end_and_note_whose_writers_a_move_holds_answer_move_holds_writers(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A speaker step's wait and end of a shard document, and its release's note of the
    decision keys, go through the writer as the user step's entries do: MoveHoldsWriters
    while a move holds the writers. The saga gives back the step's attempt; the release leg
    has no attempt and leaves the wait for a later pass."""
    moving = Directory(**{**TEAM.__dict__, "state": "moving", "target": (ShardRange(0, 1, 2),)})
    fakes.entries = [moving]
    sent: list[cb.Entry] = []

    async def starting(_entry: Directory, entries: Sequence[cb.Entry]) -> list[None]:
        sent.extend(entries)
        raise content_writer.WriterStarting(30)

    monkeypatch.setattr(content_writer, "submit", starting)
    monkeypatch.setattr(content_speaker, "_decision_keys", AsyncMock(return_value={}))
    head = _stored(b"a" * 16, 2, "live")
    d = content_speaker.ShardDocument(_uri(b"a" * 16), (head,), head)
    erasure = str(uuid.uuid4())
    freed = content_speaker.Freed((1,))
    for call in (
        content_speaker.wait(moving, erasure, "speaker", [content_speaker.Wait(d, (1,))]),
        content_speaker.end(moving, [(d.source_uri, 2)], kept=(), erasure_id=erasure, actor="a"),
    ):
        with pytest.raises(MoveHoldsWriters) as e:
            await call
        assert saga._gives_back_attempt(saga_steps.ErasureStepError("speaker.rewrite", e.value))
    with pytest.raises(MoveHoldsWriters):
        await content_speaker.note_decisions(moving, erasure, d, freed, ["m:acme/team/ship"])
    assert [(x.op, x.content_version) for x in sent] == [
        (cb.Op.CARRY, 2),
        (cb.Op.ERASE, 2),
        (cb.Op.CARRY, 2),
    ]
    assert sent[2].rows["hold_waits"][0]["decision_keys"] == ["m:acme/team/ship"]


async def test_a_user_step_waits_out_a_restore_of_any_namespace_of_the_org(
    fakes: _Fakes,
) -> None:
    fakes.entries = [TEAM, Directory(**{**TEAM.__dict__, "namespace": "b", "state": "restoring"})]
    with pytest.raises(BackendUnavailableError) as e:
        await ce.erase_user("acme", "ann", ["ann"])
    assert e.value.extra["reason"] == "namespace_restoring"
    assert e.value.message.endswith(RESTORE_REFUSAL_ENDS)
    step = saga_steps.ErasureStepError("content_shards.erase_by_user", e.value)
    assert saga._gives_back_attempt(step)


# -- the saga ------------------------------------------------------------------------------


def _names(steps: Any) -> list[str]:
    return [n for n, _ in steps]


def test_the_content_steps_run_under_the_postgres_authority_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    namespace = _names(saga_steps.NAMESPACE_STEPS)
    assert namespace.index("content_shards.drop") == namespace.index("pg_knowledge.delete") + 1
    user = _names(saga_steps.USER_STEPS)
    assert user.index("content_shards.erase_by_user") == user.index("pg_knowledge.delete") + 1
    # The namespace step deletes keys in Postgres, so a Postgres restore replays it; the
    # user step writes shard heads alone.
    assert "content_shards.drop" in saga_steps.PG_ONLY_STEPS
    assert "content_shards.erase_by_user" in saga_steps.PG_AUTHORITY_STEPS
    assert "content_shards.erase_by_user" not in saga_steps.PG_ONLY_STEPS
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    for steps in (saga_steps.NAMESPACE_STEPS, saga_steps.USER_STEPS):
        assert not [n for n in _names(saga_steps.authority_steps(steps)) if "content" in n]


async def test_the_namespace_step_marks_the_running_saga_step_with_its_keys(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    marked: list[tuple[Any, str]] = []

    async def mark(conn: Any, org: str) -> None:
        marked.append((conn, org))

    monkeypatch.setattr(steps_pg, "_mark_step", mark)
    with mutations.saga_scope("s9"):
        assert await saga_steps._step_drop_content_namespaces("acme", ["team", "other"]) == 1
    assert marked == [("conn", "acme")] and "keys:team:s9" in fakes.calls


async def test_the_user_step_names_the_running_saga_on_its_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[Any, ...]] = []

    async def spellings(org: str, user_id: str) -> list[str]:
        return ["ann"]

    async def erase_user(org: str, user_id: str, names: Any, *, saga: str = "") -> int:
        seen.append((org, user_id, list(names), saga))
        return 0

    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(ce, "erase_user", erase_user)
    with mutations.saga_scope("s9"):
        await saga_steps._step_erase_content_by_user("acme", "ann")
    assert seen == [("acme", "ann", ["ann"], "s9")]


# -- the release leg's run of the waits ----------------------------------------------------

ERASURE = uuid.UUID("0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0")
LAB = Directory(**{**TEAM.__dict__, "namespace": "lab", "ns_id": 21})
YARD = Directory(**{**TEAM.__dict__, "namespace": "yard", "ns_id": 31})


class _Waits:
    def __init__(self) -> None:
        # Each namespace's waiting rows, and the documents an active hold still names.
        self.rows: dict[int, list[shard_holds.Waiting]] = {}
        self.named: set[bytes] = set()
        self.erased: list[tuple[int, list[bytes]]] = []
        self.done: list[tuple[int, bytes]] = []
        self.done_rows: list[dict[str, Any]] = []
        # The head rows of each document, as (content_version, state), and the entries the
        # release's ends sent through the writer, with each batch's size, which refuses
        # those of the addresses `refused`.
        self.heads: dict[bytes, list[tuple[int, str]]] = {}
        self.ended: list[tuple[str, cb.Op, int]] = []
        self.batches: list[int] = []
        self.refused: set[str] = set()
        self.fails: set[int] = set()
        # The shard a namespace's waits are on, where it is not shard 0.
        self.shards: dict[int, int] = {}
        # By shard, a namespace's waiting rows there besides its own shard's, as a move's
        # source copy keeps them, and the documents a hold names there, where not `named`.
        self.copies: dict[int, dict[int, list[shard_holds.Waiting]]] = {}
        self.named_on: dict[int, set[bytes]] = {}
        # What a pass draws below `n`: 0, so each order is the key order and each round
        # starts at the first wait.
        self.draw: Callable[[int], int] = lambda n: 0
        # The page reads: the namespace, and the keys each read past and up to.
        self.reads: list[tuple[int, Any, Any]] = []
        # The documents of the waits the page reads returned, in turn.
        self.seen: list[bytes] = []

    def left(self, c: str, ns_id: int) -> list[shard_holds.Waiting]:
        """The namespace's rows still waiting on the shard behind `c`: a done row outranks
        its wait."""
        shard = _shard(c)
        if self.shards.get(ns_id, 0) == shard:
            rows = self.rows.get(ns_id, [])
        else:
            rows = self.copies.get(shard, {}).get(ns_id, [])
        return [r for r in rows if (ns_id, r.doc_key) not in self.done]


def _shard(c: str) -> int:
    return int(c.removeprefix("shard"))


def _key(wait: shard_holds.Waiting) -> tuple[int, uuid.UUID, bytes]:
    return (wait.hold, wait.erasure, wait.doc_key)


@pytest.fixture
def waits(fakes: _Fakes, monkeypatch: pytest.MonkeyPatch) -> _Waits:
    w = _Waits()
    fakes.entries = [LAB, TEAM]
    fakes.holds = [1] * 8

    async def serving_shards() -> list[int]:
        return sorted({0, *w.shards.values(), *w.copies})

    async def org_entries(_org: str, names: Any = None) -> list[Directory]:
        """Each namespace on the shard its waits are on, unless a case spreads it."""
        return [
            e
            if len(e.shards) > 1
            else Directory(
                **{
                    **e.__dict__,
                    "shards": content_directory.one_entry(
                        w.shards.get(e.ns_id, 0), e.writer_buckets
                    ),
                }
            )
            for e in fakes.entries
        ]

    async def waiting_namespaces(c: Any, salt: int) -> list[shard_holds.WaitingNamespace]:
        found = []
        for ns_id in sorted({*w.rows, *w.copies.get(_shard(c), {})}):
            left = w.left(c, ns_id)
            if left:
                drawn = _key(left[salt % len(left)])
                found.append(shard_holds.WaitingNamespace(7, ns_id, "acme", len(left), drawn))
        return found

    async def waiting(
        c: Any, org_id: int, ns_id: int, limit: int, *, after: Any, upto: Any
    ) -> list[shard_holds.Waiting]:
        w.reads.append((ns_id, after, upto))
        found = [r for r in w.left(c, ns_id) if after < _key(r) <= upto][:limit]
        w.seen += [r.doc_key for r in found]
        return found

    async def named(c: Any, org_id: int, ns_id: int, holds: Any, keys: Any) -> dict[bytes, Any]:
        held = w.named_on.get(_shard(c), w.named)
        return {k: (1,) for k in keys if k in held}

    async def erase_on(
        shard_id: int, entries: Any, user_id: str, names: Any, erasure: Any, keys: Any
    ) -> int:
        [entry] = entries
        if entry.ns_id in w.fails:
            raise BackendUnavailableError("a writer refused", retry_after_s=1)
        w.erased.append((entry.ns_id, list(keys)))
        return len(keys)

    async def insert_waits(_c: Any, rows: Any) -> None:
        w.done += [(r["ns_id"], r["doc_key"]) for r in rows if r["done"]]
        w.done_rows += rows

    async def heads_of(c: Any, org_id: int, ns_id: int, keys: Any) -> list[cb.StoredHead]:
        return [_stored(k, version, state) for k in keys for version, state in w.heads.get(k, ())]

    async def submit(entry: Directory, entries: Sequence[cb.Entry]) -> list[Any]:
        w.ended += [(e.source_uri, e.op, e.content_version) for e in entries]
        w.batches.append(len(entries))
        return [cb.Refusal.ABSENT if e.source_uri in w.refused else None for e in entries]

    async def spellings(org: str, user_id: str) -> list[str]:
        return [user_id]

    monkeypatch.setattr(content_directory, "serving_shards", serving_shards)
    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(shard_holds, "waiting_namespaces", waiting_namespaces)
    monkeypatch.setattr(shard_holds, "waiting", waiting)
    monkeypatch.setattr(shard_holds, "named", named)
    monkeypatch.setattr(shard_holds, "insert_waits", insert_waits)
    monkeypatch.setattr(shard_writes, "heads_of", heads_of)
    monkeypatch.setattr(content_writer, "submit", submit)
    monkeypatch.setattr(ce, "_erase_user_on", erase_on)
    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(ce.secrets, "randbelow", lambda n: w.draw(n))
    monkeypatch.setattr(ce.secrets, "randbits", lambda bits: w.draw(1 << bits))
    return w


def _wait(hold: int, doc_key: bytes) -> shard_holds.Waiting:
    return shard_holds.Waiting(hold, ERASURE, doc_key, "ann", "user_id", ())


def _scoped(hold: int, doc_key: bytes, scope: str, *versions: int) -> shard_holds.Waiting:
    return shard_holds.Waiting(hold, ERASURE, doc_key, "-", scope, versions)


def _uri(doc_key: bytes) -> str:
    return f"doc://{doc_key.decode()}"


def _stored(doc_key: bytes, version: int, state: str) -> cb.StoredHead:
    return cb.stored_head(
        {
            "doc_key": doc_key,
            "content_version": version,
            "head_version": version,
            "state": state,
            "revision": 1,
            "content_sha256": "",
            "erased_hashes": [],
            "tags": [],
            "source_uri": _uri(doc_key),
        }
    )


async def test_the_waits_a_hold_still_keeps_do_not_stall_those_after_them(
    waits: _Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_hold_release_page", 1)
    # Hold 1 still names A; hold 2, released, named B, which sorts after it.
    waits.rows = {11: [_wait(1, b"A"), _wait(2, b"B")]}
    waits.named = {b"A"}
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    assert waits.erased == [(11, [b"B"])] and waits.done == [(11, b"B")]
    assert (result.waits, result.left, result.failed) == (1, False, [])


def _noting(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    noted: list[str] = []
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": noted.append(what))
    return noted


async def test_a_namespace_whose_waits_fail_leaves_the_others_to_run(
    waits: _Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted = _noting(monkeypatch)
    waits.rows = {11: [_wait(1, b"A")], 21: [_wait(1, b"C")]}
    # The team's namespace is walked first, so the lab's runs after a failure.
    waits.fails = {11}
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    assert waits.erased == [(21, [b"C"])] and waits.done == [(21, b"C")]
    assert result.waits == 1 and result.failed == ["acme/team"]
    assert noted == ["content hold waits namespace"]
    # The wait the failed run left has no done row, so the next call reads and runs it.
    waits.fails = set()
    again = content_holds.Released()
    await ce.finish_waits(again, FOREVER)
    assert waits.erased == [(21, [b"C"]), (11, [b"A"])]
    assert waits.done == [(21, b"C"), (11, b"A")]
    assert (again.waits, again.failed) == (1, []) and noted == ["content hold waits namespace"]


async def test_a_namespace_whose_holds_cannot_be_read_is_counted_and_not_noted(
    waits: _Waits, fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when holds that cannot be read are noted on the pass as a failure, or stop the
    namespaces walked after theirs: the namespace is counted `unreadable` and its waits
    stay."""
    noted = _noting(monkeypatch)
    waits.rows = {11: [_wait(1, b"A")], 21: [_wait(1, b"C")]}
    # The team's holds, read first, cannot be read; the lab's can.
    fakes.holds = [-1, 1]
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    assert waits.erased == [(21, [b"C"])] and waits.done == [(21, b"C")]
    assert (result.unreadable, result.waits, result.failed) == (1, 1, [])
    assert noted == []


async def test_a_shard_that_cannot_be_read_leaves_the_others_to_run(
    waits: _Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted = _noting(monkeypatch)
    # The lab's wait is on shard 0, the team's on shard 1.
    waits.rows = {11: [_wait(1, b"A")], 21: [_wait(1, b"C")]}
    waits.shards = {11: 1}
    down = {"shard0"}
    listed = shard_holds.waiting_namespaces

    async def waiting_namespaces(c: Any, salt: int) -> list[shard_holds.WaitingNamespace]:
        if c in down:
            raise BackendUnavailableError("the shard's writer is down", retry_after_s=1)
        return await listed(c, salt)

    monkeypatch.setattr(shard_holds, "waiting_namespaces", waiting_namespaces)
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    assert waits.erased == [(11, [b"A"])] and waits.done == [(11, b"A")]
    assert result.waits == 1 and result.failed == ["shard 0"] and not result.left
    assert noted == ["content hold waits shard"]
    # The shard's wait has no done row, so the next call reads and runs it.
    down.clear()
    again = content_holds.Released()
    await ce.finish_waits(again, FOREVER)
    assert waits.erased == [(11, [b"A"]), (21, [b"C"])]
    assert waits.done == [(11, b"A"), (21, b"C")]
    assert (again.waits, again.failed) == (1, []) and noted == ["content hold waits shard"]


async def test_a_moved_documents_waits_run_on_the_shard_that_owns_its_bucket_alone(
    waits: _Waits, fakes: _Fakes
) -> None:
    """Fails when a shard runs every wait it holds: from a split's flip to its drop the
    source copy keeps the moved bucket's waits and its stale heads, which no hold names, so
    it would end the moved document that a hold names on the target. The target runs that
    wait, and the source the kept bucket's."""
    kept, moved = bytes(16), b"\xff" * 16
    fakes.entries = [
        Directory(**{**TEAM.__dict__, "shards": (ShardRange(0, 0, 0), ShardRange(1, 1, 1))})
    ]
    # Shard 0 keeps bucket 0 and the moved bucket's wait; shard 1, the target, holds a copy
    # of that wait and the tag a hold names.
    waits.rows = {11: [_wait(1, kept), _wait(1, moved)]}
    waits.copies = {1: {11: [_wait(1, moved)]}}
    waits.named_on = {1: {moved}}
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    assert waits.erased == [(11, [kept])] and waits.done == [(11, kept)]
    assert (result.waits, result.failed) == (1, [])
    # Once no hold names the moved document, the target ends it.
    waits.named_on = {1: set()}
    again = content_holds.Released()
    await ce.finish_waits(again, FOREVER)
    assert waits.erased == [(11, [kept]), (11, [moved])]
    assert waits.done == [(11, kept), (11, moved)] and again.waits == 1


async def test_a_whole_moves_source_copy_leaves_its_waits_to_the_target(
    waits: _Waits, fakes: _Fakes
) -> None:
    """Fails when a shard that holds none of a namespace's buckets reads its holds and its
    waits: until the drop, a whole move's source copy keeps the waits the target runs."""
    waits.rows = {11: [_wait(1, b"A")]}
    waits.shards = {11: 1}
    waits.copies = {0: {11: [_wait(1, b"A")]}}
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    assert waits.erased == [(11, [b"A"])] and waits.done == [(11, b"A")]
    assert fakes.calls.count("holds:team") == 1
    assert waits.reads == [(11, shard_holds.WAIT_START, shard_holds.WAIT_END)]


async def test_an_org_a_move_between_cells_fences_keeps_its_waits_for_the_next_cell(
    waits: _Waits, fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the release leg runs a fenced org's waits: both cells of the move reach
    the shard, and only the cell that serves the org after the flip runs them."""
    fenced = True
    monkeypatch.setattr(org_registry, "fenced", lambda org: fenced and org == "acme")
    waits.rows = {11: [_wait(1, b"A")]}
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    assert (waits.erased, waits.done, result.waits) == ([], [], 0)
    assert not [c for c in fakes.calls if c.startswith("holds:")]
    fenced = False
    await ce.finish_waits(result, FOREVER)
    assert waits.erased == [(11, [b"A"])] and waits.done == [(11, b"A")]


async def test_no_waits_run_while_the_cell_gate_is_shut(
    waits: _Waits, fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the release leg runs a wait while this process's gate is shut, when its
    listing may be older than a move's fence, or marks the pass behind for the waits it
    leaves: a pass whose gate is open runs them."""
    shut = True
    monkeypatch.setattr(org_registry, "gate_shut", lambda: shut)
    waits.rows = {11: [_wait(1, b"A")]}
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    assert (waits.erased, waits.done, result.waits, result.left) == ([], [], 0, False)
    assert not [c for c in fakes.calls if c.startswith("holds:")]
    shut = False
    await ce.finish_waits(result, FOREVER)
    assert waits.erased == [(11, [b"A"])] and waits.done == [(11, b"A")]


async def test_the_release_ends_the_versions_each_scopes_wait_names(waits: _Waits) -> None:
    """Fails when the leg runs every wait as a user erasure's, which for a namespace's or a
    label reach's erases the user '-' and ends nothing, or writes such a wait done without
    its scope and versions; when it ends a version its row does not name, such as one
    written on the shard after the cutover copied the document; or when a version already
    erased gets another head."""
    waits.rows = {
        11: [
            _wait(1, b"A"),
            _scoped(1, b"B", "namespace", 1, 2),
            _scoped(1, b"C", "label_reached", 3),
            _scoped(1, b"D", "namespace_list", 5, 6),
        ]
    }
    waits.heads = {
        # Version 7 was written after the copy carried the wait with 1 and 2.
        b"B": [(1, "superseded"), (2, "superseded"), (7, "live")],
        b"C": [(1, "superseded"), (3, "superseded"), (4, "live")],
        b"D": [(5, "erased"), (6, "deleted")],
    }
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    assert waits.erased == [(11, [b"A"])]
    erase = cb.Op.ERASE
    assert waits.ended == [
        ("doc://B", erase, 1),
        ("doc://B", erase, 2),
        ("doc://C", erase, 3),
        ("doc://D", erase, 6),
    ]
    assert [(r["doc_key"], r["done"], r["scope_type"], r["versions"]) for r in waits.done_rows] == [
        (b"A", 1, "user_id", []),
        (b"B", 1, "namespace", [1, 2]),
        (b"C", 1, "label_reached", [3]),
        (b"D", 1, "namespace_list", [5, 6]),
    ]
    assert (result.waits, result.left, result.failed) == (4, False, [])
    again = content_holds.Released()
    await ce.finish_waits(again, FOREVER)
    assert again.waits == 0 and len(waits.ended) == 4


async def test_the_release_sends_a_page_of_versions_a_batch(
    waits: _Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the ends of a page of waits go in one batch, as large as the histories of
    its documents, rather than `content_erasure_page_versions` at a time."""
    monkeypatch.setattr(settings, "content_erasure_page_versions", 2)
    waits.rows = {11: [_scoped(1, b"B", "namespace", 1, 2, 3), _scoped(1, b"C", "namespace", 4, 5)]}
    waits.heads = {
        b"B": [(1, "superseded"), (2, "superseded"), (3, "live")],
        b"C": [(4, "superseded"), (5, "live")],
    }
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    assert waits.batches == [2, 2, 1]
    assert [(uri, v) for uri, _, v in waits.ended] == [
        ("doc://B", 1),
        ("doc://B", 2),
        ("doc://B", 3),
        ("doc://C", 4),
        ("doc://C", 5),
    ]
    assert result.waits == 2


async def test_the_release_reads_the_batch_setting_before_each_batch(
    waits: _Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when every batch of a call takes the size read at its start: a live change
    would wait for the next call, however many versions its waits name."""
    monkeypatch.setattr(settings, "content_erasure_page_versions", 2)
    waits.rows = {11: [_scoped(1, b"B", "namespace", 1, 2, 3, 4, 5)]}
    waits.heads = {b"B": [*((v, "superseded") for v in range(1, 5)), (5, "live")]}
    sent = content_writer.submit

    async def submit(entry: Directory, entries: Sequence[cb.Entry]) -> list[cb.Refusal | None]:
        monkeypatch.setattr(settings, "content_erasure_page_versions", 3)
        return await sent(entry, entries)

    monkeypatch.setattr(content_writer, "submit", submit)
    await ce.finish_waits(content_holds.Released(), FOREVER)
    assert waits.batches == [2, 3]
    assert [(uri, v) for uri, _, v in waits.ended] == [("doc://B", v) for v in range(1, 6)]


async def test_a_refused_end_leaves_its_waits_for_a_later_pass(
    waits: _Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a wait whose `erased` head the writer refused is written done: its
    document would keep the versions its erasure takes."""
    noted = _noting(monkeypatch)
    waits.rows = {11: [_scoped(1, b"B", "namespace", 2)]}
    waits.heads = {b"B": [(2, "live")]}
    waits.refused = {"doc://B"}
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    assert waits.done == [] and result.failed == ["acme/team"]
    assert noted == ["content hold waits namespace"]
    waits.refused = set()
    await ce.finish_waits(content_holds.Released(), FOREVER)
    assert waits.done == [(11, b"B")]


async def test_a_wait_of_a_scope_no_step_here_runs_is_left_waiting(
    waits: _Waits, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the leg writes done a wait of a scope it has no step for: the erasure
    would end there with nothing run."""
    waits.rows = {11: [_wait(1, b"A"), _scoped(1, b"B", "label_reached_drafts")]}
    waits.heads = {b"B": [(2, "live")]}
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    assert waits.erased == [(11, [b"A"])] and waits.done == [(11, b"A")]
    assert waits.ended == [] and (result.waits, result.left) == (1, False)
    assert "left for a build that runs their scopes: label_reached_drafts" in caplog.text


async def test_the_release_runs_a_speaker_erasures_waits_by_their_scope(
    waits: _Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a speaker erasure's waits are left for a build that runs them, or are run
    as a user erasure's; when the person's own documents, with their holds and the
    decisions their waits record, are not handed to the speaker saga's release, or its
    derived and added ones to the release of their ends; when a wait whose release did not
    land is written done; or when the erasure's removal requests are not finished once its
    waits are done."""
    released: list[tuple[int, str, dict[bytes, content_speaker.Freed]]] = []
    ended: list[tuple[str, list[tuple[bytes, str, tuple[int, ...]]]]] = []
    finished: list[tuple[str, list[str], list[bytes]]] = []

    async def release_on_shard(entry: Directory, erasure_id: str, docs: Any) -> set[bytes]:
        released.append((entry.ns_id, erasure_id, dict(docs)))
        return {b"B"}  # its head moved under the rewrite

    async def release_ends_on_shard(entry: Directory, erasure_id: str, rows: Any) -> None:
        ended.append((erasure_id, sorted(rows)))

    async def after_waits_done(org: str, erasure_ids: Sequence[str]) -> None:
        finished.append((org, list(erasure_ids), sorted(k for _ns, k in waits.done)))

    monkeypatch.setattr(speaker_saga, "release_on_shard", release_on_shard)
    monkeypatch.setattr(speaker_saga, "release_ends_on_shard", release_ends_on_shard)
    monkeypatch.setattr(removal_requests, "after_waits_done", after_waits_done)
    recorded = dataclasses.replace(_scoped(1, b"A", "speaker"), decision_keys=("k",))
    waits.rows = {
        11: [
            recorded,
            _scoped(2, b"A", "speaker"),
            _scoped(1, b"B", "speaker"),
            _scoped(1, b"C", "speaker_derived", 1),
            _scoped(1, b"D", "speaker_derived_scrub", 2),
            _scoped(1, b"E", "speaker_added"),
            _scoped(1, b"F", "speaker_added_below"),
        ]
    }
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    freed = content_speaker.Freed
    assert released == [
        (11, str(ERASURE), {b"A": freed((1, 2), frozenset({"k"})), b"B": freed((1,))})
    ]
    assert ended == [
        (
            str(ERASURE),
            [
                (b"C", "speaker_derived", (1,)),
                (b"D", "speaker_derived_scrub", (2,)),
                (b"E", "speaker_added", ()),
                (b"F", "speaker_added_below", ()),
            ],
        )
    ]
    assert waits.erased == [] and waits.ended == []
    done = [b"A", b"A", b"C", b"D", b"E", b"F"]
    assert sorted(k for _ns, k in waits.done) == done and result.waits == 6
    assert [r["decision_keys"] for r in waits.done_rows if r["doc_key"] == b"A"] == [["k"], []]
    assert finished == [("acme", [str(ERASURE)], done)]


async def test_a_removal_requests_failure_leaves_the_waits_done(
    waits: _Waits, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def release_ends_on_shard(entry: Directory, erasure_id: str, rows: Any) -> None:
        return None

    monkeypatch.setattr(speaker_saga, "release_ends_on_shard", release_ends_on_shard)
    monkeypatch.setattr(
        removal_requests, "after_waits_done", AsyncMock(side_effect=RuntimeError("down"))
    )
    waits.rows = {11: [_scoped(1, b"E", "speaker_added")]}
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    assert waits.done == [(11, b"E")] and result.failed == []
    assert "removal requests not finished: RuntimeError" in caplog.text


async def test_a_waits_run_past_its_deadline_is_left_for_a_later_pass(waits: _Waits) -> None:
    waits.rows = {11: [_wait(1, b"A")]}
    result = content_holds.Released()
    await ce.finish_waits(result, 0.0)
    assert waits.erased == [] and result.left


@pytest.fixture
def slow(waits: _Waits, fakes: _Fakes, monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """Pages of one wait, a clock each page read moves by a second, and a pass's draws from a
    seeded generator, so the passes a case runs are the same in every run."""
    clock = ManualClock()
    read = shard_holds.waiting

    async def waiting(*args: Any, **bounds: Any) -> list[shard_holds.Waiting]:
        clock.advance(1)
        return await read(*args, **bounds)

    monkeypatch.setattr(shard_holds, "waiting", waiting)
    monkeypatch.setattr(ce.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(settings, "content_hold_release_page", 1)
    fakes.holds = [1] * 64
    waits.draw = random.Random(7).randrange
    return clock


async def _run_until_done(waits: _Waits, clock: ManualClock, due: tuple[int, bytes]) -> None:
    """Passes, each with the time of four page reads, until `due` is done: twelve at most."""
    for _ in range(12):
        await ce.finish_waits(content_holds.Released(), clock.t + 4)
        if due in waits.done:
            return
    raise AssertionError(f"the wait {due} was reached by none of twelve passes")


_HELD = [bytes([n]) for n in range(8)]


async def test_a_holds_waits_that_outlast_a_pass_leave_the_waits_after_them_to_be_reached(
    waits: _Waits, slow: ManualClock
) -> None:
    """Fails when every pass starts at a namespace's first wait: the eight waits hold 1
    still names take all the page reads a pass has time for, and the wait of hold 2, let
    go, which sorts after them, is never run."""
    waits.rows = {11: [*(_wait(1, k) for k in _HELD), _wait(2, b"Z")]}
    waits.named = set(_HELD)
    await _run_until_done(waits, slow, (11, b"Z"))
    assert waits.erased == [(11, [b"Z"])]


def _drawing(script: Sequence[int]) -> Callable[[int], int]:
    """A pass's draws: `script` in turn for the draws of an order, each below the count of
    those left to place, and 0 for a salt."""
    left = iter(script)

    def draw(n: int) -> int:
        return next(left) if 1 < n <= len(script) + 1 else 0

    return draw


async def test_a_pass_walks_each_shard_and_namespace_once_in_the_order_it_draws(
    waits: _Waits, fakes: _Fakes
) -> None:
    """Fails when a pass goes round from one drawn, which gives three of the six orders of
    three, or walks a shard or a namespace twice or not at all: its draws, each below the
    count of those left to place, give every order once, and the key order when each is 0."""
    fakes.entries = [LAB, TEAM, YARD]
    fakes.holds = [1] * 36
    waits.rows = {11: [_wait(1, b"A")], 21: [_wait(1, b"C")], 31: [_wait(1, b"E")]}
    # The three namespaces of one shard, then the three shards that each hold one of them.
    for shards in ({}, {21: 1, 31: 2}):
        waits.shards = shards
        orders = []
        for script in itertools.product(range(3), range(2)):
            waits.draw, waits.done = _drawing(script), []
            result = content_holds.Released()
            await ce.finish_waits(result, FOREVER)
            assert result.failed == []
            orders.append(tuple(ns_id for ns_id, _ in waits.done))
        assert orders[0] == (11, 21, 31)
        assert sorted(orders) == sorted(itertools.permutations((11, 21, 31)))
    # One hold read for each namespace of each pass, and none over.
    assert fakes.holds == []


# More waits than a pass of the cases below reads: a round of them takes 34 page reads.
_LONG = [bytes([n]) for n in range(32)]


@pytest.mark.parametrize("held", [(2,), (2, 4), (1, 2, 4)], ids=["one", "two", "three"])
@pytest.mark.parametrize("spread", [False, True], ids=["one-shard", "a-shard-each"])
async def test_every_namespace_is_run_in_every_pass_whatever_others_outlast_their_share(
    waits: _Waits, slow: ManualClock, fakes: _Fakes, held: tuple[int, ...], spread: bool
) -> None:
    """Fails when a namespace whose held waits outlast its share takes the time of those
    walked after it, which runs another one only in the orders that have it before every
    such namespace, one in two, three or four: over every order a pass can draw, of a
    shard's namespaces or of the shards, each of the others is run in every pass, and the
    held waits a share cuts do not mark the pass behind."""
    others = [n for n in range(1, 6) if n not in held]
    fakes.entries = [
        Directory(**{**TEAM.__dict__, "namespace": f"n{n}", "ns_id": n}) for n in range(1, 6)
    ]
    fakes.holds = [1] * 600
    waits.rows = {
        **{n: [_wait(1, k) for k in _LONG] for n in held},
        **{n: [_wait(2, b"Z")] for n in others},
    }
    waits.named = set(_LONG)
    waits.shards = {n: n - 1 for n in range(1, 6)} if spread else {}
    reached: Counter[int] = Counter()
    for script in itertools.product(range(5), range(4), range(3), range(2)):
        waits.draw, waits.done = _drawing(script), []
        # The time of twenty page reads, four a namespace: one of the others takes two.
        result = content_holds.Released()
        await ce.finish_waits(result, slow.t + 20)
        assert not result.left
        reached.update(ns_id for ns_id, _ in waits.done)
    assert reached == dict.fromkeys(others, 120)


@pytest.mark.parametrize(
    ("lab_first", "done"),
    [(False, [11] * 4 + [21]), (True, [21] + [11] * 6)],
    ids=["after-it", "before-it"],
)
async def test_a_namespace_with_more_free_waits_than_its_share_runs_marks_the_pass_behind(
    waits: _Waits, slow: ManualClock, lab_first: bool, done: list[int]
) -> None:
    """Fails when the waits no hold names that a share did not reach leave the pass
    unmarked, when their namespace takes the time of the one walked after it, or when the
    time a walk did not use is lost: the team's share of eight page reads is four, or the
    six the lab's wait left of them, and the pass is behind."""
    waits.rows = {11: [_wait(2, k) for k in _LONG], 21: [_wait(2, b"Z")]}
    waits.draw = lambda n: int(lab_first and n == 2)
    result = content_holds.Released()
    await ce.finish_waits(result, slow.t + 8)
    assert [ns_id for ns_id, _ in waits.done] == done
    assert (result.waits, result.left) == (len(done), True)


async def test_a_shard_whose_walk_ends_early_passes_its_time_on_to_the_shards_after_it(
    waits: _Waits, slow: ManualClock
) -> None:
    """Fails when the time a shard's walk did not use is lost: the lab's wait on shard 0
    takes two of that shard's four page reads, so the team on shard 1 has the six left of
    the pass's eight, and the pass is behind for the free waits its share did not reach."""
    waits.rows = {11: [_wait(2, k) for k in _LONG], 21: [_wait(2, b"Z")]}
    waits.shards = {11: 1}
    waits.draw = lambda n: 0  # the key order: shard 0, the lab's, first
    result = content_holds.Released()
    await ce.finish_waits(result, slow.t + 8)
    assert [ns_id for ns_id, _ in waits.done] == [21] + [11] * 6
    assert (result.waits, result.left) == (7, True)


@pytest.mark.parametrize("spread", [False, True], ids=["one-shard", "a-shard-each"])
async def test_a_walk_between_two_others_has_half_of_the_time_the_first_left(
    waits: _Waits, slow: ManualClock, fakes: _Fakes, spread: bool
) -> None:
    """Fails when the time a walk did not use goes to the next walk alone, or when a walk
    between two others has a share that counts those already walked, among a shard's
    namespaces as among the shards: of a pass's twelve page reads the lab's wait takes two
    of its four, the team has half of the ten left, and the yard the five after those."""
    fakes.entries = [LAB, TEAM, YARD]
    waits.rows = {
        11: [_wait(2, k) for k in _LONG],
        21: [_wait(2, b"Z")],
        31: [_wait(2, k) for k in _LONG],
    }
    # The lab first: on shard 0 in the key order of the shards, or the one drawn for the
    # first place among one shard's three namespaces.
    waits.shards = {11: 1, 31: 2} if spread else {}
    waits.draw = lambda n: int(not spread and n == 3)
    result = content_holds.Released()
    await ce.finish_waits(result, slow.t + 12)
    assert [ns_id for ns_id, _ in waits.done] == [21] + [11] * 5 + [31] * 5
    assert (result.waits, result.left) == (11, True)


@pytest.mark.parametrize(
    ("named", "ran", "behind"),
    [((1, 2, 3, 4), 0, False), ((1, 2, 3), 1, True), ((4,), 3, False)],
    ids=["all-held", "the-last-free", "the-last-held"],
)
async def test_a_walk_its_share_cuts_marks_the_pass_behind_by_the_waits_it_read_last(
    waits: _Waits, slow: ManualClock, named: tuple[int, ...], ran: int, behind: bool
) -> None:
    """Fails when a walk cut over waits a hold still names marks the pass behind, which
    brings every later pass sooner for as long as the hold keeps them, or when one cut over
    waits no hold names does not: the mark follows the last waits read, the fifth of 32
    here, since the waits after them in key order are the same hold's."""
    waits.rows = {11: [_wait(1, k) for k in _LONG]}
    waits.named = {bytes([n]) for n in named}
    waits.draw = lambda n: 0  # the salt, which draws the first wait
    result = content_holds.Released()
    await ce.finish_waits(result, slow.t + 4)
    assert waits.seen == [bytes([n]) for n in (1, 2, 3, 4)]
    assert (result.waits, result.left) == (ran, behind)


@pytest.mark.parametrize("own", [False, True], ids=["none-of-its-own", "after-a-free-one"])
async def test_a_walk_cut_over_waits_another_shard_owns_keeps_the_mark_of_its_own_read_last(
    waits: _Waits, slow: ManualClock, fakes: _Fakes, own: bool
) -> None:
    """Fails when waits a shard does not own decide the mark of a walk its share cuts. From
    a split's flip to its drop the source copy keeps the moved bucket's waits, which the
    target runs: marked for them, every pass until the drop would come sooner, and
    unmarked after a free wait of its own, the free ones after it would wait for the
    worker's interval. The mark is that of the shard's own waits read last."""
    fakes.entries = [
        Directory(**{**TEAM.__dict__, "shards": (ShardRange(0, 0, 0), ShardRange(1, 1, 1))})
    ]
    kept, moved = bytes(16), [b"\xff" + bytes([n]) * 15 for n in range(8)]
    # Shard 0 keeps bucket 0 and the moved bucket's waits; the target has run its copies.
    waits.rows = {11: [_wait(2, k) for k in ([kept] if own else []) + moved]}
    waits.copies = {1: {}}
    # The salt draws the last wait with `kept` there, so the round reads it first, and the
    # first without it; the shards come in their order.
    waits.draw = lambda n: 8 if n > 2 else 0
    result = content_holds.Released()
    # The time of six page reads, three a shard.
    await ce.finish_waits(result, slow.t + 6)
    assert waits.seen == ([kept, moved[0]] if own else moved[1:4])
    assert waits.erased == ([(11, [kept])] if own else [])
    assert (result.waits, result.left) == (int(own), own)


async def test_a_namespace_its_shards_share_ran_out_before_marks_the_pass_behind(
    waits: _Waits, slow: ManualClock, fakes: _Fakes
) -> None:
    """Fails when a namespace whose turn comes after its shard's share ran out leaves the
    pass unmarked, though its waits may be ones a pass can run at once, or when it is walked
    past that share. The team's page read outlasts the share of shard 0, so the lab's wait
    there, which no hold names, is not read; the pass goes on to shard 1 in its own time,
    and no walk marks it: the waits read are ones a hold names."""
    fakes.entries = [LAB, TEAM, YARD]
    waits.rows = {11: [_wait(1, b"A")], 21: [_wait(2, b"C")], 31: [_wait(1, b"E")]}
    waits.shards = {31: 1}
    waits.named = {b"A", b"E"}
    waits.draw = lambda n: 0  # the key order: shard 0 first, and the team before the lab
    result = content_holds.Released()
    # The time of a page read and a half: shard 0 has half of it, less than a read.
    await ce.finish_waits(result, slow.t + 1.5)
    assert waits.seen == [b"A", b"E"] and waits.erased == []
    assert (result.waits, result.left) == (0, True)


async def test_a_namespace_with_more_waits_than_a_page_is_walked_round_from_the_one_drawn(
    waits: _Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the walk from past the wait drawn ends at the last wait, or reads a wait
    twice: it goes round to the first and ends at the one drawn."""
    monkeypatch.setattr(settings, "content_hold_release_page", 2)
    waits.rows = {11: [_wait(1, bytes([n])) for n in range(5)]}
    keys = [_key(r) for r in waits.rows[11]]
    waits.draw = lambda n: 2 if n > 5 else 0  # the salt, which draws the third wait
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    assert [doc_key for _, doc_key in waits.done] == [bytes([n]) for n in (3, 4, 0, 1, 2)]
    start, end = shard_holds.WAIT_START, shard_holds.WAIT_END
    assert waits.reads == [
        (11, keys[2], end),
        (11, keys[4], end),
        (11, start, keys[2]),
        (11, keys[1], keys[2]),
    ]
    assert (result.waits, result.left) == (5, False)


async def test_a_namespace_whose_waits_fit_a_page_is_read_once_from_the_first(
    waits: _Waits,
) -> None:
    """Fails when a namespace with no more waits than a page is walked from a wait drawn,
    which reads it in two parts on every pass."""
    waits.rows = {11: [_wait(1, b"A"), _wait(1, b"B")]}
    waits.draw = lambda n: n - 1
    await ce.finish_waits(content_holds.Released(), FOREVER)
    assert waits.reads == [(11, shard_holds.WAIT_START, shard_holds.WAIT_END)]
    assert waits.done == [(11, b"A"), (11, b"B")]


async def test_a_round_cut_at_the_last_wait_leaves_the_first_ones_for_a_later_pass(
    waits: _Waits, slow: ManualClock
) -> None:
    """Fails when the walk goes round to the first wait past its stop time."""
    waits.rows = {11: [_wait(1, bytes([n])) for n in range(3)]}
    waits.draw = lambda n: 1 if n > 3 else 0  # the salt, which draws the second wait
    result = content_holds.Released()
    await ce.finish_waits(result, slow.t + 2)
    # The third wait, then a read past it that finds none, and the pass's time is over.
    assert waits.done == [(11, bytes([2]))] and len(waits.reads) == 2
    assert result.left


def _after_the_listing(monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]) -> None:
    """`change` runs between a shard's listing and its page reads: what another replica's
    pass does to the waits in that time."""
    listed = shard_holds.waiting_namespaces

    async def waiting_namespaces(c: Any, salt: int) -> list[shard_holds.WaitingNamespace]:
        found = await listed(c, salt)
        change()
        return found

    monkeypatch.setattr(shard_holds, "waiting_namespaces", waiting_namespaces)


async def test_a_namespace_listed_above_a_page_whose_waits_fit_one_by_its_reads_is_read_whole(
    waits: _Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the walk takes the listing's count for what its reads find: three of the
    five waits listed are done by the first page read, which leaves none waiting past the
    one drawn, and the two that still wait are read once each, the held one too, and the
    walk ends."""
    monkeypatch.setattr(settings, "content_hold_release_page", 2)
    waits.rows = {11: [_wait(1, bytes([n])) for n in range(5)]}
    keys = [_key(r) for r in waits.rows[11]]
    waits.named = {bytes([1])}
    waits.draw = lambda n: 2 if n > 5 else 0  # the salt, which draws the third wait
    others = [(11, bytes([n])) for n in (0, 3, 4)]
    _after_the_listing(monkeypatch, lambda: waits.done.extend(others))
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    start, end = shard_holds.WAIT_START, shard_holds.WAIT_END
    assert waits.reads == [(11, keys[2], end), (11, start, keys[2]), (11, keys[2], keys[2])]
    assert waits.seen == [bytes([1]), bytes([2])]
    assert waits.done == [*others, (11, bytes([2]))]
    assert (result.waits, result.left) == (1, False)


async def test_a_round_whose_drawn_wait_is_done_by_its_reads_ends_at_the_waits_key(
    waits: _Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the round ends at the row drawn and not at its key: the wait the listing
    drew is done by the first page read, and the round reads every wait left once, the
    held ones too, and ends."""
    monkeypatch.setattr(settings, "content_hold_release_page", 2)
    waits.rows = {11: [_wait(1, bytes([n])) for n in range(5)]}
    keys = [_key(r) for r in waits.rows[11]]
    waits.named = {bytes([1]), bytes([4])}
    waits.draw = lambda n: 2 if n > 5 else 0  # the salt, which draws the third wait

    _after_the_listing(monkeypatch, lambda: waits.done.append((11, bytes([2]))))
    result = content_holds.Released()
    await ce.finish_waits(result, FOREVER)
    start, end = shard_holds.WAIT_START, shard_holds.WAIT_END
    assert waits.reads == [
        (11, keys[2], end),
        (11, keys[4], end),
        (11, start, keys[2]),
        (11, keys[1], keys[2]),
    ]
    assert waits.seen == [bytes([n]) for n in (3, 4, 0, 1)]
    assert waits.erased == [(11, [bytes([3])]), (11, [bytes([0])])]
    assert (result.waits, result.left) == (2, False)
