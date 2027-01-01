"""The order of the `stale` section's reads as real SQL on clickhouse-local. The section
cuts each read at a limit, so rows that tie on what a reason sorts by must still come back
in one order, or a shorter list would not be the start of a longer one."""

from __future__ import annotations

import random
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from server.core import label_scope
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import code_links, curator, decision_sources
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "o", "team"
AT = datetime(2026, 1, 1, tzinfo=UTC).strftime("%Y-%m-%d %H:%M:%S")
WRITERS = 40


def _id(n: int) -> str:
    return str(UUID(int=n))


def _writers() -> list[tuple[str, str, int]]:
    """(agent, memory id, number) of writers who all hold one key. The ids run against the
    agents, so the order the tables keep is not the order of the writers."""
    return [(f"a{n:02d}", _id(WRITERS - n), n) for n in range(WRITERS)]


async def _memories(ch: KeptCH, rows: list[tuple[str, str, str, str]], **over: str) -> None:
    """`rows` as (namespace, agent, memory id, key), written in parts and in no order."""
    columns = {"status": "'active'", "tags": "['source-changed']", "version": "7"} | over
    shuffled = random.Random(1).sample(rows, len(rows))
    for part in range(4):
        values = ", ".join(
            f"('{ORG}', '{ns}', '{agent}', '-', '-', '{key}', '{mid}', '\"v\"', "
            f"{', '.join(columns.values())})"
            for ns, agent, mid, key in shuffled[part::4]
        )
        await ch.execute(
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
            f"memory_id, value, {', '.join(columns)}) VALUES {values}"
        )


async def test_tagged_rows_that_tie_come_in_one_order(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("memory"))
    rows = [(NS, agent, mid, "k") for agent, mid, _ in _writers()]
    await _memories(ch, rows)

    async def read(limit: int) -> list[str]:
        found = await curator.rows_tagged(
            ORG, NS, "source-changed", statuses=("active",), limit=limit, ch=ch
        )
        return [r["agent"] for r in found]

    whole = await read(WRITERS)
    assert whole == [agent for agent, _, _ in _writers()]
    for limit in (1, 2, 3, 11, 25):
        assert await read(limit) == whole[:limit], limit


async def test_stale_code_links_that_tie_come_in_one_order(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_code_links"))
    writers = _writers()
    await _memories(ch, [(NS, agent, mid, "k") for agent, mid, _ in writers])
    inputs = code_links.inputs_hash_sql("toString(content_sha256)", "files", "'c'", "user_id")
    # One pass of the link worker stamps every link it checks with one time.
    for part in range(4):
        await ch.execute(
            "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, "
            "namespace, memory_id, memory_key, agent, inputs_hash, state, checked_at, version) "
            f"SELECT org, 'c', 'p.py', 'f', namespace, memory_id, memory_key, agent, {inputs}, "
            f"'changed', toDateTime('{AT}'), 1 FROM loom.memory "
            f"WHERE cityHash64(agent) % 4 = {part}"
        )

    async def read(limit: int) -> list[str]:
        found = await code_links.stale_of_served(
            ORG,
            NS,
            ["changed"],
            trunk="c",
            tag_namespaces=[],
            readable=["c"],
            limit=limit,
            ch=ch,
        )
        return [r["agent"] for r in found]

    whole = await read(WRITERS)
    assert whole == [agent for agent, _, _ in writers]
    for limit in (1, 2, 3, 11, 25):
        assert await read(limit) == whole[:limit], limit


async def test_kept_edges_that_tie_come_in_one_order(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("memory"), ddl("decision_sources"))
    keys = [f"d{n:02d}" for n in range(WRITERS)]
    await _memories(
        ch,
        [(NS, EXTRACTOR_AGENT, _id(n + 1), key) for n, key in enumerate(keys)],
        memory_type="'decision'",
    )
    # Removing a document keeps all its decisions at once.
    for part in random.Random(2).sample(range(4), 4):
        values = ", ".join(
            f"('{ORG}', '{NS}', '{EXTRACTOR_AGENT}', '-', '-', '{keys[n]}', '{NS}', 'doc', "
            f"'{_id(n + 1)}', 'mined', 'decision', 'kept', toDateTime64('{AT}', 3, 'UTC'), 1)"
            for n in range(part, WRITERS, 4)
        )
        await ch.execute(
            "INSERT INTO loom.decision_sources (org, namespace, agent, user_id, session_id, "
            "memory_key, doc_namespace, source_uri, memory_id, origin, item_type, state, "
            f"changed_at, version) VALUES {values}"
        )
    scope = await label_scope.scope(ORG, [NS])

    async def read(limit: int) -> list[str]:
        edges = await decision_sources.kept_edges(ORG, NS, limit, scope=scope, ch=ch)
        return [e.key[-1] for e in edges]

    whole = await read(WRITERS)
    assert whole == keys
    for limit in (1, 2, 3, 11, 25):
        assert await read(limit) == whole[:limit], limit
