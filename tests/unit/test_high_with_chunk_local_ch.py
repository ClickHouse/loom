"""A live `high` memory's long-value chunks are counted, repaired and not served by id.

A `high` write retires its key's chunks and a chunk writer reads its heads of the key again
after its insert, so a live chunk under a live `high` head is a broken invariant: it holds
the value's text, and the embedding invariant counts its head only while an embedding row
is live too. The cases run on clickhouse-local against the tables as schemas/schema.sql
has them, with the rows inserted directly, so no write path retires anything first.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import pg
from server.memory.api.models_crud import MemoryGetInput
from server.memory.app import handlers, set_chunks
from server.memory.app import sensitivity_sweep as sweep
from server.memory.app.ask import identifiers
from server.memory.store import integrity, key_slices, lookups, pg_memory
from server.memory.store import sensitivity_sweep_sql as sweep_sql
from server.observability import integrity_census
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_VERSION = 7
_DAY_1, _DAY_2 = "2026-01-01 00:00:00", "2026-01-02 00:00:00"
# An identifier only the chunks' text holds.
_NAMED = "PR-90417"


def _head(
    key: str,
    *,
    agent: str = "a",
    user: str = "u",
    session: str = "s1",
    sensitivity: str = "high",
    deleted: bool = False,
) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "n",
        "agent": agent,
        "user_id": user,
        "session_id": session,
        "memory_key": key,
        "memory_type": "semantic",
        "value": "a long value",
        "version": _VERSION,
        "sensitivity": sensitivity,
        "status": "tombstoned" if deleted else "active",
        "tombstoned_at": _DAY_2 if deleted else None,
    }


def _chunk(
    key: str,
    index: int = 0,
    *,
    agent: str = "a",
    user: str = "u",
    session: str = "",
    retired: bool = False,
) -> dict[str, Any]:
    """Chunk `index` of `key`'s long value, stored in the key's chunk session unless
    `session` names a conversation's."""
    text = f"{key} passage {index} of {agent}/{user} cites {_NAMED}"
    return {
        "org": "o",
        "namespace": "n",
        "agent": agent,
        "user_id": user,
        "session_id": session or f"memory.set:{key}",
        "chunk_index": index,
        "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "content": text,
        "embedding": [0.1, 0.2],
        "embedding_model": "m",
        "embedding_dim": 2,
        "parent_memory_key": key,
        "source_class": "asserted",
        "created_at": _DAY_2 if retired else _DAY_1,
        "tombstoned_at": _DAY_2 if retired else None,
    }


def _embedding(key: str) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": "s1",
        "memory_key": key,
        "memory_type": "semantic",
        "scope": "private",
        "content_excerpt": "a long value",
        "embedding_model": "m",
        "embedding_dim": 2,
        "embedding": [0.1, 0.2],
        "version": _VERSION,
    }


_HEADS = [
    # Live `high` heads of writer a/u: with two live chunks of its own and no embedding
    # row, with a chunk and an embedding row, and with an embedding row alone.
    _head("leftover"),
    _head("both"),
    _head("embedded"),
    # A `high` head whose key's chunk session holds only other writers' chunks.
    _head("others"),
    _head("others", agent="b", sensitivity=""),
    _head("others", user="v", sensitivity=""),
    # A `high` head whose key's chunk session holds its own chunk beside a chunk of a
    # writer whose head is plain.
    _head("shared"),
    _head("shared", agent="b", sensitivity=""),
    # A `high` head under one session and plain heads of the key under another, its own
    # writer's and another's, with no chunk yet.
    _head("sessions"),
    _head("sessions", session="s2", sensitivity=""),
    _head("sessions", agent="b", session="s2", sensitivity=""),
    # A `high` head whose chunk was retired, and one a conversation's chunk names.
    _head("retired"),
    _head("talk"),
    # Heads that are not a live `high` row: a plain one and a deleted `high` one.
    _head("plain", sensitivity=""),
    _head("deleted", deleted=True),
]
_CHUNKS = [
    _chunk("leftover", 0),
    _chunk("leftover", 1),
    _chunk("both"),
    _chunk("others", 0, agent="b"),
    _chunk("others", 1, user="v"),
    _chunk("shared", 0, agent="b"),
    _chunk("shared", 1),
    _chunk("retired"),
    _chunk("retired", retired=True),
    _chunk("talk", session="s9"),
    _chunk("plain"),
    _chunk("deleted"),
]
_EMBEDDINGS = [_embedding("both"), _embedding("embedded")]

_LISTED = ["both", "leftover", "shared"]
_UNDER_HIGH = ["both", "embedded", "leftover", "shared"]


async def _insert(kept: KeptCH, table: str, rows: list[dict[str, Any]]) -> None:
    cols = ", ".join(rows[0])
    lines = "\n".join(json.dumps(r) for r in rows)
    await kept.execute(
        f"INSERT INTO {table} ({cols}) SELECT {cols} FROM format(JSONEachRow, $${lines}$$)"
    )


@pytest.fixture
async def kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """The seeded tables, which the handlers and the store's default client read."""
    db = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("namespaces"),
        ddl_less_vector_codec("memory_embeddings"),
        ddl_less_vector_codec("memory_chunks"),
        # The entity vector column's codec chain needs both settings at its CREATE.
        "SET enable_quantized_codec = 1",
        "SET allow_suspicious_codecs = 1",
        ddl("entity_vectors"),
        ddl("memory_chunk_sources"),
        ddl("memory_evidence"),
    )
    await _insert(db, "loom.memory", _HEADS)
    # The retired chunk's tombstone is a row of its own, as a retirement writes it.
    await _insert(db, "loom.memory_chunks", [c for c in _CHUNKS if c["tombstoned_at"] is None])
    await _insert(db, "loom.memory_chunks", [c for c in _CHUNKS if c["tombstoned_at"]])
    await _insert(db, "loom.memory_embeddings", _EMBEDDINGS)
    monkeypatch.setattr(handlers, "get_client", lambda: db)
    monkeypatch.setattr(lookups, "_default_client", lambda: db)
    return db


def _keys(rows: list[dict[str, Any]]) -> list[str]:
    return [str(r["memory_key"]) for r in rows]


# --- the invariant -------------------------------------------------------------------


@needs_clickhouse
async def test_the_statement_lists_a_live_high_head_with_a_live_chunk_of_its_own_writer(
    kept: KeptCH,
) -> None:
    """One row a head, whatever number of chunks it has. Another writer's chunk at the
    same key, a retired chunk, a conversation's chunk, a plain head and a deleted `high`
    head list nothing; the embedding invariant lists only the keys with an embedding row."""
    rows = await kept.query_all(integrity.HIGH_WITH_CHUNK_SQL + " ORDER BY memory_key")
    assert _keys(rows) == _LISTED
    assert {(r["agent"], r["user_id"], r["session_id"], int(r["version"])) for r in rows} == {
        ("a", "u", "s1", _VERSION)
    }
    embedded = await kept.query_all(integrity.HIGH_WITH_EMBEDDING_SQL + " ORDER BY memory_key")
    assert _keys(embedded) == ["both", "embedded"]


@needs_clickhouse
async def test_the_counts_and_the_census_slice_read_what_the_statement_lists(
    kept: KeptCH,
) -> None:
    counts = await integrity.integrity_counts(ch=kept)
    assert (counts["high_with_chunk"], counts["high_with_embedding"]) == (3, 2)
    assert await sweep.high_with_chunk_count(org="o", namespace="n", ch=kept) == 3
    assert await sweep.high_with_chunk_count(org="o", namespace="elsewhere", ch=kept) == 0
    params: dict[str, Any] = {"org": "o", "unembedded": ["episodic"]}
    where = key_slices.slice_bounds_where("o", None, None, params)
    sql = integrity_census.slice_sql(where, bounded_below=False, bounded_above=False)
    (walked,) = await kept.query_all(sql, params)
    assert (int(walked["high_with_chunk"]), int(walked["high_with_embedding"])) == (3, 2)
    assert "high_with_chunk" in integrity.GAUGES
    assert "high_with_chunk" in integrity_census.SLICE_COUNTS


class _KeyedReads:
    """`kept`, refusing a statement that reads a table under no condition on the table's
    sort key (`force_primary_key`)."""

    def __init__(self, kept: KeptCH) -> None:
        self.kept = kept

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return await self.kept.query_all(sql, params, settings={"force_primary_key": 1})

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


@needs_clickhouse
async def test_a_scoped_count_reads_each_table_by_its_scope(kept: KeptCH) -> None:
    """The head read and both subqueries of a scoped count name the org, and the namespace
    when one is given, so each of the three table reads is bound by its sort key. The
    count over every org names neither and is refused under the same setting."""
    keyed = _KeyedReads(kept)
    assert await sweep.high_with_chunk_count(org="o", namespace="n", ch=keyed) == 3  # type: ignore[arg-type]
    assert await sweep.high_with_chunk_count(org="o", ch=keyed) == 3  # type: ignore[arg-type]
    assert await sweep.high_with_chunk_count(org="p", ch=keyed) == 0  # type: ignore[arg-type]
    with pytest.raises(AssertionError, match="INDEX_NOT_USED"):
        await sweep.high_with_chunk_count(ch=keyed)  # type: ignore[arg-type]


@needs_clickhouse
async def test_a_scoped_statement_lists_the_rows_of_its_scope_alone(kept: KeptCH) -> None:
    """The same head and chunk under another org and under another namespace are listed by
    the statement over every org and by no statement scoped elsewhere."""
    elsewhere = [{"org": "p"}, {"namespace": "m"}]
    await _insert(kept, "loom.memory", [_head("leftover") | over for over in elsewhere])
    await _insert(kept, "loom.memory_chunks", [_chunk("leftover") | over for over in elsewhere])
    every = await kept.query_all(integrity.HIGH_WITH_CHUNK_SQL)
    assert len(every) == len(_LISTED) + 2
    for scope, listed in (
        ({"org": "o", "namespace": "n"}, _LISTED),
        ({"org": "o", "namespace": "m"}, ["leftover"]),
        ({"org": "p", "namespace": None}, ["leftover"]),
        ({"org": "o", "namespace": None}, sorted([*_LISTED, "leftover"])),
    ):
        params = {"org": scope["org"]} | ({"ns": scope["namespace"]} if scope["namespace"] else {})
        sql = integrity.high_with_chunk_sql(**scope) + " ORDER BY memory_key, namespace"
        rows = await kept.query_all(sql, params, settings={"force_primary_key": 1})
        assert _keys(rows) == listed, scope


def test_the_count_and_the_listing_over_every_org_keep_the_unscoped_statement() -> None:
    """One statement text a scope: the function with no scope gives the constant the five
    counts embed, and a scoped listing embeds the scoped statement, with the parameters
    its own conditions bind."""
    assert integrity.high_with_chunk_sql() == integrity.HIGH_WITH_CHUNK_SQL
    assert "{org:String}" not in integrity.HIGH_WITH_CHUNK_SQL
    assert integrity.HIGH_WITH_CHUNK_SQL in integrity.integrity_counts_sql()
    assert integrity.HIGH_WITH_CHUNK_SQL in sweep_sql.under_high_keys_sql(org=None, namespace=None)
    scoped = integrity.high_with_chunk_sql(org="o", namespace="n")
    assert scoped.count("AND org = {org:String} AND namespace = {ns:String}") == 3
    assert scoped in sweep_sql.under_high_keys_sql(org="o", namespace="n")
    assert integrity.HIGH_WITH_CHUNK_SQL not in sweep_sql.under_high_keys_sql(
        org="o", namespace="n"
    )
    by_org = integrity.high_with_chunk_sql(org="o")
    assert by_org.count("AND org = {org:String}") == 3 and "{ns:String}" not in by_org


# --- the repair ----------------------------------------------------------------------


@needs_clickhouse
async def test_the_repair_lists_each_key_under_a_high_head_once_in_sort_order(
    kept: KeptCH,
) -> None:
    """The keys of both invariants, a key with a chunk and an embedding row once, paged
    after the last key of the page before."""
    first = await kept.query_all(
        sweep_sql.under_high_keys_sql(org="o", namespace="n"), {"org": "o", "ns": "n", "lim": 2}
    )
    assert _keys(first) == _UNDER_HIGH[:2]
    after = {f"after_{col}": first[-1][col] for col in sweep_sql.SORT_KEY}
    rest = await kept.query_all(
        sweep_sql.under_high_keys_sql(org="o", namespace="n", after=sweep_sql.SORT_KEY),
        {"org": "o", "ns": "n", "lim": 2, **after},
    )
    assert _keys(rest) == _UNDER_HIGH[2:]
    assert {int(r["version"]) for r in first + rest} == {_VERSION}


async def _live_chunk_keys(kept: KeptCH) -> list[tuple[str, str, str]]:
    rows = await kept.query_all(
        "SELECT parent_memory_key AS k, agent, user_id FROM loom.memory_chunks FINAL "
        "WHERE tombstoned_at IS NULL ORDER BY k, chunk_index"
    )
    return [(r["k"], r["agent"], r["user_id"]) for r in rows]


@needs_clickhouse
async def test_the_repair_retires_the_chunks_of_a_high_head_with_no_embedding_row(
    kept: KeptCH,
) -> None:
    """The keys are read from the tables, and each key's chunks, entity vectors and
    embedding rows are retired there and its fence row written, by the routine a `high`
    relabel runs. As a `high` write does, it retires the key's chunks of the head's user
    under any agent, so the plain writer's chunk beside a listed head's goes too."""
    result = await sweep.retire_under_high(
        org="o", namespace="n", page_size=2, max_keys=None, ch=kept
    )
    assert (result.retired, result.left, result.errors) == (4, 0, [])
    assert result.embeddings_tombstoned == 2
    # The chunks of the listed heads are gone; every other live chunk stays.
    assert await _live_chunk_keys(kept) == [
        ("deleted", "a", "u"),
        ("others", "b", "u"),
        ("others", "a", "v"),
        ("plain", "a", "u"),
        ("talk", "a", "u"),
    ]
    # No embedding row of a listed key is live, and each key has its fence row: a
    # tombstoned row with no vector at the head's version.
    embeddings = await kept.query_all(
        "SELECT memory_key, embedding_model = 'm' AS seeded, tombstoned_at IS NULL AS live, "
        "embedding_dim, version FROM loom.memory_embeddings FINAL ORDER BY memory_key"
    )
    assert [r["memory_key"] for r in embeddings if r["live"]] == []
    fences = [r for r in embeddings if not r["seeded"]]
    assert [r["memory_key"] for r in fences] == _UNDER_HIGH
    assert {(int(r["embedding_dim"]), int(r["version"])) for r in fences} == {(0, _VERSION)}
    assert await kept.query_all(integrity.HIGH_WITH_CHUNK_SQL) == []
    assert await kept.query_all(integrity.HIGH_WITH_EMBEDDING_SQL) == []
    assert await sweep.high_with_chunk_count(org="o", namespace="n", ch=kept) == 0


@needs_clickhouse
async def test_the_repair_retires_a_chunk_stored_with_the_user_its_head_is_stored_with(
    kept: KeptCH,
) -> None:
    """A head and a chunk both stored with the user `''` are counted, since the statement
    compares the two as stored, and the repair reads the key's chunks by the head's stored
    user, so it retires the chunk and the count reads 0."""
    scope = {"org": "o", "namespace": "m"}
    await _insert(kept, "loom.memory", [_head("unnamed", user="") | {"namespace": "m"}])
    await _insert(kept, "loom.memory_chunks", [_chunk("unnamed", user="") | {"namespace": "m"}])
    assert await sweep.high_with_chunk_count(ch=kept, **scope) == 1
    result = await sweep.retire_under_high(page_size=2, max_keys=None, ch=kept, **scope)
    assert (result.retired, result.left, result.errors) == (1, 0, [])
    assert [c for c in await _live_chunk_keys(kept) if c[0] == "unnamed"] == []
    assert await sweep.high_with_chunk_count(ch=kept, **scope) == 0


# --- the chunk writer ----------------------------------------------------------------


class _Embedder:
    model_name, dim = "m", 2

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [[0.6, 0.8] for _ in texts]


def _long_set(kept: KeptCH, agent: str) -> Any:
    """A long plain value set at the key `sessions` under session `s2`, as the chunk
    writer takes it after the row is in."""
    return set_chunks.write_set_chunks(
        SimpleNamespace(
            org="o",
            namespace="n",
            agent=agent,
            user_id="u",
            session_id="s2",
            memory_key="sessions",
            value="Plain notes about the release plan. " * 60,
        ),
        head=_head("sessions", agent=agent, session="s2", sensitivity=""),
        memory_type="semantic",
        limit=100,
        ch=kept,
        embedder=_Embedder(),
    )


@needs_clickhouse
async def test_a_chunk_writer_keeps_no_chunk_while_its_writer_holds_a_high_head_of_the_key(
    kept: KeptCH,
) -> None:
    """Writer a/u holds the key `high` under session `s1` and sets a long plain value at
    it under `s2`: the chunks it inserts are retired again, so the invariant lists nothing
    for the key. Writer b/u, whose heads of the key are plain, keeps the same value's
    chunks beside a/u's `high` head."""
    assert await _long_set(kept, "a") == 0
    assert [c for c in await _live_chunk_keys(kept) if c[0] == "sessions"] == []
    written = await _long_set(kept, "b")
    assert written > 0
    live = [c for c in await _live_chunk_keys(kept) if c[0] == "sessions"]
    assert live == [("sessions", "b", "u")] * written
    assert _keys(await kept.query_all(integrity.HIGH_WITH_CHUNK_SQL + " ORDER BY memory_key")) == (
        _LISTED
    )


# --- the reads that serve a chunk's text ---------------------------------------------


def _get(key: str, index: int) -> Any:
    return handlers._get_chunk_with_neighbors(
        MemoryGetInput(
            org="o", namespace="n", agent="a", memory_key=f"chunk:memory.set:{key}:{index}"
        )
    )


@needs_clickhouse
async def test_memory_get_answers_a_chunk_under_a_high_head_as_a_missing_chunk(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    audits: list[str] = []

    async def emit(event: str, **_: Any) -> None:
        audits.append(event)

    monkeypatch.setattr("server.observability.audit.emit", emit)
    for index in (0, 1):
        out = await _get("leftover", index)
        assert out.found is False and out.value is None
    # A refusal reads as a chunk that is not there, so it leaves no sensitive-read row.
    assert audits == []


@needs_clickhouse
async def test_memory_get_serves_a_chunk_whose_own_writer_holds_no_high_head(
    kept: KeptCH,
) -> None:
    """A plain key's chunk, and at a key another writer holds a `high` head of, the chunks
    of the writers whose own head is plain."""
    plain = await _get("plain", 0)
    assert plain.found is True and "plain passage 0" in plain.value["content"]
    others = await _get("others", 0)
    assert others.found is True
    assert "others passage 0 of b/u" in others.value["content"]
    assert "others passage 1 of a/v" in others.value["content"]
    assert others.value["neighbor_count"] == 1


@needs_clickhouse
async def test_memory_get_stitches_no_neighbour_under_a_high_head_into_a_passage(
    kept: KeptCH,
) -> None:
    """Chunk 0 of the key is a writer's whose head is plain, and chunk 1 beside it is the
    writer's whose head is `high`: the first is served alone, the second is not served."""
    served = await _get("shared", 0)
    assert served.found is True
    assert "shared passage 0 of b/u" in served.value["content"]
    assert "shared passage 1" not in served.value["content"]
    assert served.value["neighbor_count"] == 0
    held = await _get("shared", 1)
    assert held.found is False and held.value is None


class _HeadsUnread:
    """`kept`, with the read of the writers' `high` heads failing."""

    def __init__(self, kept: KeptCH) -> None:
        self.kept = kept

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        if "sensitivity = 'high'" in sql:
            raise RuntimeError("the heads were not read")
        return await self.kept.query_all(sql, params, **kw)


@needs_clickhouse
async def test_memory_get_of_a_long_values_chunk_fails_when_its_writers_heads_are_not_read(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chunk read found the row and the head read failed: the op raises, for a chunk
    whose writer's head is plain as for one under a `high` head, and answers no text."""
    monkeypatch.setattr(handlers, "get_client", lambda: _HeadsUnread(kept))
    for key in ("plain", "leftover"):
        with pytest.raises(RuntimeError, match="the heads were not read"):
            await _get(key, 0)
    # A conversation's chunk has no head to read, and is served.
    talk = await handlers._get_chunk_with_neighbors(
        MemoryGetInput(org="o", namespace="n", agent="a", memory_key="chunk:s9:0")
    )
    assert talk.found is True and "talk passage 0" in talk.value["content"]


def _lookup(**over: Any) -> Any:
    return identifiers._plain_chunks(
        memory_repo.find_chunks_by_identifier,
        limit=20,
        org="o",
        namespace="n",
        identifiers=[_NAMED],
        agent="*",
        user_id=None,
        session_id=None,
        session_ids=[],
        run_id=None,
        **over,
    )


@needs_clickhouse
async def test_the_ask_identifier_lookup_drops_the_chunks_under_a_high_head(
    kept: KeptCH,
) -> None:
    rows = await _lookup()
    assert sorted(r["memory_key"] for r in rows) == [
        "chunk:memory.set:deleted:0",
        "chunk:memory.set:others:0",
        "chunk:memory.set:others:1",
        "chunk:memory.set:plain:0",
        "chunk:memory.set:shared:0",
        "chunk:s9:0",
    ]


def _digest(session: str) -> dict[str, Any]:
    """The digest of `session`, which dates its chunks on the day the question names."""
    return {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": session,
        "summary_text": "notes",
        "embedding_model": "m",
        "valid_at": "2024-05-02 00:00:00",
    }


@needs_clickhouse
async def test_the_ask_mention_window_lookup_drops_the_chunks_under_a_high_head(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lookup by the date of a chunk's session reads the chunks of three dated
    sessions: the long value's under a `high` head of its writer is dropped, the one under
    a plain head and the conversation's are kept."""
    from server.memory.api.models_search import MemorySearchInput

    def no_embedder() -> Any:
        raise RuntimeError("no embedder")

    kept.create(ddl_less_vector_codec("session_summaries"))
    sessions = ["memory.set:leftover", "memory.set:plain", "s9"]
    await _insert(kept, "loom.session_summaries", [_digest(s) for s in sessions])
    monkeypatch.setattr(identifiers, "is_mention_time_question", lambda q: True)
    monkeypatch.setattr("server.embedding.get_embedder", no_embedder)
    question = "what did I say on 2024-05-02?"
    asked = MemorySearchInput(
        org="o", namespace="n", agent="a", query=question, observation_date="2024-05-10"
    )
    hits = await identifiers._mention_window_chunks(asked, question, [])
    assert sorted(h.memory_key for h in hits) == ["chunk:memory.set:plain:0", "chunk:s9:0"]
    assert not any("leftover" in h.content_excerpt for h in hits)


class _Recorded:
    """Records each statement and answers it with `rows`."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return self.rows


def _hit(key: str, session: str, *, agent: str = "a", user: str = "u") -> dict[str, Any]:
    return {
        "memory_key": f"chunk:{session}:0",
        "namespace": "n",
        "parent_memory_key": key,
        "agent": agent,
        "user_id": user,
    }


async def test_the_head_read_is_one_statement_over_the_long_value_chunks_of_a_call() -> None:
    """Two long values' chunks are read in one statement bound to their writers, each
    once; a conversation's chunk and one that names no parent key are not read."""
    rows = [
        _hit("k1", "memory.set:k1"),
        _hit("k1", "memory.set:k1"),
        _hit("k2", "memory.set:k2", agent="b"),
        _hit("k3", "s9"),
        _hit("", "memory.set:"),
    ]
    ch = _Recorded([{"namespace": "n", "agent": "b", "user_id": "u", "memory_key": "k2"}])
    kept_rows = await lookups.without_chunks_under_high(rows, org="o", namespace="n", ch=ch)
    assert [r["parent_memory_key"] for r in kept_rows] == ["k1", "k1", "k3", ""]
    ((sql, params),) = ch.sent
    assert "FROM loom.memory FINAL" in sql and "sensitivity = 'high'" in sql
    assert params["org"] == "o"
    assert params["writers"] == [("n", "a", "u", "k1"), ("n", "b", "u", "k2")]


async def test_no_head_is_read_for_a_call_without_a_long_values_chunk() -> None:
    ch = _Recorded()
    rows = [_hit("k3", "s9"), _hit("", "s9")]
    assert await lookups.without_chunks_under_high(rows, org="o", namespace="n", ch=ch) == rows
    assert await lookups.without_chunks_under_high([], org="o", namespace="n", ch=ch) == []
    assert ch.sent == []


async def test_a_long_values_chunk_that_names_no_writer_fails_the_read() -> None:
    """A chunk read that selects no writer serves no long value's chunk: the read raises."""
    row = {"memory_key": "chunk:memory.set:k1:0", "namespace": "n", "parent_memory_key": "k1"}
    with pytest.raises(KeyError):
        await lookups.without_chunks_under_high([row], org="o", namespace="n", ch=_Recorded())


async def test_a_chunk_row_that_names_no_parent_key_or_chunk_key_fails_the_read() -> None:
    """A chunk read that selects no parent key, or no chunk key where no session is given,
    raises as one that selects no writer does: none of its rows passes as another chunk."""
    writer = {"namespace": "n", "agent": "a", "user_id": "u"}
    no_parent = writer | {"memory_key": "chunk:memory.set:k1:0"}
    no_chunk_key = writer | {"parent_memory_key": "k1"}
    for row in (no_parent, no_chunk_key):
        with pytest.raises(KeyError):
            await lookups.without_chunks_under_high([row], org="o", namespace="n", ch=_Recorded())
    # With the session every row was read in, the chunk key is not read.
    ch = _Recorded()
    read_in = {"org": "o", "namespace": "n", "session_id": "memory.set:k1"}
    assert await lookups.without_chunks_under_high([no_chunk_key], ch=ch, **read_in) == [
        no_chunk_key
    ]
    assert [params["writers"] for _sql, params in ch.sent] == [[("n", "a", "u", "k1")]]


async def test_under_the_postgres_authority_the_heads_are_read_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[str, list[Any]]] = []

    async def high_writers(org: str, writers: Any) -> set[Any]:
        asked.append((org, list(writers)))
        return {("n", "a", "u", "k1")}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "high_writers", high_writers)
    ch = _Recorded()
    rows = [_hit("k1", "memory.set:k1"), _hit("k2", "memory.set:k2")]
    kept_rows = await lookups.without_chunks_under_high(rows, org="o", namespace="n", ch=ch)
    assert [r["parent_memory_key"] for r in kept_rows] == ["k2"]
    assert asked == [("o", [("n", "a", "u", "k1"), ("n", "a", "u", "k2")])]
    assert ch.sent == []


async def test_a_chunk_writers_check_reads_its_writers_heads_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One statement bound to the one writer, under the namespace's name alone, and under
    the Postgres authority the authority's heads."""
    writer = ("n", "a", "u", "k1")
    ch = _Recorded([{"namespace": "n", "agent": "a", "user_id": "u", "memory_key": "k1"}])
    assert await lookups.holds_high_head("o", writer, ch=ch) is True
    ((sql, params),) = ch.sent
    assert sql.rstrip().endswith("SETTINGS select_sequential_consistency = 1")
    assert (params["writers"], params["lk_n"]) == ([writer], ["n"])
    assert await lookups.holds_high_head("o", writer, ch=_Recorded()) is False

    asked: list[tuple[str, list[Any]]] = []

    async def high_writers(org: str, writers: Any) -> set[Any]:
        asked.append((org, list(writers)))
        return set()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "high_writers", high_writers)
    held = _Recorded()
    assert await lookups.holds_high_head("o", writer, ch=held) is False
    assert (asked, held.sent) == ([("o", [writer])], [])


async def test_the_authority_read_names_the_live_high_heads_of_the_writers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        calls.append((sql, args))
        return [{"namespace": "n", "agent": "a", "user_id": "u", "memory_key": "k1"}]

    monkeypatch.setattr(pg, "fetch", fetch)
    writers = [("n", "a", "u", "k1"), ("n", "b", "u", "k2"), ("n", "a", "u", "bad\x00key")]
    assert await pg_memory.high_writers("o", writers) == {("n", "a", "u", "k1")}
    ((sql, args),) = calls
    # A key Postgres cannot store holds no head there and is not sent.
    assert args == ("o", ["n", "n"], ["a", "b"], ["u", "u"], ["k1", "k2"])
    assert "c.row->>'sensitivity' = 'high'" in sql
    assert "c.row->>'tombstoned_at' IS NULL" in sql
    assert await pg_memory.high_writers("o", []) == set()
    assert len(calls) == 1
