"""Ordinary list pages read stored previews, not full values.

A 140-character card preview cut from `value` would still read the whole
column (even as a substring), megabytes per page on a namespace of large
values. The stored `value_preview` / `value_len`
MATERIALIZED columns carry the response. Only cut attested entries read full
values to check verification. The `total` / `today` counts under FINAL are remembered per
namespace version."""

from __future__ import annotations

import inspect
import json
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from tests.unit.schema_ddl import ddl


class _CaptureCH:
    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sql.append(" ".join(sql.split()))
        return []


@pytest.mark.asyncio
async def test_a_preview_read_selects_the_stored_columns_and_never_the_value() -> None:
    ch = _CaptureCH()
    ident = memory_repo.Identity(
        org="acme", namespace="team", agent="*", user_id="*", session_id="*"
    )
    await memory_repo.list_by_namespace(
        ident, limit=10, offset=0, preview=True, ch=ch, scope=WHOLE_NAMESPACE
    )
    # The preview page locates first (no preview, no
    # value) and reads the previews by pairs in a second statement; the fake
    # answers no rows, so only the locate statement runs here.
    sql = ch.sql[-1]
    assert "value_len > 2048 AS value_truncated" in sql and "value_preview" not in sql
    select = sql[sql.index("SELECT") : sql.index("FROM loom.memory")]
    tokens = [t.strip() for t in select.replace("SELECT", "").split(",")]
    assert "value" not in tokens, "the value column must not be selected on the preview path"


@pytest.mark.asyncio
async def test_a_whole_value_read_still_selects_the_value() -> None:
    ch = _CaptureCH()
    ident = memory_repo.Identity(
        org="acme", namespace="team", agent="*", user_id="*", session_id="*"
    )
    await memory_repo.list_by_namespace(ident, limit=10, offset=0, ch=ch, scope=WHOLE_NAMESPACE)
    select = ch.sql[-1][ch.sql[-1].index("SELECT") : ch.sql[-1].index("FROM loom.memory")]
    tokens = [t.strip() for t in select.replace("SELECT", "").split(",")]
    assert "value" in tokens and "value_preview AS value" not in ch.sql[-1]


def test_the_score_path_reads_the_stored_preview() -> None:
    from server.memory.app import query as _memory_query

    src = inspect.getsource(_memory_query._list_by_score)
    assert "value_preview AS value" in src and "value_len > 2048 AS value_truncated" in src
    assert "substring(value" not in src


def _list_row(**fields: Any) -> memory_repo.MemoryRow:
    base: dict[str, Any] = {
        "memory_id": "00000000-0000-0000-0000-000000000001",
        "org": "acme",
        "namespace": "team",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": "whole",
        "confidence": 1.0,
        "version": 1,
        "pinned": False,
        "expires_at": None,
        "created_at": "2026-09-19 00:00:00",
        "updated_at": "2026-09-19 00:00:00",
    }
    return memory_repo.MemoryRow(**{**base, **fields})


async def _listed(monkeypatch: pytest.MonkeyPatch, rows: list[Any], **asked: Any) -> list[Any]:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import query as _memory_query

    async def nsv(org: str, ns: str, **kw: Any) -> int:
        return 1

    async def lst(identity: Any, **kw: Any) -> list[Any]:
        return rows

    async def cnt(identity: Any, **kw: Any) -> int:
        return len(rows)

    monkeypatch.setattr(memory_repo, "namespace_version", nsv)
    monkeypatch.setattr(memory_repo, "list_by_namespace", lst)
    monkeypatch.setattr(memory_repo, "count_by_namespace", cnt)
    _memory_query.reset_list_counts_cache()
    out = await _memory_query._handle_memory_list(
        MemoryListInput(
            org="acme",
            namespace="team",
            agent="*",
            limit=10,
            fields=["value", "value_truncated", "content_sha256", "verification"],
            **asked,
        )
    )
    _memory_query.reset_list_counts_cache()
    return out.entries


def test_a_truncated_preview_row_reads_its_stored_hash_not_the_preview() -> None:
    from server.core.hashing import sha256_value_json
    from server.memory.domain.trust import row_content_sha256 as _row_content_sha256

    row = _list_row(value="x" * 2048, value_truncated=True, content_sha256="ab" * 32)
    assert _row_content_sha256(row) == "ab" * 32
    row2 = row.model_copy(update={"content_sha256": ""})
    assert _row_content_sha256(row2) == "", (
        "a cut preview without a stored hash cannot be confirmed"
    )
    row3 = row.model_copy(update={"content_sha256": "", "value_truncated": False, "value": "whole"})
    assert _row_content_sha256(row3) == sha256_value_json('"whole"')


@pytest.mark.asyncio
@pytest.mark.parametrize(("attested", "state"), [("full", "human"), ("projected", "stale")])
async def test_a_complete_preview_derives_verification_from_the_content_it_serves(
    monkeypatch: pytest.MonkeyPatch, attested: str, state: str
) -> None:
    """memory.list answers the same attestation state as memory.get for the same row:
    a full attestation stays confirmed when the stored digest is a projection, and a
    projected attestation does not verify the full value."""
    from server.core.hashing import served_content_sha256

    value = {"keep": 1, "omitted": None}
    full = served_content_sha256(value)
    projected = served_content_sha256({"keep": 1})
    row = _list_row(
        value=value,
        content_sha256=projected,
        verified_by="human:reader",
        verified_sha256=full if attested == "full" else projected,
    )
    (entry,) = await _listed(monkeypatch, [row])
    assert entry.verification == state


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_cut", [True, False])
async def test_missing_full_content_cannot_confirm_a_cut_stored_preview(
    monkeypatch: pytest.MonkeyPatch, stored_cut: bool
) -> None:
    """Only a truncated stored preview prevents checking the complete content."""
    from server.core.hashing import served_content_sha256

    whole = "x" * 500
    sha = served_content_sha256(whole)
    row = _list_row(
        value=whole,
        value_truncated=stored_cut,
        content_sha256=sha,
        verified_by="human:reader",
        verified_sha256=sha,
    )
    from unittest.mock import AsyncMock

    monkeypatch.setattr(memory_repo, "full_values_by_versions", AsyncMock(return_value={}))
    (entry,) = await _listed(monkeypatch, [row], preview_chars=400)
    assert entry.value_truncated
    assert entry.verification == ("stale" if stored_cut else "human")


@pytest.mark.asyncio
async def test_a_complete_preview_hashes_the_served_value_when_no_digest_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.hashing import served_content_sha256

    value = {"a": None, "b": {}}
    row = _list_row(
        value=value,
        verified_by="process:ci",
        verified_sha256=served_content_sha256(value),
    )
    (entry,) = await _listed(monkeypatch, [row])
    assert entry.verification == "process"


def test_the_score_path_derives_verification_from_the_preview_it_serves() -> None:
    from server.core.hashing import served_content_sha256
    from server.memory.app import query as _memory_query

    value = {"keep": 1, "omitted": None}
    full = served_content_sha256(value)
    projected = served_content_sha256({"keep": 1})
    base: dict[str, Any] = {
        "memory_key": "k",
        "memory_type": "semantic",
        "confidence": 1.0,
        "version": 1,
        "created_at": "2026-09-19 00:00:00",
        "expires_at": None,
        "valid_at": None,
        "pinned": 0,
        "status": "active",
        "evidence_count": 1,
        "recall_count": 0,
        "last_recalled_at": None,
        "tags": [],
        "entities": [],
        "source_trace": "",
        "sensitivity": "",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "redacted_at": None,
        "value": json.dumps(value),
        "value_truncated": 0,
        "content_sha256": projected,
        "verified_by": "human:reader",
        "verified_sha256": full,
    }
    assert _memory_query._score_entry(base).verification == "human"
    assert _memory_query._score_entry({**base, "verified_sha256": projected}).verification == (
        "stale"
    )
    cut = {**base, "value": json.dumps(value)[:10], "value_truncated": 1}
    assert _memory_query._score_entry(cut).verification == "stale"


@pytest.mark.asyncio
async def test_counts_are_remembered_per_namespace_version(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app.query import _handle_memory_list, reset_list_counts_cache

    reset_list_counts_cache()
    calls = {"counts": 0, "version": 4200}

    async def nsv(org: str, ns: str, **kw: Any) -> int:
        return calls["version"]

    async def lst(identity: Any, **kw: Any) -> list[Any]:
        return []

    async def cnt(identity: Any, **kw: Any) -> int:
        calls["counts"] += 1
        return 7

    monkeypatch.setattr(memory_repo, "namespace_version", nsv)
    monkeypatch.setattr(memory_repo, "list_by_namespace", lst)
    monkeypatch.setattr(memory_repo, "count_by_namespace", cnt)
    inp = MemoryListInput(org="acme", namespace="team", agent="*", limit=10)
    out = await _handle_memory_list(inp)
    assert (out.total, out.today) == (7, 7) and calls["counts"] == 2
    await _handle_memory_list(inp)
    assert calls["counts"] == 2, "same version, same day: no second pair of FINAL counts"
    await _handle_memory_list(
        MemoryListInput(org="acme", namespace="team", agent="*", limit=10, prefix="p/")
    )
    assert calls["counts"] == 4, "a different scope is its own count"
    calls["version"] = 4201
    await _handle_memory_list(inp)
    assert calls["counts"] == 6, "a moved version recomputes"
    reset_list_counts_cache()


def test_both_tables_carry_the_stored_preview_columns() -> None:
    for table in ("memory", "memory_versions"):
        block = ddl(table)
        assert "`value_preview` String MATERIALIZED substring(value, 1, 2048)" in block
        assert "`value_len` UInt32 MATERIALIZED length(value)" in block
    assert "value_preview" not in memory_repo.MEMORY_PERSISTED_COLS, (
        "a MATERIALIZED column is never inserted"
    )
