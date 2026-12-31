"""`memory.get` that names no agent serves the key's live row, not another agent's
retired one.

Two agents hold one key. A resolve retires the second agent's row behind a third
memory, which gives the retired row the newest version of the key. A get under no
agent misses its exact identity and reads the key under any agent: it answers the
first agent's live row, field for field as that agent's own read answers it, and so
does a read of the key as it stood at a time field, and a delete under no agent
tombstones that row, the one the get served.

On a server that enforces auth, the recall breakdown of a labelled row counts only the
reads that landed on a copy the reader's labels admit.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import acl_change_adopted, eventually, wait_until  # noqa: E402
from tests.integration._resources import auth_on_sync, unique_org  # noqa: E402

ORG = unique_org("getserved")


async def _post(client, op: str, body: dict) -> dict:
    return await client.transport.post(f"/v1/{op}", body)


@pytest.mark.asyncio
async def test_a_get_under_no_agent_serves_the_live_row_over_a_newer_retired_one(
    control_plane_url, mint_test_token
) -> None:
    from loom import Agent

    ns = f"getserved-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    scope = {"org": ORG, "namespace": ns}
    async with Agent(
        org=ORG, namespace=ns, agent="agent-1", base_url=control_plane_url, api_key=tok
    ) as a:
        # A threshold the fake embedder's distance for these texts passes (see
        # test_memory_conflicts.py).
        await a.namespaces.register(owner_email="itest@loom", conflict_threshold=0.60)
        await _post(
            a,
            "memory.set",
            {
                **scope,
                "agent": "agent-1",
                "memory_key": "style",
                "value": "The primary region is us-east-1",
                "memory_type": "semantic",
            },
        )
        await _post(
            a,
            "memory.set",
            {
                **scope,
                "agent": "agent-2",
                "memory_key": "style",
                "value": "Always use 2-space indentation",
                "memory_type": "semantic",
            },
        )

        async def searchable():
            hits = await a.memory.search("2-space indentation", memory_type="semantic", top_k=5)
            return hits if any(h.agent == "agent-2" for h in hits) else None

        await eventually(searchable, description="agent-2's row to be searchable")
        winner = await _post(
            a,
            "memory.set",
            {
                **scope,
                "agent": "agent-1",
                "memory_key": "style_v2",
                "value": "Always use 2-space indentation throughout the project",
                "memory_type": "semantic",
                "wait_for_verdict": True,
            },
        )
        assert winner["conflict_verdict"] == "conflict", winner
        resolved = await _post(
            a,
            "conflicts.resolve",
            {**scope, "memory_id": winner["memory_id"], "decision": "revise"},
        )
        assert resolved["resolved"] is True, resolved

        retired = await _post(a, "memory.get", {**scope, "agent": "agent-2", "memory_key": "style"})
        live = await _post(a, "memory.get", {**scope, "agent": "agent-1", "memory_key": "style"})
        served = await _post(a, "memory.get", {**scope, "memory_key": "style"})
        bulk = await _post(a, "memory.bulk_get", {**scope, "agent": "*", "memory_keys": ["style"]})

        # The retired row is the key's newest version: a read by version alone serves it.
        assert (retired["status"], retired["superseded_by"]) == ("superseded", winner["memory_id"])
        assert int(retired["version"]) > int(live["version"])
        assert (live["agent"], live["status"]) == ("agent-1", "active")
        assert served == live
        # memory.bulk_get under any agent answers the key as memory.get does, but for the
        # conflict verdict it leaves to memory.get.
        in_bulk = bulk["results"]["style"]
        assert in_bulk.pop("conflict_verdict") == ""
        assert in_bulk == {f: v for f, v in live.items() if f in in_bulk}
        assert set(live) - set(in_bulk) <= {"conflict_verdict", "code", "applied", "coverage"}

        # Read at a time field, the key's history answers the same row: at the record
        # time and at the world time, by memory.get and by memory.bulk_get.
        now = datetime.now(UTC).isoformat()
        for field in ("known_as_of", "as_of"):
            at = await _post(a, "memory.get", {**scope, "memory_key": "style", field: now})
            assert (at["agent"], at["value"]) == ("agent-1", live["value"]), (field, at)
            bulk_at = await _post(
                a, "memory.bulk_get", {**scope, "agent": "*", "memory_keys": ["style"], field: now}
            )
            row = bulk_at["results"]["style"]
            assert (row["agent"], row["value"]) == ("agent-1", live["value"]), (field, row)

        # A delete under no agent ('-') removes the row the get served, and leaves the
        # retired row as it was: the key's one row left, which a get then falls back to.
        deleted = await _post(a, "memory.delete", {**scope, "agent": "-", "memory_key": "style"})
        assert deleted["tombstoned"] is True, deleted
        gone = await _post(a, "memory.get_by_id", {"org": ORG, "memory_id": live["memory_id"]})
        left = await _post(a, "memory.get", {**scope, "memory_key": "style"})
        # Read at the record time, the deleted row does not hide the retired one either.
        after = datetime.now(UTC).isoformat()
        left_at = await _post(
            a, "memory.get", {**scope, "memory_key": "style", "known_as_of": after}
        )
    assert gone["found"] is False, gone
    assert left == retired
    assert (left_at["agent"], left_at["value"]) == ("agent-2", retired["value"]), left_at


@pytest.mark.asyncio
async def test_an_expired_row_does_not_hide_another_agents_live_one_at_a_time_field(
    control_plane_url, mint_test_token
) -> None:
    """agent-2's row of `zone` is newer than agent-1's and past its expiry. Fails when a
    read of the key at the record time answers agent-2's expired row, which a read with no
    time field does not serve, instead of agent-1's live one."""
    from loom import Agent

    ns = f"getserved-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    scope = {"org": ORG, "namespace": ns, "memory_key": "zone"}
    async with Agent(
        org=ORG, namespace=ns, agent="agent-1", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.namespaces.register(owner_email="itest@loom")
        live = await _post(
            a, "memory.set", {**scope, "agent": "agent-1", "value": "The primary zone is west"}
        )
        expiring = await _post(
            a,
            "memory.set",
            {**scope, "agent": "agent-2", "value": "The primary zone is east", "ttl_seconds": 1},
        )
        assert int(expiring["version"]) > int(live["version"])
        await asyncio.sleep(2.5)
        served = await _post(a, "memory.get", scope)
        at = await _post(a, "memory.get", {**scope, "known_as_of": datetime.now(UTC).isoformat()})
    assert (served["agent"], served["memory_id"]) == ("agent-1", live["memory_id"]), served
    assert (at["agent"], at["value"]) == ("agent-1", "The primary zone is west"), at


@pytest.mark.slow
def test_a_labelled_rows_breakdown_counts_only_the_reads_its_labels_admit(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Bots x and y each write key `summary` into `c` after reading `r1` and `r2`, so each
    copy is stored in c's derived shadow under its own label, x's the newer. A reader of `c`
    and `r2` searches the key: its read lands on y's copy, the one its labels admit. Fails
    when memory.get of x's copy with include_recall_breakdown, asked by a reader of `c` and
    `r1`, names that reader: its read would have landed on the newest copy whatever its
    label, or been counted from a copy the asking reader cannot read."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("needs a server that enforces auth: an auth-off server labels no write")
    org = unique_org("getserved-label")
    tag = uuid.uuid4().hex[:6]
    c, r1, r2 = f"c-{tag}", f"r1-{tag}", f"r2-{tag}"

    def token(*namespaces: str, role: str = "writer") -> str:
        subject = f"sa:getserved-{uuid.uuid4().hex[:6]}"
        return str(
            mint_test_token(org=org, namespaces=list(namespaces), roles=[role], subject=subject)
        )

    def ok(tok: str, op: str, body: dict[str, Any], run: str = "") -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {tok}"}
        if run:
            headers["X-Loom-Run-Id"] = run
        with httpx.Client(base_url=control_plane_url, timeout=60.0) as client:
            r = client.post(f"/v1/{op}", json={"org": org, **body}, headers=headers)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    def labelled_summary(read: str, agent: str, value: str) -> None:
        """`agent` reads `read` under a run and writes `summary` into `c` under it."""
        bot = token(read, c)
        incident = {"namespace": read, "agent": agent, "memory_key": "incident"}
        ok(bot, "memory.set", {**incident, "value": f"The {read} review is open.", "labels": []})
        run = f"run-{uuid.uuid4().hex[:10]}"
        ok(bot, "run.begin", {"namespace": c, "agent": agent, "run_id": run, "goal": "summarise"})
        assert ok(bot, "memory.get", incident, run)["found"] is True
        summary = {"namespace": c, "agent": agent, "memory_key": "summary", "value": value}
        out = ok(bot, "memory.set", summary, run)
        assert (out["label_checked"], out["input_namespaces"]) == (True, [read]), out

    labelled_summary(r2, "y", "The r2 review names two follow-ups for the storage team.")
    labelled_summary(r1, "x", "The r1 review names three follow-ups for the platform team.")
    # Each write stored a label set of the shadow: another server process serves its row
    # from its next watermark poll.
    acl_change_adopted()

    def searched(tok: str, consumer: str, query: str) -> bool:
        # Under the `*` agent a named consumer is the read's agent on its served row.
        out = ok(tok, "memory.search", {"namespace": c, "query": query, "consumer": consumer})
        return any(h.get("memory_key") == "summary" for h in out.get("results", []))

    def agents(tok: str, writer: str) -> set[str]:
        asked = {"namespace": c, "agent": writer, "memory_key": "summary"}
        got = ok(tok, "memory.get", {**asked, "include_recall_breakdown": True})
        assert got["found"] is True, got
        return {str(a["agent"]) for a in got["recall_by_agent"]}

    reader_b = token(c, r2, role="viewer")
    wait_until(
        lambda: searched(reader_b, "reader-b", "storage team follow-ups"),
        max_wait=60.0,
        description="y's copy searchable for a reader of r2",
    )
    wait_until(
        lambda: "reader-b" in agents(reader_b, "y"),
        max_wait=30.0,
        description="reader-b's read to land on y's copy",
    )
    reader_a = token(c, r1, role="viewer")
    wait_until(
        lambda: searched(reader_a, "reader-a", "platform team follow-ups"),
        max_wait=60.0,
        description="x's copy searchable for a reader of r1",
    )

    def landed() -> set[str]:
        named = agents(reader_a, "x")
        return named if "reader-a" in named else set()

    seen = wait_until(landed, max_wait=30.0, description="reader-a's read to land on x's copy")
    assert seen == {"reader-a"}, seen
