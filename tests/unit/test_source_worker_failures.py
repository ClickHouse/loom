"""What a worker turn's commits say of its failures, and what its claim answers for them:
the turns that may keep the cursor on a page whose document may read at the next pass
until it moves (`cursor_hold_left`, `held`), why its failed documents failed
(`failed_reasons`), each a reason the worker may count, and the capability words proven
for the spec the turn runs (`proven`). The registry, the sync states and the lease table
are in memory."""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import pydantic
import pytest

from server.core.errors import LoomServerError
from server.knowledge.api.models_source_worker import (
    FAILED_REASONS_MAX,
    KnowledgeSourceWorkerCommitOutput,
)
from server.knowledge.app import sources
from server.knowledge.domain import source_contract
from server.knowledge.domain import source_worker_schedule as schedule
from server.transport import arg_check
from tests.unit import test_source_worker_ops as ops
from tests.unit.test_source_worker_commit_mixed import _behind, _last_commit
from tests.unit.test_source_worker_ops import world as world  # the fixture

_NEW = ("failed_reasons", "held")
# The worker package is not installed beside the server's unit tests: it is imported from
# its directory, and needs nothing the server's environment lacks.
_WORKER = Path(__file__).resolve().parents[2] / "source_worker"


def _next_claim(world: ops._World, **changes: Any) -> Any:
    world.tick(ops.INTERVAL)
    answer = ops._claim(**changes)
    assert answer.status == "claimed"
    return answer


def test_a_held_turn_spends_a_pass_and_a_moved_cursor_gives_them_back(
    world: ops._World,
) -> None:
    """Fails when a claim does not answer the passes left on its cursor, when a turn's
    last commit that says `held` does not spend one or a commit before it does, when the
    passes go below 0, or when a commit that moves the cursor does not give them all
    back."""
    world.assign()
    first = ops._claim()
    assert first.source.cursor_hold_left == schedule.CURSOR_HOLD_PASSES
    ops._done(first.claim, checkpoint="page-3")

    left = []
    for _ in range(schedule.CURSOR_HOLD_PASSES + 1):
        turn = _next_claim(world)
        left.append(turn.source.cursor_hold_left)
        # A commit before the turn's end spends nothing, whatever it says.
        ops._commit(turn.claim, 1, checkpoint="page-3", held=True)
        ops._done(turn.claim, 2, checkpoint="page-3", listing="partial", held=True)
    assert left == [3, 2, 1, 0]
    assert world.detail()["cursor_held"] == schedule.CURSOR_HOLD_PASSES

    # A turn that does not keep it leaves the count as it was, and one that moves on
    # gives every pass back.
    turn = _next_claim(world)
    ops._done(turn.claim, checkpoint="page-3", listing="partial")
    assert _next_claim(world).source.cursor_hold_left == 0
    world.tick(ops.INTERVAL)
    turn = _next_claim(world)
    ops._done(turn.claim, checkpoint="page-4", listing="partial", held=True)
    assert world.detail()["cursor_held"] == 1
    assert _next_claim(world).source.cursor_hold_left == 2


def test_a_held_turn_has_the_next_one_wait(world: ops._World) -> None:
    """Fails when the turn after one that kept its cursor is due at once, so the page is
    listed again before the upstream could recover, or when a partial turn that kept
    none waits."""
    world.assign()
    held = ops._done(ops._claim().claim, listing="partial", held=True)
    assert held.next_due_s == schedule.CURSOR_HOLD_WAIT_SECONDS
    assert ops._claim().status != "claimed"
    world.tick(schedule.CURSOR_HOLD_WAIT_SECONDS)
    assert ops._done(ops._claim().claim, listing="partial").next_due_s == 0


def test_a_claim_of_a_rewritten_registration_holds_from_the_start(world: ops._World) -> None:
    """Fails when the passes a cursor spent outlive the registration it was stored for,
    at its claim or at the first commit of the new registration that keeps the cursor
    where it starts: the next turn starts the listing over."""
    world.assign()
    claim = ops._claim().claim
    ops._done(claim, listing="partial", held=True)
    for _ in range(schedule.CURSOR_HOLD_PASSES - 1):
        ops._done(_next_claim(world).claim, listing="partial", held=True)
    assert world.detail()["checkpoint"] == ""
    assert _next_claim(world).source.cursor_hold_left == 0
    world.assign(generation=2)
    rewritten = _next_claim(world)
    assert rewritten.source.cursor_hold_left == schedule.CURSOR_HOLD_PASSES
    ops._done(rewritten.claim, listing="partial", held=True)
    assert _next_claim(world).source.cursor_hold_left == schedule.CURSOR_HOLD_PASSES - 1


def test_a_commit_says_why_documents_failed_and_the_sync_block_shows_it(
    world: ops._World,
) -> None:
    """Fails when the reasons a commit carries are not stored as the turn's, when a later
    commit's do not replace them, when the sync block does not show them, or when a turn
    that reports none keeps the last turn's."""
    src = world.assign()
    claim = ops._claim().claim
    ops._commit(claim, 1, counts={"listed": 2, "failed": 1}, failed_reasons={"timeout": 1})
    assert world.detail()["failed_reasons"] == {"timeout": 1}
    reasons = {"timeout": 1, "follow_up_failed": 2, "validation_failed": 1}
    ops._done(claim, 2, counts={"listed": 9, "failed": 4}, failed_reasons=reasons)
    shown = sources._assigned_sync(world.rows["notes"], world.detail(), world.now)
    assert shown.failed_reasons == reasons

    ops._done(_next_claim(world).claim, counts={"listed": 9})
    assert sources._assigned_sync(src, world.detail(), world.now).failed_reasons == {}


def test_a_commit_refuses_a_reason_it_does_not_know(world: ops._World) -> None:
    """Fails when a commit stores a reason outside the closed set, more reasons than the
    bound or a negative count, instead of refusing it before any write."""
    world.assign()
    claim = ops._claim().claim
    writes = world.state_writes
    with pytest.raises(LoomServerError) as refused:
        ops._commit(claim, failed_reasons={"timeout": 1, "Weird": 1})
    assert refused.value.status_code == 422
    too_many = {f"reason-{n}": 1 for n in range(FAILED_REASONS_MAX + 1)}
    for bad in (too_many, {"timeout": -1}, {"x" * 33: 1}):
        with pytest.raises(pydantic.ValidationError):
            ops._commit(claim, failed_reasons=bad)
    assert world.state_writes == writes
    assert ops._commit(claim, failed_reasons=dict.fromkeys(schedule.FAILED_REASONS, 1))
    assert len(schedule.FAILED_REASONS) <= FAILED_REASONS_MAX


def test_every_reason_the_worker_counts_is_one_a_commit_takes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the worker may count a failed document under a reason outside the
    commit's closed set: every later commit of that turn would be refused, and its source
    would move on no further until a server release takes the reason."""
    monkeypatch.syspath_prepend(str(_WORKER))
    worker = importlib.import_module("loom_source_worker.sync")
    assert worker.FAILED_REASONS <= set(schedule.FAILED_REASONS)


def test_a_claim_names_the_words_proven_for_the_assigned_digest(world: ops._World) -> None:
    """Fails when a claim names a word no stored report proves, one a report for another
    digest proves, or leaves out one the report for the assigned digest proves."""
    world.assign()
    first = ops._claim()
    assert first.source.proven == []
    report = ops._qualification()
    for word in ("removal_evidence", "complete_enumeration"):
        index = source_contract.WORDS.index(word)
        report["results"][index] = {"word": word, "outcome": "proven", "fixture": "fixtures"}
    assert ops._done(first.claim, qualification=report).qualification == "stored"
    assert _next_claim(world).source.proven == [
        "listing",
        "removal_evidence",
        "complete_enumeration",
    ]
    other = "cd" * 32
    world.assign(profile_digest=other)
    assert _next_claim(world, profile_digests=[other]).source.proven == []


def test_a_server_one_build_behind_serves_the_failure_fields_and_names_them_ignored() -> None:
    """Fails when a server without `held` and `failed_reasons` refuses a commit that
    carries them, a close match for a field it has, or answers it without naming them in
    `ignored_args`."""
    behind = _behind(_NEW)
    args = _last_commit(held=True, failed_reasons={"timeout": 1})
    assert arg_check.named_argument_error(behind, args) is None
    before = sorted(set(behind.input_model.model_fields))
    assert all(arg_check.closest_field(name, before) is None for name in _NEW)
    answer = KnowledgeSourceWorkerCommitOutput(status="ok", source_id="source-1", next_due_s=900)
    assert sorted(arg_check.response_body(behind, args, answer)["ignored_args"]) == list(_NEW)
    assert "ignored_args" not in arg_check.response_body(
        ops.OPERATIONS_BY_NAME["knowledge.source.worker.commit"], args, answer
    )
