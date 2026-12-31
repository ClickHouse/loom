"""The check memory.delete_version owes after its tombstone, under each authority.

Under Postgres it is a job of kind `delete_version_check` that the tombstone's commit
inserts (`server/memory/store/pg_delete_checks.py`): no statement names
loom.delete_version_checks, a finished check deletes its ready jobs by its dedup key, a
retry finds an open job, and the worker claims each job and runs it under the job's lease,
failing a run that outlasted it. ClickHouse-only records each check in
loom.delete_version_checks inside its tombstone's write fence, after the removal's record
and before the tombstone, and reads the owed ones from there. The
statements run against Postgres in tests/integration/test_delete_version_jobs_pg.py.

Either record holds the caller's choice, `refuse_value`: false for a withdrawal
(`withdraw_version`), and a record without it is a refusing delete's.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

import server.memory.store as memory_repo
from server.core import ch as ch_core
from server.core import governance_journal, jobs, naming, pg, rmt_carry
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters
from server.memory.api.models_crud import MemoryDeleteVersionInput, MemoryDeleteVersionOutput
from server.memory.app import handlers
from server.memory.store import delete_checks, key_write_lock, pg_delete_checks, pg_memory, rows
from server.memory.workers import delete_version_check
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

STANDS = MemoryDeleteVersionOutput(tombstoned=True, version=20)


def _head(value: str = "first", version: int = 10) -> rows.MemoryRow:
    return rows.MemoryRow(
        org="org",
        namespace="ns",
        agent="agent",
        user_id="u1",
        session_id="-",
        memory_key="key",
        memory_type="semantic",
        value=value,
        confidence=1.0,
        version=version,
        created_at=datetime(2026, 1, 1),
        memory_id="00000000-0000-0000-0000-000000000001",
        pinned=False,
        expires_at=None,
    )


def _check(**over: Any) -> dict[str, Any]:
    check = {
        "org": "org",
        "namespace": "ns",
        "agent": "agent",
        "user_id": "u1",
        "session_id": "-",
        "memory_key": "key",
        "checked": 10,
        "tombstone": 20,
        "checked_state_sha256": delete_checks.checked_state_sha256(_head()),
        "refuse_value": True,
    }
    return {**check, **over}


def _delete(**fields: Any) -> MemoryDeleteVersionInput:
    return MemoryDeleteVersionInput(
        org="org",
        namespace="ns",
        agent="agent",
        user_id="u1",
        memory_key="key",
        version=10,
        **fields,
    )


def _identity() -> rows.Identity:
    return rows.Identity(org="org", namespace="ns", agent="agent", user_id="u1")


def _job(
    check: dict[str, Any] | None = None,
    *,
    left_s: float = 60,
    org: str = "org",
    age: timedelta = timedelta(0),
) -> jobs.Job:
    spec = pg_delete_checks.job(check or _check())
    return jobs.Job(
        org=org,
        id=uuid4(),
        kind=spec.kind,
        namespace=spec.namespace,
        payload=dict(spec.payload),
        attempts=1,
        token=1,
        created_at=datetime.now(UTC) - age,
        deadline=time.monotonic() + left_s,
    )


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    return RecordingCH(strict=False).install(monkeypatch)


@pytest.fixture
def tombstones(monkeypatch: pytest.MonkeyPatch) -> list[list[jobs.Spec]]:
    """The jobs each tombstone's commit carries; the head read finds `_head()`. On
    ClickHouse the write fence's checks pass and it runs the step it is given before the
    tombstone (`before_write`: the removal's record, then the check's row)."""
    caused: list[list[jobs.Spec]] = []

    async def insert(rows: Any, read: Any, **kw: Any) -> int:
        if (admitted := kw.get("before_write")) is not None:
            await admitted()
        caused.append(list(kw.get("caused", ())))
        return 0

    async def head(*_: Any, **__: Any) -> rows.MemoryRow:
        return _head()

    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", insert)
    monkeypatch.setattr(memory_repo, "get_by_key", head)
    # A recovery's head read (`handlers._strong_head`).
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", head)
    return caused


def _closed(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    closed: list[dict[str, Any]] = []

    async def close(check: dict[str, Any]) -> int:
        closed.append(check)
        return 1

    monkeypatch.setattr(pg_delete_checks, "close", close)
    return closed


# ------------------------------------------------------------------ the delete's own check


@pytest.mark.usefixtures("postgres")
async def test_the_tombstones_commit_carries_the_check_and_clickhouse_takes_no_record(
    monkeypatch: pytest.MonkeyPatch, ch: RecordingCH, tombstones: list[list[jobs.Spec]]
) -> None:
    async def finish(existing: Any, check: dict[str, Any], **_: Any) -> Any:
        return STANDS

    monkeypatch.setattr(handlers, "finish_delete_check", finish)
    monkeypatch.setattr(settings, "delete_version_check_grace_seconds", 45)
    assert await handlers._delete_version_locked(_delete(), _identity()) == STANDS
    ((spec,),) = tombstones
    assert (spec.org, spec.kind, spec.namespace, spec.fair_key, spec.delay_s) == (
        "org",
        "delete_version_check",
        "ns",
        "ns",
        45,
    )
    owed = spec.payload["users"]["u1"]
    assert owed["tombstone"] > 10
    check = _check(tombstone=owed["tombstone"])
    assert owed == {k: v for k, v in check.items() if k not in ("org", "namespace", "user_id")}
    assert spec.dedup_key == pg_delete_checks.dedup_key(check)
    assert ch.calls == []


async def test_clickhouse_only_records_the_check_before_the_tombstone(
    monkeypatch: pytest.MonkeyPatch, ch: RecordingCH, tombstones: list[list[jobs.Spec]]
) -> None:
    """Fails when the check's `done = 0` row goes before the write fence's checks passed,
    where a refused tombstone would leave it owed, or after the tombstone, where a failure
    between them would leave nothing to finish the delete."""
    insert = memory_repo.insert_versions_over_heads
    at_tombstone: list[list[int]] = []

    async def after_the_record(rows: Any, read: Any, **kw: Any) -> int:
        assert ch.inserted(delete_checks.TABLE) == []  # none before the fence's checks
        step = kw["before_write"]

        async def admitted() -> None:
            await step()
            at_tombstone.append([r["done"] for r in ch.inserted(delete_checks.TABLE)])

        return await insert(rows, read, **{**kw, "before_write": admitted})

    async def finish(existing: Any, check: dict[str, Any], **_: Any) -> Any:
        await handlers._close_check(check)
        return STANDS

    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", after_the_record)
    monkeypatch.setattr(handlers, "finish_delete_check", finish)
    assert await handlers._delete_version_locked(_delete(), _identity()) == STANDS
    # The tombstone, which carries no job, is sent once the done = 0 row is in.
    assert at_tombstone == [[0]] and tombstones == [[]]
    assert [s.table for s in ch.calls] == [delete_checks.TABLE] * 2
    assert [r["done"] for r in ch.inserted(delete_checks.TABLE)] == [0, 1]
    record = ch.calls[0].rows[0]
    assert record == {**_check(tombstone=record["tombstone"]), "done": 0}


@pytest.mark.usefixtures("postgres")
async def test_a_check_that_fails_after_the_commit_answers_503_and_leaves_its_job(
    monkeypatch: pytest.MonkeyPatch, tombstones: list[list[jobs.Spec]]
) -> None:
    closed = _closed(monkeypatch)

    async def finish(*_: Any, **__: Any) -> Any:
        raise RuntimeError("ClickHouse is away")

    monkeypatch.setattr(handlers, "finish_delete_check", finish)
    with pytest.raises(handlers._DeleteDeferred):
        await handlers._delete_version_locked(_delete(), _identity())
    assert len(tombstones) == 1 and len(tombstones[0]) == 1
    assert closed == []


@pytest.mark.usefixtures("postgres")
async def test_a_finished_check_closes_its_jobs_by_its_dedup_key(
    monkeypatch: pytest.MonkeyPatch, ch: RecordingCH
) -> None:
    closed = _closed(monkeypatch)

    async def nothing(*_: Any, **__: Any) -> Any:
        return None

    async def retired(*_: Any, **__: Any) -> tuple[int, int]:
        return 0, 0

    monkeypatch.setattr(handlers, "_key_moved_on", nothing)
    monkeypatch.setattr(handlers, "_history_in_clickhouse", nothing)
    monkeypatch.setattr(handlers, "_retire_derived", retired)
    monkeypatch.setattr(handlers.webhooks, "announce", nothing)
    out = await handlers.finish_delete_check(_head(), _check())
    assert out.tombstoned and closed == [_check()]
    assert ch.inserted(delete_checks.TABLE) == []


@pytest.mark.usefixtures("postgres")
async def test_a_refused_tombstone_owes_its_job_to_the_replacement_tombstone(
    monkeypatch: pytest.MonkeyPatch, tombstones: list[list[jobs.Spec]]
) -> None:
    """The refused commit rolled its job back with it, so the replacement's commit carries
    the job; a retry's and the worker's replacement carry none, since their job exists."""
    insert = memory_repo.insert_versions_over_heads
    refused = [True]

    async def refuse_once(rows: Any, read: Any, **kw: Any) -> int:
        await insert(rows, read, **kw)
        if refused and refused.pop():
            raise pg_memory.AdmissionContendedError("head changed")
        return 0

    async def history(*_: Any, **__: Any) -> list[rows.MemoryRow]:
        return [_head()]

    async def nothing_after(*_: Any, **__: Any) -> tuple[list[int], list[int]]:
        return [], []

    async def finish(existing: Any, check: dict[str, Any], **kw: Any) -> Any:
        return STANDS

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def recovered(*_: Any, **__: Any) -> Any:
        return _head().model_copy(
            update={
                "tombstoned_at": datetime(2026, 1, 2),
                "source_trace": handlers.delete_version_trace(10),
            }
        )

    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", refuse_once)
    monkeypatch.setattr(memory_repo, "fetch_version_rows", history)
    monkeypatch.setattr(handlers, "_after_checked", nothing_after)
    monkeypatch.setattr(handlers, "_history_in_clickhouse", nothing)
    monkeypatch.setattr(handlers, "_version_row", recovered)
    monkeypatch.setattr(handlers, "finish_delete_check", finish)
    monkeypatch.setattr(handlers, "_above_lift_band", lambda v: v + 1)
    assert await handlers._delete_version_locked(_delete(), _identity()) == STANDS
    key = pg_delete_checks.dedup_key(_check())
    assert [[s.dedup_key for s in c] for c in tombstones] == [[key], [key]]

    tombstones.clear()
    await handlers.rerun_delete_check(_check())
    assert tombstones == [[]]


# ------------------------------------------------------------------------- a retry


@pytest.mark.usefixtures("postgres")
@pytest.mark.parametrize("found", [True, False])
@pytest.mark.parametrize("withdraw", [False, True], ids=["a_delete", "a_withdrawal"])
async def test_a_retry_runs_the_check_of_an_open_job(
    monkeypatch: pytest.MonkeyPatch, ch: RecordingCH, found: bool, withdraw: bool
) -> None:
    """The lookup binds the name of the call's own choice, under the namespace and under
    its derived shadow whatever the first finds, and runs the namespace's check. Fails
    when a retry looks its check up under a name that holds no choice: it would run, or
    answer for, the open check of the other choice's removal of the version. Fails too
    when a check found under the namespace skips the shadow's lookup: the statements sent
    would tell where a check the caller may not be served is filed."""
    own = _check(refuse_value=not withdraw)
    looked: list[tuple[Any, ...]] = []
    ran: list[dict[str, Any]] = []

    async def gone(*_: Any, **__: Any) -> None:
        return None

    async def fetchrow(sql: str, *args: Any) -> Any:
        looked.append((sql, *args))
        # With `found`, each name holds an open job of the version: the namespace's runs.
        spec = pg_delete_checks.job({**own, "namespace": args[-1]})
        return {"namespace": args[-1], "payload": spec.payload} if found else None

    async def rerun(check: dict[str, Any], **kw: Any) -> Any:
        ran.append(check)
        return STANDS

    monkeypatch.setattr(memory_repo, "get_by_key", gone)
    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    monkeypatch.setattr(handlers, "rerun_delete_check", rerun)
    out = await handlers._delete_version_locked(_delete(withdraw_version=withdraw), _identity())
    names = ["ns", naming.shadow_of("ns")]
    assert [args for _sql, *args in looked] == [
        ["org", pg_delete_checks.dedup_key({**own, "namespace": name}), name] for name in names
    ]
    other = _check(refuse_value=withdraw)
    for sql, *args in looked:
        assert args[1] != pg_delete_checks.dedup_key({**other, "namespace": args[2]})
        assert "state IN ('ready', 'running')" in sql and "ORDER BY created_at, id LIMIT 1" in sql
    if found:
        assert out == STANDS and ran == [{**own, "done": 0}]
    else:
        assert out == MemoryDeleteVersionOutput(tombstoned=False, found=False) and ran == []
    assert ch.calls == []


async def test_a_key_postgres_cannot_store_has_no_open_job(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetchrow(*_: Any) -> Any:
        raise AssertionError("no statement for a key Postgres cannot store")

    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    ident = ("org", "ns", "a", "u1", "-", "k\x00")
    assert await pg_delete_checks.find_open(*ident, checked=1, refuse_value=True) is None


# --------------------------------------------------------------------- the statements


async def test_the_close_binds_the_insert_bound_where_quiet_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[Any, ...]] = []

    async def fetchval(sql: str, *args: Any) -> int:
        sent.append((sql, *args))
        return 2

    monkeypatch.setattr(pg, "fetchval", fetchval)
    monkeypatch.setattr(pg, "insert_bound_s", lambda: 7.5)
    assert await pg_delete_checks.close(_check()) == 2
    ((sql, *args),) = sent
    assert args == ["org", 7.5, pg_delete_checks.dedup_key(_check())]
    assert jobs.QUIET in sql and "$2::float8" in jobs.QUIET
    assert "j.dedup_key = $3 AND j.state = 'ready'" in sql


# What the function gives for `_check()` on a build that does not read a check's choice.
_NAME_WITHOUT_A_CHOICE = "67ee2ade8c209523874b65ef6e6037fcf0b75f369bbc0d63ad9b9c1c9079a671"


def test_a_checks_name_is_its_key_version_identity_and_a_withdrawals_choice() -> None:
    """A refusing delete's name is the one a build that does not read the choice computes,
    so both builds find and close the same job, and a check that holds no choice has it
    too. Fails when that name drifts, and when a withdrawal shares it: the removal that
    loses to the other choice would close the job of the one that won."""
    key = pg_delete_checks.dedup_key(_check())
    assert key == _NAME_WITHOUT_A_CHOICE
    no_choice = {k: v for k, v in _check().items() if k != "refuse_value"}
    assert pg_delete_checks.dedup_key(no_choice) == key
    assert key == pg_delete_checks.dedup_key(_check(tombstone=99))
    for other in ({"checked": 11}, {"user_id": "u2"}, {"namespace": "n2"}, {"session_id": "s"}):
        assert pg_delete_checks.dedup_key(_check(**other)) != key
    withdrawn = pg_delete_checks.dedup_key(_check(refuse_value=False))
    assert withdrawn != key
    # The stored choice reads back as a boolean or as the column's 0.
    assert withdrawn == pg_delete_checks.dedup_key(_check(refuse_value=0, tombstone=99))
    assert pg_delete_checks.job(_check(refuse_value=False)).dedup_key == withdrawn


@pytest.mark.parametrize(
    ("choice", "refusing"),
    [
        ({}, True),
        ({"refuse_value": None}, True),
        ({"refuse_value": 1}, True),
        ({"refuse_value": True}, True),
        ({"refuse_value": 0}, False),
        ({"refuse_value": False}, False),
    ],
    ids=["absent", "null", "one", "true", "zero", "false"],
)
def test_a_check_refuses_unless_its_choice_is_a_withdrawals(
    choice: dict[str, Any], refusing: bool
) -> None:
    """Fails when a check whose choice is missing or null reads as a withdrawal, the
    weaker promise, and when a ClickHouse row's 0 or a job's false reads as a delete. The
    job's name and the choice its payload holds follow the same reading."""
    check = {**{k: v for k, v in _check().items() if k != "refuse_value"}, **choice}
    assert delete_checks.refuses(check) is refusing
    spec = pg_delete_checks.job(check)
    assert spec.payload["users"]["u1"]["refuse_value"] is refusing
    assert (spec.dedup_key == _NAME_WITHOUT_A_CHOICE) is refusing


def test_a_jobs_payload_reads_back_as_its_check() -> None:
    spec = pg_delete_checks.job(_check())
    assert pg_delete_checks.check_of("org", "ns", spec.payload) == {**_check(), "done": 0}


@pytest.mark.usefixtures("postgres")
async def test_a_withdrawals_job_carries_its_choice(
    monkeypatch: pytest.MonkeyPatch, tombstones: list[list[jobs.Spec]]
) -> None:
    """Fails when the job a withdrawal's tombstone commits does not say it refuses nothing:
    the worker, a retry and the recovery read the choice from the job, and one without it
    is finished as a refusing delete."""

    async def finish(existing: Any, check: dict[str, Any], **_: Any) -> Any:
        return STANDS

    monkeypatch.setattr(handlers, "finish_delete_check", finish)
    assert await handlers._delete_version_locked(_delete(), _identity()) == STANDS
    withdrawn = _delete(withdraw_version=True)
    assert await handlers._delete_version_locked(withdrawn, _identity()) == STANDS
    (deleted,), (withdrawal,) = tombstones
    # A JSON boolean in the payload, not the row's 0 or 1 and not a string.
    assert deleted.payload["users"]["u1"]["refuse_value"] is True
    assert withdrawal.payload["users"]["u1"]["refuse_value"] is False
    read = pg_delete_checks.check_of("org", "ns", withdrawal.payload)
    assert read["refuse_value"] is False and not delete_checks.refuses(read)

    def choice(check: dict[str, Any]) -> Any:
        return pg_delete_checks.job(check).payload["users"]["u1"]["refuse_value"]

    # A check read from ClickHouse holds 0 or 1, and one an older build recorded holds no
    # choice: its job is a refusing delete's, and so is a job whose payload holds none.
    assert choice(_check(refuse_value=0)) is False and choice(_check(refuse_value=1)) is True
    no_choice = {k: v for k, v in _check().items() if k != "refuse_value"}
    assert choice(no_choice) is True
    older = {k: v for k, v in deleted.payload["users"]["u1"].items() if k != "refuse_value"}
    assert delete_checks.refuses(pg_delete_checks.check_of("org", "ns", {"users": {"u1": older}}))


async def test_clickhouse_only_records_a_withdrawals_choice_and_reads_it_back(
    monkeypatch: pytest.MonkeyPatch, ch: RecordingCH, tombstones: list[list[jobs.Spec]]
) -> None:
    """Fails when the row of a withdrawal's check does not hold `refuse_value = 0`, on
    its `done = 0` row and on the `done = 1` row that replaces it, when a delete's row
    holds another value than 1, or when a read that feeds a recovery (a retry's, the
    worker's, the boot carry's) leaves the column out."""

    async def finish(existing: Any, check: dict[str, Any], **_: Any) -> Any:
        await handlers._close_check(check)
        return STANDS

    monkeypatch.setattr(handlers, "finish_delete_check", finish)
    withdrawn = _delete(withdraw_version=True)
    assert await handlers._delete_version_locked(withdrawn, _identity()) == STANDS
    assert await handlers._delete_version_locked(_delete(), _identity()) == STANDS
    written = [(r["done"], r["refuse_value"]) for r in ch.inserted(delete_checks.TABLE)]
    assert written == [(0, 0), (1, 0), (0, 1), (1, 1)]
    ch.calls.clear()
    ident = ("org", "ns", "agent", "u1", "-", "key")
    await memory_repo.find_delete_check(*ident, checked=10, refuse_value=False)
    await memory_repo.pending_delete_checks(older_than_seconds=60, limit=5)
    await delete_checks.owed_after(None, limit=5, ch=ch)
    reads = ch.statements(delete_checks.TABLE)
    assert len(reads) == 3
    for read in reads:
        assert "refuse_value" in read.sql.split("FROM", 1)[0]
    # A retry's lookup reads the checks of its own choice alone.
    assert "AND refuse_value = {refuses:UInt8}" in reads[0].sql
    assert reads[0].params["refuses"] == 0


def test_the_withdrawal_gate_names_the_migration_that_adds_the_choice() -> None:
    """Fails when the gate waits for another schema version than the one whose migration
    adds the column, as a renumbered file would leave it: a withdrawal would then be taken
    while a replica that does not read the choice still serves."""
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    [gate] = migrations.glob(f"{delete_checks.WITHDRAWAL_MIGRATION:03d}_*.sql")
    statement = " ".join(gate.read_text().split())
    assert "ALTER TABLE loom.delete_version_checks ADD COLUMN IF NOT EXISTS refuse_value" in (
        statement
    )
    assert "refuse_value UInt8 DEFAULT 1;" in statement  # a row without it refuses


async def test_clickhouse_only_closes_with_its_done_row_and_reads_with_final(
    ch: RecordingCH,
) -> None:
    await handlers._close_check(_check())
    assert [r["done"] for r in ch.inserted(delete_checks.TABLE)] == [1]
    ident = ("org", "ns", "agent", "u1", "-", "key")
    await memory_repo.find_delete_check(*ident, checked=10, refuse_value=True)
    await memory_repo.pending_delete_checks(older_than_seconds=60, limit=5)
    reads = ch.statements(delete_checks.TABLE)
    assert len(reads) == 2 and all(f"{delete_checks.TABLE} FINAL" in s.sql for s in reads)


# ----------------------------------------------------------------------- the worker


class _Jobs:
    """The jobs table as the worker sees it: the claims it makes and how it ends each."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, queued: list[jobs.Job]) -> None:
        self.queued = list(queued)
        self.claims: list[dict[str, Any]] = []
        self.ended: list[tuple[str, jobs.Job, dict[str, Any]]] = []
        self.lost: set[Any] = set()
        monkeypatch.setattr(jobs, "claim", self.claim)
        monkeypatch.setattr(jobs, "complete", self.complete)
        monkeypatch.setattr(jobs, "fail", self.fail)

        async def no_sweep(*_: Any, **__: Any) -> int:
            raise AssertionError("the worker's pass sweeps nothing")

        monkeypatch.setattr(jobs, "sweep", no_sweep)
        monkeypatch.setattr(jobs, "sweep_enqueued", no_sweep)

    async def claim(self, kind: str, **kw: Any) -> tuple[str | None, list[jobs.Job]]:
        self.claims.append({"kind": kind, **kw})
        if not self.queued:
            return None, []
        job = self.queued.pop(0)
        return job.org, [job]

    async def complete(self, job: jobs.Job, **_: Any) -> None:
        self._end("complete", job, {})

    async def fail(self, job: jobs.Job, error: str, **kw: Any) -> None:
        self._end("fail", job, {"error": error, **kw})

    def _end(self, how: str, job: jobs.Job, kw: dict[str, Any]) -> None:
        if job.id in self.lost:
            raise jobs.JobLost(str(job.id))
        self.ended.append((how, job, kw))


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Postgres; the key locks each run takes, and no ClickHouse table of checks read."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    locks: list[str] = []

    def hold(*key: str) -> Any:
        locks.append(key[-1])
        return contextlib.nullcontext()

    async def no_owed(**_: Any) -> Any:
        raise AssertionError("no ClickHouse table of checks is read")

    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", hold)
    monkeypatch.setattr(memory_repo, "pending_delete_checks", no_owed)
    yield locks


async def test_a_pass_claims_one_job_at_a_time_and_runs_each_under_its_lease(
    monkeypatch: pytest.MonkeyPatch, worker: list[str]
) -> None:
    queued = [_job(org="a"), _job(_check(memory_key="k2", user_id="u2"), org="b"), _job(org="c")]
    table = _Jobs(monkeypatch, queued)
    monkeypatch.setattr(settings, "delete_version_check_batch_size", 2)
    monkeypatch.setattr(settings, "pg_projection_wait_ms", 600_000)
    runs: list[tuple[Any, ...]] = []
    scopes: list[ReadFilters] = []

    async def rerun(check: dict[str, Any], **kw: Any) -> Any:
        runs.append((check["memory_key"], kw["deadline"], rmt_carry.lease_end()))
        scopes.append(request_scope())
        return STANDS

    monkeypatch.setattr(handlers, "rerun_delete_check", rerun)
    assert await delete_version_check.run_pass() == 2
    # The deleting token's bound is not kept: the restore counts the user the delete named.
    assert scopes == [
        ReadFilters(scope="own_user", user_id="u1", session_id=None),
        ReadFilters(scope="own_user", user_id="u2", session_id=None),
    ]
    assert [(c["kind"], c["limit"], c["lease_s"], c["after"]) for c in table.claims] == [
        ("delete_version_check", 1, 120.0, None),
        ("delete_version_check", 1, 120.0, "a"),
    ]
    assert worker == ["key", "k2"]
    # The wait is the job's deadline when it comes first, and every insert is held to it.
    assert runs == [
        (k, j.deadline, j.deadline) for k, j in zip(["key", "k2"], queued[:2], strict=True)
    ]
    assert [(how, job) for how, job, _ in table.ended] == [("complete", j) for j in queued[:2]]


async def test_a_run_that_starts_past_its_lease_sends_nothing_and_runs_again(
    monkeypatch: pytest.MonkeyPatch, worker: list[str]
) -> None:
    table = _Jobs(monkeypatch, [_job(left_s=-1)])
    monkeypatch.setattr(settings, "delete_version_check_interval_seconds", 33)

    async def rerun(*_: Any, **__: Any) -> Any:
        raise AssertionError("ran past its lease")

    monkeypatch.setattr(handlers, "rerun_delete_check", rerun)
    assert await delete_version_check.run_pass() == 0
    ((how, _, kw),) = table.ended
    assert how == "fail" and kw["retry_after_s"] == 33


async def test_a_run_that_outlasts_its_lease_is_failed_not_completed(
    monkeypatch: pytest.MonkeyPatch, worker: list[str]
) -> None:
    """Every insert of a run is best-effort: one its lease's end refused is logged and the
    run returns normally, so the worker reads the clock and the check runs again."""
    job = _job()
    table = _Jobs(monkeypatch, [job])
    monkeypatch.setattr(settings, "delete_version_check_interval_seconds", 33)
    now = [time.monotonic()]
    monkeypatch.setattr(delete_version_check, "time", SimpleNamespace(monotonic=lambda: now[0]))

    async def rerun(*_: Any, **__: Any) -> Any:
        now[0] = job.deadline + 1  # its later inserts were refused
        return STANDS

    monkeypatch.setattr(handlers, "rerun_delete_check", rerun)
    assert await delete_version_check.run_pass() == 0
    ((how, _, kw),) = table.ended
    assert (how, kw) == ("fail", {"error": "the run outlasted its lease", "retry_after_s": 33})


async def test_a_failed_run_is_retried_and_a_lost_job_is_skipped(
    monkeypatch: pytest.MonkeyPatch, worker: list[str]
) -> None:
    broken, fenced = _job(_check(memory_key="broken")), _job()
    table = _Jobs(monkeypatch, [broken, fenced])
    table.lost.add(fenced.id)
    monkeypatch.setattr(settings, "delete_version_check_interval_seconds", 33)

    async def rerun(check: dict[str, Any], **_: Any) -> Any:
        if check["memory_key"] == "broken":
            raise RuntimeError("ClickHouse is away")
        return STANDS

    monkeypatch.setattr(handlers, "rerun_delete_check", rerun)
    # A run whose job an erasure fenced is not counted as finished.
    assert await delete_version_check.run_pass() == 0
    ((how, job, kw),) = table.ended
    assert (how, job, kw["retry_after_s"]) == ("fail", broken, 33)


@pytest.mark.parametrize(
    ("age", "retry"),
    [(pg_delete_checks.KEPT - timedelta(hours=1), 33), (pg_delete_checks.KEPT, None)],
)
async def test_a_run_that_fails_once_its_job_is_kept_long_fails_it_for_good(
    monkeypatch: pytest.MonkeyPatch, worker: list[str], age: timedelta, retry: int | None
) -> None:
    """Retried every interval, a check that fails at every run would never go quiet for the
    retention sweep: once its job is `KEPT` old the failure is final, and the sweep deletes
    it, as ClickHouse-only's TTL drops an owed row."""
    table = _Jobs(monkeypatch, [_job(age=age)])
    monkeypatch.setattr(settings, "delete_version_check_interval_seconds", 33)

    async def rerun(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the recovered tombstone no longer matches its check")

    monkeypatch.setattr(handlers, "rerun_delete_check", rerun)
    assert await delete_version_check.run_pass() == 0
    ((how, _, kw),) = table.ended
    assert (how, kw["retry_after_s"]) == ("fail", retry)


async def test_clickhouse_only_reads_its_table_and_claims_no_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owed: list[dict[str, Any]] = []

    async def pending(**kw: Any) -> list[dict[str, Any]]:
        owed.append(kw)
        return []

    async def no_claim(*_: Any, **__: Any) -> Any:
        raise AssertionError("ClickHouse-only has no jobs")

    monkeypatch.setattr(memory_repo, "pending_delete_checks", pending)
    monkeypatch.setattr(jobs, "claim", no_claim)
    assert await delete_version_check.run_pass() == 0
    assert owed == [
        {
            "older_than_seconds": settings.delete_version_check_grace_seconds,
            "limit": settings.delete_version_check_batch_size,
        }
    ]


async def test_clickhouse_only_runs_each_owed_check_under_the_user_it_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owed = [_check(), _check(memory_key="k2", user_id="u2")]
    scopes: list[ReadFilters] = []

    async def pending(**_: Any) -> list[dict[str, Any]]:
        return owed

    async def rerun(check: dict[str, Any], **_: Any) -> Any:
        scopes.append(request_scope())
        return STANDS

    def hold(*_: str) -> Any:
        return contextlib.nullcontext()

    monkeypatch.setattr(memory_repo, "pending_delete_checks", pending)
    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", hold)
    monkeypatch.setattr(handlers, "rerun_delete_check", rerun)
    assert await delete_version_check.run_pass() == 2
    # One pass holds the checks of deletes naming two users: each restore counts its own.
    assert scopes == [
        ReadFilters(scope="own_user", user_id="u1", session_id=None),
        ReadFilters(scope="own_user", user_id="u2", session_id=None),
    ]


# ------------------------------------------------------ the owed check's journal path


@pytest.mark.parametrize("route", ["worker", "worker under Postgres", "retry"])
async def test_an_owed_check_deletes_a_procedures_runs_inside_its_deletes_journal_path(
    monkeypatch: pytest.MonkeyPatch, census_guard: Callable[[Any], None], route: str
) -> None:
    """The worker and a retry finish a delete whose first call recorded its removal and
    answered 503: what the removed version derived, a procedure's run ledger among it, is
    retired on that removal's path, as quorum writes, as the call itself retires it."""
    store = RecordingCH(strict=False).on("FROM loom.procedure_runs", [{"n": 3}])
    store.install(monkeypatch, "server.memory.app.handlers")
    at_delete: list[tuple[frozenset[str], bool]] = []
    send = store.execute

    async def execute(sql: str, *args: Any, **kw: Any) -> None:
        if "loom.procedure_runs" in sql:
            at_delete.append((governance_journal.scope_tables(), ch_core.quorum_writes_var.get()))
        await send(sql, *args, **kw)

    monkeypatch.setattr(store, "execute", execute)
    census_guard(store)
    procedure = _head().model_copy(update={"memory_type": "procedural"})
    tombstone = procedure.model_copy(
        update={
            "version": 20,
            "tombstoned_at": datetime(2026, 1, 2),
            "source_trace": handlers.delete_version_trace(10),
        }
    )

    async def history(*_: Any, **__: Any) -> list[rows.MemoryRow]:
        return [procedure, tombstone]

    async def nothing_after(*_: Any, **__: Any) -> tuple[list[int], list[int]]:
        return [], []

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def no_rows(*_: Any, **__: Any) -> list[Any]:
        return []

    async def owed(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [_check()]

    async def open_check(*_: Any, **__: Any) -> dict[str, Any]:
        return {**_check(), "done": 0}

    monkeypatch.setattr(memory_repo, "fetch_version_rows", history)
    monkeypatch.setattr(handlers, "_after_checked", nothing_after)
    monkeypatch.setattr(handlers.webhooks, "announce", nothing)
    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", lambda *_: contextlib.nullcontext())
    if route == "worker":
        monkeypatch.setattr(memory_repo, "pending_delete_checks", owed)
        assert await delete_version_check.run_pass() == 1
    elif route == "worker under Postgres":
        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(handlers, "_history_in_clickhouse", nothing)
        # The heads hold no other row of the key and no summary built from it.
        monkeypatch.setattr(pg, "fetch", no_rows)
        closed, table = _closed(monkeypatch), _Jobs(monkeypatch, [_job()])
        assert await delete_version_check.run_pass() == 1
        assert closed == [{**_check(), "done": 0}]
        assert [how for how, *_ in table.ended] == ["complete"]
    else:
        monkeypatch.setattr(memory_repo, "get_by_key", nothing)
        monkeypatch.setattr(memory_repo, "find_delete_check", open_check)
        assert await handlers.handle_memory_delete_version(_delete()) == STANDS

    assert governance_journal.bypasses() == []
    path = governance_journal.REMOVAL_PATHS["memory.delete_version"]
    assert at_delete == [(path.tables, True)]
    (sent,) = store.statements("ALTER TABLE loom.procedure_runs DELETE", kind="execute")
    assert sent.params == {"org": "org", "ns": "ns", "key": "key"}
    # Outside the removal's path the guard refuses the same delete.
    with pytest.raises(governance_journal.GovernanceBypass):
        await memory_repo.delete_procedure_runs_by_key("org", "ns", "key")


@pytest.mark.parametrize(
    ("route", "left", "writes"),
    [
        ("worker", "no tombstone", ["tombstone", "done"]),
        ("worker", "a write below the tombstone", ["copy-back", "done"]),
        ("retry", "a write below the tombstone", ["copy-back", "done"]),
    ],
)
async def test_an_owed_check_writes_inside_its_deletes_journal_path(
    monkeypatch: pytest.MonkeyPatch, route: str, left: str, writes: list[str]
) -> None:
    """The worker and a retry run a check whose delete recorded its removal in its first
    call: the tombstone the check writes again when the delete's own never landed, the
    copy it writes back above the tombstone for a write that landed below it, and the
    check's done row go inside that removal's path, as quorum writes, as they do when the
    first call runs the check."""
    RecordingCH(strict=False).install(monkeypatch, "server.memory.app.handlers")
    sent: list[tuple[str, frozenset[str], bool]] = []
    trace = handlers.delete_version_trace(10)
    tombstone = _head().model_copy(
        update={"version": 20, "tombstoned_at": datetime(2026, 1, 2), "source_trace": trace}
    )
    history = [_head()] if left == "no tombstone" else [_head(), _head("second", 15), tombstone]

    def seen(what: str) -> None:
        sent.append((what, governance_journal.scope_tables(), ch_core.quorum_writes_var.get()))

    async def versions(
        org: str, namespace: str, pairs: list[tuple[str, int]], **_: Any
    ) -> list[rows.MemoryRow]:
        return [r for r in history if (r.memory_key, r.version) in pairs]

    async def above(*_: Any, **__: Any) -> tuple[list[int], list[int]]:
        return [], ([] if left == "no tombstone" else [15])

    async def head(*_: Any, **kw: Any) -> rows.MemoryRow | None:
        # The retry's own read finds no live head; the recovery's finds the removed row.
        return _head() if kw.get("include_tombstoned") else None

    async def tombstoned(written: list[dict[str, Any]], *_: Any, **__: Any) -> int:
        seen("tombstone")
        history.append(tombstone.model_copy(update={"version": written[0]["version"]}))
        return 0

    async def copied(*_: Any, **__: Any) -> None:
        seen("copy-back")

    async def recorded(check: dict[str, Any], *, done: bool, **_: Any) -> None:
        seen("done" if done else "owed")

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def owed(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [_check()]

    async def open_check(*_: Any, **__: Any) -> dict[str, Any]:
        return {**_check(), "done": 0}

    monkeypatch.setattr(memory_repo, "fetch_version_rows", versions)
    monkeypatch.setattr(memory_repo, "get_by_key", head)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", head)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", tombstoned)
    monkeypatch.setattr(memory_repo, "record_delete_check", recorded)
    monkeypatch.setattr(handlers, "_after_checked", above)
    monkeypatch.setattr(handlers, "insert_memory_versions", copied)
    monkeypatch.setattr(handlers, "hear_new_rows", nothing)
    monkeypatch.setattr(handlers.webhooks, "announce", nothing)
    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", lambda *_: contextlib.nullcontext())
    if route == "worker":
        monkeypatch.setattr(memory_repo, "pending_delete_checks", owed)
        assert await delete_version_check.run_pass() == 1
    else:
        monkeypatch.setattr(memory_repo, "find_delete_check", open_check)
        answer = await handlers.handle_memory_delete_version(_delete())
        assert answer == MemoryDeleteVersionOutput(tombstoned=False, reason="version_changed")

    path = governance_journal.REMOVAL_PATHS["memory.delete_version"]
    assert sent == [(what, path.tables, True) for what in writes]


# -------------------------------------------------------------------- the retention


async def test_the_retention_sweeps_walk_finished_and_expired_checks_from_their_cursors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, ...]] = []
    after, last = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)

    def sweeper(name: str, n: int) -> Any:
        async def sweep(kind: str, keep_s: float, **kw: Any) -> tuple[int, datetime]:
            calls.append((name, kind, keep_s, kw))
            return n, last

        return sweep

    monkeypatch.setattr(jobs, "sweep", sweeper("finished", 2))
    monkeypatch.setattr(jobs, "sweep_enqueued", sweeper("enqueued", 3))
    assert await pg_delete_checks.sweep_finished(5, after) == (2, last)
    assert await pg_delete_checks.sweep_expired(5, after) == (3, last)
    assert calls == [
        ("finished", "delete_version_check", 0, {"limit": 5, "after": after}),
        ("enqueued", "delete_version_check", 30 * 86400.0, {"limit": 5, "after": after}),
    ]


async def test_each_sweeps_backlog_is_read_from_its_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[Any, ...]] = []

    async def fetchval(sql: str, *args: Any) -> None:
        sent.append(args)

    monkeypatch.setattr(pg, "fetchval", fetchval)
    monkeypatch.setattr(pg, "insert_bound_s", lambda: 80.0)
    after = datetime(2026, 1, 1, tzinfo=UTC)
    assert await pg_delete_checks.finished_age(after) == 0
    assert await pg_delete_checks.expired_age(after) == 0
    finished = list(jobs.FINISHED)
    assert sent == [(pg_delete_checks.KIND, 80.0, finished, 0.0, after), (30 * 86400.0, after)]
