"""Full object reads, attestations and approvals bind to the same content."""

import json
import os
import uuid

import httpx
import pytest

from server.core.hashing import sha256_value
from tests.integration._resources import unique_org

ORG = unique_org("full-object")


@pytest.fixture
def projection_mode() -> bool:
    return os.environ.get("LOOM_MEMORY_CONTENT_HASH_MODE", "projection") == "projection"


@pytest.mark.parametrize(
    ("raw", "native", "legacy"),
    [
        (
            '"import summary"',
            {"reasoning": "imported evidence"},
            {"reasoning": "imported evidence"},
        ),
        ("null", {"reasoning": "imported evidence"}, {"reasoning": "imported evidence"}),
        (' {\n "keep": 1, "omitted": null\n}', {"keep": 1}, {"keep": 1}),
        (
            '{"items":[1.5,null,9007199254740993]}',
            {"items": [1.5, None, 9007199254740992]},
            {"items": [1.5, None, 9007199254740992]},
        ),
    ],
)
async def test_imported_native_content_and_stored_object_bytes_survive_verify(
    control_plane_url, mint_test_token, ch_client, projection_mode, raw, native, legacy
):
    from loom import Agent

    from server.core.datetimes import naive_utc_now
    from server.memory.store import MemoryRow, build_memory_version_row

    ns = f"import-{uuid.uuid4().hex[:8]}"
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
        digest = sha256_value(legacy if projection_mode else expected)
        read = await agent.memory.get("import")
        assert read["value"] == expected and read["content_sha256"] == digest
        bulk = (await agent.memory.bulk_get(["import"]))["results"]["import"]
        assert bulk["value"] == expected and bulk["content_sha256"] == digest
        listed = (await agent.memory.list())["entries"][0]
        assert listed["content_sha256"] == digest
        verified = await agent.memory.verify("import", if_match_sha256=listed["content_sha256"])
        assert verified["changed"] and verified["content_sha256"] == digest
        after = await agent.memory.get_by_id(row.memory_id)
        assert after["value"] == expected and after["verification"] == "process"
        stored = ch_client.query(
            "SELECT value, toString(value_json), toString(content_sha256), "
            "toString(verified_sha256) FROM loom.memory FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": ORG, "ns": ns},
        ).result_rows
        assert len(stored) == 1
        assert stored[0][0] == raw and json.loads(stored[0][1]) == native
        assert stored[0][2:] == (digest, digest)


@pytest.mark.parametrize("source", ["get", "get_by_id", "bulk_get"])
@pytest.mark.parametrize("omitted", [None, {}])
async def test_full_read_and_verify_across_an_omitted_edit(
    control_plane_url, mint_test_token, ch_client, projection_mode, source, omitted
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
        assert detail["value"] == value
        assert digest == sha256_value({"keep": 1} if projection_mode else value)
        for revoke in (False, True, False):
            result = await agent.memory.verify(memory_id=mid, if_match_sha256=digest, revoke=revoke)
            assert result["changed"]
            after = await read()
            assert after["value"] == value and after["content_sha256"] == digest
            assert after["verification"] == ("none" if revoke else "process")
            again = await agent.memory.verify(memory_id=mid, if_match_sha256=digest, revoke=revoke)
            assert again["changed"] is not revoke
            assert (await read())["version"] == (result["version"] if revoke else again["version"])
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
        await agent.memory.update_by_id(mid, replacement, if_match_sha256=digest)
        current = await read()
        assert current["value"] == replacement
        assert current["verification"] == ("process" if projection_mode else "stale")
        assert current["content_sha256"] == (
            digest if projection_mode else sha256_value(replacement)
        )
        previous = sha256_value(value)
        assert previous != current["content_sha256"]
        for revoke in (False, True):
            with pytest.raises(PreconditionFailed):
                await agent.memory.verify(memory_id=mid, if_match_sha256=previous, revoke=revoke)
            assert (await read())["version"] == current["version"]


async def test_proposal_approval_uses_the_read_hash_for_the_configured_mode(
    control_plane_url, mint_test_token, ch_client, projection_mode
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
        assert read["value"] == value
        assert read["content_sha256"] == sha256_value({"keep": 1} if projection_mode else value)
        replacement = {"keep": 2 if projection_mode else 1, "changed_omission": None, "nested": {}}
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
        point = await call(reviewer, "memory.get", identity)
        assert point["verification"] == "human"
        stored = ch_client.query(
            "SELECT toString(content_sha256), toString(verified_sha256) "
            "FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": ORG, "ns": ns},
        ).result_rows
        assert stored == [(point["content_sha256"], point["content_sha256"])]


async def test_metadata_update_preserves_verification_until_the_value_changes(
    control_plane_url, mint_test_token, projection_mode
):
    from loom import Agent

    ns = f"metadata-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"])
    async with Agent(
        org=ORG, namespace=ns, agent="writer", base_url=control_plane_url, api_key=token
    ) as agent:
        value = {"keep": 1, "omitted": None}
        written = await agent.memory.set("object", value, memory_type="definition")
        digest = (await agent.memory.get("object"))["content_sha256"]
        await agent.memory.verify("object", if_match_sha256=digest)
        mid = written["memory_id"]
        await agent.memory.update_by_id(mid, tags=["reviewed"], if_match_sha256=digest)
        read = await agent.memory.get("object")
        assert read["value"] == value and read["tags"] == ["reviewed"]
        assert read["content_sha256"] == digest and read["verification"] == "process"
        await agent.memory.update_by_id(mid, {"keep": 2, "omitted": None}, if_match_sha256=digest)
        changed = await agent.memory.get("object")
        assert changed["content_sha256"] != digest and changed["verification"] == "stale"


@pytest.mark.parametrize(
    "bits",
    [
        [True, 2],
        [False, 2],
        [True, 2.5],
        [True, False],
        [True, 2, "x"],
        [True, 2, None],
        [[True], [2]],
        [True, {"a": 2}],
    ],
)
async def test_mixed_boolean_array_tokens_match_set_history_get_and_verify(
    control_plane_url, mint_test_token, projection_mode, bits
):
    from loom import Agent

    ns = f"mixed-bools-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"])
    value = {"bits": bits}
    async with Agent(
        org=ORG, namespace=ns, agent="writer", base_url=control_plane_url, api_key=token
    ) as agent:
        written = await agent.memory.set("object", value, memory_type="definition")
        point = await agent.memory.get("object")
        history = (await agent.memory.history("object", limit=1))[0]
        assert point["value"] == history["value"] == value
        assert written["content_sha256"] == history["content_sha256"] == point["content_sha256"]
        verified = await agent.memory.verify("object", if_match_sha256=history["content_sha256"])
        assert verified["content_sha256"] == point["content_sha256"]


async def test_object_decision_confirmation_uses_the_read_hash(
    control_plane_url, mint_test_token, ch_client, projection_mode
):
    from server.core.datetimes import naive_utc_now
    from server.memory.store import MemoryRow, build_memory_version_row

    ns = f"decision-{uuid.uuid4().hex[:8]}"
    value = {"decision": "Use the existing store", "omitted": None}
    row = MemoryRow(
        memory_id=str(uuid.uuid4()),
        org=ORG,
        namespace=ns,
        agent="writer",
        memory_key="decision",
        user_id="-",
        session_id="-",
        memory_type="decision",
        value=value,
        value_text=json.dumps(value),
        value_json=json.dumps(value),
        confidence=0.9,
        version=1,
        pinned=False,
        created_at=naive_utc_now(),
        updated_at=naive_utc_now(),
        last_reinforced_at=naive_utc_now(),
        expires_at=None,
        content_sha256=sha256_value(value),
        actor="human:author",
        source_class="imported",
    )
    persisted = build_memory_version_row(row)
    ch_client.insert("loom.memory", [list(persisted.values())], column_names=list(persisted))
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], is_service_account=False)
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=60
    ) as client:
        body = {"org": ORG, "namespace": ns, "memory_id": row.memory_id}
        read = await client.post("/v1/memory.get_by_id", json=body)
        assert read.status_code == 200, read.text
        digest = read.json()["content_sha256"]
        expected = {"decision": value["decision"]} if projection_mode else value
        assert digest == sha256_value(expected)
        for changed in (True, False):
            result = await client.post(
                "/v1/decision.review", json={**body, "action": "confirm", "if_match_sha256": digest}
            )
            assert result.status_code == 200, result.text
            assert result.json()["changed"] is changed
            assert result.json()["content_sha256"] == digest
            assert result.json()["confirmation"]["state"] == "confirmed"
        after = await client.post("/v1/memory.get_by_id", json=body)
        assert after.status_code == 200, after.text
        assert after.json()["verification"] == "human" and after.json()["value"] == value
        revised_value = {**value, "omitted": {}}
        revised = await client.post(
            "/v1/memory.update_by_id",
            json={**body, "value": revised_value, "if_match_sha256": digest},
        )
        assert revised.status_code == 200, revised.text
        assert revised.json()["updated"] is True
        for decision_text in (value["decision"], "Use another store"):
            if decision_text != value["decision"]:
                revised = await client.post(
                    "/v1/memory.update_by_id",
                    json={**body, "value": {**revised_value, "decision": decision_text}},
                )
                assert revised.status_code == 200, revised.text
                assert revised.json()["updated"] is True
            confirmations = []
            for sort in ({}, {"sort_by": "score"}):
                listed = await client.post(
                    "/v1/memory.list",
                    json={
                        "org": ORG,
                        "namespace": ns,
                        "agent": row.agent,
                        "memory_type": "decision",
                        **sort,
                    },
                )
                assert listed.status_code == 200, listed.text
                entries = listed.json()["entries"]
                assert len(entries) == 1, listed.text
                assert entries[0]["memory_id"] == row.memory_id
                confirmation = entries[0]["confirmation"]
                stale = not projection_mode or decision_text != value["decision"]
                assert confirmation["state"] == ("unconfirmed" if stale else "confirmed"), (
                    listed.text
                )
                assert confirmation["stale_review"] is stale, listed.text
                confirmations.append(confirmation)
            assert confirmations[0] == confirmations[1]
