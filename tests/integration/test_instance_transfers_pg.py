"""Instance transfers kept as Postgres jobs, on a database of the test's own (LOOM_PG_DSN),
with the ClickHouse side (the ledger, a bundle's parts and the org index) in memory: the
worker claims a transfer job once and runs it under its token, a run whose token was taken
writes nothing more, the handlers serve a ledger transfer and a job side by side, and an
org's erasure fences a job, waits out its run and deletes it
(server/identity/store/pg_transfers.py, server/cli/instance_jobs.py,
`drop_instance_transfers` in server/erasure/store/steps_ledgers.py)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from server.auth import machines
from server.cli import instance_export, instance_jobs
from server.cli.instance_bundle import SECTIONS, BundleWriter
from server.core import jobs, org_registry, pg
from server.core.errors import NotFoundError, PreconditionFailedError
from server.erasure.store import steps_ledgers
from server.identity.api.models_instance import (
    BundleGetPartInput,
    BundlePutPartInput,
    InstanceExportInput,
    TransferDeleteInput,
    TransferGetInput,
    TransferListInput,
)
from server.identity.app import instance_transfers as h
from server.identity.domain.instance_map import TRANSFER_JOB_KIND, TRANSFER_JOB_ORG
from server.identity.store import instance_transfers as store
from server.identity.store import pg_transfers
from server.operations.base import Role
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.asyncio

ADMIN = principal(
    Role.PLATFORM_ADMIN, org="ops", namespaces=(), subject="root@example.com", service_account=False
)


class _ClickHouse:
    """The ledger's latest version per id, a bundle's parts and the org index, in memory."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.parts: dict[tuple[str, int], bytes] = {}
        self.orgs: set[tuple[str, str]] = set()
        self.refused: list[str] = []
        self.leases: list[str] = []  # the KeeperMap leases taken

    async def write(self, row: dict[str, Any]) -> None:
        held = self.rows.get(row["id"])
        if held is None or row["version"] >= held["version"]:
            self.rows[row["id"]] = dict(row)

    async def get(self, transfer_id: str) -> dict[str, Any] | None:
        row = self.rows.get(transfer_id)
        return dict(row) if row else None

    async def recent(self, limit: int) -> list[dict[str, Any]]:
        listed = [r for r in self.rows.values() if r["status"] != "deleted"]
        return [{**r, "map_yaml": "", "result": ""} for r in listed][:limit]

    async def open_transfers(self, limit: int, idle_before: Any, **_: Any) -> list[dict[str, Any]]:
        return [r for r in self.rows.values() if r["status"] in ("queued", "running")][:limit]

    async def leftovers(self, limit: int) -> list[dict[str, Any]]:
        return []

    async def put_part(self, transfer_id: str, seq: int, data: bytes, expires_at: Any) -> None:
        self.parts[(transfer_id, seq)] = data

    async def part(self, transfer_id: str, seq: int) -> bytes:
        return self.parts.get((transfer_id, seq), b"")

    async def held_parts(self, transfer_id: str) -> list[int]:
        return sorted(seq for t, seq in self.parts if t == transfer_id)

    async def holding_parts(self, transfer_ids: list[str]) -> list[str]:
        return sorted({t for t, _ in self.parts if t in transfer_ids})

    async def index_orgs(self, transfer_id: str, orgs: list[str], expires_at: Any) -> None:
        self.orgs |= {(o, transfer_id) for o in orgs}

    async def drop_parts(self, transfer_id: str) -> None:
        self.parts = {k: v for k, v in self.parts.items() if k[0] != transfer_id}

    async def drop_older_versions(self, transfer_id: str, below: int = 0) -> None:
        pass

    async def erased_since(self, orgs: list[str], since: Any, **_: Any) -> list[str]:
        return []


@pytest.fixture
async def clickhouse(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[_ClickHouse]:
    fake = _ClickHouse()
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "instance_transfer_work_dir", str(tmp_path / "scratch"))
        monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
        for name in (
            "write",
            "get",
            "recent",
            "open_transfers",
            "leftovers",
            "put_part",
            "part",
            "held_parts",
            "holding_parts",
            "index_orgs",
            "drop_parts",
            "drop_older_versions",
            "erased_since",
        ):
            monkeypatch.setattr(store, name, getattr(fake, name))

        async def fleet_at(ch: Any, migration: int) -> bool:
            return True

        async def work_refused() -> list[str]:
            return fake.refused

        class _Lease:
            def __init__(self, name: str) -> None:
                self.name = name
                self.renewed_at = time.monotonic()

            @asynccontextmanager
            async def renewed(self) -> AsyncIterator[None]:
                yield

            async def release(self) -> None:
                pass

        async def take(name: str, **_: Any) -> _Lease:
            fake.leases.append(name)
            return _Lease(name)

        from server.core import leases

        monkeypatch.setattr(machines, "fleet_at", fleet_at)
        monkeypatch.setattr(org_registry, "work_refused", work_refused)
        monkeypatch.setattr(leases, "take", take)
        try:
            with acting_as(ADMIN):
                yield fake
        finally:
            await pg.close_pool()


def _bundle(out: Path, orgs: list[str]) -> dict[str, Any]:
    w = BundleWriter(out)
    w.original(b"# Runbook\n")
    for name in sorted(SECTIONS):
        with w.section(name):
            pass
    return w.finish(
        {
            "source": {"deployment_id": "dep-1", "authority": "postgres"},
            "exported_at": "2026-01-01T00:00:00+00:00",
            "orgs": orgs,
            "namespaces": {o: ["n"] for o in orgs},
            "content": {o: ["n"] for o in orgs},
            "counts": {},
            "left_behind": {"code_repos": [], "knowledge_sources": [], "rows": []},
        }
    )


async def _job(ch: _ClickHouse, kind: str, status: str, **fields: Any) -> str:
    """A transfer kept as a job, named by its orgs in the org index, as a build that writes
    new transfers as jobs queues one."""
    row = store.new_row(kind, status, "human:root@example.com", 72, **fields)
    job_id = str(await jobs.enqueue(TRANSFER_JOB_ORG, TRANSFER_JOB_KIND, pg_transfers.payload(row)))
    await ch.index_orgs(job_id, row["orgs"], row["expires_at"])
    return job_id


async def _state(job_id: str) -> Any:
    return await pg.fetchrow(
        "SELECT state, token, payload FROM loom.jobs WHERE org = $1 AND id = $2",
        TRANSFER_JOB_ORG,
        UUID(job_id),
    )


async def _pass() -> int:
    with acting_as(None):
        return await instance_jobs.run_pass()


async def _download(tid: str) -> bytes:
    first = await h.handle_get_part(BundleGetPartInput(transfer_id=tid, seq=0))
    rest = [
        await h.handle_get_part(BundleGetPartInput(transfer_id=tid, seq=s))
        for s in range(1, first.parts)
    ]
    return b"".join(base64.b64decode(p.data_b64) for p in (first, *rest))


async def test_two_runners_take_a_transfer_job_once_and_it_downloads_as_stored(
    clickhouse: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[list[str]] = []

    async def export(ch: Any, *, orgs: list[str], namespaces: Any, out: Path) -> dict[str, Any]:
        ran.append(orgs)
        await asyncio.sleep(0.2)  # the other runner's claim comes while this one runs
        return _bundle(out, orgs)

    monkeypatch.setattr(instance_export, "export", export)
    monkeypatch.setattr(instance_jobs, "BUNDLE_PART_BYTES", 1024)
    tid = await _job(clickhouse, "export", "queued", orgs=["acme"])
    assert sorted(await asyncio.gather(_pass(), _pass())) == [0, 1]
    assert ran == [["acme"]] and clickhouse.leases == []  # no KeeperMap lease
    row = await _state(tid)
    assert (row["state"], row["token"]) == ("done", 1)
    done = await h.handle_get(TransferGetInput(transfer_id=tid))
    assert (done.status, done.attempts) == ("ready", 1) and done.parts > 1
    data = await _download(tid)
    assert (len(data), hashlib.sha256(data).hexdigest()) == (done.size, done.sha256)
    assert await _pass() == 0  # nothing left due


async def test_a_run_whose_token_was_taken_writes_no_part_and_no_outcome(
    clickhouse: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def export(ch: Any, *, orgs: list[str], namespaces: Any, out: Path) -> dict[str, Any]:
        # Another claim takes the job, as one past a lease that lapsed would.
        await pg.execute("UPDATE loom.jobs SET token = token + 1 WHERE id = $1", UUID(tid))
        return _bundle(out, orgs)

    monkeypatch.setattr(instance_export, "export", export)
    tid = await _job(clickhouse, "export", "queued", orgs=["acme"])
    assert await _pass() == 1
    row = await _state(tid)
    # The run's `running` landed under its token; nothing after the token moved did.
    assert (row["state"], row["payload"]["status"], row["token"]) == ("running", "running", 2)
    assert clickhouse.parts == {}


async def test_a_ledger_transfer_and_a_job_are_served_side_by_side(
    clickhouse: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def export(ch: Any, *, orgs: list[str], namespaces: Any, out: Path) -> dict[str, Any]:
        return _bundle(out, orgs)

    monkeypatch.setattr(instance_export, "export", export)
    tid = await _job(clickhouse, "export", "queued", orgs=["acme"])
    # A new transfer is still written to the ledger.
    ledger = await h.handle_export(InstanceExportInput(orgs=["beta"]))
    assert ledger.id in clickhouse.rows and await pg_transfers.get(ledger.id) is None
    listed = await h.handle_list(TransferListInput(limit=10))
    assert [t.id for t in listed.transfers] == [ledger.id, tid]  # newest first
    assert [t.id for t in (await h.handle_list(TransferListInput(limit=1))).transfers] == [
        ledger.id
    ]
    # One a pass, the ledger's under its KeeperMap lease, the job by its claim.
    assert await _pass() + await _pass() == 2
    assert clickhouse.leases == [h.lease_name(ledger.id)]  # none for the job
    for t in (ledger.id, tid):
        assert (await h.handle_get(TransferGetInput(transfer_id=t))).status == "ready"
        assert await store.held_parts(t)
    for t in (ledger.id, tid):
        gone = await h.handle_delete(TransferDeleteInput(transfer_id=t))
        assert gone.status == "deleted" and not await store.held_parts(t)
        with pytest.raises(NotFoundError):
            await h.handle_get(TransferGetInput(transfer_id=t))
    row = await _state(tid)
    assert row["state"] == "cancelled" and row["payload"]["result"] == ""
    assert (await h.handle_list(TransferListInput(limit=10))).transfers == []
    # A retry finishes the drops.
    assert (await h.handle_delete(TransferDeleteInput(transfer_id=tid))).status == "deleted"


async def test_a_delete_waits_for_a_live_run_and_ends_one_cut_off(
    clickhouse: _ClickHouse,
) -> None:
    tid = await _job(clickhouse, "export", "queued", orgs=["acme"])
    live = await pg_transfers.claim(60)
    assert live is not None and str(live.id) == tid
    with pytest.raises(PreconditionFailedError, match="is running"):
        await h.handle_delete(TransferDeleteInput(transfer_id=tid))
    # Its lease lapsed (its process died): deleted as a queued one is, its token raised.
    await pg.execute(
        "UPDATE loom.jobs SET lease_until = now() - interval '1 second' WHERE id = $1", UUID(tid)
    )
    assert (await h.handle_delete(TransferDeleteInput(transfer_id=tid))).status == "deleted"
    with pytest.raises(jobs.JobLost):
        await pg_transfers.save(live, {**pg_transfers.row_of(live), "status": "running"})
    assert await pg_transfers.claim(60) is None


async def test_a_job_an_org_holds_goes_back_and_the_queue_moves_on(
    clickhouse: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def export(ch: Any, *, orgs: list[str], namespaces: Any, out: Path) -> dict[str, Any]:
        return _bundle(out, orgs)

    monkeypatch.setattr(instance_export, "export", export)
    held = await _job(clickhouse, "export", "queued", orgs=["acme"])
    other = await _job(clickhouse, "export", "queued", orgs=["beta"])
    clickhouse.refused = ["acme"]
    assert await _pass() == 1
    row = await _state(held)
    assert (row["state"], row["payload"]["status"], row["payload"]["attempts"]) == (
        "ready",
        "queued",
        0,
    )
    assert (await _state(other))["state"] == "done"


async def test_a_receiving_upload_job_counts_its_parts_and_fails_once_idle(
    clickhouse: _ClickHouse,
) -> None:
    tid = await _job(clickhouse, "upload", "receiving")
    for seq in (0, 1, 0):  # a part sent again replaces its copy
        t = await h.handle_put_part(
            BundlePutPartInput(transfer_id=tid, seq=seq, data_b64=base64.b64encode(b"x").decode())
        )
    assert (t.status, t.parts) == ("receiving", 2)
    assert await pg_transfers.claim(60) is None  # not idle yet
    await pg.execute(
        "UPDATE loom.jobs SET lease_until = now() - interval '1 second' WHERE id = $1", UUID(tid)
    )
    assert await _pass() == 1
    failed = await _state(tid)
    assert (failed["state"], failed["payload"]["status"]) == ("failed", "failed")
    assert clickhouse.parts == {}


async def test_text_jsonb_cannot_hold_is_stored_with_a_mark_for_it(clickhouse: _ClickHouse) -> None:
    tid = await _job(clickhouse, "export", "failed", error="bad \x00 name \ud800")
    assert (await h.handle_get(TransferGetInput(transfer_id=tid))).error == "bad ? name ?"


async def test_an_erasure_fences_a_job_waits_out_its_run_and_deletes_it(
    clickhouse: _ClickHouse, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = await _job(clickhouse, "export", "queued", orgs=["acme"])
    run = await pg_transfers.claim(60)
    assert run is not None
    order: list[str] = []

    async def wait_out(leases: list[float]) -> None:
        row = await _state(tid)
        assert row["state"] == "cancelled" and row["token"] == run.token + 1
        assert len(leases) == 1 and 50 < leases[0] <= 60
        order.append("wait")

    async def count_then_mutate(table: str, **_: Any) -> int:
        order.append(table)
        return 0

    async def delete_scoped(table: str, **_: Any) -> int:
        assert await _state(tid) is None  # the job goes before the rows that find it
        order.append(table)
        return 1

    class _CH:
        async def query_all(self, sql: str, **_: Any) -> list[dict[str, Any]]:
            return [{"transfer_id": t} for o, t in sorted(clickhouse.orgs) if o == "acme"]

        async def query_one(self, sql: str, **_: Any) -> dict[str, Any]:
            return {"n": 0}

        async def execute(self, sql: str, **_: Any) -> None:
            order.append("ledger")

    monkeypatch.setattr(pg, "wait_out", wait_out)
    monkeypatch.setattr(steps_ledgers, "count_then_mutate", count_then_mutate)
    monkeypatch.setattr(steps_ledgers, "delete_scoped", delete_scoped)
    assert await steps_ledgers.drop_instance_transfers("acme", "acme", ch=_CH()) == 1
    assert order == [
        "wait",
        "loom.instance_transfer_parts",
        "ledger",
        "loom.instance_transfers",
        "loom.instance_transfer_orgs",
    ]
    with pytest.raises(jobs.JobLost):
        await pg_transfers.save(run, {**pg_transfers.row_of(run), "status": "running"})
