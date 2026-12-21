"""Under the Postgres authority the apply of a shipped index writes through a code store
whose every ClickHouse insert and statement is sent under the run's lease, renewed for
it (`pg_paths_jobs._index_store`), while its reads take no lease; and the job's store
answers the apply's batch reads from the job, its parts by the hash each recorded
(server/code/store/index/pg_paths_jobs.py)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.app.index import paths_apply as apply
from server.code.store.index import pg_paths_jobs, pg_scip_jobs
from server.core import jobs
from tests.unit import code_paths_kit as kit

ORG, NS = kit.ORG, kit.NS
BATCH = "00000000-0000-0000-0000-000000000001"


class _Client:
    """Records each call and whether it ran inside the lease."""

    def __init__(self) -> None:
        self.inside = False
        self.calls: list[tuple[str, bool]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.calls.append((f"insert {table}", self.inside))

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        self.calls.append(("execute", self.inside))

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        self.calls.append(("query_one", self.inside))
        return {"v": 1} if "max(version)" in sql else None


class _Embedder:
    model_name = kit.MODEL


async def _nothing(*_: Any, **__: Any) -> None:
    return None


async def _not_erased(*_: Any, **__: Any) -> bool:
    return False


def _job(**payload: Any) -> jobs.Job:
    return jobs.Job(
        org=ORG,
        id=pg_paths_jobs.job_id(pg_paths_jobs.KIND, BATCH, NS),
        kind=pg_paths_jobs.KIND,
        namespace=NS,
        payload={"batch_id": BATCH, **payload},
        attempts=1,
        token=1,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        deadline=0.0,
    )


def test_every_write_goes_under_the_lease_and_no_read_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client()
    leases = 0

    @contextlib.asynccontextmanager
    async def leased() -> AsyncIterator[None]:
        nonlocal leases
        leases += 1
        client.inside = True
        try:
            yield
        finally:
            client.inside = False

    monkeypatch.setattr(pg_paths_jobs, "get_client", lambda: client)
    store = pg_paths_jobs._index_store(leased)

    async def run() -> None:
        await store.set_state(ORG, NS, "git_head", "c" * 40)
        await store.insert_rows("code_index_state_extra", [{"org": ORG}])
        await store._ch.execute("SELECT 1")
        assert await store.get_state(ORG, NS, "git_head") == ""

    asyncio.run(run())
    assert ("insert loom.code_index_state", True) in client.calls
    assert ("insert loom.code_index_state_extra", True) in client.calls
    assert ("execute", True) in client.calls
    assert all(not inside for call, inside in client.calls if call == "query_one")
    assert leases == 3  # a lease of its own for each write


def test_the_job_store_reads_no_other_namespaces_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg_paths_jobs, "get_client", _Client)
    store = pg_paths_jobs.JobBatches(jobs.Held(_job()), 60)
    with pytest.raises(ValueError):
        asyncio.run(store.pending_paths_batches(ORG, "code-y"))


async def test_the_apply_reads_the_part_its_job_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """No part lease guards an upload under the Postgres authority, so ClickHouse can hold
    two rows of one part number: the one the job recorded the hash of, and a later upload
    of other content, which the job refused. The apply reads the recorded one."""
    store = kit.MemoryStore()
    cfg = kit.entry()
    taken = kit.snapshot("src/a.py", ("f", "def f():\n    return 1\n"))
    head, payloads = kit.parts([taken], cfg=cfg)
    store.stage(BATCH, head, payloads)
    _, others = kit.parts([kit.snapshot("src/a.py", ("g", "def g():\n    return 2\n"))], cfg=cfg)
    recorded = store.parts[(ORG, NS, BATCH)][0]
    rows = [  # oldest first: the recorded row, then the refused upload's
        {"seq": 0, "payload": recorded[0], "payload_hash": recorded[1]},
        {
            "seq": 0,
            "payload": others[0],
            "payload_hash": hashlib.sha256(others[0].encode()).hexdigest(),
        },
    ]

    class _Parts:
        """code_paths_parts with both rows; every other read and write is the store's."""

        def __getattr__(self, name: str) -> Any:
            return getattr(store, name)

        async def paths_parts_named(
            self, org: str, ns: str, batch_id: str, parts: dict[int, str]
        ) -> list[dict[str, Any]]:
            return [r for r in rows if parts.get(r["seq"]) == r["payload_hash"]]

    async def recorded_parts(job: jobs.Job) -> dict[int, pg_scip_jobs.Recorded]:
        return {0: pg_scip_jobs.Recorded(recorded[1], len(recorded[0]), None)}

    async def save(job: jobs.Job, payload: Any, **_: Any) -> jobs.Job:
        return job

    monkeypatch.setattr(pg_paths_jobs, "_index_store", lambda leased: _Parts())
    monkeypatch.setattr(pg_scip_jobs, "recorded_parts", recorded_parts)
    monkeypatch.setattr(jobs, "save", save)
    monkeypatch.setattr(apply, "bootstrap_embedder", lambda: None)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", _Embedder)
    monkeypatch.setattr("server.code.app.index.repo_registry.refresh_db_repos", _nothing)
    monkeypatch.setattr("server.code.app.index.erasing.being_erased", _not_erased)
    monkeypatch.setattr(apply, "repo_for_namespace", lambda org, ns: cfg)

    jobs_store = pg_paths_jobs.JobBatches(jobs.Held(_job(parts_in="clickhouse")), 60)
    batch = store.batch(BATCH)
    outcome = await apply.apply_batch(jobs_store, cfg, batch, stop_after=float("inf"))
    assert outcome == "applied" and jobs_store.ended == ("applied", "")
    assert [r["name"] for r in store.live("code_symbols", ORG, NS)] == ["f"]
