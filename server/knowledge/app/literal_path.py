"""Whether a search's literal filter reads `loom.chunks`' text indexes, which the
knowledge leg's coverage names as `literal`.

A literal filter (`contains`, or `match: "all"`'s words) reads the index on every part
when merges keep both text indexes (`knowledge_text_index_merges`, which `loom migrate`
applies) and no active part lacks either: the path is then `index`. Otherwise the merged
parts that lack an index are scanned, and the path is `scan`. The table is the same for
every org, so the answer names no org and is read at most once per
`schema_status_ttl_s` in a process.

A request's literal reads the index only through a text-index term: every word of
`match: "all"` is one, and a `contains` literal is one when it holds a whole inner
token (`search_match.inner_tokens`). A literal with no such term scans whatever the
table keeps.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any, Literal

from server.core.ttl_cache import TtlCache
from server.knowledge.domain.docset import DocSetFilter
from server.knowledge.domain.search_match import inner_tokens
from server.knowledge.store import text_indexes
from server.settings import settings

log = logging.getLogger(__name__)

LiteralPath = Literal["index", "scan"]

# One entry: the table's path. A failed read answers `scan`, which never claims an
# index read, until the entry expires.
_CACHE: TtlCache[str, LiteralPath] = TtlCache(
    lambda: settings.schema_status_ttl_s, name="knowledge.literal_path", maxsize=1
)


async def table_path(ch: Any) -> LiteralPath:
    """`index` when the table keeps both text indexes through merges and no active part
    lacks either; `scan` otherwise, and when a read fails."""
    cached = _CACHE.get("chunks")
    if cached is not None:
        return cached
    path: LiteralPath = "scan"
    try:
        if await text_indexes.merge_exclusion(ch) == "":
            lacking = await text_indexes.parts_lacking(ch)
            path = "scan" if any(lacking.values()) else "index"
    except Exception as e:  # noqa: BLE001 — an unread state names the scan, it must not fail a search
        log.warning(
            "knowledge search: the text index state was not read: %s: %s", type(e).__name__, e
        )
    _CACHE.put("chunks", path)
    return path


async def for_search(
    docset: DocSetFilter, every_token: Sequence[str], ch: Any
) -> LiteralPath | None:
    """The knowledge leg's `literal` for a search with these filters: None without a
    literal filter, `scan` when no term of it reads a text index, else `table_path`."""
    if docset.contains is None and not every_token:
        return None
    if not every_token and not inner_tokens(docset.contains or ""):
        return "scan"
    return await table_path(ch)
