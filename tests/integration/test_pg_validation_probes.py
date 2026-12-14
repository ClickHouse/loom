"""Search validation's reads of the Postgres authority's heads (`pg_memory.live_versions`,
`pg_memory.chunk_heads`): the rows each serves for every filter it applies, and that each
probes the heads one asked key at a time by index, never a scan of the org's heads, under
the custom plan and under the generic one a cached statement may move to."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg
from server.memory.store import pg_memory
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

PAST = "2000-01-01T00:00:00"
SHA_A, SHA_B, SHA_C = "a" * 64, "b" * 64, "c" * 64


@pytest.fixture
async def conn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    import asyncpg

    async with own_database() as dsn:
        c = await asyncpg.connect(dsn)
        try:
            await pg.init_connection(c)
            await c.execute("CREATE TEMP SEQUENCE seqs")
            monkeypatch.setattr(pg, "fetch", c.fetch)
            yield c
        finally:
            await c.close()


async def _head(
    conn: Any,
    key: str,
    version: int,
    sha: str = SHA_A,
    *,
    org: str = "o",
    agent: str = "a",
    user: str = "u",
    session: str = "s",
    memory_id: uuid.UUID | None = None,
    **row: Any,
) -> uuid.UUID:
    memory_id = memory_id or uuid.uuid4()
    await conn.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "VALUES ($1, 'n', $2, $3, $4, $5, $6, $7, nextval('seqs'), $8, $9)",
        org,
        agent,
        user,
        session,
        key,
        memory_id,
        version,
        sha,
        {"memory_type": "semantic", "value": key, **row},
    )
    return memory_id


async def _revision(
    conn: Any,
    memory_id: uuid.UUID,
    key: str,
    version: int,
    sha: str = SHA_A,
    *,
    agent: str = "a",
) -> None:
    await conn.execute(
        "INSERT INTO loom.memory_revisions (org, namespace, seq, user_id, memory_id, version, "
        "content_sha256, actor, source_class, row, audit) "
        "VALUES ('o', 'n', nextval('seqs'), 'u', $1, $2, $3, 'human:test', 'user', $4, '{}')",
        memory_id,
        version,
        sha,
        {"agent": agent, "session_id": "s", "memory_key": key},
    )


async def _written(conn: Any, key: str, *revisions: tuple[int, str], **head: Any) -> None:
    """A head of `key` at its last revision, with the revisions it was written through."""
    version, sha = revisions[-1]
    memory_id = await _head(conn, key, version, sha, **head)
    for v, s in revisions:
        await _revision(conn, memory_id, key, v, s)


def _doc(key: str, version: int, sha: str = "", memory_type: str = "") -> tuple[Any, ...]:
    return ("n", "a", "u", "s", key, memory_type, version, sha)


async def test_live_versions_serve_a_document_only_while_its_head_shows_it(conn: Any) -> None:
    await _written(conn, "k", (10, SHA_B), (20, SHA_A))
    # a change of tags writes a revision with the same content
    await _written(conn, "tagged", (10, SHA_A), (20, SHA_A))
    await _written(conn, "deleted", (10, SHA_A), tombstoned_at=PAST)
    await _written(conn, "expired", (10, SHA_A), expires_at=PAST)
    await _written(conn, "rejected", (10, SHA_A), status="rejected")
    await _written(conn, "high", (10, SHA_A), sensitivity="high")
    await _written(conn, "scrubbed", (10, SHA_A), redacted_at=PAST)
    # the same key held by another org only
    await _head(conn, "theirs", 10, org="p")
    # one id under two keys: each key's document is judged by its own key's revisions
    twin = uuid.uuid4()
    await _head(conn, "twin", 40, SHA_C, memory_id=twin)
    await _head(conn, "twin", 30, SHA_A, agent="b", memory_id=twin)
    await _revision(conn, twin, "twin", 10, SHA_A)
    await _revision(conn, twin, "twin", 30, SHA_A, agent="b")
    await _revision(conn, twin, "twin", 40, SHA_C)

    served = [
        _doc("k", 20),
        _doc("k", 25, memory_type="semantic"),  # above the head's version: the head's revision
        _doc("k", 20, SHA_A),
        _doc("tagged", 10),
        ("n", "b", "u", "s", "twin", "", 45, ""),
    ]
    refused = [
        _doc("k", 15),  # built from the revision before the head's
        _doc("k", 20, SHA_C),  # carries a hash the head does not hold
        _doc("k", 20, memory_type="episodic"),
        _doc("k", 0),  # a leg that read no version
        ("n", "a", "u", "s2", "k", "", 20, ""),  # no head in that session
        _doc("deleted", 10),
        _doc("expired", 10),
        _doc("rejected", 10),
        _doc("high", 10),
        _doc("scrubbed", 10),
        _doc("theirs", 10),
        _doc("twin", 35),  # built from this key's revision 10, before its head's
        _doc("missing", 10),
    ]
    assert await pg_memory.live_versions("o", served + refused) == set(served)


async def test_chunk_heads_read_each_writers_heads_in_every_session(conn: Any) -> None:
    await _head(conn, "k", 1, session="s1", value="one")
    await _head(conn, "k", 2, session="s2", value="two", memory_type="episodic")
    await _head(conn, "k", 3, session="s3", value="gone", tombstoned_at=PAST)
    await _head(conn, "k", 4, session="s4", value="lapsed", expires_at=PAST)
    await _head(conn, "k", 5, session="s5", value="refused", status="rejected")
    await _head(conn, "k", 6, session="s6", value="high", sensitivity="high")
    await _head(conn, "k", 7, session="s7", value="scrubbed", redacted_at=PAST)
    # another writer's, and another org's, heads of the key
    await _head(conn, "k", 8, user="v", value="another user")
    await _head(conn, "k", 9, org="p", value="another org")
    await _head(conn, "other", 10, value="not asked")
    ident, missing = ("n", "a", "u", "k"), ("n", "a", "u", "missing")

    served = await pg_memory.chunk_heads("o", [ident, missing])
    assert list(served) == [ident]
    assert sorted(served[ident]) == [("one", "semantic"), ("two", "episodic")]
    every = await pg_memory.chunk_heads("o", [ident, missing], servable=False)
    assert list(every) == [ident]
    assert sorted(every[ident]) == [
        ("high", "semantic"),
        ("lapsed", "semantic"),
        ("one", "semantic"),
        ("refused", "semantic"),
        ("scrubbed", "semantic"),
        ("two", "episodic"),
    ]


def _literal(value: Any) -> str:
    """`value` as a SQL literal: text, or an array of text or of bigint."""
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    if value and isinstance(value[0], int):
        return f"ARRAY[{', '.join(str(v) for v in value)}]::bigint[]"
    return f"ARRAY[{', '.join(_literal(v) for v in value)}]::text[]"


def _type(value: Any) -> str:
    if isinstance(value, str):
        return "text"
    return "bigint[]" if value and isinstance(value[0], int) else "text[]"


async def _head_reads(conn: Any, sql: str, args: tuple[Any, ...], plan: str) -> list[Any]:
    """The plan nodes that read `memory_current` when `sql` runs on `args` as a prepared
    statement under `plan`, checked to be index scans inside a nested loop."""
    await conn.execute(f"SET plan_cache_mode = {plan}")
    await conn.execute(f"PREPARE q({', '.join(_type(a) for a in args)}) AS {sql}")
    try:
        (plan_json,) = await conn.fetchval(
            f"EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE q({', '.join(_literal(a) for a in args)})"
        )
    finally:
        await conn.execute("DEALLOCATE q")
    # a generic plan keeps the parameters; a custom one has the values folded in
    assert ("$1" in json.dumps(plan_json)) == (plan == "force_generic_plan")
    nodes, stack = [], [plan_json["Plan"]]
    while stack:
        node = stack.pop()
        nodes.append(node)
        stack.extend(node.get("Plans", []))
    assert not [n for n in nodes if n["Node Type"] in ("Hash Join", "Merge Join")], nodes
    reads = [n for n in nodes if n.get("Relation Name") == "memory_current"]
    assert reads and {n["Node Type"] for n in reads} <= {"Index Scan", "Index Only Scan"}, reads
    return reads


async def _an_org_of_heads(conn: Any, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """An org of 20,000 heads in 20 namespaces, each written once, beside two smaller orgs;
    the statements the reads then send."""
    for org, count in (("o", 20_000), ("p", 5_000), ("q", 5_000)):
        await conn.execute(
            "INSERT INTO loom.memory_revisions (org, namespace, seq, user_id, memory_id, "
            "version, content_sha256, actor, source_class, row, audit) "
            "SELECT $1, 'n' || (i % 20), i, 'u' || (i % 100), md5($1 || i)::uuid, i, "
            "md5(i::text), 'human:test', 'user', jsonb_build_object('agent', 'a', "
            "'session_id', 's' || (i % 50), 'memory_key', 'k' || i), '{}' "
            "FROM generate_series(1, $2) AS i",
            org,
            count,
        )
        await conn.execute(
            "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
            "memory_key, memory_id, version, seq, content_sha256, row) "
            "SELECT $1, 'n' || (i % 20), 'a', 'u' || (i % 100), 's' || (i % 50), 'k' || i, "
            "md5($1 || i)::uuid, i, i, md5(i::text), "
            "jsonb_build_object('memory_type', 'semantic', 'value', 'v' || i) "
            "FROM generate_series(1, $2) AS i",
            org,
            count,
        )
    await conn.execute("ANALYZE loom.memory_current")
    await conn.execute("ANALYZE loom.memory_revisions")
    sent: list[tuple[str, Any]] = []
    fetch = conn.fetch

    async def _record(sql: str, *args: Any) -> Any:
        sent.append((sql, args))
        return await fetch(sql, *args)

    monkeypatch.setattr(pg, "fetch", _record)
    return sent


# A page's worth of hits, spread over the org's namespaces.
_ASKED = [i * 97 % 20_000 + 1 for i in range(60)]


@pytest.mark.parametrize("plan", ["force_custom_plan", "force_generic_plan"])
async def test_live_versions_probe_one_head_per_document(
    conn: Any, plan: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = await _an_org_of_heads(conn, monkeypatch)
    docs = [
        (f"n{i % 20}", "a", f"u{i % 100}", f"s{i % 50}", f"k{i}", "semantic", i, "") for i in _ASKED
    ]
    assert await pg_memory.live_versions("o", docs) == set(docs)
    ((sql, args),) = sent
    reads = await _head_reads(conn, sql, args, plan)
    assert sum(n["Actual Rows"] * n["Actual Loops"] for n in reads) == len(docs)


@pytest.mark.parametrize("plan", ["force_custom_plan", "force_generic_plan"])
async def test_chunk_heads_probe_only_the_asked_writers_heads(
    conn: Any, plan: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = await _an_org_of_heads(conn, monkeypatch)
    idents = [(f"n{i % 20}", "a", f"u{i % 100}", f"k{i}") for i in _ASKED]
    assert len(await pg_memory.chunk_heads("o", idents)) == len(idents)
    ((sql, args),) = sent
    reads = await _head_reads(conn, sql, args, plan)
    assert sum(n["Actual Rows"] * n["Actual Loops"] for n in reads) == len(idents)
