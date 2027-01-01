"""Under Postgres, memory.search's head reads answer what ClickHouse's `loom.memory FINAL`
statements answer over the same rows: `include_usage`'s rows (`pg_memory.usage_rows`
beside `payload._usage_rows_sql`), the set-chunk values (`pg_memory.heads_by_keys` beside
`pool._row_values`' statement) and the chunk leg's parents (`pg_memory.parent_heads`
beside the leg's `NOT IN loom.memory FINAL` and its parent dates, classes and probation
flag). The rows are written to the test ClickHouse and to a Postgres database of the
test's own: a key's session copies, another user's copy and a deleted head, read by a
whole-namespace and a scoped reader; a memory.set chunk and a chunk of a key held in other
sessions, under their classes and attestations, read by a reader of every session and by
one bounded to a set of them, and parents in the namespace's shadow under label sets the
reader does or does not read. Each head is stored as a commit stores it, without the
fields at their default (`pg_memory.sparse_row`)."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from server.core import pg
from server.memory.store import pg_memory
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.integration._stored_memory import seal_as_boot
from tests.unit.test_chunk_leg_pg_heads import (
    _ATTESTED,
    _CHUNKS,
    _PARENTS,
    _READER,
    _SERVED,
    _SERVED_CLASSES,
    _SERVED_HELD,
    _SERVED_IN_SET,
    _SESSION_SET,
    _SHADOW,
    _SHADOW_CHUNKS,
    _SHADOW_PARENTS,
    _TOP_K,
    _class,
    _user,
)
from tests.unit.test_memory_search_service import _q

pytestmark = pytest.mark.asyncio

_COLUMNS = [
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "memory_key",
    "memory_id",
    "memory_type",
    "value",
    "status",
    "pinned",
    "evidence_count",
    "reinforcement_count",
    "tombstoned_at",
    "temporal_anchor",
    "valid_at",
    "source_class",
    "verified_by",
    "verified_sha256",
    "label_set_id",
    "run_id",
]
_DATES = ("tombstoned_at", "temporal_anchor", "valid_at")
# The content hash every row stores, which an attestation binds by naming it.
_SHA = "c" * 64


@pytest.fixture
async def stores(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, Any]]:
    """A Postgres connection the head readers use, and the server's ClickHouse client."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    import asyncpg

    from server.core.ch import get_client

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        ch = get_client()
        await ch.connect()
        try:
            await pg.init_connection(conn)
            monkeypatch.setattr(pg, "fetch", conn.fetch)
            monkeypatch.setattr(pg, "fetchrow", conn.fetchrow)
            yield conn, ch
        finally:
            await ch.disconnect()
            await conn.close()


async def _write(
    ch_client: Any, conn: Any, org: str, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Each row as its `loom.memory` row and as its key's Postgres head, sealed, its
    content hash `_SHA`; the rows as written, each field a row does not name at its
    default."""
    full = [
        {
            "org": org,
            "namespace": "n",
            "agent": "a",
            "memory_id": uuid.uuid4(),
            "memory_type": "semantic",
            "value": "v",
            "status": "active",
            "pinned": 0,
            "evidence_count": 1,
            "reinforcement_count": 1,
            "tombstoned_at": None,
            "temporal_anchor": None,
            "valid_at": None,
            "source_class": "asserted",
            "verified_by": "",
            "verified_sha256": "",
            "label_set_id": 0,
            "run_id": "",
            **r,
        }
        for r in rows
    ]
    ch_client.insert(
        "loom.memory",
        [[r[c] for c in _COLUMNS] + [_SHA] for r in full],
        column_names=[*_COLUMNS, "content_sha256"],
    )
    for version, r in enumerate(full, start=1):
        stored = {c: r[c] for c in _COLUMNS[6:]} | {"memory_id": str(r["memory_id"])}
        stored |= {c: r[c].isoformat() for c in _DATES if r[c] is not None}
        stored = pg_memory.sparse_row(stored)
        await conn.execute(
            "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
            "memory_key, memory_id, version, seq, content_sha256, row) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, 1, $8, $9, $10)",
            *(r[c] for c in _COLUMNS[:7]),
            version,
            _SHA,
            stored | {"version": 1},
        )
    await seal_as_boot(conn)
    return full


_DELETED = datetime(2026, 1, 1)
_COPIES = [
    {"user_id": "u1", "session_id": "s1", "memory_key": "k1", "evidence_count": 2},
    # a writer may store `pinned` as a bool
    {"user_id": "u1", "session_id": "s2", "memory_key": "k1", "pinned": True, "evidence_count": 5},
    {"user_id": "u2", "session_id": "s1", "memory_key": "k1", "reinforcement_count": 7},
    {"user_id": "u1", "session_id": "s3", "memory_key": "k1", "tombstoned_at": _DELETED},
    {"user_id": "u1", "session_id": "s1", "memory_key": "k2", "reinforcement_count": 3},
    {"user_id": "u1", "session_id": "s1", "memory_key": "k2", "namespace": "n2", "pinned": 1},
    # another agent's copy of k1, and a copy written under a run
    {"agent": "b", "user_id": "u1", "session_id": "s1", "memory_key": "k1"},
    {"user_id": "u1", "session_id": "s4", "memory_key": "k1", "run_id": "r1"},
]


@pytest.mark.parametrize(
    ("scope", "copies"),
    [
        ({}, 5),
        ({"user_id": "u1"}, 4),
        ({"user_id": "u1", "session_id": "s1"}, 2),
        ({"session_ids": ["s1", "s3"]}, 3),
        ({"user_id": "u1", "session_ids": ["s2", "s3"]}, 1),
        ({"agent": "a"}, 4),
        ({"agent": "b"}, 1),
        ({"run_id": "r1"}, 1),
        ({"agent": "a", "user_id": "u1", "run_id": "r1"}, 1),
    ],
)
async def test_usage_rows_answer_as_the_clickhouse_statement(
    stores: tuple[Any, Any], ch_client: Any, scope: dict[str, Any], copies: int
) -> None:
    from server.core import label_scope
    from server.core.label_scope import LabelScope
    from server.memory.app.search.payload import _usage_rows_sql
    from server.memory.domain.search_sql import run_bound, user_session_bounds

    conn, ch = stores
    org = unique_org("search-heads-usage")
    await _write(ch_client, conn, org, _COPIES)
    nss, keys = ["n", "n2"], ["k1", "k2"]

    def by_key(rows: list[dict[str, Any]]) -> dict[Any, Any]:
        return {
            (r["namespace"], r["memory_key"]): (
                sorted(str(m) for m in r["mids"]),
                sorted(tuple(str(v) for v in copy) for copy in r["copies"]),
                int(r["pinned"]),
                int(r["evidence_count"]),
                int(r["reinforcement_base"]),
            )
            for r in rows
        }

    # The bounds as `payload._usage_rows` builds them.
    params: dict[str, Any] = {"org": org, "keys": keys}
    bounds = []
    if agent := scope.get("agent"):
        bounds.append("agent = {agent:String}")
        params["agent"] = agent
    bounds += user_session_bounds(
        scope.get("user_id"), scope.get("session_id"), scope.get("session_ids", []), params, ""
    )
    bounds += run_bound(scope.get("run_id"), params, alias="")
    names = label_scope.namespaces_sql(LabelScope(targets=tuple(nss)), params)
    on_clickhouse = await ch.query_all(_usage_rows_sql(bounds, names), params)
    on_postgres = await pg_memory.usage_rows(
        org,
        nss,
        keys,
        user_id=scope.get("user_id"),
        session_id=scope.get("session_id"),
        session_ids=scope.get("session_ids", []),
        agent=scope.get("agent"),
        run_id=scope.get("run_id"),
    )
    assert by_key(on_postgres) == by_key(on_clickhouse)
    assert len(by_key(on_clickhouse)[("n", "k1")][0]) == copies  # k1's live copies in scope


async def test_a_counter_row_raises_the_usage_rows_evidence(
    stores: tuple[Any, Any], ch_client: Any
) -> None:
    conn, _ch = stores
    org = unique_org("search-heads-counter")
    await _write(ch_client, conn, org, _COPIES[:1])
    everyone: dict[str, Any] = {
        "agent": None,
        "user_id": None,
        "session_id": None,
        "session_ids": [],
        "run_id": None,
    }
    (row,) = await pg_memory.usage_rows(org, ["n"], ["k1"], **everyone)
    await conn.execute(
        "INSERT INTO loom.memory_usage_counters (org, namespace, memory_id, evidence_count, "
        "recall_count) VALUES ($1, 'n', $2, 40, 0)",
        org,
        uuid.UUID(row["mids"][0]),
    )
    (counted,) = await pg_memory.usage_rows(org, ["n"], ["k1"], **everyone)
    assert (row["evidence_count"], counted["evidence_count"]) == (2, 40)


async def test_set_chunk_values_answer_as_the_clickhouse_statement(
    stores: tuple[Any, Any], ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The values of the served rows, each keyed by the row it is stored as: a kept version
    in the shadow under the set 7 the reader reads takes its own value beside the row of
    its identity in the namespace, and a shadow row of a set the reader does not read, a
    deleted head and a missing copy hold none."""
    from server.memory.app.retrieval.pool import _row_values
    from server.memory.domain.search_types import RowKey

    conn, ch = stores
    org = unique_org("search-heads-values")
    copies = [
        {**c, "value": f"value of {c['user_id']}/{c['session_id']}", "memory_type": "episodic"}
        for c in _COPIES[:4]
    ]
    kept = [
        {**c, "namespace": _SHADOW, "label_set_id": label_set, "value": f"kept {c['value']}"}
        for c, label_set in ((copies[0], 7), (copies[2], 8))
    ]
    await _write(ch_client, conn, org, copies + kept)
    q = _q(org=org, namespace="n", label=replace(_READER, org=org))
    rows = [
        {
            "namespace": c.get("namespace", "n"),
            "agent": "a",
            "user_id": c["user_id"],
            "session_id": c["session_id"],
            "memory_key": "k1",
        }
        for c in copies + kept
    ] + [{"namespace": "n", "agent": "a", "user_id": "u9", "session_id": "s1", "memory_key": "k1"}]

    monkeypatch.setattr(pg, "enabled", lambda: False)
    on_clickhouse = await _row_values(ch, q, rows)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    on_postgres = await _row_values(ch, q, rows)
    assert on_postgres == on_clickhouse
    assert {row: text for row, (text, _type) in on_clickhouse.items()} == {
        RowKey("n", "a", "u1", "s1", "k1"): "value of u1/s1",
        RowKey("n", "a", "u1", "s2", "k1"): "value of u1/s2",
        RowKey("n", "a", "u2", "s1", "k1"): "value of u2/s1",
        RowKey(_SHADOW, "a", "u1", "s1", "k1"): "kept value of u1/s1",
    }


def _vector(cos: float) -> list[float]:
    return [cos, (1 - cos * cos) ** 0.5] + [0.0] * 3070


@pytest.mark.parametrize(
    ("bound", "expected"),
    [
        (
            {},
            [
                (*dated, cls, held)
                for dated, cls, held in zip(_SERVED, _SERVED_CLASSES, _SERVED_HELD, strict=True)
            ],
        ),
        ({"session_ids": _SESSION_SET}, _SERVED_IN_SET),
    ],
    ids=["every_session", "session_set"],
)
async def test_chunk_parents_are_judged_and_dated_as_the_clickhouse_statements(
    stores: tuple[Any, Any],
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    bound: dict[str, Any],
    expected: list[tuple[str, str, str, str, bool]],
) -> None:
    """The unit fixture's parents and chunks, with those of the namespace's shadow, for a
    reader of the shadow's set 7: a chunk is judged by its parent's head in the namespace
    it is stored in, so the kept version of `near` in the shadow leaves its chunk in the
    namespace served, the shadow chunk of `hid` is dropped for its parent's head there,
    which the reader's labels hide, and the shadow chunk of `open` is served for its
    parent's head there, under the set 7 the reader reads, and takes the date of its key's
    one row, that parent. A read bounded to a set of sessions dates, classes and holds a
    chunk by the heads of its parent's key in those sessions alone, in both modes."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope
    from server.memory.app.retrieval.chunks import _search_memory_chunks

    conn, ch = stores
    org = unique_org("search-heads-chunks")
    reader = replace(_READER, org=org)

    async def scope(scope_org: str, targets: Any) -> LabelScope:
        return reader

    # The Postgres head reads take the request's scope as the leg's statements do.
    monkeypatch.setattr(label_scope, "scope", scope)

    def when(text: str | None) -> datetime | None:
        return datetime.fromisoformat(text) if text else None

    def attested(session: str, key: str) -> bool:
        return (session, key) in _ATTESTED

    parents: list[dict[str, Any]] = [
        {
            "agent": "bot",
            "user_id": _user(session),
            "session_id": session,
            "memory_key": key,
            "status": status,
            "tombstoned_at": _DELETED if deleted else None,
            "temporal_anchor": when(anchor),
            "valid_at": when(valid),
            "source_class": _class(session, key),
            **(
                {"verified_by": "checker", "verified_sha256": _SHA}
                if attested(session, key)
                else {}
            ),
        }
        for session, key, status, deleted, anchor, valid in _PARENTS
    ] + [
        {
            "namespace": _SHADOW,
            "agent": "bot",
            "user_id": "u",
            "session_id": session,
            "memory_key": key,
            "temporal_anchor": when(anchor),
            "label_set_id": label_set,
        }
        for session, key, label_set, anchor in _SHADOW_PARENTS
    ]
    written = await _write(ch_client, conn, org, parents)
    ch_client.insert(
        "loom.memory_embeddings",
        [
            [org, p["namespace"], p["agent"], p["user_id"], p["session_id"], p["memory_key"]]
            + ["semantic", "private", "v", _vector(0.1), _vector(0.1), "m", 3072, p["status"]]
            + [p[c] for c in _DATES]
            + [p["source_class"], int(attested(p["session_id"], p["memory_key"]))]
            + [p["label_set_id"]]
            for p in written
        ],
        column_names=[
            *_COLUMNS[:6],
            "memory_type",
            "scope",
            "content_excerpt",
            "embedding",
            "memory_key_embedding",
            "embedding_model",
            "embedding_dim",
            "status",
            *_DATES,
            "source_class",
            "verified",
            "label_set_id",
        ],
    )
    chunks = [(*chunk, "n", 0) for chunk in _CHUNKS] + [
        (session, index, parent, cos, "u", _SHADOW, label_set)
        for session, index, parent, cos, label_set in _SHADOW_CHUNKS
    ]
    ch_client.insert(
        "loom.memory_chunks",
        [
            [org, ns, "bot", user, session, index, "a" * 64]
            + [f"harbor binoculars {session} {index}", _vector(cos), "m", 3072, parent]
            + [label_set]
            for session, index, parent, cos, user, ns, label_set in chunks
        ],
        column_names=[
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "chunk_index",
            "content_sha256",
            "content",
            "embedding",
            "embedding_model",
            "embedding_dim",
            "parent_memory_key",
            "label_set_id",
        ],
    )
    # The digest of `s5`, stored under the agent and the user of that session's chunks.
    ch_client.insert(
        "loom.session_summaries",
        [[org, "n", "bot", "u", "s5", "d", _vector(0.1), "m", 3072, datetime(2024, 6, 1)]],
        column_names=[
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "summary_text",
            "summary_embedding",
            "embedding_model",
            "embedding_dim",
            "valid_at",
        ],
    )
    query = [1.0] + [0.0] * 3071
    q = _q(
        org=org,
        namespace="n",
        embedding_model="m",
        query_vec=query,
        entity_filter=[],
        query_text="harbor binoculars",
        top_k=_TOP_K,
        label=reader,
        **bound,
    )

    async def served() -> list[tuple[str, str, str, str, bool | None]]:
        hits = await _search_memory_chunks(ch, q, {"q": query})
        return [
            (
                h.memory_key,
                h.temporal_anchor,
                h.valid_at,
                h.source_class,
                h.repeats_unattested_external,
            )
            for h in hits
        ]

    monkeypatch.setattr(pg, "enabled", lambda: False)
    on_clickhouse = await served()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert await served() == on_clickhouse
    assert on_clickhouse == expected
