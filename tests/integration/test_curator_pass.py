"""The curator's scheduled pass against a live Loom + ClickHouse: a namespace whose
mode is `findings` gets one pass a cadence, recorded as a row `run.list` serves; a
namespace whose mode is `off` gets none; and two ticks at once over a namespace whose
last pass died leave one completed pass and the dead one closed.

The tick runs in-process, as the supervisor would call it, on the store the server
under test writes to. It reads every namespace of the store that set a mode, so each
test asserts on its own org. The mode is set over HTTP; a dead pass's row is planted
through `ch_client`, since no op writes one.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.memory.domain import curator as codes
from server.memory.workers import curator as worker
from server.tasks.domain.session_runs import (
    PASS_AGENT,
    PASS_GOAL,
    PASS_VERSION_BASE,
    is_pass_run_id,
    pass_run_id,
)
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

OWNER = "owner@example.com"


class _Org:
    """A fresh org, its admin's token, and the calls a test makes in it."""

    def __init__(self, client: httpx.AsyncClient, mint_test_token: Any) -> None:
        self.client = client
        self.org = unique_org("curator-tick")
        self.token = mint_test_token(
            org=self.org, namespaces=["*"], roles=["org_admin", "admin"], subject="tick-admin"
        )

    async def call(self, op: str, **body: Any) -> Any:
        r = await self.client.post(
            f"/v1/{op}",
            json={"org": self.org, **body},
            headers={"Authorization": f"Bearer {self.token}"},
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()

    async def namespace(self, mode: str) -> str:
        """A new memory namespace of the org, registered with `mode`."""
        name = f"team-{uuid.uuid4().hex[:8]}"
        await self.call("namespace.register", namespace=name, owner_email=OWNER, curator_mode=mode)
        return name

    async def passes(self, namespace: str, **filters: Any) -> list[dict[str, Any]]:
        """The pass rows `run.list` serves of the namespace, oldest first."""
        listed = await self.call("run.list", namespace=namespace, agent=PASS_AGENT, **filters)
        rows = [r for r in listed["runs"] if is_pass_run_id(r["run_id"])]
        return sorted(rows, key=lambda r: r["run_id"])


@pytest.fixture
async def org(control_plane_url: str, mint_test_token: Any):
    """A fresh org over HTTP, with the in-process client the tick reads through."""
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    try:
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as client:
            yield _Org(client, mint_test_token)
    finally:
        await ch.disconnect()


async def test_an_opted_in_namespace_gets_one_pass_per_cadence(org: _Org) -> None:
    """A second tick inside the cadence that wrote a second row would count the
    namespace every 300 s, and a pass `run.list` does not serve leaves a member no way
    to see that it ran."""
    team = await org.namespace("findings")
    began = int(time.time())
    first = await worker.run_pass()
    assert first["passes"] >= 1 and first["failed"] == 0, first

    (row,) = await org.passes(team)
    assert began <= int(row["run_id"].removeprefix("cur-")) <= int(time.time())
    assert (row["agent"], row["user_id"], row["session_id"]) == (PASS_AGENT, "-", "-")
    assert (row["environment"], row["goal"], row["status"]) == ("worker", PASS_GOAL, "completed")
    assert (row["memories_used"], row["memories_written"]) == ([], [])
    # A namespace with nothing to find: every section counted, each at zero.
    meta = row["metadata"]
    assert (meta["mode"], meta["outcome"], meta["unavailable"]) == ("findings", "ok", {})
    assert meta["counts"] == dict.fromkeys(codes.SECTIONS, 0)
    got = await org.call("run.get", namespace=team, run_id=row["run_id"])
    assert got["run"]["status"] == "completed"

    await worker.run_pass()
    assert [r["run_id"] for r in await org.passes(team)] == [row["run_id"]]
    # A pass used and wrote no memory: the fold that keeps runs with memory activity
    # leaves it out, and the one that keeps the rest serves it.
    assert await org.passes(team, memory_activity="with") == []
    assert [r["run_id"] for r in await org.passes(team, memory_activity="without")] == [
        row["run_id"]
    ]


async def test_a_namespace_set_to_off_gets_none(org: _Org) -> None:
    """The mode is the namespace's consent to be read: a pass on a namespace that
    turned it off, or never set it, reads what nobody allowed."""
    never, turned_off, on = (
        await org.namespace("off"),
        await org.namespace("findings"),
        await org.namespace("findings"),
    )
    await org.call(
        "namespace.register", namespace=turned_off, owner_email=OWNER, curator_mode="off"
    )
    await worker.run_pass()
    # The tick ran in this org: the namespace that is on has its pass.
    assert len(await org.passes(on)) == 1
    assert await org.passes(never) == [] and await org.passes(turned_off) == []


async def test_two_ticks_and_a_dead_pass_leave_one_pass(org: _Org, ch_client: Any) -> None:
    """A replica that died in a pass leaves its row active and its lease to lapse. Two
    replicas then tick at once: without the lease and the read under it both would run
    the pass, and without the abandon rule the dead row would block the namespace."""
    team = await org.namespace("findings")
    started = int(time.time()) - codes.PASS_ABANDONED_SECONDS - 1
    dead = pass_run_id(started)
    ch_client.insert(
        "loom.agent_runs",
        [
            [
                org.org,
                team,
                PASS_AGENT,
                dead,
                PASS_GOAL,
                "active",
                datetime.fromtimestamp(started, UTC),
                '{"mode":"findings","outcome":""}',
                PASS_VERSION_BASE,
            ]
        ],
        column_names=[
            "org",
            "namespace",
            "agent",
            "run_id",
            "goal",
            "status",
            "started_at",
            "metadata",
            "version",
        ],
    )
    (planted,) = await org.passes(team)
    assert (planted["run_id"], planted["status"]) == (dead, "active")

    ticks = await asyncio.gather(worker.run_pass(), worker.run_pass())
    assert all(t["failed"] == 0 for t in ticks), ticks

    closed, *later = await org.passes(team)
    assert (closed["run_id"], closed["status"]) == (dead, "failed")
    assert closed["metadata"]["outcome"] == "abandoned"
    assert [(r["status"], r["metadata"]["outcome"]) for r in later] == [("completed", "ok")]
