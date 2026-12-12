"""Full object reads, attestations and approvals bind to the same content."""

import json
import uuid

import httpx
import pytest

from server.core.hashing import sha256_value
from tests.integration._resources import unique_org

ORG = unique_org("full-object")


@pytest.mark.parametrize("raw", ['"import summary"', "null", ' {\n "keep": 1, "omitted": null\n}'])
async def test_imported_native_content_and_stored_object_bytes_survive_verify(
    control_plane_url, mint_test_token, ch_client, raw
):
    from loom import Agent

    from server.core.datetimes import naive_utc_now
    from server.memory.store import MemoryRow, build_memory_version_row

    ns = f"import-{uuid.uuid4().hex[:8]}"
    native = {"reasoning": "imported evidence"} if not raw.lstrip().startswith("{") else {"keep": 1}
    expected = native if not raw.lstrip().startswith("{") else json.loads(raw)
    row = MemoryRow(
        memory_id=str(uuid.uuid4()),
        org=ORG,
        namespace=ns,
        agent="writer",
        user_id="-",
        session_id="-",
        memory_key="import",
        memory_type="definition",
        value=expected,
        value_text=raw,
        value_json=json.dumps(native),
        confidence=0.9,
        version=1,
        pinned=False,
        created_at=naive_utc_now(),
        updated_at=naive_utc_now(),
        last_reinforced_at=naive_utc_now(),
        expires_at=None,
        content_sha256=sha256_value(expected),
        actor="process:import",
        source_class="imported",
    )
    persisted = build_memory_version_row(row)
    ch_client.insert("loom.memory", [list(persisted.values())], column_names=list(persisted))
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"])
    async with Agent(
        org=ORG, namespace=ns, agent="writer", base_url=control_plane_url, api_key=token
    ) as agent:
        read = await agent.memory.get("import")
        assert read["value"] == expected and read["content_sha256"] == sha256_value(expected)
        verified = await agent.memory.verify("import", if_match_sha256=read["content_sha256"])
        assert verified["changed"]
        after = await agent.memory.get_by_id(row.memory_id)
        assert after["value"] == expected and after["verification"] == "process"
        stored = ch_client.query(
            "SELECT value, toString(value_json) FROM loom.memory FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": ORG, "ns": ns},
        ).result_rows
        assert len(stored) == 1
        assert stored[0][0] == raw and json.loads(stored[0][1]) == native


@pytest.mark.parametrize("source", ["get", "get_by_id", "bulk_get"])
@pytest.mark.parametrize("omitted", [None, {}])
async def test_full_read_hash_verifies_and_rejects_omitted_edits(
    control_plane_url, mint_test_token, ch_client, source, omitted
):
    from loom import Agent, PreconditionFailed

    ns = f"full-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"])
    async with Agent(
        org=ORG, namespace=ns, agent="writer", base_url=control_plane_url, api_key=token
    ) as agent:
        value = {"keep": 1, "omitted": omitted}
        written = await agent.memory.set("object", value, memory_type="definition")
        mid = written["memory_id"]

        async def read():
            if source == "get":
                return await agent.memory.get("object")
            if source == "get_by_id":
                return await agent.memory.get_by_id(mid)
            return (await agent.memory.bulk_get(["object"]))["results"]["object"]

        detail = await read()
        digest = detail["content_sha256"]
        assert detail["value"] == value and digest == sha256_value(value)
        for revoke in (False, True):
            result = await agent.memory.verify(memory_id=mid, if_match_sha256=digest, revoke=revoke)
            assert result["changed"]
            after = await read()
            assert after["value"] == value and after["content_sha256"] == digest
            assert after["verification"] == ("none" if revoke else "process")
            again = await agent.memory.verify(memory_id=mid, if_match_sha256=digest, revoke=revoke)
            assert not again["changed"]
            rows = ch_client.query(
                "SELECT value, toString(content_sha256), toString(verified_sha256) "
                "FROM loom.memory FINAL WHERE org = {org:String} "
                "AND namespace = {ns:String} AND memory_id = {mid:UUID}",
                parameters={"org": ORG, "ns": ns, "mid": mid},
            ).result_rows
            assert len(rows) == 1
            raw, stored_hash, verified_hash = rows[0]
            assert json.loads(raw) == value and stored_hash == digest
            assert verified_hash == ("" if revoke else digest)

        replacement = {"keep": 1, "omitted": {} if omitted is None else None}
        await agent.memory.update_by_id(mid, replacement)
        current = await read()
        assert current["value"] == replacement
        assert current["content_sha256"] == sha256_value(replacement) != digest
        for revoke in (False, True):
            with pytest.raises(PreconditionFailed):
                await agent.memory.verify(memory_id=mid, if_match_sha256=digest, revoke=revoke)
            assert (await read())["version"] == current["version"]


async def test_proposal_approval_rejects_an_omitted_edit_and_accepts_the_full_read(
    control_plane_url, mint_test_token
):
    from server.auth.jwt import mint_token

    ns = f"proposal-{uuid.uuid4().hex[:8]}"
    author = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="author")
    reviewer = mint_token(
        subject="reviewer",
        org=ORG,
        namespaces=[ns],
        roles=["admin", "writer"],
        ttl_seconds=600,
        is_service_account=False,
    )
    identity = {"org": ORG, "namespace": ns, "agent": "writer", "memory_key": "object"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as client:

        async def call(token, op, body):
            response = await client.post(
                f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}
            )
            assert response.status_code == 200, response.text
            return response.json()

        value = {"keep": 1, "omitted": None, "nested": {}}
        written = await call(
            author,
            "memory.set",
            {
                **identity,
                "value": value,
                "proposed": True,
                "classify": False,
            },
        )
        history_body = {**identity, "memory_id": written["memory_id"], "limit": 1}
        read = (await call(reviewer, "memory.history", history_body))["rows"][0]
        assert read["value"] == value and read["content_sha256"] == sha256_value(value)
        replacement = {"keep": 1, "changed_omission": None, "nested": {}}
        await call(
            author,
            "memory.set",
            {
                **identity,
                "value": replacement,
                "proposed": True,
                "classify": False,
            },
        )
        decision = {
            "org": ORG,
            "namespace": ns,
            "memory_keys": ["object"],
            "decision": "accept",
            "approved_sha256": {"object": read["content_sha256"]},
        }
        assert (await call(reviewer, "memory.proposal_decide", decision))["decided"] == 0
        current = (await call(reviewer, "memory.history", history_body))["rows"][0]
        assert current["status"] == "proposed" and current["value"] == replacement
        decision["approved_sha256"] = {"object": current["content_sha256"]}
        assert (await call(reviewer, "memory.proposal_decide", decision))["decided"] == 1
        accepted = (await call(reviewer, "memory.history", history_body))["rows"][0]
        assert accepted["status"] == "active" and accepted["value"] == replacement
