"""run.retract_credit end to end on the auth-on server: a writer cancels only the labels
its own principal posted on a run, a namespace admin's dry run sees every principal's, a
second call writes nothing, a run the namespace does not hold answers 404, and an admin
and a writer retracting one run at once cancel each label once.

Needs a server that enforces auth (the isolation step of CI); skips otherwise, and without
LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

ALICE, BOB, ADMIN = "sa:retract-alice", "sa:retract-bob", "sa:retract-admin"


async def _ok(c: httpx.AsyncClient, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = await c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return r.json()


def _net(ch_client: Any, org: str, run_id: str) -> dict[str, int]:
    """The run's labels netted per principal, compensations included."""
    rows = ch_client.query(
        "SELECT actor, sum(event_count) FROM loom.memory_usage_events "
        "WHERE org = {org:String} AND run_id = {rid:String} GROUP BY actor",
        parameters={"org": org, "rid": run_id},
    ).result_rows
    return {str(actor): int(n) for actor, n in rows}


@pytest.mark.asyncio
async def test_a_runs_credit_is_retracted_per_principal_and_once(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("retract"), "credit"
    alice = mint_test_token(org=org, namespaces=[ns], subject=ALICE)
    bob = mint_test_token(org=org, namespaces=[ns], subject=BOB)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject=ADMIN)
    base = {"org": org, "namespace": ns, "agent": "bot"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        r = await c.post("/v1/run.get", json={**base, "run_id": "r"})
        if r.status_code == 200:
            pytest.skip("the server does not enforce auth")
        await _ok(c, alice, "memory.set", {**base, "memory_key": "ci/runner", "value": "drifted"})
        run_id = (await _ok(c, alice, "run.begin", {**base, "goal": "fix CI"}))["run_id"]
        done = await _ok(
            c,
            alice,
            "run.complete",
            {**base, "run_id": run_id, "status": "completed", "memories_used": ["ci/runner"]},
        )
        assert (done["used_applied"], done["evidence_applied"]) == (1, 1)
        await _ok(
            c,
            bob,
            "memory.outcome_run",
            {**base, "run_id": run_id, "outcome": "used", "memory_keys": ["ci/runner"]},
        )
        mine, theirs = f"process:{ALICE}", f"process:{BOB}"

        async def labelled() -> bool:
            return _net(ch_client, org, run_id) == {mine: 2, theirs: 1}

        await eventually(labelled, description="the run's labels to flush")

        retract = {**base, "run_id": run_id}
        out = await _ok(c, bob, "run.retract_credit", retract)
        assert (out["used_retracted"], out["evidence_retracted"], out["events_written"]) == (
            1,
            0,
            1,
        )
        assert _net(ch_client, org, run_id) == {mine: 2, theirs: 0}

        dry = await _ok(c, admin, "run.retract_credit", {**retract, "dry_run": True})
        assert (dry["used_retracted"], dry["evidence_retracted"], dry["events_written"]) == (
            1,
            1,
            0,
        )
        assert dry["dry_run"] is True and _net(ch_client, org, run_id) == {mine: 2, theirs: 0}

        first = await _ok(c, alice, "run.retract_credit", retract)
        again = await _ok(c, alice, "run.retract_credit", retract)
        assert (first["used_retracted"], first["evidence_retracted"]) == (1, 1)
        assert first["events_written"] == 2 and again["events_written"] == 0
        assert (again["used_retracted"], again["evidence_retracted"]) == (0, 0)
        assert _net(ch_client, org, run_id) == {mine: 0, theirs: 0}

        missing = await c.post(
            "/v1/run.retract_credit",
            json={**base, "run_id": "no-such-run"},
            headers={"Authorization": f"Bearer {alice}"},
        )
        assert missing.status_code == 404, missing.text[:400]

        # An admin and a writer at once: the namespace's claim runs them one after the
        # other, so each label is cancelled once and no net goes below zero.
        again_id = (await _ok(c, alice, "run.begin", {**base, "goal": "fix CI again"}))["run_id"]
        await _ok(
            c,
            alice,
            "run.complete",
            {**base, "run_id": again_id, "status": "completed", "memories_used": ["ci/runner"]},
        )
        await _ok(
            c,
            bob,
            "memory.outcome_run",
            {**base, "run_id": again_id, "outcome": "used", "memory_keys": ["ci/runner"]},
        )

        async def relabelled() -> bool:
            return _net(ch_client, org, again_id) == {mine: 2, theirs: 1}

        await eventually(relabelled, description="the second run's labels to flush")
        both = {**base, "run_id": again_id}
        outs = await asyncio.gather(
            _ok(c, admin, "run.retract_credit", both), _ok(c, alice, "run.retract_credit", both)
        )
        assert sum(o["events_written"] for o in outs) == 3
        assert _net(ch_client, org, again_id) == {mine: 0, theirs: 0}
