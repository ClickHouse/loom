"""Read and verify full object content through the SDK and persistent store."""

import json
import uuid

import pytest

from tests.integration._resources import unique_org

ORG = unique_org("read-verify-full")


@pytest.mark.parametrize("source", ["get", "get_by_id"])
@pytest.mark.parametrize("omitted", [None, {}])
async def test_full_read_hash_attests_and_rejects_omitted_member_changes(
    control_plane_url, mint_test_token, ch_client, source, omitted
):
    from loom import Agent, PreconditionFailed

    from server.core.hashing import served_content_sha256

    ns = f"full-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"])
    async with Agent(
        org=ORG, namespace=ns, agent="writer", base_url=control_plane_url, api_key=token
    ) as agent:
        value = {"keep": 1, "omitted": omitted}
        written = await agent.memory.set("object", value, memory_type="semantic")
        mid = written["memory_id"]

        async def read():
            if source == "get":
                return await agent.memory.get("object")
            return await agent.memory.get_by_id(mid)

        def stored():
            return ch_client.query(
                "SELECT value, toString(content_sha256), toString(verified_sha256) "
                "FROM loom.memory FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND memory_id = {mid:UUID}",
                parameters={"org": ORG, "ns": ns, "mid": mid},
            ).result_rows[0]

        detail = await read()
        full = detail["canonical_content_sha256"]
        assert detail["value"] == value
        assert full == served_content_sha256(value)
        assert full != detail["content_sha256"]
        attested = await agent.memory.verify(memory_id=mid, if_match_sha256=full)
        assert attested["found"] and attested["changed"]
        assert attested["content_sha256"] == full
        persisted = await read()
        assert persisted["value"] == value
        assert persisted["verification"] == "process"
        body, stored_hash, verified_hash = stored()
        assert json.loads(body) == value
        assert stored_hash == verified_hash == full
        again = await agent.memory.verify(memory_id=mid, if_match_sha256=full)
        assert again["found"] and not again["changed"]
        revoked = await agent.memory.verify(memory_id=mid, revoke=True, if_match_sha256=full)
        assert revoked["changed"] and revoked["verification"] == "none"
        persisted = await read()
        assert persisted["value"] == value and persisted["verified_by"] == ""
        body, stored_hash, verified_hash = stored()
        assert json.loads(body) == value
        assert stored_hash == full and verified_hash == ""
        again = await agent.memory.verify(memory_id=mid, revoke=True, if_match_sha256=full)
        assert again["found"] and not again["changed"]

        replacement = {"keep": 1, "omitted": {} if omitted is None else None}
        updated = await agent.memory.update_by_id(mid, replacement)
        assert updated["updated"]
        current = await read()
        assert current["value"] == replacement
        assert current["content_sha256"] == detail["content_sha256"]
        assert current["canonical_content_sha256"] != full
        for revoke in (False, True):
            with pytest.raises(PreconditionFailed):
                await agent.memory.verify(memory_id=mid, revoke=revoke, if_match_sha256=full)
            unchanged = await read()
            assert unchanged["version"] == current["version"]
            assert unchanged["value"] == replacement
            assert unchanged["verification"] == "none"
