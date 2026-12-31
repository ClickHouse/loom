"""memory.record.query serves its records in the order its page is bounded by.

The statement that picks the page (`record_query._build_record_query`) orders the live
records newest update first and breaks a tie on `record_id`, which ClickHouse compares
by the UUID's second half first. The records are then read by id, from ClickHouse or,
under the Postgres authority, from their heads, in whatever order that read returns them.
`updated_at` is whole seconds, so records written in one second tie, and a reply cut to
its budget continues by replaying the call and serving from a position
(`ReplyResume.reply_offset`): the served order must be the bound's, or a page of the
reply can repeat one tied record and skip another."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, pg
from server.core.label_scope import LabelScope
from server.memory.api.models_records import MemoryRecordQueryInput
from server.memory.app import records as h
from server.memory.store import pg_records, record_query
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, SCHEMA = "o", "n", "note"
# Three records written in one second, at keys in the reverse of the order ClickHouse
# compares their ids in, and one written a second later.
_LATER = "00000000-0000-0009-0000-000000000009"
_C = "00000000-0000-0001-0000-000000000003"
_B = "00000000-0000-0002-0000-000000000002"
_A = "00000000-0000-0003-0000-000000000001"
_KEYS = {_LATER: "k-z", _C: "k-a", _B: "k-b", _A: "k-c"}
_TIED, _NEXT = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC)
_WRITTEN = {_LATER: _NEXT, _C: _TIED, _B: _TIED, _A: _TIED}
# The bound's order: newest first, then by id as ClickHouse compares a UUID, its second
# half first, which is neither the keys' order nor the ids' text order.
_BOUND = [_LATER, _A, _B, _C]


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """The record tables on clickhouse-local holding the four records, read under a plain
    label scope of the namespace."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_records"), ddl("memory_record_fields"))
    stamp = {rid: at.strftime("%Y-%m-%d %H:%M:%S") for rid, at in _WRITTEN.items()}
    values = ", ".join(
        f"('{rid}', '{ORG}', '{NS}', '11111111-1111-1111-1111-111111111111', '{SCHEMA}', "
        f"'{key}', 'agent-a', '-', '-', '{{}}', 'active', '{stamp[rid]}', '{stamp[rid]}', "
        f"{n + 1})"
        for n, (rid, key) in enumerate(_KEYS.items())
    )
    ch.create(
        "INSERT INTO loom.memory_records (record_id, org, namespace, schema_id, schema_name, "
        "memory_key, identity_agent, user_id, session_id, record_json, status, created_at, "
        f"updated_at, version) VALUES {values}"
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(LabelScope(targets=(NS,)), targets=targets)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(h, "get_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    return ch


async def _served(limit: int) -> list[str]:
    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=SCHEMA, limit=limit)
    return [r.record_id for r in (await h.handle_memory_record_query(query)).rows]


async def test_the_bound_breaks_a_tie_by_id_as_clickhouse_compares_it(store: KeptCH) -> None:
    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=SCHEMA, limit=10)
    sql, params = record_query._build_record_query(query, LabelScope(targets=(NS,)))
    assert [r["record_id"] for r in await store.query_all(sql, params)] == _BOUND


@pytest.mark.parametrize("limit", [1, 2, 3, 4])
async def test_records_written_in_one_second_are_served_in_the_bounds_order(
    store: KeptCH, limit: int
) -> None:
    """Every page is the first `limit` records of the bound, in its order, so a smaller
    page is the start of a larger one. Fails when the served order is the read by id's:
    it orders by `updated_at` alone, and ClickHouse returns the tied records in the order
    it reads them, by key."""
    assert await _served(limit) == _BOUND[:limit]


@pytest.mark.parametrize("ties", ["as_bound", "reversed"])
async def test_under_postgres_the_heads_are_served_in_the_bounds_order(
    store: KeptCH, monkeypatch: pytest.MonkeyPatch, ties: str
) -> None:
    """Under the Postgres authority the page's records are read from their heads, whose
    tied ones Postgres returns in any order: the answer is the bound's whichever it
    returns, so a replay of the call serves each record at the position it held. Fails
    when the heads are served in the order Postgres returns them."""
    tied = [_A, _B, _C] if ties == "as_bound" else [_C, _B, _A]

    async def heads(
        org: str, namespace: str, record_ids: list[str]
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
        rows = [
            {
                "rid": rid,
                "schema_name": SCHEMA,
                "memory_key": _KEYS[rid],
                "mid": "",
                "record_json": "{}",
                "valid_at": None,
                "valid_to": None,
                "updated_at": _WRITTEN[rid],
                "version": "1",
                "source_class": "",
            }
            for rid in [_LATER, *tied]
            if rid in record_ids
        ]
        return rows, {}

    async def none_hidden(*_: Any) -> set[str]:
        return set()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_records, "heads_by_ids", heads)
    monkeypatch.setattr(pg_records, "hidden_heads", none_hidden)
    for limit in (3, 4):
        assert await _served(limit) == _BOUND[:limit]
