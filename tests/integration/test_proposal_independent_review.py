"""Only an independent human administrator can approve a fact proposal."""

from __future__ import annotations

import httpx
import pytest

from server.settings import settings
from tests.integration._resources import unique_org


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reviewed", "replacement"),
    [
        ({"keep": 1, "first": None}, {"keep": 1, "second": None}),
        ({"keep": 1, "first": {}}, {"keep": 1, "second": {}}),
        (
            {"keep": 1, "nested": {"first": None}},
            {"keep": 1, "nested": {"second": None}},
        ),
        ({"keep": 1}, {"keep": 1, "added": None}),
    ],
)
async def test_proposal_approval_binds_the_complete_reviewed_value(
    control_plane_url: str, mint_test_token, reviewed: dict, replacement: dict
) -> None:
    from server.auth.jwt import mint_token
    from server.core.hashing import sha256_value

    org, ns = unique_org("proposal-full-hash"), "facts"
    identity = {"org": org, "namespace": ns, "agent": "author", "memory_key": "candidate"}
    author = mint_test_token(org=org, namespaces=[ns], subject="proposer")
    reviewer = mint_token(
        subject="reviewer", org=org, namespaces=[ns], roles=["admin"], is_service_account=False
    )
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as client:

        async def post(op: str, body: dict, bearer: str = author):
            return await client.post(
                f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}
            )

        wrote = await post("memory.set", {**identity, "value": reviewed, "proposed": True})
        assert wrote.status_code == 200, wrote.text
        assert wrote.json()["content_sha256"] == sha256_value(reviewed)
        read = await post("memory.get", {**identity, "include_proposed": True})
        assert read.status_code == 200, read.text
        assert read.json()["value"] == reviewed
        old_token = read.json()["content_sha256"]

        replaced = await post("memory.set", {**identity, "value": replacement, "proposed": True})
        assert replaced.status_code == 200, replaced.text
        assert replaced.json()["content_sha256"] == sha256_value(replacement)
        current = await post("memory.get", {**identity, "include_proposed": True})
        assert current.status_code == 200, current.text
        assert current.json()["value"] == replacement
        assert current.json()["content_sha256"] == old_token
        assert current.json()["status"] == "proposed"
        history = await post("memory.history", {**identity, "agent": "*", "limit": 1}, reviewer)
        assert history.status_code == 200, history.text
        reviewed_revision = history.json()["rows"][0]
        assert reviewed_revision["memory_id"] == replaced.json()["memory_id"]
        assert reviewed_revision["value"] == replacement
        assert reviewed_revision["content_sha256"] == sha256_value(replacement)
        decision = {
            "org": org,
            "namespace": ns,
            "memory_keys": ["candidate"],
            "decision": "accept",
        }
        for token in (old_token, wrote.json()["content_sha256"]):
            refused = await post(
                "memory.proposal_decide",
                {**decision, "approved_sha256": {"candidate": token}},
                reviewer,
            )
            assert refused.status_code == 200, refused.text
            assert refused.json()["decided"] == 0
            assert refused.json()["results"][0]["status"] == "proposed"
            assert refused.json()["results"][0]["reason"] == (
                "proposal content must match approved_sha256"
            )

        accepted = await post(
            "memory.proposal_decide",
            {**decision, "approved_sha256": {"candidate": reviewed_revision["content_sha256"]}},
            reviewer,
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["decided"] == 1
        got = await post("memory.get", identity)
        assert got.status_code == 200, got.text
        assert got.json()["value"] == replacement
        assert got.json()["status"] == "active"
        assert got.json()["verified_by"] == "human:reviewer"
        assert got.json()["verification"] == "human"
        history = await post("memory.history", {**identity, "agent": "*", "limit": 1}, reviewer)
        assert history.status_code == 200, history.text
        accepted_revision = history.json()["rows"][0]
        assert accepted_revision["value"] == replacement
        assert accepted_revision["content_sha256"] == accepted_revision["verified_sha256"]
        assert accepted_revision["content_sha256"] == sha256_value(replacement)


@pytest.mark.asyncio
async def test_proposal_acceptance_requires_an_independent_human_administrator(
    control_plane_url: str,
) -> None:
    from server.auth.jwt import mint_token

    org, ns = unique_org("proposal-review"), "facts"
    identity = {"org": org, "namespace": ns, "agent": "author", "memory_key": "candidate"}

    def token(subject: str, *, human: bool, role: str = "admin") -> str:
        return mint_token(
            subject=subject,
            org=org,
            namespaces=[ns],
            roles=[role],
            ttl_seconds=600,
            is_service_account=not human,
        )

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as client:

        async def post(op: str, body: dict, bearer: str | None):
            headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
            return await client.post(f"/v1/{op}", json=body, headers=headers)

        author = token("proposer", human=False)
        wrote = await post(
            "memory.set",
            {**identity, "value": "A candidate fact awaiting review", "proposed": True},
            author,
        )
        assert wrote.status_code == 200 and wrote.json()["status"] == "proposed", wrote.text
        promoted = await post("memory.promote", identity, author)
        assert promoted.status_code == 403, promoted.text
        history = await post("memory.history", {**identity, "limit": 1}, author)
        assert history.status_code == 200, history.text
        reviewed_revision = history.json()["rows"][0]
        assert reviewed_revision["value"] == "A candidate fact awaiting review"
        assert reviewed_revision["content_sha256"] == wrote.json()["content_sha256"]
        decision = {
            "org": org,
            "namespace": ns,
            "memory_keys": ["candidate"],
            "decision": "accept",
            "approved_sha256": {"candidate": reviewed_revision["content_sha256"]},
        }
        anonymous = await post("memory.proposal_decide", decision, None)
        assert anonymous.status_code == (401 if settings.auth_required else 403), anonymous.text
        for bearer in (author, token("reviewer", human=True, role="writer")):
            refused = await post("memory.proposal_decide", decision, bearer)
            assert refused.status_code == 403, refused.text
        self_approval = await post(
            "memory.proposal_decide", decision, token("proposer", human=True)
        )
        assert self_approval.status_code == 200 and self_approval.json()["decided"] == 0, (
            self_approval.text
        )
        accepted = await post("memory.proposal_decide", decision, token("reviewer", human=True))
        assert accepted.status_code == 200 and accepted.json()["decided"] == 1, accepted.text
        got = await post("memory.get", identity, author)
        assert got.status_code == 200, got.text
        assert got.json()["status"] == "active"
        assert got.json()["verified_by"] == "human:reviewer"
        assert got.json()["content_sha256"] == wrote.json()["content_sha256"]
