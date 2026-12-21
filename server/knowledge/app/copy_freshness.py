"""Which copies of sources assigned to a worker subject a read leaves out: those of a
source whose connection nobody verified within the bound.

The only evidence that an assigned source's connection still stands is its worker's
last turn that ended without an error (`schedule.verified_stamp`). A source whose stamp
is older than `bound_seconds()` is withheld: a statement that reads documents or chunks
leaves out every address under its prefix (`Withheld.sql`). Nothing is written or
deleted, so the copies are served again by the first request after a turn ends without
an error.

A process keeps each namespace's stamps for `STAMP_CACHE_SECONDS` and compares them
with the bound on every request, so a changed bound applies at once and a namespace
with no assigned source costs no statement. The stored stamp only moves forward, so a
kept stamp is never newer than the stored one: the cache can withhold that long after a
verification on another replica and never serves past the bound. The cache is this
process's alone and can be lost: a miss reads the store.

A process that changes a namespace's sources or stamps drops the stamps it keeps of the
namespace (`forget`) and reads them next with sequential consistency, so the change
applies there at once, and on every other process within `STAMP_CACHE_SECONDS`.

A source switched to `access: mirrored` keeps its copies in the namespace's mirror, each
judged by its own list, and has no stamp. The copies it left in the namespace are read as
past every bound (`SWITCHED_STAMP`) while the retirement its switch queued there waits,
whatever the source's row says since (removed, or its name taken by a newer source), so
no reader of the namespace is served one after the switch.

Fail closed: stamps that cannot be read withhold every copy address of the namespaces
asked, for that request, and nothing is kept.

A native source whose namespace admin chose `withhold` as its deletion action, and whose
copies stay in its namespace, is withheld the same way while its deletion clock is past
its bound or unknown (`modes.native_withheld`, decided on every request from its newest
clocks row): a read leaves out every address of the namespace whose stored row carries
the source's `source:<name>` tag (`Withheld.tagged`), each statement through a subquery
over the documents table (`documents.held_addresses_sql`). The withhold cards and their
clocks rows are read apart from the stamps and kept by a cache of their own, with a rule
of their own: a card read that fails serves the namespace's last good answer for up to
`WITHHOLD_CARDS_STALE_S`, and a namespace with none leaves out every document there that
carries a `source:` tag (`Withheld.unread_native`); a clocks read that fails withholds
only the sources whose cards say withhold. A failed stamps read never adds a native part.
What a native withhold leaves out decides what a reader sees, so a statement that carries
it, and its task's later ones, runs with the decision settings.

An answer that reports coverage counts the copies its ranked statements withheld
(`counted_rows`): the statement selects the withheld term's positive form as a column in
place of filtering on it, reads twice its rows, serves the first rows that are not held
and counts the copies of the held rows ranked ahead of the last row served, so the count
stays inside the statement's own candidate head. A request that counts nothing sends the
statement unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, NamedTuple

from server.core import ch_params
from server.core.ch import (
    decision_reads,
    decision_reads_var,
    query_tag,
    sequential_reads,
    set_query_tag,
)
from server.core.datetimes import as_aware_utc, utc_now
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.naming import is_reserved_name
from server.core.read_envelope import WithheldReason
from server.core.ttl_cache import TtlCache
from server.knowledge.app import coverage_tally
from server.knowledge.app.namespace_reads import NamespaceReads
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import (
    copy_source_id,
    held_sql,
    is_copy_address,
    withheld_sql,
)
from server.knowledge.domain.modes import native_withheld
from server.knowledge.domain.sources import (
    SOURCE_TAG_PREFIX,
    always_withholds,
    json_object,
    source_tag,
)
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import documents
from server.knowledge.store import source_retirements as retirements
from server.knowledge.store import sources as store
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# How long a process answers from the stamps it read: what a verified source waits on a
# replica that did not take its worker's commit.
STAMP_CACHE_SECONDS = 30.0  # not a setting: bounds how stale a kept stamp is
# Assigned sources one read returns; a read that finds more is a failed read.
STAMP_READ_ROWS = 10_000  # not a setting: a bound on one statement


class SourceStamp(NamedTuple):
    """An active assigned source and when its connection was last verified, or a source
    whose copies a switch left in the namespace, with `SWITCHED_STAMP`."""

    source_id: str
    stamp: datetime


class StampsUnread(RuntimeError):
    """A namespace's stamps were not read: one read found more assigned sources than
    it may return, or a reader that cannot answer without them found them unread."""


def bound_seconds() -> int:
    """Seconds past its stamp at which a source's copies stop being served: the smaller
    of the withhold bound and the copy age bound, read on every call."""
    return min(
        int(settings.knowledge_source_worker_copy_withhold_seconds),
        int(settings.knowledge_source_worker_copy_max_age_seconds),
    )


@dataclass(frozen=True)
class CopyTimes:
    """When a source's copies stop being served and when they are deleted, each unless
    its worker verifies the connection first."""

    withheld_at: datetime
    delete_at: datetime

    def withheld(self, now: datetime) -> bool:
        """Whether the copies are withheld at `now` with their deletion still ahead:
        past `withheld_at`, as a read leaves them out, and at most at `delete_at`."""
        return self.withheld_at < now <= self.delete_at


def times(stamp: datetime) -> CopyTimes:
    """The two times of a source whose connection was last verified at `stamp`
    (`schedule.verified_stamp`): the stamp plus `bound_seconds()`, and the stamp plus
    the copy age bound. Both settings are read on every call. A withhold bound at or
    above the copy age bound gives two equal times, which no moment lies between."""
    return CopyTimes(
        withheld_at=stamp + timedelta(seconds=bound_seconds()),
        delete_at=stamp
        + timedelta(seconds=int(settings.knowledge_source_worker_copy_max_age_seconds)),
    )


# The stamp of a source's copies a switch to `access: mirrored` left in the namespace: past
# every bound, so they are withheld and counted as due for deletion, never as coming back.
SWITCHED_STAMP = datetime.min.replace(tzinfo=UTC)

_Stamps = dict[str, tuple[SourceStamp, ...]]
# Each namespace's stamps, kept STAMP_CACHE_SECONDS from the start of their read.
_cache: TtlCache[tuple[str, str], tuple[SourceStamp, ...]] = TtlCache(
    STAMP_CACHE_SECONDS, name="knowledge.copy_stamps", maxsize=10_000
)
_reads = NamespaceReads(_cache, name="knowledge.copy_stamps")
# The namespaces this process changed since their last read (`forget`), read next with
# sequential consistency, for STAMP_CACHE_SECONDS: by then every other process reads the
# change too, so a namespace nobody reads here holds no entry past it.
_changed: TtlCache[tuple[str, str], bool] = TtlCache(
    STAMP_CACHE_SECONDS, name="knowledge.copy_stamps_changed", maxsize=10_000
)


class WithholdRow(NamedTuple):
    """A native source of a namespace whose card says withhold, and its newest clocks row:
    its body and when it was computed, None for none read."""

    name: str
    body: str | None
    computed_at: datetime | None


# How long a kept answer of a namespace's withhold cards is served before it is read again.
WITHHOLD_FRESH_S: Final = STAMP_CACHE_SECONDS
# not a setting: how long a card read that fails serves the namespace's last good answer,
# as revocation keeps its last good snapshot
WITHHOLD_CARDS_STALE_S: Final = 600.0
# Each namespace's withhold cards with their newest clocks rows, and when that read began
# (`time.monotonic()`), kept WITHHOLD_CARDS_STALE_S from then.
_withholding: TtlCache[tuple[str, str], tuple[float, tuple[WithholdRow, ...]]] = TtlCache(
    WITHHOLD_CARDS_STALE_S, name="knowledge.withholding_sources", maxsize=10_000
)


def forget(org: str, namespace: str) -> None:
    """Drop the namespace's stamps, and keep nothing of a read of them under way: the
    next request reads the store, with sequential consistency, so it finds the change
    this process just made though this replica has not received it yet."""
    _changed.put((org, namespace), True)
    _reads.forget(org, namespace)


def reset() -> None:
    """Tests only."""
    _reads.clear()
    _changed.clear()
    _withholding.clear()


async def _read(org: str, namespaces: list[str], ch: Any) -> _Stamps:
    """The stamps of `namespaces`, read with sequential consistency when this process
    changed one of them since its last read (`forget`). A namespace changed while the read
    runs, or whose read fails, is read so again by the next read."""
    set_query_tag("knowledge.copy_stamps")
    changed = [key for namespace in namespaces if _changed.pop(key := (org, namespace))]
    try:
        with sequential_reads() if changed else contextlib.nullcontext():
            return await _read_stamps(org, namespaces, ch)
    except BaseException:
        for key in changed:
            _changed.put(key, True)
        raise


async def _read_stamps(org: str, namespaces: list[str], ch: Any) -> _Stamps:
    # The switches are read whatever the source's row says now: one removed since its
    # switch, or whose name a newer source took, leaves its copies withheld until they
    # are retired.
    rows, moved = await asyncio.gather(
        store.assigned_in(org, namespaces, limit=STAMP_READ_ROWS + 1, ch=ch),
        retirements.switched_in(org, namespaces, limit=STAMP_READ_ROWS + 1, ch=ch),
    )
    if len(rows) > STAMP_READ_ROWS or len(moved) > STAMP_READ_ROWS:
        raise StampsUnread("assigned sources over the read's bound")
    states = (
        await store.read_states_of(
            org, {(row.namespace, row.name): row.source_id for row in rows}, ch=ch
        )
        if rows
        else {}
    )
    found: dict[str, list[SourceStamp]] = {namespace: [] for namespace in namespaces}
    for row in rows:
        detail = json_object(states.get((row.namespace, row.name), {}).get("detail", ""))
        stamp = schedule.verified_stamp(schedule.turn_state(detail), created_at=row.created_at)
        found[row.namespace].append(SourceStamp(row.source_id, stamp))
    for namespace, source_id in sorted(moved):
        found[namespace].append(SourceStamp(source_id, SWITCHED_STAMP))
    return {namespace: tuple(stamps) for namespace, stamps in found.items()}


async def stamps(org: str, namespaces: Sequence[str], *, ch: Any = None) -> _Stamps:
    """For each namespace, its active assigned sources and their stamps, and the sources
    whose copies a switch left there (`SWITCHED_STAMP`). A reserved name is answered `()`
    with no read: the gate admits no token to it and no source is assigned there. The
    others are answered from this process's cache; the namespaces
    that miss are read together, and requests that miss one namespace at the same
    moment share one read (`NamespaceReads`). A read that fails, or finds more than
    `STAMP_READ_ROWS` sources, raises and keeps nothing."""
    asked = list(dict.fromkeys(namespaces))
    found = await _reads.get(
        org,
        [namespace for namespace in asked if not is_reserved_name(namespace)],
        lambda org, missed: _read(org, sorted(missed), ch),
    )
    return {namespace: found.get(namespace, ()) for namespace in asked}


@dataclass(frozen=True)
class Withheld:
    """What one request leaves out of the documents and chunks it reads. A caller asks
    `namespaces`, `hides_address` (through `kept` when it holds addresses alone) or `sql`,
    never the fields, so a field a later change adds is honoured by every caller."""

    # (namespace, source id) of each source past the bound.
    pairs: frozenset[tuple[str, str]] = frozenset()
    # The namespaces whose stamps could not be read: every copy address there is left out.
    unread: frozenset[str] = frozenset()
    # Of `pairs`, those past the copy age bound as well: their copies are due for deletion.
    stale: frozenset[tuple[str, str]] = frozenset()
    # The org `withheld` was asked for, which the native term binds; '' with no native part.
    org: str = ""
    # (namespace, "source:<name>") of each native source whose admin chose withhold and
    # whose deletion clock is past its bound or unknown now (`modes.native_withheld`).
    tagged: frozenset[tuple[str, str]] = frozenset()
    # The namespaces whose withhold cards could not be read and have no kept answer within
    # WITHHOLD_CARDS_STALE_S: every document there that carries a `source:` tag is left
    # out. Never filled by a failed stamps read.
    unread_native: frozenset[str] = frozenset()

    def __bool__(self) -> bool:
        """Whether anything is left out."""
        return bool(self.namespaces)

    @property
    def namespaces(self) -> frozenset[str]:
        """Every namespace this leaves something out of: a caller that asks whether a
        namespace is filtered reads this."""
        return (
            frozenset(namespace for namespace, _ in self.pairs)
            | self.unread
            | frozenset(namespace for namespace, _ in self.tagged)
            | self.unread_native
        )

    @property
    def holds_copies(self) -> bool:
        """Whether a copy address is left out: what a statement that counts the copies it
        withholds counts (`counted_read`)."""
        return bool(self.pairs or self.unread)

    def needs_tags(self, namespace: str) -> bool:
        """Whether an address of the namespace that is no copy address is judged by its
        document's tags: while a native withhold applies there."""
        return namespace in self.unread_native or any(ns == namespace for ns, _ in self.tagged)

    def hides_address(self, namespace: str, source_uri: str, *, tags: Collection[str]) -> bool:
        """Whether the address is left out, given `tags`, those its document's stored rows
        carry: a copy address of an unread namespace or under the prefix of a source past
        the bound; any other, a document of a native source withheld there, or one with a
        `source:` tag where the withhold cards were not read."""
        if is_copy_address(source_uri):
            return namespace in self.unread or (namespace, copy_source_id(source_uri)) in self.pairs
        if namespace in self.unread_native:
            return any(tag.startswith(SOURCE_TAG_PREFIX) for tag in tags)
        return any((namespace, tag) in self.tagged for tag in tags)

    def _native_sql(self, params: dict[str, Any]) -> str:
        """The native withhold's held addresses (`documents.held_addresses_sql`); '' for
        none. A term it returns decides what a reader sees, so it marks the calling task's
        statements as decision statements from here on."""
        term = documents.held_addresses_sql(params, self.org, self.tagged, self.unread_native)
        if term:
            decision_reads_var.set(True)
        return term

    def sql(self, params: dict[str, Any]) -> str:
        """`hides_address` as a WHERE term over `namespace` and `source_uri` alone, its
        values set in `params`: the copies' term (`withheld_sql`) and, while a native
        withhold applies, `NOT` the native held addresses; '' when nothing is left out.
        The pairs are bound in parameters that each fit one form field of a ClickHouse
        request. Build it in the task that sends its statement: a native part marks that
        task's statements as decision statements."""
        terms = [withheld_sql(self.pairs, self.unread, params, fields=ch_params.chunks)]
        if native := self._native_sql(params):
            terms.append(f"NOT {native}")
        return " AND ".join(term for term in terms if term)

    def held_sql(self, params: dict[str, Any]) -> tuple[str, str]:
        """The two expressions a counted statement selects as `held` and `stale`: a row
        `sql` leaves out, and of those a copy past the copy age bound. Bound in `params`
        under the names `sql` binds, so one statement may carry both. A held row of a
        native withhold is served by no counted statement and counted by none
        (`count_held`)."""
        held, stale = held_sql(self.pairs, self.stale, self.unread, params, fields=ch_params.chunks)
        native = self._native_sql(params)
        if native:
            held = native if held == "0" else f"({held}) OR {native}"
        return held, stale


@dataclass(frozen=True)
class Served:
    """The rows a counted statement serves and the held rows ranked ahead of the last of
    them, the copies it withheld."""

    rows: list[dict[str, Any]]
    held: list[dict[str, Any]]
    # Fewer rows than asked for were served while the statement returned all it read:
    # rows the held ones crowded out may follow, so the statement is read again.
    short: bool


def served_and_held(rows: Sequence[dict[str, Any]], window: int) -> Served:
    """Of the rows of a counted statement, which reads twice `window` with the columns
    `held` and `stale` (`Withheld.held_sql`): the first `window` rows that are not held,
    in order, and the held rows ranked before the last of them."""
    served: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    for row in rows:
        if len(served) == window:
            break
        (held if row["held"] else served).append(row)
    return Served(served, held, short=len(served) < window and len(rows) >= 2 * window)


def count_held(rows: Iterable[dict[str, Any]]) -> None:
    """Count the copies of the held `rows` of a counted statement into the open tally,
    each address once: a copy past the copy age bound under `stale_copy`, any other
    under `unverified_copy`. A held document of a native withhold is no copy and is not
    counted."""
    for row in rows:
        if not is_copy_address(row["source_uri"]):
            continue
        reason: WithheldReason = "stale_copy" if row["stale"] else "unverified_copy"
        coverage_tally.add_withheld(reason, [(row["namespace"], row["source_uri"])])


# A ranked statement as `counted_read` sends it: as it is (None), or counting the copies
# it withholds, selecting the two expressions of `Withheld.held_sql`.
Read = Callable[[tuple[str, str] | None], Awaitable[list[dict[str, Any]]]]


async def counted_read(
    held: Withheld, params: dict[str, Any], window: int, read: Read
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The rows one ranked statement that reads `window` rows serves, and the held rows
    ranked ahead of the last of them, whose copies the caller counts (`count_held`).
    `read(None)` sends the statement as it is, its WHERE leaving the withheld copies
    out; `read(terms)` sends it without that term, selecting `terms`
    (`Withheld.held_sql`, bound in `params`) as `held` and `stale` and reading twice the
    rows. With nothing withheld, or no tally open, only `read(None)` runs and no row is
    held. The rows served are those `read(None)` returns whenever the held rows leave
    `window` others in the counted read; otherwise `read(None)` runs as well and its
    rows are served, beside the first read's held rows. A native withhold alone counts
    nothing, so only `read(None)` runs for it."""
    if not held.holds_copies or not coverage_tally.counting():
        return await read(None), []
    served = served_and_held(await read(held.held_sql(params)), window)
    return (await read(None) if served.short else served.rows), served.held


async def counted_rows(
    held: Withheld, params: dict[str, Any], window: int, read: Read
) -> list[dict[str, Any]]:
    """The rows `counted_read` serves, the copies of its held rows counted into the open
    tally: every copy ranked ahead of the last row served."""
    rows, held_rows = await counted_read(held, params, window, read)
    count_held(held_rows)
    return rows


def _withhold_unread(org: str, e: BaseException, *, what: str) -> None:
    log.warning(
        "withhold %s unread for org %s; native sources are withheld by the failure rule: %s",
        what,
        log_value(org),
        error_summary(e),
    )
    degradations.partial("knowledge", "source_withhold_unread")


async def _live_native(
    org: str, cards: Sequence[tuple[str, str, str]], ch: Any
) -> list[tuple[str, str, str]]:
    """Of the withhold `cards`, each (namespace, name, source id), those of an active
    registration under that name and id whose copies stay in its namespace and are not a
    worker's: a mirrored source or a worker copy withholds by its own rule, and a card a
    removed source left counts for no source re-added under its name."""
    namespaces = sorted({namespace for namespace, _, _ in cards})
    found = await store.coverage_sources_in(org, namespaces, limit=STAMP_READ_ROWS + 1, ch=ch)
    if len(found) > STAMP_READ_ROWS:
        raise StampsUnread("sources over the read's bound")
    live = {(s.namespace, s.name, s.source_id) for s in found if not always_withholds(s)}
    return [card for card in cards if card in live]


def _by_namespace(
    cards: Iterable[tuple[str, str, str]], clocks: Mapping[tuple[str, str], tuple[datetime, str]]
) -> dict[str, tuple[WithholdRow, ...]]:
    found: dict[str, list[WithholdRow]] = {}
    for namespace, name, source_id in sorted(cards):
        at, body = clocks.get((namespace, source_id), (None, None))
        found.setdefault(namespace, []).append(WithholdRow(name, body, at))
    return {namespace: tuple(rows) for namespace, rows in found.items()}


async def _read_withholding(
    org: str, namespaces: list[str], ch: Any
) -> tuple[dict[str, tuple[WithholdRow, ...]], bool]:
    """The withhold cards of `namespaces` with their newest clocks rows, by namespace,
    and whether every read answered. The cards are read first, and the registrations and
    clocks only for a namespace with one. A card read that fails raises; a registration or
    clocks read that fails answers every card found with no clocks row, which withholds
    its source. More cards than STAMP_READ_ROWS fail as a card read does. Decision
    statements, under their own query tag in the request's task."""
    with query_tag("copy_withheld_sources"), decision_reads():
        cards = await catalog_store.withholding_cards(
            org, namespaces, limit=STAMP_READ_ROWS + 1, ch=ch
        )
        if len(cards) > STAMP_READ_ROWS:
            raise StampsUnread("withhold cards over the read's bound")
        if not cards:
            return {}, True
        try:
            live = await _live_native(org, cards, ch)
            clocks = (
                await catalog_store.newest_clocks_of(
                    org,
                    sorted({namespace for namespace, _, _ in live}),
                    sorted({source_id for _, _, source_id in live}),
                    ch=ch,
                )
                if live
                else {}
            )
        except Exception as e:  # noqa: BLE001 — a clock that cannot be read counts as past its bound
            _withhold_unread(org, e, what="clocks")
            return _by_namespace(cards, {}), False
    return _by_namespace(live, clocks), True


async def _native(
    org: str, namespaces: Sequence[str], ch: Any
) -> tuple[frozenset[tuple[str, str]], frozenset[str]]:
    """`Withheld.tagged` and `Withheld.unread_native` of `namespaces` now. A reserved
    name is answered empty with no read. A namespace whose kept answer began at most
    WITHHOLD_FRESH_S ago is answered from it; the others are read together and kept when
    every read answered. A card read that fails answers a namespace from its kept answer,
    at most WITHHOLD_CARDS_STALE_S old, and puts one with none in `unread_native`.
    `native_withheld` is decided on every call against the rows."""
    began = time.monotonic()
    rows: dict[str, tuple[WithholdRow, ...]] = {}
    # The namespaces read now, and the kept answer of those that hold one past its window.
    missed: list[str] = []
    stale: dict[str, tuple[WithholdRow, ...]] = {}
    for ns in dict.fromkeys(namespaces):
        if is_reserved_name(ns):
            continue
        entry = _withholding.get((org, ns))
        if entry is not None and began - entry[0] <= WITHHOLD_FRESH_S:
            rows[ns] = entry[1]
            continue
        missed.append(ns)
        if entry is not None:
            stale[ns] = entry[1]
    unread: set[str] = set()
    if missed:
        try:
            found, whole = await _read_withholding(org, missed, ch)
        except Exception as e:  # noqa: BLE001 — a card read that fails serves the kept answer, else withholds
            _withhold_unread(org, e, what="cards")
            rows |= stale
            unread = {ns for ns in missed if ns not in stale}
        else:
            for ns in missed:
                rows[ns] = found.get(ns, ())
                if whole:
                    _withholding.put((org, ns), (began, rows[ns]), started=began)
    now = utc_now()
    tagged = frozenset(
        (ns, source_tag(row.name))
        for ns, held in rows.items()
        for row in held
        if native_withheld(row.body, row.computed_at, now)
    )
    return tagged, frozenset(unread)


async def withheld(
    org: str,
    namespaces: Sequence[str],
    *,
    copies: Collection[str] | None = None,
    ch: Any = None,
) -> Withheld:
    """What a read of `namespaces` leaves out now: the sources whose stamp is more than
    `bound_seconds()` old, and of those the ones past the copy age bound
    (`Withheld.stale`), a stamp exactly at the bound served; and the native sources set
    to withhold whose deletion clock is past its bound (`_native`). Each comparison is
    made on every call against the kept rows. The stamps are read for the namespaces of
    `copies`, every one of `namespaces` when None: a reader that holds addresses alone
    asks for those that hold a copy address (`withheld_for`). Never raises: stamps that
    cannot be read leave out every copy address of the namespaces they were read for, and
    the request is noted `copy_stamps_unread`; withhold cards that cannot be read follow
    `_native`'s rule and note `source_withhold_unread`."""
    tagged, unread_native = await _native(org, namespaces, ch)
    # The org is kept only for a native part to bind: two answers with none compare equal.
    native = Withheld(
        org=org if tagged or unread_native else "", tagged=tagged, unread_native=unread_native
    )
    stamped = list(namespaces) if copies is None else [ns for ns in namespaces if ns in copies]
    if not stamped:
        return native
    try:
        found = await stamps(org, stamped, ch=ch)
    except Exception as e:  # noqa: BLE001 — an unread freshness withholds, it must not fail the read
        log.warning(
            "copy stamps unread for org %s; its copy addresses are withheld: %s",
            log_value(org),
            error_summary(e),
        )
        degradations.partial("knowledge", "copy_stamps_unread")
        unread = frozenset(ns for ns in stamped if not is_reserved_name(ns))
        return replace(native, unread=unread)
    bound = bound_seconds()
    max_age = int(settings.knowledge_source_worker_copy_max_age_seconds)
    now = utc_now()
    past = {
        (namespace, source.source_id): age
        for namespace, sources in found.items()
        for source in sources
        if (age := (now - source.stamp).total_seconds()) > bound
    }
    return replace(
        native,
        pairs=frozenset(past),
        stale=frozenset(pair for pair, age in past.items() if age > max_age),
    )


async def kept(
    held: Withheld,
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    strict: bool = False,
    ch: Any = None,
) -> list[str]:
    """`uris` in order, without those `held` leaves out (`Withheld.hides_address`). The
    tags of the addresses that are no copy address are read once for the list
    (`documents.tags_of`, a decision statement), and only while a native withhold applies
    in the namespace (`Withheld.needs_tags`). A tags read that fails leaves every such
    address out and notes `source_withhold_unread`. With `strict`, for a caller to whom a
    missing address means a deleted document, an address left out because something was
    not read raises `StampsUnread` instead: a copy address where the stamps were not read,
    any other where the withhold cards or the tags were not."""
    asked = list(uris)
    native = [uri for uri in asked if not is_copy_address(uri)]
    if strict and (
        (namespace in held.unread and len(native) < len(asked))
        or (namespace in held.unread_native and native)
    ):
        raise StampsUnread("the namespace's withhold state was not read")
    tags: Mapping[str, Collection[str]] = {}
    if native and held.needs_tags(namespace):
        try:
            with query_tag("copy_withheld_tags"), decision_reads():
                tags = await documents.tags_of(org, namespace, native, ch=ch)
        except Exception as e:  # tags that cannot be read leave the addresses out, or refuse
            if strict:
                raise StampsUnread("the documents' tags were not read") from e
            _withhold_unread(org, e, what="tags")
            return [
                uri
                for uri in asked
                if is_copy_address(uri) and not held.hides_address(namespace, uri, tags=())
            ]
    return [uri for uri in asked if not held.hides_address(namespace, uri, tags=tags.get(uri, ()))]


async def withheld_for(org: str, pairs: Collection[tuple[str, str]], *, ch: Any = None) -> Withheld:
    """`withheld` for a reader that holds the (namespace, address) `pairs` alone: the
    native withhold of each of their namespaces, and the stamps of only those that hold a
    copy address among them, so a list with none reads no stamps and notes nothing of
    them."""
    return await withheld(
        org,
        sorted({namespace for namespace, _ in pairs}),
        copies={namespace for namespace, uri in pairs if is_copy_address(uri)},
        ch=ch,
    )


async def kept_at(
    org: str, pairs: Iterable[tuple[str, str]], *, strict: bool = False, ch: Any = None
) -> list[tuple[str, str]]:
    """`pairs`, each the (namespace, address) a read checks, in order, without those a
    read leaves out: one `withheld_for` read for them, then one `kept` call for each
    namespace's addresses."""
    asked = list(pairs)
    by_namespace: dict[str, list[str]] = {}
    for namespace, uri in asked:
        by_namespace.setdefault(namespace, []).append(uri)
    held = await withheld_for(org, asked, ch=ch)
    served = {
        (namespace, uri)
        for namespace, uris in by_namespace.items()
        for uri in await kept(held, org, namespace, uris, strict=strict, ch=ch)
    }
    return [pair for pair in asked if pair in served]


async def waiting_counts(
    org: str, namespace: str, now: datetime, *, ch: Any = None
) -> dict[str, int]:
    """What the namespace's weekly reminder counts of its assigned sources:
    `sources_withheld`, how many have their copies withheld at `now` with the deletion
    still ahead (`CopyTimes.withheld`, the source list's count), and `sources_delete_at`,
    the earliest of their deletion times in whole epoch seconds. `{}` when none is
    withheld. A naive `now` is read as UTC. The stamps are those `stamps` answers, and
    what it raises is raised: stamps that cannot be read are no zero. It takes no
    principal: its caller is the reminder pass, past that pass's gates."""
    sources = (await stamps(org, [namespace], ch=ch))[namespace]
    at = as_aware_utc(now)
    due = [
        when.delete_at for when in (times(source.stamp) for source in sources) if when.withheld(at)
    ]
    if not due:
        return {}
    return {"sources_withheld": len(due), "sources_delete_at": int(min(due).timestamp())}


async def hidden(org: str, namespace: str, source_uri: str, *, ch: Any = None) -> bool:
    """Whether a read of the one document at `source_uri` leaves it out."""
    return not await served(org, namespace, [source_uri], ch=ch)


async def served(
    org: str,
    namespace: str,
    source_uris: Iterable[str],
    *,
    strict: bool = False,
    ch: Any = None,
) -> list[str]:
    """`source_uris` in order, without the addresses a read of the namespace leaves
    out: a read that takes its addresses from here answers those as addresses that
    hold nothing. What is withheld is read once for the list (`withheld_for`, then
    `kept`, which `strict` is passed to), and not at all for no address."""
    uris = list(source_uris)
    if not uris:
        return []
    held = await withheld_for(org, [(namespace, uri) for uri in uris], ch=ch)
    return await kept(held, org, namespace, uris, strict=strict, ch=ch)
