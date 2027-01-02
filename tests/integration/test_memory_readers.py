"""A memory's reader list admits some callers of a namespace and not others."""

from __future__ import annotations

import os
from datetime import UTC, datetime

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

_SECRET = "Alice's clinic appointment is on Friday"
_KEY = "dx2"


def _ch(sql: str) -> None:
    host = os.environ["LOOM_CH_HOST"]
    port = os.environ.get("LOOM_CH_PORT", "8123")
    user = os.environ.get("LOOM_CH_USER", "loom")
    password = os.environ.get("LOOM_CH_PASSWORD", "loomdev")
    response = httpx.post(
        f"http://{host}:{port}/",
        params={"query": sql},
        auth=(user, password),
        timeout=30,
    )
    response.raise_for_status()


def _beat() -> None:
    """One live replica on this build, so a readers write is not waiting on a rollout."""
    _ch(
        "INSERT INTO loom.instances "
        "(instance_id, schema_version, heartbeat_at, serving, stopped, deployment) "
        "VALUES ('memory-readers', 1000000, now64(3), 1, 0, 0)"
    )


def _rows(sql: str) -> str:
    host = os.environ["LOOM_CH_HOST"]
    port = os.environ.get("LOOM_CH_PORT", "8123")
    user = os.environ.get("LOOM_CH_USER", "loom")
    password = os.environ.get("LOOM_CH_PASSWORD", "loomdev")
    response = httpx.post(
        f"http://{host}:{port}/",
        params={"query": sql},
        auth=(user, password),
        timeout=30,
    )
    response.raise_for_status()
    return response.text


@pytest.mark.asyncio
async def test_readers_admit_alice_and_dr_rao_and_not_bob(
    control_plane_url: str, mint_test_token
) -> None:
    org = unique_org("readers")
    token = mint_test_token(org=org, namespaces=["clinic"], roles=["writer"])
    identity = {"org": org, "namespace": "clinic", "agent": "writer"}
    _beat()
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=120,
    ) as client:
        wrote = await client.post(
            "/v1/memory.set",
            json={
                **identity,
                "user_id": "alice",
                "memory_key": _KEY,
                "value": _SECRET,
                "memory_type": "semantic",
                "readers": ["alice"],
            },
        )
        assert wrote.status_code == 200, wrote.text

        assert await _visible(client, identity, "alice") is True
        assert await _visible(client, identity, "bob") is False
        assert await _visible(client, identity, "dr_rao") is False

        # Alice's own list counts the row it holds back from her once the list drops her.
        narrowed = await client.post(
            "/v1/memory.set",
            json={
                **identity,
                "user_id": "alice",
                "memory_key": _KEY,
                "value": _SECRET,
                "memory_type": "semantic",
                "readers": ["dr_rao"],
            },
        )
        assert narrowed.status_code == 200, narrowed.text
        alice_list = await client.post(
            "/v1/memory.list", json={**identity, "user_id": "alice", "limit": 20}
        )
        assert alice_list.status_code == 200, alice_list.text
        listed = alice_list.json()
        assert _SECRET not in alice_list.text
        assert listed["coverage"]["withheld"]["readers"] >= 1

        shared = await client.post(
            "/v1/memory.set",
            json={
                **identity,
                "user_id": "alice",
                "memory_key": _KEY,
                "value": _SECRET,
                "memory_type": "semantic",
                "readers": ["alice", "dr_rao"],
            },
        )
        assert shared.status_code == 200, shared.text
        assert await _visible(client, identity, "alice") is True
        assert await _visible(client, identity, "dr_rao") is True
        assert await _visible(client, identity, "bob") is False

        memory_id = shared.json()["memory_id"]
        known_as_of = datetime.now(UTC).isoformat()
        timed = await client.post(
            "/v1/memory.get_by_id",
            json={"org": org, "memory_id": memory_id, "known_as_of": known_as_of},
        )
        assert timed.status_code == 200, timed.text
        assert timed.json()["found"] is False
        assert _SECRET not in timed.text
        timed_get = await client.post(
            "/v1/memory.get",
            json={
                **identity,
                "user_id": "bob",
                "memory_key": _KEY,
                "known_as_of": known_as_of,
            },
        )
        assert timed_get.status_code == 200, timed_get.text
        assert timed_get.json()["found"] is False
        assert _SECRET not in timed_get.text

        outsider = await client.post(
            "/v1/memory.grant",
            json={**identity, "user_id": "bob", "memory_key": _KEY, "principal": "bob"},
        )
        assert outsider.status_code == 404, outsider.text
        assert "dr_rao" not in outsider.text

        # A later set that omits readers keeps the list.
        restated = await client.post(
            "/v1/memory.set",
            json={
                **identity,
                "user_id": "alice",
                "memory_key": _KEY,
                "value": _SECRET,
                "memory_type": "semantic",
            },
        )
        assert restated.status_code == 200, restated.text
        assert await _visible(client, identity, "dr_rao") is True

        unknown = await client.post(
            "/v1/memory.set",
            json={
                **identity,
                "user_id": "alice",
                "memory_key": _KEY,
                "value": "this must not be stored",
                "memory_type": "semantic",
                "readres": ["bob"],
            },
        )
        assert unknown.status_code == 422, unknown.text
        assert unknown.json()["detail"]["code"] == "UNKNOWN_ARGUMENT"
        still = await client.post(
            "/v1/memory.get",
            json={**identity, "user_id": "alice", "memory_key": _KEY},
        )
        assert still.status_code == 200 and still.json()["value"] == _SECRET

        granted = await client.post(
            "/v1/memory.grant",
            json={**identity, "user_id": "alice", "memory_key": _KEY, "principal": "nurse"},
        )
        assert granted.status_code == 200, granted.text
        assert granted.json()["updated"] == 1
        assert "nurse" in granted.json()["readers"]
        assert await _visible(client, identity, "nurse") is True

        revoked = await client.post(
            "/v1/memory.revoke",
            json={**identity, "user_id": "alice", "memory_key": _KEY, "principal": "dr_rao"},
        )
        assert revoked.status_code == 200, revoked.text
        assert "dr_rao" not in revoked.json()["readers"]
        assert await _visible(client, identity, "dr_rao") is False
        assert await _visible(client, identity, "alice") is True

        asked = await client.post(
            "/v1/memory.ask",
            json={
                **identity,
                "user_id": "dr_rao",
                "query": "When is Alice's clinic appointment?",
                "allow_synthesis": False,
            },
        )
        assert asked.status_code == 200, asked.text
        body = asked.json()
        assert _KEY not in body["memory_keys"]
        assert _SECRET not in asked.text

        bulk_unknown = await client.post(
            "/v1/memory.bulk_set",
            json={
                **identity,
                "user_id": "alice",
                "entries": [
                    {"memory_key": "other", "value": "no", "memory_type": "semantic", "readres": []}
                ],
            },
        )
        assert bulk_unknown.status_code == 422, bulk_unknown.text

        bulk = await client.post(
            "/v1/memory.bulk_set",
            json={
                **identity,
                "user_id": "alice",
                "entries": [
                    {
                        "memory_key": "shared-note",
                        "value": "the shared note",
                        "memory_type": "semantic",
                        "readers": ["alice", "dr_rao"],
                    }
                ],
            },
        )
        assert bulk.status_code == 200, bulk.text
        assert await _found(client, identity, "dr_rao", "shared-note") is True
        assert await _found(client, identity, "bob", "shared-note") is False

    _ch("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
    audit = _rows(
        "SELECT subject FROM loom.audit_log WHERE org = "
        f"'{org}' AND event_type IN ('memory.grant', 'memory.revoke') "
        "FORMAT TabSeparated"
    )
    assert "dr_rao" in audit and _KEY in audit and "nurse" in audit


async def _visible(client: httpx.AsyncClient, identity: dict[str, str], user: str) -> bool:
    found = await _found(client, identity, user, _KEY)

    async def agreed() -> bool:
        # The embedding follows the version row, so a search right after the write
        # can miss a row the get already serves.
        searched = await client.post(
            "/v1/memory.search",
            json={**identity, "user_id": user, "query": "clinic appointment Friday", "top_k": 5},
        )
        assert searched.status_code == 200, searched.text
        keys = [hit["memory_key"] for hit in searched.json()["results"]]
        leaked = _SECRET in searched.text and not found
        return (_KEY in keys) is found and not leaked

    await eventually(agreed, description=f"{user}'s search matches the get")
    return found


async def _found(client: httpx.AsyncClient, identity: dict[str, str], user: str, key: str) -> bool:
    got = await client.post(
        "/v1/memory.get",
        json={**identity, "user_id": user, "memory_key": key},
    )
    assert got.status_code == 200, got.text
    body = got.json()
    if body["found"]:
        assert _SECRET in got.text or key != _KEY
        return True
    assert _SECRET not in got.text
    return False
