"""A content namespace's upload originals on one of its shards (`document_blobs`), under the
Postgres authority (docs/architecture/content-writers.md#shard-writes): the parts of the
originals asked for, as sealed, for a move's copy to open and store again where the document
goes (`content_documents.source_originals`). An original's rows are on the shard of the
document whose write carried it, or the namespace's cutover copied it to, so a read asks
each shard of the namespace. A part a legal hold keeps under its own key (`hold_no` other
than 0) is not read. ClickHouse-only and Loom Lite never call this module.
"""

from __future__ import annotations

import base64
from collections.abc import Collection
from typing import NamedTuple

from server.core import ch

ORIGINALS = "/* content:originals */"

# Each part of the originals asked for, its newest row; the digest read as text (a
# FixedString reads as bytes), the sealed part as base64 (`shard_writes`).
_PARTS = (
    f"{ORIGINALS} SELECT toString(sha256) AS digest, part, size, base64Encode(data) AS sealed "
    "FROM document_blobs FINAL "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND sha256 IN {shas:Array(String)} AND hold_no = 0 ORDER BY sha256, part"
)


class Part(NamedTuple):
    """One part of an original as its shard holds it: sealed at its place, with the size of
    the whole original."""

    sha256: str
    part: int
    size: int
    sealed: bytes


async def parts(
    c: ch.ContentShardClient, org_id: int, ns_id: int, shas: Collection[str]
) -> list[Part]:
    """The parts the shard behind `c` holds of the originals `shas` of a namespace, in sha
    and part order."""
    if not shas:
        return []
    rows = await c.query_all(_PARTS, {"org_id": org_id, "ns_id": ns_id, "shas": sorted(shas)})
    return [
        Part(str(r["digest"]), int(r["part"]), int(r["size"]), base64.b64decode(r["sealed"]))
        for r in rows
    ]


__all__ = ["ORIGINALS", "Part", "parts"]
