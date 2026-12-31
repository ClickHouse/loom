"""The counts a worker pass declares for its `loom.worker_status` row: only the keys
`PUBLIC_COUNTS` names for the worker are kept, a private pass's row carries them beside
its code and nothing else, and the in-process registry keeps the code alone."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from server.knowledge.app import source_retirements as cleanup
from server.workers import pass_context, status, status_store, supervisor
from server.workers.registry import WorkerSpec

WORKER = cleanup.WORKER
INTERVAL = 900.0
# The wait the loop chose after the pass, other than the interval.
CHOSEN_WAIT = 60.0
COUNTS = {
    "expired_silent": 2,
    "expired_waiting": 1,
    "silent_over_day": 4,
    "narrowed_for_a_person": 3,
    "narrowed_unasked": 5,
    "narrowed_unrecorded": 2,
}


async def _no_pass() -> None:
    return None


def _row(monkeypatch: pytest.MonkeyPatch, ctx: pass_context.PassContext) -> dict[str, Any]:
    """The fields the supervisor queues for `ctx`'s pass, whose loop then waits
    CHOSEN_WAIT."""
    recorded: dict[str, Any] = {}
    monkeypatch.setattr(status_store, "record_pass", lambda name, **kw: recorded.update(kw))
    supervisor._record_status_row(
        ctx.worker,
        started=time.monotonic() - 17,
        success=True,
        partial=ctx,
        spec=WorkerSpec(ctx.worker, INTERVAL, _no_pass),
        state=supervisor.LoopState(),
        next_wait=CHOSEN_WAIT,
    )
    return recorded


def test_the_counted_worker_is_the_retirement_pass() -> None:
    """Fails when the worker the 28-day reading names, or the one whose keys are kept,
    is not the retirement pass's own name."""
    assert status_store.COUNTS_READING_WORKER == WORKER
    assert set(status.PUBLIC_COUNTS) == {
        WORKER,
        "audit_verifier",
        "decision_cascade",
        "doc_decision_links",
        "oauth_signin_state_sweep",
        "code_pr_history",
        "code_pr_decisions",
        "knowledge_document_purge",
        "knowledge_source_governance",
        "link_suggestions",
        "knowledge_store_check",
        "knowledge_source_probes",
        "discussion_turn_backfill",
        "governance_journal_drainer",
        "knowledge_item_derive",
        "link_target_check",
        "knowledge_vector_method_watch",
    }
    assert status.PUBLIC_COUNTS[WORKER] == frozenset(COUNTS)


@pytest.mark.parametrize("private", [True, False])
def test_an_undeclared_key_or_a_non_integer_is_dropped(
    monkeypatch: pytest.MonkeyPatch, private: bool
) -> None:
    """Fails when a key outside `PUBLIC_COUNTS` for the worker, a negative, a float, a
    bool or a string reaches the row's `detail`."""
    with pass_context.ensure_pass(WORKER) as ctx:
        ctx.private_work = private
        refused: dict[str, Any] = {
            "source_name": 3,
            "expired_silent": -1,
            "expired_waiting": 1.5,
            "silent_over_day": True,
        }
        pass_context.public_counts(**refused)
        assert status.public_counts_of(ctx) == {}
        assert _row(monkeypatch, ctx).get("detail", "") == ""
        pass_context.public_counts(expired_silent="7", silent_over_day=4)  # type: ignore[arg-type]
        assert status.public_counts_of(ctx) == {"silent_over_day": 4}
        detail = json.loads(_row(monkeypatch, ctx)["detail"])
        assert {k: v for k, v in detail.items() if k != "code"} == {"silent_over_day": 4}
    # A key another worker may declare is not this one's.
    with pass_context.ensure_pass("knowledge_source_sync") as ctx:
        pass_context.public_counts(**COUNTS)
        assert status.public_counts_of(ctx) == {}
        assert _row(monkeypatch, ctx).get("detail", "") == ""
    assert status.public_counts_of(None) == {}


def test_a_private_pass_records_the_code_and_the_counts_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a private pass's row loses a declared count, or carries a duration, an
    outcome or an error's text beside it, or when the registry keeps a count: the
    registry is served to callers who are not platform administrators."""
    status.get_registry().reset()
    with status.record_pass(WORKER, trace_pass=False):
        ctx = pass_context.current()
        assert ctx is not None
        ctx.private_work = True
        ctx.outcome = {"items_done": 9000, "error": "private title"}
        pass_context.public_counts(expired_silent=5)
        pass_context.public_counts(**COUNTS)  # a later call of a key replaces it
        row = _row(monkeypatch, ctx)
    assert json.loads(row["detail"]) == {"code": "ok", **COUNTS}
    assert row["started"] == row["finished"]
    assert (row["error"], row["error_class"], row["partial_failures"]) == ("", "", 0)
    assert not {"items_done", "rows_written", "statements", "deadline_s"} & set(row)
    assert "private" not in str(row)
    shown = status.get_registry().snapshot()[WORKER]
    assert shown["last_outcome"] == {"code": "ok"} and shown["last_duration_ms"] is None
    # A failed private pass keeps what it counted beside its code.
    with pass_context.ensure_pass(WORKER) as ctx:
        ctx.private_work = True
        ctx.count = 3
        pass_context.public_counts(**COUNTS)
        row = _row(monkeypatch, ctx)
    assert json.loads(row["detail"]) == {"code": "SYNC_FAILED", **COUNTS}
    assert row["error"] == "SYNC_FAILED"


def test_a_private_pass_that_declares_nothing_records_only_its_interval_as_its_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a private pass with no declared count gains a detail or another field
    than its interval and wait, or when that wait is the one the loop chose rather than the
    interval: an idle, behind or retry wait would tell how the private work went."""
    with pass_context.ensure_pass(WORKER) as ctx:
        ctx.private_work = True
        row = _row(monkeypatch, ctx)
    assert row["detail"] == ""
    assert set(row) == {
        "status",
        "started",
        "finished",
        "error_class",
        "error",
        "partial_failures",
        "resume_cursor",
        "namespace",
        "trigger",
        "detail",
        "interval_s",
        "next_wait_s",
    }
    assert row["interval_s"] == row["next_wait_s"] == INTERVAL


def test_a_pass_that_did_no_private_work_keeps_its_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a count declared by a pass that touched no private source is lost, or
    when its row records another wait than the one its loop chose."""
    with pass_context.ensure_pass(WORKER) as ctx:
        ctx.outcome = {"items_done": 2}
        pass_context.public_counts(**COUNTS)
        row = _row(monkeypatch, ctx)
    assert json.loads(row["detail"]) == {"items_done": 2, **COUNTS}
    assert row["next_wait_s"] == CHOSEN_WAIT


def test_a_count_declared_outside_a_pass_changes_nothing_and_does_not_raise() -> None:
    """Fails when `public_counts` outside a supervised pass raises or binds a context."""
    pass_context.public_counts(**COUNTS)
    assert pass_context.current() is None
    with pass_context.ensure_pass(WORKER) as ctx:
        assert ctx.public_counts == {}


def test_the_stored_counts_are_read_back_as_they_were_kept() -> None:
    """Fails when the route's reading of a row's `detail` keeps a key the writer would
    have dropped, or raises on a detail that is no JSON object."""
    detail = status_store.detail_text({"code": "ok", **COUNTS, "source_name": 3})
    assert status.stored_public_counts(WORKER, detail) == COUNTS
    assert status.stored_public_counts("knowledge_source_sync", detail) == {}
    for text in ("", "not json", "[1]", '{"code": "ok"}', '{"silent_over_day": true}'):
        assert status.stored_public_counts(WORKER, text) == {}
