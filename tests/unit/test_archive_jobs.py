"""The rule that reads an archive import job's state from its job row and the decisions
people made on it (`server.knowledge.domain.archive_jobs`): the decisions the worker has
not acted on, the stall rule, a source's removal, a state a later build writes, and which
states keep their upload parts from the sweep; and the fleet gate every writer of a job
passes first (`server.knowledge.app.archive_import`)."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.auth import machines
from server.core import instances
from server.core.errors import OverloadedError
from server.knowledge.app import archive_import
from server.knowledge.domain import archive_jobs as aj
from server.knowledge.domain.archive_jobs import DecisionRow, JobRow, JobView

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
SID = "11111111-2222-4333-8444-555555555555"


def _job(state: str, *, moved: timedelta = timedelta(hours=1), **over: Any) -> JobRow:
    return JobRow(
        org="acme",
        namespace="eng",
        source_name="eng-chat",
        source_id=SID,
        job_id="ai_" + "0" * 24,
        state=state,
        created_at=NOW - moved - timedelta(minutes=5),
        changed_at=NOW - moved,
        **over,
    )


def _decision(kind: str, *, ago: timedelta = timedelta(minutes=30), **over: Any) -> DecisionRow:
    return DecisionRow(
        org="acme",
        namespace="eng",
        source_name="eng-chat",
        source_id=SID,
        job_id="ai_" + "0" * 24,
        row_kind=kind,
        decided_by="user:ana",
        created_at=NOW - ago,
        **over,
    )


def _view(job: JobRow, *decisions: DecisionRow) -> JobView:
    return JobView(job, {d.row_kind: d for d in decisions})


def _checkpoint(**fields: str) -> str:
    return json.dumps(fields)


STALE = aj.JOB_STALL + timedelta(minutes=1)
LATER = NOW + timedelta(hours=1)
EARLIER = NOW - timedelta(hours=1)


def test_the_fleet_gate_names_the_migration_that_creates_the_table() -> None:
    """Fails when a renumbered migration leaves the gate waiting on another file."""
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    creates = re.compile(r"CREATE TABLE IF NOT EXISTS loom\.knowledge_source_archive_imports\b")
    files = [f.name for f in sorted(migrations.glob("*.sql")) if creates.search(f.read_text())]
    assert files == [f"{aj.ARCHIVE_IMPORT_MIGRATION:03d}_knowledge_source_archive_imports.sql"]


CASES: list[tuple[str, JobView, str]] = [
    ("a running job", _view(_job("running")), "running"),
    ("a previewed job before its expiry", _view(_job("previewed", expires_at=LATER)), "previewed"),
    ("a previewed job past its expiry", _view(_job("previewed", expires_at=EARLIER)), "expired"),
    (
        "a previewed job with a confirm",
        _view(_job("previewed", expires_at=EARLIER), _decision("confirm")),
        "queued",
    ),
    (
        "a previewed job a person cancelled",
        _view(_job("previewed", expires_at=LATER), _decision("cancel")),
        "cancelled",
    ),
    (
        "a previewed job a newer dry run superseded",
        _view(_job("previewed", expires_at=LATER), _decision("cancel", reason="superseded")),
        "superseded",
    ),
    (
        "a confirmed job cancelled before the worker took it up",
        _view(_job("previewed"), _decision("confirm"), _decision("cancel")),
        "cancelled",
    ),
    ("a refused job, whatever follows", _view(_job("refused"), _decision("undo")), "refused"),
    ("a running job a person cancelled", _view(_job("running"), _decision("cancel")), "cancelling"),
    (
        "a running job of a removed source",
        _view(_job("running"), _decision("cancel", reason=aj.SOURCE_REMOVED)),
        "cancelled",
    ),
    (
        "a previewing job of a removed source",
        _view(_job("previewing"), _decision("cancel", reason=aj.SOURCE_REMOVED)),
        "cancelled",
    ),
    ("an undoing job a person cancelled", _view(_job("undoing"), _decision("cancel")), "undoing"),
    (
        "a done job with an undo never taken up",
        _view(_job("done"), _decision("undo")),
        "undo_queued",
    ),
    (
        "an undone job whose undo was taken up",
        _view(
            _job(
                "undone", checkpoint=_checkpoint(undo_of=(NOW - timedelta(minutes=30)).isoformat())
            ),
            _decision("undo", ago=timedelta(minutes=30)),
        ),
        "undone",
    ),
    (
        "an undone job with an undo newer than the one taken up",
        _view(
            _job("undone", checkpoint=_checkpoint(undo_of=(NOW - timedelta(hours=2)).isoformat())),
            _decision("undo", ago=timedelta(minutes=30)),
        ),
        "undo_queued",
    ),
    (
        "a done job with a pending undo of a removed source",
        _view(_job("done"), _decision("undo"), _decision("cancel", reason=aj.SOURCE_REMOVED)),
        "done",
    ),
    (
        "a cancelled job with a pending undo of a removed source",
        _view(_job("cancelled"), _decision("undo"), _decision("cancel", reason=aj.SOURCE_REMOVED)),
        "cancelled",
    ),
    (
        "an undo of a done job when its source is removed",
        _view(
            _job("undoing", checkpoint=_checkpoint(undo_from="done")),
            _decision("cancel", reason=aj.SOURCE_REMOVED),
        ),
        "done",
    ),
    (
        "an undo that names no ended state when its source is removed",
        _view(_job("undoing"), _decision("cancel", reason=aj.SOURCE_REMOVED)),
        "cancelled",
    ),
    ("a state a later build writes", _view(_job("paused_v9")), "paused_v9"),
    ("a stalled running job", _view(_job("running", moved=STALE)), "stalled"),
    ("a stalled state a later build writes", _view(_job("paused_v9", moved=STALE)), "stalled"),
    (
        "a stalled running job with a fresh undo dry run and cancel",
        _view(
            _job("running", moved=STALE),
            _decision("undo_preview"),
            _decision("cancel"),
        ),
        "stalled",
    ),
    (
        "a stale job row a fresh confirm moved",
        _view(_job("previewed", moved=STALE), _decision("confirm")),
        "queued",
    ),
    ("an ended job, however old", _view(_job("done", moved=STALE)), "done"),
]


@pytest.mark.parametrize(("view", "want"), [c[1:] for c in CASES], ids=[c[0] for c in CASES])
def test_the_effective_state(view: JobView, want: str) -> None:
    assert aj.effective_state(view, NOW) == want


def test_the_live_state_is_the_state_before_the_stall_rule() -> None:
    stalled = _view(_job("running", moved=STALE), _decision("cancel"))
    assert aj.live_state(stalled, NOW) == "cancelling"
    assert aj.effective_state(stalled, NOW) == "stalled"


def test_a_user_erasure_s_rewrite_of_a_finished_undo_keeps_the_job_undone() -> None:
    """Fails when the undo rule reads the decision's version or its name: the erasure
    rewrites the row with a new version and no `decided_by`, and keeps `created_at`."""
    taken = NOW - timedelta(minutes=30)
    job = _job("undone", checkpoint=_checkpoint(undo_of=taken.isoformat()))
    undo = _decision("undo", ago=timedelta(minutes=30))
    blanked = replace(undo, decided_by="")
    assert aj.effective_state(_view(job, blanked), NOW) == "undone"


def test_an_unreadable_undo_mark_counts_every_undo_as_pending() -> None:
    job = _job("done", checkpoint=_checkpoint(undo_of="not a time"))
    assert aj.effective_state(_view(job, _decision("undo")), NOW) == "undo_queued"
    assert not aj.undo_pending(_view(job))


def test_an_undo_dry_run_or_a_cancel_never_moves_a_job() -> None:
    job = _job("running", moved=STALE)
    view = _view(job, _decision("undo_preview"), _decision("cancel"))
    assert aj.last_change(view) == job.changed_at
    confirmed = _view(job, _decision("confirm", ago=timedelta(minutes=2)))
    assert aj.last_change(confirmed) == NOW - timedelta(minutes=2)


def test_the_open_states_are_the_active_ones_and_cancelling() -> None:
    assert aj.OPEN - aj.ACTIVE == {"cancelling"}
    assert aj.ACTIVE <= aj.KNOWN and aj.HOLDING <= aj.KNOWN and aj.STALLS <= aj.KNOWN
    assert aj.ENDED <= set(aj.JOB_STATES)
    assert set(aj.DECISION_KINDS) < set(aj.ROW_KINDS)


@pytest.mark.parametrize(
    ("state", "held"),
    [
        ("previewing", True),
        ("previewed", True),
        ("queued", True),
        ("running", True),
        ("cancelling", True),
        ("paused_v9", True),
        ("stalled", False),
        ("expired", False),
        ("superseded", False),
        ("refused", False),
        ("done", False),
        ("undo_queued", False),
        ("undoing", False),
        ("undone", False),
        ("cancelled", False),
        ("failed", False),
    ],
)
def test_which_states_hold_their_upload_parts(state: str, held: bool) -> None:
    assert aj.holds_parts(state) is held


def test_a_new_job_id_has_the_job_id_shape() -> None:
    ids = {aj.new_job_id() for _ in range(20)}
    assert len(ids) == 20 and all(aj.JOB_ID.fullmatch(i) for i in ids)


def _fleet(monkeypatch: pytest.MonkeyPatch, *versions: int, error: bool = False) -> None:
    async def read_live(ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        assert all_deployments
        if error:
            raise RuntimeError("unreachable")
        return [{"schema_version": v} for v in versions]

    monkeypatch.setattr(archive_import.ch, "get_client", lambda: object())
    monkeypatch.setattr(instances, "read_live", read_live)


@pytest.mark.parametrize(
    "fleet",
    [(aj.ARCHIVE_IMPORT_MIGRATION, aj.ARCHIVE_IMPORT_MIGRATION - 1), (), None],
    ids=["a replica one migration behind", "no live replica", "an unread fleet"],
)
def test_the_gate_refuses_until_every_live_replica_runs_the_migration(
    monkeypatch: pytest.MonkeyPatch, fleet: tuple[int, ...] | None
) -> None:
    _fleet(monkeypatch, *(fleet or ()), error=fleet is None)
    with pytest.raises(OverloadedError) as refused:
        asyncio.run(archive_import.require_fleet())
    assert refused.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert refused.value.message == machines.ROLLOUT_INCOMPLETE


def test_the_gate_passes_once_every_live_replica_runs_the_migration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fleet(monkeypatch, aj.ARCHIVE_IMPORT_MIGRATION, aj.ARCHIVE_IMPORT_MIGRATION + 3)
    asyncio.run(archive_import.require_fleet())
