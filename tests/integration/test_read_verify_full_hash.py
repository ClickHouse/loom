"""Read and verify full object content through the SDK and persistent store."""

import json
import uuid

import pytest

from tests.integration._resources import unique_org

ORG = unique_org("read-verify-full")


@pytest.fixture
async def null_store(ch_client):
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


@pytest.mark.parametrize("is_service_account", [False, True])
async def test_persisted_scalar_null_round_trips_read_verify_and_revoke(
    control_plane_url, ch_client, null_store, is_service_account
):
    import httpx
    from loom import Agent, PreconditionFailed

    from server.auth.jwt import mint_token
    from server.core.ch import set_query_tag
    from server.core.hashing import sha256_value
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory import store as memory_repo
    from server.memory.store.rows import build_memory_version_row, version_over

    ns = f"scalar-null-{uuid.uuid4().hex[:8]}"
    token = mint_token(
        org=ORG,
        namespaces=[ns],
        roles=["writer"],
        subject="reader",
        is_service_account=is_service_account,
        ttl_seconds=600,
    )
    full = sha256_value(None)
    state = "process" if is_service_account else "human"
    async with Agent(
        org=ORG, namespace=ns, agent="writer", base_url=control_plane_url, api_key=token
    ) as agent:
        seed = await agent.memory.set("scalar", "seed", memory_type="semantic")
        mid = seed["memory_id"]
        set_query_tag("test.persisted_scalar_null")
        ch = null_store
        row = await memory_repo.get_by_id(
            mid, org=ORG, namespace=ns, fresh=True, strong=True, scope=WHOLE_NAMESPACE
        )
        assert row is not None
        # Stored versions can carry scalar null although memory.set rejects null input.
        nullable = row.model_copy(update={"value": None, "value_text": "null", "value_json": "{}"})
        version_row = build_memory_version_row(
            nullable,
            version=version_over(row),
            content_sha256=full,
            verified_by="",
            verified_sha256="",
            verified_at=None,
        )
        assert version_row["value"] == "null"
        await memory_repo.insert_versions_over_heads([version_row], [row], ch=ch, exact=True)

        async def assert_reads(verification):
            point = await agent.memory.get("scalar")
            by_id = await agent.memory.get_by_id(mid)
            bulk = await agent.memory.bulk_get(["scalar"])
            for detail in (point, by_id, bulk["results"]["scalar"]):
                assert "value" in detail and detail["value"] is None
                assert detail["canonical_content_sha256"] == full
                assert detail["content_sha256"] == ""
                assert detail["verification"] == verification
            async with httpx.AsyncClient(
                base_url=control_plane_url,
                headers={"Authorization": f"Bearer {token}"},
                timeout=30,
            ) as client:
                for sort in ("recency", "score"):
                    response = await client.post(
                        "/v1/memory.list",
                        json={
                            "org": ORG,
                            "namespace": ns,
                            "agent": "writer",
                            "sort_by": sort,
                            "limit": 10,
                        },
                    )
                    assert response.status_code == 200, response.text
                    (entry,) = response.json()["entries"]
                    assert entry["value"] is None and not entry["value_truncated"]
                    assert entry["verification"] == verification

        await assert_reads("none")
        attested = await agent.memory.verify(memory_id=mid, if_match_sha256=full)
        assert attested["changed"] and attested["verification"] == state
        assert attested["content_sha256"] == full
        await assert_reads(state)
        (persisted,) = ch_client.query(
            "SELECT value, toString(content_sha256), toString(verified_sha256) "
            "FROM loom.memory FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND memory_id = {mid:UUID}",
            parameters={"org": ORG, "ns": ns, "mid": mid},
        ).result_rows
        assert persisted == ("null", full, full)
        again = await agent.memory.verify(memory_id=mid, if_match_sha256=full)
        assert not again["changed"] and again["version"] == attested["version"]
        revoked = await agent.memory.verify(memory_id=mid, revoke=True, if_match_sha256=full)
        assert revoked["changed"] and revoked["verification"] == "none"
        await assert_reads("none")
        (persisted,) = ch_client.query(
            "SELECT value, toString(content_sha256), toString(verified_sha256), verified_by "
            "FROM loom.memory FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND memory_id = {mid:UUID}",
            parameters={"org": ORG, "ns": ns, "mid": mid},
        ).result_rows
        assert persisted == ("null", full, "", "")
        again = await agent.memory.verify(memory_id=mid, revoke=True, if_match_sha256=full)
        assert not again["changed"]
        replaced = await agent.memory.update_by_id(mid, "null")
        for revoke in (False, True):
            with pytest.raises(PreconditionFailed):
                await agent.memory.verify(memory_id=mid, revoke=revoke, if_match_sha256=full)
            current = await agent.memory.get("scalar")
            assert current["version"] == replaced["new_version"]
            assert current["value"] == "null"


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


@pytest.mark.parametrize("attestation", ["full", "projected"])
async def test_read_binds_attestation_to_persisted_full_value(
    control_plane_url, mint_test_token, ch_client, attestation
):
    import httpx
    from loom import Agent

    from server.core.hashing import served_content_sha256

    ns = f"attestation-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"])
    value = {"keep": 1, "omitted": None}
    full = served_content_sha256(value)
    projected = served_content_sha256({"keep": 1})
    async with Agent(
        org=ORG, namespace=ns, agent="writer", base_url=control_plane_url, api_key=token
    ) as agent:
        written = await agent.memory.set("object", value, memory_type="semantic")
        mid = written["memory_id"]
        # Reproduce a version written by the preceding replica, preserving its full value.
        ch_client.command(
            "ALTER TABLE loom.memory UPDATE content_sha256 = {projected:String}, "
            "verified_sha256 = {attested:String}, verified_by = 'human:reader' "
            "WHERE org = {org:String} AND namespace = {ns:String} AND memory_id = {mid:UUID}",
            parameters={
                "org": ORG,
                "ns": ns,
                "mid": mid,
                "projected": projected,
                "attested": full if attestation == "full" else projected,
            },
            settings={"mutations_sync": 2},
        )
        async with httpx.AsyncClient(
            base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=30
        ) as client:
            identity = {"org": ORG, "namespace": ns, "agent": "writer"}
            outputs = []
            for op, body in [
                ("memory.get", {**identity, "memory_key": "object"}),
                ("memory.get_by_id", {"org": ORG, "memory_id": mid}),
                ("memory.bulk_get", {**identity, "memory_keys": ["object"]}),
            ]:
                response = await client.post(f"/v1/{op}", json=body)
                assert response.status_code == 200, response.text
                result = response.json()
                outputs.append(result["results"]["object"] if op == "memory.bulk_get" else result)
            for detail in outputs:
                assert detail["value"] == value
                assert detail["canonical_content_sha256"] == full
                assert detail["verification"] == ("human" if attestation == "full" else "stale")
            # The stored digest must not make list and point attestations disagree.
            listed = await client.post("/v1/memory.list", json={**identity, "limit": 10})
            assert listed.status_code == 200, listed.text
            (entry,) = [e for e in listed.json()["entries"] if e["memory_key"] == "object"]
            assert entry["value"] == value
            assert entry["verification"] == ("human" if attestation == "full" else "stale")


async def test_definition_approval_refuses_projection_and_intervening_omitted_edit(
    control_plane_url, mint_test_token, ch_client
):
    from loom import Agent, PreconditionFailed

    ns = f"definition-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["admin", "writer"])
    key = "definition/term"
    value = {"term": "Full content", "body": "The complete definition.", "omitted": None}
    async with Agent(
        org=ORG, namespace=ns, agent="definer", base_url=control_plane_url, api_key=token
    ) as agent:
        written = await agent.memory.set(key, value, memory_type="definition", agent_id="-")
        detail = await agent.memory.get(key, agent_id="-")
        full = detail["canonical_content_sha256"]
        projected = detail["content_sha256"]
        assert full != projected
        with pytest.raises(PreconditionFailed):
            await agent.memory.promote(key, agent_id="-", approved_sha256=projected)
        replacement = {**value, "omitted": {}}
        await agent.memory.update_by_id(written["memory_id"], replacement)
        with pytest.raises(PreconditionFailed):
            await agent.memory.promote(key, agent_id="-", approved_sha256=full)
        rows = ch_client.query(
            "SELECT count() FROM loom.shared WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": ORG, "ns": ns},
        ).result_rows
        assert rows == [(0,)]
        current = await agent.memory.get(key, agent_id="-")
        assert current["content_sha256"] == projected
        shared = await agent.memory.promote(
            key, agent_id="-", approved_sha256=current["canonical_content_sha256"]
        )
        assert shared["shared_memory_key"] == key
        (stored,) = ch_client.query(
            "SELECT value FROM loom.shared FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}",
            parameters={"org": ORG, "ns": ns, "key": key},
        ).result_rows
        assert json.loads(stored[0]) == replacement
