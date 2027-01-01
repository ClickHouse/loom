"""Under the Postgres authority a SCIP batch whose run meets a store that cannot answer now
runs again later under a longer lease, until its last allowed run fails it; any other error
fails it at once (server/code/workers/scip_apply.py)."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.domain.index.scip_jobs import KIND
from server.code.store.index import pg_scip_jobs
from server.code.workers import scip_apply as w
from server.core import jobs, pg
from server.core.errors import BackendUnavailableError


class _Ended:
    """The renewals and failures the runs wrote."""

    def __init__(self) -> None:
        self.leases: list[float] = []
        self.failed: list[str] = []


@pytest.fixture
def ended(monkeypatch: pytest.MonkeyPatch) -> _Ended:
    seen = _Ended()

    @contextlib.asynccontextmanager
    async def renewed(job: jobs.Job, lease_s: float) -> AsyncIterator[jobs.Held]:
        yield jobs.Held(job)

    async def renew(job: jobs.Job, lease_s: float, **_: Any) -> jobs.Job:
        seen.leases.append(lease_s)
        return job

    async def fail(job: jobs.Job, error: str, *_: Any, **__: Any) -> bool:
        seen.failed.append(error)
        return True

    monkeypatch.setattr(jobs, "renewed", renewed)
    monkeypatch.setattr(jobs, "renew", renew)
    monkeypatch.setattr(pg_scip_jobs, "fail", fail)
    return seen


async def _run(
    monkeypatch: pytest.MonkeyPatch, error: Exception, runs: int
) -> w.CodeScipApplyResult:
    """One run of a batch claimed for the `runs`th time, whose apply raises `error` and left
    no rows its tier's key names."""

    async def apply_claimed(*_: Any) -> None:
        raise error

    monkeypatch.setattr(w, "_apply_claimed", apply_claimed)
    monkeypatch.setattr(w, "_named", AsyncMock(return_value=False))
    job = jobs.Job(
        org="o",
        id=uuid.uuid4(),
        kind=KIND,
        namespace="ns",
        payload={"batch_id": "b1", "total_parts": 1},
        attempts=runs,
        token=1,
        created_at=datetime.now(UTC),
        deadline=0.0,
    )
    result = w.CodeScipApplyResult()
    assert await w._apply_job(None, job, result, first=True, pass_ends=float("inf"))
    return result


@pytest.mark.parametrize(
    "error",
    [
        pg.PostgresUnavailableError("Postgres did not answer"),
        BackendUnavailableError("ClickHouse is unavailable"),
    ],
)
async def test_a_store_that_cannot_answer_runs_the_batch_again_under_a_longer_lease(
    monkeypatch: pytest.MonkeyPatch, ended: _Ended, error: Exception
) -> None:
    for runs in range(1, w._ATTEMPTS):
        result = await _run(monkeypatch, error, runs)
        assert result.batches_failed == 0
    assert ended.failed == []
    assert ended.leases == [w._LEASE_S * runs for runs in range(1, w._ATTEMPTS)]


async def test_the_last_allowed_run_fails_the_batch_with_the_stores_answer(
    monkeypatch: pytest.MonkeyPatch, ended: _Ended
) -> None:
    error = pg.PostgresUnavailableError("Postgres did not answer")
    result = await _run(monkeypatch, error, w._ATTEMPTS)
    assert result.batches_failed == 1 and ended.leases == []
    assert ended.failed == ["POSTGRES_UNAVAILABLE: Postgres did not answer"]


async def test_an_error_of_the_batch_fails_it_at_its_first_run(
    monkeypatch: pytest.MonkeyPatch, ended: _Ended
) -> None:
    result = await _run(monkeypatch, ValueError("corrupt delta"), 1)
    assert result.batches_failed == 1 and ended.leases == []
    assert ended.failed == ["ValueError"]
