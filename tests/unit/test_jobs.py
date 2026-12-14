"""The jobs module's own logic (server/core/jobs.py) and its place in erasure: a payload's
index rows, the `pg_cell_jobs.delete` step's order and its two transactions around the wait,
and no such step in a ClickHouse-only saga. The statements run against Postgres in
tests/integration/test_jobs_pg.py."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest

from server.core import jobs, pg
from server.erasure.app import saga_steps
from server.erasure.store import steps_pg

MEMORY_ID = UUID("00000000-0000-4000-8000-0000000000ab")


def test_a_payload_is_indexed_by_its_users_and_its_memories() -> None:
    payload = {
        "users": {"u2": "x", "u1": "y"},
        "memories": {"ns": {"u3": {str(MEMORY_ID).upper(): "text"}}},
        "step": 1,
    }
    index = jobs._indexed(payload)
    # The id spelled as a redaction matches it.
    assert index.payload == {**payload, "memories": {"ns": {"u3": {str(MEMORY_ID): "text"}}}}
    assert index.users == ["u1", "u2"]
    assert (index.memory_namespaces, index.memory_users, index.memory_ids) == (
        ["ns"],
        ["u3"],
        [MEMORY_ID],
    )
    assert jobs._indexed({"step": 1}) == jobs._Indexed({"step": 1}, [], [], [], [])


@pytest.mark.parametrize(
    "payload",
    [
        {"users": ["u1"]},
        {"users": []},
        {"users": None},
        {"memories": []},
        {"memories": {"ns": [str(MEMORY_ID)]}},
        {"memories": {"ns": {str(MEMORY_ID): "text"}}},
        {"memories": {"ns": {"u1": [str(MEMORY_ID)]}}},
        {"memories": {"ns": {"u1": {"not-a-uuid": "text"}}}},
        # One memory under two users: a redaction would scrub one copy only.
        {"memories": {"ns": {"u1": {str(MEMORY_ID): "a"}, "u2": {str(MEMORY_ID): "b"}}}},
    ],
)
def test_a_payload_of_another_shape_is_refused(payload: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        jobs._indexed(payload)


def test_the_finished_sweep_refuses_an_unfinished_state() -> None:
    """A ready or running job has no `finished_at`: `sweep_enqueued` reaches it."""
    with pytest.raises(ValueError):
        asyncio.run(jobs.sweep("k", 60, limit=1, states=("done", "ready")))


@pytest.mark.parametrize("steps", [saga_steps.USER_STEPS, saga_steps.NAMESPACE_STEPS])
def test_the_jobs_step_runs_under_postgres_only_before_the_clickhouse_steps(
    steps: tuple[tuple[str, Any], ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [s[0] for s in steps]
    assert names.index("pg_knowledge.delete") < names.index("pg_cell_jobs.delete")
    assert names.index("pg_cell_jobs.delete") < names.index("memory.tombstone")
    assert "pg_cell_jobs.delete" in saga_steps.PG_ONLY_STEPS
    assert steps_pg.PG_CENSUS["pg:loom.jobs"] == "pg_cell_jobs.delete"
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert "pg_cell_jobs.delete" in [s[0] for s in saga_steps.authority_steps(steps)]
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert "pg_cell_jobs.delete" not in [s[0] for s in saga_steps.authority_steps(steps)]


def _record(monkeypatch: pytest.MonkeyPatch, fenced: jobs.Fenced) -> list[Any]:
    """Each transaction, fence, wait, erase and step mark of a `pg_cell_jobs.delete` run."""
    done: list[Any] = []

    class _Conn:
        def transaction(self) -> contextlib.nullcontext[None]:
            return contextlib.nullcontext()

    @contextlib.asynccontextmanager
    async def _dedicated(**_: Any) -> AsyncIterator[_Conn]:
        done.append("begin")
        yield _Conn()
        done.append("commit")

    async def _fence(conn: Any, org: str, scope: Any) -> jobs.Fenced:
        done.append(("fence", scope))
        return fenced

    async def _wait(leases: list[float]) -> None:
        done.append(("wait", leases))

    async def _erase(conn: Any, org: str, got: jobs.Fenced, **scope: Any) -> int:
        assert got is fenced
        done.append(("erase", scope))
        return 3

    async def _mark(conn: Any, org: str) -> None:
        done.append("mark")

    monkeypatch.setattr(pg, "dedicated", _dedicated)
    monkeypatch.setattr(pg, "wait_out", _wait)
    monkeypatch.setattr(jobs, "fence_user", _fence)
    monkeypatch.setattr(jobs, "fence_namespaces", _fence)
    monkeypatch.setattr(jobs, "erase_fenced", _erase)
    monkeypatch.setattr(steps_pg, "_mark_step", _mark)
    return done


def test_the_step_fences_waits_out_the_runs_then_erases_and_marks_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fence commits before the wait, and the step is marked only in the transaction
    that erases: a run of the step after a crash between the two fences and waits again."""
    fenced = jobs.Fenced(dropped=[UUID(int=1)], kept=[UUID(int=2)], leases=[12.5])
    done = _record(monkeypatch, fenced)
    assert asyncio.run(steps_pg.delete_pg_cell_jobs_by_user("o", "u1")) == 3
    assert done == [
        "begin",
        ("fence", "u1"),
        "commit",
        ("wait", [12.5]),
        "begin",
        ("erase", {"namespaces": None, "user_id": "u1"}),
        "mark",
        "commit",
    ]
    done.clear()
    assert asyncio.run(steps_pg.delete_pg_cell_jobs_by_namespace("o", ["b", "a", "b"])) == 3
    assert done[1] == ("fence", ["a", "b"])
    assert done[5] == ("erase", {"namespaces": ["a", "b"], "user_id": None})
