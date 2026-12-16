"""The ClickHouse reads that copy the document-source registry, its push setup, its
mirrors and its retirement queue into Postgres at the first boot under the Postgres
authority (`server/knowledge/app/sources_boot.py`), a page at a time
(`server/core/copy_pages.py`)."""

from __future__ import annotations

from typing import NamedTuple

from server.core import copy_pages
from server.core.copy_pages import CopyPage, Key
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.store import pg_source_push, pg_sources
from server.knowledge.store.source_retirements import PREFIX as RETIREMENTS_PREFIX


class Table(NamedTuple):
    name: str
    key: str  # the third column of the sorting key (org, namespace, key)
    select: str
    prefix: str = ""  # the start of every key copied ('' for every key)


SOURCES = Table(
    "loom.knowledge_sources",
    "name",
    ", ".join(
        "toString(source_id) AS source_id" if c == "source_id" else c for c in pg_sources.COLUMNS
    ),
)
PUSH = Table(
    "loom.knowledge_source_push",
    "source_id",
    ", ".join((*pg_source_push.COLUMNS, "source_class", "updated_at")),
)
MIRRORS = Table("loom.knowledge_mirrors", "mirror", "org, namespace, mirror, deleted, version")
# The queue's rows of the sync-state table.
RETIREMENTS = Table(
    "loom.code_index_state",
    "state_key",
    "org, namespace, state_key, state_value, detail",
    RETIREMENTS_PREFIX,
)


async def page(table: Table, after: Key, limit: int, *, ch: _CHClient | None = None) -> CopyPage:
    """The newest rows of the next `limit` keys of `table` past `after`, in key order."""
    return await copy_pages.page(
        ch or _default_client(),
        table.name,
        table.key,
        table.select,
        after,
        limit,
        prefix=table.prefix,
    )


__all__ = ["MIRRORS", "PUSH", "RETIREMENTS", "SOURCES", "CopyPage", "Key", "Table", "page"]
