"""Proposal review selects its own revision before limiting key-wide history."""

import httpx
import pytest

from server.auth.jwt import mint_token
from server.core.hashing import sha256_value
from tests.integration._resources import unique_org


@pytest.mark.parametrize(
    "other_identity",
    [
        {"agent": "another-author"},
        {"agent": "author", "user_id": "another-user", "session_id": "another-session"},
    ],
)
async def test_review_selects_proposal_after_another_identity_is_deleted(
    control_plane_url: str, mint_test_token, other_identity: dict[str, str]
) -> None:
    org, ns = unique_org("proposal-revision"), "facts"
    scope = {"org": org, "namespace": ns}
    target = {
        **scope,
        "agent": "author",
        "user_id": "reviewed-user",
        "session_id": "reviewed-session",
        "memory_key": "candidate",
    }
    other = {**scope, "memory_key": "candidate", **other_identity}
    author = mint_test_token(org=org, namespaces=[ns], subject="proposer")
    reviewer = mint_token(
        subject="reviewer", org=org, namespaces=[ns], roles=["admin"], is_service_account=False
    )
    value = {"keep": 1, "first": None}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as client:

        async def post(op: str, body: dict, bearer: str = author):
            response = await client.post(
                f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}
            )
            assert response.status_code == 200, response.text
            return response.json()

        await post("memory.set", {**other, "value": "another pending fact", "proposed": True})
        wrote = await post("memory.set", {**target, "value": value, "proposed": True})
        await post("memory.delete", other)
        proposals = await post("memory.proposals", scope, reviewer)
        assert [row["memory_id"] for row in proposals["proposals"]] == [wrote["memory_id"]]
        history_input = {**scope, "agent": "*", "memory_key": "candidate", "limit": 1}
        key_history = await post("memory.history", history_input, reviewer)
        assert key_history["rows"][0]["memory_id"] != wrote["memory_id"]
        assert key_history["rows"][0]["tombstoned_at"]

        reviewed = await post(
            "memory.history", {**history_input, "memory_id": wrote["memory_id"]}, reviewer
        )
        assert len(reviewed["rows"]) == 1
        revision = reviewed["rows"][0]
        assert revision["memory_id"] == wrote["memory_id"]
        assert revision["status"] == "proposed"
        assert revision["value"] == value
        assert revision["content_sha256"] == sha256_value(value)
        wrong_key = await post(
            "memory.history",
            {**history_input, "memory_key": "unrelated", "memory_id": wrote["memory_id"]},
            reviewer,
        )
        assert wrong_key["rows"] == []
        broad_reviewer = mint_token(
            subject="reviewer", org=org, namespaces=[ns, "unrelated"], roles=["admin"]
        )
        for mismatch in [
            {"namespace": "unrelated"},
            {"memory_id": "00000000-0000-0000-0000-000000000001"},
        ]:
            absent = await post(
                "memory.history",
                {**history_input, "memory_id": wrote["memory_id"], **mismatch},
                broad_reviewer,
            )
            assert absent["rows"] == []
        other_org = unique_org("proposal-other-org")
        outside = mint_test_token(org=other_org, namespaces=[ns], subject="other-reader")
        absent = await post(
            "memory.history",
            {**history_input, "org": other_org, "memory_id": wrote["memory_id"]},
            outside,
        )
        assert absent["rows"] == []
        for read_scope, mismatch in [
            ("own_user", {"user_id": "another-user"}),
            ("own_session", {"user_id": "reviewed-user", "session_id": "another-session"}),
        ]:
            scoped_reviewer = mint_token(
                subject="scoped-reviewer",
                org=org,
                namespaces=[ns],
                roles=["admin"],
                read_scope=read_scope,
            )
            scoped_input = {
                **history_input,
                "memory_id": wrote["memory_id"],
                "user_id": target["user_id"],
                "session_id": target["session_id"],
            }
            visible = await post("memory.history", scoped_input, scoped_reviewer)
            assert visible["rows"][0]["memory_id"] == wrote["memory_id"]
            absent = await post("memory.history", {**scoped_input, **mismatch}, scoped_reviewer)
            assert absent["rows"] == []

        accepted = await post(
            "memory.proposal_decide",
            {
                **scope,
                "memory_keys": ["candidate"],
                "decision": "accept",
                "approved_sha256": {"candidate": revision["content_sha256"]},
            },
            reviewer,
        )
        assert accepted["decided"] == 1
        stored = await post("memory.get", target)
        assert stored["memory_id"] == wrote["memory_id"]
        assert stored["value"] == value
        assert stored["status"] == "active"
        assert stored["verified_by"] == "human:reviewer"


@pytest.mark.parametrize("change", ["replace", "delete"])
async def test_filtered_history_follows_the_targets_latest_revision(
    control_plane_url: str, mint_test_token, change: str
) -> None:
    org, ns = unique_org("proposal-target-change"), "facts"
    target = {"org": org, "namespace": ns, "agent": "author", "memory_key": "candidate"}
    author = mint_test_token(org=org, namespaces=[ns], subject="proposer")
    reviewer = mint_token(
        subject="reviewer", org=org, namespaces=[ns], roles=["admin"], is_service_account=False
    )
    original = {"keep": 1, "first": None}
    replacement = {"keep": 1, "second": None}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as client:

        async def post(op: str, body: dict, bearer: str = author):
            response = await client.post(
                f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}
            )
            assert response.status_code == 200, response.text
            return response.json()

        wrote = await post("memory.set", {**target, "value": original, "proposed": True})
        history_input = {**target, "agent": "*", "memory_id": wrote["memory_id"], "limit": 1}
        before = (await post("memory.history", history_input, reviewer))["rows"][0]
        assert before["content_sha256"] == sha256_value(original)
        if change == "replace":
            await post("memory.set", {**target, "value": replacement, "proposed": True})
        else:
            await post("memory.delete", target)
        after = (await post("memory.history", history_input, reviewer))["rows"][0]
        assert after["memory_id"] == wrote["memory_id"]
        assert int(after["version_text"]) > int(before["version_text"])
        if change == "replace":
            assert after["value"] == replacement
            assert after["content_sha256"] == sha256_value(replacement)
            assert not after["tombstoned_at"]
        else:
            assert after["tombstoned_at"]
        refused = await post(
            "memory.proposal_decide",
            {
                "org": org,
                "namespace": ns,
                "memory_keys": ["candidate"],
                "decision": "accept",
                "approved_sha256": {"candidate": before["content_sha256"]},
            },
            reviewer,
        )
        assert refused["decided"] == 0
