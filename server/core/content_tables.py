"""The cell's document tables that content shards replace under the Postgres authority, and
the guard that refuses a statement naming one (docs/architecture/content-shards.md#stale-readers).

Under the Postgres authority a namespace's documents live on its content shards: heads,
segments, `vectors`, `vector_codes`, postings and the per-document tables the shards hold.
Main's tables of the same rows, `GUARDED`, keep their place in the cell's schema with no
rows, so a reader that still names one would answer empty. The guard (`guard`, registered
by server/wiring.py in Postgres mode only) makes such a reader fail instead: it refuses, with
`ContentTableInPostgresMode`, any statement or insert that names one of them in the cell's
own database, by the `loom` alias or the configured name. A content shard's statements name
their tables without a database and run in the shard's, so the guard never matches them.

Inside `migrating()` the guard lets everything through: the cutover, which copies these
tables' rows onto the shards and then empties them, runs there, and nothing else does. The
schema migrations name them through the migration runner's own client, which the guard
does not see.

The run-time table listings that act on what `system.tables` names (org deletion, `loom
backup`, the sign-up check of a deployment with no router and the cell scan) leave out
`guarded()`, the set the registered guard refuses, so none of them sends a statement the
guard would refuse. With no guard registered, as in ClickHouse-only and Loom Lite, the set
is empty and the listings keep every table.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final

# No import of Loom's modules here: `backup_groups`, which the settings import, reads
# `guarded`. The client and the names are imported where they are used.
SCHEMA: Final = "loom"

# The tables heads, segments, `vectors`, `vector_codes`, `vector_centres`, postings and
# `term_df` replace, and the per-document tables that move whole to a content shard. The
# link tables are not here: only their rows derived from a content document move, and the
# cell keeps the rows derived from memories and other items.
GUARDED: Final = frozenset(
    f"loom.{name}"
    for name in (
        "documents",
        "chunks",
        "chunk_ivf",
        "chunk_vectors",
        "chunk_vectors_2",
        "chunk_vectors_3",
        "chunk_vectors_4",
        "chunk_vectors_staging",
        "chunk_vector_state",
        "chunk_terms",
        "chunk_term_freq",
        "chunk_supersessions",
        "datasets",
        "dataset_rows",
        "discussion_turns",
        "document_parses",
        "document_anchors",
        "document_facets",
        "document_facet_items",
        "document_links",
        "document_link_targets",
        "document_marks",
        "document_mark_events",
        "document_open_marks",
        "item_derivations",
        "knowledge_held_items",
    )
)

_migrating: ContextVar[bool] = ContextVar("content_tables_migrating", default=False)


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
    """Let the guard pass every statement this task sends: the cutover's, which runs while
    the deployment serves nothing."""
    token = _migrating.set(True)
    try:
        yield
    finally:
        _migrating.reset(token)


def _spellings(name: str) -> str:
    e = re.escape(name)
    return f'(?:{e}|`{e}`|"{e}")'


@functools.lru_cache(maxsize=8)
def _pattern(database: str) -> re.Pattern[str]:
    databases = "|".join(_spellings(d) for d in dict.fromkeys((SCHEMA, database)))
    names = "|".join(_spellings(t.split(".", 1)[1]) for t in sorted(GUARDED))
    return re.compile(rf'(?<![\w.`"])(?:{databases})\s*\.\s*(?P<name>{names})(?![\w`"])')


def named(sql: str) -> str | None:
    """The first table of `GUARDED` that `sql`, or an insert's table, names in the cell's
    database, as `loom.<name>`; None when it names none."""
    from server.core import ch_names

    found = _pattern(ch_names.database()).search(sql)
    if found is None:
        return None
    name = found.group("name").strip('`"')
    return f"{SCHEMA}.{name}"


async def guard(sql: str, table: str | None, extra: dict[str, Any] | None) -> dict[str, Any] | None:
    """The ClickHouse client's statement guard under the Postgres authority: refuses a
    statement or an insert that names a table of `GUARDED`, outside `migrating()`."""
    if _migrating.get():
        return extra
    found = named(table if table is not None else sql)
    if found is not None:
        raise ContentTableInPostgresMode(found)
    return extra


def guarded() -> frozenset[str]:
    """The tables the registered guard refuses, which a run-time table listing leaves out:
    `GUARDED` once server/wiring.py registered `guard`, else none."""
    from server.core import ch

    return GUARDED if ch.has_statement_guard(guard) else frozenset()
