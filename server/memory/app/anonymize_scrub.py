"""The scrub below an anonymized version: removes, under the ClickHouse authority, the
text of every version below the one an `anonymize` expiry wrote, and the operands, typed
records, `memory.set` chunks, cached `code.ask` answers and change requests that hold
that text.

An `anonymize` expiry writes a shell over the row: the key, type, tags, times and
provenance stay, and the value reads `[EXPIRED]` (`server/memory/app/expiry.py`). The
versions below the shell still hold the text. A key's pin is the newest version such an
expiry wrote on it, under either name the key is held under (`naming.key_names`,
`redaction.history_of_keys`): a stamped row with the shell's hash whose previous version
carries the `anonymize` timer that ran out. The reason a pin stores is not read, so a
shell whose reason a redaction replaced is one, and a copy of a shell above later text
is none: what is removed is never widened by a copy. Every version of the key at or
below the pin under the pin's name is below it, and so is every such version under the
key's other name when a write moved the key from that name to the pin's. A row of its
own under the other name, as a person's kept version and the shared row beside it are,
is another memory: its versions are below that name's own pin alone, a second pin of
the key when it holds one, and a pin that leaves them is counted (`other_names_left`).
A key so held, and one that holds a copy its writer changed, can be taken again by each
full lap, which repeats its deletes and stamps nothing.

`pay` settles a page of keys, less their stamp: lightweight deletes, each sent only when
its count finds a row, under each name that stores a version at or below a pin.

- The operands stated beside a text below the pin that the live head stored under that
  name does not hold, and with any such text the operands stored there with no hash
  (`redaction_lineage.operands_gone`).
- The typed records of the versions at and below the pin, for a kind's key, in one call
  a pin (`curation.purge_kind_records`).
- The change requests: a change, which is a memory and a fingerprint, goes whole, with
  every decision on it, when each of its asks was filed on a version below the pin; one
  with an ask on the pin or on a later version stays whole
  (`change_requests.purge_below`).
- The key's `memory.set` chunks, by their chunk session, less those a live head of the
  same agent, user and key still writes, with a purge request for the chunk index inside
  the namespace's purge window; a chunk of a captured turn stays.
- The cached `code.ask` answers that quote the key from the namespace's memory.

The heads and the versions are read when it runs, so a text a later head holds again
keeps its rows. The profile versions built from the memory, the suggestion text of its
code links, its definition candidates, the link and kind suggestions bound to a version
and the cached `memory.ask` answers and precedents that list the key are not read: a
`memory.redact` of the version removes those. Of them a cached answer is dropped 7 days
after it was written, a precedent after 30 days and a pending suggestion after 21 days,
each by its table's TTL.

`stamp` sends the mutations. Each version below the pin that no stamp names is rewritten
as a redaction rewrites it and stamped with the history reason
(`expire_reasons.ANONYMIZED_HISTORY_REASON`), in `loom.memory` and then in
`loom.memory_versions`, under the name that stores it. A shell or a copy of one at or
below the pin that still holds a column a redaction clears is cleared and keeps its time
and reason, and so is a copy above the pin that holds in those columns what the pin row
holds. A copy above the pin that holds anything else there is left as its writer stored
it, value and columns, and counted (`changed_copies_left`). A copy is told by what the
pin row holds, so the pin row is the last of its key a stamp names: the statement that
clears it clears every such copy above it that is left, and no earlier one does
(`Pin.owed`). Every version keeps its content hash. The stamp on `loom.memory_versions`
is written last and marks the scrub as made: a pass that stops anywhere before it leaves
the key owed, and the next one repeats the deletes. After it the namespace takes a write
mark and leaves a pre-copy of a `loom authority migrate` run; a key paid with nothing
left to stamp leaves the pre-copy again, since the pass that stamped it may have stopped
before it did.

One read answers `redaction.HISTORY_ROWS` versions of a page at most, those that owe a
stamp first, lowest version first in key order. A key with a version left out is paid in
part: the deletes and the stamp cover the versions read, less the pin's own row, which
waits for the read that answers the key whole, and no delete is repeated for a version
the read left out.

A lock that refuses `delete` holds a scrub that has not been made, not the repeat of one
that was: a key with a version to stamp whose live head, under either of its names,
refuses `delete` is left whole and counted, and a key with nothing to stamp has its
deletes repeated whatever lock it holds. The heads are read again before the stamp is
sent, and the versions of a key locked since its page was read are left out of it.

Every delete runs on the journal path `memory.expiry_sweep`, which records nothing: the
shell and the stamp on each version below it are the record, in the memory tables. A
write above the shell starts a new history, which the scrub never reads as below the pin.

`Lap` walks every namespace that holds a candidate key, a page of keys at a time through
`pay`, and sends one stamp a pass. Logs carry the org, the namespace and counts, never a
key, a user or a session.
"""

from __future__ import annotations

import logging
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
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
# An (agent, user_id, memory key): what one `memory.set` chunk session holds the chunks of.
_Owner = tuple[str, str, str]


class Paid(NamedTuple):
    """What `pay` did with a page of keys: the `keys` whose deletes ran, the keys a lock
    held (`locked`), the copies above a pin left as their writers stored them
    (`changed`), the pins whose key stores a row of its own under its other name, no
    version of which they read (`apart`), the versions left to stamp (`rows`), the names
    under which a key was paid with nothing left to stamp (`settled`), and whether a
    paid key holds a version the read left out (`more`)."""

    keys: int = 0
    locked: int = 0
    changed: int = 0
    apart: int = 0
    rows: tuple[VersionKey, ...] = ()
    settled: tuple[str, ...] = ()
    more: bool = False


class _Own(NamedTuple):
    """The failure of a step that is the step's own, not the store's."""

    error: Exception


async def stamp(rows: Sequence[VersionKey]) -> int:
    """Scrub and stamp the versions `rows` names (`redaction.stamp_history`); returns how
    many of them `loom.memory_versions` held to stamp. After a stamp the namespaces take
    a write mark, so a read answered before it is not reused, and then leave a pre-copy
    of a `loom authority migrate` run (`leave_copy`). The marks come first: a mark that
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
    await leave_copy(places)
    log.info("anonymized history scrub redacted %d versions in %d namespaces", stamped, len(places))
    return stamped


async def leave_copy(places: Sequence[tuple[str, str]]) -> None:
    """Take the namespaces of `places`, an (org, namespace) each, out of a pre-copy of a
    `loom authority migrate` run, to be copied again scrubbed: a stamp changes no
    version number, so the copy does not take a stamped row again by itself."""
    copy = await authority_copy.marker()
    if copy is None:
        return
    for org in sorted({org for org, _namespace in places}):
        await authority_copy.forget(copy, org, [name for held, name in places if held == org])


async def pay(org: str, namespace: str, keys: Sequence[OperandKey]) -> Paid:
    """Run the deletes of the keys of `keys`, held under `namespace`, that hold a pin,
    and answer the versions the scrub still owes them, for the caller to stamp. A key
    that has a version to stamp and whose live head under either of its names refuses
    `delete` is left whole and counted; one with nothing to stamp has its deletes
    repeated whatever lock it holds, and is named in `settled` for the caller to take
    its names out of a pre-copy again (`leave_copy`): the pass that stamped the key may
    have stopped before it did. The versions of a key a lock holds count against the
    bound of the read, so a page read in part that holds such a key is read again
    without it."""
    with governance_journal.not_journalled(PATH):
        pins, heads = await _read(org, namespace, keys)
        locked = {
            pin.key
            for pin in pins
            if (pin.owed() or pin.cut) and _refuses_delete(org, namespace, pin.key, heads)
        }
        if locked and any(pin.cut for pin in pins):
            free = [pin.key for pin in pins if pin.key not in locked]
            pins = await redaction.history_of_keys(org, namespace, free)
        paid = [pin for pin in pins if pin.key not in locked]
        await _delete_derived(org, namespace, paid, heads)
    settled = {name for pin in paid if not (pin.owed() or pin.cut) for name in _names(pin)}
    return Paid(
        keys=len({pin.key for pin in paid}),
        locked=len(locked),
        changed=sum(pin.changed for pin in paid),
        apart=sum(pin.apart for pin in paid),
        rows=tuple((org, name, *pin.key, version) for pin in paid for name, version in pin.owed()),
        settled=tuple(sorted(settled)),
        more=any(pin.cut for pin in paid),
    )


async def _read(org: str, namespace: str, keys: Sequence[OperandKey]) -> tuple[list[Pin], Heads]:
    """The pins of `keys` and the live heads of the keys that hold one, under both names
    of each: the keyed reads of the versions and one strong read of the heads."""
    pins = await redaction.history_of_keys(org, namespace, keys)
    names = naming.key_names(namespace)
    return pins, await _heads({(org, name, *pin.key) for pin in pins for name in names})


async def _heads(keys: Collection[IdentityKey]) -> Heads:
    """The live heads at `keys`, in one strong read, whatever a reader may see. A decision
    read: the heads decide what is deleted and what a lock holds."""
    with decision_reads():
        return await reads.memory_rows_by_identity_keys(sorted(keys), sequential=True)


def _refuses_delete(org: str, namespace: str, key: OperandKey, heads: Heads) -> bool:
    return any(
        lock.refuses(heads.get((org, name, *key)), "delete") for name in naming.key_names(namespace)
    )


async def _unlocked(rows: Sequence[VersionKey]) -> tuple[list[VersionKey], int]:
    """`rows`, the versions a stamp is about to name, less those of a key whose live head
    under either of its names refuses `delete` now, and how many keys that leaves out.
    The pages that left the rows read the heads earlier in the pass, so the heads are
    read again here: a lock set since holds the stamp as one set before the page does."""
    keys = {(row[0], naming.target_of(row[1]), *row[2:6]) for row in rows}
    heads = await _heads(
        {(key[0], name, *key[2:]) for key in keys for name in naming.key_names(key[1])}
    )
    locked = {key for key in keys if _refuses_delete(key[0], key[1], key[2:], heads)}
    free = [row for row in rows if (row[0], naming.target_of(row[1]), *row[2:6]) not in locked]
    return free, len(locked)


def _names(pin: Pin) -> set[str]:
    """The names that store a version of the key at or below `pin`, among those read."""
    return {pin.namespace, *(b.namespace for b in pin.below)}


async def _delete_derived(org: str, namespace: str, pins: Sequence[Pin], heads: Heads) -> None:
    """The deletes of `pins`, each table's sent only when its count finds a row. The
    operands and the chunks are deleted under each name that stores a version at or
    below a pin. Any delete moves the memory write mark of `namespace`, and of each
    other name it found a row under: a read answered before it is not reused."""
    if not pins:
        return
    stored = {
        name: held
        for name in naming.key_names(namespace)
        if (held := [pin for pin in pins if name in _names(pin)])
    }
    operands = {name: await _operands(org, name, held, heads) for name, held in stored.items()}
    records = await _records(org, namespace, pins, heads)
    requests = await _change_requests(org, namespace, pins)
    chunks = await _set_chunks(org, namespace, stored)
    gone = {
        "operands": sum(operands.values()),
        "records": records,
        "change_requests": requests,
        "set_chunks": sum(chunks.values()),
        "code_answers": await _code_answers(org, namespace, pins),
    }
    if any(gone.values()):
        found_under = {name for name in stored if operands[name] or chunks.get(name)}
        for name in sorted({namespace} | found_under):
            await namespace_write_marks.bump(org, name, "memory")
        log.info(
            "anonymized history scrub deleted %s in %s/%s",
            ", ".join(f"{n} {what}" for what, n in gone.items() if n),
            log_value(org),
            log_value(namespace),
        )


async def _operands(org: str, name: str, pins: Sequence[Pin], heads: Heads) -> int:
    """The operands stored under `name` that a redaction of each version below a pin
    stored there would delete, judged by the key's live head under that name that is
    not redacted."""
    below = {
        pin.key: sorted({b.content_sha256 for b in pin.below if b.namespace == name})
        for pin in pins
    }
    live = {
        pin.key: str(head.content_sha256)
        for pin in pins
        if (head := heads.get((org, name, *pin.key))) is not None and head.redacted_at is None
    }
    gone = operands_gone(below, live)
    return await redaction.purge_operand_page(org, name, gone) if gone else 0


async def _records(org: str, namespace: str, pins: Sequence[Pin], heads: Heads) -> int:
    """The typed records of the versions at and below each pin of a kind's key, in one
    call a pin. A record is stored under the namespace's target with the row it was
    written with, so the versions named are those stored there, and a pin with none
    there reads nothing. A pin of any other memory reads no record table. Decision
    reads: the records and the versions they read decide what is purged."""
    home = naming.target_of(namespace)
    purged = 0
    for pin in pins:
        versions = sorted(
            {b.version for b in pin.below if b.namespace == home}
            | ({pin.version} if pin.namespace == home else set())
        )
        if not versions:
            continue
        live = {
            name: head
            for name in naming.key_names(namespace)
            if (head := heads.get((org, name, *pin.key))) is not None and head.redacted_at is None
        }
        target = HistoryTarget(
            namespace=home,
            agent=pin.agent,
            user_id=pin.user_id,
            session_id=pin.session_id,
            memory_key=pin.memory_key,
            version=pin.version,
            org=org,
            memory_id=pin.memory_id,
            content_sha256=ANONYMIZED_SHA,
            tags=pin.tags,
            memory_type=pin.memory_type,
        )
        with decision_reads():
            purged += await curation.purge_kind_records(org, target, versions, live)
    return purged


async def _change_requests(org: str, namespace: str, pins: Sequence[Pin]) -> int:
    """The changes on each key whose asks were all filed on a version below its pin,
    whole, under both names of the key: a request is filed under the name of the head it
    was refused on, or the target a caller names. A pin whose key stores a row of its
    own under its other name (`Pin.apart`) reads the requests under its own name alone:
    those under the other name are asked on that row. A change with an ask on the pin or
    on a later version answers what the key holds from there on, and stays whole."""
    below: dict[tuple[str, ...], dict[OperandKey, int]] = {}
    for pin in pins:
        names = (pin.namespace,) if pin.apart else tuple(naming.key_names(namespace))
        below.setdefault(names, {})[pin.key] = pin.version
    purged = 0
    for names, pinned in sorted(below.items()):
        purged += await change_requests.purge_below(org, names, pinned)
    return purged


async def _set_chunks(
    org: str, namespace: str, stored: Mapping[str, Sequence[Pin]]
) -> dict[str, int]:
    """The `memory.set` chunks of the keys' agents and users under each name of `stored`,
    which maps a name to the pins that hold a version there, less those a live head of
    the same agent, user and key still writes, in any session and under either name: one
    chunk session holds the chunks of them all. Returns the rows found under each name.
    The heads are read only for the owners that hold a chunk row. A `memory.set` that
    lands between the read of the heads and the delete loses its new chunks, as one
    that lands during a `memory.redact` of the key does."""
    reach = {
        name: await redaction.set_chunk_reach(
            org, name, {(pin.agent, pin.user_id, pin.memory_key) for pin in pins}
        )
        for name, pins in stored.items()
    }
    owners = sorted({owner for found in reach.values() for owner in found})
    if not owners:
        return {}
    sessions = await redaction.live_key_sessions(org, naming.key_names(namespace), owners)
    with decision_reads():
        heads = await reads.memory_rows_by_identity_keys(sessions, sequential=True)
    gone: dict[str, int] = {}
    for name, found in reach.items():
        if not found:
            continue
        with sequential_reads(), decision_reads():
            counts = await redaction.run_scrubs(
                redaction.set_chunk_scrubs(org, name, _still_written(found, heads)),
                apply=True,
                windowed=True,
            )
        gone[name] = counts.get("loom.memory_chunks", 0)
    return gone


def _still_written(reach: Mapping[_Owner, int], heads: Heads) -> dict[_Owner, set[str]]:
    """The chunk hashes the live `heads` that are not redacted still write for each owner
    of `reach`, which maps an owner to the chunk count its rows reach."""
    kept: dict[_Owner, set[str]] = {owner: set() for owner in reach}
    for (_org, _name, agent, user_id, _session, memory_key), head in heads.items():
        owner = (agent, user_id, memory_key)
        if head.redacted_at is None and owner in kept:
            written = set_chunk_identities(
                head.value, head.memory_type, memory_key, at_least=reach[owner]
            )
            kept[owner] |= {sha for _index, sha in written}
    return kept


async def _code_answers(org: str, namespace: str, pins: Sequence[Pin]) -> int:
    """The cached code.ask answers that quote one of the keys from the memory of
    `namespace`, under either of its names: an answer names the one memory namespace it
    read its excerpts from, so one that quotes a key of the same name in another
    namespace stays."""
    scrubs = redaction.code_answer_scrubs(
        org, naming.key_names(namespace), {pin.memory_key for pin in pins}
    )
    with sequential_reads(), decision_reads():
        counts = await redaction.run_scrubs(scrubs, apply=True)
    return counts.get("loom.code_answers", 0)


@dataclass
class Lap:
    """One walk over the candidate keys of every namespace
    (`redaction.anonymized_candidates`): those that hold a row stamped after `since_s`,
    in epoch seconds, and with `full` every key that holds an anonymized version above a
    version no stamp names, or one that still holds a column a redaction clears. `after`
    is where it starts and, once `run` returns or raises, where it stands: empty before
    the first namespace, (org, namespace) past a namespace, and (org, namespace, agent,
    user_id, session_id, memory_key) past a key. It never stands past a page that left a
    version no stamp was sent for, but for a namespace it goes past behind. `left` is
    called with each place it reaches with nothing left to stamp before it, and with
    whether the lap is behind.

    A run sends one stamp, of as many versions as one statement carries
    (`redaction.one_stamp`), and pauses there. Once a page has left a version, the run
    reads another only while the pass keeps room for the stamp too (`STAMP_ROOM_S`).
    When the versions a page leaves fill the statement and the stamp carries a version
    of that page's namespace, the lap stands past the namespace once the stamp is sent:
    what the namespace still owes waits for the next lap, so in one lap a namespace
    waits for one stamp at most of each namespace before it. When the stamp carries
    none, the namespaces before having filled it, the lap stands before that page, which
    the next run reads again.

    `behind`: the lap went past a namespace that way, or paid a key in part
    (`Paid.more`), so a version that owes a stamp lies before where it stands. The lap
    after one that ended behind is full and finds it.

    A failure that is the store's raises (`ch_errors.store_wide`). Any other is the
    step's own. When the read of a namespace's candidate keys fails so, the run notes
    the failure on the pass, counts the namespace in `namespaces_left` and goes on past
    it. When a page's deletes or the reads for them fail so, the page's keys are taken
    one at a time: a key that fails alone is noted, counted in `keys_left` and stepped
    past, and the keys after it are paid. The keys left are taken again by the next lap
    that is `full`, each that holds a version no stamp names or a shell that still holds
    a column a redaction clears.

    `ended`: every namespace is read and every version found is stamped. `stamp_s` is the
    time the stamp took."""

    since_s: int
    full: bool
    after: tuple[str, ...]
    left: Callable[[tuple[str, ...], bool], None]
    ended: bool = False
    behind: bool = False
    stamp_s: float = 0.0
    done: Counter[str] = field(
        default_factory=lambda: Counter(keys_paid=0, versions_stamped=0, locked_skipped=0)
    )
    # The versions the pages left, in the order read, each once; how many of them the
    # namespaces before the one the lap stands in left; and the keys of a page that
    # failed, still to be taken one at a time, with the place past that page.
    _owed: list[VersionKey] = field(default_factory=list, repr=False)
    _before: int = field(default=0, repr=False)
    _alone: deque[OperandKey] = field(default_factory=deque, repr=False)
    _past: tuple[str, ...] = field(default=(), repr=False)

    async def run(self) -> None:
        """The pages past `after` while the pass has room for one, and for the stamp once
        a page has left it a version, then the stamp of the versions they left."""
        reached = at = self.after
        while not self.ended and pass_context.time_left() > (
            PAGE_ROOM_S + (STAMP_ROOM_S if self._owed else 0.0)
        ):
            pass_context.check_stop()
            at = reached
            if len(at) < 6:
                following = await self._once_more(
                    self._following, (at[0], at[1]) if at else ("", "")
                )
                if following is None:
                    self.ended = True
                    break
                at = (*following, *key_walk.FIRST_KEY)
                self._before = len(self._owed)
            past = await (self._one_key(at) if self._alone else self._page(at))
            if past is None:
                # A statement is full: the lap pauses at this page.
                break
            reached = past
        await self._settle(reached, at)

    async def _settle(self, reached: tuple[str, ...], at: tuple[str, ...]) -> None:
        """Send the stamp of the versions the pages left, as many as one statement
        carries, less those of a key locked since its page was read (`_unlocked`), and
        leave the place the lap stands at: `reached`, the place before the page that
        filled the statement, or, when the stamp carried a version of that page's
        namespace and not every version left, past the namespace `at` is in, and
        behind."""
        sent = redaction.one_stamp(self._owed)
        if sent:
            unlocked, held = await self._once_more(_unlocked, sent)
            self.done["locked_skipped"] += held
            await self._stamp(unlocked)
        if self._before < len(sent) < len(self._owed):
            self.behind = True
            reached = (at[0], at[1])
        self.after = reached
        self.left(reached, self.behind)

    async def _page(self, at: tuple[str, ...]) -> tuple[str, ...] | None:
        """One page: the next candidate keys of the namespace past the key `at` names,
        paid. Returns the place past the page; `at` when the page failed and its keys
        are left to be taken one at a time; None when the versions it left fill a
        statement."""
        org, namespace = at[0], at[1]
        after = (at[2], at[3], at[4], at[5])
        found = await self._try(self._candidates, org, namespace, after)
        if isinstance(found, _Own):
            self._leave(found.error, org, namespace, "page")
            return self._reach((org, namespace))
        # A full page may leave keys of the namespace behind it; a short one none.
        full_page = len(found) >= redaction.OPERAND_PAGE
        past = (org, namespace, *found[-1]) if full_page else (org, namespace)
        paid = await self._try(pay, org, namespace, found)
        if isinstance(paid, _Own):
            log.warning(
                "%s: a page of %s/%s failed and its keys are taken one at a time: %s",
                _WALK,
                log_value(org),
                log_value(namespace),
                error_summary(paid.error),
            )
            self._alone.extend(found)
            self._past = past
            return at
        return await self._take(org, paid, past)

    async def _one_key(self, at: tuple[str, ...]) -> tuple[str, ...] | None:
        """The next key of a page that failed, paid alone. Returns the place past it, as
        `_page` does for a page; a key that fails alone is noted, counted and stepped
        past."""
        org, namespace = at[0], at[1]
        key = self._alone.popleft()
        past = (org, namespace, *key) if self._alone else self._past
        paid = await self._try(pay, org, namespace, [key])
        if isinstance(paid, _Own):
            self._leave(paid.error, org, namespace, "key")
            return self._reach(past)
        return await self._take(org, paid, past)

    async def _take(self, org: str, paid: Paid, past: tuple[str, ...]) -> tuple[str, ...] | None:
        """Count what a page or a key paid and keep the versions it left to stamp, each
        once. Returns `past`, the place past it, or None when those versions fill a
        statement."""
        if paid.settled:
            await leave_copy([(org, name) for name in paid.settled])
        self.done.update(keys_paid=paid.keys, locked_skipped=paid.locked)
        if paid.changed:
            self.done["changed_copies_left"] += paid.changed
        if paid.apart:
            self.done["other_names_left"] += paid.apart
        self.behind = self.behind or paid.more
        held = set(self._owed)
        self._owed += [row for row in paid.rows if row not in held]
        if redaction.one_stamp(self._owed) != self._owed:
            return None
        return self._reach(past)

    def _reach(self, place: tuple[str, ...]) -> tuple[str, ...]:
        """`place`, which the lap stands at from now on when no page before it left a
        version to stamp."""
        if not self._owed:
            self.after = place
            self.left(place, self.behind)
        return place

    def _leave(self, e: Exception, org: str, namespace: str, what: str) -> None:
        """Note on the pass and count a failure the lap goes on past: the read of a
        namespace's candidate keys (`page`), which leaves the namespace, or one key's
        (`key`). The log names the org and the namespace, never the key."""
        pass_context.note_failure(e, what)
        self.done["namespaces_left" if what == "page" else "keys_left"] += 1
        log.warning(
            "%s: a %s of %s/%s failed and is left to a full lap: %s",
            _WALK,
            what,
            log_value(org),
            log_value(namespace),
            error_summary(e),
        )

    async def _following(self, after: tuple[str, str]) -> tuple[str, str] | None:
        """The next namespace past `after` that holds a candidate key. The read has the
        deadline of a page's own: it reads on from `after` to that namespace."""
        with statement_timeout(PAGE_READ_S):
            return await redaction.anonymized_namespace(after, since=self.since_s, full=self.full)

    async def _candidates(self, org: str, namespace: str, after: OperandKey) -> list[OperandKey]:
        """The next candidate keys of the namespace past `after`. The read has a deadline
        of its own."""
        with statement_timeout(PAGE_READ_S):
            return await redaction.anonymized_candidates(
                org, namespace, after, since=self.since_s, full=self.full
            )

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

    async def _try[T](self, step: Callable[..., Awaitable[T]], *args: object) -> T | _Own:
        """`step(*args)`, sent once more after a failure a retry may pass. A failure that
        is the store's raises; any other comes back as the step's own."""
        try:
            return await self._once_more(step, *args)
        except Exception as e:  # the store's raises; the step's own is stepped past
            if ch_errors.store_wide(e):
                raise
            return _Own(e)
