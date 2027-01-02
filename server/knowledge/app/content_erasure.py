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
  there, as the `document_people.scrub` step does for documents in Postgres. A document an
  active legal hold names is skipped, with a `hold_waits` row per hold that its bucket's
  writer writes (`cb.Op.CARRY`), so the batch log a restore replays holds it, and the
  release leg runs the step on it once no active hold names it (`finish_waits`).
- A namespace step (`drop_namespaces`) takes every writer lease of a namespace and marks its
  key step while it reads the holds. With no active hold target that applies to it, it
  marks its `placement` rows `dropping` one generation up, then in one Postgres
  transaction reads the holds again, gives the name a fresh `ns_id` and deletes the
  namespace's permission feed rows and source keys. The namespace is writable and empty at
  once; the old id's rows stay under a `dropping` placement, which no read serves, until
  the passes remove them. Under a hold the namespace keeps its `ns_id`: reads leave it out
  while the step re-wraps what the holds keep, deletes the namespace's permission feed rows
  and source keys and ends every version no hold keeps (`_drop_held`, `content_holds`),
  which a content restore ends again (`content_holds.rule_after_restore`). A namespace
  being moved has its move aborted first, and what the target holds of it dropped; after
  the flip, until the move drops its source copy, both copies turn `dropping`, and the
  transaction that gives the fresh id ends the move `dropped`
  (docs/architecture/content-shards.md#moving-a-namespace). It writes no wait: the hold rule
  the release runs ends each version whose key it deleted once no hold keeps it
  (`content_holds.release_holds`).
- A label reach step (`end_label_reached_on_shards`, the shard part of
  `label_reached.erase`) ends through the same writers the versions of a namespace's
  documents that an erased label name reaches and the erasure's plan admits: every version
  of a document whose latest version it takes, the taken versions alone of one whose latest
  version stays. A document an active legal hold names is skipped, with a `hold_waits` row
  per hold of the scope `label_reached` that names those versions. Their originals stay, as
  the user step's do: a shard deletes an original only with its namespace's drop.
- A speaker erasure's steps (`content_speaker`) end the versions of the documents they
  change through the same writers (`end_versions`), and write a held document's waits
  through them too (`write_waits`), as its release writes the decision keys it notes on a
  wait.
- The release leg (`finish_waits`) runs a wait once no active hold names its document, by
  the scope its row names: the user step for a user's; a speaker erasure's release for
  one of its scopes (`speaker_saga.release_on_shard`, `release_ends_on_shard`), whose
  removal requests resolve once nothing of it waits; and for a namespace's, a list's or a
  label reach's, whose waits the cutover carries from the cell or a label reach step
  writes, an `erased` head on each version the row names. A version written after those is
  no erasure's and stays.

Holds that cannot be read hold everything: a step answers `HoldsUnreadableError`, and the
saga runs it again without counting the attempt.
"""

from __future__ import annotations

import logging
import secrets
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any, Final
from uuid import UUID

from server.auth.grant_claims import account_change
from server.core import ch, content_directory, content_placement, org_registry, pg
from server.core.content_directory import Entry, ShardRefused
from server.core.errors import (
    BackendUnavailableError,
    HoldsUnreadableError,
    MoveHoldsWriters,
    NamespaceRestoring,
)
from server.core.leases import RowLease
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.erasure.app.label_reach import WAIT_SCOPE
from server.erasure.domain.held_scope import SPEAKER_SCOPES, SPEAKER_WAIT
from server.erasure.domain.scopes import ERASED
from server.knowledge.app import content_holds, content_move_abort, content_writer
from server.knowledge.app.writer_client import WriterStarting
from server.knowledge.domain import content_batch as cb
from server.knowledge.store import (
    content_moves,
    permission_feeds,
    shard_erasure,
    shard_holds,
    shard_writes,
    source_keys,
)
from server.knowledge.store.shard_erasure import Reach, ReachedDocument
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# The lease kinds this module takes (the fault gate's census): the writer leases of a
# namespace its erasure step holds.
LEASE_KINDS: Final = ("content-writer",)

# The ledger mark of the running saga's step, in the transaction of its key deletion.
Mark = Callable[[Any], Awaitable[None]]


# -- the user step -----------------------------------------------------------------------


async def erase_user(org: str, user_id: str, spellings: Sequence[str], *, saga: str = "") -> int:
    """End every version of `org`'s content namespaces whose newest head is `user_id`'s,
    and write `<erased>` in each person column that names one of `spellings` on the newest
    head of every other version that is not erased, a page of
    `content_erasure_page_versions` versions of a shard at a time; a document an active hold
    names is skipped, with a `hold_waits` row naming the erasure `saga`. The heads written.
    A namespace being dropped is left to its own erasure. Any namespace of the org being
    restored when the step starts fails the step, which runs again, and so does a namespace
    being restored when a page that read it is about to write, or one moved since the page
    read it (`_check_still_placed`), or one whose move holds the writers the page writes
    through (`MoveHoldsWriters`, whose attempt the saga gives back)."""
    entries = await content_directory.org_entries(org)
    if any(e.state == "restoring" for e in entries):
        raise _restoring("a content namespace of the org")
    by_shard: dict[int, list[Entry]] = defaultdict(list)
    for e in entries:
        if e.state != "dropping":
            for shard_id in e.shard_ids():
                by_shard[shard_id].append(e)
    names = sorted({s.lower() for s in spellings})
    erasure = content_holds.erasure_id(saga)
    written = 0
    for shard_id, placed in by_shard.items():
        written += await _erase_user_on(shard_id, placed, user_id, names, erasure)
    return written


async def _erase_user_on(
    shard_id: int,
    entries: Sequence[Entry],
    user_id: str,
    names: Sequence[str],
    erasure: UUID,
    doc_keys: Sequence[bytes] = (),
) -> int:
    by_id = {e.ns_id: e for e in entries}
    shard = await content_directory.writer_client(shard_id)
    # Only the shard that owns a document decides by its heads (`Entry.owned`); the writer
    # copies the step's heads to a split's source copy
    # (`content_writer._send_to_source_copies`).
    owned = content_directory.owned_keys(entries, shard_id)
    holds: dict[int, content_holds.Holds] = {}
    written = 0
    after = shard_erasure.START
    while True:
        limit = int(settings.content_erasure_page_versions)
        page = await shard_erasure.naming(
            shard,
            entries[0].org_id,
            list(by_id),
            user_id,
            names,
            limit,
            after=after,
            doc_keys=doc_keys,
            owned=owned,
        )
        by_ns: dict[int, list[shard_erasure.Naming]] = defaultdict(list)
        for v in page:
            by_ns[v.ns_id].append(v)
        for ns_id, versions in by_ns.items():
            entry = by_id[ns_id]
            if ns_id not in holds:
                holds[ns_id] = await content_holds.read(entry)
            written += await _erase_versions(entry, shard, holds[ns_id], versions, user_id, erasure)
        if len(page) < limit:
            return written
        after = page[-1].key


async def _erase_versions(
    entry: Entry,
    shard: ch.ContentShardClient,
    holds: content_holds.Holds,
    versions: Sequence[shard_erasure.Naming],
    user_id: str,
    erasure: UUID,
) -> int:
    """End or scrub `versions` of `entry` but those of a document an active hold names, each
    of which gets a `hold_waits` row per hold first: the heads written."""
    named = {}
    if holds.any():
        named = await shard_holds.named(
            shard, entry.org_id, entry.ns_id, holds.shard, {v.doc_key for v in versions}
        )
    # After the page's reads and before its writes, so what it read was the owner's.
    await _check_still_placed(entry)
    waits = _waits(entry, versions, named, user_id, erasure)
    changes = [_user_entry(v) for v in versions if v.doc_key not in named]
    # The waits go apart: an erasure step's batch holds only its own.
    await _submit(entry, waits)
    await _submit(entry, changes)
    return len(changes)


async def _submit(entry: Entry, entries: Sequence[cb.Entry]) -> None:
    """`entries` of an erasure step through `entry`'s writer. A version refused would stay
    unerased, and a wait refused would never run: BackendUnavailableError for a refusal,
    and the step runs again; MoveHoldsWriters while a move holds the writers."""
    if not entries:
        return
    async with writers_moved(entry):
        refused = await content_writer.submit(entry, entries)
    if any(refused):
        raise BackendUnavailableError(
            "a content writer refused an erasure entry: the erasure runs again",
            retry_after_s=5,
        )


@asynccontextmanager
async def writers_moved(entry: Entry) -> AsyncIterator[None]:
    """MoveHoldsWriters, whose attempt the saga gives back, for a WriterStarting the block
    raises while a move holds `entry`'s writers."""
    try:
        yield
    except WriterStarting as e:
        if not await _moving(entry):
            raise
        # A move holds the moved buckets' writers from its step 4 to its flip, a split for
        # its range's recount, longer than the attempts a saga has.
        raise MoveHoldsWriters(
            f"content namespace {quoted_name(entry.namespace)} is being moved: the "
            "erasure runs again once the move hands its writers back"
        ) from e


async def end_versions(entry: Entry, ends: Sequence[tuple[str, int]]) -> None:
    """An `erased` head, through the writer, on each `(source_uri, content_version)` of
    `ends`: the speaker step's end of the versions of a document it rewrote or whose head is
    gone (`content_speaker`). Checked against the placement the step read first."""
    if not ends:
        return
    await _check_still_placed(entry)
    await _submit(
        entry,
        [cb.Entry(uri, cb.Op.ERASE, content_version=v, erasure=True) for uri, v in ends],
    )


async def placed(org: str, namespaces: Sequence[str]) -> list[Entry]:
    """The directory rows of those of `namespaces` of `org` on content shards, which a label
    reach or speaker step runs on, a namespace being dropped left to its own erasure.
    NamespaceRestoring while one is being restored: its leases would refuse the step's
    writes, and the step runs again once the restore ends."""
    if not namespaces:
        return []
    entries = await content_directory.org_entries(org, namespaces)
    for e in entries:
        if e.state == "restoring":
            raise _restoring(f"content namespace {quoted_name(e.namespace)}")
    return [e for e in entries if e.state != "dropping"]


async def write_waits(entry: Entry, waits: Sequence[cb.Entry]) -> None:
    """The carries of the `hold_waits` rows of a speaker step's held documents
    (`content_speaker.wait`), or of the waits its release notes decision keys on
    (`note_decisions`), through `entry`'s writer, apart from the step's other entries,
    checked against the placement the step read first."""
    if not waits:
        return
    await _check_still_placed(entry)
    await _submit(entry, waits)


async def _submit_batches(entry: Entry, ends: Sequence[cb.Entry]) -> None:
    """`ends` through `_submit`, `content_erasure_page_versions` a batch, the setting read
    before each batch, so a live change applies to the next one."""
    at = 0
    while at < len(ends):
        size = int(settings.content_erasure_page_versions)
        await _submit(entry, ends[at : at + size])
        at += size


async def _check_still_placed(entry: Entry) -> None:
    """BackendUnavailableError when `entry`'s namespace is being restored, or is no longer
    on the shards and at the generation the step read it: a restore keeps both until it
    ends, and its leases would refuse the page's writes at the writer; a shard a flip since
    took documents from no longer decides them (`Entry.owned`). The step runs again on the
    row as it is then. A row renumbered or gone since is the namespace step's."""
    for now in await content_directory.org_entries(entry.org, [entry.namespace]):
        if now.ns_id != entry.ns_id:
            continue
        if now.state == "restoring":
            raise _restoring(f"content namespace {quoted_name(entry.namespace)}")
        if not now.placed_like(entry):
            raise BackendUnavailableError(
                f"content namespace {quoted_name(entry.namespace)} moved while an erasure "
                "read it: the erasure runs again",
                reason="namespace_moved",
                retry_after_s=1,
            )


async def _moving(entry: Entry) -> bool:
    """Whether `entry`'s namespace is being moved now."""
    rows = await content_directory.org_entries(entry.org, [entry.namespace])
    return any(now.ns_id == entry.ns_id and now.state == "moving" for now in rows)


def _restoring(what: str) -> NamespaceRestoring:
    return NamespaceRestoring(
        f"{what} is being restored: the erasure runs again once the restore ends"
    )


def _waits(
    entry: Entry,
    versions: Sequence[shard_erasure.Naming],
    named: Mapping[bytes, Sequence[int]],
    user_id: str,
    erasure: UUID,
) -> list[cb.Entry]:
    """A carry of the `hold_waits` rows of each document of `versions` that holds of `named`
    name, a row per hold, on one of its versions of the page."""
    first: dict[bytes, shard_erasure.Naming] = {}
    for v in versions:
        if v.doc_key in named:
            first.setdefault(v.doc_key, v)
    return [
        cb.Entry(
            v.source_uri,
            cb.Op.CARRY,
            content_version=v.content_version,
            rows={
                "hold_waits": tuple(
                    content_holds.wait_row(entry, h, erasure, k, user_id, done=False)
                    for h in named[k]
                )
            },
        )
        for k, v in sorted(first.items())
    ]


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


async def finish_waits(result: content_holds.Released, stop_at: float) -> None:
    """The release leg's run of the erasures a hold kept documents from: on each shard no
    restore replaced, each namespace with waiting rows, the step of each wait's scope run on
    each waiting document no active hold names any more (`_run_waits`), and its rows written
    done, until `stop_at` (monotonic). A shard that cannot be read, or a namespace whose
    holds cannot be read or whose run fails, is left for a later pass; a shard's or a run's
    failure is noted on the pass. A pass takes the shards, and a shard's namespaces, in an
    order it draws whole at random, and walks the waits of a namespace with more than a page
    of them from one drawn at random and round once. Every pass reads the waits a hold still
    names again, so each shard has a share of the time left, and each namespace a share of
    its shard's (`_share`): a walk stops after the page that passes its share, so the waits
    that outlast one take no more than that page from the walks after theirs, and a walk
    from a fixed start would never reach the waits after them. `left` is set for a shard the
    time ran out before, for a namespace its shard's share ran out before, and by a walk its
    share cuts over waits no hold names (`_finish_on`)."""
    shards = _drawn_order(await content_directory.serving_shards())
    for at, shard_id in enumerate(shards):
        if (share := _share(stop_at, len(shards) - at)) is None:
            result.left = True
            return
        try:
            await _finish_shard(shard_id, result, share)
        except Exception as e:  # noqa: BLE001 — one shard's failure leaves the rest to run
            pass_context.note_failure(e, "content hold waits shard")
            log.warning("content erasure: waits on shard %d left: %s", shard_id, e)
            result.failed.append(f"shard {shard_id}")


def _drawn_order[T](items: Sequence[T]) -> list[T]:
    """`items` in an order drawn at random, every order as likely as another: each place
    takes one drawn from those no earlier place took."""
    order = list(items)
    for at in range(len(order) - 1):
        pick = at + secrets.randbelow(len(order) - at)
        order[at], order[pick] = order[pick], order[at]
    return order


def _share(stop_at: float, walks: int) -> float | None:
    """The stop time of the next of the `walks` left before `stop_at` (monotonic): the time
    left split evenly among them as it starts, so a walk that ends early passes its time on
    to those after it. None once `stop_at` passed."""
    now = time.monotonic()
    return None if now >= stop_at else now + (stop_at - now) / walks


async def _finish_shard(shard_id: int, result: content_holds.Released, stop_at: float) -> None:
    """`finish_waits` on shard `shard_id` until `stop_at`, the shard's share, with each
    org's directory rows read once for the shard. A namespace on none of the shard's
    buckets, such as a whole move's source copy until its drop, keeps its waits there for
    the shard that holds it. An org a move between cells fences keeps them for the cell that
    serves it after the flip: both cells reach the shard, and only one runs them. While the
    cell gate is shut, when this process's listing may be older than such a fence, the walk
    ends without setting `left`."""
    c = await content_directory.writer_client(shard_id)
    entries: dict[str, dict[int, Entry]] = {}
    waiting = _drawn_order(await shard_holds.waiting_namespaces(c, secrets.randbits(63)))
    for at, listed in enumerate(waiting):
        if (share := _share(stop_at, len(waiting) - at)) is None:
            result.left = True
            return
        org = listed.org
        if org_registry.gate_shut():
            return
        if org_registry.fenced(org):
            continue
        if org not in entries:
            entries[org] = {e.ns_id: e for e in await content_directory.org_entries(org)}
        entry = entries[org].get(listed.ns_id)
        if entry is None or entry.state != "active" or shard_id not in entry.shard_ids():
            continue
        try:
            await _finish_on(entry, shard_id, c, result, share, listed)
        except HoldsUnreadableError as e:
            log.warning("content erasure: waits of %s left: %s", log_value(org), e)
            result.unreadable += 1
        except Exception as e:  # noqa: BLE001 — one namespace's failure leaves the rest to run
            pass_context.note_failure(e, "content hold waits namespace")
            log.warning("content erasure: waits of %s left: %s", log_value(org), e)
            result.failed.append(f"{org}/{entry.namespace}")


async def _finish_on(
    entry: Entry,
    shard_id: int,
    c: ch.ContentShardClient,
    result: content_holds.Released,
    stop_at: float,
    listed: shard_holds.WaitingNamespace,
) -> None:
    """`finish_waits` on one namespace's waiting rows on the shard behind `c`, a page of
    `content_hold_release_page` at a time in key order, until they or `stop_at`, the
    namespace's share, run out: from the first where they fit a page, else from past the one
    `listed` drew, round to the first and on to it. A walk the share cuts sets `left` when
    the shard's own waits it read last held one no hold names, which those after them in key
    order may too: waits a hold still names are no work a pass can do at once, and those
    another shard owns are run by its walk."""
    holds = await content_holds.read(entry)
    after, upto = shard_holds.WAIT_START, shard_holds.WAIT_END
    round_to: tuple[int, UUID, bytes] | None = None
    if listed.count > int(settings.content_hold_release_page):
        after = round_to = listed.drawn
    freeing = False
    while True:
        page = int(settings.content_hold_release_page)
        waits = await shard_holds.waiting(
            c, entry.org_id, entry.ns_id, page, after=after, upto=upto
        )
        # A split's source copy keeps the moved buckets' waits: the shard that owns a
        # document runs its waits (`Entry.owned`).
        mine = [w for w in waits if entry.shard_of(w.doc_key) == shard_id]
        # A wait of a scope this build has no step for waits for a build that has one: its
        # done row would end an erasure that never ran.
        runnable: list[shard_holds.Waiting] = []
        unrun: set[str] = set()
        for w in mine:
            if w.scope_type in content_holds.SHARD_SCOPES:
                runnable.append(w)
            else:
                unrun.add(w.scope_type)
        if unrun:
            log.warning(
                "content erasure: waits of %s left for a build that runs their scopes: %s",
                entry.quoted(),
                log_value(", ".join(sorted(unrun))),
            )
        still = await shard_holds.named(
            c, entry.org_id, entry.ns_id, holds.shard, {w.doc_key for w in runnable}
        )
        free = [w for w in runnable if w.doc_key not in still]
        left = await _run_waits(entry, shard_id, c, free)
        ran = [w for w in free if (w.erasure, w.doc_key) not in left]
        # A done row goes to the shard alone: a restore that loses it, or replays its wait
        # above it, leaves the wait to a later pass, whose step finds nothing left to end.
        await shard_holds.insert_waits(
            c,
            [
                content_holds.wait_row(
                    entry,
                    w.hold,
                    w.erasure,
                    w.doc_key,
                    w.user_id,
                    done=True,
                    scope_type=w.scope_type,
                    versions=w.versions,
                    decision_keys=w.decision_keys,
                )
                for w in ran
            ],
        )
        await _speaker_waits_done(entry.org, ran)
        result.waits += len(ran)
        if mine:  # an empty read, or one of another shard's waits alone, says nothing
            freeing = bool(free)
        if len(waits) == page:
            last = waits[-1]
            after = (last.hold, last.erasure, last.doc_key)
        elif round_to is None:
            return
        else:  # past the last wait: round to the first, and on to the one drawn
            after, upto, round_to = shard_holds.WAIT_START, round_to, None
        if time.monotonic() >= stop_at:
            result.left |= freeing
            return


async def _run_waits(
    entry: Entry, shard_id: int, c: ch.ContentShardClient, free: Sequence[shard_holds.Waiting]
) -> set[tuple[UUID, bytes]]:
    """The step of each erasure of `free`, waits no hold names any more, on their documents
    by the scope its row names: the user step of a user's; a speaker erasure's release
    (`speaker_saga.release_on_shard` of the person's own documents, `release_ends_on_shard`
    of its derived and added ones); and the end of the versions the row of any other scope
    names (`_end_named`). The (erasure, document) waits left for a later pass."""
    # in-body: saga_steps and content_speaker import this module, and the speaker saga
    # imports saga_steps
    from server.erasure.app import speaker_saga
    from server.erasure.app.saga_steps import folded_spellings
    from server.knowledge.app import content_speaker

    by_user: dict[tuple[UUID, str], set[bytes]] = defaultdict(set)
    own: dict[UUID, dict[bytes, list[shard_holds.Waiting]]] = defaultdict(dict)
    ends: dict[UUID, list[shard_holds.Waiting]] = defaultdict(list)
    named: list[shard_holds.Waiting] = []
    for w in free:
        if w.scope_type == content_holds.USER_SCOPE:
            by_user[(w.erasure, w.user_id)].add(w.doc_key)
        elif w.scope_type == SPEAKER_WAIT:
            own[w.erasure].setdefault(w.doc_key, []).append(w)
        elif w.scope_type in SPEAKER_SCOPES:
            ends[w.erasure].append(w)
        else:
            named.append(w)
    for (erasure, user_id), doc_keys in sorted(by_user.items()):
        names = await folded_spellings(entry.org, user_id)
        await _erase_user_on(shard_id, [entry], user_id, names, erasure, sorted(doc_keys))
    left: set[tuple[UUID, bytes]] = set()
    for erasure, by_doc in sorted(own.items()):
        docs = {
            k: content_speaker.Freed(
                tuple(sorted({w.hold for w in ws})),
                frozenset(key for w in ws for key in w.decision_keys),
            )
            for k, ws in by_doc.items()
        }
        kept = await speaker_saga.release_on_shard(entry, str(erasure), docs)
        left |= {(erasure, k) for k in kept}
    for erasure, ws in sorted(ends.items()):
        waits = [(w.doc_key, w.scope_type, w.versions) for w in ws]
        await speaker_saga.release_ends_on_shard(entry, str(erasure), waits)
    await _end_named(entry, c, named)
    return left


async def _speaker_waits_done(org: str, ran: Sequence[shard_holds.Waiting]) -> None:
    """The removal requests of the speaker erasures whose waits `ran` finished, resolved
    once nothing of them waits, as the cell's `speaker` release hook does
    (`removal_requests.after_waits_done`)."""
    erasures = sorted({str(w.erasure) for w in ran if w.scope_type in SPEAKER_SCOPES})
    if not erasures:
        return
    from server.knowledge.app import removal_requests  # in-body, as the speaker saga

    try:
        await removal_requests.after_waits_done(org, erasures)
    except Exception as e:  # noqa: BLE001 — the waits stay done, as the cell's hook leaves them
        log.warning("content erasure: removal requests not finished: %s", type(e).__name__)


async def _end_named(
    entry: Entry, c: ch.ContentShardClient, waits: Sequence[shard_holds.Waiting]
) -> None:
    """An `erased` head, through the writer, on each version the rows of `waits` name whose
    newest head is not `erased` already, `content_erasure_page_versions` a batch, as the
    user step's pages."""
    named: dict[bytes, set[int]] = defaultdict(set)
    for w in waits:
        if w.versions:
            named[w.doc_key].update(w.versions)
    heads = await shard_writes.heads_of(c, entry.org_id, entry.ns_id, named)
    ends = [
        cb.Entry(
            str(h.row["source_uri"]), cb.Op.ERASE, content_version=h.content_version, erasure=True
        )
        for h in sorted(heads, key=lambda h: (h.doc_key, h.content_version))
        if h.state != "erased" and h.content_version in named[h.doc_key]
    ]
    if not ends:
        return
    # After the reads and before the writes, so what they read was the owner's.
    await _check_still_placed(entry)
    await _submit_batches(entry, ends)


# -- the label reach step ------------------------------------------------------------------


async def end_label_reached_on_shards(
    entry: Entry,
    sets: Sequence[int],
    entries: Sequence[str],
    admitted: Sequence[int] | None,
    *,
    saga: str = "",
) -> tuple[int, dict[bytes, tuple[int, ...]]]:
    """End through `entry`'s writers the versions of its documents whose newest head row
    holds a label set of `sets` or a removal entry of `entries`, of the sets `admitted`
    admits (None: every one): every version of a document whose latest version it takes,
    the taken ones alone of one whose latest version stays (`shard_erasure.label_reached`),
    a page of `_reached_pages` at a time. A document an active hold names is skipped, with a
    `hold_waits` row per hold of the scope `label_reached` that names the erasure `saga` and
    those versions, whose release ends them (`finish_waits`). A page fails the step, as a
    user step's does, when its namespace was restored or moved since its read
    (`_check_still_placed`), or while a move holds its writers (`_submit`). The versions
    ended, and the versions each held document's waits name, by document key."""
    erasure = content_holds.erasure_id(saga)
    ended = 0
    held: dict[bytes, tuple[int, ...]] = {}
    async for page, named in _reached_pages(entry, Reach.of(sets, entries, admitted)):
        await _check_still_placed(entry)
        waits = [
            _reach_waits(entry, d, named[d.doc_key], erasure) for d in page if d.doc_key in named
        ]
        ends = [
            cb.Entry(d.source_uri, cb.Op.ERASE, content_version=v, erasure=True)
            for d in page
            if d.doc_key not in named
            for v in d.versions
        ]
        # The waits go apart: an erasure step's batch holds only its own.
        await _submit(entry, waits)
        await _submit_batches(entry, ends)
        ended += len(ends)
        held |= {d.doc_key: d.versions for d in page if d.doc_key in named}
    return ended, held


async def outside_on_shards(
    entry: Entry,
    sets: Sequence[int],
    entries: Sequence[str],
    admitted: Sequence[int] | None,
    *,
    held: Mapping[bytes, Sequence[int]],
) -> int:
    """The versions of `entry`'s documents on its shards that `sets` and `entries` reach
    and `admitted` leaves, less those the waits of the held documents `held` name, which
    their release ends (`shard_erasure.count_outside`): none when every set is admitted."""
    if admitted is None:
        return 0
    reach = Reach.of(sets, entries, admitted)
    n = 0
    for shard_id in entry.shard_ids():
        c = await content_directory.writer_client(shard_id)
        leaving = {k: vs for k, vs in held.items() if entry.shard_of(k) == shard_id}
        owned = content_directory.owned_keys([entry], shard_id)
        n += await shard_erasure.count_outside(
            c, entry.org_id, entry.ns_id, reach, leaving=leaving, owned=owned
        )
    return n


async def left_on_shards(
    entry: Entry, sets: Sequence[int], entries: Sequence[str], admitted: Sequence[int] | None
) -> int:
    """The versions `end_label_reached_on_shards` would end now on `entry`'s shards, read as
    it reads them, of the documents no active hold names: those stored after its read."""
    n = 0
    async for page, named in _reached_pages(entry, Reach.of(sets, entries, admitted)):
        n += sum(len(d.versions) for d in page if d.doc_key not in named)
    return n


async def _reached_pages(
    entry: Entry, reach: Reach
) -> AsyncIterator[tuple[list[ReachedDocument], dict[bytes, tuple[int, ...]]]]:
    """The documents of `entry` with a version `reach` takes, on each of its shards those the
    shard owns (`Entry.owned`), in pages of `content_label_reach_page_documents` in key
    order, none empty. Each page comes with the numbers of the active holds that name each
    of its held documents, by document key (`shard_holds.named`). HoldsUnreadableError when
    the holds cannot be read."""
    holds = await content_holds.read(entry)
    for shard_id in entry.shard_ids():
        c = await content_directory.writer_client(shard_id)
        owned = content_directory.owned_keys([entry], shard_id)
        after: bytes | None = None
        while True:
            limit = int(settings.content_label_reach_page_documents)
            page = await shard_erasure.label_reached(
                c, entry.org_id, entry.ns_id, reach, limit, after=after, owned=owned
            )
            if not page:
                break
            keys = [d.doc_key for d in page]
            yield page, await shard_holds.named(c, entry.org_id, entry.ns_id, holds.shard, keys)
            if len(page) < limit:
                break
            after = page[-1].doc_key


def _reach_waits(entry: Entry, d: ReachedDocument, holds: Sequence[int], erasure: UUID) -> cb.Entry:
    """A carry of the `hold_waits` rows of the held document `d`, one per hold of `holds`,
    of the label reach's scope, each naming the versions the release ends."""
    rows = tuple(
        content_holds.wait_row(
            entry,
            h,
            erasure,
            d.doc_key,
            "-",
            done=False,
            scope_type=WAIT_SCOPE,
            versions=d.versions,
        )
        for h in holds
    )
    return cb.Entry(
        d.source_uri, cb.Op.CARRY, content_version=d.versions[0], rows={"hold_waits": rows}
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
       the bucket count first read: a placement, or an update that adds targets, answers
       ERASURE_RUNNING until the keys are deleted.
    3. With no hold target that applies to the namespace (a mirror takes only its parent's
       `source` targets), each shard's `placement` row turns `dropping` one generation up,
       read back: no head of the old id lands from here, a writer's re-insert of `active` at
       the old generation included, and no read serves it.
    4. Under the claim again, one Postgres transaction reads the holds again, gives the
       name a fresh `ns_id`, `active`, with its leases released and its key step cleared
       (`content_directory.renumber`), ends the old id's flipped move `dropped`
       (`content_moves.end_renumbered`), records the step (`mark`, when given), deletes the
       namespace's permission feed rows and its source keys, last; then the fresh id's
       `placement` rows go in.

    Under a hold target, steps 3 and 4 are `_drop_held`'s. A second read that finds a target
    the first did not refuses before any key goes, and the saga runs the step again. The
    row is read again first, as `drop_namespaces` read every row before the first drop: a
    namespace being moved has its move aborted then, and what the target holds of it marked
    `dropping` (`stop_move`). Step 2 reads the row under the leases and takes it as it is
    there: a move that flipped while the step waited for the leases is dropped on its
    target, and, until the move drops its source copy, step 3 marks the source copy too;
    one that started since refuses the step, which the saga runs again. A namespace being
    restored refuses before step 2; one left `dropping` by a held step that stopped runs
    the step again. A step that fails after it marked the key step clears it in a
    transaction of its own under the claim, and so does a first hold read that cannot read
    the holds. So a hold can be placed while the step waits, or after the saga stops
    retrying, but not once step 3 turned the shards' rows `dropping`: from there no read
    serves the namespace, and only the unheld step can finish it."""
    org, namespace = entry.org, entry.namespace
    entry = await stop_move(entry)
    if entry.state == "restoring":
        raise _restoring(f"content namespace {quoted_name(namespace)}")
    if entry.state not in ("active", "dropping"):  # a move started since the abort
        raise BackendUnavailableError(
            f"content namespace {quoted_name(namespace)} is {entry.state}: the erasure runs again",
            reason=f"namespace_{entry.state}",
            retry_after_s=30,
        )
    owner = await content_holds.owner_of(entry)
    # The leases are taken on the row as read: a writer's read of a `dropping` row refuses.
    leases = content_writer.operation_leases(
        org, namespace, range(entry.writer_buckets), entry=entry
    )
    async with leases as held:
        entry, first = await _begin(entry, owner)
        marked = False
        try:
            if first.any():
                await _drop_held(entry, owner, first, held, mark, saga)
                return
            await mark_dropping(entry)
            marked = True
            async with account_change(org, owner), content_directory.writing() as w:
                if (await content_holds.read_on(w.conn, entry, owner)).any():
                    raise _holds_changed(entry)
                fresh = await _renumber(w, entry, mark, saga)
        except BaseException:
            if not marked:
                await _end_key_step(entry, owner)
            raise
        try:
            await content_placement.insert_placement([fresh])
        except Exception as e:  # noqa: BLE001 — the fresh id's first writer inserts its row
            log.warning("content erasure: placement rows not inserted yet: %s", log_value(e))


async def _begin(entry: Entry, owner: str) -> tuple[Entry, content_holds.Holds]:
    """Step 2: `owner`'s holds read and the key step marked, in one transaction under its
    claim, and the row as read under its lock (`begin_key_step`). Holds that cannot be read
    clear the key step instead, and the step refuses."""
    async with account_change(entry.org, owner), content_directory.writing() as w:
        try:
            first = await content_holds.read_on(w.conn, entry, owner)
        except HoldsUnreadableError as e:
            unread = e
            await content_directory.end_key_step(w, entry)
        else:
            return await content_directory.begin_key_step(w, entry), first
    raise unread


def _holds_changed(entry: Entry) -> BackendUnavailableError:
    return BackendUnavailableError(
        f"a legal hold target was added for content namespace {quoted_name(entry.namespace)} "
        "while its erasure read the holds: the step runs again",
        reason="holds_changed",
        retry_after_s=1,
    )


async def _drop_held(
    entry: Entry,
    owner: str,
    first: content_holds.Holds,
    held: Sequence[RowLease],
    mark: Mark | None,
    saga: str,
) -> None:
    """Steps 3 and 4 under an active hold, which keep the namespace's `ns_id`:

    3. The directory row turns `dropping`, so reads leave the namespace out; each
       `held_keys` row a document target lacks is written through the namespace's writer
       under the step's leases `held`, and read back; the source keys the source and
       repository targets keep are read from the heads.
    4. Under the claim, one Postgres transaction reads the holds again, refusing on a
       target the first read did not find; gives each hold with a source or repository
       target a key where it has none, re-wraps under it each source key it keeps, clears
       the key step, records the step (`mark`), deletes the namespace's permission feed
       rows, and deletes its source keys, last. Then every version whose sealing key is
       gone and that no active hold keeps gets an `erased` head, the namespace is marked
       for the recount, and its directory row turns `active` again, the step's
       acknowledgement.

    The rule reads only current heads, keys and holds, so a step that stops anywhere runs
    again from step 2 to the same end."""
    org, namespace = entry.org, entry.namespace
    if entry.state != "dropping":
        async with account_change(org, owner), content_directory.writing() as w:
            await content_directory.set_state(w, org, namespace, "dropping")
    await content_holds.write_held_keys(entry, first, held)
    kept = await content_holds.kept_source_keys(entry, first)
    async with account_change(org, owner), content_directory.writing() as w:
        again = await content_holds.read_on(w.conn, entry, owner)
        # A target added since the first read, by a placement or an update, keeps versions
        # whose keys the step did not read: it deletes nothing and runs again.
        if not first.shard.covers(again.shard):
            raise _holds_changed(entry)
        await content_holds.rewrap(w.conn, entry, again, kept)
        await content_directory.end_key_step(w, entry)
        if mark is not None:
            await mark(w.conn)
        await permission_feeds.delete_namespaces(w.conn, org, [namespace])
        await source_keys.delete_namespace_keys(w.conn, org, [namespace], saga)
    await content_holds.apply_rule(entry, again)
    async with account_change(org, owner), content_directory.writing() as w:
        await content_directory.set_state(w, org, namespace, "active")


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
    """Step 4's writes in `w`'s transaction: the fresh `ns_id`, the old id's flipped move
    ended, the step's mark, the namespace's permission feed rows deleted, and its source
    keys deleted, last. The fresh row."""
    old, fresh = await content_directory.renumber(w, entry.org, entry.namespace)
    if old.ns_id != entry.ns_id:
        raise ShardRefused("the namespace changed while its writers were stopped")
    # Step 3 marked both copies of the old id `dropping`: the move has nothing left to do.
    await content_moves.end_renumbered(w.conn, entry.org, entry.namespace, old.ns_id)
    if mark is not None:
        await mark(w.conn)
    await permission_feeds.delete_namespaces(w.conn, entry.org, [entry.namespace])
    await source_keys.delete_namespace_keys(w.conn, entry.org, [entry.namespace], saga)
    return fresh


async def stop_move(entry: Entry, *, left_s: Callable[[], float] | None = None) -> Entry:
    """`entry`'s namespace as its row is now, with no unflipped move: a move found unflipped
    is aborted, and what an aborted move copied to its target is marked `dropping` there
    (`content_move_abort`). A namespace erasure and an org deletion's key step call it
    before they take the namespace's leases. The org deletion passes its time left
    (`left_s`): an abort whose lease takes may run longer, or a drop whose wait for the
    move's last announced write is longer, raises StillSending."""
    entry = await _now(entry)
    if entry.state == "moving":
        await content_move_abort.abort(entry, left_s=left_s)
        entry = await _now(entry)
    found = await content_moves.open_move(entry.org, entry.namespace)
    if found is not None and found.step == content_moves.ABORTED:
        await content_move_abort.drop_aborted(entry, found, left_s=left_s)
    return entry


async def _now(entry: Entry) -> Entry:
    found = await content_directory.org_entries(entry.org, [entry.namespace])
    if not found:
        raise ShardRefused("the namespace's row is gone")
    return found[0]


async def moved_from(entry: Entry) -> list[int]:
    """The source shards of `entry`'s flipped move whose copy the move has not dropped yet:
    a drop of the namespace drops it there too."""
    return [r.shard for r in await content_moves.draining(entry.org, entry.namespace, entry.ns_id)]


async def moved_shards(org: str) -> set[int]:
    """Every shard a move of `org` copied a namespace from or to, ended moves among them:
    an org deletion waits there too for the masking pass to drop what the org left."""
    return await content_moves.org_shards(org)


async def mark_dropping(entry: Entry, shard_ids: Sequence[int] | None = None) -> None:
    """`entry`'s `placement` row on each of its shards, and on the source copy of its
    flipped move until the move drops it, or on each of `shard_ids`, `dropping` one
    generation above it, read back under sequential consistency: a row the masking pass has
    turned `dropped` since reads as taken."""
    dropping = content_placement.placed_row(entry, "dropping", entry.generation + 1)
    if shard_ids is None:
        shard_ids = [*entry.shard_ids(), *await moved_from(entry)]
    for shard_id in dict.fromkeys(shard_ids):
        c = await content_directory.writer_client(shard_id)
        await content_placement.insert(c, [dropping])
        found = (await content_placement.rows(c, entry.org_id, [entry.ns_id])).get(entry.ns_id)
        if found is None or found.state not in ("dropping", "dropped"):
            raise BackendUnavailableError(
                "a content shard did not take a namespace's dropping row: retry",
                reason="namespace_dropping",
                retry_after_s=1,
            )
