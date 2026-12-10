"""The drain-rate harness (`bench/scale_drain.py`) through the real delivery pass, on a
Postgres database of the test's own (no server's worker claims from it) and this
process's ClickHouse client."""

from __future__ import annotations

import os
import time
from typing import Any

import pytest

from bench import scale_drain as drain
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

PREFIX = "it-scale-drain-"


def _plan(backlog: int, namespaces: int) -> list[tuple[str, str]]:
    """`drain_plan`'s scopes, in orgs minted for the session purge."""
    orgs: dict[str, str] = {}
    return [
        (orgs.setdefault(org, unique_org("scale-drain")), namespace)
        for org, namespace in drain.drain_plan(backlog, namespaces, "it")
    ]


async def _drain(
    monkeypatch: pytest.MonkeyPatch, plan: list[tuple[str, str]], namespaces: int
) -> dict[str, Any]:
    """Stage `plan` in a database of its own and drain it; what the drain left there."""
    import asyncpg

    from server.core import pg
    from server.core.ch import get_client
    from server.memory.workers import pg_delivery

    os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    if not pg.enabled():
        pytest.skip("the pytest process is not of the Postgres authority")
    async with own_database() as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        ch = get_client()
        await ch.connect()
        probes = drain.Probes()
        try:
            committed = await drain.stage(plan, namespaces)
            t0 = time.time()
            with probes.installed():
                passes, _, ended = await drain.drain_loop(
                    pg_delivery.run_pass, drain.owed, probes, max_seconds=300
                )
            t1 = time.time()
        finally:
            await pg.close_pool()
            await ch.disconnect()
        conn = await asyncpg.connect(dsn)
        try:
            left = await drain.postgres_after(conn)
        finally:
            await conn.close()
    versions = {(r["org"], r["namespace"], r["memory_key"]): int(r["version"]) for r in committed}
    return {"passes": passes, "ended": ended, "left": left, "versions": versions, "t": (t0, t1)}


async def test_a_drain_publishes_every_staged_revision_through_the_real_pass(
    monkeypatch: pytest.MonkeyPatch, ch_client: Any
) -> None:
    run = await _drain(monkeypatch, _plan(200, 4), 4)
    passes = run["passes"]
    assert run["ended"] == "drained", passes
    assert run["left"] == {"owed": 0, "parked": 0, "outbox": 0}
    claimed = [p for p in passes if p["claimed"]]
    assert sum(p["published"] for p in claimed) == 200
    for p in claimed:
        assert p["claimed"] == p["published"] and p["failed"] == 0, p
        assert p["groups_started"] == p["groups_formed"] > 0, p
    assert drain.verify(ch_client, PREFIX, run["versions"]) == {
        "missing": {"memory": 0, "memory_embeddings": 0}
    }
    tally, _, _ = drain.clickhouse_window(ch_client, *run["t"])
    groups = sum(p["groups_started"] for p in passes)
    assert tally["fence_statements"] / groups > 0


async def test_a_cut_pass_drains_once_the_audit_rows_it_deferred_are_published(
    monkeypatch: pytest.MonkeyPatch, ch_client: Any
) -> None:
    # The first pass is cut after its first namespace and releases the rest with their
    # leases as they are; claimed again soon after those end, they defer their audit
    # rows to the outbox, and the drain waits for those too.
    from server.memory.app import pg_delivery as app

    monkeypatch.setattr(settings, "pg_delivery_lease_seconds", 5)
    monkeypatch.setattr(settings, "pg_delivery_idle_interval_seconds", 1)
    publish_namespace = app._publish_namespace
    groups: list[int] = []

    async def cut_after_the_first(group: list[Any], run: Any) -> None:
        await publish_namespace(group, run)
        if not groups:
            run.stop_at = 0.0
        groups.append(len(group))

    monkeypatch.setattr(app, "_publish_namespace", cut_after_the_first)
    run = await _drain(monkeypatch, _plan(200, 4), 4)
    passes = run["passes"]
    assert run["ended"] == "drained", passes
    assert run["left"] == {"owed": 0, "parked": 0, "outbox": 0}
    assert passes[0]["cut"] and passes[0]["published"] == 50, passes
    assert sum(p["published"] for p in passes) == 200
    assert sum(p["published_audits"] for p in passes) == 150, passes
    assert drain.verify(ch_client, PREFIX, run["versions"]) == {
        "missing": {"memory": 0, "memory_embeddings": 0}
    }
