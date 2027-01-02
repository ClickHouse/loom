"""The counts of vectors of a build's width read each array's size and not its values, and
answer as before.

Each count reads its table under FINAL, where ClickHouse 26.11 and older do not rewrite
`length(arr)` to the array's `size0` subcolumn: a count that tests the width with
`length()` reads and decodes every vector it passes there. A binary of 26.12 or later
rewrites `length()` under FINAL too, so there only the statement's text tells, which the
`names_the_size_subcolumn` cases check without a binary. On clickhouse-local, the other
cases fail when a count reads a tenth of the vectors' bytes or more, in compact or in wide
parts of the tables as schemas/schema.sql has them, or when it answers other than the seed
says on plain columns, which also hold vectors not of their row's width.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from server.core.vectors.index.class_store import graph_rows_sql, missing_sql
from server.core.vectors.index.domain import SOURCE_SETTINGS
from server.knowledge.store import catalog
from server.memory.store import chunk_vector_index, integrity, vector_copy, vector_index
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    KeptCH,
    ddl,
    ddl_less_vector_codec,
    run,
    summarized,
)

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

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
# Plain columns also hold, after those rows, live heads of the model, by key number % 3:
# an empty vector or a half-width one at the build's width, and a stub at width 0
# holding [], there to pin integrity's `size0 > 0` and the copies' `embedding_dim > 0`.
# No count takes them. A coded column refuses them.
MISFITS = 300


def _within(lo: int, n: int) -> str:
    return f"number >= {lo} AND number < {lo + n}"


_STUB = _within(HEADS, STUBS)
_OTHER = _within(HEADS + STUBS, OTHER_MODEL)
_DEAD = _within(HEADS + STUBS + OTHER_MODEL, TOMBSTONED)
_ROWS = HEADS + STUBS + OTHER_MODEL + TOMBSTONED
_FIRST_MISFIT = _ROWS + MODULES + UNSUMMARIZED

_ZEROS = f"arrayWithConstant({WIDTH}, toBFloat16(0))"
_FULL = f"arrayMap(j -> toBFloat16(((number + j) % 97 + 1) / 97), range({WIDTH}))"
_HALF = f"arrayWithConstant({WIDTH // 2}, toBFloat16(0.5))"
_KEYS = {
    "key": f"if(number < {KEYED}, {_FULL}, {_ZEROS})",
    "key_dim": f"if(number < {KEYED}, {WIDTH}, 0)",
}
# The older version of a key: a head of the model at the build's width.
_OLDER = {"model": "'m'", "dim": str(WIDTH), "vector": _FULL, "tombstoned_at": "NULL", **_KEYS}
_NEWER = {
    "model": f"if({_OTHER}, 'other', 'm')",
    "dim": f"if({_STUB}, 0, {WIDTH})",
    "vector": f"if({_STUB}, {_ZEROS}, {_FULL})",
    "tombstoned_at": f"if({_DEAD}, toDateTime('2026-01-02 00:00:00'), NULL)",
    **_KEYS,
}
# On plain columns the memory heads from KEYED on carry, by key number % 3, an empty or
# a half-width key vector at the build's key width, or the coded shape of no key vector:
# the zero placeholder at width 0, which only the `memory_key_embedding_dim` term leaves
# out. No count takes a key row of them.
_PLAIN_KEYS = {
    "key": (
        f"multiIf(number < {KEYED}, {_FULL}, number % 3 = 0, [], number % 3 = 1, {_HALF}, {_ZEROS})"
    ),
    "key_dim": f"if(number >= {KEYED} AND number % 3 = 2, 0, {WIDTH})",
}
_MISFIT = {
    "model": "'m'",
    "dim": f"if(number % 3 = 2, 0, {WIDTH})",
    "vector": f"if(number % 3 = 1, {_HALF}, [])",
    "tombstoned_at": "NULL",
    "key": "[]",
    "key_dim": "0",
}


def _code_chunks(rows: int, version: int, v: dict[str, str], start: int = 0) -> str:
    return (
        "INSERT INTO loom.code_chunks (org, namespace, embedding_model, path, chunk_id, "
        "content, embedding, embedding_dim, tombstoned_at, version) "
        f"SELECT 'o', 'n', {v['model']}, concat('p', toString(number)), "
        "toUUID('00000000-0000-0000-0000-000000000001'), 'text', "
        f"{v['vector']}, {v['dim']}, {v['tombstoned_at']}, {version} "
        f"FROM numbers({start}, {rows})"
    )


def _code_summaries(rows: int, version: int, v: dict[str, str], start: int = 0) -> str:
    return (
        "INSERT INTO loom.code_summaries (org, namespace, embedding_model, scope_type, "
        "scope_path, summary, embedding, embedding_dim, tombstoned_at, version) "
        f"SELECT 'o', 'n', {v['model']}, if({_within(_ROWS, MODULES)}, 'module', 'file'), "
        "concat('p', toString(number)), "
        f"if({_within(_ROWS + MODULES, UNSUMMARIZED)}, '', 'a file'), {v['vector']}, "
        f"{v['dim']}, {v['tombstoned_at']}, {version} FROM numbers({start}, {rows})"
    )


def _memory_embeddings(rows: int, version: int, v: dict[str, str], start: int = 0) -> str:
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_type, scope, content_excerpt, embedding_model, embedding_dim, "
        "embedding, memory_key_embedding, memory_key_embedding_dim, tombstoned_at, "
        "created_at, version, label_set_id) "
        "SELECT 'o', 'n', 'a', '-', '-', concat('k', toString(number)), 'semantic', 'shared', "
        f"'a fact', {v['model']}, {v['dim']}, {v['vector']}, {v['key']}, {v['key_dim']}, "
        f"{v['tombstoned_at']}, toDateTime('2026-01-01 00:00:00'), {version}, number % 2 "
        f"FROM numbers({start}, {rows})"
    )


def _memory_chunks(rows: int, version: int, v: dict[str, str], start: int = 0) -> str:
    # The table keeps the newest row by `created_at`, inside its month's partition.
    return (
        "INSERT INTO loom.memory_chunks (org, namespace, agent, session_id, chunk_index, "
        "content_sha256, content, embedding, embedding_model, embedding_dim, created_at, "
        "tombstoned_at) "
        f"SELECT 'o', 'n', 'a', 's', number, leftPad('a', 64, '0'), 'text', {v['vector']}, "
        f"{v['model']}, {v['dim']}, toDateTime('2026-01-01 00:00:00') + {version}, "
        f"{v['tombstoned_at']} FROM numbers({start}, {rows})"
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
        f"{insert}{_HALF}, false, 1 FROM numbers({REWRITTEN})",
        f"{insert}if(number < {HEADS}, {_FULL}, []), number >= {HEADS}, 2 "
        f"FROM numbers({HEADS + REMOVED})",
    ]


_BASES = {
    "code_chunks": (_code_chunks, _ROWS),
    "code_summaries": (_code_summaries, _ROWS + MODULES + UNSUMMARIZED),
    "memory_embeddings": (_memory_embeddings, _ROWS),
    "memory_chunks": (_memory_chunks, _ROWS),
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
_TABLES = (*_BASES, "knowledge_catalog_index", *_EMPTY)
_VECTORS = (
    ("code_chunks", "embedding"),
    ("code_summaries", "embedding"),
    ("memory_embeddings", "embedding"),
    ("memory_embeddings", "memory_key_embedding"),
    ("memory_chunks", "embedding"),
    ("knowledge_catalog_index", "embedding"),
)
_CATALOG_VECTOR = ("knowledge_catalog_index.embedding",)


def _seed(wide_from_bytes: int, *, plain: bool = False) -> list[str]:
    """The statements that create the tables, their parts wide from `wide_from_bytes`, and
    write the rows above: the older versions first, in inserts of their own. `plain`
    creates the vector columns without their codec and writes the misfits too. They run
    under `enable_quantized_codec = 1`."""
    create = ddl_less_vector_codec if plain else ddl
    newer = {**_NEWER, **_PLAIN_KEYS} if plain else _NEWER
    statements = [create(t) for t in _TABLES]
    statements += [
        f"ALTER TABLE loom.{t} MODIFY SETTING min_bytes_for_wide_part = {wide_from_bytes}"
        for t in (*_BASES, "knowledge_catalog_index")
    ]
    statements += [rows(REWRITTEN, 1, _OLDER) for rows, _ in _BASES.values()]
    statements += [rows(n, 2, newer) for rows, n in _BASES.values()]
    if plain:
        statements += [rows(MISFITS, 2, _MISFIT, _FIRST_MISFIT) for rows, _ in _BASES.values()]
    return statements + _catalog_cards()


def _vector_bytes_sql() -> str:
    """The bytes of each vector column above, every stored version's, by `table.column`."""
    sums = ", ".join(
        f"(SELECT sum(length({c})) * 2 FROM loom.{t}) AS `{t}.{c}`" for t, c in _VECTORS
    )
    return f"SELECT {sums}"


def _seeded(path: Path, statements: list[str]) -> Path:
    run(statements, "SELECT 1", path=path, settings={"enable_quantized_codec": 1})
    return path


# Part types: each statement reads parts of both.
_WIDE_FROM = {"compact": 2**40, "wide": 0}


@pytest.fixture(scope="module", params=sorted(_WIDE_FROM))
def coded(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, dict[str, int]]:
    """The tables as schema.sql has them, kept under a path, and the bytes of their
    vectors."""
    path = _seeded(
        tmp_path_factory.mktemp(f"vector-counts-{request.param}"),
        _seed(_WIDE_FROM[request.param]),
    )
    parts = run(
        [],
        "SELECT DISTINCT part_type FROM system.parts WHERE database = 'loom' AND active",
        path=path,
    )
    assert [p["part_type"] for p in parts] == [request.param.capitalize()]
    (vectors,) = run([], _vector_bytes_sql(), path=path)
    return path, {k: int(v) for k, v in vectors.items()}


@pytest.fixture(scope="module")
def plain(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The tables with plain vector columns, the misfits included, kept under a path. An
    answer does not depend on the part type."""
    return _seeded(
        tmp_path_factory.mktemp("vector-counts-plain"),
        _seed(_WIDE_FROM["compact"], plain=True),
    )


class Count(NamedTuple):
    """A count: its statement, parameters and settings, the vector columns its WHERE
    names, as `table.column`, and the rows it answers."""

    sql: str
    params: dict[str, Any]
    settings: dict[str, Any]
    columns: tuple[str, ...]
    answer: list[dict[str, int]]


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
_CODE_VECTORS = ("code_chunks.embedding", "code_summaries.embedding")
_CHUNK_VECTORS = ("memory_chunks.embedding",)
_FACT_VECTORS = ("memory_embeddings.embedding", "memory_embeddings.memory_key_embedding")
# A memory head of a key vector of the build's width gives a key row too, and the label
# sets alternate by key, so each holds half of both.
_MEMORY_ROWS = HEADS + KEYED

_COUNTS = {
    # The code class counts the file cards with a summary beside the chunks.
    "class graph rows": Count(
        graph_rows_sql("code"), _BUILD, SOURCE_SETTINGS, _CODE_VECTORS, [{"n": 2 * HEADS}]
    ),
    "class missing": Count(
        missing_sql("code_chunks", "loom.code_hnsw", False, False),
        _BUILD,
        SOURCE_SETTINGS,
        ("code_chunks.embedding",),
        [{"n": HEADS}],
    ),
    "memory chunk graph rows": Count(
        chunk_vector_index.GRAPH_ROWS, _BUILD, SOURCE_SETTINGS, _CHUNK_VECTORS, [{"n": HEADS}]
    ),
    "memory chunk missing": Count(
        chunk_vector_index.MISSING,
        {**_BUILD, **_CHUNK_RANGE},
        SOURCE_SETTINGS,
        _CHUNK_VECTORS,
        [{"n": HEADS}],
    ),
    "memory graph rows": Count(
        vector_index.GRAPH_ROWS,
        {**_BUILD, **_SCOPE},
        SOURCE_SETTINGS,
        _FACT_VECTORS,
        [{"n": _MEMORY_ROWS}],
    ),
    "memory missing": Count(
        vector_index.MISSING,
        {**_BUILD, **_SCOPE, **_FACT_RANGE},
        SOURCE_SETTINGS,
        _FACT_VECTORS,
        [{"n": _MEMORY_ROWS}],
    ),
    "memory copy missing": Count(
        vector_copy.FACTS.missing,
        {**_OF, **_FACT_RANGE},
        SOURCE_SETTINGS,
        _FACT_VECTORS,
        [{"n": _MEMORY_ROWS}],
    ),
    "memory chunk copy missing": Count(
        vector_copy.CHUNKS.missing,
        {**_OF, **_CHUNK_RANGE},
        SOURCE_SETTINGS,
        _CHUNK_VECTORS,
        [{"n": HEADS}],
    ),
    "memory copy set rows": Count(
        vector_copy.SET_SOURCE_ROWS + " ORDER BY set_id",
        _OF,
        SOURCE_SETTINGS,
        _FACT_VECTORS,
        [{"set_id": s, "n": _MEMORY_ROWS // 2} for s in (0, 1)],
    ),
    "integrity counts": Count(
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
                "high_with_chunk": 0,
            }
        ],
    ),
}


async def _catalog_read() -> tuple[str, dict[str, Any]]:
    """The statement `catalog.read_index` sends, and its parameters."""
    ch = RecordingCH(strict=False)
    await catalog.read_index("o", "n", ch=ch)
    [read] = ch.calls
    return read.sql, read.params


def _numbers(rows: list[dict[str, Any]]) -> list[dict[str, int]]:
    return [{k: int(v) for k, v in r.items()} for r in rows]


def _named_by_size(sql: str, columns: tuple[str, ...]) -> bool:
    """Whether `sql` tests each vector column of `columns` by its size subcolumn alone: it
    names `<column>.size0` and no `length()`, `empty()` or `notEmpty()` of the column."""
    names = {column.split(".")[1] for column in columns}
    return all(
        re.search(rf"(?<![\w.]){c}\.size0\b", sql)
        and not re.search(rf"\b(?:length|empty|notEmpty)\({c}\)", sql)
        for c in names
    )


@pytest.mark.parametrize("name", sorted(_COUNTS))
def test_a_vector_count_names_the_size_subcolumn(name: str) -> None:
    count = _COUNTS[name]
    assert _named_by_size(count.sql, count.columns)


async def test_the_catalog_index_read_names_the_size_subcolumn() -> None:
    sql, _ = await _catalog_read()
    assert _named_by_size(sql, _CATALOG_VECTOR)


@needs_clickhouse
@pytest.mark.parametrize("name", sorted(_COUNTS))
def test_a_vector_count_reads_the_sizes_not_the_vectors(
    coded: tuple[Path, dict[str, int]], name: str
) -> None:
    path, vectors = coded
    count = _COUNTS[name]
    _, summary = summarized([], count.sql, count.params, path=path, settings=count.settings)
    held = sum(vectors[c] for c in count.columns)
    assert summary["read_bytes"] < held / 10, (summary, held)


@needs_clickhouse
@pytest.mark.parametrize("name", sorted(_COUNTS))
def test_a_vector_count_answers_as_before(plain: Path, name: str) -> None:
    count = _COUNTS[name]
    rows, _ = summarized([], count.sql, count.params, path=plain, settings=count.settings)
    assert _numbers(rows) == count.answer


@needs_clickhouse
async def test_the_catalog_index_read_reads_the_sizes_not_the_vectors(
    coded: tuple[Path, dict[str, int]],
) -> None:
    path, vectors = coded
    sql, params = await _catalog_read()
    _, summary = summarized([], sql, params, path=path)
    held = vectors[_CATALOG_VECTOR[0]]
    assert summary["read_bytes"] < held / 10, (summary, held)


@needs_clickhouse
async def test_the_catalog_index_read_answers_each_cards_width(plain: Path) -> None:
    """Each card's width is its newest row's: the older rows' half width is left out."""
    entries, marked = await catalog.read_index("o", "n", ch=KeptCH(plain))
    widths = {key: entry.dim for (_, key), entry in entries.items()}
    assert widths == {f"c{i}": WIDTH if i < HEADS else 0 for i in range(HEADS + REMOVED)}
    assert not marked
