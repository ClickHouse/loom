"""A namespace erasure's `media_jobs.cut` counts the scope's open audio and video jobs, in
the store that holds the jobs, before the first step that deletes them, so its count is
how many transcriptions the erasure cut or kept from starting. It changes nothing. A job
row a run saves back after the delete is residue of the job store's census key, which runs
the deleting step again: the saga fails closed. CH-free."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import pg
from server.erasure.app import saga_steps
from server.erasure.app.saga_steps import NAMESPACE_STEPS, authority_steps
from server.erasure.store import census, steps_memory, steps_pg
from server.settings import settings

MIRROR = "acl-" + "0" * 24


@pytest.mark.parametrize(
    ("authority", "deletes_jobs"),
    [("postgres", "pg_knowledge.delete"), ("clickhouse", "documents.tombstone")],
)
def test_the_count_runs_after_the_sources_stop_and_before_the_jobs_are_deleted(
    monkeypatch: pytest.MonkeyPatch, authority: str, deletes_jobs: str
) -> None:
    """Fails when the step moves past the delete, where it would always count 0."""
    monkeypatch.setattr(settings, "storage_authority", authority)
    names = [name for name, _ in authority_steps(NAMESPACE_STEPS)]
    at = names.index("media_jobs.cut")
    assert names[at - 1] == "knowledge_sources.retire"
    assert at < names.index(deletes_jobs)
    assert at < names.index("documents.tombstone")


@pytest.mark.parametrize("postgres", [True, False])
def test_the_count_reads_the_store_that_holds_the_jobs(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    asked: list[tuple[str, str, list[str]]] = []

    async def from_pg(org: str, names: list[str]) -> int:
        asked.append(("pg", org, names))
        return 2

    async def from_ch(org: str, names: list[str], **_: Any) -> int:
        asked.append(("ch", org, names))
        return 3

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(steps_pg, "open_media_jobs", from_pg)
    monkeypatch.setattr(steps_memory, "open_media_jobs", from_ch)
    n = asyncio.run(saga_steps._step_count_media_jobs_by_ns("acme", ["team", MIRROR]))
    store, count = ("pg", 2) if postgres else ("ch", 3)
    assert (n, asked) == (count, [(store, "acme", ["team", MIRROR])])


class _Recorder:
    def __init__(self, n: int) -> None:
        self.n = n
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return {"n": self.n}


def test_the_clickhouse_count_is_of_the_scopes_open_audio_and_video_jobs() -> None:
    ch = _Recorder(1)
    assert asyncio.run(steps_memory.open_media_jobs("acme", ["team", MIRROR], ch=ch)) == 1
    ((sql, params),) = ch.sent
    assert "loom.knowledge_ingestions FINAL" in sql and "INTERVAL 30 DAY" in sql
    assert params["org"] == "acme" and params["ns"] == ["team", MIRROR]
    assert sorted(params["open"]) == ["pending", "processing"]
    assert sorted(params["media"]) == ["audio", "video"]


def test_the_postgres_count_names_no_row_postgres_cannot_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchval(sql: str, *args: Any) -> int:
        sent.append((sql, args))
        return 4

    monkeypatch.setattr(pg, "fetchval", fetchval)
    assert asyncio.run(steps_pg.open_media_jobs("acme", ["team", "bad\x00name"])) == 4
    ((sql, args),) = sent
    assert "loom.knowledge_jobs" in sql and "state IN ('pending', 'processing')" in sql
    assert args == ("acme", ["team"], ["audio", "video"])
    assert asyncio.run(steps_pg.open_media_jobs("acme", ["bad\x00name"])) == 0
    assert len(sent) == 1


@pytest.mark.parametrize(
    ("residue", "step"),
    [
        ({"loom.knowledge_ingestions": 1}, "documents.tombstone"),
        ({"pg:loom.knowledge_jobs": 1}, "pg_knowledge.delete"),
    ],
)
def test_a_job_row_saved_back_after_the_delete_runs_the_deleting_step_again(
    monkeypatch: pytest.MonkeyPatch, residue: dict[str, int], step: str
) -> None:
    """A running call's heartbeat that lands after the delete: the census finds the row,
    the saga does not complete, and its next run deletes the row again; the call's watch
    then reads its job gone."""
    monkeypatch.setattr(pg, "enabled", lambda: step.startswith("pg_"))
    assert step in census.steps_to_reopen(residue, "namespace")
    assert "media_jobs.cut" not in census.steps_to_reopen(residue, "namespace")

    async def found(org: str, scope_type: str, scope_value: Any, **_: Any) -> dict[str, int]:
        return dict(residue)

    monkeypatch.setattr(census, "residue_census", found)
    with pytest.raises(saga_steps.ErasureResidueError):
        asyncio.run(saga_steps._step_verify_residue("acme", "namespace", "team", {}))
