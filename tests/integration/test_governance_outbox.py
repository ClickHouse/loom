"""A removal writes one governance outbox row of its kind before it commits, in the memory
authority's store, and none when no journal store is configured.

The server and this process share the deployment's settings, so the expected shape comes
from `governance_journal.outbox_store()`: ClickHouse's `loom.governance_outbox` under the
ClickHouse authority with a journal store (`document_object_store=s3`), Postgres's under
the Postgres authority, and no row anywhere with no journal store."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

import pytest

from server.core import governance_journal

pytestmark = pytest.mark.asyncio


async def _pg_rows(namespace: str) -> list[dict[str, Any]]:
    import asyncpg

    conn = await asyncpg.connect(os.environ["LOOM_PG_DSN"])
    try:
        rows = await conn.fetch(
            "SELECT kind, effect, filed_on, agent, user_id, body FROM loom.governance_outbox "
            "WHERE org = 'test-org' AND namespace = $1 ORDER BY committed_at",
            namespace,
        )
    finally:
        await conn.close()
    return [dict(r) for r in rows]


def _ch_rows(ch_client: Any, namespace: str) -> list[dict[str, Any]]:
    result = ch_client.query(
        "SELECT kind, effect, filed_on, agent, user_id, body FROM loom.governance_outbox "
        "WHERE org = 'test-org' AND namespace = {ns:String} ORDER BY committed_at",
        parameters={"ns": namespace},
    )
    return [dict(zip(result.column_names, r, strict=True)) for r in result.result_rows]


async def _outbox(ch_client: Any, namespace: str) -> list[dict[str, Any]]:
    where = governance_journal.outbox_store()
    return await _pg_rows(namespace) if where == "postgres" else _ch_rows(ch_client, namespace)


async def _settled(ch_client: Any, namespace: str, expected: int) -> list[dict[str, Any]]:
    """The namespace's outbox rows once `expected` are there, or after 3 s (the record is
    written before the reply, so the wait only covers a replica's catch-up)."""
    rows: list[dict[str, Any]] = []
    for _ in range(30):
        rows = await _outbox(ch_client, namespace)
        if len(rows) >= expected:
            break
        await asyncio.sleep(0.1)
    return rows


async def test_memory_delete_writes_one_restrictive_record(agent, ch_client) -> None:
    await agent.memory.set("doomed", {"x": 1}, memory_type="semantic")
    await agent.memory.delete("doomed")

    if governance_journal.outbox_store() is None:
        await asyncio.sleep(0.5)
        assert _ch_rows(ch_client, agent.namespace) == []
        return
    rows = await _settled(ch_client, agent.namespace, 1)
    assert [(r["kind"], r["effect"], r["filed_on"]) for r in rows] == [
        ("memory.delete", "restrictive", "namespace")
    ]
    assert rows[0]["agent"] == "test-agent"
    body = json.loads(rows[0]["body"])
    assert len(body["ids"]) == 1 and "doomed" not in rows[0]["body"]


async def test_a_brief_delete_writes_its_record(agent, ch_client) -> None:
    await agent.briefs.save("brief-a", sections={"goal": "the plan for the week"})
    assert await agent.briefs.delete("brief-a")

    if governance_journal.outbox_store() is None:
        await asyncio.sleep(0.5)
        assert _ch_rows(ch_client, agent.namespace) == []
        return
    rows = await _settled(ch_client, agent.namespace, 1)
    assert [r["kind"] for r in rows] == ["session.brief_delete"]
    assert "the plan" not in rows[0]["body"]


async def test_a_write_that_removes_nothing_records_nothing(agent, ch_client) -> None:
    await agent.memory.set("kept", {"x": 1}, memory_type="semantic")
    await agent.memory.set("kept", {"x": 2}, memory_type="semantic")
    await asyncio.sleep(0.5)
    assert await _outbox(ch_client, agent.namespace) == []
