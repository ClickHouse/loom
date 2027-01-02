"""The cell tables whose rows content shards hold under the Postgres authority, and the
statement guard that refuses a reader still naming one
(docs/architecture/content-shards.md#stale-readers). No mode registers the guard yet: the
change that moves every document reader and writer onto the shards registers it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final

from server.core import ch, ch_names

# Heads, segments, the vector tables, postings and `term_df` replace these, and the
# per-document ones move whole to a shard. Not the link tables: the cell keeps their rows
# derived from memories and other items.
_NAMES: Final = (
    "chunk_ivf",
    "chunk_supersessions",
    "chunk_term_freq",
    "chunk_terms",
    "chunk_vector_state",
    "chunk_vectors",
    "chunk_vectors_2",
    "chunk_vectors_3",
    "chunk_vectors_4",
    "chunk_vectors_staging",
    "chunks",
    "dataset_rows",
    "datasets",
    "discussion_turns",
    "document_anchors",
    "document_facet_items",
    "document_facets",
    "document_label_heads",
    "document_link_targets",
    "document_links",
    "document_mark_events",
    "document_marks",
    "document_open_marks",
    "document_parses",
    "documents",
    "item_derivations",
    "knowledge_held_items",
)
GUARDED: Final = frozenset(f"{ch_names.SCHEMA}.{name}" for name in _NAMES)

_migrating: ContextVar[bool] = ContextVar("shard_replaced_tables_migrating", default=False)


class ContentTableInPostgresMode(RuntimeError):
    """A statement named a cell table that content shards replace under the Postgres
    authority: its reader was not moved to the shards. Only a bug causes it."""

    def __init__(self, table: str) -> None:
        super().__init__(
            f"{table} holds no rows under the Postgres authority: documents are read and "
            "written on their content shards"
        )
        self.table = table


@contextmanager
def migrating() -> Iterator[None]:
    """Let the guard pass every statement this task sends: a copy that runs before the
    deployment serves, and reads these tables."""
    token = _migrating.set(True)
    try:
        yield
    finally:
        _migrating.reset(token)


def named(sql: str) -> str | None:
    """The first table of `GUARDED` that `sql`, or an insert's table, names in the cell's
    database, as `loom.<name>`; None when it names none."""
    databases = (ch_names.SCHEMA, ch_names.database())
    found = ch_names.table_pattern(databases, _NAMES).search(sql)
    if found is None:
        return None
    name = found["name"].strip('`"')
    return f"{ch_names.SCHEMA}.{name}"


async def guard(sql: str, table: str | None, extra: dict[str, Any] | None) -> dict[str, Any] | None:
    """The ClickHouse client's statement guard: refuses a statement or an insert that names
    a table of `GUARDED`, outside `migrating()`."""
    if _migrating.get():
        return extra
    found = named(table if table is not None else sql)
    if found is not None:
        raise ContentTableInPostgresMode(found)
    return extra


def guarded() -> frozenset[str]:
    """The tables the registered guard refuses, which a run-time table listing leaves out:
    `GUARDED` while `guard` is registered, else none."""
    return GUARDED if ch.has_statement_guard(guard) else frozenset()
