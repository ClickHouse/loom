"""The counts of vectors of a build's width, run on clickhouse-local against the tables as
schemas/schema.sql has them, read each array's size and not its values.

Each count reads its table under FINAL, where ClickHouse 26.11 and older do not rewrite
`length(arr)` to the array's `size0` subcolumn: a count that tests the width with
`length()` reads and decodes every vector it passes there. These fail when a count names
`length()` of a vector column, when it reads a tenth of the vectors' bytes or more, in
compact or in wide parts, or when it answers other than the seed says. A binary of 26.12
or later rewrites `length()` under FINAL too, so there only the statement's text tells.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.core.vectors.index.class_store import graph_rows_sql, missing_sql
from server.core.vectors.index.domain import SOURCE_SETTINGS
from server.knowledge.store import catalog
from server.memory.store import chunk_vector_index, integrity, vector_copy, vector_index
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run, summarized

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

WIDTH = 3072
# The rows of each base table, by key number: live heads of the model at the build's
# width; stubs, of width 0 with the zero placeholder an insert pads an empty vector to;
# heads of another model; tombstoned heads. The first REWRITTEN keys also hold an older
# version, written in an insert of its own, which FINAL leaves out.
HEADS, STUBS, OTHER_MODEL, TOMBSTONED = 1000, 200, 100, 100
REWRITTEN = 200
# The memory heads below KEYED carry a key vector of the build's width too.
KEYED = 500
# code_summaries also holds module cards and file cards without a summary, which no
# graph holds.
MODULES, UNSUMMARIZED = 100, 100


def _within(lo: int, n: int) -> str:
    return f"number >= {lo} AND number < {lo + n}"


_STUB = _within(HEADS, STUBS)
_OTHER = _within(HEADS + STUBS, OTHER_MODEL)
_DEAD = _within(HEADS + STUBS + OTHER_MODEL, TOMBSTONED)
ROWS = HEADS + STUBS + OTHER_MODEL + TOMBSTONED

_ZEROS = f"arrayWithConstant({WIDTH}, toBFloat16(0))"
_FULL = f"arrayMap(j -> toBFloat16(((number + j) % 97 + 1) / 97), range({WIDTH}))"
_MODEL = f"if({_OTHER}, 'other', 'm')"
_DIM = f"if({_STUB}, 0, {WIDTH})"
_VECTOR = f"if({_STUB}, {_ZEROS}, {_FULL})"
_TOMBSTONED_AT = f"if({_DEAD}, toDateTime('2026-01-02 00:00:00'), NULL)"
# The older version of a key: a head of the model at the build's width.
_OLDER = {"model": "'m'", "dim": str(WIDTH), "vector": _FULL, "tombstoned_at": "NULL"}
_NEWER = {"model": _MODEL, "dim": _DIM, "vector": _VECTOR, "tombstoned_at": _TOMBSTONED_AT}


def _code_chunks(rows: int, version: int, v: dict[str, str]) -> str:
    return (
        "INSERT INTO loom.code_chunks (org, namespace, embedding_model, path, chunk_id, "
        "content, embedding, embedding_dim, tombstoned_at, version) "
        f"SELECT 'o', 'n', {v['model']}, concat('p', toString(number)), "
        "toUUID('00000000-0000-0000-0000-000000000001'), 'text', "
        f"{v['vector']}, {v['dim']}, {v['tombstoned_at']}, {version} FROM numbers({rows})"
    )


def _code_summaries(rows: int, version: int, v: dict[str, str]) -> str:
    return (
        "INSERT INTO loom.code_summaries (org, namespace, embedding_model, scope_type, "
        "scope_path, summary, embedding, embedding_dim, tombstoned_at, version) "
        f"SELECT 'o', 'n', {v['model']}, if({_within(ROWS, MODULES)}, 'module', 'file'), "
        "concat('p', toString(number)), "
        f"if({_within(ROWS + MODULES, UNSUMMARIZED)}, '', 'a file'), {v['vector']}, "
        f"{v['dim']}, {v['tombstoned_at']}, {version} FROM numbers({rows})"
    )


def _memory_embeddings(rows: int, version: int, v: dict[str, str]) -> str:
    keyed = f"number < {KEYED}"
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_type, scope, content_excerpt, embedding_model, embedding_dim, "
        "embedding, memory_key_embedding, memory_key_embedding_dim, tombstoned_at, "
        "created_at, version, label_set_id) "
        "SELECT 'o', 'n', 'a', '-', '-', concat('k', toString(number)), 'semantic', 'shared', "
        f"'a fact', {v['model']}, {v['dim']}, {v['vector']}, if({keyed}, {_FULL}, {_ZEROS}), "
        f"if({keyed}, {WIDTH}, 0), {v['tombstoned_at']}, toDateTime('2026-01-01 00:00:00'), "
        f"{version}, number % 2 FROM numbers({rows})"
    )


def _memory_chunks(rows: int, version: int, v: dict[str, str]) -> str:
    # The table keeps the newest row by `created_at`, inside its month's partition.
    return (
        "INSERT INTO loom.memory_chunks (org, namespace, agent, session_id, chunk_index, "
        "content_sha256, content, embedding, embedding_model, embedding_dim, created_at, "
        "tombstoned_at) "
        f"SELECT 'o', 'n', 'a', 's', number, leftPad('a', 64, '0'), 'text', {v['vector']}, "
        f"{v['model']}, {v['dim']}, toDateTime('2026-01-01 00:00:00') + {version}, "
        f"{v['tombstoned_at']} FROM numbers({rows})"
    )


# The catalog's cards: each holds a vector of the build's width, and the REWRITTEN older
# versions one of half of it; the REMOVED after them are tombstones without a vector.
REMOVED = 100


def _catalog_cards() -> list[str]:
    insert = (
        "INSERT INTO loom.knowledge_catalog_index (org, namespace, card_type, card_key, "
        "embedding, removed, version) SELECT 'o', 'n', 'source', concat('c', toString(number)), "
    )
    return [
        f"{insert}arrayMap(j -> toBFloat16(0.5), range({WIDTH // 2})), false, 1 "
        f"FROM numbers({REWRITTEN})",
        f"{insert}if(number < {HEADS}, {_FULL}, []), number >= {HEADS}, 2 "
        f"FROM numbers({HEADS + REMOVED})",
    ]


_BASES = {
    "code_chunks": (_code_chunks, ROWS),
    "code_summaries": (_code_summaries, ROWS + MODULES + UNSUMMARIZED),
    "memory_embeddings": (_memory_embeddings, ROWS),
    "memory_chunks": (_memory_chunks, ROWS),
}
# The tables a count reads beside its base table: they stay empty, so every head is
# missing from its index and its copy.
_EMPTY = (
    "code_hnsw",
    "memory_chunk_vectors",
    "memory_chunk_ivf",
    "memory_vectors",
    "memory_ivf",
    "memory",
)
TABLES = (*_BASES, "knowledge_catalog_index", *_EMPTY)
_VECTORS = (
    ("code_chunks", "embedding"),
    ("code_summaries", "embedding"),
    ("memory_embeddings", "embedding"),
    ("memory_embeddings", "memory_key_embedding"),
    ("memory_chunks", "embedding"),
    ("knowledge_catalog_index", "embedding"),
)


# The setting the tables' coded vector columns are created under.
CODEC_ON = {"enable_quantized_codec": 1}


def seed(wide_from_bytes: int) -> list[str]:
    """The statements that create the tables, their parts wide from `wide_from_bytes`, and
    write the rows above: the older versions first, in inserts of their own. They run
    under `CODEC_ON`."""
    statements = [ddl(t) for t in TABLES]
    statements += [
        f"ALTER TABLE loom.{t} MODIFY SETTING min_bytes_for_wide_part = {wide_from_bytes}"
        for t in (*_BASES, "knowledge_catalog_index")
    ]
    statements += [rows(REWRITTEN, 1, _OLDER) for rows, _ in _BASES.values()]
    statements += [rows(n, 2, _NEWER) for rows, n in _BASES.values()]
    return statements + _catalog_cards()


def vector_bytes_sql() -> str:
    """The bytes of each vector column above, every stored version's, by `table.column`."""
    sums = ", ".join(
        f"(SELECT sum(length({c})) * 2 FROM loom.{t}) AS `{t}.{c}`" for t, c in _VECTORS
    )
    return f"SELECT {sums}"


# Part types: each statement runs on parts of both.
_WIDE_FROM = {"compact": 2**40, "wide": 0}


@pytest.fixture(scope="module", params=sorted(_WIDE_FROM))
def seeded(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, dict[str, int]]:
    """The seeded tables kept under a path, and the bytes of their vectors."""
    path = tmp_path_factory.mktemp(f"vector-counts-{request.param}")
    run(seed(_WIDE_FROM[request.param]), "SELECT 1", path=path, settings=CODEC_ON)
    parts = run(
        [],
        "SELECT DISTINCT part_type FROM system.parts WHERE database = 'loom' AND active",
        path=path,
    )
    assert [p["part_type"] for p in parts] == [request.param.capitalize()]
    (vectors,) = run([], vector_bytes_sql(), path=path)
    return path, {k: int(v) for k, v in vectors.items()}


_OF = {"org": "o", "ns": "n", "model": "m"}
_BUILD = {**_OF, "dim": WIDTH}
_CHUNK_RANGE = {
    "after": chunk_vector_index.parse_cursor(""),
    "upto": chunk_vector_index.parse_cursor('["~", 0, ""]'),
}
_FACT_RANGE = {
    "after": vector_index.parse_cursor(""),
    "upto": vector_index.parse_cursor('["~", "", "", "", ""]'),
}
_SCOPE = {"scope": "shared"}


class _Sent:
    """A client that keeps the statement it is sent and answers no row."""

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[Any]:
        self.sent = sql, dict(params or {})
        return []


async def _catalog_read() -> tuple[str, dict[str, Any]]:
    ch = _Sent()
    await catalog.read_index("o", "n", ch=ch)  # type: ignore[arg-type]
    return ch.sent


# The heads of each build's model and width that one head a key leaves: the code class
# counts the file cards with a summary beside the chunks, and a memory head of a key
# vector of that width gives a key row too.
_KEY_ROWS = {0: KEYED // 2, 1: KEYED // 2}
_HALVES = {0: HEADS // 2, 1: HEADS // 2}
_MEMORY_ROWS = HEADS + KEYED

# Each count: its statement, parameters and settings, the vector columns its WHERE
# names, and the rows it answers.
COUNTS: dict[str, tuple[str, dict[str, Any], dict[str, Any], tuple[str, ...], list[Any]]] = {
    "class graph rows": (
        graph_rows_sql("code"),
        _BUILD,
        SOURCE_SETTINGS,
        ("code_chunks.embedding", "code_summaries.embedding"),
        [{"n": 2 * HEADS}],
    ),
    "class missing": (
        missing_sql("code_chunks", "loom.code_hnsw", False, False),
        _BUILD,
        SOURCE_SETTINGS,
        ("code_chunks.embedding",),
        [{"n": HEADS}],
    ),
    "memory chunk graph rows": (
        chunk_vector_index.GRAPH_ROWS,
        _BUILD,
        SOURCE_SETTINGS,
        ("memory_chunks.embedding",),
        [{"n": HEADS}],
    ),
    "memory chunk missing": (
        chunk_vector_index.MISSING,
        {**_BUILD, **_CHUNK_RANGE},
        SOURCE_SETTINGS,
        ("memory_chunks.embedding",),
        [{"n": HEADS}],
    ),
    "memory graph rows": (
        vector_index.GRAPH_ROWS,
        {**_BUILD, **_SCOPE},
        SOURCE_SETTINGS,
        ("memory_embeddings.embedding", "memory_embeddings.memory_key_embedding"),
        [{"n": _MEMORY_ROWS}],
    ),
    "memory missing": (
        vector_index.MISSING,
        {**_BUILD, **_SCOPE, **_FACT_RANGE},
        SOURCE_SETTINGS,
        ("memory_embeddings.embedding", "memory_embeddings.memory_key_embedding"),
        [{"n": _MEMORY_ROWS}],
    ),
    "memory copy missing": (
        vector_copy.FACTS.missing,
        {**_OF, **_FACT_RANGE},
        SOURCE_SETTINGS,
        ("memory_embeddings.embedding", "memory_embeddings.memory_key_embedding"),
        [{"n": _MEMORY_ROWS}],
    ),
    "memory chunk copy missing": (
        vector_copy.CHUNKS.missing,
        {**_OF, **_CHUNK_RANGE},
        SOURCE_SETTINGS,
        ("memory_chunks.embedding",),
        [{"n": HEADS}],
    ),
    "memory copy set rows": (
        vector_copy.SET_SOURCE_ROWS + " ORDER BY set_id",
        _OF,
        SOURCE_SETTINGS,
        ("memory_embeddings.embedding", "memory_embeddings.memory_key_embedding"),
        [{"set_id": s, "n": _HALVES[s] + _KEY_ROWS[s]} for s in (0, 1)],
    ),
    "integrity counts": (
        integrity.integrity_counts_sql(),
        {},
        {},
        ("memory_embeddings.embedding",),
        # Every stub is a dim-0 row with the placeholder's vector.
        [
            {
                "dim0_with_vector": STUBS,
                "tombstone_status_drift": 0,
                "active_past_valid_to": 0,
                "high_with_embedding": 0,
            }
        ],
    ),
}


def _numbers(rows: list[dict[str, Any]]) -> list[dict[str, int]]:
    return [{k: int(v) for k, v in r.items()} for r in rows]


def _named_by_size(sql: str, columns: tuple[str, ...]) -> bool:
    """Whether `sql` tests each vector column of `columns` by its size subcolumn alone."""
    names = {column.split(".")[1] for column in columns}
    return all(f"length({c})" not in sql and f"{c}.size0" in sql for c in names)


@pytest.mark.parametrize("name", sorted(COUNTS))
def test_a_vector_count_names_the_size_subcolumn(name: str) -> None:
    sql, _, _, columns, _ = COUNTS[name]
    assert _named_by_size(sql, columns)


@pytest.mark.parametrize("name", sorted(COUNTS))
def test_a_vector_count_reads_the_sizes_not_the_vectors(
    seeded: tuple[Path, dict[str, int]], name: str
) -> None:
    path, vectors = seeded
    sql, params, settings, columns, _ = COUNTS[name]
    _, summary = summarized([], sql, params, path=path, settings=settings)
    held = sum(vectors[c] for c in columns)
    assert summary["read_bytes"] < held / 10, (summary, held)


@pytest.mark.parametrize("name", sorted(COUNTS))
def test_a_vector_count_answers_as_before(seeded: tuple[Path, dict[str, int]], name: str) -> None:
    path, _ = seeded
    sql, params, settings, _, answer = COUNTS[name]
    rows, _ = summarized([], sql, params, path=path, settings=settings)
    assert _numbers(rows) == answer


async def test_the_catalog_index_read_reads_the_sizes_not_the_vectors(
    seeded: tuple[Path, dict[str, int]],
) -> None:
    path, vectors = seeded
    sql, params = await _catalog_read()
    assert _named_by_size(sql, ("knowledge_catalog_index.embedding",))
    _, summary = summarized([], sql, params, path=path)
    held = vectors["knowledge_catalog_index.embedding"]
    assert summary["read_bytes"] < held / 10, (summary, held)


async def test_the_catalog_index_read_answers_each_cards_width(
    seeded: tuple[Path, dict[str, int]],
) -> None:
    """Each card's width is its newest row's: the older rows' half width is left out."""
    path, _ = seeded
    entries, marked = await catalog.read_index("o", "n", ch=KeptCH(path))
    widths = {key: entry.dim for (_, key), entry in entries.items()}
    assert widths == {f"c{i}": WIDTH if i < HEADS else 0 for i in range(HEADS + REMOVED)}
    assert not marked
