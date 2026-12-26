"""The archive import jobs the dashboard's tests and the command line's show are the jobs the
server answers: each inspect entry of frontend/src/flows/archiveImport.fixture.json is what
`archive_import.view` makes of the job and decision rows beside it, at the fixture's
`now`."""

from __future__ import annotations

import json
from dataclasses import fields
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.app.archive_import import view
from server.knowledge.domain.archive_jobs import DecisionRow, JobRow, JobView

FIXTURE = json.loads(
    (
        Path(__file__).resolve().parents[2] / "frontend/src/flows/archiveImport.fixture.json"
    ).read_text(encoding="utf-8")
)
# Columns the table stores as JSON text, written in the fixture as objects.
_JSON_COLUMNS = frozenset({"preview", "counts", "checkpoint"})


def _row[T: (JobRow, DecisionRow)](cls: type[T], raw: dict[str, Any], **fixed: str) -> T:
    """A row as the store reads it: times aware, JSON columns as text, arrays as tuples."""
    values: dict[str, Any] = dict(fixed)
    for f in fields(cls):
        if f.name not in raw:
            continue
        value = raw[f.name]
        if "datetime" in str(f.type) and value is not None:
            value = datetime.fromisoformat(value)
        elif f.name in _JSON_COLUMNS:
            value = json.dumps(value, sort_keys=True)
        elif "tuple" in str(f.type):
            value = tuple(value)
        values[f.name] = value
    return cls(**values)


def _job_view(case: dict[str, Any]) -> JobView:
    scope = {
        "org": FIXTURE["org"],
        "namespace": FIXTURE["namespace"],
        "source_name": FIXTURE["source"],
        "source_id": FIXTURE["source_id"],
    }
    job = _row(JobRow, case["job"], **scope)
    decisions = {
        d["row_kind"]: _row(DecisionRow, d, job_id=job.job_id, **scope) for d in case["decisions"]
    }
    return JobView(job, decisions)


@pytest.mark.parametrize("case", sorted(FIXTURE["jobs"]))
def test_each_inspect_entry_is_what_the_server_answers_for_its_rows(case: str) -> None:
    entry = FIXTURE["jobs"][case]
    shown = view(_job_view(entry), datetime.fromisoformat(FIXTURE["now"]))
    assert shown.model_dump(mode="json") == entry["inspect"]


def test_the_fixture_holds_each_job_the_dashboard_shows() -> None:
    jobs = FIXTURE["jobs"]
    assert {j["inspect"]["state"] for j in jobs.values()} == {
        "previewed",
        "running",
        "done",
        "undone",
        "refused",
        "cancelled",
    }
    assert jobs["refused"]["inspect"]["error_reason"] == "too_many_members"
    assert jobs["done_undo_previewed"]["inspect"]["undo"]["preview_sha256"]
    erased = jobs["confirmer_erased"]["inspect"]
    assert erased["confirmed_at"] and erased["confirmed_by"] == ""
    # A job stopped while queued keeps its preview's counts. Its started_at, set by the
    # preview's walk, comes before its confirm, which tells the dashboard it wrote nothing;
    # an import's start moves it past the confirm.
    stopped = jobs["stopped_queued"]["inspect"]
    assert stopped["counts"]["documents"] == stopped["preview"]["documents"] > 0
    assert stopped["started_at"] < stopped["confirmed_at"]
    for case in ("running", "done_undo_previewed", "undone"):
        assert jobs[case]["inspect"]["started_at"] > jobs[case]["inspect"]["confirmed_at"], case
