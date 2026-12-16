"""Write, history and review tokens stay usable through subsequent HTTP calls."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from server.core.datetimes import naive_utc_now
from server.core.hashing import sha256_value
from server.memory.store import MemoryRow, build_memory_version_row
from server.memory.store.rows import next_version
from tests.integration._resources import unique_org


@pytest.fixture
def api(control_plane_url, mint_test_token):
    org, namespace = unique_org("content-tokens"), "team"
    scope = {"org": org, "namespace": namespace, "agent": "writer"}
    tokens = {
        person: mint_test_token(
            org=org,
            namespaces=[namespace],
            roles=["writer", "admin"],
            is_service_account=not person,
        )
        for person in (False, True)
    }
    with httpx.Client(base_url=control_plane_url, timeout=60) as client:

        def call(op: str, *, person: bool = False, **fields: Any) -> dict[str, Any]:
            response = client.post(
                "/v1/" + op,
                json={**scope, **fields},
                headers={"Authorization": "Bearer " + tokens[person]},
            )
            assert response.status_code == 200, response.text
            return response.json()

        yield scope, call


@pytest.mark.parametrize("person", [False, True])
def test_repeat_set_keeps_the_current_verification(api, person, ch_client):
    scope, call = api
    value = {"keep": 1, "omitted": None}
    call("memory.set", memory_key="k", value=value, memory_type="definition", classify=False)
    first = call("memory.get", memory_key="k")
    call("memory.verify", person=person, memory_key="k", if_match_sha256=first["content_sha256"])
    before = call("memory.get", memory_key="k")
    call("memory.set", memory_key="k", value=value, memory_type="definition", classify=False)
    after = call("memory.get", memory_key="k")
    assert after["value"] == before["value"]
    assert after["content_sha256"] == before["content_sha256"]
    assert after["verification"] == before["verification"] == ("human" if person else "process")
    (stored,) = ch_client.query(
        "SELECT content_sha256=verified_sha256, content_sha256={token:FixedString(64)} "
        "FROM loom.memory FINAL "
        "WHERE org={org:String} AND namespace={ns:String} AND memory_key='k'",
        parameters={
            "org": scope["org"],
            "ns": scope["namespace"],
            "token": before["content_sha256"],
        },
    ).result_rows
    assert stored == (1, 1)
    by_id = call("memory.get_by_id", memory_id=after["memory_id"])
    bulk = call("memory.bulk_get", memory_keys=["k"])["results"]["k"]
    (listed,) = call("memory.list")["entries"]
    (scored,) = call("memory.list", sort_by="score")["entries"]
    assert scored["verification"] == after["verification"]
    for answer in (by_id, bulk, listed):
        assert answer["content_sha256"] == after["content_sha256"]
        assert answer["verification"] == after["verification"]


@pytest.mark.parametrize("memory_type", ["definition", "semantic"])
def test_verified_restatement_adds_an_edge_at_the_written_digest(api, ch_client, memory_type):
    scope, call = api
    value = {"keep": 1, "omitted": None}
    fields = dict(memory_key="k", value=value, memory_type=memory_type, classify=False)
    call("memory.set", **fields, entities=["alice"])
    before = call("memory.get", memory_key="k")
    call("memory.verify", memory_key="k", if_match_sha256=before["content_sha256"])
    call("memory.set", **fields, entities=["alice", "bob"])
    after = call("memory.get", memory_key="k")
    assert after["verification"] == "process"
    assert after["content_sha256"] == before["content_sha256"]
    params = {"org": scope["org"], "ns": scope["namespace"], "id": after["memory_id"]}
    params["sha"] = after["content_sha256"]
    links = ch_client.query(
        "SELECT entity_a, entity_b, content_sha256={sha:FixedString(64)} "
        "FROM loom.entity_edge_rows FINAL "
        "WHERE org={org:String} AND namespace={ns:String} AND memory_id={id:UUID}",
        parameters=params,
    ).result_rows
    assert links == [("alice", "bob", 1)]
    edges = ch_client.query(
        "SELECT entity_a, entity_b, invalid_at FROM loom.entity_edges "
        "WHERE org={org:String} AND namespace={ns:String}",
        parameters=params,
    ).result_rows
    assert edges == [("alice", "bob", None)]


def test_promotion_keeps_verified_content_in_the_shared_embedding(api, ch_client):
    scope, call = api
    value = {"fact": "Use the configured region", "omitted": None}
    call("memory.set", memory_key="k", value=value, memory_type="semantic", classify=False)
    before = call("memory.get", memory_key="k")
    call("memory.verify", memory_key="k", if_match_sha256=before["content_sha256"])
    call("memory.promote", person=True, memory_key="k", target_key="shared-k")
    (stored,) = ch_client.query(
        "SELECT verified, content_sha256 FROM loom.memory_embeddings FINAL "
        "WHERE org={org:String} AND namespace={ns:String} AND memory_key='shared-k' "
        "AND scope='shared'",
        parameters={"org": scope["org"], "ns": scope["namespace"]},
    ).result_rows
    assert stored == (1, sha256_value(value))


def _import(scope, ch_client, key, value, native, memory_type="definition") -> str:
    raw = json.dumps(value)
    row = MemoryRow(
        **scope,
        memory_id=str(uuid.uuid4()),
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_type=memory_type,
        value=value,
        value_text=raw,
        value_json=json.dumps(native),
        confidence=0.9,
        version=next_version(),
        pinned=False,
        created_at=naive_utc_now(),
        updated_at=naive_utc_now(),
        last_reinforced_at=naive_utc_now(),
        expires_at=None,
        content_sha256=sha256_value(value),
    )
    stored = build_memory_version_row(row)
    stored.update(value=raw, value_json=json.dumps(native))
    ch_client.insert("loom.memory", [list(stored.values())], column_names=list(stored))
    return row.memory_id


@pytest.mark.parametrize(
    ("value", "native"), [({"keep": 1, "omitted": None}, {}), ("imported", {"keep": 1})]
)
def test_imported_history_token_is_accepted_by_verify(api, ch_client, value, native):
    from server.settings import settings

    if settings.storage_authority != "clickhouse":
        pytest.skip("imports into ClickHouse are not authoritative under Postgres")
    scope, call = api
    _import(scope, ch_client, "k", value, native)
    current = call("memory.get", memory_key="k")
    (version,) = call("memory.history", memory_key="k")["rows"]
    assert version["content_sha256"] == current["content_sha256"]
    call("memory.verify", memory_key="k", if_match_sha256=version["content_sha256"])


@pytest.mark.parametrize("writer", ["set", "update", "bulk"])
@pytest.mark.parametrize("bits", [[True, "1"], [None, []], [True, 2]])
def test_mixed_array_write_token_can_verify_the_committed_row(api, writer, bits):
    _scope, call = api
    value = {"v": bits}
    if writer == "set":
        written = call(
            "memory.set", memory_key="k", value=value, memory_type="definition", classify=False
        )
    elif writer == "update":
        call("memory.set", memory_key="k", value="before", memory_type="definition", classify=False)
        old = call("memory.get", memory_key="k")
        written = call(
            "memory.update_by_id",
            memory_id=old["memory_id"],
            value=value,
            if_match_sha256=old["content_sha256"],
        )
    else:
        out = call(
            "memory.bulk_set",
            entries=[{"memory_key": "k", "memory_type": "definition", "value": value}],
        )
        (written,) = out["written"]
    current = call("memory.get", memory_key="k")
    if writer == "bulk":
        assert written["version"] > 0 and written["memory_id"] == current["memory_id"]
        token = current["content_sha256"]
    else:
        assert written["content_sha256"] == current["content_sha256"]
        token = written["content_sha256"]
    call("memory.verify", memory_key="k", if_match_sha256=token)


def test_long_decision_confirmation_agrees_between_list_orders(api, ch_client):
    from server.settings import settings

    if settings.storage_authority != "clickhouse":
        pytest.skip("imports into ClickHouse are not authoritative under Postgres")
    scope, call = api
    value = {"decision": "Use the existing store" * 120, "omitted": None}
    mid = _import(scope, ch_client, "k", value, value, memory_type="decision")
    current = call("memory.get_by_id", memory_id=mid)
    reviewed = call(
        "decision.review",
        person=True,
        memory_id=mid,
        action="confirm",
        if_match_sha256=current["content_sha256"],
    )
    assert reviewed["confirmation"]["state"] == "confirmed"
    call(
        "memory.update_by_id",
        memory_id=mid,
        value={**value, "omitted": {}},
        if_match_sha256=current["content_sha256"],
    )
    confirmations = []
    for order in ("recency", "score"):
        (entry,) = call("memory.list", memory_type="decision", sort_by=order)["entries"]
        assert entry["value_truncated"] is True
        confirmations.append(entry["confirmation"])
    assert confirmations[0] == confirmations[1]


@pytest.mark.parametrize("writer", ["set", "update", "bulk"])
@pytest.mark.parametrize("bits", [[True, "1"], [None, []]])
def test_required_suite_checks_the_token_the_write_and_read_serve(control_plane_url, writer, bits):
    from tests.integration.test_proposal_checks_requirement import KEY, _Queue

    with httpx.Client(base_url=control_plane_url, timeout=60) as http:
        queue = _Queue(http)
        at = {"agent": "writer", "memory_key": KEY}
        if writer == "update":
            old = queue.call(
                "memory.set", {**at, "value": "before", "memory_type": "definition"}, "writer"
            )
            mid = old["memory_id"]
        queue.publish(required=True)
        value = {"v": bits}
        if writer == "bulk":
            op, body = (
                "memory.bulk_set",
                {
                    "agent": "writer",
                    "entries": [{"memory_key": KEY, "memory_type": "definition", "value": value}],
                },
            )
        elif writer == "update":
            op, body = "memory.update_by_id", {"memory_id": mid, "value": value}
        else:
            op, body = (
                "memory.set",
                {**at, "value": value, "memory_type": "definition", "classify": False},
            )
        refused = queue.post(op, body, "writer")
        if writer == "bulk":
            assert refused.status_code == 200, refused.text
            (held,) = refused.json()["skipped_checks_required"]
            assert refused.json()["written"][0]["version"] == 0
        else:
            assert refused.status_code == 409, refused.text
            (held,) = refused.json()["detail"]["held"]
        token = held["content_sha256"]
        queue.record(token)
        written = queue.call(op, body, "writer")
        if writer == "bulk":
            assert written["skipped_checks_required"] == []
            (written,) = written["written"]
        current = queue.call("memory.get", at, "reviewer")
        assert current["value"] == value
        assert current["content_sha256"] == token
        if writer != "bulk":
            assert written["content_sha256"] == token
        else:
            assert written["version"] > 0
        queue.call("memory.verify", {**at, "if_match_sha256": token}, "writer")
