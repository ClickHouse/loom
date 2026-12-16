"""Read tokens, carried attestations and suite admission bind the served revision."""

from __future__ import annotations

import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from server.core.errors import PreconditionFailedError
from server.core.hashing import sha256_value
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import after_write, edge_links, graph_holders, graph_write_marks, set_commit
from server.memory.app.curation import _served_sha256
from server.memory.app.get_output import row_output
from server.memory.app.promote import _shared_vector_row
from server.memory.app.set_commit import _head_attested, _SetWrite
from server.memory.app.update import _refuse_stood_behind
from server.memory.app.write import _set_build_memory_row
from server.memory.domain import suite_gate
from server.memory.domain.trust import row_verification
from server.memory.store import content_tokens, reads
from server.memory.store.history import HistoryVersion
from server.memory.store.rows import _hydrate
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_memory_verify import _NOW, _row


@pytest.mark.parametrize("mode", ["projection", "complete"])
@pytest.mark.parametrize("path", ["plain", "embedded", "deferred"])
async def test_verified_restatement_projects_the_additional_entity_pair(monkeypatch, mode, path):
    from server.memory.app import entity_resolution, key_supersession

    monkeypatch.setattr(settings, "memory_content_hash_mode", mode)
    full = {"keep": 1, "omitted": None}
    token = sha256_value({"keep": 1} if mode == "projection" else full)
    old = _row(value=full, content_sha256=token, verified_by="human:reader", verified_sha256=token)
    w = _SetWrite(
        input=MemorySetInput(
            org=old.org,
            namespace=old.namespace,
            agent=old.agent,
            memory_key=old.memory_key,
            memory_type=old.memory_type,
            value=full,
            entities=["alice", "bob"],
            classify=False,
        ),
        version=old.version + 1,
        retyped_from="",
        existing=old,
        expires_at=None,
        serialized_value=json.dumps(full),
        new_sha=sha256_value(full),
        restated=True,
        had_existing_row=True,
        memory_id=old.memory_id,
    )
    _set_build_memory_row(w)
    ch = RecordingCH()

    async def holders(org, namespace, versions, **kwargs):
        assert (org, namespace) == (old.org, old.namespace)
        return {mid for mid, digest in versions if (mid, digest) == (w.memory_id, token)}

    def failed(message, *args):
        raise AssertionError(message % args)

    monkeypatch.setattr(graph_holders, "rows_holding", holders)
    monkeypatch.setattr(entity_resolution, "resolve_entities_for_write", AsyncMock())
    monkeypatch.setattr(edge_links, "end_overtaken_edges", AsyncMock())
    monkeypatch.setattr(
        edge_links,
        "project_memory_set_entities",
        partial(edge_links.project_memory_set_entities, ch=ch),
    )
    monkeypatch.setattr(set_commit.log, "warning", failed)
    monkeypatch.setattr(set_commit.pg, "enabled", lambda: path == "deferred")
    monkeypatch.setattr(set_commit.pg_publish, "own_write_published", AsyncMock())
    monkeypatch.setattr(set_commit, "_relations_and_follow", AsyncMock())
    monkeypatch.setattr(set_commit, "_receipt_for_set", AsyncMock())
    monkeypatch.setattr(key_supersession, "supersede_same_key_rows", AsyncMock())
    monkeypatch.setattr(graph_write_marks, "track", AsyncMock())
    noted = Mock()
    monkeypatch.setattr(graph_write_marks, "note_revision", noted)
    if path == "embedded":
        await set_commit._set_post_insert(
            w, ch=ch, cfg=SimpleNamespace(policy="newest_wins"), verdict="clear", project=True
        )
    else:
        await set_commit._plain_graph_followups(w, ch)
    await after_write.drain(timeout_s=1)
    (link,) = ch.inserted("loom.entity_edge_rows")
    assert (link["memory_id"], link["content_sha256"], link["entity_a"], link["entity_b"]) == (
        w.memory_id,
        token,
        "alice",
        "bob",
    )
    (edge,) = ch.inserted("loom.entity_edges")
    assert (edge["entity_a"], edge["entity_b"], edge["invalid_at"]) == ("alice", "bob", None)
    noted.assert_called_once_with(old, w.memory_row, token)


@pytest.mark.parametrize("mode", ["projection", "complete"])
@pytest.mark.parametrize("restated", [False, True])
def test_restatement_keeps_the_digest_old_readers_and_sql_attest(monkeypatch, mode, restated):
    monkeypatch.setattr(settings, "memory_content_hash_mode", mode)
    full = {"keep": 1, "omitted": None}
    token = sha256_value({"keep": 1} if mode == "projection" else full)
    old = _row(value=full, content_sha256=token, verified_by="human:reader", verified_sha256=token)
    value = full if restated else {"keep": 2, "omitted": None}
    digest = sha256_value(value)
    w = _SetWrite(
        input=MemorySetInput(
            org=old.org,
            namespace=old.namespace,
            agent=old.agent,
            memory_key=old.memory_key,
            memory_type=old.memory_type,
            value=value,
            classify=False,
        ),
        version=old.version + 1,
        retyped_from="",
        existing=old,
        expires_at=None,
        serialized_value=json.dumps(value),
        new_sha=digest,
        restated=restated,
    )
    _set_build_memory_row(w)
    assert w.memory_row["content_sha256"] == (token if restated else digest)
    assert w.new_sha == digest
    assert _head_attested(w) == restated
    assert row_verification(w.memory_row) == ("human" if restated else "stale")
    if restated:
        with pytest.raises(PreconditionFailedError):
            _refuse_stood_behind(_hydrate(w.memory_row))


@pytest.mark.parametrize("mode", ["projection", "complete"])
@pytest.mark.parametrize("actor", ["human:reader", "process:writer"])
def test_restated_row_and_promotion_keep_the_read_attestation(monkeypatch, mode, actor):
    monkeypatch.setattr(settings, "memory_content_hash_mode", mode)
    full, projected = {"keep": 1, "omitted": None}, {"keep": 1}
    token = sha256_value(projected if mode == "projection" else full)
    row = _row(
        value=full,
        value_text=json.dumps(full),
        value_json=json.dumps(projected),
        projected_value=json.dumps(projected),
        content_sha256=sha256_value(full),
        verified_by=actor,
        verified_sha256=token,
        verified_at=_NOW,
    )
    out = row_output(row, sha=token, canonical_key=None, duplicate_of="", superseded_by="")
    assert out.verification == actor.split(":")[0]
    assert out.content_sha256 == token
    promoted = _shared_vector_row(
        row, "shared", "excerpt", SimpleNamespace(model_name="fake", dim=2), [0.1, 0.2], _NOW
    )
    assert promoted["verified"] == 1
    assert promoted["content_sha256"] == sha256_value(full)
    changed = row.model_copy(update={"verified_sha256": sha256_value({"keep": 2})})
    assert (
        row_output(
            changed, sha=token, canonical_key=None, duplicate_of="", superseded_by=""
        ).verification
        == "stale"
    )
    assert (
        _shared_vector_row(
            changed, "shared", "excerpt", SimpleNamespace(model_name="fake", dim=2), [], _NOW
        )["verified"]
        == 0
    )


@pytest.mark.parametrize("mode", ["projection", "complete"])
@pytest.mark.parametrize(
    ("raw", "native", "expected"),
    [
        ('{"keep":1,"omitted":null}', "{}", {"keep": 1, "omitted": None}),
        ('"imported"', '{"keep":1}', {"keep": 1}),
    ],
)
def test_history_null_projection_means_the_actual_served_text(
    monkeypatch, mode, raw, native, expected
):
    monkeypatch.setattr(settings, "memory_content_hash_mode", mode)
    row = HistoryVersion.from_row({"value": raw, "value_json": native, "projected_value": None})
    assert _served_sha256(row) == sha256_value(expected)


@pytest.mark.parametrize(
    ("bits", "rendered"), [([True, "1"], ["true", "1"]), ([None, []], [[], []])]
)
async def test_mixed_array_token_and_suite_use_the_cast_answer(monkeypatch, bits, rendered):
    monkeypatch.setattr(settings, "memory_content_hash_mode", "projection")
    value, projected = {"v": bits}, {"v": rendered}
    text = json.dumps(value)
    ch = RecordingCH().on(
        "arrayJoin", [{"raw": text, "raw_json": text, "served": json.dumps(projected)}]
    )
    tokens = await content_tokens.write_hashes([value, value], ch=ch)
    assert tokens[text] == sha256_value(projected)
    row = {
        "org": "o",
        "namespace": "ns",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "status": "active",
        "sensitivity": "normal",
        "tombstoned_at": None,
        "value": text,
        "value_json": text,
        "content_sha256": sha256_value(value),
    }
    (candidate,) = await content_tokens.approval_rows([row], ch=ch, hashes=tokens)
    pair = ("o", "ns", "k", sha256_value(projected))
    answer = suite_gate.SuiteAnswer(
        frozenset({pair}), {pair: suite_gate.Check("required", 1, "satisfied")}
    )
    assert suite_gate.held([candidate], {}, answer) == ([], False)
    assert "approval_sha256" not in row
    assert len(ch.calls) == 1


async def test_carried_imports_with_the_same_text_keep_distinct_native_tokens(monkeypatch):
    monkeypatch.setattr(settings, "memory_content_hash_mode", "projection")
    raw = "imported"
    native = ['{"keep":1}', '{"keep":2}']
    ch = RecordingCH().on("arrayJoin", [{"raw": raw, "raw_json": n, "served": n} for n in native])
    rows = [{"value": raw, "value_json": n, "status": "active"} for n in native]
    candidates = await content_tokens.approval_rows(rows, ch=ch)
    assert [r["approval_sha256"] for r in candidates] == [sha256_value({"keep": i}) for i in (1, 2)]
    assert len(ch.calls) == 1


async def test_incomplete_cast_answer_cannot_issue_an_approval_token(monkeypatch):
    monkeypatch.setattr(settings, "memory_content_hash_mode", "projection")
    with pytest.raises(RuntimeError, match="did not answer every value"):
        await content_tokens.write_hashes([{"keep": 1}], ch=RecordingCH().on("arrayJoin", []))


@pytest.mark.parametrize("status", ["rejected", "proposed"])
async def test_non_serving_metadata_rows_need_no_value_or_token(status):
    row = {"status": status}
    ch = RecordingCH()
    assert await content_tokens.approval_rows([row], ch=ch) == [row]
    assert ch.calls == []


@pytest.mark.parametrize("returned_version", [7, 8])
async def test_preview_token_requires_the_selected_identity_and_version(
    monkeypatch, returned_version
):
    monkeypatch.setattr(settings, "memory_content_hash_mode", "projection")
    selected = {
        "namespace": "ns",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "version": 7,
    }
    actual = {
        **selected,
        "version": returned_version,
        "value": '{"keep":1,"omitted":null}',
        "value_json": '{"keep":1}',
        "projected_value": '{"keep":1}',
    }
    ch = RecordingCH().on("FROM loom.memory FINAL", [actual])
    result = await reads.selected_hashes("o", [selected], ch=ch)
    key = ("ns", "a", "-", "-", "k", 7)
    assert result[key] == (sha256_value({"keep": 1}) if returned_version == 7 else "")
    assert ch.calls[0].params["org"] == "o" and ch.calls[0].params["ns"] == "ns"
    assert ch.calls[0].params["keys"] == [("a", "-", "-", "k")]
    assert "length(toString(value_json)) <= {max:UInt32}" in ch.calls[0].sql


@pytest.mark.parametrize(
    "over",
    [
        {"version": 8},
        {"tombstoned_at": _NOW},
        {"redacted_at": _NOW},
        {"value": "x" * (1024 * 1024 + 1)},
        {"value": "short", "value_json": "x" * (1024 * 1024 + 1)},
    ],
)
def test_authority_head_cannot_supply_another_or_unreadable_revision(over):
    head = {"version": 7, "value": "ok"}
    assert reads._matches_selected_version({"version": 7}, head)
    assert not reads._matches_selected_version({"version": 7}, {**head, **over})


@pytest.mark.parametrize(
    "over", [{"tombstoned_at": _NOW}, {"status": "proposed"}, {"status": "rejected"}]
)
async def test_a_non_serving_row_needs_no_approval_cast(over):
    row = {
        "value": '{"keep":1,"omitted":null}',
        "value_json": '{"keep":1}',
        "status": "active",
        **over,
    }
    ch = RecordingCH()
    assert await content_tokens.approval_rows([row], ch=ch) == [row]
    assert ch.calls == []
