"""The statements a content writer sends to its namespace's shard
(docs/architecture/content-writers.md): the heads its batch checks, the bucket's epochs,
the inserts of a batch's rows and the reads its closing record makes.

Each statement goes through the shard's client (`ch.ContentShardClient`), which sends it
with the decision settings and under sequential consistency, so a read sees every row an
acknowledged batch inserted. The writer sends its inserts inside its lease
(`rmt_carry.under_lease`); the recount sends its `term_df` corrections through `insert`
too, under its own attempt check (`ch.checked_attempts`), so both `term_df` writers send
the same settings. No insert names `ins_time`, which the server sets, but `embed_queue`'s:
its key holds when the writer queued a chunk, so a retried or replayed insert names the same
rows. Binary columns are read as hex or base64, which every client hands back alike, each
under a name of its own: an alias that took the column's name would stand for it in the
WHERE clause too.
"""

from __future__ import annotations

import base64
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final, NamedTuple, cast

from server.core import ch, ch_params
from server.core.ch_writes import mirrored_insert_settings
from server.knowledge.domain.content_batch import StoredHead, stored_head

# The shard tables a materialized view reads at insert: `term_changes_mv` reads `term_df`.
VIEW_SOURCES: Final = frozenset({"term_df"})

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
    "ingested_at",
    "dated_at",
    "created_at",
    "source_kind",
    "format",
    "deleted_at",
    # The base64 text `content_seal.seal` gives, inserted again as text: an insert whose
    # rows mix text and bytes in one column fails.
    "enc",
)
_HEX: Final = ("doc_key", "access_group")
_BASE64: Final = ("wrapped_key",)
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
# Every head row of the documents given, not only each version's newest: a restore's replay
# reads what a version's head was below each batch it replays.
_HEAD_ROWS = (
    f"/* content:restore_head_rows */ SELECT {_HEAD_COLUMNS} FROM heads "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND doc_key IN {doc_keys:Array(FixedString(16))}"
)
# The bucket's highest epoch and the highest of every bucket of the namespace on the shard,
# each 0 for none.
_EPOCHS = (
    "/* content:writer_epoch */ SELECT maxIf(epoch, writer_bucket = {bucket:UInt16}) AS own, "
    "max(epoch) AS top FROM writer_epochs "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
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


async def head_rows_of(
    c: ch.ContentShardClient, org_id: int, ns_id: int, doc_keys: Iterable[bytes]
) -> list[StoredHead]:
    """Every head row of each version of each of `doc_keys`, each version's older rows
    among them."""
    found: list[StoredHead] = []
    for part in ch_params.chunks(sorted(set(doc_keys))):
        rows = await c.query_all(_HEAD_ROWS, {"org_id": org_id, "ns_id": ns_id, "doc_keys": part})
        found += [_head(r) for r in rows]
    return found


class Epochs(NamedTuple):
    """A bucket's highest epoch, and the highest of every bucket of its namespace on the
    shard: 0 for none."""

    own: int
    top: int


async def epochs(c: ch.ContentShardClient, org_id: int, ns_id: int, bucket: int) -> Epochs:
    """The bucket's highest epoch and its namespace's on the shard, in one statement. A
    namespace's buckets on one shard share their documents across a change of bucket count,
    so a new holder starts above `top`."""
    rows = await c.query_all(_EPOCHS, {"org_id": org_id, "ns_id": ns_id, "bucket": bucket})
    return Epochs(int(rows[0]["own"]), int(rows[0]["top"])) if rows else Epochs(0, 0)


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
    deduplication window adds nothing. A table in `VIEW_SOURCES` is sent with
    `mirrored_insert_settings`: a retried block the table drops still reaches the view, and
    the view's target drops it when the retry lands in the same hour, whatever the server's
    profile or `compatibility` level says; a retry in a later hour adds that hour's row
    (docs/architecture/content-shards.md#term-statistics)."""
    if not rows:
        return
    settings = mirrored_insert_settings() if table in VIEW_SOURCES else {}
    if token:
        settings["insert_deduplication_token"] = token
    # The client changes no row of a shard table, nor the list it is handed, so a list of
    # dicts goes as it stands: a batch's hundred thousand postings are not copied.
    if isinstance(rows, list) and all(type(r) is dict for r in rows):
        sent = cast(list[dict[str, Any]], rows)
    else:
        sent = [dict(r) for r in rows]
    await c.insert(table, sent, settings=settings or None)
