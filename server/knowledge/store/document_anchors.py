"""`loom.document_anchors`: one row per anchor a document declares.

Keyed by the repository's trunk code namespace and the code's place, so "which anchors
are on these paths" is a point range. A per-document read goes through the `source_uri`
bloom index and is always bounded by code namespaces (`for_documents`): the probe then
touches the granules of the named repositories, never every anchor of the org.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Any, cast

from server.core.final_reads import keyed_by_index
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.anchor_rows import KEY, AnchorRow

TABLE = "loom.document_anchors"
_KEY = ", ".join(KEY)
# not a setting: bounds one read; a document holds at most a few thousand rows
_ROWS_PER_DOCUMENT = 4_096


async def for_documents(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    code_namespaces: Sequence[str],
    with_tombstones: bool = True,
    ch: _CHClient | None = None,
) -> dict[str, list[AnchorRow]]:
    """source_uri -> the anchor rows of each of `uris` in `code_namespaces` (pass ''
    too: rows that never found a repository), tombstones included unless
    `with_tombstones` is off. The write path reads tombstones, so a re-declared key
    versions past them. Live rows come first, so the bound only ever drops tombstones."""
    wanted = sorted(set(uris))
    if not wanted or not code_namespaces:
        return {}
    ch = ch or _default_client()
    filters = (
        "org = {org:String} AND code_namespace IN {cns:Array(String)}"
        " AND namespace = {ns:String} AND source_uri IN {uris:Array(String)}"
    )
    live = "" if with_tombstones else " AND tombstoned_at IS NULL"
    rows = await ch.query_all(
        f"SELECT * FROM {TABLE} FINAL WHERE 1{keyed_by_index(TABLE, _KEY, filters)}{live}"
        " ORDER BY tombstoned_at IS NOT NULL LIMIT {limit:UInt32}",
        {
            "org": org,
            "cns": sorted(set(code_namespaces)),
            "ns": namespace,
            "uris": wanted,
            "limit": _ROWS_PER_DOCUMENT * len(wanted),
        },
    )
    out: dict[str, list[AnchorRow]] = defaultdict(list)
    for r in rows:
        out[str(r["source_uri"])].append(cast(AnchorRow, r))
    return dict(out)


async def insert(rows: Sequence[AnchorRow], *, ch: _CHClient | None = None) -> None:
    """Write `rows` (new rows, versions and tombstones) in one insert, visible to the next
    FINAL read."""
    if not rows:
        return
    ch = ch or _default_client()
    await ch.insert(TABLE, cast(list[dict[str, Any]], list(rows)), settings={"async_insert": 0})
