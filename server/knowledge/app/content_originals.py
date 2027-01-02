"""The masking pass's step that deletes the originals a content namespace no longer needs
(docs/architecture/content-shards.md#originals), under main's sweep's guards (`blob_gc`).
Postgres mode only: the masking pass reaches a shard through the content directory, which
only the Postgres authority has, and ClickHouse-only and Loom Lite never import this module;
their originals stay main's sweep's.

For each namespace of the run with an original on the shard, in an order drawn at random
each pass, a page of `shard_blobs.PAGE` originals at a time and at most `PAGES` pages:

1. reads the page: each upload original no live version names and each hold's copy, none of
   whose rows was written within `document_blob_min_age_seconds`, as main's sweep waits;
2. reads the namespace's legal holds next to the delete: with one active, its uploads all
   stay, as main's sweep skips a held namespace whole, since the originals of a held
   document's older and deleted versions stay with it; a copy stays while its hold is
   active. A namespace whose holds cannot be read keeps everything;
3. reads from Postgres the originals an open ingestion job of the namespace names and those
   an unexpired upload of it holds, and keeps them (`pg_uploads.shard_keeps`);
4. deletes the rest in one delete, which repeats the grace and, for an upload, the check
   that no live version names it, so an original stored again or named again since the
   read keeps what it needs.

A user erasure's step deletes the user's originals itself (`content_erasure`), and so does
a move's take-back of its copy on an erased source (`content_documents`).
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Sequence
from datetime import datetime
from typing import Final

from server.core import ch
from server.core.content_directory import Entry
from server.core.errors import HoldsUnreadableError
from server.knowledge.app import content_holds
from server.knowledge.store import pg_uploads, shard_blobs
from server.knowledge.store.shard_blobs import Original
from server.workers import pass_context

log = logging.getLogger(__name__)

# The pages of a namespace one pass reads, as main's sweep reads a namespace's
# (`blob_gc._MAX_BATCHES`); the next pass reads the rest, the deleted ones gone.
PAGES: Final = 25  # not a setting: as main's sweep


async def sweep(c: ch.ContentShardClient, entries: Sequence[Entry], before: datetime) -> int:
    """Delete the originals of `entries`, the namespaces of a masking run on the shard
    behind `c`, that none of them needs any more, none of whose rows was written at or after
    `before`, main's sweep's grace ago by the shard's clock. The originals its deletes
    named."""
    by_key = {(e.org_id, e.ns_id): e for e in entries}
    found = await shard_blobs.namespaces_with_originals(c, list(by_key))
    deleted = 0
    for key in secrets.SystemRandom().sample(sorted(found), len(found)):
        deleted += await _sweep_namespace(c, by_key[key], before)
    return deleted


async def _sweep_namespace(c: ch.ContentShardClient, entry: Entry, before: datetime) -> int:
    """Up to `PAGES` pages of `entry`'s originals (steps 1 to 4): the originals its deletes
    named."""
    deleted = 0
    after = shard_blobs.START
    for _ in range(PAGES):
        pass_context.check_stop()
        page = await shard_blobs.unneeded(c, entry.org_id, entry.ns_id, before, after)
        if not page:
            break
        doomed = await _spared(entry, page)
        if doomed is None:
            break
        await shard_blobs.delete_unneeded(c, entry.org_id, entry.ns_id, doomed, before)
        deleted += len(doomed)
        if len(page) < shard_blobs.PAGE:
            break
        after = page[-1]
    return deleted


async def _spared(entry: Entry, page: Sequence[Original]) -> list[Original] | None:
    """Of `page`, the originals no active hold of `entry`'s namespace keeps and no open job
    or unexpired upload of it needs (steps 2 and 3); None when its holds cannot be read."""
    try:
        holds = await content_holds.read(entry)
    except HoldsUnreadableError:
        log.info(
            "content originals: namespace %d of org %d keeps its originals while its holds "
            "cannot be read",
            entry.ns_id,
            entry.org_id,
        )
        return None
    active = set(holds.numbers)
    doomed = [
        o for o in page if (o.hold_no == 0 and not holds.any()) or o.hold_no not in {0, *active}
    ]
    if not any(o.hold_no == 0 for o in doomed):
        return doomed
    kept = await pg_uploads.shard_keeps(entry.org, [entry.namespace])
    return [o for o in doomed if o.hold_no != 0 or (entry.namespace, o.sha256) not in kept]


__all__ = ["PAGES", "sweep"]
