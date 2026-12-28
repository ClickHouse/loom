"""The statements a content writer sends to its namespace's shard
(docs/architecture/content-writers.md): the heads its batch checks, the bucket's epochs,
the inserts of a batch's rows and the reads its closing record makes.

Each statement goes through the shard's client (`ch.ContentShardClient`), which sends it
with the decision settings and under sequential consistency, so a read sees every row an
acknowledged batch inserted. The inserts are sent by the writer inside its lease
(`rmt_carry.under_lease`); no insert names `ins_time`, which the server sets. Binary columns
are read as hex or base64, which every client hands back alike, each under a name of its
own: an alias that took the column's name would stand for it in the WHERE clause too.
"""

from __future__ import annotations

import base64
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from server.core import ch, ch_params
from server.knowledge.domain.content_batch import StoredHead, stored_head

# Every `heads` column a metadata change copies, as a statement reads it; `ins_time` is the
# server's.
_PLAIN: Final = (
    "content_version",
    "head_version",
    "state",
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "writer_bucket",
    "source_uri",
    "source_link",
    "source_id",
    "title",
    "tags",
    "revision",
    "content_sha256",
    "erased_hashes",
    "key_no",
    "actor",
    "source_class",
    "author_kind",
    "hidden_checked",
    "hidden_visible",
    "hidden_reviewed",
    "hidden_visible_by",
    "hidden_visible_at",
    "published_by",
    "protected_by",
    "protected_at",
    "protected_channel",
    "retention_days",
    "org_retention_days",
    "warm_days",
    "input_namespaces",
    "label_set_id",
    "reach_removed",
    "derived_from_run",
    "access_checked_at",
)
_HEX: Final = ("doc_key", "access_group")
_BASE64: Final = ("wrapped_key", "enc")
_HEAD_COLUMNS: Final = ", ".join(
    [
        *_PLAIN,
        *(f"hex({c}) AS {c}_hex" for c in _HEX),
        *(f"base64Encode({c}) AS {c}_base64" for c in _BASE64),
    ]
)

# Step 1: the newest row of every version of the documents a batch writes or reads from.
_HEADS = (
    f"/* content:writer_heads */ SELECT {_HEAD_COLUMNS} FROM heads FINAL "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND doc_key IN {doc_keys:Array(FixedString(16))}"
)
# The bucket's highest epoch, 0 for none.
_LAST_EPOCH = (
    "/* content:writer_epoch */ SELECT max(epoch) AS epoch, count() AS n FROM writer_epochs "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND writer_bucket = {bucket:UInt16}"
)
# Of the versions given, those with any head row, each with its newest head version.
_VERSIONS_HELD = (
    "/* content:writer_versions_held */ SELECT hex(doc_key) AS doc_key_hex, content_version, "
    "max(head_version) AS newest FROM heads "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND (doc_key, content_version) IN {versions:Array(Tuple(FixedString(16), UInt64))} "
    "GROUP BY doc_key, content_version"
)


def _head(row: Mapping[str, Any]) -> StoredHead:
    found = dict(row)
    for c in _HEX:
        found[c] = bytes.fromhex(str(found.pop(f"{c}_hex")))
    for c in _BASE64:
        found[c] = base64.b64decode(str(found.pop(f"{c}_base64")))
    return stored_head(found)


async def heads_of(
    c: ch.ContentShardClient, org_id: int, ns_id: int, doc_keys: Iterable[bytes]
) -> list[StoredHead]:
    """The newest head row of each version of each of `doc_keys`: the batch's one heads
    statement for every batch that fits one form field, which a batch's documents do."""
    keys = sorted(set(doc_keys))
    found: list[StoredHead] = []
    for part in ch_params.chunks(keys):
        rows = await c.query_all(_HEADS, {"org_id": org_id, "ns_id": ns_id, "doc_keys": part})
        found += [_head(r) for r in rows]
    return found


async def last_epoch(c: ch.ContentShardClient, org_id: int, ns_id: int, bucket: int) -> int:
    """The bucket's highest epoch, 0 when none was taken."""
    rows = await c.query_all(_LAST_EPOCH, {"org_id": org_id, "ns_id": ns_id, "bucket": bucket})
    return int(rows[0]["epoch"]) if rows and int(rows[0]["n"]) else 0


async def versions_held(
    c: ch.ContentShardClient, org_id: int, ns_id: int, versions: Sequence[tuple[bytes, int]]
) -> dict[tuple[bytes, int], int]:
    """Of `versions` (doc_key, content_version), those with a head row, each with its
    newest head version."""
    found: dict[tuple[bytes, int], int] = {}
    for part in ch_params.chunks(sorted(set(versions))):
        rows = await c.query_all(
            _VERSIONS_HELD, {"org_id": org_id, "ns_id": ns_id, "versions": part}
        )
        for r in rows:
            found[(bytes.fromhex(str(r["doc_key_hex"])), int(r["content_version"]))] = int(
                r["newest"]
            )
    return found


async def insert(
    c: ch.ContentShardClient,
    table: str,
    rows: Sequence[Mapping[str, Any]],
    token: str = "",
) -> None:
    """One table's rows of a batch, under `token` when given: a retry within the table's
    deduplication window adds nothing."""
    if not rows:
        return
    await c.insert(
        table,
        [dict(r) for r in rows],
        settings={"insert_deduplication_token": token} if token else None,
    )
