"""The erasure steps on content namespaces (docs/architecture/content-shards.md#erasure).
Postgres mode only: a step reaches a shard only through a namespace's directory row, which
only the Postgres authority has, and ClickHouse-only and Loom Lite never import this module.

- A user step (`erase_user`) ends every version whose newest head is the user's with an
  `erased` head, written by the writer of the document's bucket ahead of its queued
  batches: forwarded to the process that holds the bucket's lease, or taken where none
  does (`content_writer.submit`). Its commit is the acknowledgement: from then the head
  check refuses every row of the version in every read. The head keeps no key, group or
  person (`cb.ERASED_COLUMNS`); one of a `withdrawn` version stays `withdrawn`, so it
  never heads the document. The step scrubs the user's name from the person columns of
  other writers' versions with a head row of the same version that names `<erased>`
  there, as the `document_people.scrub` step does for documents in Postgres.
- A namespace step (`drop_namespaces`) takes every writer lease of a namespace, marks its
  key step while it reads the holds, marks its `placement` rows `dropping` one generation
  up, then in one Postgres transaction reads the holds again, gives the name a fresh
  `ns_id` and deletes the namespace's permission feed rows and source keys. The namespace
  is writable and empty at once; the old id's rows stay under a `dropping` placement,
  which no read serves, until the passes remove them.

Under a legal hold a namespace's documents are kept whole: every step that would change
one refuses, as unread holds do, until the hold reads on content shards exist
(`HoldsUnreadableError`), and the saga runs it again without counting the attempt.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from server.auth.grant_claims import account_change
from server.core import content_directory, content_placement, pg
from server.core.content_directory import Entry, ShardRefused
from server.core.errors import BackendUnavailableError, HoldsUnreadableError
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.erasure.domain.scopes import ERASED
from server.knowledge.app import content_writer
from server.knowledge.domain import content_batch as cb
from server.knowledge.store import permission_feeds, pg_legal_holds, shard_erasure, source_keys
from server.knowledge.store.legal_holds import hold_owners
from server.settings import settings

log = logging.getLogger(__name__)

# The ledger mark of the running saga's step, in the transaction of its key deletion.
Mark = Callable[[Any], Awaitable[None]]


async def _hold_owner(entry: Entry) -> str:
    """The namespace whose holds keep `entry`'s documents: a shadow's target, a mirror's
    namespace, or the namespace itself. A placement on it writes under its claim."""
    owners = await hold_owners(entry.org, [entry.namespace])
    return owners.get(entry.namespace, entry.namespace)


def _under_hold(entry: Entry) -> HoldsUnreadableError:
    """The refusal of a step on a namespace with an active hold: it changes none of its
    documents, and the saga runs it again."""
    return HoldsUnreadableError(
        f"content namespace {quoted_name(entry.namespace)} has an active legal hold: its "
        "documents are kept until the hold reads on content shards exist"
    )


async def held_namespaces(org: str, namespaces: Sequence[str]) -> set[str]:
    """Those of `namespaces` of `org` whose documents an active hold keeps: the masking and
    compaction passes leave them as they are, as the steps refuse them, until the hold reads
    on content shards exist."""
    if not namespaces:
        return set()
    owners = await hold_owners(org, list(namespaces))
    async with pg.connection() as conn:
        held = await pg_legal_holds.active_namespaces(
            conn, org, sorted({owners.get(ns, ns) for ns in namespaces})
        )
    return {ns for ns in namespaces if owners.get(ns, ns) in held}


# -- the user step -----------------------------------------------------------------------


async def erase_user(org: str, user_id: str, spellings: Sequence[str]) -> int:
    """End every version of `org`'s content namespaces whose newest head is `user_id`'s,
    and write `<erased>` in each person column that names one of `spellings` on the newest
    head of every other version that is not erased, a page of
    `content_erasure_page_versions` versions of a shard at a time. The heads written. A
    namespace being dropped is left to its own erasure; one being restored fails the step,
    which runs again."""
    entries = await content_directory.org_entries(org)
    if any(e.state == "restoring" for e in entries):
        raise BackendUnavailableError(
            "a content namespace of the org is being restored: the erasure runs again after",
            reason="namespace_restoring",
            retry_after_s=30,
        )
    by_shard: dict[int, list[Entry]] = defaultdict(list)
    for e in entries:
        if e.state != "dropping":
            for shard_id in e.shard_ids():
                by_shard[shard_id].append(e)
    names = sorted({s.lower() for s in spellings})
    written = 0
    for shard_id, placed in by_shard.items():
        written += await _erase_user_on(shard_id, placed, user_id, names)
    return written


async def _erase_user_on(
    shard_id: int, entries: Sequence[Entry], user_id: str, names: Sequence[str]
) -> int:
    by_id = {e.ns_id: e for e in entries}
    shard = await content_directory.writer_client(shard_id)
    written = 0
    while True:
        limit = int(settings.content_erasure_page_versions)
        page = await shard_erasure.naming(
            shard, entries[0].org_id, list(by_id), user_id, names, limit
        )
        by_ns: dict[int, list[cb.Entry]] = defaultdict(list)
        for v in page:
            by_ns[v.ns_id].append(_user_entry(v))
        for ns_id, changes in by_ns.items():
            entry = by_id[ns_id]
            owner = await _hold_owner(entry)
            async with pg.connection() as conn:
                if await pg_legal_holds.active_on(conn, entry.org, [owner]):
                    raise _under_hold(entry)
            # A version refused would be read again on every page: the step fails instead.
            if any(await content_writer.submit(entry, changes)):
                raise BackendUnavailableError(
                    "a content writer refused an erasure entry: the erasure runs again",
                    retry_after_s=5,
                )
            written += len(changes)
        if len(page) < limit:
            return written


def _user_entry(v: shard_erasure.Naming) -> cb.Entry:
    """The user's own version ends; another writer's version keeps its state and names
    `<erased>` where it named the user."""
    if v.writer:
        return cb.Entry(v.source_uri, cb.Op.ERASE, content_version=v.content_version, erasure=True)
    return cb.Entry(
        v.source_uri,
        cb.Op.SCRUB,
        content_version=v.content_version,
        head=dict.fromkeys(v.named, ERASED),
        erasure=True,
    )


# -- the namespace step ------------------------------------------------------------------


async def drop_namespaces(
    org: str, namespaces: Sequence[str], *, mark: Mark, saga: str = ""
) -> int:
    """The namespace step for each of `namespaces` of `org` that has a directory row
    (`_drop`), one after another: the namespaces dropped. The step's mark goes in the last
    one's key transaction, so a Postgres restore that keeps the mark keeps every drop; with
    no namespace, the mark alone, so a restore's replay leaves a namespace placed after the
    erasure as it is."""
    entries = await content_directory.org_entries(org, namespaces)
    if not entries:
        async with pg.transaction() as conn:
            await mark(conn)
        return 0
    for entry in entries[:-1]:
        await _drop(entry, mark=None, saga=saga)
    await _drop(entries[-1], mark=mark, saga=saga)
    return len(entries)


async def _drop(entry: Entry, *, mark: Mark | None, saga: str) -> None:
    """The namespace step for `entry`:

    1. Every writer lease of the namespace is taken, handed over by its live holder or taken
       once it expired (`content_writer.operation_leases`); a write meanwhile answers
       `writer_starting`.
    2. Under the directory row claim of the namespace whose holds keep its documents, the
       claim a hold placement on it writes under, one Postgres transaction reads those
       holds and marks the key step, refused when the row no longer has the `ns_id` or
       the bucket count first read: a placement answers ERASURE_RUNNING until the keys
       are deleted.
    3. Each shard's `placement` row turns `dropping` one generation up, read back: no head
       of the old id lands from here, a writer's re-insert of `active` at the old
       generation included, and no read serves it.
    4. Under the claim again, one Postgres transaction reads the holds again, gives the
       name a fresh `ns_id`, `active`, with its leases released and its key step cleared
       (`content_directory.renumber`), records the step (`mark`, when given), deletes the
       namespace's permission feed rows and its source keys, last; then the fresh id's
       `placement` rows go in.

    A namespace with an active hold, being moved or restored, refuses before step 3, and
    one whose hold the second read finds refuses before any key goes. A step that fails
    after it marked the key step, under a hold or not, clears it in a transaction of its
    own under the claim. A first hold read that finds a hold also clears a key step left
    by an earlier attempt that stopped. So a hold can be placed while the step waits, or
    after the saga stops retrying."""
    org, namespace = entry.org, entry.namespace
    if entry.state != "active":
        raise BackendUnavailableError(
            f"content namespace {quoted_name(namespace)} is {entry.state}: "
            "the erasure runs again after",
            reason=f"namespace_{entry.state}",
            retry_after_s=30,
        )
    owner = await _hold_owner(entry)
    async with content_writer.operation_leases(org, namespace, range(entry.writer_buckets)):
        async with account_change(org, owner), content_directory.writing() as w:
            held = await _held(w, entry, owner)
            if held:
                await content_directory.end_key_step(w, entry)
            else:
                await content_directory.begin_key_step(w, entry)
        if held:
            raise _under_hold(entry)
        try:
            await _mark_dropping(entry)
            async with account_change(org, owner), content_directory.writing() as w:
                if await _held(w, entry, owner):
                    raise _under_hold(entry)
                fresh = await _renumber(w, entry, mark, saga)
        except BaseException:
            await _end_key_step(entry, owner)
            raise
        try:
            await content_placement.insert_placement([fresh])
        except Exception as e:  # noqa: BLE001 — the fresh id's first writer inserts its row
            log.warning("content erasure: placement rows not inserted yet: %s", log_value(e))


async def _held(w: content_directory.Writing, entry: Entry, owner: str) -> bool:
    """Whether `owner` has an active hold, read in `w`'s transaction."""
    return bool(await pg_legal_holds.active_on(w.conn, entry.org, [owner]))


async def _end_key_step(entry: Entry, owner: str) -> None:
    """Clear the key step of a step that failed after marking it, in a transaction of its
    own under `owner`'s claim. A failure to clear is logged: the saga reads the step's own
    failure, and the next attempt's first hold read marks or clears the step again."""
    try:
        async with account_change(entry.org, owner), content_directory.writing() as w:
            await content_directory.end_key_step(w, entry)
    except Exception as e:  # noqa: BLE001 — the step's own failure is the one the saga reads
        log.warning("content erasure: key step not cleared: %s", log_value(e))


async def _renumber(
    w: content_directory.Writing, entry: Entry, mark: Mark | None, saga: str
) -> Entry:
    """Step 4's writes in `w`'s transaction: the fresh `ns_id`, the step's mark, the
    namespace's permission feed rows deleted, and its source keys deleted, last. The fresh
    row."""
    old, fresh = await content_directory.renumber(w, entry.org, entry.namespace)
    if old.ns_id != entry.ns_id:
        raise ShardRefused("the namespace changed while its writers were stopped")
    if mark is not None:
        await mark(w.conn)
    await permission_feeds.delete_namespaces(w.conn, entry.org, [entry.namespace])
    await source_keys.delete_namespace_keys(w.conn, entry.org, [entry.namespace], saga)
    return fresh


async def _mark_dropping(entry: Entry) -> None:
    """`entry`'s `placement` row on each of its shards `dropping` one generation above it,
    read back under sequential consistency."""
    dropping = content_placement.placed_row(entry, "dropping", entry.generation + 1)
    for shard_id in entry.shard_ids():
        c = await content_directory.writer_client(shard_id)
        await content_placement.insert(c, [dropping])
        found = (await content_placement.rows(c, entry.org_id, [entry.ns_id])).get(entry.ns_id)
        if found is None or found.state != "dropping":
            raise BackendUnavailableError(
                "a content shard did not take a namespace's dropping row: retry",
                reason="namespace_dropping",
                retry_after_s=1,
            )
