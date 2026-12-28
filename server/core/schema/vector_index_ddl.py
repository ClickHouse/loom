"""The vector index of each index table, at the width a deployment stores.

A `vector_similarity` index fixes the vector's dimension, and ClickHouse refuses
a whole insert that carries a vector of another width. The migration that
creates the table writes the index for a 3,072-wide vector; the migration
runner renders its dimension and quantization for the width this deployment
stores when it applies the statement, as it renders the codec width
(`vector_codec_ddl`). The embedding rebuild declares the index again at the
new width (`redeclare_statements`). The migration file stays byte-identical:
its checksum is recorded.

The quantization is the one the width takes unless the table's class names its own
(`vector_hnsw_quantization_<class>`). The setting takes effect only where every index of
the class is declared: at the migration that creates the class's first table, and at the
embedding rebuild. A table created while the class has another takes the quantization
that one declares, so a graph table and the staging table it fills from never differ.
What the budget prices is what a table declares (`declared_quantization`).

The index tables (`INDEX_TABLES`), each graph table and its staging table, are the only
tables a migration declares a vector index on; `tests/unit/test_schema_baseline.py` holds
that.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from server.core.vectors.index.classes import CLASS_TABLES, SHARED_GRAPH_CLASSES, VectorClass
from server.settings import settings

# Every table that holds a copy of a source table's vectors under the index, in the order
# the migrations create them: the graph tables a search reads (each of the four document
# tables holds the graphs of the namespaces placed in it), and the staging table of each
# index, where a build fills and materializes a namespace's graph.
INDEX_TABLES: tuple[str, ...] = (
    "chunk_vectors",
    "memory_vectors",
    "chunk_vectors_staging",
    "memory_vectors_staging",
    *(table for cls in SHARED_GRAPH_CLASSES for table in (f"{cls}_hnsw", f"{cls}_hnsw_staging")),
    "memory_chunk_vectors",
    "memory_chunk_vectors_staging",
    "chunk_vectors_2",
    "chunk_vectors_3",
    "chunk_vectors_4",
)
# The class of each index table: a graph table's, and its staging table's.
TABLE_CLASS: Final[Mapping[str, VectorClass]] = MappingProxyType(
    {
        f"{graph.removeprefix('loom.')}{suffix}": cls
        for cls, entries in CLASS_TABLES.items()
        for entry in entries
        for graph in entry.graph
        for suffix in ("", "_staging")
        if f"{graph.removeprefix('loom.')}{suffix}" in INDEX_TABLES
    }
)
INDEX_COLUMN = "embedding"
INDEX_NAME = "embedding_hnsw"

# The graph's quantization by vector width, widest first: a vector takes the
# first row whose width it reaches and whose quantization takes that width.
QUANTIZATION_BY_WIDTH: tuple[tuple[int, str], ...] = (
    (3072, "b1"),
    (1, "i8"),
)
# ClickHouse refuses a `b1` index over a width that is not a multiple of 8 (code 117).
_WHOLE_BYTES = frozenset({"b1"})
# HNSW's connections per layer and its candidate list while a graph is built.
# not a setting: the migration file declares both, and its checksum is recorded.
MAX_CONNECTIONS = 32
CONSTRUCTION_CANDIDATES = 128
# One graph per part.
GRANULARITY = 100_000_000


def width_quantization(dim: int) -> str:
    """The quantization `dim`-wide vectors take by their width alone
    (`QUANTIZATION_BY_WIDTH`)."""
    if type(dim) is not int or not 1 <= dim <= 65535:
        raise ValueError("Invalid vector index dimensions")
    return next(q for width, q in QUANTIZATION_BY_WIDTH if dim >= width and _takes(q, dim))


def _takes(q: str, dim: int) -> bool:
    """Whether quantization `q` takes `dim`-wide vectors."""
    return q not in _WHOLE_BYTES or dim % 8 == 0


def quantization(dim: int, cls: VectorClass) -> str:
    """The quantization a new index of class `cls` is declared at for `dim`-wide vectors:
    the class's `vector_hnsw_quantization_<class>`, or the width's (`width_quantization`)
    when that is unset or does not take the width."""
    chosen = _class_quantization(cls)
    default = width_quantization(dim)
    return chosen if chosen and _takes(chosen, dim) else default


def _class_quantization(cls: VectorClass) -> str:
    match cls:
        case "documents":
            return settings.vector_hnsw_quantization_documents
        case "memory":
            return settings.vector_hnsw_quantization_memory
        case "code":
            return settings.vector_hnsw_quantization_code
        case "conversations":
            return settings.vector_hnsw_quantization_conversations
        case "entities":
            return settings.vector_hnsw_quantization_entities
        case "tracker":
            return settings.vector_hnsw_quantization_tracker
        case "other":
            return settings.vector_hnsw_quantization_other
    raise ValueError(f"unknown vector class {cls!r}")


def index_type(dim: int, quantized: str = "") -> str:
    """The index's `TYPE` expression for `dim`-wide vectors at the quantization
    `quantized`, or, with none, the width's."""
    q = quantized or width_quantization(dim)
    return (
        f"vector_similarity('hnsw', 'cosineDistance', {dim}, '{q}', "
        f"{MAX_CONNECTIONS}, {CONSTRUCTION_CANDIDATES})"
    )


_CREATE_RE = re.compile(
    r"^\s*CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+(?:`?loom`?\.)?`?"
    rf"({'|'.join(INDEX_TABLES)})`?\s*\(",
    re.IGNORECASE,
)
# The declared index, up to its dimension and quantization.
_DECLARED_RE = re.compile(
    rf"(\bINDEX\s+`?{INDEX_NAME}`?\s+`?{INDEX_COLUMN}`?\s+TYPE\s+"
    r"vector_similarity\(\s*'hnsw'\s*,\s*'cosineDistance'\s*,\s*)\d+\s*,\s*'\w+'",
    re.IGNORECASE,
)


# The `TYPE` expression of the index the table holds now, as ClickHouse reports it.
DECLARED = (
    "SELECT type_full FROM system.data_skipping_indices "
    "WHERE database = currentDatabase() AND table = {table:String} AND name = {name:String}"
)
# The same, of each index table that holds the index.
DECLARED_TABLES = (
    "SELECT table, type_full FROM system.data_skipping_indices "
    "WHERE database = currentDatabase() AND table IN {tables:Array(String)} "
    "AND name = {name:String}"
)
_WIDTH_RE = re.compile(
    r"^vector_similarity\(\s*'hnsw'\s*,\s*'cosineDistance'\s*,\s*(\d+)\s*,", re.IGNORECASE
)


_QUANTIZATION_RE = re.compile(
    r"^vector_similarity\(\s*'hnsw'\s*,\s*'cosineDistance'\s*,\s*\d+\s*,\s*'(\w+)'",
    re.IGNORECASE,
)


def declared_width(type_full: str) -> int:
    """The vector width a declared index's `TYPE` expression names; 0 when it names
    none. Pure."""
    m = _WIDTH_RE.match(type_full.strip())
    return int(m.group(1)) if m else 0


def declared_quantization(type_full: str) -> str:
    """The quantization a declared index's `TYPE` expression names; '' when it names
    none. Pure."""
    m = _QUANTIZATION_RE.match(type_full.strip())
    return m.group(1) if m else ""


def class_tables(cls: VectorClass) -> tuple[str, ...]:
    """The index tables of class `cls`, without the database: its graph tables and
    their staging tables."""
    return tuple(t for t in INDEX_TABLES if TABLE_CLASS[t] == cls)


def declares_index(stmt: str) -> bool:
    """Whether `stmt` creates an index table with its index."""
    return bool(_CREATE_RE.match(stmt) and _DECLARED_RE.search(stmt))


def rewrite_statement(stmt: str, dim: int, declared: Mapping[str, str]) -> str:
    """`stmt` with the declared index at `dim` and its class's quantization; any other
    statement unchanged. `declared` is the `TYPE` expression of each index table that
    holds the index, by table: a table of a class that already has one takes the
    quantization that one declares, the class's first takes `quantization`."""
    created = _CREATE_RE.match(stmt)
    if not created or not _DECLARED_RE.search(stmt):
        return stmt
    cls = TABLE_CLASS[created.group(1)]
    held = (
        declared_quantization(t) for name, t in declared.items() if TABLE_CLASS.get(name) == cls
    )
    q = next((q for q in held if q and _takes(q, dim)), "") or quantization(dim, cls)
    return _DECLARED_RE.sub(rf"\g<1>{dim}, '{q}'", stmt, count=1)


def is_declared_index(table: str, line: str) -> bool:
    """Whether `line` of `table`'s DDL is the index a migration declares."""
    return table in INDEX_TABLES and bool(_DECLARED_RE.search(line))


def redeclare_statements(table: str, dim: int) -> tuple[str, str]:
    """Drop the index of the index table `table` and add it for `dim`-wide vectors.
    Each statement is idempotent, so a caller that lost a response sends both again."""
    if table not in INDEX_TABLES:
        raise ValueError(f"{table} holds no vector index")
    return (
        f"ALTER TABLE loom.{table} DROP INDEX IF EXISTS {INDEX_NAME}",
        f"ALTER TABLE loom.{table} ADD INDEX IF NOT EXISTS {INDEX_NAME} {INDEX_COLUMN} "
        f"TYPE {index_type(dim, quantization(dim, TABLE_CLASS[table]))} "
        f"GRANULARITY {GRANULARITY}",
    )
