"""Present stored JSON null has a canonical hash; unavailable previews do not."""

import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from server.core.errors import PreconditionFailedError
from server.core.hashing import served_content_sha256, sha256_value
from server.memory import store as memory_repo
from server.memory.api.models_bulk import MemoryBulkGetInput
from server.memory.api.models_crud import MemoryGetByIdInput, MemoryGetInput, MemoryVerifyInput
from server.memory.app import handlers, query, verify
from server.memory.store.rows import _hydrate, build_memory_version_row
from tests.unit.test_memory_list_stored_preview import _listed
from tests.unit.test_read_verify_hash_contract import IDENTITY, MID

pytest_plugins = ["tests.unit.test_read_verify_hash_contract"]

NULL_SHA = sha256_value(None)


@pytest.mark.parametrize("raw", [None, ""])
async def test_absent_content_does_not_acquire_a_null_hash(reads, monkeypatch, raw):
    reads.row = _hydrate({**_stored_row(reads).model_dump(), "value": raw, "value_text": raw})
    assert reads.row.value is None and reads.row.value_text == ""
    for source in ("get", "get_by_id", "bulk"):
        output = await _read(source)
        assert output.value is None
        assert output.canonical_content_sha256 == ""
        assert output.verification == "stale"
    (recency,) = await _listed(monkeypatch, [reads.row])
    score = query._score_entry({**reads.row.model_dump(), "value": raw})
    assert recency.verification == score.verification == "stale"
    for revoke in (False, True):
        with pytest.raises(PreconditionFailedError):
            await verify.handle_memory_verify(
                MemoryVerifyInput(
                    org="o",
                    memory_id=MID,
                    actor="human:reader",
                    revoke=revoke,
                    if_match_sha256=NULL_SHA,
                )
            )
    reads.inserts.assert_not_awaited()


async def test_decoded_native_content_is_available_without_raw_text(reads, monkeypatch):
    value = {"native": True}
    reads.row = _hydrate(
        {
            **_stored_row(reads, value).model_dump(),
            "value": json.dumps(value),
            "value_text": "",
            "value_json": json.dumps(value),
        }
    )
    assert reads.row.value_text == "" and reads.row.value == value
    for source in ("get", "get_by_id", "bulk"):
        output = await _read(source)
        assert output.value == value
        assert output.canonical_content_sha256 == sha256_value(value)
        assert output.verification == "human"
    (recency,) = await _listed(monkeypatch, [reads.row])
    assert recency.value == value and recency.verification == "human"
    attested = await verify.handle_memory_verify(
        MemoryVerifyInput(
            org="o",
            memory_id=MID,
            actor="human:reader",
            if_match_sha256=sha256_value(value),
        )
    )
    assert not attested.changed and attested.verification == "human"
    reads.inserts.assert_not_awaited()


@pytest.mark.parametrize("revoke", [False, True])
@pytest.mark.parametrize("guarded", [False, True])
async def test_unavailable_content_refuses_verification_without_writing(reads, revoke, guarded):
    reads.row = _hydrate({**_stored_row(reads).model_dump(), "value": "", "value_text": ""})
    with pytest.raises(PreconditionFailedError):
        await verify.handle_memory_verify(
            MemoryVerifyInput(
                org="o",
                memory_id=MID,
                actor="human:reader",
                revoke=revoke,
                if_match_sha256=NULL_SHA if guarded else "",
            )
        )
    reads.inserts.assert_not_awaited()


def _stored_row(reads, value=None, actor="human:reader", **fields):
    encoded = json.dumps(value)
    return _hydrate(
        {
            **reads.row.model_dump(),
            "value": encoded,
            "value_text": encoded,
            "value_json": "{}",
            "content_sha256": sha256_value(value),
            "verified_by": actor,
            "verified_sha256": sha256_value(value),
            **fields,
        }
    )


async def _read(source):
    if source == "get":
        return await handlers.handle_memory_get(MemoryGetInput(**IDENTITY, memory_key="k"))
    if source == "get_by_id":
        return await handlers.handle_memory_get_by_id(MemoryGetByIdInput(org="o", memory_id=MID))
    result = await query.handle_memory_bulk_get(MemoryBulkGetInput(**IDENTITY, memory_keys=["k"]))
    return result.results["k"]


@pytest.mark.parametrize("source", ["get", "get_by_id", "bulk"])
@pytest.mark.parametrize("actor", ["human:reader", "process:validator"])
@pytest.mark.parametrize("matching", [True, False])
async def test_stored_null_reads_bind_the_canonical_hash(reads, source, actor, matching):
    reads.row = _stored_row(
        reads, actor=actor, verified_sha256=NULL_SHA if matching else sha256_value("null")
    )
    assert reads.row.value is None and reads.row.value_text == "null"
    assert build_memory_version_row(reads.row)["value"] == "null"
    output = await _read(source)
    assert output.found and output.value is None
    assert output.canonical_content_sha256 == NULL_SHA
    assert output.content_sha256 == served_content_sha256(None) == ""
    assert output.verification == (actor.split(":")[0] if matching else "stale")


@pytest.mark.parametrize("actor", ["human:reader", "process:validator"])
@pytest.mark.parametrize("matching", [True, False])
@pytest.mark.parametrize("boundary", ["complete", "missing", "high", "cut"])
async def test_null_list_availability_guards(reads, monkeypatch, actor, matching, boundary):
    from unittest.mock import AsyncMock

    from server.memory import store as memory_repo

    # A synthetic cut null has no complete row behind its preview.
    monkeypatch.setattr(memory_repo, "full_values_by_versions", AsyncMock(return_value={}))
    row = _stored_row(
        reads,
        actor=actor,
        verified_sha256=NULL_SHA if matching else sha256_value("null"),
        sensitivity="high" if boundary == "high" else "",
        value_truncated=boundary == "cut",
    )
    raw = None if boundary == "missing" else "null"
    if boundary == "missing":
        row = _hydrate({**row.model_dump(), "value": None, "value_text": None})
        assert row.value_text == "" and not row.value_truncated
    (recency,) = await _listed(monkeypatch, [row])
    score = query._score_entry({**row.model_dump(), "value": raw})
    expected = actor.split(":")[0] if boundary == "complete" and matching else "stale"
    for output in (recency, score):
        assert output.value is None
        assert output.verification == expected
        assert output.value_truncated == (boundary in ("high", "cut"))
        if boundary == "high":
            assert output.content_sha256 == "" and output.entities == []


@pytest.mark.parametrize("value", ["", False, 0, [], {}, {"a": None}, "null"])
async def test_complete_neighbour_values_keep_their_hash(reads, monkeypatch, value):
    reads.row = _stored_row(reads, value)
    (recency,) = await _listed(monkeypatch, [reads.row])
    score = query._score_entry({**reads.row.model_dump(), "value": json.dumps(value)})
    assert recency.verification == score.verification == "human"
    for source in ("get", "get_by_id", "bulk"):
        output = await _read(source)
        assert output.value == value
        assert output.canonical_content_sha256 == sha256_value(value)
        assert output.verification == "human"


@pytest.mark.parametrize("actor", ["human:reader", "process:validator"])
@pytest.mark.parametrize("guarded", [True, False])
async def test_null_verify_persists_hash_and_bytes_then_noops_and_revokes(reads, actor, guarded):
    reads.row = _stored_row(reads, actor="", verified_sha256="")
    output = await verify.handle_memory_verify(
        MemoryVerifyInput(
            org="o",
            memory_id=MID,
            actor=actor,
            if_match_sha256=NULL_SHA if guarded else "",
        )
    )
    assert output.changed and output.verification == actor.split(":")[0]
    assert output.content_sha256 == NULL_SHA
    written = reads.inserts.call_args.args[0][0]
    assert written["value"] == "null"
    assert written["content_sha256"] == written["verified_sha256"] == NULL_SHA
    assert reads.inserts.call_args.kwargs["exact"] is True
    reads.row = _hydrate({**written, "value_json": "{}"})
    for source in ("get", "get_by_id", "bulk"):
        assert (await _read(source)).verification == actor.split(":")[0]
    reads.inserts.reset_mock()
    repeat = await verify.handle_memory_verify(
        MemoryVerifyInput(org="o", memory_id=MID, actor=actor, if_match_sha256=NULL_SHA)
    )
    assert not repeat.changed and repeat.version == output.version
    reads.inserts.assert_not_awaited()
    revoked = await verify.handle_memory_verify(
        MemoryVerifyInput(org="o", memory_id=MID, revoke=True, if_match_sha256=NULL_SHA)
    )
    assert revoked.changed and revoked.verification == "none"
    written = reads.inserts.call_args.args[0][0]
    assert written["value"] == "null" and written["content_sha256"] == NULL_SHA
    assert written["verified_by"] == written["verified_sha256"] == ""
    reads.row = _hydrate({**written, "value_json": "{}"})
    reads.inserts.reset_mock()
    repeat = await verify.handle_memory_verify(
        MemoryVerifyInput(org="o", memory_id=MID, revoke=True, if_match_sha256=NULL_SHA)
    )
    assert not repeat.changed and repeat.verification == "none"
    reads.inserts.assert_not_awaited()


@pytest.mark.parametrize("revoke", [True, False])
async def test_null_replacement_refuses_old_hash_before_insert(reads, revoke):
    reads.row = _stored_row(reads, "null")
    with pytest.raises(PreconditionFailedError) as refused:
        await verify.handle_memory_verify(
            MemoryVerifyInput(
                org="o",
                memory_id=MID,
                actor="human:reader",
                revoke=revoke,
                if_match_sha256=NULL_SHA,
            )
        )
    assert refused.value.status_code == 409
    assert refused.value.extra["current_sha256"] == sha256_value("null")
    reads.inserts.assert_not_awaited()


async def test_empty_null_attestation_requires_explicit_reverification(reads):
    reads.row = _stored_row(reads, verified_sha256="")
    assert (await _read("get")).verification == "stale"
    output = await verify.handle_memory_verify(
        MemoryVerifyInput(org="o", memory_id=MID, actor="human:reader", if_match_sha256=NULL_SHA)
    )
    assert output.changed and output.verification == "human"
    assert reads.inserts.call_args.args[0][0]["verified_sha256"] == NULL_SHA


async def test_null_missing_unchanged_and_omitted_outputs_keep_empty_hashes(reads):
    reads.row = _stored_row(reads)
    poll = await handlers.handle_memory_get(
        MemoryGetInput(**IDENTITY, memory_key="k", if_version=reads.row.version)
    )
    assert poll.unchanged and poll.canonical_content_sha256 == poll.content_sha256 == ""
    reads.row = reads.row.model_copy(update={"sensitivity": "high"})
    omitted = await handlers.handle_memory_get_by_id(
        MemoryGetByIdInput(org="o", memory_id=MID, omit_high_value=True)
    )
    assert omitted.value is None
    assert omitted.canonical_content_sha256 == omitted.content_sha256 == ""
    reads.audit.assert_not_awaited()
    for source in ("get", "get_by_id", "bulk"):
        output = await _read(source)
        assert output.verification == "human" and output.canonical_content_sha256 == NULL_SHA
    assert reads.audit.await_count == 2
    query._audit.emit_many.assert_awaited_once()
    reads.row = None
    for source in ("get", "get_by_id"):
        output = await _read(source)
        assert not output.found
        assert output.canonical_content_sha256 == output.content_sha256 == ""
    missing_bulk = await query.handle_memory_bulk_get(
        MemoryBulkGetInput(**IDENTITY, memory_keys=["k"])
    )
    assert missing_bulk.results == {}


@pytest.mark.parametrize("op", ["memory.get", "memory.get_by_id", "memory.bulk_get"])
async def test_http_and_mcp_shaping_preserve_null_and_canonical_hash(reads, monkeypatch, op):
    from server.settings import settings
    from server.transport import http
    from server.transport.lean_results import mcp_op_result

    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(http, "emit_agent_event", Mock())
    reads.row = _stored_row(reads)
    args = {
        "memory.get": {**IDENTITY, "memory_key": "k"},
        "memory.get_by_id": {"org": "o", "memory_id": MID},
        "memory.bulk_get": {**IDENTITY, "memory_keys": ["k"]},
    }[op]
    app = FastAPI()
    http.attach(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/v1/{op}", json=args)
        assert response.status_code == 200, response.text
        data = response.json()
        mcp = mcp_op_result(op, data, {}, None)
        for shaped in (data, mcp):
            detail = shaped["results"]["k"] if op == "memory.bulk_get" else shaped
            assert "value" in detail and detail["value"] is None
            assert detail["canonical_content_sha256"] == NULL_SHA
            assert detail["verification"] == "human"
        attested = await client.post(
            "/v1/memory.verify",
            json={
                "org": "o",
                "memory_id": MID,
                "actor": "human:reader",
                "if_match_sha256": NULL_SHA,
            },
        )
        assert attested.status_code == 200, attested.text
        assert attested.json()["verification"] == "human"
        assert not attested.json()["changed"]


@pytest.mark.parametrize("raw_preview", ["null", None])
async def test_raw_sql_preview_distinguishes_present_null_from_missing(
    reads, monkeypatch, raw_preview
):
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app.served_superseded import served_flags
    from server.memory.store.reads import _locate_then_preview
    from server.memory.store.rows import Identity

    base = _stored_row(reads).model_dump(exclude={"value", "value_text"})

    class RecencyCH:
        def __init__(self):
            self.calls = 0

        async def query_all(self, sql, params=None):
            self.calls += 1
            if self.calls == 1:
                assert "value_len > 2048 AS value_truncated" in sql
                assert "value_preview" not in sql
                return [base]
            assert "SELECT memory_id, version, value_preview" in sql
            assert params["pairs"] == [(MID, base["version"])]
            return (
                [{"memory_id": MID, "version": base["version"], "value_preview": raw_preview}]
                if raw_preview is not None
                else []
            )

    rows = await _locate_then_preview(
        RecencyCH(),
        Identity(**IDENTITY),
        where=["org = {org:String}"],
        order_clause="ORDER BY created_at DESC",
        params={"org": "o", "ns": "ns", "limit": 10, "offset": 0},
    )
    (row,) = rows
    assert row.value is None and not row.value_truncated
    assert row.value_text == ("null" if raw_preview is not None else "")
    (recency,) = await _listed(monkeypatch, rows)

    class ScoreCH:
        async def query_all(self, sql, params=None):
            assert "value_preview AS value" in sql
            return [{**base, "value": raw_preview}]

        async def query_one(self, sql, params=None):
            return {"n": 1}

    monkeypatch.setattr(query, "get_client", lambda: ScoreCH())
    monkeypatch.setattr(memory_repo, "served_rows", AsyncMock(side_effect=lambda rows: rows))
    inp = MemoryListInput(**IDENTITY, sort_by="score", limit=10)
    score_out = await query._list_by_score(inp, None, served_flags(inp))
    (score,) = score_out.entries
    expected = "human" if raw_preview is not None else "stale"
    assert recency.verification == score.verification == expected
    assert recency.value is score.value is None
