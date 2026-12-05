"""The curator's scheduled pass against a live Loom + ClickHouse: a namespace whose
mode is `findings` gets one pass a cadence, recorded as a row `run.list` serves; a
namespace whose mode is `off` gets none; two ticks at once over a namespace whose
last pass died leave one completed pass and the dead one closed; and `curator.status`
says whether the pass runs in the namespace, when the next is due and how the newest
ended.

The tick runs in-process, as the supervisor would call it, on the store the server
under test writes to. It reads every namespace of the store that set a mode, so each
test asserts on its own org. The mode is set over HTTP; a dead pass's row is planted
through `ch_client`, since no op writes one.

The state depends on the deployment's switch, which a server reads at start and CI's
runs without. `curator.status` is therefore read twice: in-process with the switch on,
as a replica of a deployment that runs the worker answers it, and over HTTP from the
server under test, whose state is the same one with its switch on and `deployment_off`
for every namespace that is on without it.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.memory.api.models_curator import CuratorStatusInput
from server.memory.app import curator_status
from server.memory.domain import curator as codes
from server.memory.workers import curator as worker
from server.settings import settings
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
        # Reads the deployment's settings, which an org's admin does not.
        self.operator = mint_test_token(org="*", roles=["platform_admin"], subject="tick-operator")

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

    async def switch_on(self) -> bool:
        """Whether the server under test runs with the deployment's curator switch."""
        r = await self.client.post(
            "/v1/admin/settings.list",
            json={"prefix": "curator_enabled"},
            headers={"Authorization": f"Bearer {self.operator}"},
        )
        assert r.status_code == 200, r.text[:400]
        (row,) = [s for s in r.json()["settings"] if s["name"] == "curator_enabled"]
        return bool(row["value"])

    async def status(self, namespace: str) -> dict[str, Any]:
        """What the server under test answers for the namespace, with the queue's
        counts as its one section."""
        return await self.call("curator.status", namespace=namespace, sections=["proposals"])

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


def _plant(
    ch_client: Any, org: _Org, namespace: str, started: int, status: str, metadata: str
) -> str:
    """Write a pass row no op writes: one a dead worker left, or one a tick closed.
    Returns its id."""
    run_id = pass_run_id(started)
    ch_client.insert(
        "loom.agent_runs",
        [
            [
                org.org,
                namespace,
                PASS_AGENT,
                run_id,
                PASS_GOAL,
                status,
                datetime.fromtimestamp(started, UTC),
                metadata,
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
    return run_id


async def _with_the_switch_on(
    org: _Org, namespace: str, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """`curator.status` of the namespace as a replica with the deployment's switch on
    answers it: the handler in-process, on the store the server under test writes to."""
    monkeypatch.setattr(settings, "curator_enabled", True)
    out = await curator_status.handle_curator_status(
        CuratorStatusInput(org=org.org, namespace=namespace, sections=["proposals"])
    )
    return out.model_dump()


def _served(state: str, switch: bool) -> str:
    """The state the server under test answers for a namespace a replica with the switch
    on answers `state` for."""
    return state if switch or state == "off" else "deployment_off"


def _at(epoch_s: int) -> str:
    """`epoch_s` as the run ledger serves a time."""
    return datetime.fromtimestamp(epoch_s, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _epoch(served: str) -> float:
    """The epoch second of a time the run ledger served."""
    return datetime.fromisoformat(served.removesuffix("Z")).replace(tzinfo=UTC).timestamp()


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
    dead = _plant(ch_client, org, team, started, "active", '{"mode":"findings","outcome":""}')
    (planted,) = await org.passes(team)
    assert (planted["run_id"], planted["status"]) == (dead, "active")

    ticks = await asyncio.gather(worker.run_pass(), worker.run_pass())
    assert all(t["failed"] == 0 for t in ticks), ticks

    closed, *later = await org.passes(team)
    assert (closed["run_id"], closed["status"]) == (dead, "failed")
    assert closed["metadata"]["outcome"] == "abandoned"
    assert [(r["status"], r["metadata"]["outcome"]) for r in later] == [("completed", "ok")]


async def test_status_follows_a_pass(org: _Org, monkeypatch: pytest.MonkeyPatch) -> None:
    """An admin who turned the curator on reads the state to learn whether it runs. A
    state that stays `off` after the mode is set, or `waiting` after a pass ran, or a
    last pass that is not the row `run.list` serves, tells them the wrong thing."""
    switch = await org.switch_on()
    team = await org.namespace("off")
    off = await org.status(team)
    assert (off["mode"], off["state"], off["next_due_at"], off["last_pass"]) == (
        "off",
        "off",
        None,
        None,
    )
    assert await _with_the_switch_on(org, team, monkeypatch) == off

    await org.call("namespace.register", namespace=team, owner_email=OWNER, curator_mode="findings")
    before = time.time()
    waiting = await _with_the_switch_on(org, team, monkeypatch)
    assert (waiting["mode"], waiting["state"], waiting["last_pass"]) == (
        "findings",
        "waiting",
        None,
    )
    # The first pass is due at the time of the call, which the ledger serves in seconds.
    assert int(before) <= _epoch(waiting["next_due_at"]) <= time.time()
    served = await org.status(team)
    assert (served["mode"], served["state"], served["last_pass"]) == (
        "findings",
        _served("waiting", switch),
        None,
    )
    assert (served["next_due_at"] is not None) == switch

    assert (await worker.run_pass())["failed"] == 0
    (row,) = await org.passes(team)
    last = {
        "run_id": row["run_id"],
        "started_at": row["started_at"],
        "status": "completed",
        "outcome": "ok",
        "duration_ms": row["duration_ms"],
        "mode": "findings",
        "counts": dict.fromkeys(codes.SECTIONS, 0),
    }
    due = _at(int(row["run_id"].removeprefix("cur-")) + int(settings.curator_cadence_seconds))
    ok = await _with_the_switch_on(org, team, monkeypatch)
    assert (ok["mode"], ok["state"], ok["next_due_at"], ok["last_pass"]) == (
        "findings",
        "ok",
        due,
        last,
    )
    served = await org.status(team)
    assert (served["mode"], served["state"], served["last_pass"]) == (
        "findings",
        _served("ok", switch),
        last,
    )
    assert served["next_due_at"] == (due if switch else None)

    # Off again: no pass is due, and the pass that ran is still the last one.
    await org.call("namespace.register", namespace=team, owner_email=OWNER, curator_mode="off")
    served = await org.status(team)
    assert (served["mode"], served["state"], served["next_due_at"], served["last_pass"]) == (
        "off",
        "off",
        None,
        last,
    )


async def test_a_failed_pass_is_reported_with_its_outcome(
    org: _Org, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tick that closes a dead pass and stops before the pass that follows leaves the
    namespace's newest pass `failed` and `abandoned`. Read as `ok`, a namespace whose
    passes keep dying looks like one that is counted every day."""
    switch = await org.switch_on()
    team = await org.namespace("findings")
    started = int(time.time()) - 300
    closed = _plant(
        ch_client,
        org,
        team,
        started,
        "failed",
        '{"mode":"findings","outcome":"abandoned","counts":{},"unavailable":{},"duration_ms":0}',
    )
    (row,) = await org.passes(team)
    assert (row["run_id"], row["status"]) == (closed, "failed")
    last = {
        "run_id": closed,
        "started_at": row["started_at"],
        "status": "failed",
        "outcome": "abandoned",
        "duration_ms": 0,
        "mode": "findings",
        "counts": {},
    }
    failed = await _with_the_switch_on(org, team, monkeypatch)
    assert (failed["state"], failed["last_pass"]) == ("failed", last)
    assert failed["next_due_at"] == _at(started + int(settings.curator_cadence_seconds))
    served = await org.status(team)
    assert (served["state"], served["last_pass"]) == (_served("failed", switch), last)

    # The next tick runs the pass the close was to be followed by, and the state follows.
    assert (await worker.run_pass())["failed"] == 0
    after = await _with_the_switch_on(org, team, monkeypatch)
    assert after["state"] == "ok"
    assert (after["last_pass"]["status"], after["last_pass"]["outcome"]) == ("completed", "ok")
    assert after["last_pass"]["run_id"] > closed
