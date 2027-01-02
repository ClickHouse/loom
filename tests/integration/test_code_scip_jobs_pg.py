"""Compiler-tier uploads kept as Postgres jobs, on a database of the test's own
(LOOM_PG_DSN), with the ClickHouse side (the parts, the watermark, the apply's writes) in
memory: an upload is a `code_scip` job that falls due with its last part, a hash row per
part, the upload's lease reported to an erasure in every state, the byte cap, the status,
the apply's claim and the watermark its producer names, its lease per write phase, its
longer lease on a running job when a store does not answer, its hand-back at the pass's
end and its attempts cap, the retry, the retention sweep, fenced by the workers term, the
org deletion, and a batch the first boot carried: its later parts, and the size its apply
reads before any part (server/code/store/index/pg_scip_jobs.py, server/code/app/ingest.py,
server/code/workers/scip_apply.py, server/code/workers/pg_retention_sweep.py)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import threading
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.api.models_ingest import CodeScipIngestInput, CodeScipStatusInput
from server.code.app import ingest as h
from server.code.app.index import entry_lock, erasing, scip_delta
from server.code.domain.index.compiler_tiers import named_detail
from server.code.domain.index.scip_jobs import KIND, job_id
from server.code.store import index as store_index
from server.code.store.index import base as store_base
from server.code.store.index import pg_scip_jobs, upload_jobs
from server.code.workers import scip_apply
from server.core import election_fence, jobs, org_registry, pg, rmt_carry
from server.core.errors import (
    BackendTimeoutError,
    ErasureRunningError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.erasure.store import org_scope, steps_pg
from server.observability import pg_pipeline
from server.settings import settings
from server.workers import pass_context, registry
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

_REACHING = erasing.reaching  # the ledger read, which the fixture replaces

ORG, NS = "o", "code-x"
SHA = "a" * 40
DELTA = '{"commit": "' + SHA + '", "files": []}'


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class _ClickHouse:
    """The parts as code_scip_parts holds them (every upload kept), the watermark writes and
    the apply's write phases, each with the lease end its inserts were sent under."""

    def __init__(self) -> None:
        self.parts: list[dict[str, Any]] = []
        self.reads = 0
        self.states: list[tuple[str, str, str]] = []
        self.state_times: list[datetime | None] = []
        self.sent_by: list[float | None] = []  # `lease_writes_end` of each part write
        self.phase_ends: list[float | None] = []  # of each apply write phase
        self.phases = 1
        self.hold: asyncio.Event | None = None  # a part write waits here when set
        self.held = asyncio.Event()
        self.arrived: asyncio.Queue[int] = asyncio.Queue()  # each held write's seq
        self.between: Callable[[int], Awaitable[None]] | None = None  # after each phase
        self.decoded_in: list[bool] = []  # whether each decode ran off the main thread
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}  # the state rows by key
        self.applying: list[tuple[str, str, str]] = []  # the `_applying` key's writes
        self.marks: dict[str, str] = {}
        self.written: list[str] = []  # the files with a compiler row since an attempt began
        self.sized: list[dict[int, str]] = []  # the parts each size read named

    async def insert_scip_part(
        self, org: str, ns: str, batch_id: str, seq: int, payload: str, payload_hash: str
    ) -> None:
        self.sent_by.append(rmt_carry.lease_writes_end())
        if self.hold is not None:
            self.held.set()
            self.arrived.put_nowait(seq)
            await self.hold.wait()
        self.parts.append(
            {"ns": ns, "batch_id": batch_id, "seq": seq, "payload": payload, "hash": payload_hash}
        )

    async def scip_parts_named(
        self, org: str, ns: str, batch_id: str, hashes: list[str]
    ) -> list[dict[str, Any]]:
        self.reads += 1
        return [
            {"seq": p["seq"], "payload": p["payload"], "payload_hash": p["hash"]}
            for p in self.parts
            if p["ns"] == ns and p["batch_id"] == batch_id and p["hash"] in hashes
        ]

    async def scip_parts_bytes(
        self, org: str, ns: str, batch_id: str, parts: dict[int, str]
    ) -> int:
        self.sized.append(dict(parts))
        stored = {
            (p["seq"], p["hash"]): len(p["payload"].encode())
            for p in self.parts
            if p["ns"] == ns and p["batch_id"] == batch_id
        }
        return sum(n for (seq, digest), n in stored.items() if parts.get(seq) == digest)

    async def set_state(
        self,
        org: str,
        ns: str,
        key: str,
        value: str,
        detail: str = "",
        *,
        updated_at: Any = None,
        past: int | None = None,
    ) -> None:
        row = {"value": value, "detail": detail, "updated_at": updated_at, "version": 10**18}
        self.rows[(ns, key)] = row
        if key.endswith("_applying"):  # the batch's name for its apply (`_apply_held`)
            self.applying.append((ns, key, value))
            return
        self.states.append((ns, key, value))
        self.state_times.append(updated_at)

    async def get_state_entry(self, org: str, ns: str, key: str) -> dict[str, Any] | None:
        return self.rows.get((ns, key))

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return str((self.rows.get((ns, key)) or {}).get("value") or "")

    async def set_states(self, org: str, ns: str, rows: dict[str, str]) -> None:
        self.marks.update(rows)

    async def scip_parts_received(self, org: str, ns: str, batch_id: str, total: int) -> int:
        return len({p["seq"] for p in self.parts if (p["ns"], p["batch_id"]) == (ns, batch_id)})

    async def scip_paths_written_since(self, *a: Any, **kw: Any) -> list[str]:
        return list(self.written)

    async def scip_marks_written_since(self, *a: Any, **kw: Any) -> list[str]:
        return []

    async def apply_delta(
        self,
        repo: Any,
        org: str,
        ns: str,
        delta: Any,
        *,
        tier: str,
        leased: Callable[[], AbstractAsyncContextManager[Any]],
        late: bool,
        late_base: str,
    ) -> scip_delta.ScipApplyStats:
        for n in range(self.phases):
            async with leased():
                self.phase_ends.append(rmt_carry.lease_writes_end())
            if self.between is not None:
                await self.between(n)
        return scip_delta.ScipApplyStats(files=1)


@contextlib.asynccontextmanager
async def _unheld(*a: Any, **kw: Any) -> AsyncIterator[None]:
    yield


async def _epoch(*a: Any) -> datetime:
    return datetime(1970, 1, 1)


async def _no_marks(*a: Any, **kw: Any) -> None:
    return None


@pytest.fixture
async def ch(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_ClickHouse]:
    fake = _ClickHouse()
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "code_intel_enabled", True)
        monkeypatch.setattr(h, "CodeRepo", lambda: fake)
        monkeypatch.setattr(store_index, "CodeRepo", lambda: fake)
        monkeypatch.setattr(scip_delta, "apply_delta", fake.apply_delta)
        # the ClickHouse side of the move: the rows lease, the fence and the marks it reads
        monkeypatch.setattr(entry_lock, "batch_held", _unheld)
        monkeypatch.setattr(store_base, "file_rows_fence", _unheld)
        monkeypatch.setattr(scip_delta, "watermark_stamp", _epoch)
        monkeypatch.setattr(scip_delta, "mark_uncovered", _no_marks)
        decode = scip_apply._decode

        def _decode(parts: Any, producer: str, commit: str) -> Any:
            fake.decoded_in.append(threading.current_thread() is not threading.main_thread())
            return decode(parts, producer, commit)

        monkeypatch.setattr(scip_apply, "_decode", _decode)

        async def not_erased(org: str, ns: str, since: int | None = None) -> list[Any]:
            return []

        async def work_refused() -> list[str]:
            return []

        monkeypatch.setattr(erasing, "reaching", not_erased)
        monkeypatch.setattr(org_registry, "work_refused", work_refused)
        try:
            yield fake
        finally:
            await pg.close_pool()


def _batch() -> str:
    return str(uuid.uuid4())


async def _upload(
    batch: str,
    seq: int,
    total: int = 2,
    payload: str | None = None,
    ns: str = NS,
    org: str = ORG,
    commit: str = SHA,
    base: str = "",
    producer: str = "",
) -> Any:
    if payload is None:
        payload = _parts(total)[seq]
    return await h.handle_code_scip_ingest(
        CodeScipIngestInput(
            org=org,
            namespace=ns,
            batch_id=batch,
            seq=seq,
            total_parts=total,
            commit_sha=commit,
            base_sha=base,
            payload=payload,
            producer=producer,
        )
    )


def _parts(total: int) -> list[str]:
    """DELTA cut into `total` parts."""
    size = -(-len(DELTA) // total)
    return [DELTA[i * size : (i + 1) * size] for i in range(total)]


async def _status(batch: str, ns: str = NS, org: str = ORG) -> Any:
    return await h.handle_code_scip_status(
        CodeScipStatusInput(org=org, namespace=ns, batch_id=batch)
    )


async def _job(batch: str, ns: str = NS, org: str = ORG) -> Any:
    return await pg.fetchrow(
        "SELECT * FROM loom.jobs WHERE org = $1 AND id = $2", org, job_id(KIND, batch, ns)
    )


async def _due(batch: str, ns: str = NS, org: str = ORG) -> str:
    """The job's `lease_until` as Postgres writes it ('infinity': never due)."""
    return str(
        await pg.fetchval(
            "SELECT lease_until::text FROM loom.jobs WHERE org = $1 AND id = $2",
            org,
            job_id(KIND, batch, ns),
        )
    )


async def _hashes(batch: str, ns: str = NS) -> dict[int, tuple[str, int | None]]:
    rows = await pg.fetch(
        "SELECT seq, payload_hash, bytes FROM loom.job_part_hashes WHERE org = $1 AND job_id = $2",
        ORG,
        job_id(KIND, batch, ns),
    )
    return {r["seq"]: (r["payload_hash"], r["bytes"]) for r in rows}


async def _claim() -> list[jobs.Job]:
    return (await jobs.claim(KIND, limit=1, lease_s=60))[1]


async def _apply_pass() -> scip_apply.CodeScipApplyResult:
    result = scip_apply.CodeScipApplyResult()
    await scip_apply._run(result)
    return result


async def _supervised_pass(
    cursor: str = "",
) -> tuple[scip_apply.CodeScipApplyResult, pass_context.PassContext]:
    """A pass as the supervisor runs it, given the cursor the last one left."""
    ctx = pass_context.begin(scip_apply.WORKER, resume_cursor=cursor)
    try:
        return await _apply_pass(), ctx
    finally:
        pass_context.clear()


async def _carry(ch: _ClickHouse, batch: str, parts: dict[int, str], total: int = 2) -> None:
    """A batch a ClickHouse-only build staged with these parts, carried by the boot."""
    for seq, payload in parts.items():
        ch.parts.append(
            {"ns": NS, "batch_id": batch, "seq": seq, "payload": payload, "hash": _sha(payload)}
        )
    carried = pg_scip_jobs.Carried(
        org=ORG,
        namespace=NS,
        state="ready",
        batch=pg_scip_jobs.Batch(batch, SHA, "", total, ""),
        error="",
        created_at=datetime.now(UTC),
        parts={seq: _sha(payload) for seq, payload in parts.items()},
    )
    async with pg.transaction() as conn:
        assert await pg_scip_jobs.carry(conn, [carried]) == 1
        assert await pg_scip_jobs.carry(conn, [carried]) == 0  # a page done again


def _lease_left(fenced: jobs.Fenced) -> list[float]:
    return sorted(fenced.leases)


async def _fence(ns: str = NS) -> jobs.Fenced:
    """An erasure's fence, rolled back: only the leases it reports are read."""
    async with pg.transaction() as conn:
        fenced = await jobs.fence_namespaces(conn, ORG, [ns])
        raise _RolledBack(fenced)


class _RolledBack(Exception):
    def __init__(self, fenced: jobs.Fenced) -> None:
        self.fenced = fenced


async def _leases(ns: str = NS) -> list[float]:
    try:
        await _fence(ns)
    except _RolledBack as e:
        return _lease_left(e.fenced)
    raise AssertionError("unreachable")


async def test_an_upload_is_a_job_due_once_its_last_part_is_recorded(ch: _ClickHouse) -> None:
    batch = _batch()
    first = await _upload(batch, 0)
    assert (first.parts_received, first.total_parts, first.complete) == (1, 2, False)
    job = await _job(batch)
    assert (job["kind"], job["namespace"], job["state"]) == (KIND, NS, "ready")
    assert job["serial_key"] == job["fair_key"] == NS
    assert await _due(batch) == "infinity"
    assert job["payload"] == {
        "batch_id": batch,
        "commit_sha": SHA,
        "base_sha": "",
        "total_parts": 2,
        "producer": "",
        "parts_in": "clickhouse",
        "received": 1,
        "bytes": len(_parts(2)[0]),
        "handed_back": 0,
        "sent": 1,
    }
    assert await _claim() == []  # an incomplete batch is not due

    last = await _upload(batch, 1)
    assert (last.parts_received, last.complete) == (2, True)
    job = await _job(batch)
    assert job["lease_until"] == job["created_at"]  # due in the order batches were created
    assert (await _status(batch)).status == "pending"
    result = await _apply_pass()
    assert result.batches_applied == 1 and ch.decoded_in == [True]
    assert ch.states == [(NS, "scip_commit", SHA)]
    # named before its first row, and given up once it moved, before its job ended
    assert ch.applying == [(NS, "scip_commit_applying", batch), (NS, "scip_commit_applying", "")]
    status = await _status(batch)
    assert (status.status, status.parts_received, status.total_parts) == ("applied", 2, 2)
    assert status.applied_at and status.commit_sha == SHA
    with pytest.raises(NotFoundError):
        await _status(batch, ns="code-y")


async def test_a_jvm_upload_moves_its_own_watermark_at_its_indexed_at(ch: _ClickHouse) -> None:
    """A JVM batch moves `scip_commit_jvm`, dated when the fast tier reached its commit, as
    under the ClickHouse authority, and one that names no such time fails before a write."""
    reached = 1_760_000_000
    dated, undated = _batch(), _batch()
    delta = {"delta_version": 3, "commit": SHA, "files": []}
    await _upload(dated, 0, 1, json.dumps({**delta, "indexed_at": reached}), producer="scip-jvm")
    assert (await _apply_pass()).batches_applied == 1
    assert ch.states == [(NS, "scip_commit_jvm", SHA)]
    assert ch.state_times == [datetime.fromtimestamp(reached, tz=UTC).replace(tzinfo=None)]

    await _upload(undated, 0, 1, json.dumps(delta), producer="scip-jvm")
    assert (await _apply_pass()).batches_failed == 1
    status = await _status(undated)
    assert status.status == "failed" and "indexed_at" in status.error
    assert len(ch.phase_ends) == 1 and len(ch.states) == 1  # the second wrote nothing


async def test_the_kinds_name_two_jobs_and_another_kinds_row_is_not_touched(
    ch: _ClickHouse,
) -> None:
    batch = _batch()
    assert job_id("code_scip", batch, NS) != job_id("code_paths", batch, NS)
    assert job_id("code_scip", batch, NS) != job_id("code_scip", batch, "code-y")
    await pg.execute(
        "INSERT INTO loom.jobs (org, id, kind, namespace, payload, state) "
        "VALUES ($1, $2, 'code_paths', $3, '{}', 'failed')",
        ORG,
        job_id(KIND, batch, NS),
        NS,
    )
    with pytest.raises(NotFoundError):
        await _upload(batch, 0)
    with pytest.raises(NotFoundError):
        await _status(batch)
    assert not await pg_scip_jobs.retry(ORG, NS, batch)
    job = await _job(batch)
    assert (job["kind"], job["state"], job["payload"]) == ("code_paths", "failed", {})
    assert ch.parts == [] and await _hashes(batch) == {}


async def test_hash_rows_follow_reuploads(ch: _ClickHouse) -> None:
    batch = _batch()
    await _upload(batch, 0, total=3, payload="aa")
    size_one = len(str((await _job(batch))["payload"]))
    await _upload(batch, 1, total=3, payload="bbb")
    await _upload(batch, 1, total=3, payload="cccc")  # a re-upload: its row, not a new one
    assert await _hashes(batch) == {0: (_sha("aa"), 2), 1: (_sha("cccc"), 4)}
    job = await _job(batch)
    assert (job["payload"]["received"], job["payload"]["bytes"]) == (2, 6)
    assert len(str(job["payload"])) == size_one  # no map of parts: one size at any count


async def test_a_part_of_another_tier_is_refused_and_leaves_the_job_as_it_is(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job's recorded parts name no producer, so its run reads them as the tier its
    payload names: a part of another tier under its ID is refused before it is stored, and
    one whose upload read the job before another tier's part took it is refused when it
    is recorded, under the job's row lock."""
    batch = _batch()
    await _upload(batch, 0, total=1, payload=DELTA, producer="scip-typescript")
    with pytest.raises(ValidationError, match="takes a batch_id of its own"):
        await _upload(batch, 0, total=1, payload="{}", producer="scip-python")
    assert len(ch.parts) == 1
    begin = pg_scip_jobs.begin_part

    async def raced(*args: Any, **kw: Any) -> Any:
        return {**(await begin(*args, **kw)), "producer": "scip-python"}

    monkeypatch.setattr(pg_scip_jobs, "begin_part", raced)
    with pytest.raises(ValidationError, match="takes a batch_id of its own"):
        await _upload(batch, 0, total=1, payload="{}", producer="scip-python")
    assert await _hashes(batch) == {0: (_sha(DELTA), len(DELTA))}
    assert (await _job(batch))["payload"]["producer"] == "scip-typescript"


async def test_the_upload_lease_is_reported_in_every_state(ch: _ClickHouse) -> None:
    """A part write held between its lease and its record: the fence reports the upload's
    lease for a ready, a running and a done job, and the write is sent under it."""
    ready, running, done = _batch(), _batch(), _batch()
    for batch in (running, done):
        await _upload(batch, 0, total=1, payload=DELTA)
    claimed = await jobs.claim(KIND, limit=1, lease_s=1)
    await jobs.complete(claimed[1][0])
    (run,) = await _claim()
    assert {str(claimed[1][0].payload["batch_id"]), str(run.payload["batch_id"])} == {
        done,
        running,
    }
    for batch in (ready, running, done):
        ch.hold, ch.held = asyncio.Event(), asyncio.Event()
        upload = asyncio.create_task(_upload(batch, 0, total=2 if batch == ready else 1))
        await ch.held.wait()
        leases = await _leases()
        ch.hold.set()
        await upload
        # the run's lease (60 s) and the upload's (60 s); the done job's upload (60 s)
        assert leases and all(50 < s <= 60 for s in leases), (batch, leases)
    assert all(end is not None for end in ch.sent_by)
    await jobs.complete(run)


async def test_a_write_its_lease_no_longer_covers_is_refused_unsent(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upload_jobs, "UPLOAD_LEASE_S", 0.0)
    with pytest.raises(OverloadedError) as e:
        await _upload(_batch(), 0)
    assert e.value.extra["retry_after_s"] == 1
    assert "do not repeat" not in str(e.value)
    assert ch.parts == []


async def test_a_reupload_during_a_run_keeps_the_runs_lease_and_batch(ch: _ClickHouse) -> None:
    batch = _batch()
    await _upload(batch, 0, total=1, payload=DELTA)
    _, (run,) = await jobs.claim(KIND, limit=1, lease_s=120)
    before = await _job(batch)
    for payload in ("{}", DELTA):
        reply = await _upload(batch, 0, total=1, payload=payload)
        assert (reply.parts_received, reply.total_parts) == (1, 1)
        assert (await _hashes(batch))[0][0] == _sha(payload)
    after = await _job(batch)
    assert after["lease_until"] == before["lease_until"]
    assert after["payload"]["total_parts"] == 1
    assert await _claim() == []
    assert all(110 < s <= 120 for s in await _leases())  # the run's lease, not the upload's
    await jobs.complete(run)
    ended = await _job(batch)
    await _upload(batch, 0, total=1, payload=DELTA)
    assert (await _job(batch))["lease_until"] == ended["lease_until"]


async def test_the_byte_cap_holds_before_the_job_and_at_the_record(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_scip_max_batch_bytes", 10)
    alone = _batch()
    with pytest.raises(ValidationError, match="10 bytes.*LOOM_CODE_SCIP_MAX_BATCH_BYTES"):
        await _upload(alone, 0, total=1, payload="x" * 11)
    assert ch.parts == [] and await _job(alone) is None  # no empty job left behind

    # A re-upload is checked against the batch without the part it replaces.
    resent = _batch()
    for seq in (0, 1):
        await _upload(resent, seq, payload="s" * 5)
    reply = await _upload(resent, 0, payload="t" * 5)
    assert (reply.parts_received, reply.complete) == (2, True)
    assert (await _job(resent))["payload"]["bytes"] == 10

    batch = _batch()
    ch.hold = asyncio.Event()
    racing = [asyncio.create_task(_upload(batch, seq, total=2, payload="y" * 6)) for seq in (0, 1)]
    for _ in racing:  # both are storing their part
        await ch.arrived.get()
    ch.hold.set()
    replies = await asyncio.gather(*racing, return_exceptions=True)
    assert sum(isinstance(r, ValidationError) for r in replies) == 1
    assert len(await _hashes(batch)) == 1
    assert (await _job(batch))["payload"]["bytes"] == 6


async def test_an_upload_to_a_namespace_being_erased_is_refused_and_leaves_its_lease(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def reached(org: str, ns: str, since: int | None = None) -> list[dict[str, str]]:
        nonlocal calls
        calls += 1
        # recorded between the job's lease and the part's write
        return [{"erasure_id": "e1"}] if calls > 1 else []

    monkeypatch.setattr(erasing, "reaching", reached)
    batch = _batch()
    with pytest.raises(ErasureRunningError, match="erasure e1"):
        await _upload(batch, 0)
    assert ch.parts == [] and await _hashes(batch) == {}
    # The job stays, under the refused upload's lease, which the fence waits out.
    assert all(50 < s <= 60 for s in await _leases())
    with pytest.raises(ErasureRunningError):  # refused before any Postgres write
        await _upload(_batch(), 0)
    assert len(await pg.fetch("SELECT 1 FROM loom.jobs")) == 1


async def test_with_postgres_down_an_upload_answers_503_and_writes_nothing(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    await pg.close_pool()
    monkeypatch.setattr(settings, "pg_dsn", "postgresql://loom@127.0.0.1:9/none")
    monkeypatch.setattr(erasing, "reaching", _REACHING)
    with pytest.raises(LoomServerError) as e:
        await _upload(_batch(), 0)
    assert e.value.status_code == 503
    assert ch.parts == [] and ch.sent_by == []


async def test_one_apply_per_namespace_at_a_time_and_none_while_the_gate_is_shut(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    older, newer, other = _batch(), _batch(), _batch()
    for batch, ns in ((older, NS), (newer, NS), (other, "code-y")):
        await _upload(batch, 0, total=1, payload=DELTA, ns=ns)

    async def shut() -> None:
        return None

    monkeypatch.setattr(org_registry, "work_refused", shut)
    assert (await _apply_pass()).batches_applied == 0
    assert (await _job(older))["attempts"] == 0
    monkeypatch.setattr(org_registry, "work_refused", _open_gate)

    _, (first,) = await jobs.claim(KIND, limit=1, lease_s=60)
    assert first.payload["batch_id"] == older  # a namespace's oldest first
    _, (second,) = await jobs.claim(KIND, limit=1, lease_s=60)
    assert second.payload["batch_id"] == other  # another namespace is not held back
    assert await _claim() == []  # the newer one waits for the older
    await jobs.complete(first)
    (third,) = await _claim()
    assert third.payload["batch_id"] == newer


async def _open_gate() -> list[str]:
    return []


async def test_a_batch_held_for_its_tiers_rows_keeps_its_job_without_counting_the_run(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A native pass of the batch's tier holds the entry's compiler rows: the run applies
    nothing and keeps the job running under a lease, the namespace's later batch behind
    it, and the run counts toward no cap. Once the lease passed, a pass takes it again in
    place and applies it, then the later batch."""
    older, newer = _batch(), _batch()
    await _upload(older, 0, total=1, payload=DELTA)
    await _upload(newer, 0, total=1, payload=DELTA.replace(SHA, "b" * 40), commit="b" * 40)

    @contextlib.asynccontextmanager
    async def held(tier: str, org: str, ns: str) -> AsyncIterator[None]:
        raise entry_lock.EntryLockHeld(org, ns, "scip_rows", what="rows lease")
        yield

    with monkeypatch.context() as patch:
        patch.setattr(entry_lock, "batch_held", held)
        result = await _apply_pass()
    assert (result.batches_held, result.batches_applied, result.batches_failed) == (1, 0, 0)
    job = await _job(older)
    assert (job["state"], job["attempts"], job["payload"]["handed_back"]) == ("running", 1, 1)
    assert 60 < await _lease_s(older) <= 120
    assert (await _job(newer))["attempts"] == 0  # behind the held batch
    assert ch.states == [] and ch.applying == []
    await pg.execute(
        "UPDATE loom.jobs SET lease_until = now() - interval '1 second' WHERE id = $1",
        job_id(KIND, older, NS),
    )
    assert (await _apply_pass()).batches_applied == 2
    assert [commit for _, _, commit in ch.states] == [SHA, "b" * 40]
    assert (await _job(older))["attempts"] == 2  # one run counted


async def test_a_run_that_fails_while_its_tiers_key_names_the_batch_runs_again(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The apply fails after the batch named itself under its tier's `applying_key`, and
    the marks that would keep its files stale do not land: the key still names it, so
    the run backs off as one a store did not answer does, and the job stays running. The
    run the cap allows last fails the batch, which the key names as expired since."""
    batch = _batch()
    delta = {"commit": SHA, "files": [{"path": "src/a.cpp"}]}
    await _upload(batch, 0, total=1, payload=json.dumps(delta))

    async def fails(*a: Any, **kw: Any) -> None:
        raise ValidationError("the delta's rows did not apply")

    async def unmarked(*a: Any, **kw: Any) -> None:
        raise TimeoutError("insert timed out")

    monkeypatch.setattr(scip_delta, "apply_delta", fails)
    monkeypatch.setattr(ch, "set_states", unmarked)
    result = await _apply_pass()
    assert (result.batches_failed, result.batches_applied, len(result.errors)) == (0, 0, 1)
    assert (await _job(batch))["state"] == "running"
    assert ch.applying == [(NS, "scip_commit_applying", batch)] and ch.states == []
    for failed in (0, 1):  # the second run backs off too, and the third is the cap's last
        await pg.execute(
            "UPDATE loom.jobs SET lease_until = now() - interval '1 second' WHERE id = $1",
            job_id(KIND, batch, NS),
        )
        assert (await _apply_pass()).batches_failed == failed
    assert (await _status(batch)).status == "failed"
    named = await entry_lock.named_batch(ch, ORG, NS, "scip_commit")  # type: ignore[arg-type]
    assert (named.batch_id, named.owed) == (batch, "expired")


async def test_a_move_that_sends_past_its_lease_counts_the_run(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move whose send starts past the job's lease, which bounds the phase as the fence
    does, runs again as a run a store did not answer does, counted toward the cap, where
    a hold would count none and the window would overrun the same way every run. The
    files its delta names are marked first."""
    from server.core.ch import LateSendError

    batch = _batch()
    delta = {"commit": SHA, "files": [{"path": "src/a.cpp"}]}
    await _upload(batch, 0, total=1, payload=json.dumps(delta))

    async def late(*a: Any, **kw: Any) -> None:
        raise LateSendError("the marks read reached the server too late; retry")

    monkeypatch.setattr(scip_delta, "mark_uncovered", late)
    result = await _apply_pass()
    assert (result.batches_held, result.batches_failed, result.batches_applied) == (0, 0, 0)
    job = await _job(batch)
    assert (job["state"], job["attempts"], job["payload"]["handed_back"]) == ("running", 1, 0)
    assert ch.marks == {"scip_stale:clang:src/a.cpp": SHA} and ch.states == []


async def test_the_batch_a_tiers_key_names_is_read_from_its_job(ch: _ClickHouse) -> None:
    """Under the Postgres authority the batch the tier's `applying_key` names is pending
    while its job is due or running with every part stored, owes nothing once done, and
    is expired once failed, gone, or with a part no longer stored, and for another tier's
    key, as its producer is the job's. A restamp reads its
    producer as waiting to move while it is due or running (`waiting_producers`)."""
    batch = _batch()
    await _upload(_batch(), 0, total=2, payload=DELTA, producer="scip-python")  # incomplete
    await _upload(batch, 0, total=1, payload=DELTA)
    assert await pg_scip_jobs.waiting_producers(ORG, NS) == {""}
    detail = named_detail(SHA, None)
    ch.rows[(NS, "scip_commit_applying")] = {"value": batch, "detail": detail, "version": 1}

    async def owed() -> str:
        return (await entry_lock.named_batch(ch, ORG, NS, "scip_commit")).owed  # type: ignore[arg-type]

    assert await owed() == "pending"
    # the TypeScript tier's key naming the ID is another tier's attempt, whose parts the
    # job's (a C++ upload's) replaced
    ch.rows[(NS, "scip_commit_ts_applying")] = {"value": batch, "detail": detail, "version": 1}
    assert (await entry_lock.named_batch(ch, ORG, NS, "scip_commit_ts")).owed == "expired"  # type: ignore[arg-type]
    del ch.rows[(NS, "scip_commit_ts_applying")]
    parts = list(ch.parts)
    ch.parts.clear()
    assert await owed() == "expired"
    ch.parts[:] = parts
    (job,) = await _claim()
    assert await owed() == "pending"
    assert await pg_scip_jobs.waiting_producers(ORG, NS) == {""}
    await jobs.complete(job)
    assert await owed() == ""
    assert await pg_scip_jobs.waiting_producers(ORG, NS) == set()
    await pg_scip_jobs.retry(ORG, NS, batch)
    (job,) = await _claim()
    await jobs.fail(job, "VALIDATION_FAILED: x")
    assert await owed() == "expired"
    ch.rows[(NS, "scip_commit_applying")]["value"] = _batch()  # no job
    assert await owed() == "expired"


async def test_two_appliers_apply_a_batch_once_and_read_the_recorded_part(
    ch: _ClickHouse,
) -> None:
    batch = _batch()
    await _upload(batch, 0, total=1, payload="{}")
    await _upload(batch, 0, total=1, payload=DELTA)  # the recorded content
    assert len(ch.parts) == 2
    results = await asyncio.gather(_apply_pass(), _apply_pass())
    assert sum(r.batches_applied for r in results) == 1
    assert not any(r.batches_failed for r in results)
    assert (await _status(batch)).status == "applied"


async def test_parts_of_another_commit_than_the_job_names_fail_the_batch_applying_nothing(
    ch: _ClickHouse,
) -> None:
    """A part sent again while the batch's run holds it is recorded, and the job's fields
    stay the run's: parts that are a delta of another commit than the job names apply
    nothing, and the run that reaches the cap fails the batch, naming both."""
    batch = _batch()
    await _upload(batch, 0, total=1, payload=DELTA, commit="b" * 40)
    for run in range(1, scip_apply._ATTEMPTS + 1):
        assert (await _apply_pass()).batches_failed == (run == scip_apply._ATTEMPTS)
        assert ch.states == []
        await _lease_passed(batch)
    status = await _status(batch)
    assert status.status == "failed" and "aaaaaaaaaaaa" in status.error, status.error
    assert "bbbbbbbbbbbb" in status.error


async def test_a_batch_sent_again_in_parts_applies_once_the_last_of_them_is_recorded(
    ch: _ClickHouse,
) -> None:
    """A run between two parts of an upload that sends the batch again reads the first with
    the last of the upload before it, no delta: it runs again later, with both."""
    batch, parts = _batch(), _parts(2)
    for seq, payload in enumerate(parts):
        await _upload(batch, seq, payload=payload)
    again = [DELTA[:5], DELTA[5:]]  # the same delta, cut elsewhere
    await _upload(batch, 0, payload=again[0])
    first = await _apply_pass()
    assert (first.batches_failed, first.batches_applied, len(first.errors)) == (0, 0, 1)
    await _upload(batch, 1, payload=again[1])
    await _lease_passed(batch)
    assert (await _apply_pass()).batches_applied == 1
    assert (await _status(batch)).status == "applied"


@pytest.mark.parametrize("ended", ["done", "failed"])
async def test_an_upload_an_ended_run_read_half_of_is_applied_once_it_is_whole(
    ch: _ClickHouse, ended: str
) -> None:
    """A run read the first new part of an upload that sends the batch again beside the old
    second one, and ended the job, applied or failed, before the second came. That part
    replaces what the run read: the job is ready again, and its next run applies the upload
    whole. The same part sent once more changes nothing."""
    batch = _batch()
    for seq, payload in enumerate(_parts(2)):
        await _upload(batch, seq, payload=payload)
    newer = DELTA[:-1] + " }"
    await _upload(batch, 0, payload=newer[:5])
    (run,) = await _claim()
    await (jobs.complete(run) if ended == "done" else jobs.fail(run, "VALIDATION_FAILED: x"))
    reply = await _upload(batch, 1, payload=newer[5:])
    assert (reply.parts_received, reply.total_parts, reply.complete) == (2, 2, True)
    job = await _job(batch)
    assert (job["state"], job["attempts"]) == ("ready", 0)
    assert (await _apply_pass()).batches_applied == 1
    assert [commit for _, _, commit in ch.states] == [SHA]
    await _upload(batch, 1, payload=newer[5:])
    assert (await _job(batch))["state"] == "done"


async def test_a_part_recorded_after_the_run_that_missed_it_ended_makes_the_job_ready(
    ch: _ClickHouse,
) -> None:
    """The upload takes the running job's lease and stores its part, and the run ends the
    job done before the part is recorded: the part replaces the one the run applied."""
    batch = _batch()
    await _upload(batch, 0, total=1, payload=DELTA)
    (run,) = await _claim()
    ch.hold, ch.held = asyncio.Event(), asyncio.Event()
    upload = asyncio.create_task(_upload(batch, 0, total=1, payload=DELTA[:-1] + " }"))
    await ch.held.wait()
    assert await pg_scip_jobs.complete(run, {0: _sha(DELTA)})
    ch.hold.set()
    assert (await upload).complete
    ch.hold = None
    assert (await _job(batch))["state"] == "ready"
    assert (await _apply_pass()).batches_applied == 1


@pytest.mark.parametrize("state", ["ready", "running", "done", "failed"])
@pytest.mark.parametrize("other", ["commit", "base", "count"])
async def test_a_part_of_another_upload_is_refused_whatever_the_jobs_state(
    ch: _ClickHouse, other: str, state: str
) -> None:
    """A job's parts name neither their commit nor their base: a part of another upload
    under its ID would complete with those the first one left. It is refused before it is
    stored, and the job stays as it is."""
    batch = _batch()
    for seq, payload in enumerate(_parts(2)):
        await _upload(batch, seq, payload=payload)
    if state != "ready":
        (run,) = await _claim()
        if state != "running":
            await (jobs.complete(run) if state == "done" else jobs.fail(run, "x"))
    before, hashes, stored = await _job(batch), await _hashes(batch), len(ch.parts)
    sent = {"commit": {"commit": "b" * 40}, "base": {"base": "b" * 40}, "count": {"total": 3}}
    with pytest.raises(ValidationError, match="takes a batch_id of its own"):
        await _upload(batch, 0, payload="{}", **sent[other])
    assert (await _hashes(batch), len(ch.parts)) == (hashes, stored)
    after = await _job(batch)
    assert (after["state"], after["payload"]) == (before["state"], before["payload"])


async def test_a_part_whose_job_another_upload_took_as_it_landed_is_refused(
    ch: _ClickHouse,
) -> None:
    """A pod of the release before gives the job to another commit's upload once this part
    is on its way: the part is not recorded as the other upload's."""
    batch = _batch()
    await _upload(batch, 0)
    ch.hold, ch.held = asyncio.Event(), asyncio.Event()
    upload = asyncio.create_task(_upload(batch, 1))
    await ch.held.wait()
    await pg.execute(
        "UPDATE loom.jobs SET payload = jsonb_set(payload, '{commit_sha}', to_jsonb($1::text))",
        "b" * 40,
    )
    ch.hold.set()
    with pytest.raises(ValidationError, match="takes a batch_id of its own"):
        await upload
    ch.hold = None
    assert sorted(await _hashes(batch)) == [0]


@pytest.mark.parametrize("when", ["applied", "landing", "moved"])
async def test_a_part_replaced_while_its_batch_applies_is_applied_by_the_next_run(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """An upload replaces the batch's part once its run applied the delta, before the move,
    between the run's last read of the parts and the move, or once the move landed, before
    the job ends: the job is not done for the part the upload replaced, and its next run
    reads the new one, and marks the file the run of the old one wrote. A move that landed
    after the replacement is taken back."""
    batch, sent = _batch(), DELTA[:-1] + " }"
    await _upload(batch, 0, total=1, payload=DELTA)
    complete, publish = pg_scip_jobs.complete, scip_apply._publish

    async def replace(*_: Any) -> None:
        await _upload(batch, 0, total=1, payload=sent)

    async def completes(job: jobs.Job, digests: dict[int, str]) -> bool:
        await replace()
        return await complete(job, digests)

    async def publishes(*args: Any, **kw: Any) -> bool:
        await replace()
        return await publish(*args, **kw)

    with monkeypatch.context() as patch:
        if when == "applied":
            patch.setattr(ch, "between", replace)
        elif when == "landing":
            patch.setattr(scip_apply, "_publish", publishes)
        else:
            patch.setattr(pg_scip_jobs, "complete", completes)
        result = await _apply_pass()
    assert (result.batches_held, result.batches_applied, result.batches_failed) == (1, 0, 0)
    moves = {"applied": [], "landing": [SHA, ""], "moved": [SHA]}
    assert [value for _, key, value in ch.states if key == "scip_commit"] == moves[when]
    named = (ch.rows.get((NS, "scip_commit_applying")) or {}).get("value")
    assert named == ("" if when == "moved" else batch)
    assert (await _hashes(batch))[0][0] == _sha(sent)
    await _lease_passed(batch)
    ch.written, before = ["a.cpp"], dict(ch.marks)
    assert (await _apply_pass()).batches_applied == 1
    assert (before, ch.marks) == ({}, {"scip_stale:clang:a.cpp": SHA})
    assert (await _status(batch)).status == "applied"


async def test_a_part_of_an_applied_batch_replaced_as_the_next_one_moves_marks_its_files(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch is applied, and an upload replaces its part once the next batch's run last read
    the parts, before its move takes the watermark's record of the first. The move is taken
    back, the record with it, and the run held: the namespace's next run marks the file the
    first apply wrote, and both batches apply."""
    first, second = _batch(), _batch()
    await _upload(first, 0, total=1, payload=DELTA)
    assert (await _apply_pass()).batches_applied == 1
    await _upload(second, 0, total=1, payload=DELTA)
    before, publish = dict(ch.rows[(NS, "scip_commit")]), scip_apply._publish

    async def publishes(*args: Any, **kw: Any) -> bool:
        await _upload(first, 0, total=1, payload=DELTA[:-1] + " }")
        return await publish(*args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(scip_apply, "_publish", publishes)
        result = await _apply_pass()
    assert (result.batches_held, result.batches_applied, result.batches_failed) == (1, 0, 0)
    assert ch.rows[(NS, "scip_commit")] == before
    assert ch.marks == {}
    await _lease_passed(second)
    ch.written = ["a.cpp"]
    assert (await _apply_pass()).batches_applied == 2
    assert ch.marks == {"scip_stale:clang:a.cpp": SHA}
    assert [(await _status(b)).status for b in (first, second)] == ["applied", "applied"]


@pytest.mark.parametrize("replaced", [True, False])
async def test_a_run_postgres_does_not_answer_once_it_moved_takes_its_watermark_back(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch, replaced: bool
) -> None:
    """Postgres does not answer the read of the parts after the move, as an upload may have
    replaced one: the watermark goes back, the file the run wrote is marked, and the run
    counts toward the cap as any a store did not answer. The next one applies the parts
    recorded then and moves the watermark."""
    batch, file = _batch(), scip_delta.ScipFile(path="a.cpp")
    first = scip_delta.ScipDelta(commit=SHA, files=[file]).model_dump_json()
    sent = first[:-1] + " }"
    await _upload(batch, 0, total=1, payload=first)
    recorded_parts = pg_scip_jobs.recorded_parts

    async def reads(job: jobs.Job) -> Any:
        if ("scip_commit", SHA) in [(key, value) for _, key, value in ch.states]:
            if replaced:
                await _upload(batch, 0, total=1, payload=sent)
            raise pg.PostgresUnavailableError("no answer")
        return await recorded_parts(job)

    with monkeypatch.context() as patch:
        patch.setattr(pg_scip_jobs, "recorded_parts", reads)
        result = await _apply_pass()
    assert (result.batches_applied, result.batches_failed) == (0, 0)
    assert [value for _, key, value in ch.states if key == "scip_commit"] == [SHA, ""]
    assert ch.marks == {"scip_stale:clang:a.cpp": SHA}
    assert (await _status(batch)).status == "pending"
    await _lease_passed(batch)
    assert (await _apply_pass()).batches_applied == 1
    assert await ch.get_state(ORG, NS, "scip_commit") == SHA


@pytest.mark.parametrize("when", ["read", "failing", "by-the-previous-build"])
async def test_a_part_replaced_while_the_old_one_fails_its_batch_is_applied_by_the_next_run(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """The batch's part is a delta of a version no apply takes, which fails the batch for
    good. An upload replaces it with a valid one once the run has read the old bytes, or
    as the run ends the job: the job does not fail for the part the upload replaced, and
    its next run applies the new one, also where a pod of the previous build recorded it,
    which counts no part sent. Sent once more, the part changes nothing."""
    batch = _batch()
    await _upload(batch, 0, total=1, payload=DELTA[:-1] + ', "delta_version": 999}')
    stored_parts, fail = scip_apply._stored_parts, pg_scip_jobs.fail

    async def reads(*args: Any) -> Any:
        found = await stored_parts(*args)
        await _upload(batch, 0, total=1, payload=DELTA)
        return found

    async def fails(*args: Any, **kw: Any) -> bool:
        await _upload(batch, 0, total=1, payload=DELTA)
        if when == "by-the-previous-build":
            await pg.execute(
                "UPDATE loom.jobs SET payload = jsonb_set(payload, '{sent}', '1') "
                "WHERE org = $1 AND id = $2",
                ORG,
                job_id(KIND, batch, NS),
            )
        return await fail(*args, **kw)

    with monkeypatch.context() as patch:
        if when == "read":
            patch.setattr(scip_apply, "_stored_parts", reads)
        else:
            patch.setattr(pg_scip_jobs, "fail", fails)
        result = await _apply_pass()
    assert (result.batches_held, result.batches_applied, result.batches_failed) == (1, 0, 0)
    assert result.errors == []  # the batch waits: nothing failed
    assert (await _status(batch)).status == "pending"
    await _upload(batch, 0, total=1, payload=DELTA)
    await _lease_passed(batch)
    assert (await _apply_pass()).batches_applied == 1
    assert (await _status(batch)).status == "applied"


@pytest.mark.parametrize("when", ["running", "handed-back", "failing", "before-the-read"])
async def test_a_part_replaced_in_the_last_run_starts_the_batch_s_runs_again(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """Every run the cap allows stopped before it ended, and an upload replaced the batch's part
    during the last one, which its pass's end may hand back, or as the next claim fails the
    job for them: no run has read the new part, so the job is not failed for the runs of the
    old one. Nor is it where the last one claimed the job before the upload, read the new
    part's hash after it and then got no answer from ClickHouse: that run was the new part's
    first."""
    batch, sent = _batch(), DELTA[:-1] + " }"
    await _upload(batch, 0, total=1, payload=DELTA)
    fail, recorded_parts = pg_scip_jobs.fail, pg_scip_jobs.recorded_parts

    async def fails(*args: Any, **kw: Any) -> bool:
        await _upload(batch, 0, total=1, payload=sent)
        return await fail(*args, **kw)

    async def records(job: jobs.Job) -> Any:
        await _upload(batch, 0, total=1, payload=sent)
        return await recorded_parts(job)

    async def no_answer(*_: Any) -> Any:
        raise BackendTimeoutError("read past its deadline", statement_class="read", timeout_s=30)

    runs = scip_apply._ATTEMPTS - (when == "before-the-read")
    for run in range(1, runs + 1):
        (job,) = await _claim()
        if when in ("running", "handed-back") and run == scip_apply._ATTEMPTS:
            await _upload(batch, 0, total=1, payload=sent)
            if when == "handed-back":
                await pg_scip_jobs.hand_back(job, "the pass ends", spared=True)
        await _lease_passed(batch)
    if when in ("failing", "before-the-read"):
        with monkeypatch.context() as patch:
            if when == "failing":
                patch.setattr(pg_scip_jobs, "fail", fails)
            else:
                patch.setattr(pg_scip_jobs, "recorded_parts", records)
                patch.setattr(ch, "scip_parts_named", no_answer)
            result = await _apply_pass()
        assert (result.batches_held, result.batches_failed) == (1, 0)
        await _lease_passed(batch)
    (run_again,) = await _claim()
    assert scip_apply._runs(run_again) == 1
    await _lease_passed(batch)
    assert (await _apply_pass()).batches_applied == 1


async def test_a_batch_whose_job_names_no_commit_fails_applying_nothing(ch: _ClickHouse) -> None:
    """An upload may name no commit (`code.scip_ingest` takes an empty `commit_sha`), and
    the batch's move would then clear its tier's watermark: it fails, naming that."""
    batch = _batch()
    await _upload(batch, 0, total=1, payload=DELTA, commit="")
    assert (await _apply_pass()).batches_failed == 1
    assert ch.states == []
    status = await _status(batch)
    assert status.status == "failed" and "names no commit_sha" in status.error, status.error


async def test_a_batch_whose_order_cannot_be_read_runs_again_until_the_cap(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read of the mirror the batch needs before it applies that fails is not the batch's
    fault, as a store that does not answer is not: its job runs again later, and the run
    that reaches the cap fails it."""
    from server.code.app.index import scip_delta
    from server.code.app.index.entry_lock import OrderUnread

    async def unread(*_args: Any, **_kw: Any) -> str:
        raise OrderUnread("no ancestry read for aaaaaaaaaaaa and bbbbbbbbbbbb: timed out")

    monkeypatch.setattr(scip_delta, "watermark_past", unread)
    batch = _batch()
    await _upload(batch, 0, total=1, payload=DELTA)
    for run in range(1, scip_apply._ATTEMPTS + 1):
        result = await _apply_pass()
        assert result.batches_applied == 0 and ch.states == []
        job = await _job(batch)
        if run < scip_apply._ATTEMPTS:
            assert (job["state"], result.batches_failed) == ("running", 0)
            await _lease_passed(batch)
    assert (job["state"], result.batches_failed) == ("failed", 1)


async def test_a_missing_part_fails_the_batch_naming_it(ch: _ClickHouse) -> None:
    """The batch is pending again once its uploader has sent each part that failed it, with
    the bytes they had; one it still holds changes nothing. An operator's retry before then
    runs the batch on what is stored, and it fails naming the part still missing."""
    batch, parts = _batch(), _parts(3)
    for seq, payload in enumerate(parts):
        await _upload(batch, seq, total=3, payload=payload)
    ch.parts = [p for p in ch.parts if p["seq"] == 1]  # past code_scip_parts' TTL
    assert (await _apply_pass()).batches_failed == 1
    status = await _status(batch)
    assert status.status == "failed" and "part 0" in status.error
    for seq in (1, 0):
        await _upload(batch, seq, total=3, payload=parts[seq])
        assert (await _status(batch)).status == "failed"
    await pg_scip_jobs.retry(ORG, NS, batch)
    assert (await _apply_pass()).batches_failed == 1
    assert "part 2" in (await _status(batch)).error
    reply = await _upload(batch, 2, total=3, payload=parts[2])
    assert (reply.parts_received, reply.complete) == (3, True)
    assert (await _status(batch)).status == "pending"
    assert (await _job(batch))["payload"]["bytes"] == len(DELTA)
    assert (await _apply_pass()).batches_applied == 1


async def test_a_part_sent_again_does_not_revive_a_batch_that_failed_for_another_reason(
    ch: _ClickHouse,
) -> None:
    """A batch failed for a lost part, then, run again with every part, for its delta: the
    part it lacked the first time, sent once more, repeats the one that run read."""
    batch = _batch()
    await _upload(batch, 0, total=1, payload="{}")
    kept, ch.parts = ch.parts, []
    assert (await _apply_pass()).batches_failed == 1
    ch.parts = kept  # stored again, past the upload
    await pg_scip_jobs.retry(ORG, NS, batch)
    for _ in range(scip_apply._ATTEMPTS):
        await _apply_pass()
        await _lease_passed(batch)
    assert "part 0" not in (await _status(batch)).error
    await _upload(batch, 0, total=1, payload="{}")
    assert (await _status(batch)).status == "failed"


@pytest.mark.parametrize("when", ["read", "failing"])
async def test_a_missing_part_sent_again_during_the_run_is_applied_by_the_next(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """The run finds the batch's second part gone, and its uploader sends the same bytes
    again once the run has read the parts, or as it ends the job: every part is stored, so
    the batch does not fail for the one it lacked."""
    batch, parts = _batch(), _parts(3)
    for seq, payload in enumerate(parts):
        await _upload(batch, seq, total=3, payload=payload)
    ch.parts = [p for p in ch.parts if p["seq"] != 1]
    stored_parts, fail = scip_apply._stored_parts, pg_scip_jobs.fail

    async def reads(*args: Any) -> Any:
        found = await stored_parts(*args)
        await _upload(batch, 1, total=3, payload=parts[1])
        return found

    async def fails(*args: Any, **kw: Any) -> bool:
        await _upload(batch, 1, total=3, payload=parts[1])
        return await fail(*args, **kw)

    with monkeypatch.context() as patch:
        if when == "read":
            patch.setattr(scip_apply, "_stored_parts", reads)
        else:
            patch.setattr(pg_scip_jobs, "fail", fails)
        result = await _apply_pass()
    assert (result.batches_held, result.batches_failed) == (1, 0)
    await _lease_passed(batch)
    assert (await _apply_pass()).batches_applied == 1


async def _lease_s(batch: str) -> float:
    """Seconds left on the job's `lease_until`."""
    return float(
        await pg.fetchval(
            "SELECT extract(epoch FROM lease_until - now()) FROM loom.jobs "
            "WHERE org = $1 AND id = $2",
            ORG,
            job_id(KIND, batch, NS),
        )
    )


async def _lease_passed(batch: str) -> None:
    await pg.execute(
        "UPDATE loom.jobs SET lease_until = now() WHERE org = $1 AND id = $2",
        ORG,
        job_id(KIND, batch, NS),
    )


async def test_a_store_that_does_not_answer_runs_the_batch_again(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A renewal that finds the pool busy is not the batch's fault: the job stays running
    under a lease of its own, so the namespace's newer batch, though due, waits for it, and
    once that lease passes the two apply in the order they were uploaded."""
    older, newer = _batch(), _batch()
    for batch, commit in ((older, "1" * 40), (newer, "2" * 40)):
        await _upload(batch, 0, total=1, payload=DELTA.replace(SHA, commit), commit=commit)
    renew, leases = jobs.renew, []

    async def busy_once(job: jobs.Job, lease_s: float, **kw: Any) -> jobs.Job:
        leases.append(lease_s)
        if len(leases) == 1:  # the older batch's first write phase
            raise pg.PgPoolBusyError("every pooled Postgres connection is in use")
        return await renew(job, lease_s, **kw)

    monkeypatch.setattr(jobs, "renew", busy_once)
    result = await _apply_pass()
    assert (result.batches_applied, result.batches_failed) == (0, 0)
    assert ch.states == []  # the newer batch did not go ahead of it
    job = await _job(older)
    assert job["state"] == "running" and job["attempts"] == 1
    assert leases[1:] == [scip_apply._LEASE_S]  # one run: one lease
    assert scip_apply._LEASE_S - 10 < await _lease_s(older) <= scip_apply._LEASE_S
    assert max(await _leases()) > scip_apply._LEASE_S - 10  # an erasure waits it out
    status = await _status(older)
    assert (status.status, status.error) == ("pending", "")
    assert await _claim() == []  # the older is not due, and the newer waits for it

    await _lease_passed(older)
    assert (await _apply_pass()).batches_applied == 2
    assert [commit for _, _, commit in ch.states] == ["1" * 40, "2" * 40]
    assert (await _status(older)).status == (await _status(newer)).status == "applied"


async def test_runs_a_store_does_not_answer_wait_longer_each_time_until_the_cap(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read past ClickHouse's statement deadline at every run: each run before the last
    leaves the job running under a longer lease, and the last fails the batch with the
    store's answer."""
    batch = _batch()
    await _upload(batch, 0, total=1, payload=DELTA)

    async def too_slow(*args: Any) -> list[dict[str, Any]]:
        raise BackendTimeoutError("read past its deadline", statement_class="read", timeout_s=30)

    monkeypatch.setattr(ch, "scip_parts_named", too_slow)
    for run in (1, 2):
        result = await _apply_pass()
        assert (result.batches_applied, result.batches_failed) == (0, 0)
        job = await _job(batch)
        assert job["state"] == "running" and job["attempts"] == run
        lease = scip_apply._LEASE_S * run
        assert lease - 10 < await _lease_s(batch) <= lease
        assert (await _status(batch)).status == "pending"
        await _lease_passed(batch)
    result = await _apply_pass()
    assert (result.batches_applied, result.batches_failed) == (0, 1)
    assert (await _job(batch))["state"] == "failed"
    status = await _status(batch)
    assert status.error == "BACKEND_TIMEOUT: read past its deadline"


async def test_the_lease_is_renewed_for_each_write_phase_and_a_fence_stops_the_run(
    ch: _ClickHouse,
) -> None:
    batch = _batch()
    await _upload(batch, 0, total=1, payload=DELTA)
    ch.phases = 3

    async def between(n: int) -> None:
        await asyncio.sleep(0.05)
        if n == 1:  # an erasure fences the job between the second and the third round
            async with pg.transaction() as conn:
                await jobs.fence_namespaces(conn, ORG, [NS])

    ch.between = between
    result = await _apply_pass()
    assert len(ch.phase_ends) == 2  # no write phase after the fence
    ends = [e for e in ch.phase_ends if e is not None]
    assert len(ends) == 2 and ends[0] < ends[1]  # each its own renewal's end
    assert result.batches_applied == 0 and result.batches_failed == 0
    job = await _job(batch)
    assert job["state"] == "cancelled" and "do not repeat" not in job["last_error"]


async def test_a_pass_hands_a_run_back_at_its_end_and_the_next_takes_it_first(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run claimed late in its pass reaches a write phase too close to the deadline: it is
    handed back, due at once and first in its org, with `handed_back` raised. The pass's
    cursor names that org, so the next pass applies it first, before the org its claims
    would reach next. A backlog fails no healthy batch."""
    now = [0.0]
    monkeypatch.setattr(scip_apply, "_clock", lambda: now[0])
    monkeypatch.setattr(registry, "pass_deadline_seconds", lambda name: 240.0)
    early, late, other = _batch(), _batch(), _batch()
    for batch, ns, org in ((early, "code-a", "a"), (late, "code-b", "b"), (other, "code-c", "a")):
        await _upload(batch, 0, total=1, payload=DELTA, ns=ns, org=org)

    async def between(n: int) -> None:
        # Each run's round takes 115 s: the second run starts at 115, inside the half of
        # the pass that claims, and reaches its watermark write at 230, past 240 - 30.
        now[0] += 115

    ch.between = between
    first, ctx = await _supervised_pass()
    assert first.batches_applied == 1
    handed = await _job(late, ns="code-b", org="b")
    assert handed["state"] == "ready" and await _due(late, ns="code-b", org="b") == "-infinity"
    assert handed["payload"]["handed_back"] == 1 and handed["attempts"] == 1
    assert handed["last_error"] == "handed back at the pass end"
    assert handed["fenced_until"] is not None
    assert json.loads(ctx.cursor) == ["b", True]

    # Past org b the claims would wrap to org a's other batch: the cursor serves b first.
    now[0], ch.between = 1000.0, None
    second, ctx = await _supervised_pass(ctx.cursor)
    assert second.batches_applied == 2
    assert [ns for ns, _, _ in ch.states] == ["code-a", "code-b", "code-c"]
    assert (await _status(late, ns="code-b", org="b")).status == "applied"
    assert json.loads(ctx.cursor) == ["a", False]


async def test_a_batch_no_whole_pass_applies_fails_after_three_runs(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    monkeypatch.setattr(scip_apply, "_clock", lambda: now[0])
    monkeypatch.setattr(registry, "pass_deadline_seconds", lambda name: 240.0)
    batch = _batch()
    await _upload(batch, 0, total=1, payload=DELTA)
    ch.phases = 5

    async def between(n: int) -> None:
        now[0] += 60

    ch.between = between
    for n in range(3):
        now[0] = 1000.0 * (n + 1)
        result = await _apply_pass()
        assert result.batches_applied == 0 and result.batches_failed == 0
        job = await _job(batch)
        assert job["state"] == "ready" and job["payload"]["handed_back"] == 0
    reads = ch.reads
    now[0] = 9000.0
    result, ctx = await _supervised_pass()
    assert result.batches_failed == 1 and ctx.count == 1
    assert ch.reads == reads  # failed before it read a part
    status = await _status(batch)
    assert status.status == "failed"
    assert status.error == "VALIDATION_FAILED: " + scip_apply._STOPPED

    # A retry starts the count again, and keeps the failed run's wait for an erasure.
    assert await pg_scip_jobs.retry(ORG, NS, batch)
    job = await _job(batch)
    assert (job["attempts"], job["payload"]["handed_back"]) == (0, 0)
    assert job["lease_until"] == job["created_at"] and job["fenced_until"] is not None
    assert await _leases()
    ch.phases, ch.between = 1, None
    assert (await _apply_pass()).batches_applied == 1


async def test_a_run_cut_off_leaves_the_job_to_its_lease_and_the_next_claim_counts_it(
    ch: _ClickHouse,
) -> None:
    batch = _batch()
    await _upload(batch, 0, total=1, payload=DELTA)
    _, (run,) = await jobs.claim(KIND, limit=1, lease_s=60)
    await pg.execute(
        "UPDATE loom.jobs SET lease_until = now() - interval '1 second', attempts = 3 "
        "WHERE id = $1",
        run.id,
    )
    assert (await _apply_pass()).batches_failed == 1
    assert (await _status(batch)).status == "failed"
    with pytest.raises(jobs.JobLost):
        await jobs.complete(run)


async def test_a_carried_batch_takes_its_later_parts_and_its_apply_sizes_the_unsized(
    ch: _ClickHouse,
) -> None:
    batch, parts = _batch(), _parts(2)
    await _carry(ch, batch, {0: parts[0]})
    assert await _due(batch) == "infinity"
    last = await _upload(batch, 1)
    assert (last.parts_received, last.complete) == (2, True)
    payload = (await _job(batch))["payload"]
    assert (payload["received"], payload["bytes"]) == (2, len(parts[1]))
    assert await _hashes(batch) == {0: (_sha(parts[0]), None), 1: (_sha(parts[1]), len(parts[1]))}
    result = await _apply_pass()
    assert result.batches_applied == 1
    assert ch.sized == [{0: _sha(parts[0])}]  # only the part carried without a size
    assert (await _status(batch)).status == "applied"


async def test_a_carried_batch_past_the_cap_fails_naming_it_before_reading_a_part(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch, parts = _batch(), _parts(2)
    await _carry(ch, batch, dict(enumerate(parts)))
    cap = len(DELTA) - 1
    monkeypatch.setattr(settings, "code_scip_max_batch_bytes", cap)
    result = await _apply_pass()
    assert result.batches_failed == 1 and ch.reads == 0 and ch.decoded_in == []
    status = await _status(batch)
    assert status.status == "failed"
    assert status.error == (
        f"VALIDATION_FAILED: the batch's parts are {len(DELTA)} bytes, past {cap} "
        "(code_scip_max_batch_bytes); an operator can raise LOOM_CODE_SCIP_MAX_BATCH_BYTES, "
        "with about 20 times it in the apply worker's memory, then run `loom code scip-retry` "
        "on the batch"
    )


async def test_the_retention_sweep_deletes_old_jobs_bounded_by_rows(ch: _ClickHouse) -> None:
    large, small, leased, young = _batch(), _batch(), _batch(), _batch()
    for batch, parts in ((large, 512), (leased, 1)):
        await _upload(batch, 0, total=parts, payload="p")
    await _upload(small, 0, total=1, payload=DELTA)
    await _upload(young, 0, total=1, payload=DELTA)
    big = job_id(KIND, large, NS)
    await pg.execute(
        "INSERT INTO loom.job_part_hashes (org, job_id, seq, payload_hash, bytes) "
        "SELECT $1, $2, s, 'h', 1 FROM generate_series(1, 511) AS s",
        ORG,
        big,
    )
    await pg.execute(
        "UPDATE loom.jobs SET payload = jsonb_set(payload, '{received}', '512') WHERE id = $1",
        big,
    )
    old = [job_id(KIND, b, NS) for b in (large, small, leased)]
    await pg.execute(
        "UPDATE loom.jobs SET created_at = now() - interval '31 days', "
        "fenced_until = now() - interval '1 hour' WHERE id = ANY($1)",
        old,
    )
    await pg.execute(  # the large one first
        "UPDATE loom.jobs SET created_at = created_at - interval '1 minute' WHERE id = $1", big
    )
    await pg.execute(  # an upload of this one holds its lease
        "UPDATE loom.jobs SET fenced_until = now() + interval '60 seconds' WHERE id = $1",
        job_id(KIND, leased, NS),
    )
    # A pass whose workers term has ended deletes nothing.
    with election_fence.bound(election_fence.NO_TERM):
        assert await pg_scip_jobs.sweep(500, None) == (0, None)
    # The large job's rows reach the bound: the statement takes no more, and its count,
    # the job and its 512 hash rows, says the sweep is not caught up.
    n, last = await pg_scip_jobs.sweep(500, None)
    assert n == 513 and await _job(large) is None and await _job(small) is not None
    assert await _hashes(large) == {}
    n, last = await pg_scip_jobs.sweep(500, last)
    assert n == 2 and await _job(small) is None  # the job and its one hash row
    assert await _job(leased) is not None and await _job(young) is not None
    assert await pg_scip_jobs.due_age(None) > 0


async def test_the_retention_workers_row_runs_the_sweep_under_its_own_gauge_label(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg_pipeline, "_sweep_backlogs", {})
    old, young = _batch(), _batch()
    for batch in (old, young):
        await _upload(batch, 0)
        await _upload(batch, 1)
    await pg.execute(
        "UPDATE loom.jobs SET created_at = now() - interval '31 days', "
        "fenced_until = now() - interval '1 hour' WHERE id = $1",
        job_id(KIND, old, NS),
    )
    name = "code_pg_retention_sweep"
    assert name in registry.enabled_worker_names()
    ctx = pass_context.begin(name)
    try:
        run = await registry.worker_spec(name).pass_callable()
    finally:
        pass_context.clear()
    # the job and its two hash rows; the row's second sweep finds no shipped index
    assert run.deleted == {"expired_scip_rows": 3, "expired_paths_rows": 0}
    assert await _job(old) is None and await _hashes(old) == {}
    assert await _job(young) is not None and len(await _hashes(young)) == 2
    assert list(json.loads(ctx.cursor)) == ["expired_scip_rows", "expired_paths_rows"]
    # Read before the delete, under a label of each kind's own: the memory worker's `jobs`
    # sweeps would overwrite a plain `jobs` reading, and so would the other kind.
    assert list(pg_pipeline._sweep_backlogs) == ["jobs:code_scip", "jobs:code_paths"]
    assert pg_pipeline._sweep_backlogs["jobs:code_scip"][0] > 0
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    assert name not in registry.enabled_worker_names()


async def test_an_orgs_deletion_deletes_hash_rows_in_batches_before_its_jobs(
    ch: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_scip_max_parts", 600)
    batch = _batch()
    await _upload(batch, 0, total=600, payload="p")
    await pg.execute(
        "INSERT INTO loom.job_part_hashes (org, job_id, seq, payload_hash, bytes) "
        "SELECT $1, $2, s, 'h', 1 FROM generate_series(1, 599) AS s",
        ORG,
        job_id(KIND, batch, NS),
    )
    order = [b.table for b in org_scope.PG_ORG_BATCHES]
    assert order.index("loom.job_part_hashes") < order.index("loom.jobs")
    (hashes,) = [b for b in org_scope.PG_ORG_BATCHES if b.table == "loom.job_part_hashes"]
    rounds, after = 0, None
    while True:
        async with pg.transaction() as conn:
            _, _, after = await org_scope.delete_pg_batch(conn, ORG, hashes, after, 100)
        if after is None:
            break
        rounds += 1
    assert rounds == 6 and await _hashes(batch) == {}
    assert await _job(batch) is not None


async def test_a_namespace_erasure_deletes_the_jobs_with_their_hash_rows(
    ch: _ClickHouse,
) -> None:
    batch = _batch()
    await _upload(batch, 0, total=2)
    await pg.execute("UPDATE loom.jobs SET fenced_until = now() - interval '1 hour'")
    assert (await steps_pg.pg_residue(ORG, "namespace", [NS]))["pg:loom.jobs"] == 1
    assert await steps_pg.delete_pg_cell_jobs_by_namespace(ORG, NS) == 1
    assert await _job(batch) is None and await _hashes(batch) == {}
    with pytest.raises(NotFoundError):
        await _status(batch)
