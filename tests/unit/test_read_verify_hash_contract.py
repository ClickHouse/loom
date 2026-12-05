"""Full read hashes bind verification without changing projected write tokens."""

import json
from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from loom.memory import MemoryClient

from server.core.errors import PreconditionFailedError
from server.core.hashing import served_content_sha256
from server.memory.api.models_crud import MemoryGetByIdInput, MemoryGetInput, MemoryVerifyInput
from server.memory.app import handlers, query, verify
from server.memory.store import MemoryRow

IDENTITY = dict(org="o", namespace="ns", agent="a", user_id="-", session_id="-")
MID = "11111111-1111-1111-1111-111111111111"


@pytest.fixture
def reads():
    row = MemoryRow(
        **IDENTITY,
        memory_id=MID,
        memory_key="k",
        value={"keep": 1, "omitted": None},
        value_json='{"keep":1}',
        version=9007199254740993,
        created_at=datetime(2026, 9, 11),
        memory_type="semantic",
        confidence=1,
        pinned=False,
        expires_at=None,
    )
    state = SimpleNamespace(row=row, inserts=AsyncMock(), audit=AsyncMock())

    async def lookup(*args, **kwargs):
        return state.row

    async def many(*args, **kwargs):
        return [state.row] if state.row else []

    async def overlay(rows):
        return rows

    async def post(path, payload):
        if path == "/v1/memory.get":
            return (await handlers.handle_memory_get(MemoryGetInput(**payload))).model_dump()
        if path == "/v1/memory.get_by_id":
            return (
                await handlers.handle_memory_get_by_id(MemoryGetByIdInput(**payload))
            ).model_dump()
        if path == "/v1/memory.verify":
            return (await verify.handle_memory_verify(MemoryVerifyInput(**payload))).model_dump()
        raise AssertionError(path)

    state.sdk = MemoryClient(
        SimpleNamespace(
            org="o",
            transport=SimpleNamespace(post=post),
            identity=lambda **kwargs: IDENTITY,
        )
    )
    with ExitStack() as stack:
        for name, replacement in {
            "server.memory.app.handlers._point_lookup": lookup,
            "server.memory.app.query._canonical_keys_for_rows": AsyncMock(return_value={}),
            "server.memory.app.query._record_read_exposure": Mock(),
            "server.memory.app.code_link_reads.links_of": AsyncMock(return_value=[]),
            "server.memory.app.served_superseded.shown_successors": AsyncMock(return_value={}),
            "server.memory.app.query.shown_successors": AsyncMock(return_value={}),
            "server.memory.app.read_receipts.note_row": Mock(),
            "server.memory.app.id_namespace.namespace_for_id": AsyncMock(return_value="ns"),
            "server.memory.store.get_by_id": lookup,
            "server.memory.store.get_by_key": lookup,
            "server.memory.store.get_many_by_keys": many,
            "server.memory.store.overlay_usage_totals_many": overlay,
            "server.memory.app.verify.row_in_scope": AsyncMock(return_value=True),
            "server.memory.app.verify.get_client": Mock(return_value=object()),
            "server.memory.store.insert_versions_over_heads": state.inserts,
            "server.memory.app.verify._schedule_mirror": Mock(),
            "server.memory.app.search.pg_validation.admit": AsyncMock(return_value=False),
            "server.observability.audit.emit": state.audit,
            "server.observability.audit.emit_many": AsyncMock(),
        }.items():
            stack.enter_context(patch(name, replacement))
        yield state


async def read_snapshot(reads, source):
    if source == "get":
        return await reads.sdk.get("k")
    return await reads.sdk.get_by_id(MID)


@pytest.mark.parametrize("source", ["get", "get_by_id", "bulk"])
@pytest.mark.parametrize("attestation", ["full", "projected"])
@pytest.mark.parametrize("actor", ["human:reader", "process:validator"])
async def test_read_attestation_binds_full_value_not_stored_projection(
    reads, source, attestation, actor
):
    from server.memory.api.models_bulk import MemoryBulkGetInput

    full = served_content_sha256(reads.row.value)
    projected = served_content_sha256({"keep": 1})
    reads.row = reads.row.model_copy(
        update={
            "content_sha256": projected,
            "verified_by": actor,
            "verified_sha256": full if attestation == "full" else projected,
        }
    )
    if source == "bulk":
        result = await query.handle_memory_bulk_get(
            MemoryBulkGetInput(**IDENTITY, memory_keys=["k"])
        )
        detail = result.model_dump()["results"]["k"]
    else:
        detail = await read_snapshot(reads, source)
    assert detail["value"] == reads.row.value
    assert detail["verification"] == (actor.split(":")[0] if attestation == "full" else "stale")


@pytest.mark.parametrize("source", ["get", "get_by_id"])
@pytest.mark.parametrize("omitted", [None, {}])
@pytest.mark.parametrize("stored", ["0", "projected"])
@pytest.mark.parametrize(
    "revoke,no_op", [(False, False), (True, False), (False, True), (True, True)]
)
async def test_read_full_hash_verifies_unchanged_content(
    reads, source, omitted, stored, revoke, no_op
):
    value = {"keep": 1, "omitted": omitted}
    full = served_content_sha256(value)
    projected = served_content_sha256({"keep": 1})
    attested = revoke != no_op
    reads.row = reads.row.model_copy(
        update={
            "value": value,
            "content_sha256": "0" if stored == "0" else projected,
            "verified_by": "human:reader" if attested else "",
            "verified_sha256": full if attested else "",
        }
    )
    detail = await read_snapshot(reads, source)
    assert detail["value"] == value
    assert detail["content_sha256"] == projected != full
    assert detail.get("canonical_content_sha256") == full
    result = await reads.sdk.verify(
        memory_id=detail["memory_id"],
        actor="human:reader",
        revoke=revoke,
        if_match_sha256=detail["canonical_content_sha256"],
    )
    assert result["found"]
    assert result["changed"] is not no_op
    assert result["content_sha256"] == full
    assert result["verification"] == ("none" if revoke else "human")
    if no_op:
        reads.inserts.assert_not_awaited()
    else:
        reads.inserts.assert_awaited_once()
        written = reads.inserts.call_args.args[0][0]
        assert json.loads(written["value"]) == value
        assert written["content_sha256"] == full
        assert written["verified_sha256"] == ("" if revoke else full)
        assert reads.inserts.call_args.kwargs["exact"] is True


@pytest.mark.parametrize("source", ["get", "get_by_id"])
@pytest.mark.parametrize("revoke", [False, True])
@pytest.mark.parametrize("omitted", [None, {}])
async def test_omitted_member_replacement_refuses_old_full_hash(reads, source, revoke, omitted):
    reads.row = reads.row.model_copy(update={"value": {"keep": 1, "omitted": omitted}})
    detail = await read_snapshot(reads, source)
    assert detail.get("canonical_content_sha256") == served_content_sha256(detail["value"])
    reads.row = reads.row.model_copy(
        update={"value": {"keep": 1, "omitted": {} if omitted is None else None}}
    )
    reread = await read_snapshot(reads, source)
    assert reread["content_sha256"] == detail["content_sha256"]
    assert reread["canonical_content_sha256"] != detail["canonical_content_sha256"]
    with pytest.raises(PreconditionFailedError) as refused:
        await reads.sdk.verify(
            memory_id=MID,
            actor="human:reader",
            revoke=revoke,
            if_match_sha256=detail["canonical_content_sha256"],
        )
    assert refused.value.status_code == 409
    assert refused.value.extra["current_sha256"] == reread["canonical_content_sha256"]
    reads.inserts.assert_not_awaited()


@pytest.mark.parametrize("omitted", [None, {}])
async def test_bulk_and_point_hashes_agree_and_projection_is_respected(reads, omitted):
    from server.memory.api.models_bulk import MemoryBulkGetInput

    reads.row = reads.row.model_copy(update={"value": {"keep": 1, "omitted": omitted}})
    point = await reads.sdk.get("k")
    bulk = await query.handle_memory_bulk_get(MemoryBulkGetInput(**IDENTITY, memory_keys=["k"]))
    detail = bulk.model_dump()["results"]["k"]
    assert detail["value"] == point["value"]
    assert detail.get("canonical_content_sha256") == served_content_sha256(point["value"])
    assert detail["content_sha256"] == point["content_sha256"]
    assert detail["canonical_content_sha256"] == point["canonical_content_sha256"]
    projected = await handlers.handle_memory_get(
        MemoryGetInput(**IDENTITY, memory_key="k", fields=["value"])
    )
    assert projected.model_dump() == {"found": True, "unchanged": False, "value": point["value"]}
    hash_only = await handlers.handle_memory_get(
        MemoryGetInput(**IDENTITY, memory_key="k", fields=["canonical_content_sha256"])
    )
    assert hash_only.model_dump() == {
        "found": True,
        "unchanged": False,
        "canonical_content_sha256": point["canonical_content_sha256"],
    }


async def test_high_omission_unchanged_poll_and_missing_withhold_full_hash(reads):
    reads.row = reads.row.model_copy(update={"sensitivity": "high"})
    omitted = await handlers.handle_memory_get_by_id(
        MemoryGetByIdInput(org="o", memory_id=MID, omit_high_value=True)
    )
    assert omitted.value is None
    assert omitted.content_sha256 == ""
    assert getattr(omitted, "canonical_content_sha256", None) == ""
    reads.audit.assert_not_awaited()
    shown = await reads.sdk.get_by_id(MID)
    assert shown["canonical_content_sha256"] == served_content_sha256(reads.row.value)
    reads.audit.assert_awaited_once()
    reads.audit.reset_mock()
    poll = await handlers.handle_memory_get(
        MemoryGetInput(**IDENTITY, memory_key="k", if_version=reads.row.version)
    )
    assert poll.unchanged
    assert poll.value is None
    assert poll.canonical_content_sha256 == poll.content_sha256 == ""
    reads.audit.assert_not_awaited()
    reads.row = None
    assert await reads.sdk.get("k") is None
    missing_outputs = [
        await handlers.handle_memory_get(MemoryGetInput(**IDENTITY, memory_key="k")),
        await handlers.handle_memory_get_by_id(MemoryGetByIdInput(org="o", memory_id=MID)),
    ]
    for output in missing_outputs:
        missing = output.model_dump()
        assert not missing["found"]
        assert missing["canonical_content_sha256"] == missing["content_sha256"] == ""


@pytest.mark.parametrize("source", ["get", "get_by_id"])
@pytest.mark.parametrize("omitted", [None, {}])
async def test_http_sdk_read_to_verify_and_omitted_replacement(reads, monkeypatch, source, omitted):
    import httpx
    from fastapi import FastAPI

    from server.settings import settings
    from server.transport import http

    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(http, "emit_agent_event", Mock())
    app = FastAPI()
    http.attach(app)
    reads.row = reads.row.model_copy(update={"value": {"keep": 1, "omitted": omitted}})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:

        async def post(path, payload):
            response = await client.post(path, json=payload)
            assert response.status_code == 200, response.text
            return response.json()

        sdk = MemoryClient(
            SimpleNamespace(
                org="o", transport=SimpleNamespace(post=post), identity=lambda **kwargs: IDENTITY
            )
        )
        detail = await (sdk.get("k") if source == "get" else sdk.get_by_id(MID))
        full = served_content_sha256(detail["value"])
        assert detail["canonical_content_sha256"] == full != detail["content_sha256"]
        result = await sdk.verify(memory_id=MID, actor="human:reader", if_match_sha256=full)
        assert result["found"] and result["changed"]
        assert reads.inserts.call_args.args[0][0]["verified_sha256"] == full
        assert reads.inserts.call_args.kwargs["exact"] is True
        reads.inserts.reset_mock()
        reads.row = reads.row.model_copy(
            update={"value": {"keep": 1, "omitted": {} if omitted is None else None}}
        )
        refusal = await client.post(
            "/v1/memory.verify",
            json={"org": "o", "memory_id": MID, "actor": "human:reader", "if_match_sha256": full},
        )
        assert refusal.status_code == 409, refusal.text
        assert refusal.json()["detail"]["code"] == "PRECONDITION_FAILED"
        reads.inserts.assert_not_awaited()
