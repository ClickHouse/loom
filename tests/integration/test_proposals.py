"""A proposal of a type that is not embedded waits for review and is accepted from it."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from server.auth.jwt import mint_token
from tests.integration._resources import unique_org


@pytest.mark.asyncio
async def test_a_profile_proposal_is_accepted_from_its_review(control_plane_url: str) -> None:
    """A `profile` proposal is stored pending and kept out of the rendered profile; the
    review lists it, and an accept with the listed hash makes it the served section."""
    org, ns = unique_org("proposal-profile"), "people"
    scope = {"org": org, "namespace": ns}
    identity = {**scope, "agent": "author", "memory_key": "drinks"}
    value = "Prefers oolong tea in the afternoon"

    def token(subject: str, *, human: bool, role: str) -> str:
        return mint_token(
            subject=subject,
            org=org,
            namespaces=[ns],
            roles=[role],
            ttl_seconds=600,
            is_service_account=not human,
        )

    author = token("proposer", human=False, role="writer")
    reviewer = token("reviewer", human=True, role="admin")

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as client:

        async def call(op: str, body: dict[str, Any], bearer: str) -> dict[str, Any]:
            r = await client.post(
                f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}
            )
            assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
            return r.json()

        async def pending() -> list[dict[str, Any]]:
            return (await call("memory.proposals", scope, reviewer))["proposals"]

        async def rendered() -> list[str]:
            return (await call("profile.render", {**scope, "agent": "author"}, author))["labels"]

        wrote = await call(
            "memory.set",
            {**identity, "value": value, "memory_type": "profile", "proposed": True},
            author,
        )
        assert wrote["status"] == "proposed", wrote

        [listed] = await pending()
        assert (listed["memory_key"], listed["memory_type"]) == ("drinks", "profile")
        assert listed["memory_id"] == wrote["memory_id"]
        assert listed["content_sha256"] == wrote["content_sha256"]
        assert await rendered() == []

        decided = await call(
            "memory.proposal_decide",
            {
                **scope,
                "memory_keys": ["drinks"],
                "decision": "accept",
                "approved_sha256": {"drinks": listed["content_sha256"]},
            },
            reviewer,
        )
        assert decided["decided"] == 1, decided
        assert decided["results"] == [
            {"memory_key": "drinks", "decided": True, "status": "active", "reason": ""}
        ]

        assert await pending() == []
        got = await call("memory.get", identity, author)
        assert got["found"] is True
        assert (got["status"], got["memory_type"], got["value"]) == ("active", "profile", value)
        assert got["memory_id"] == wrote["memory_id"]
        assert got["content_sha256"] == wrote["content_sha256"]
        assert got["verified_by"] == "human:reviewer"
        assert await rendered() == ["drinks"]
