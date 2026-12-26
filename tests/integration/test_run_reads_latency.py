"""What recording a run's reads adds to a writing bot's content reply, in process on the
real schema: 50 samples, each a fresh run (a token of its own) whose reply serves one item
from each of 100 namespaces, timed around `run_reads.recording` and `record_reply`.

A defect this fails on: a record written row by row or a statement per namespace, past
the budget of 20 ms p95 (scaled by `latency_budget_multiplier`, as every op budget is),
or any sample whose record is not exactly one insert in `system.query_log`.

Handlers run in-process; skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import math
import time
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.core import ch
from server.core.ch_names import database
from server.core.request_work import Served
from server.memory.app import run_reads
from server.memory.store import run_reads as run_reads_store
from server.observability import run_context
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("runreadslat")
SAMPLES, NAMESPACES = 50, 100
P95_MS = 20
# Each sample's query tag, unique to this run, so query_log tells its statements apart.
TAG = f"{ORG}-sample-"


@pytest.fixture
async def recording(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """A connected client, a request with auth on and every replica at the table's
    migration."""
    from server.core.ch import CHClient

    connected = CHClient()
    await connected.connect()
    monkeypatch.setattr(ch, "get_client", lambda: connected)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)

    async def every_replica_at_the_migration(client: Any, migration: int) -> bool:
        return True

    # The gate opens on that fleet, but its deployment-wide key reads absent and takes no write:
    # a stored key makes a later process with no heartbeat refuse a bot 503 `fleet_unread`.
    async def key_absent() -> bool:
        return False

    async def no_key_write() -> None:
        return None

    monkeypatch.setattr(run_reads.instances, "live_replicas_at", every_replica_at_the_migration)
    monkeypatch.setattr(run_reads, "_gate_state", run_reads.GateState())
    monkeypatch.setattr(run_reads_store, "gate_opened", key_absent)
    monkeypatch.setattr(run_reads_store, "note_gate_opened", no_key_write)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    run_reads._seen.clear()
    yield
    run_reads._seen.clear()
    await connected.disconnect()


def _bot(sample: int) -> AuthInfo:
    return AuthInfo(
        subject="sa:latency",
        org=ORG,
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=True,
        token_id=f"jti-latency-{sample}",
    )


@pytest.mark.usefixtures("recording")
async def test_recording_a_reply_over_100_namespaces_stays_within_its_budget(
    ch_client: Any,
) -> None:
    op = OPERATIONS_BY_NAME["memory.search"]
    names = {f"lat-{i:03d}" for i in range(NAMESPACES)}
    timed: list[float] = []
    for sample in range(SAMPLES):
        with ch.query_tag(f"{TAG}{sample}"):
            started = time.perf_counter()
            rec = await run_reads.recording(op, _bot(sample), ORG, SimpleNamespace(org=ORG), None)
            assert rec is not None
            await run_reads.record_reply(rec, op, None, Served(set(names)))
            timed.append((time.perf_counter() - started) * 1000)
    p95 = sorted(timed)[math.ceil(0.95 * len(timed)) - 1]
    assert p95 <= P95_MS * settings.latency_budget_multiplier, (p95, timed)

    ch_client.command("SYSTEM FLUSH LOGS query_log")
    rows = ch_client.query(
        "SELECT splitByChar(' ', log_comment)[1] AS tag, count() FROM system.query_log"
        " WHERE event_date >= yesterday() AND type = 'QueryFinish' AND query_kind = 'Insert'"
        " AND has(tables, {table:String}) AND startsWith(log_comment, {prefix:String})"
        " GROUP BY tag",
        parameters={"table": f"{database()}.run_reads", "prefix": TAG},
    ).result_rows
    assert dict(rows) == {f"{TAG}{sample}": 1 for sample in range(SAMPLES)}
    stored = ch_client.query(
        "SELECT count() FROM loom.run_reads WHERE org = {org:String}", parameters={"org": ORG}
    ).result_rows[0][0]
    assert stored == SAMPLES * NAMESPACES
