"""The apply of a shipped index under the Postgres authority, on a database of the test's
own (LOOM_PG_DSN), with the ClickHouse side in memory (tests/unit/code_paths_kit.py): the
apply claims the namespace's oldest due `code_paths` job among the namespaces of its pod's
shard group, writes each round under its renewed lease, saves its cursor in the job, hands
the job back at the budget, at a wait or before the pass's deadline, and fails it when
overtaken or lost three times; an erasure's fence stops it; the backlog counts the jobs
ready to apply alone, of the orgs that can take them
(server/code/workers/paths_apply.py, server/code/store/index/pg_paths_jobs.py)."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_paths import CodePathsIngestInput, CodePathsStatusInput
from server.code.app import paths_ingest
from server.code.app.index import erasing
from server.code.app.index import paths_apply as apply
from server.code.domain.index import path_snapshot as fmt
from server.code.domain.index import paths_jobs, repos, scip_jobs
from server.code.store.index import pg_paths_jobs
from server.code.workers import paths_apply as worker
from server.core import jobs, leases, org_registry, pg, rmt_carry
from server.llm import customer
from server.settings import settings
from server.workers import leader
from tests.integration._pg_database import own_database
from tests.unit import code_paths_kit as kit

pytestmark = pytest.mark.asyncio

ORG, NS, MODEL = kit.ORG, kit.NS, kit.MODEL
A, B = "a" * 40, "b" * 40
KIND = paths_jobs.KIND
# What an upload leaves in a job's payload (tests/integration/test_code_paths_jobs_pg.py).
UPLOADED = {
    "batch_id",
    "commit_sha",
    "base_sha",
    "complete",
    "total_parts",
    "parts_in",
    "received",
    "bytes",
    "touched",
}


class _Embedder:
    model_name = MODEL

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [[float(len(t)), 0.5] for t in texts]


class _Clock:
    """`time` for the worker and the apply: `monotonic` reads 0 for `checks` reads and is
    past every budget after."""

    def __init__(self) -> None:
        self.left = float("inf")

    def monotonic(self) -> float:
        self.left -= 1
        return 0.0 if self.left >= 0 else 1e12

    def time(self) -> float:
        return time.time()

    def allow(self, checks: float) -> None:
        self.left = checks


class _Leased:
    """The in-memory index as a job's apply writes it: each write sent under the lease
    the run renewed for it, whose end is recorded."""

    def __init__(
        self, env: SimpleNamespace, leased: Callable[[], AbstractAsyncContextManager[None]]
    ) -> None:
        self._env, self._leased = env, leased

    def __getattr__(self, name: str) -> Any:
        return getattr(self._env.store, name)

    async def _write(self, name: str, *args: Any, **kwargs: Any) -> Any:
        async with self._leased():
            self._env.lease_ends.append(rmt_carry.lease_writes_end())
            return await getattr(self._env.store, name)(*args, **kwargs)

    async def insert_rows(self, *args: Any, **kwargs: Any) -> None:
        await self._write("insert_rows", *args, **kwargs)

    async def set_state(self, *args: Any, **kwargs: Any) -> None:
        await self._write("set_state", *args, **kwargs)

    async def refresh_table_counts(self, *args: Any, **kwargs: Any) -> Any:
        return await self._write("refresh_table_counts", *args, **kwargs)

    async def refresh_coverage(self, *args: Any, **kwargs: Any) -> Any:
        return await self._write("refresh_coverage", *args, **kwargs)


@pytest.fixture
async def env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SimpleNamespace]:
    """acme/code-x, an entry another instance indexes, under the Postgres authority: no
    namespace is being erased unless `erased` names it, no org is switched off unless
    `switched_off` names it, the process is no workers pod, and every lease taken from
    the lease store is recorded."""
    entries = [{"org": ORG, "namespace": NS, "repo": "acme/x", "indexer": "external"}]
    for name, value in {
        "code_intel_enabled": True,
        "code_self_service_enabled": False,
        "code_repos_json": json.dumps(entries),
        "code_repo": "",
        "code_paths_apply_enabled": True,
        "storage_authority": "postgres",
    }.items():
        monkeypatch.setattr(settings, name, value)
    env = SimpleNamespace(
        store=kit.MemoryStore(),
        erased=set(),
        switched_off=set(),
        leases=[],
        lease_ends=[],
        clock=_Clock(),
    )

    async def reaching(org: str, ns: str, since: int | None = None) -> list[dict[str, Any]]:
        return [{"erasure_id": "e1"}] if (org, ns) in env.erased else []

    async def switched_off_orgs() -> frozenset[str]:
        return frozenset(env.switched_off)

    async def nothing(*args: Any, **kw: Any) -> None:
        return None

    async def work_refused() -> list[str]:
        return []

    holding = leases.holding

    @asynccontextmanager
    async def recorded(name: str, **kw: Any) -> AsyncIterator[Any]:
        env.leases.append(name)
        async with holding(name, **kw) as held:
            yield held

    monkeypatch.setattr(erasing, "reaching", reaching)
    monkeypatch.setattr(leases, "holding", recorded)
    monkeypatch.setattr(customer, "switched_off_orgs", switched_off_orgs)
    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(worker, "ensure_registered", nothing)
    monkeypatch.setattr("server.code.app.index.repo_registry.refresh_db_repos", nothing)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: _Embedder())
    monkeypatch.setattr(apply, "bootstrap_embedder", lambda: None)
    monkeypatch.setattr(paths_ingest, "CodeRepo", lambda: env.store)
    monkeypatch.setattr(worker, "CodeRepo", lambda: env.store)
    monkeypatch.setattr(pg_paths_jobs, "_index_store", lambda leased: _Leased(env, leased))
    monkeypatch.setattr(worker, "_served_after", None)
    monkeypatch.setattr(worker, "time", env.clock)
    monkeypatch.setattr(apply, "time", env.clock)
    monkeypatch.setattr(leader, "runs_shards", lambda: False)
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        try:
            yield env
        finally:
            await pg.close_pool()


def _id(n: int) -> str:
    return str(uuid.UUID(int=n))


def _job_id(batch: str) -> uuid.UUID:
    return scip_jobs.job_id(KIND, batch, NS)


def _cfg() -> Any:
    cfg = repos.repo_for_namespace(ORG, NS)
    assert cfg is not None
    return cfg


def _records(n: int, commit: str = kit.COMMIT) -> list[fmt.PathSnapshot]:
    return [
        kit.snapshot(f"src/f{i}.py", (f"f{i}", f"def f{i}():\n    return {i}\n"), commit=commit)
        for i in range(n)
    ]


def _shipment(records: list[fmt.PathSnapshot], **overrides: Any) -> tuple[Any, list[str]]:
    return kit.parts(records, cfg=_cfg(), **overrides)


async def _upload(batch: str, seq: int, head: Any, payloads: list[str]) -> Any:
    return await paths_ingest.handle_code_paths_ingest(
        CodePathsIngestInput(
            org=ORG,
            namespace=NS,
            batch_id=batch,
            seq=seq,
            payload=payloads[seq],
            header=head if seq == 0 else None,
        )
    )


async def _ship(batch: str, records: list[fmt.PathSnapshot], **overrides: Any) -> Any:
    """Upload every part of a shipment of `records`; its header."""
    head, payloads = _shipment(records, **overrides)
    for seq in range(len(payloads)):
        await _upload(batch, seq, head, payloads)
    return head


async def _job(batch: str) -> Any:
    return await pg.fetchrow(
        "SELECT *, lease_until::text AS due FROM loom.jobs WHERE org = $1 AND id = $2",
        ORG,
        _job_id(batch),
    )


async def _status(batch: str) -> Any:
    return await paths_ingest.handle_code_paths_status(
        CodePathsStatusInput(org=ORG, namespace=NS, batch_id=batch)
    )


async def _pass(env: SimpleNamespace, checks: float = float("inf")) -> Any:
    env.clock.allow(checks)
    result = worker.CodePathsApplyResult()
    await worker._run(result)
    return result


async def _due_now(*batches: str) -> None:
    await pg.execute(
        "UPDATE loom.jobs SET lease_until = now() WHERE id = ANY($1)",
        [_job_id(b) for b in batches],
    )


async def test_the_apply_takes_the_job_writes_under_its_lease_and_completes_it(
    env: SimpleNamespace,
) -> None:
    batch = _id(9)
    await _ship(batch, _records(3))
    result = await _pass(env)
    assert (result.batches_applied, result.batches_failed, result.paths) == (1, 0, 3)
    job = await _job(batch)
    assert job["state"] == "done" and job["payload"]["cursor"]
    assert job["payload"]["paths_applied"] == 3
    assert set(job["payload"]) == UPLOADED | {"cursor", "paths_applied"}
    assert env.lease_ends and all(end is not None for end in env.lease_ends)
    assert len(env.store.live("code_files", ORG, NS)) == 3
    assert env.store.state_of(ORG, NS)["git_head"][0] == kit.COMMIT
    status = await _status(batch)
    assert (status.status, status.paths_applied) == ("applied", 3) and status.applied_at
    assert status.settings == fmt.row_settings()  # what a delta must match
    assert env.leases == []  # the job's claim, no lease of the lease store


async def test_one_apply_per_namespace_and_the_oldest_due_first(env: SimpleNamespace) -> None:
    first, second = _id(20), _id(21)
    await _ship(first, _records(1))
    await _ship(second, _records(2))
    _, taken = await jobs.claim(KIND, limit=2, lease_s=60)
    assert [j.id for j in taken] == [_job_id(first)]
    assert (await jobs.claim(KIND, limit=2, lease_s=60))[1] == []


async def test_a_pod_claims_the_jobs_of_its_shard_groups_namespaces_alone(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch = _id(40)
    await _ship(batch, _records(1))
    monkeypatch.setattr(leader, "runs_shards", lambda: True)
    monkeypatch.setattr(settings, "code_shard_group_namespaces", json.dumps({"heavy": [NS]}))
    monkeypatch.setattr(settings, "code_shard_group", "")  # a default-group pod
    result = await _pass(env)
    assert result.batches_applied == 0 and (await _job(batch))["state"] == "ready"
    monkeypatch.setattr(settings, "code_shard_group", "heavy")
    assert (await _pass(env)).batches_applied == 1
    assert (await _job(batch))["state"] == "done"


async def test_a_first_index_cut_into_passes_completes_and_a_hand_back_is_not_counted(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    batch = _id(22)
    await _ship(batch, _records(5))
    passes = 0
    while (job := await _job(batch))["state"] != "done":
        passes += 1
        assert passes <= 6
        # the start of the pass, its first claim and one round; once every record is
        # applied, a whole budget for the list of live paths and the entry's state
        applied = int(job["payload"].get("paths_applied") or 0)
        result = await _pass(env, checks=3 if applied < 5 else float("inf"))
        job = await _job(batch)
        assert job["attempts"] - int(job["payload"].get("handed_back") or 0) <= 1
        if job["state"] == "ready":
            assert result.partial and job["payload"]["cursor"]
            assert job["lease_until"] <= await pg.fetchval("SELECT now()")  # due at once
    assert passes == 6
    assert len(env.store.live("code_files", ORG, NS)) == 5


@pytest.mark.parametrize("wait", ["erased", "switched_off", "refused"])
async def test_a_run_that_waits_hands_the_job_back_for_a_pass_interval(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, wait: str
) -> None:
    batch = _id(23)
    await _ship(batch, _records(2))
    if wait == "erased":
        env.erased.add((ORG, NS))
    elif wait == "switched_off":
        env.switched_off.add(ORG)
    else:
        monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: False)
    result = await _pass(env)
    assert result.batches_applied == result.batches_failed == 0
    job = await _job(batch)
    assert (job["state"], job["payload"]["handed_back"], job["attempts"]) == ("ready", 1, 1)
    assert "cursor" not in job["payload"] and job["last_error"]
    left = await pg.fetchval("SELECT extract(epoch FROM $1 - now())", job["lease_until"])
    assert 50 < left <= 60
    assert env.store.inserts == []


async def test_a_job_whose_runs_stopped_three_times_is_failed(env: SimpleNamespace) -> None:
    batch = _id(24)
    await _ship(batch, _records(2))
    await pg.execute("UPDATE loom.jobs SET attempts = 3 WHERE id = $1", _job_id(batch))
    result = await _pass(env)
    assert result.batches_failed == 1
    status = await _status(batch)
    assert status.status == "failed"
    assert status.error == f"VALIDATION_FAILED: {worker._STOPPED}"


@pytest.mark.parametrize("call", ["renew", "save"])
async def test_a_run_postgres_does_not_answer_hands_the_job_back(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    # A failover or a busy pool during a renewal before a write, or a round's save, is not
    # the batch's fault: the job is handed back at its cursor, and applies on its next run.
    batch = _id(45)
    await _ship(batch, _records(2))
    real = getattr(jobs, call)
    failed: list[str] = []

    async def once_unanswered(*args: Any, **kwargs: Any) -> Any:
        if not failed:
            failed.append(call)
            raise pg.PostgresUnavailableError("probe: failover")
        return await real(*args, **kwargs)

    monkeypatch.setattr(jobs, call, once_unanswered)
    result = await _pass(env)
    assert failed == [call] and result.batches_failed == 0
    job = await _job(batch)
    assert (job["state"], job["payload"]["handed_back"]) == ("ready", 1)
    assert (await _status(batch)).status == "pending"
    await _due_now(batch)
    assert (await _pass(env)).batches_applied == 1


@pytest.mark.parametrize("case", ["unowned", "overtaken", "stopped"])
async def test_an_org_suspended_after_the_claim_has_its_job_handed_back_not_failed(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    batch, later = _id(46), _id(47)
    if case == "overtaken":
        head, payloads = _shipment(_records(30), part_chars=256)
        await _upload(batch, 0, head, payloads)  # a part short
        await _ship(later, _records(2))
        assert (await _pass(env)).batches_applied == 1
        for seq in range(1, len(payloads)):
            await _upload(batch, seq, head, payloads)
    else:
        await _ship(batch, _records(2))
    if case == "unowned":  # the entry is indexed here now
        local = [{"org": ORG, "namespace": NS, "repo": "acme/x"}]
        monkeypatch.setattr(settings, "code_repos_json", json.dumps(local))
    if case == "stopped":
        await pg.execute("UPDATE loom.jobs SET attempts = 3 WHERE id = $1", _job_id(batch))
    # the org takes work when the run starts (not at all for "stopped") and is suspended
    # once the run has read what it would fail the job for
    asked: list[bool] = []

    def takes_work(org: str, refused: Any) -> bool:
        asked.append(len(asked) < (0 if case == "stopped" else 1))
        return asked[-1]

    monkeypatch.setattr(org_registry, "takes_work", takes_work)
    result = await _pass(env)
    expected = [False] if case == "stopped" else [True, False]
    assert result.batches_failed == 0 and asked[: len(expected)] == expected
    job = await _job(batch)
    assert job["state"] == "ready" and job["last_error"] == worker._NO_WORK
    assert (await _status(batch)).status == "pending"


async def test_an_overtaken_batch_is_failed(env: SimpleNamespace) -> None:
    older, younger = _id(25), _id(26)
    head, payloads = _shipment(_records(30), part_chars=256)
    await _upload(older, 0, head, payloads)  # a part short
    await _ship(younger, _records(2))
    assert (await _pass(env)).batches_applied == 1
    for seq in range(1, len(payloads)):
        await _upload(older, seq, head, payloads)
    result = await _pass(env)
    assert result.batches_failed == 1
    status = await _status(older)
    assert (status.status, status.error) == ("failed", worker._OVERTAKEN)


async def test_a_delta_off_its_base_waits_while_an_older_batch_is_ready(
    env: SimpleNamespace,
) -> None:
    snapshot, delta = _id(27), _id(28)
    await _ship(snapshot, _records(1, commit=A), commit_sha=A)
    await _ship(delta, _records(1, commit=B), commit_sha=B, base_sha=A)
    # the snapshot was handed back with a wait: ready, due in half a minute
    await pg.execute(
        "UPDATE loom.jobs SET lease_until = now() + interval '30 seconds' WHERE id = $1",
        _job_id(snapshot),
    )
    result = await _pass(env)
    assert result.batches_applied == result.batches_failed == 0
    waiting, ready = await _job(delta), await _job(snapshot)
    assert waiting["state"] == "ready" and waiting["payload"]["handed_back"] == 1
    assert "cursor" not in waiting["payload"]  # refused before the take
    assert abs((waiting["lease_until"] - ready["lease_until"]).total_seconds()) < 2
    await _due_now(snapshot, delta)
    result = await _pass(env)
    assert result.batches_applied == 2
    assert env.store.state_of(ORG, NS)["git_head"][0] == B


async def test_the_cursor_is_saved_under_the_token(env: SimpleNamespace) -> None:
    batch = _id(29)
    await _ship(batch, _records(2))
    (job,) = (await jobs.claim(KIND, limit=1, lease_s=60))[1]
    store = pg_paths_jobs.JobBatches(jobs.Held(job), 60)
    row = await store.batch()
    assert row["cursor"] == "" and row["header"] and row["created_at"]
    await store.write_paths_batch(row, cursor=apply._START)
    assert (await _job(batch))["payload"]["cursor"] == apply._START
    await pg.execute("UPDATE loom.jobs SET token = token + 1 WHERE id = $1", job.id)
    with pytest.raises(jobs.JobLost):
        await store.write_paths_batch(row, cursor="1" + apply._START[1:], paths_applied=1)
    assert (await _job(batch))["payload"]["cursor"] == apply._START


async def test_an_erasure_fences_a_running_apply(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    batch = _id(30)
    await _ship(batch, _records(3))
    one_round = apply._apply_round
    fenced: list[float] = []

    async def fenced_after(run: Any, records: Any) -> None:
        await one_round(run, records)
        async with pg.transaction() as conn:
            fenced.extend((await jobs.fence_namespaces(conn, ORG, [NS])).leases)

    monkeypatch.setattr(apply, "_apply_round", fenced_after)
    result = await _pass(env)
    assert result.batches_applied == result.batches_failed == 0
    assert fenced and min(fenced) > 100  # the run's lease, which the erasure waits out
    assert (await _job(batch))["state"] == "cancelled"
    assert len(env.store.live("code_files", ORG, NS)) == 1  # no write after the fence


async def test_the_backlog_counts_the_jobs_ready_to_apply_from_their_last_part(
    env: SimpleNamespace,
) -> None:
    """A job still uploading, or one its sender left, is not ready to apply: neither
    counts, and the lag runs from the last part of the oldest job that does."""
    uploading, left, ready = _id(50), _id(51), _id(52)
    head, payloads = _shipment(_records(30), part_chars=256)
    await _upload(uploading, 0, head, payloads)
    await _upload(left, 0, head, payloads)
    await pg.execute(
        "UPDATE loom.jobs SET created_at = now() - interval '2 hours', payload = payload"
        " || jsonb_build_object('touched', now() - interval '2 hours') WHERE id = $1",
        _job_id(left),
    )
    assert await pg_paths_jobs.backlog(10, []) == (0, None)
    await _ship(ready, _records(1))
    # started long ago, its last part 100 s ago: the upload's own time is not lag
    await pg.execute(
        "UPDATE loom.jobs SET created_at = now() - interval '1 hour', payload = payload"
        " || jsonb_build_object('touched', now() - interval '100 seconds') WHERE id = $1",
        _job_id(ready),
    )
    pending, oldest = await pg_paths_jobs.backlog(10, [])
    assert pending == 1 and oldest is not None and 100 <= oldest < 160
    assert (await pg_paths_jobs.backlog(0, []))[0] == 1  # counted to the cap and one past it
    # an org left out (one that takes no work, or has its model calls switched off), and
    # a deleted org, have none counted
    assert await pg_paths_jobs.backlog(10, [ORG]) == (0, None)
    await pg.execute(
        "INSERT INTO loom.orgs (org, state, change_seq) VALUES ($1, 'deleted', 1)", ORG
    )
    assert await pg_paths_jobs.backlog(10, []) == (0, None)
    await pg.execute("DELETE FROM loom.orgs WHERE org = $1", ORG)
    await _pass(env)
    assert (await pg_paths_jobs.backlog(10, [])) == (0, None)


async def test_a_run_the_pass_deadline_would_cut_is_handed_back_and_not_counted(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A round longer than what is left of the pass (a slow embedder) is cut before the
    supervisor's deadline would cancel the pass, and the job is handed back at its cursor,
    due at once. However many passes cut it, the batch is not failed for stopped runs."""
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    batch = _id(54)
    await _ship(batch, _records(2))
    one_round = apply._apply_round

    async def slow_round(run: Any, records: Any) -> None:
        if records[0].path == "src/f1.py":
            await asyncio.sleep(60)  # the second round outlasts the pass
        await one_round(run, records)

    monkeypatch.setattr(apply, "_apply_round", slow_round)
    monkeypatch.setattr(worker, "MAX_PASS_SECONDS", worker._PASS_END_S + 1)
    for cut in range(1, worker._ATTEMPTS + 2):
        result = await asyncio.wait_for(_pass(env), 30)
        job = await _job(batch)
        assert (job["state"], job["last_error"]) == ("ready", worker._PASS_ENDS), cut
        assert job["payload"]["handed_back"] == job["attempts"] == cut
        assert result.partial and job["payload"]["paths_applied"] == 1
        assert job["lease_until"] <= await pg.fetchval("SELECT now()")  # due at once
    monkeypatch.setattr(apply, "_apply_round", one_round)
    assert (await _pass(env)).batches_applied == 1
    assert (await _job(batch))["state"] == "done"


async def test_two_passes_at_once_apply_a_job_once(env: SimpleNamespace) -> None:
    batch = _id(53)
    await _ship(batch, _records(2))
    results = await asyncio.gather(_pass(env), _pass(env))
    assert sorted(r.batches_applied for r in results) == [0, 1]
    assert (await _job(batch))["state"] == "done"
