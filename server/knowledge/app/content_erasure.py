"""The erasure steps on content namespaces (docs/architecture/content-shards.md#erasure).
Postgres mode only: a step reaches a shard only through a namespace's directory row, which
only the Postgres authority has, and ClickHouse-only and Loom Lite never import this module.

- A user step (`erase_user`) ends every version whose newest head is the user's with an
  `erased` head, written by the writer of the document's bucket ahead of its queued
  batches: forwarded to the process that holds the bucket's lease, or taken where none
  does (`content_writer.submit`). Its commit is the acknowledgement: from then the head
  check refuses every row of the version in every read. The head keeps no key, group or
  person (`cb.ERASED_COLUMNS`). The step scrubs the user's name from the person columns of
  other writers' versions with a head row of the same version that names `<erased>`
  there, as the `document_people.scrub` step does for documents in Postgres.
- A namespace step (`drop_namespaces`) takes every writer lease of a namespace, marks its
  key step while it reads the holds, marks its `placement` rows `dropping` one generation
  up, then in one Postgres transaction reads the holds again, gives the name a fresh
  `ns_id` and deletes the namespace's source keys. The namespace is writable and empty at
  once; the old id's rows stay under a `dropping` placement, which no read serves, until
  the passes remove them.

Under a legal hold a namespace's documents are kept whole: every step that would change
one refuses, as unread holds do, until the hold reads on content shards exist
(`HoldsUnreadable`), and the saga runs it again.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from server.auth.grant_claims import account_change
from server.core import content_directory, content_placement, pg
from server.core.content_directory import Entry, ShardRefused
from server.core.errors import BackendUnavailableError
from server.core.logging_config import log_value
from server.erasure.domain.scopes import ERASED
from server.knowledge.app import content_writer
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.store import pg_legal_holds, shard_erasure, source_keys
from server.knowledge.store.legal_holds import hold_owners
from server.settings import settings

log = logging.getLogger(__name__)

# The ledger mark of the running saga's step, in the transaction of its key deletion.
Mark = Callable[[Any], Awaitable[None]]


async def _refuse_held(conn: Any, entry: Entry) -> None:
    """HoldsUnreadable when the namespace whose holds keep `entry`'s documents has an
    active hold, read on `conn`: the step changes none of them and runs again."""
    owners = await hold_owners(entry.org, [entry.namespace])
    owner = owners.get(entry.namespace, entry.namespace)
    if await pg_legal_holds.active_on(conn, entry.org, [owner]):
        raise HoldsUnreadable(
            f"content namespace {entry.namespace!r} has an active legal hold: its documents "
            "are kept until the hold reads on content shards exist"
        )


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
            async with pg.connection() as conn:
                await _refuse_held(conn, entry)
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
    (`_drop`): the namespaces dropped. With none, the step's mark alone, so a Postgres
    restore's replay leaves a namespace placed after the erasure as it is."""
    entries = await content_directory.org_entries(org, namespaces)
    for entry in entries:
        await _drop(entry, mark=mark, saga=saga)
    if not entries:
        async with pg.transaction() as conn:
            await mark(conn)
    return len(entries)


async def _drop(entry: Entry, *, mark: Mark, saga: str) -> None:
    """The namespace step for `entry`:

    1. Every writer lease of the namespace is taken, handed over by its live holder or taken
       once it expired (`content_writer.take_for_operation`); a write meanwhile answers
       `writer_starting`. The row is read again with them held: a change of its `ns_id` or
       bucket count since the first read fails the step.
    2. Under the namespace's directory row claim, the lock a hold placement writes under,
       one Postgres transaction reads its holds and marks its key step, so a placement
       answers ERASURE_RUNNING until the keys are deleted.
    3. Each shard's `placement` row turns `dropping` one generation up, read back: no head
       of the old id lands from here, a writer's re-insert of `active` at the old
       generation included, and no read serves it.
    4. Under the claim again, one Postgres transaction reads the holds again, gives the
       name a fresh `ns_id`, `active`, with its leases released and its key step cleared
       (`content_directory.renumber`), records the step (`mark`) and deletes the
       namespace's source keys, last; then the fresh id's `placement` rows go in. A hold the
       second read finds that the first did not fails the step, which runs again.

    A namespace with an active hold, being moved or restored, refuses before step 3."""
    org, namespace = entry.org, entry.namespace
    if entry.state != "active":
        raise BackendUnavailableError(
            f"content namespace {namespace!r} is {entry.state}: the erasure runs again after",
            reason=f"namespace_{entry.state}",
            retry_after_s=30,
        )
    taken: list[int] = []

    async def take(bucket: int) -> None:
        await content_writer.take_for_operation(org, namespace, bucket)
        taken.append(bucket)

    try:
        # Every take ends before any fails the step, so each one taken is handed back.
        for found in await asyncio.gather(
            *map(take, range(entry.writer_buckets)), return_exceptions=True
        ):
            if isinstance(found, BaseException):
                raise found
        async with account_change(org, namespace), content_directory.writing() as w:
            await _refuse_held(w.conn, entry)
            await content_directory.begin_key_step(w, entry)
        await _mark_dropping(entry)
        async with account_change(org, namespace), content_directory.writing() as w:
            await _refuse_held(w.conn, entry)
            old, fresh = await content_directory.renumber(w, org, namespace)
            if old.ns_id != entry.ns_id:
                raise ShardRefused("the namespace changed while its writers were stopped")
            await mark(w.conn)
            await source_keys.delete_namespace_keys(w.conn, org, [namespace], saga)
        try:
            await content_placement.insert_placement([fresh])
        except Exception as e:  # noqa: BLE001 — the fresh id's first writer inserts its row
            log.warning("content erasure: placement rows not inserted yet: %s", log_value(e))
    finally:
        for bucket in taken:
            try:
                await content_writer.hand_back(org, namespace, bucket)
            except Exception as e:  # noqa: BLE001 — an unreleased lease expires on its own
                log.warning("content erasure: hand-back failed: %s", log_value(e))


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
