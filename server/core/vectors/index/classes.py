"""The vector class of every vector column in Loom's schema.

A vector class is the unit a vector search method is chosen for: `documents`,
`memory`, `code`, `conversations`, `entities`, `tracker` or `other`. Each vector
column of `schemas/schema.sql` belongs to one class, or is excluded with the reason
no search method applies to it (a copy of another class's column, a cache, a list of
scores). `tests/unit/test_vector_classes.py` fails on a vector column this map does
not name, so a new table states its class before any search ranks it.

`CLASS_TABLES` names, for each base table of a class, the state table its method
rows live in (memory's in `loom.memory_vector_state`, every other class's in
`loom.chunk_vector_state`), the graph index tables built from it and its narrow coded
copy. A class with several graph tables places each namespace's graph in one of them
(`server/core/vectors/index/placement.py`); the first is the table of a namespace with no
graph slot row.

Pure: no I/O; `codes_first_multiplier` reads a live setting.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal, get_args

from server.core.vectors import code_tables
from server.settings import settings

VectorClass = Literal[
    "documents", "memory", "code", "conversations", "entities", "tracker", "other"
]
VECTOR_CLASSES: Final[tuple[VectorClass, ...]] = get_args(VectorClass)
# The vector search methods a scope can be set to; `methods.method_for` resolves the one
# a reader serves.
Method = Literal["exact", "codes_first", "hnsw", "ivf"]


@dataclass(frozen=True)
class Excluded:
    """A vector-typed column no search method applies to, and why."""

    reason: str


@dataclass(frozen=True)
class ClassTables:
    """One base table of a class, and where its method state and graph index rows live."""

    # The table whose vector column a search of the class ranks.
    base: str
    # The state table holding the class's slots.
    state: str
    # The graph index tables built from the base table, read by a scope on `hnsw`.
    graph: tuple[str, ...] = ()
    # The narrow coded copy of the base table's vectors, one row per base row version;
    # '' for a class with none.
    copy: str = ""


# The documents class's graph tables, without the database, the first first: every index
# with no graph slot row is in it.
_DOCUMENT_GRAPHS: Final = ("chunk_vectors", "chunk_vectors_2", "chunk_vectors_3", "chunk_vectors_4")

# (table, column) without the database. Every float-array column of schemas/schema.sql
# is a key. A class's first column is its base column: its codec decides the class's
# scan method.
VECTOR_COLUMNS: Final[Mapping[tuple[str, str], VectorClass | Excluded]] = MappingProxyType(
    {
        ("chunks", "embedding"): "documents",
        ("chunk_ivf", "embedding"): "documents",
        ("memory_embeddings", "embedding"): "memory",
        ("memory_embeddings", "memory_key_embedding"): "memory",
        ("memory_chunks", "embedding"): "memory",
        ("code_chunks", "embedding"): "code",
        ("code_chunks_prefix", "embedding"): "code",
        ("code_summaries", "embedding"): "code",
        ("code_answers", "question_embedding"): "code",
        ("conversation_embeddings", "embedding"): "conversations",
        ("session_summaries", "summary_embedding"): "conversations",
        ("entity_vectors", "entity_embedding"): "entities",
        ("entity_summaries", "summary_embedding"): "entities",
        ("qa_item_embeddings", "embedding"): "tracker",
        ("categories", "embedding"): "other",
        ("query_nodes", "embedding"): "other",
        ("events", "embedding"): Excluded(
            "the request telemetry stream, whose rows record that a call ran: no writer"
            " fills the column and no search ranks it"
        ),
        **{
            (table, "embedding"): Excluded("a documents graph table: a copy of chunks.embedding")
            for table in _DOCUMENT_GRAPHS
        },
        ("memory_vectors", "embedding"): Excluded(
            "the memory graph table: a copy of memory_embeddings.embedding"
        ),
        ("chunk_vectors_staging", "embedding"): Excluded(
            "the documents staging table: a build's copy of chunks.embedding"
        ),
        ("memory_vectors_staging", "embedding"): Excluded(
            "the memory staging table: a build's copy of memory_embeddings.embedding"
        ),
        ("embedding_cache", "embedding"): Excluded(
            "a cache of provider embeddings by text; no search ranks it"
        ),
        ("vector_centroids", "centroid"): Excluded(
            "the means of a clustered copy's vectors, read whole into the process to route a "
            "query; no statement ranks them"
        ),
        ("search_trace_log", "returned_scores"): Excluded("scores of returned hits, not a vector"),
        ("code_search_trace", "returned_scores"): Excluded("scores of returned hits, not a vector"),
        ("discussion_turns", "turn_confidence"): Excluded("per-turn confidences, not a vector"),
        ("events", "scores"): Excluded("scores of an event's hits, not a vector"),
        ("knowledge_catalog_index", "embedding"): Excluded(
            "catalogue card lines, compared whole: a search reads every live line of its"
            " namespaces, at most catalog_section.INDEX_LINES_MAX each"
        ),
    }
)

_CHUNK_STATE: Final = "loom.chunk_vector_state"
_MEMORY_STATE: Final = "loom.memory_vector_state"
# One entry per base table of a class, the table of its base column first.
CLASS_TABLES: Final[Mapping[VectorClass, tuple[ClassTables, ...]]] = MappingProxyType(
    {
        "documents": (
            ClassTables(
                "loom.chunks",
                _CHUNK_STATE,
                tuple(f"loom.{t}" for t in _DOCUMENT_GRAPHS),
                copy="loom.chunk_ivf",
            ),
        ),
        "memory": (
            ClassTables("loom.memory_embeddings", _MEMORY_STATE, ("loom.memory_vectors",)),
            ClassTables("loom.memory_chunks", _MEMORY_STATE),
        ),
        "code": tuple(
            ClassTables(f"loom.{t}", _CHUNK_STATE)
            for t in ("code_chunks", "code_chunks_prefix", "code_summaries", "code_answers")
        ),
        "conversations": (
            ClassTables("loom.conversation_embeddings", _CHUNK_STATE),
            ClassTables("loom.session_summaries", _CHUNK_STATE),
        ),
        "entities": (
            ClassTables("loom.entity_vectors", _CHUNK_STATE),
            ClassTables("loom.entity_summaries", _CHUNK_STATE),
        ),
        "tracker": (ClassTables("loom.qa_item_embeddings", _CHUNK_STATE),),
        "other": tuple(
            ClassTables(f"loom.{t}", _CHUNK_STATE) for t in ("categories", "query_nodes")
        ),
    }
)


def class_of(table: str, column: str = "embedding") -> VectorClass:
    """The class of a vector column; `table` with or without its database. A code
    label's own table (`LOOM_CODE_VECTOR_TABLES`) holds code chunks, so its `embedding`
    is `code`. Raises ValueError for an excluded or unmapped column, so a new read names
    its class before it ranks."""
    name = table.removeprefix("loom.")
    found = VECTOR_COLUMNS.get((name, column))
    if found is None and column == "embedding" and code_tables.is_chunks_table(table):
        return "code"
    if isinstance(found, Excluded):
        raise ValueError(f"{name}.{column} has no vector class: {found.reason}")
    if found is None:
        raise ValueError(
            f"{name}.{column} has no vector class: map it in server/core/vectors/index/classes.py"
        )
    return found


# The graph tables of each class, `loom.`-qualified, the first first.
_GRAPHS_OF: Final[Mapping[VectorClass, tuple[str, ...]]] = MappingProxyType(
    {
        cls: tuple(t for entry in entries for t in entry.graph)
        for cls, entries in CLASS_TABLES.items()
    }
)


def graph_tables(cls: VectorClass) -> tuple[str, ...]:
    """Every graph table of `cls`, `loom.`-qualified, the first first: an index with no
    graph slot row is in it. Empty for a class that builds no graph."""
    return _GRAPHS_OF[cls]


# The class of each graph table, `loom.`-qualified.
_GRAPH_CLASS: Final[Mapping[str, VectorClass]] = MappingProxyType(
    {table: cls for cls, tables in _GRAPHS_OF.items() for table in tables}
)


def graph_class(table: str) -> VectorClass:
    """The class whose graph tables hold `table` (`loom.`-qualified); raises ValueError
    for a table no class names."""
    found = _GRAPH_CLASS.get(table)
    if found is None:
        raise ValueError(f"{table} is no graph table of a vector class")
    return found


def placed_table(cls: VectorClass, placed: str) -> str:
    """The graph table a namespace's index of `cls` is in, from the value of its
    `graph/<cls>` slot (`placed`, '' with no row): that table when it is one of the
    class's, else the class's first, where an index with no slot row is."""
    graph = graph_tables(cls)
    return placed if placed in graph else graph[0]


def columns_of(cls: VectorClass) -> list[tuple[str, str]]:
    """The (table, column) pairs of a class, its base column first."""
    return [key for key, found in VECTOR_COLUMNS.items() if found == cls]


def codes_first_multiplier(cls: VectorClass) -> float:
    """The shortlist multiplier of a codes-first scan of the class
    (`vector_codes_first_multiplier_<class>`), read at call time: the settings are live."""
    match cls:
        case "documents":
            return settings.vector_codes_first_multiplier_documents
        case "memory":
            return settings.vector_codes_first_multiplier_memory
        case "code":
            return settings.vector_codes_first_multiplier_code
        case "conversations":
            return settings.vector_codes_first_multiplier_conversations
        case "entities":
            return settings.vector_codes_first_multiplier_entities
        case "tracker":
            return settings.vector_codes_first_multiplier_tracker
        case "other":
            return settings.vector_codes_first_multiplier_other
    raise ValueError(f"unknown vector class {cls!r}")


def scanned_columns(cls: VectorClass) -> list[tuple[str, str]]:
    """The (table, column) pairs a scan of the class reads, the first of which decides its
    scan method: the copy of a class whose vectors are copied (the documents'
    `chunk_ivf`), whose base table keeps the vectors only of the namespaces the copy
    leaves out; else every column of the class."""
    copies = [(t.copy.removeprefix("loom."), "embedding") for t in CLASS_TABLES[cls] if t.copy]
    return copies or columns_of(cls)
