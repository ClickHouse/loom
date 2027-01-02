"""The scrub below an anonymized version: removes, under the ClickHouse authority, the
text of every version below the one an `anonymize` expiry wrote and the rows derived
from that text.

An `anonymize` expiry writes a shell over the row: the key, type, tags, times and
provenance stay, and the value reads `[EXPIRED]` (`server/memory/app/expiry.py`). The
versions below the shell still hold the text. A key's pin is the newest version such an
expiry wrote on it (`redaction.history_of_keys`): a stamped row with the shell's hash
whose previous version carries the `anonymize` timer that ran out. The reason a pin
stores is not read, so a shell whose reason a redaction replaced is one, and a copy of a
shell above later text is none: what is removed is never widened by a copy.

`pay` settles a page of keys in two parts, in this order:

- `derived`: lightweight deletes, each sent only when its count finds a row. The operands
  stated beside a text below the pin that the key's live head does not hold, and with any
  such text the key's operands stored with no hash (`redaction_lineage.operands_gone`).
  The typed records of the versions at and below the pin, for a kind's key
  (`curation.purge_kind_records`). The change requests asked on a version below the
  pin, under both names of the key, with the decisions recorded before the pin was
  written (`change_requests.purge_below`); a request on the pin or on a later version
  stays. The key's `memory.set` chunks, by their chunk session, less those a live head
  of the same agent, user and key still writes, with a purge request for the chunk index
  inside the namespace's purge window; a chunk of a captured turn stays. The cached
  `code.ask` answers that quote the key. The heads and the versions are read when it
  runs, so a text a later head holds again keeps its rows.
- `stamp`: the mutations. Each version below the pin that no stamp names is rewritten as
  a redaction rewrites it and stamped with the history reason
  (`expire_reasons.ANONYMIZED_HISTORY_REASON`), in `loom.memory` and then in
  `loom.memory_versions`; a row an expiry stamped that still holds a column a redaction
  clears is cleared and keeps its time and reason (`redaction.stamp_history`). Every
  version keeps its content hash. The stamp on `loom.memory_versions` is written last
  and marks the scrub as made: a pass that stops anywhere before it leaves the key owed,
  and the next one repeats the deletes. After it the namespace takes a write mark and
  leaves a pre-copy of a `loom authority migrate` run; a key paid with nothing left to
  stamp leaves the pre-copy again, since the pass that stamped it may have stopped
  before it did.

A lock that refuses `delete` holds a scrub that has not been made, not the repeat of one
that was: a key with a version to stamp whose live head, under either of its names,
refuses `delete` is left whole and counted, and a key with nothing to stamp has its
deletes repeated whatever lock it holds.

Every delete runs on the journal path `memory.expiry_sweep`, which records nothing: the
shell and the stamp on each version below it are the record, in the memory tables. A
write above the shell starts a new history, which the scrub never reads as below the pin.

`Lap` walks every namespace that holds a candidate key, a page of keys at a time through
`pay`, and sends the stamps: paced, one statement a table for a pass; unpaced, as the
pages fill one. A page that fails for a reason of its own leaves its namespace to a
later lap and the walk goes on, so one namespace holds no other. Logs carry the org, the
namespace and counts, never a key, a user or a session.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, NamedTuple

from server.core import (
    authority_copy,
    ch_errors,
    governance_journal,
    namespace_write_marks,
    naming,
)
from server.core.ch import decision_reads, sequential_reads, statement_timeout
from server.core.datetimes import naive_utc_now
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.memory.app import curation, key_walk
from server.memory.app.set_chunks import set_chunk_identities
from server.memory.domain import lock
from server.memory.domain.expire_reasons import ANONYMIZED_SHA
from server.memory.domain.redaction_lineage import OperandKey, operands_gone
from server.memory.store import change_requests, reads, redaction
from server.memory.store.history import HistoryTarget
from server.memory.store.redaction import Pin, VersionKey
from server.memory.store.rows import IdentityKey, MemoryRow
from server.workers import pass_context

log = logging.getLogger(__name__)

# The journal path of every delete here: housekeeping, with no record of its own.
PATH: Final = "memory.expiry_sweep"
# A page starts only with this much of the pass left: the read of a namespace's
# candidate keys, the read of their versions and heads, then the counts and the deletes
# of the page. A page the pass's deadline cuts leaves the lap where it stood.
# not a setting: what a page is started with, no bound on the page
PAGE_ROOM_S: Final = 120.0
# The deadline of each of a lap's two reads that no key bounds, the next namespace that
# holds a candidate key and a namespace's candidate keys, in place of a read's own, which
# a large table or namespace can pass.
# not a setting: half of a page's room, the rest being its keyed reads and its deletes
PAGE_READ_S: Final = PAGE_ROOM_S / 2
# Once a page has left a version to stamp, the next page starts only with this much more
# of the pass left, for the stamp: its counts and a mutation waited for on each table.
# not a setting: the deadline of one mutation statement, the longer part of a stamp
STAMP_ROOM_S: Final = 300.0
_WALK: Final = "anonymized history scrub"

Heads = Mapping[IdentityKey, MemoryRow]


class Paid(NamedTuple):
    """What `pay` did with a page of keys: the `keys` whose derived deletes ran, the
    derived rows their counts found (`deleted`), the keys a lock held (`locked`), the
    versions `stamped`, and the `rows` left to stamp when the caller stamps them itself."""

    keys: int = 0
    deleted: int = 0
    locked: int = 0
    stamped: int = 0
    rows: tuple[VersionKey, ...] = ()


async def derived(org: str, namespace: str, keys: Sequence[OperandKey]) -> int:
    """Delete the rows derived from the text below the pin of each of `keys`, stored
    under `namespace`, that holds one; returns how many rows the counts found. The pins,
    the versions below them and the keys' live heads are read here, so a text a later
    head holds again keeps its rows. No lock is read: the caller decided the keys."""
    with governance_journal.not_journalled(PATH):
        pins, heads = await _read(org, namespace, keys)
        return await _delete_derived(org, namespace, pins, heads)


async def stamp(rows: Sequence[VersionKey]) -> int:
    """Scrub and stamp the versions `rows` names (`redaction.stamp_history`); returns how
    many of them `loom.memory_versions` held to stamp. After a stamp the namespaces take
    a write mark, so a read answered before it is not reused, and then leave a pre-copy
    of a `loom authority migrate` run (`_leave_copy`). The marks come first: a mark that
    fails is logged and raises nothing, and the pre-copy's read and delete can raise."""
    if not rows:
        return 0
    counts = await redaction.stamp_history(rows, naive_utc_now())
    stamped = counts["loom.memory_versions"]
    if not (stamped or counts["loom.memory"]):
        return 0
    places = sorted({(row[0], row[1]) for row in rows})
    for org, namespace in places:
        await namespace_write_marks.bump(org, namespace, "memory")
    await _leave_copy(places)
    log.info("anonymized history scrub redacted %d versions in %d namespaces", stamped, len(places))
    return stamped


async def _leave_copy(places: Sequence[tuple[str, str]]) -> None:
    """Take the namespaces of `places`, an (org, namespace) each, out of a pre-copy of a
    `loom authority migrate` run, to be copied again scrubbed: a stamp changes no
    version number, so the copy does not take a stamped row again by itself."""
    copy = await authority_copy.marker()
    if copy is None:
        return
    for org in sorted({org for org, _namespace in places}):
        await authority_copy.forget(copy, org, [name for held, name in places if held == org])


async def pay(
    org: str, namespace: str, keys: Sequence[OperandKey], *, honour_locks: bool, stamps: bool
) -> Paid:
    """Settle the keys of `keys`, stored under `namespace`, that hold a pin: the derived
    deletes first, then with `stamps` the stamp of the versions the scrub still owes;
    else those versions come back as `rows` for the caller to stamp. With
    `honour_locks`, a key that has a version to stamp and whose live head under either
    of its names refuses `delete` is left whole and counted; one with nothing to stamp
    has its deletes repeated whatever lock it holds, and its namespace leaves the
    pre-copy again (`_leave_copy`): the pass that stamped the key may have stopped
    before it did."""
    with governance_journal.not_journalled(PATH):
        pins, heads = await _read(org, namespace, keys)
        held = [
            pin
            for pin in pins
            if honour_locks and pin.owed() and _refuses_delete(org, namespace, pin, heads)
        ]
        paid = [pin for pin in pins if pin not in held]
        deleted = await _delete_derived(org, namespace, paid, heads)
    rows = tuple((org, namespace, *pin.key, version) for pin in paid for version in pin.owed())
    stamped = await stamp(rows) if stamps else 0
    if not stamped and any(not pin.owed() for pin in paid):
        await _leave_copy([(org, namespace)])
    return Paid(len(paid), deleted, len(held), stamped, () if stamps else rows)


async def _read(org: str, namespace: str, keys: Sequence[OperandKey]) -> tuple[list[Pin], Heads]:
    """The pins of `keys` and the live heads of the keys that hold one, under both names
    of each: one keyed read of the versions and one strong read of the heads, whatever a
    reader may see. Decision reads: they decide what is deleted and what a lock holds."""
    pins = await redaction.history_of_keys(org, namespace, keys)
    names = naming.key_names(namespace)
    with decision_reads():
        heads = await reads.memory_rows_by_identity_keys(
            [(org, name, *pin.key) for pin in pins for name in names], sequential=True
        )
    return pins, heads


def _refuses_delete(org: str, namespace: str, pin: Pin, heads: Heads) -> bool:
    return any(
        lock.refuses(heads.get((org, name, *pin.key)), "delete")
        for name in naming.key_names(namespace)
    )


async def _delete_derived(org: str, namespace: str, pins: Sequence[Pin], heads: Heads) -> int:
    """The derived deletes of `pins`, each table's sent only when its count finds a row;
    returns the rows the counts found. Any delete moves the namespace's memory write
    mark: a read answered before it is not reused."""
    if not pins:
        return 0
    gone = {
        "operands": await _operands(org, namespace, pins, heads),
        "records": await _records(org, namespace, pins, heads),
        "change_requests": await _change_requests(org, namespace, pins),
        "set_chunks": await _set_chunks(org, namespace, pins),
        "code_answers": await _code_answers(org, pins),
    }
    deleted = sum(gone.values())
    if deleted:
        await namespace_write_marks.bump(org, namespace, "memory")
        log.info(
            "anonymized history scrub deleted %s in %s/%s",
            ", ".join(f"{n} {what}" for what, n in gone.items() if n),
            log_value(org),
            log_value(namespace),
        )
    return deleted


async def _operands(org: str, namespace: str, pins: Sequence[Pin], heads: Heads) -> int:
    """The operands a redaction of each version below a pin would delete, judged by the
    key's live head stored under `namespace` that is not redacted."""
    below = {pin.key: sorted({b.content_sha256 for b in pin.below}) for pin in pins}
    live = {
        pin.key: str(head.content_sha256)
        for pin in pins
        if (head := heads.get((org, namespace, *pin.key))) is not None and head.redacted_at is None
    }
    gone = operands_gone(below, live)
    return await redaction.purge_operand_page(org, namespace, gone) if gone else 0


async def _records(org: str, namespace: str, pins: Sequence[Pin], heads: Heads) -> int:
    """The typed records of the versions at and below each pin of a kind's key, under
    each memory id those versions carry: a key written again after a delete takes a new
    one. A pin of any other memory reads no record table."""
    purged = 0
    for pin in pins:
        live = {
            name: head
            for name in naming.key_names(namespace)
            if (head := heads.get((org, name, *pin.key))) is not None and head.redacted_at is None
        }
        versions = [*(b.version for b in pin.below), pin.version]
        for memory_id in sorted({pin.memory_id, *(b.memory_id for b in pin.below)}):
            target = HistoryTarget(
                namespace=namespace,
                agent=pin.agent,
                user_id=pin.user_id,
                session_id=pin.session_id,
                memory_key=pin.memory_key,
                version=pin.version,
                org=org,
                memory_id=memory_id,
                content_sha256=ANONYMIZED_SHA,
                tags=pin.tags,
                memory_type=pin.memory_type,
            )
            purged += await curation.purge_kind_records(org, target, versions, live)
    return purged


async def _change_requests(org: str, namespace: str, pins: Sequence[Pin]) -> int:
    """The requests asked on a version below each key's pin, and the decisions recorded
    before the pin was written, under both names of the key: a request is filed under
    the name of the head it was refused on, or the target a caller names. One asked on
    the pin or on a later version answers what the key holds from there on, and stays."""
    names = tuple(naming.key_names(namespace))
    return await change_requests.purge_below(org, names, {pin.key: pin.version for pin in pins})


async def _set_chunks(org: str, namespace: str, pins: Sequence[Pin]) -> int:
    """The `memory.set` chunks of the keys' agents and users, less those a live head of
    the same agent, user and key still writes, in any session and under either name: one
    chunk session holds the chunks of them all. The heads are read only for the owners
    that hold a chunk row."""
    reach = await redaction.set_chunk_reach(
        org, namespace, {(pin.agent, pin.user_id, pin.memory_key) for pin in pins}
    )
    if not reach:
        return 0
    sessions = await redaction.live_key_sessions(org, naming.key_names(namespace), list(reach))
    with decision_reads():
        heads = await reads.memory_rows_by_identity_keys(sessions, sequential=True)
    kept: dict[tuple[str, str, str], set[str]] = {owner: set() for owner in reach}
    for (_org, _name, agent, user_id, _session, memory_key), head in heads.items():
        owner = (agent, user_id, memory_key)
        if head.redacted_at is None and owner in kept:
            written = set_chunk_identities(
                head.value, head.memory_type, memory_key, at_least=reach[owner]
            )
            kept[owner] |= {sha for _index, sha in written}
    with sequential_reads(), decision_reads():
        counts = await redaction.run_scrubs(
            redaction.set_chunk_scrubs(org, namespace, kept), apply=True, windowed=True
        )
    return counts.get("loom.memory_chunks", 0)


async def _code_answers(org: str, pins: Sequence[Pin]) -> int:
    """The cached code.ask answers of the org that quote one of the keys."""
    scrubs = redaction.code_answer_scrubs(org, {pin.memory_key for pin in pins})
    with sequential_reads(), decision_reads():
        counts = await redaction.run_scrubs(scrubs, apply=True)
    return counts.get("loom.code_answers", 0)


def _unleft(_after: tuple[str, ...]) -> None:
    """The place a lap that keeps no cursor leaves."""


@dataclass
class Lap:
    """One walk over the candidate keys of every namespace (`redaction.
    anonymized_candidates`): those that hold a row stamped after `since_s`, in epoch
    seconds, and with `full` every key that holds an anonymized version above a version
    no stamp names. `after` is where it starts and, once `run` returns or raises, where
    it stands: empty before the first namespace, (org, namespace) past a namespace, and
    (org, namespace, agent, user_id, session_id, memory_key) past a key. It never stands
    past a page that left a version to stamp. `left` is called with each place it
    reaches with nothing left to stamp behind it.

    Paced (`rest`), a run sends one stamp, of as many versions as one statement carries
    (`redaction.one_stamp`), and pauses there: the pages it read past that are read again
    by the next run, which finds their deletes made. Once a page has left a version, the
    run reads another only while the pass keeps room for the stamp too (`STAMP_ROOM_S`).
    Unpaced, it stamps whenever the pages read fill a statement, to the last namespace.

    A page that fails is the namespace's own unless the store failed, the cell gate
    shut or the org began to move, which raise: the run notes the failure on the pass,
    counts the namespace in `namespaces_left` and goes on past it. The keys it leaves
    are taken again by the next lap that is `full`, each that holds a version no stamp
    names.

    `ended`: every namespace is read and every version found is stamped. `stamp_s` is the
    time the stamps took, and `waiting` why a run stopped at a shut cell gate or at an
    org whose move between cells has not ended."""

    since_s: int
    full: bool
    rest: bool
    after: tuple[str, ...] = ()
    left: Callable[[tuple[str, ...]], None] = _unleft
    ended: bool = False
    stamp_s: float = 0.0
    waiting: str = ""
    done: Counter[str] = field(
        default_factory=lambda: Counter(keys_paid=0, versions_stamped=0, locked_skipped=0)
    )

    async def run(self) -> None:
        """The pages past `after` while the pass has room for one, and for the stamp once
        a page has left it a version, then the stamp of the versions they left."""
        owed: list[VersionKey] = []
        reached = self.after
        while not self.ended and pass_context.time_left() > (
            PAGE_ROOM_S + (STAMP_ROOM_S if owed else 0.0)
        ):
            pass_context.check_stop()
            if key_walk.gate_shut():
                self.waiting = key_walk.GATE_SHUT
                break
            if len(reached) < 6:
                following = await self._once_more(
                    self._following, (reached[0], reached[1]) if reached else ("", "")
                )
                if following is None:
                    self.ended = True
                    break
                reached = (*following, *key_walk.FIRST_KEY)
            org, namespace = reached[0], reached[1]
            standing = key_walk.standing(org)
            if standing == key_walk.MOVING:
                self.waiting = key_walk.MOVING
                break
            if standing == key_walk.AWAY:
                reached = self._reach((org, namespace), owed)
                continue
            key = (reached[2], reached[3], reached[4], reached[5])
            try:
                found, paid = await self._once_more(self._page, org, namespace, key)
            except Exception as e:  # re-raised if the store failed; else the namespace is left
                if not self._own(e, org, namespace):
                    raise
                reached = self._reach((org, namespace), owed)
                continue
            self.done.update(keys_paid=paid.keys, locked_skipped=paid.locked)
            owed += paid.rows
            if redaction.one_stamp(owed) != owed:
                if self.rest:
                    # A statement is full: the lap pauses before this page.
                    break
                await self._stamp(owed)
                owed = []
            # A full page may leave keys of the namespace behind it; a short one none.
            full_page = len(found) >= redaction.OPERAND_PAGE
            past = (org, namespace, *found[-1]) if full_page else (org, namespace)
            reached = self._reach(past, owed)
        sent = redaction.one_stamp(owed) if self.rest else owed
        await self._stamp(sent)
        if sent == owed:
            self.after = reached
            self.left(reached)
        else:
            self.ended = False

    def _reach(self, place: tuple[str, ...], owed: Sequence[VersionKey]) -> tuple[str, ...]:
        """`place`, which the lap stands at from now on when no page before it left a
        version to stamp."""
        if not owed:
            self.after = place
            self.left(place)
        return place

    def _own(self, e: Exception, org: str, namespace: str) -> bool:
        """Whether the failure `e` of a page of `namespace` is the namespace's own, which
        the lap then notes and leaves behind: not the store's (`ch_errors.store_wide`),
        and not met at a cell gate that shut or an org that began to move during the
        page, where the next pass waits."""
        if ch_errors.store_wide(e) or key_walk.gate_shut():
            return False
        if key_walk.standing(org) != key_walk.HERE:
            return False
        pass_context.note_failure(e, "page")
        self.done["namespaces_left"] += 1
        log.warning(
            "%s: a page of %s/%s failed and its namespace is left to a full lap: %s",
            _WALK,
            log_value(org),
            log_value(namespace),
            error_summary(e),
        )
        return True

    async def _following(self, after: tuple[str, str]) -> tuple[str, str] | None:
        """The next namespace past `after` that holds a candidate key. The read has the
        deadline of a page's own: it reads on from `after` to that namespace."""
        with statement_timeout(PAGE_READ_S):
            return await redaction.anonymized_namespace(after, since=self.since_s, full=self.full)

    async def _page(
        self, org: str, namespace: str, after: OperandKey
    ) -> tuple[list[OperandKey], Paid]:
        """One page: the next candidate keys of the namespace past `after`, settled less
        their stamp, which the lap sends. The page's read has a deadline of its own."""
        with statement_timeout(PAGE_READ_S):
            found = await redaction.anonymized_candidates(
                org, namespace, after, since=self.since_s, full=self.full
            )
        paid = await pay(org, namespace, found, honour_locks=True, stamps=False)
        return found, paid

    async def _stamp(self, rows: Sequence[VersionKey]) -> None:
        if not rows:
            return
        pass_context.check_stop()
        began = time.monotonic()
        try:
            self.done["versions_stamped"] += await stamp(rows)
        finally:
            # A stamp that failed took its time too: the next one waits as long for it.
            self.stamp_s += time.monotonic() - began

    async def _once_more[T](self, step: Callable[..., Awaitable[T]], *args: object) -> T:
        return await key_walk.once_more(step, *args, room_s=PAGE_ROOM_S, walk=_WALK)


async def lap(since_s: int, *, full: bool, rest: bool) -> Lap:
    """Run one `Lap` from the first namespace and answer it."""
    walked = Lap(since_s, full, rest)
    await walked.run()
    return walked
