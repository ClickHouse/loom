"""User corrections end to end against the running control plane.

A coding plugin's session capture that counts user corrections records each user turn it
examined and each turn where the user corrected the agent as a private event. A
correction names the memory it says is wrong when the session was served that memory,
by the capture's own `served_keys` or by a read labelled with its run, even in a window
too long for the nearest-memory read. Erasing the user, or one session, removes its events.

The fake model reports a user turn that starts "no, ..." after an assistant turn as a
correction, naming the first shown memory that shares a long word with it.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity

AGENT = "claude-code"
SEED_KEY = "deploy_command"
SEED = "Deploy with the legacy fabric script"
CORRECTION = "no, the fabric script is gone; deploy with make release"
# Release notes the assistant read out: they take the window past the compact-prompt
# size, where an extraction is shown no nearest stored memory.
NOTES = " ".join(
    f"Release note {n}: the login service now keeps the redirect target across the "
    f"single sign-on round trip for tenant group {n}, and the session cookie is renewed "
    "before the redirect instead of after it."
    for n in range(1, 9)
)


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "user-corrections")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=120,
    ) as c:
        yield c


async def _ok(client: httpx.AsyncClient, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = await client.post(f"/v1/{op}", json=body)
    assert r.status_code == 200, (op, r.text[:400])
    return dict(r.json())


def _turns(session_id: str) -> list[dict[str, str]]:
    turns = [
        ("user", "Ship the hotfix for the login redirect."),
        ("assistant", f"The fix is merged. {NOTES} Deploying with the fabric script now."),
        ("user", CORRECTION),
        ("assistant", "make release built and pushed the image; the redirect fix is live."),
    ]
    return [
        {"role": role, "content": text, "msg_id": f"{session_id}-t{i}"}
        for i, (role, text) in enumerate(turns)
    ]


async def _seed(client: httpx.AsyncClient, me: dict[str, str], user: str) -> None:
    await _ok(
        client,
        "memory.set",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": AGENT,
            "user_id": user,
            "memory_key": SEED_KEY,
            "value": SEED,
            "memory_type": "preference",
        },
    )


async def _capture(
    client: httpx.AsyncClient,
    me: dict[str, str],
    user: str,
    session_id: str,
    *,
    served_keys: list[str],
    run_id: str = "-",
) -> dict[str, Any]:
    """A coding plugin's capture of one window, counting user corrections."""
    return await _ok(
        client,
        "memory.set_from_messages",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": AGENT,
            "user_id": user,
            "session_id": session_id,
            "run_id": run_id,
            "messages": _turns(session_id),
            "extra_tags": ["source:claude-code"],
            "count_user_corrections": True,
            "served_keys": served_keys,
            "defer": False,
            "llm_cache": False,
        },
    )


async def _listed(client: httpx.AsyncClient, me: dict[str, str], *, events: int) -> dict[str, Any]:
    """The caller's corrections once `events` of them are listed."""

    async def read() -> dict[str, Any] | None:
        out = await _ok(
            client,
            "memory.user_corrections.list",
            {"org": me["org"], "namespace": me["namespace"]},
        )
        return out if len(out["events"]) == events else None

    return await eventually(read, description=f"{events} user corrections listed")


async def test_capture_records_event_and_reads_back(client, me) -> None:
    user, sid = "u-reads-back", f"sess-{uuid.uuid4().hex[:12]}"
    await _seed(client, me, user)
    reply = await _capture(client, me, user, sid, served_keys=[SEED_KEY])
    assert not reply.get("pipeline_errors"), reply
    assert sum(len(str(m["content"])) for m in _turns(sid)) > 1200

    listed = await _listed(client, me, events=1)
    (event,) = listed["events"]
    assert (listed["counting"], listed["shown"]) == (True, "own")
    assert (listed["corrections"], listed["turns"]) == (1, 2)  # both user turns examined
    assert len(event["event_id"]) == 32
    assert event["offer_id"].startswith("uc_")
    assert event["author"]
    datetime.fromisoformat(event["observed_at"])
    assert {
        k: event[k] for k in event if k not in ("event_id", "offer_id", "author", "observed_at")
    } == {
        "session_id": sid,
        "subject": "the_fabric_script",
        "claim": "",
        "instruction": CORRECTION.removeprefix("no, "),
        # The namespace records no conversations, so the turn's text is not kept.
        "excerpt": "",
        "memory_key": SEED_KEY,
        "served": True,
        "stated_key": "",
        "msg_id": f"{sid}-t2",
        "dismissed": False,
    }

    # A replay of the window replaces its rows: still one correction.
    await _capture(client, me, user, sid, served_keys=[SEED_KEY])
    again = await _listed(client, me, events=1)
    assert again["events"][0]["event_id"] == event["event_id"]


async def test_prompt_recall_served_key_is_contradicted(client, me, ch_client) -> None:
    user, sid, run = "u-recall", f"sess-{uuid.uuid4().hex[:12]}", f"run-{uuid.uuid4().hex[:12]}"
    await _seed(client, me, user)
    packed = await _ok(
        client,
        "context.pack",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": AGENT,
            "user_id": user,
            "session_id": sid,
            "run_id": run,
            "query": "deploy with the fabric script",
            "top_k": 5,
        },
    )
    assert SEED in packed["rendered"]

    async def receipt() -> bool:
        rows = ch_client.query(
            "SELECT count() FROM loom.read_receipts WHERE org = {org:String}"
            " AND namespace = {ns:String} AND run_id = {run:String} AND item_key = {key:String}",
            parameters={"org": me["org"], "ns": me["namespace"], "run": run, "key": SEED_KEY},
        ).result_rows
        return bool(rows[0][0])

    await eventually(receipt, description="the pack's read receipt names the seed")
    await _capture(client, me, user, sid, served_keys=[], run_id=run)
    (event,) = (await _listed(client, me, events=1))["events"]
    assert (event["memory_key"], event["served"]) == (SEED_KEY, True)


async def test_erasure_by_user_removes_events(client, me, mint_test_token) -> None:
    user, sid = f"u-erased-{uuid.uuid4().hex[:8]}", f"sess-{uuid.uuid4().hex[:12]}"
    await _seed(client, me, user)
    await _capture(client, me, user, sid, served_keys=[SEED_KEY])
    assert (await _listed(client, me, events=1))["turns"] == 2

    admin = mint_test_token(org=me["org"], namespaces=["*"], roles=["org_admin", "admin"])
    erased = await client.post(
        "/v1/erasure.request",
        json={
            "org": me["org"],
            "scope_type": "user_id",
            "scope_value": user,
            "requester": "ops@loom.test",
        },
        headers={"Authorization": f"Bearer {admin}"},
    )
    assert erased.status_code == 200, erased.text[:400]
    assert erased.json()["status"] == "completed", erased.json()
    gone = await _listed(client, me, events=0)
    assert (gone["corrections"], gone["turns"]) == (0, 0)


async def test_session_erasure_removes_its_events_only(client, me, mint_test_token) -> None:
    user = f"u-session-{uuid.uuid4().hex[:8]}"
    erased_sid, kept_sid = (f"sess-{uuid.uuid4().hex[:12]}" for _ in range(2))
    await _seed(client, me, user)
    for sid in (erased_sid, kept_sid):
        await _capture(client, me, user, sid, served_keys=[SEED_KEY])
    assert (await _listed(client, me, events=2))["turns"] == 4

    admin = mint_test_token(org=me["org"], namespaces=["*"], roles=["org_admin", "admin"])
    erased = await client.post(
        "/v1/erasure.request",
        json={
            "org": me["org"],
            "scope_type": "session",
            "scope_value": json.dumps({"namespace": me["namespace"], "session_id": erased_sid}),
            "requester": "ops@loom.test",
        },
        headers={"Authorization": f"Bearer {admin}"},
    )
    assert erased.status_code == 200, erased.text[:400]
    assert erased.json()["status"] == "completed", erased.json()
    assert erased.json()["residue_count"] == 0, erased.json()
    left = await _listed(client, me, events=1)
    assert [e["session_id"] for e in left["events"]] == [kept_sid]
    assert (left["corrections"], left["turns"]) == (1, 2)
