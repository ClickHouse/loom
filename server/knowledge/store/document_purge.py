"""Old tombstones of the tables Loom derives from documents: a key whose newest version is a
tombstone older than `tombstone_purge.TOMBSTONE_DAYS` loses every version up to it.

Keys are paged per org in sort-key order from a cursor, without FINAL: a revived key's
old tombstone keeps matching until a merge collapses it, and `purge_tombstones`' own
FINAL check leaves it, so the page moves past it instead of reading it again.
`loom.document_marks` keeps closed episodes (history) and `loom.document_mark_events`
expires by partition TTL: neither is paged here. An ended document link goes with its
reverse rows, which carry its tombstone.
"""

from __future__ import annotations

import uuid
from typing import Any

from server.core.key_range import key_range_where
from server.core.repo_base import _CHClient, _default_client
from server.core.tombstone_purge import TOMBSTONE_DAYS, purge_tombstones

_S = "String"
_KIND = "Enum8('derived_from' = 1, 'replaces' = 2)"
# each table's sort key with its ClickHouse types, org first
DOCUMENT_KEYS: dict[str, tuple[tuple[str, str], ...]] = {
    "loom.document_parses": (("org", _S), ("namespace", _S), ("source_uri", _S)),
    "loom.document_anchors": (
        ("org", _S),
        ("code_namespace", _S),
        ("path", _S),
        ("qualified_name", _S),
        ("namespace", _S),
        ("source_uri", _S),
        ("anchor_key", _S),
    ),
    "loom.document_open_marks": (
        ("org", _S),
        ("namespace", _S),
        ("source_uri", _S),
        ("section_key", _S),
        ("cause", "Enum8('code' = 1, 'source' = 2)"),
    ),
    "loom.document_links": (
        ("org", _S),
        ("namespace", _S),
        ("source_uri", _S),
        ("kind", _KIND),
        ("edge_id", "UUID"),
    ),
    # the reverse rows mirror the edges' versions, tombstones included
    "loom.document_link_targets": (
        ("org", _S),
        ("target_namespace", _S),
        ("target_key", "UInt64"),
        ("kind", _KIND),
        ("namespace", _S),
        ("source_uri", _S),
        ("edge_id", "UUID"),
    ),
}
PAGE_KEYS = 10_000  # not a setting: tombstoned keys one page reads


async def purge_page(
    org: str, table: str, after: tuple[Any, ...] | None, *, ch: _CHClient | None = None
) -> tuple[tuple[Any, ...] | None, int]:
    """Purge one page of `org`'s keys of `table` holding a tombstone older than
    TOMBSTONE_DAYS, after `after` (the key below org; None from the start): the next
    page's start (None once a page came back short) and the keys purged."""
    ch = ch or _default_client()
    key = DOCUMENT_KEYS[table]
    names = [c for c, _ in key]
    params: dict[str, Any] = {"days": TOMBSTONE_DAYS, "lim": PAGE_KEYS}
    since = key_range_where(names[1:], org, after, None, params, types=[t for _, t in key[1:]])
    rows = await ch.query_all(
        f"SELECT {', '.join(names)} FROM {table}"
        f" WHERE tombstoned_at < now64(3) - INTERVAL {{days:UInt32}} DAY{since}"
        f" ORDER BY {', '.join(names)} LIMIT {{lim:UInt32}}",
        params,
    )
    keys = [tuple(r[c] for c in names) for r in rows]
    purged = await purge_tombstones(ch, table, key, keys)
    # the next start is stored as JSON: an edge id as its text
    after_last = (
        tuple(str(v) if isinstance(v, uuid.UUID) else v for v in keys[-1][1:]) if keys else None
    )
    return (after_last if len(keys) >= PAGE_KEYS else None), purged
