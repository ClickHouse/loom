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
clocks rows are read apart from the stamps, as the stamps are (`NamespaceReads`), and kept
for `WITHHOLD_FRESH_S`, with a failure rule of their own: a card read that fails serves
the namespace's last good answer for up to `WITHHOLD_CARDS_STALE_S`, and a namespace with
none leaves out every document there that carries a `source:` tag
(`Withheld.unread_native`); a registry or clocks read that fails withholds only the
sources whose cards say withhold (`Withheld.unread_clocks`) and keeps nothing of their
namespaces. A reader to which a missing address means a deleted document refuses instead
of either (`kept` with `strict`). A failed stamps read never adds a native part. What a
native withhold leaves out decides what a reader sees, so a statement that carries it, and
its task's later ones, runs with the decision settings.

A source read by its whole collection that is past the deadline of an acknowledgement or a
declaration it lacks (`exposure.ack_state`) is withheld the same way, its stored deadline
compared on every request: a native source by its `source:<name>` tag (`Withheld.tagged`,
from the withhold read, `_read_withholding`, whose failure rule it shares), a source
assigned to a worker by its copy addresses (`Withheld.held_copies`, from its stamp row,
whose failure rule it shares). Neither is counted: a reader learns which sources are
withheld (`Withheld.ack_sources`), and which are due with a deadline still ahead
(`Withheld.due`), and nothing of what they hold. A write that withholds a source at once
drops this process's reads of its namespace (`forget_due`); every other process reads it
within `WITHHOLD_FRESH_S`. While a process's withhold read fails, it judges a native
source from the namespace's last good answer for up to `WITHHOLD_CARDS_STALE_S`, as it
judges the cards: a deadline that answer holds is still compared with the clock, but a
source stamped due since it was read serves there until a read succeeds or the answer
expires. A worker source's copies are left out while their stamps cannot be read.

An answer that reports coverage counts the copies its ranked statements withheld
(`counted_rows`): the statement selects the withheld term's positive form as a column in
place of filtering on it, reads twice its rows, serves the first rows that are not held
and counts the copies of the held rows ranked ahead of the last row served, so the count
stays inside the statement's own candidate head. A request that counts nothing sends the
statement unchanged.

Under an audience a counted search also ranks the namespaces the caller reads and the
audience does not (`Withheld.audience`): their rows are held, each counted under `audience`
alone whatever its copy state, and none is served. The ranked text, date and literal
statements take them in, so the count stays inside their own head; a keyword ranking from
postings counts them in a statement of its own beside it (`lexical_leg._cut_rows`); and the
vector leg ranks them in a read of their own, through their vector index where the request
may read it and by a scan elsewhere (`search._cut_nearest`). Those two reads beside a page
are bounded (`coverage_tally.count_beside`).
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

from server.auth.context import org_quota_key
from server.core import ch_params, request_work, tenant_pool
from server.core.background import gather_pair_or_cancel
from server.core.ch import (
    decision_reads,
    decision_reads_var,
    query_tag,
    sequential_reads,
    set_query_tag,
    set_quota_key,
)
from server.core.datetimes import as_aware_utc, utc_now
from server.core.error_summary import error_summary
from server.core.label_scope import LabelScope
from server.core.listed_names import quoted_name, quoted_names
from server.core.logging_config import log_value
from server.core.naming import is_reserved_name, shadow_of, target_of
from server.core.read_envelope import WithheldReason
from server.core.ttl_cache import TtlCache
from server.knowledge.app import coverage_tally
from server.knowledge.app.namespace_reads import NamespaceReads
from server.knowledge.domain import exposure
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.access_groups import HeadTerms
from server.knowledge.domain.assigned_source import (
    copy_source_id,
    held_sql,
    is_copy_address,
    withheld_sql,
)
from server.knowledge.domain.modes import native_withheld
from server.knowledge.domain.sources import (
    SOURCE_TAG_PREFIX,
    KnowledgeSource,
    always_withholds,
    is_assigned,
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
    """An active assigned source and when its connection was last verified, with its name,
    the deadline of an acknowledgement or a declaration it lacks and the state that
    deadline ends (`due` and `state`, set together: '' and None for no deadline), or a
    source whose copies a switch left in the namespace, with `SWITCHED_STAMP`."""

    source_id: str
    stamp: datetime
    name: str = ""
    due: str = ""
    state: exposure.State | None = None


class DueSource(NamedTuple):
    """A source due an acknowledgement or a declaration it lacks, with a deadline: its
    namespace and name, its state (`ack_due` or `declaration_due`) and its stored
    deadline."""

    namespace: str
    name: str
    state: exposure.State
    due: str


class StampsUnread(RuntimeError):
    """What a read of a namespace leaves out could not be learned: one read of its copy
    stamps, withhold cards or registrations found more rows than it may return, or a
    reader that cannot answer without them (`kept` with `strict`) found its stamps, its
    withhold cards, their sources' registrations or clocks rows, or its documents' tags
    unread."""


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


class _Withholding(NamedTuple):
    """A namespace's withhold cards of live native sources, each with its newest clocks
    row, and its native sources due an acknowledgement with a deadline (`due`), as one
    read answered them. `whole` is False when the cards' registrations or clocks rows were
    not read: each card is then answered with no clocks row, which withholds its source,
    and the answer is not kept."""

    rows: tuple[WithholdRow, ...] = ()
    whole: bool = True
    due: tuple[DueSource, ...] = ()


# How long a process answers a namespace's withhold cards from the read it kept.
WITHHOLD_FRESH_S: Final = STAMP_CACHE_SECONDS
# not a setting: how long a card read that fails serves the namespace's last good answer,
# as revocation keeps its last good snapshot
WITHHOLD_CARDS_STALE_S: Final = 600.0
# Each namespace's whole withhold answer, kept WITHHOLD_FRESH_S from the start of its read,
# and the reads in flight, which requests that miss a namespace at the same moment share.
_withholding: TtlCache[tuple[str, str], _Withholding] = TtlCache(
    WITHHOLD_FRESH_S, name="knowledge.withholding_sources", maxsize=10_000
)
_withholding_reads = NamespaceReads(
    _withholding, name="knowledge.withholding_sources", keep=lambda answer: answer.whole
)
# Each namespace's last whole answer, kept WITHHOLD_CARDS_STALE_S from the start of its
# read: what a card read that fails answers.
_last_good: TtlCache[tuple[str, str], _Withholding] = TtlCache(
    WITHHOLD_CARDS_STALE_S, name="knowledge.withholding_sources_last_good", maxsize=10_000
)
# The namespaces whose acknowledgement deadlines this process wrote since their last
# withhold read (`forget_due`), read next with sequential consistency, as `_changed` keeps
# the stamps'.
_due_written: TtlCache[tuple[str, str], bool] = TtlCache(
    WITHHOLD_FRESH_S, name="knowledge.withholding_sources_changed", maxsize=10_000
)


def forget(org: str, namespace: str) -> None:
    """Drop the namespace's stamps, and keep nothing of a read of them under way: the
    next request reads the store, with sequential consistency, so it finds the change
    this process just made though this replica has not received it yet."""
    _changed.put((org, namespace), True)
    _reads.forget(org, namespace)


def forget_due(org: str, namespace: str) -> None:
    """After this process stored the acknowledgement deadline of a source of `namespace`:
    drop its stamps (`forget`), which carry a worker source's deadline, and its withhold
    answer, which carries a native source's, each read next with sequential consistency,
    so this process withholds at once a source the write left past its deadline. The last
    good answer goes too, and a read under way keeps none: either predates the write, so a
    read that fails withholds the namespace's native sources rather than serve it."""
    forget(org, namespace)
    _due_written.put((org, namespace), True)
    _withholding_reads.forget(org, namespace)
    _last_good.pop((org, namespace))


def reset() -> None:
    """Tests only."""
    _reads.clear()
    _changed.clear()
    _withholding_reads.clear()
    _last_good.clear()
    _due_written.clear()


async def _read(org: str, namespaces: list[str], ch: Any) -> _Stamps:
    """The stamps of `namespaces`, read with sequential consistency when this process
    changed one of them since its last read (`forget`). A namespace changed while the read
    runs, or whose read fails, is read so again by the next read. Every request of the
    namespaces shares it: charged to the org and counted under its key in the pools'
    tenant reserve."""
    set_query_tag("knowledge.copy_stamps")
    set_quota_key(org_quota_key(org))
    tenant_pool.set_key(org)
    changed = [key for namespace in namespaces if _changed.pop(key := (org, namespace))]
    try:
        with decision_reads(), sequential_reads() if changed else contextlib.nullcontext():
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
        # What a deadline ends: a lacking declaration, else a lacking acknowledgement.
        state: exposure.State | None = None
        if row.ack_due_at:
            state = "ack_due" if row.declared else "declaration_due"
        found[row.namespace].append(
            SourceStamp(row.source_id, stamp, row.name, row.ack_due_at, state)
        )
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
    `namespaces`, `hides_address` (through `kept` when it holds addresses alone), `sql`,
    `head_terms`, `refuses` or `ahead_of_legs`, never the fields, so a field a later
    change adds is honoured by every caller."""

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
    # The namespaces whose withhold cards were read but not their sources' registrations or
    # clocks rows: each card's source there is in `tagged`, as a clock that cannot be read
    # counts as past its bound, and a strict reader refuses their addresses (`kept`).
    unread_clocks: frozenset[str] = frozenset()
    # The namespaces the request's audience cut, each one the caller reads: a counted
    # search reads them beside its own to count their rows, and every row of them, and of
    # their derived shadows, is left out (`search._held_where`).
    audience: frozenset[str] = frozenset()
    # (namespace, source id) of each source assigned to a worker past the deadline of an
    # acknowledgement or a declaration it lacks: its copies are left out, and no statement
    # counts them (`counted_where`).
    held_copies: frozenset[tuple[str, str]] = frozenset()
    # (namespace, name) of each source withheld past that deadline, native or assigned:
    # what a read names to its caller, never what they hold.
    ack_sources: frozenset[tuple[str, str]] = frozenset()
    # Each source due an acknowledgement or a declaration it lacks whose deadline has not
    # come: nothing of it is left out, and a search names it, never what it holds.
    due: frozenset[DueSource] = frozenset()

    def __bool__(self) -> bool:
        """Whether anything is left out."""
        return bool(self.namespaces)

    @property
    def namespaces(self) -> frozenset[str]:
        """Every namespace this leaves something out of: a caller that asks whether a
        namespace is filtered reads this."""
        return (
            frozenset(namespace for namespace, _ in self.pairs | self.held_copies)
            | self.unread
            | frozenset(namespace for namespace, _ in self.tagged)
            | self.unread_native
            | self.audience
        )

    @property
    def _copy_pairs(self) -> frozenset[tuple[str, str]]:
        """The sources whose copy addresses are left out: past the bound or withheld for
        an acknowledgement. A statement binds the two sets apart (`sql`)."""
        return self.pairs | self.held_copies

    @property
    def holds_copies(self) -> bool:
        """Whether a copy address that a counted read counts is left out (`counted_read`):
        the copies of a source withheld for an acknowledgement are left out uncounted."""
        return bool(self.pairs or self.unread)

    def needs_tags(self, namespace: str) -> bool:
        """Whether an address of the namespace that is no copy address is judged by its
        document's tags: while a native withhold applies there."""
        return namespace in self.unread_native or any(ns == namespace for ns, _ in self.tagged)

    def hides_address(self, namespace: str, source_uri: str, *, tags: Collection[str]) -> bool:
        """Whether the address is left out, given `tags`, those its document's stored rows
        carry: any address of a namespace the audience cut or of its shadow; a copy address
        of an unread namespace or under the prefix of a source past the bound; any other, a
        document of a native source withheld there, or one with a `source:` tag where the
        withhold cards were not read."""
        if target_of(namespace) in self.audience:
            return True
        if is_copy_address(source_uri):
            return (
                namespace in self.unread
                or (namespace, copy_source_id(source_uri)) in self._copy_pairs
            )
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

    def _audience_sql(self, params: dict[str, Any]) -> str:
        """A row of a namespace the audience cut or of its derived shadow, bound in
        `params` as `aud_wh`; '' when it cut none."""
        if not self.audience:
            return ""
        params["aud_wh"] = sorted({*self.audience, *map(shadow_of, self.audience)})
        return "has({aud_wh:Array(String)}, namespace)"

    def head_terms(self, namespace: str) -> HeadTerms:
        """The withholding in `namespace` as terms on a content shard head's address and
        tags: the copies of each source past its bound or switched away (their retirement
        rows' ids, whatever the source's row says now), every copy address where the stamps
        were not read, each withheld native source's `source:<name>` tag, and any `source:`
        tag where the withhold cards were not read. No term states an audience's cut: a
        shard's scope holds no namespace the audience cut (`access_scope.shard_scope`)."""
        return HeadTerms(
            copy_sources=frozenset(source for ns, source in self._copy_pairs if ns == namespace),
            copies=namespace in self.unread,
            tags=frozenset(tag for ns, tag in self.tagged if ns == namespace),
            any_source_tag=namespace in self.unread_native,
        )

    def refuses(self, namespace: str, uris: Sequence[str] | None = None) -> bool:
        """Whether a strict caller, to whom a missing address means a deleted document, is
        refused in `namespace` before any tags are read: a copy address where the stamps
        were not read, any other where the withhold cards or their sources' registrations or
        clocks rows were not. `uris` are the addresses asked for; a statement that has not
        read its rows yet (None) may meet either."""
        copies = uris is None or any(is_copy_address(u) for u in uris)
        native = uris is None or any(not is_copy_address(u) for u in uris)
        return (copies and namespace in self.unread) or (
            native and (namespace in self.unread_native or namespace in self.unread_clocks)
        )

    def ahead_of_legs(self) -> Withheld:
        """What a read of candidates ahead of the search legs leaves out: the copies of
        sources past the bound or withheld for an acknowledgement, and the documents a
        native withhold leaves out, those of `tagged` and, where the withhold cards were
        not read, every one with a `source:` tag. A copy where the stamps were not read
        stays a candidate, as a leg that reads the stamps later may serve it, and a counted
        read names such a copy as unverified; the audience's cut is the legs' alone
        (`withheld` sets none). A withhold that lifts between this read and a leg's lets
        that leg serve a document no candidate read saw, one the reader may read by then."""
        return Withheld(
            pairs=self.pairs,
            org=self.org,
            tagged=self.tagged,
            unread_native=self.unread_native,
            held_copies=self.held_copies,
        )

    def sql(self, params: dict[str, Any]) -> str:
        """`hides_address` as a WHERE term over `namespace` and `source_uri` alone, its
        values set in `params`: the copies' term (`withheld_sql`), the term of the copies
        withheld for an acknowledgement (`_acked_sql`) and, while a native withhold applies
        or the audience cut a namespace, `NOT` the native held addresses and `NOT` the cut
        namespaces' rows; '' when nothing is left out. The pairs are bound in parameters
        that each fit one form field of a ClickHouse request. Build it in the task that
        sends its statement: a native part marks that task's statements as decision
        statements."""
        terms = [
            withheld_sql(self.pairs, self.unread, params, fields=ch_params.chunks),
            self._acked_sql(params),
        ]
        for held in (self._native_sql(params), self._audience_sql(params)):
            if held:
                terms.append(f"NOT {held}")
        return " AND ".join(term for term in terms if term)

    def held_sql(self, params: dict[str, Any]) -> tuple[str, str, str]:
        """The three expressions a counted statement selects as `held`, `stale` and
        `aud_held`: a row `sql` leaves out, but a copy of a source withheld for an
        acknowledgement, which its WHERE leaves out uncounted (`counted_where`); of those a
        copy past the copy age bound; a row of a namespace the audience cut, '' when it cut
        none. Each parameter is bound in `params` to the value `sql` binds it to, so a
        statement built from `sql` on the same dict reads the same values after this. A
        held row of a native withhold is served by no counted statement and counted by
        none (`count_held`)."""
        held, stale = held_sql(self.pairs, self.stale, self.unread, params, fields=ch_params.chunks)
        audience = self._audience_sql(params)
        for term in (self._native_sql(params), audience):
            if term:
                held = term if held == "0" else f"({held}) OR {term}"
        return held, stale, audience

    def counted_where(self, where: list[str], params: dict[str, Any]) -> list[str]:
        """`where`, the scope of a statement that selects `held_sql`, with the term that
        leaves out the copies of the sources withheld for an acknowledgement, bound in
        `params` as `sql` binds it: no statement reads or counts them, as a reader is told
        of such a source by its name alone."""
        term = self._acked_sql(params)
        return [*where, term] if term else where

    def _acked_sql(self, params: dict[str, Any]) -> str:
        """The WHERE term that leaves out the copies of `held_copies`, its pairs bound in
        `params` under their own name (`wh_acked`), never under `wh_pairs`, which
        `held_sql` binds to the pairs past the bound alone; '' for none."""
        return withheld_sql(self.held_copies, (), params, fields=ch_params.chunks, name="wh_acked")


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
    of `Withheld.held_sql`: the first `window` rows that are not held, in order, and the
    held rows ranked before the last of them. A row of a namespace the audience cut is
    held, so it is never served."""
    served: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    for row in rows:
        if len(served) == window:
            break
        (held if row["held"] else served).append(row)
    return Served(served, held, short=len(served) < window and len(rows) >= 2 * window)


def count_held(rows: Iterable[dict[str, Any]]) -> None:
    """Count the addresses of the held `rows` of a counted statement into the open
    tally, each once: a row of a namespace the audience cut under `audience` alone,
    whatever its copy state, so no other count holds what the audience may not read; a
    copy past the copy age bound under `stale_copy`; any other copy under
    `unverified_copy`. Any other held document, a native withhold's, is not counted."""
    for row in rows:
        reason: WithheldReason
        if row.get("aud_held"):
            reason = "audience"
        elif is_copy_address(row["source_uri"]):
            reason = "stale_copy" if row["stale"] else "unverified_copy"
        else:
            continue
        coverage_tally.add_withheld(reason, [(row["namespace"], row["source_uri"])])


# A ranked statement as `counted_read` sends it: as it is (None), or counting the rows it
# withholds, selecting the three expressions of `Withheld.held_sql`.
Read = Callable[[tuple[str, str, str] | None], Awaitable[list[dict[str, Any]]]]


async def counted_read(
    held: Withheld, params: dict[str, Any], window: int, read: Read
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The rows one ranked statement that reads `window` rows serves, and the held rows
    ranked ahead of the last of them, whose copies the caller counts (`count_held`).
    `read(None)` sends the statement as it is, its WHERE leaving the withheld copies
    out; `read(terms)` sends it without that term, its WHERE leaving out only the copies
    no statement counts (`Withheld.counted_where`), selecting `terms`
    (`Withheld.held_sql`, bound in `params`) as `held`, `stale` and `aud_held` and
    reading twice the rows. With no copy and no namespace of the audience withheld, or no
    tally open, only `read(None)` runs and no row is held. The rows served are those
    `read(None)` returns whenever the held rows leave `window` others in the counted
    read; otherwise `read(None)` runs as well and its rows are served, beside the first
    read's held rows. A native withhold alone counts nothing, so only `read(None)` runs
    for it."""
    if not (held.holds_copies or held.audience) or not coverage_tally.counting():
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


def _log_unread(org: str, e: BaseException, *, what: str) -> None:
    log.warning(
        "withhold %s unread for org %s; native sources are withheld by the failure rule: %s",
        what,
        log_value(org),
        error_summary(e),
    )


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


def _answers(
    cards: Iterable[tuple[str, str, str]],
    clocks: Mapping[tuple[str, str], tuple[datetime, str]],
    *,
    whole: bool,
) -> dict[str, _Withholding]:
    """`cards` by namespace, each with its source's clocks row in `clocks`, none when
    absent."""
    found: dict[str, list[WithholdRow]] = {}
    for namespace, name, source_id in sorted(cards):
        at, body = clocks.get((namespace, source_id), (None, None))
        found.setdefault(namespace, []).append(WithholdRow(name, body, at))
    return {namespace: _Withholding(tuple(rows), whole) for namespace, rows in found.items()}


async def _with_clocks(
    org: str, cards: Sequence[tuple[str, str, str]], ch: Any
) -> dict[str, _Withholding]:
    """The `cards` of live native registrations (`_live_native`) by namespace, each with
    its source's newest clocks row. A registry read that fails answers every card with no
    clocks row, and a clocks read that fails every live card, so each withholds its
    source, and neither answer is whole."""
    try:
        live = await _live_native(org, cards, ch)
    except Exception as e:  # noqa: BLE001 — a registration that cannot be read withholds every card's source
        _log_unread(org, e, what="registry")
        return _answers(cards, {}, whole=False)
    if not live:
        return {}
    try:
        clocks = await catalog_store.newest_clocks_of(
            org,
            sorted({namespace for namespace, _, _ in live}),
            sorted({source_id for _, _, source_id in live}),
            ch=ch,
        )
    except Exception as e:  # noqa: BLE001 — a clock that cannot be read counts as past its bound
        _log_unread(org, e, what="clocks")
        return _answers(live, {}, whole=False)
    return _answers(live, clocks, whole=True)


def _ack_due(rows: Iterable[KnowledgeSource]) -> dict[str, tuple[DueSource, ...]]:
    """The native sources of `rows`, each holding a deadline, that take an acknowledgement
    they lack, by namespace: a native source takes no declaration, and a source assigned
    to a worker is judged from its stamp row (`_read_stamps`)."""
    now = utc_now()
    found: dict[str, list[DueSource]] = {}
    for src in rows:
        if is_assigned(src) or exposure.ack_state(src, exposure.caps_of(src.kind), now=now) is None:
            continue
        found.setdefault(src.namespace, []).append(
            DueSource(src.namespace, src.name, "ack_due", src.ack_due_at)
        )
    return {namespace: tuple(due) for namespace, due in found.items()}


async def _read_withholding(org: str, namespaces: list[str], ch: Any) -> dict[str, _Withholding]:
    """Each of `namespaces` and its withhold answer: the cards and the native sources due
    an acknowledgement with a deadline at once, then the cards' registrations and clocks
    rows only for a namespace with one (`_with_clocks`). A read of the cards or of the due
    sources that fails, or finds more than STAMP_READ_ROWS rows, raises. A whole answer is
    kept as the namespace's last good one, unless this process wrote a deadline while the
    read ran (`forget_due`): the answer may predate it. Decision statements under their own
    query tag, with sequential consistency when this process wrote a deadline of one of
    `namespaces` since its last read, and so again by the next read when this one fails;
    a failure is logged here, once for every request that waits for the read. Every request
    of the namespaces shares it: charged to the org and counted under its key in the pools'
    tenant reserve."""
    set_quota_key(org_quota_key(org))
    tenant_pool.set_key(org)
    changed = [key for namespace in namespaces if _due_written.pop(key := (org, namespace))]
    began, generation = time.monotonic(), _last_good.generation
    with (
        query_tag("copy_withheld_sources"),
        decision_reads(),
        sequential_reads() if changed else contextlib.nullcontext(),
    ):
        try:
            # A read that fails cancels the other: either failure fails the answer.
            cards, due = await gather_pair_or_cancel(
                catalog_store.withholding_cards(org, namespaces, limit=STAMP_READ_ROWS + 1, ch=ch),
                store.ack_due_in(org, namespaces, limit=STAMP_READ_ROWS + 1, ch=ch),
            )
            if len(cards) > STAMP_READ_ROWS or len(due) > STAMP_READ_ROWS:
                raise StampsUnread("withhold cards over the read's bound")
        except Exception as e:
            for key in changed:
                _due_written.put(key, True)
            _log_unread(org, e, what="cards")
            raise
        found = await _with_clocks(org, cards, ch) if cards else {}
    held = _ack_due(due)
    answers = {
        namespace: found.get(namespace, _Withholding())._replace(due=held.get(namespace, ()))
        for namespace in namespaces
    }
    for namespace, answer in answers.items():
        if answer.whole:
            _last_good.put((org, namespace), answer, started=began, generation=generation)
    return answers


async def _native(org: str, namespaces: Sequence[str], ch: Any) -> Withheld:
    """The native part of `withheld` for `namespaces` now: `tagged`, `unread_native` and
    `unread_clocks`. A reserved name is answered empty with no read. The others are
    answered from this process's cache; the namespaces that miss are read together, and
    requests that miss one at the same moment share one read (`NamespaceReads`). A card
    read that fails answers each namespace from its last good answer, at most
    WITHHOLD_CARDS_STALE_S old, and puts one with none in `unread_native`; a registry or
    clocks read that fails puts the namespaces of the cards it answered in
    `unread_clocks`. Either notes `source_withhold_unread`. `native_withheld` is decided
    on every call against the rows."""
    asked = [ns for ns in dict.fromkeys(namespaces) if not is_reserved_name(ns)]
    unread: frozenset[str] = frozenset()
    try:
        found = await _withholding_reads.get(
            org, asked, lambda org, missed: _read_withholding(org, sorted(missed), ch)
        )
    except Exception:  # noqa: BLE001 — logged by the read; the last good answer serves, else withholds
        found = {ns: good for ns in asked if (good := _last_good.get((org, ns))) is not None}
        unread = frozenset(ns for ns in asked if ns not in found)
        degradations.partial("knowledge", "source_withhold_unread")
    unread_clocks = frozenset(ns for ns, answer in found.items() if not answer.whole)
    if unread_clocks:
        degradations.partial("knowledge", "source_withhold_unread")
    now = utc_now()
    acked: set[tuple[str, str]] = set()
    due: set[DueSource] = set()
    for answer in found.values():
        for source in answer.due:
            if exposure.past_due(source.due, now):
                acked.add((source.namespace, source.name))
            else:
                due.add(source)
    tagged = frozenset(
        (ns, source_tag(row.name))
        for ns, answer in found.items()
        for row in answer.rows
        if native_withheld(row.body, row.computed_at, now)
    ) | frozenset((ns, source_tag(name)) for ns, name in acked)
    if not (tagged or unread):
        # The org is kept only for a native part to bind: two answers with none compare equal.
        return Withheld(due=frozenset(due))
    return Withheld(
        org=org,
        tagged=tagged,
        unread_native=unread,
        unread_clocks=unread_clocks,
        ack_sources=frozenset(acked),
        due=frozenset(due),
    )


async def _stamps_or_none(org: str, namespaces: list[str], ch: Any) -> _Stamps | None:
    """`stamps` of `namespaces`; None, logged and noted `copy_stamps_unread`, for stamps
    that cannot be read."""
    try:
        return await stamps(org, namespaces, ch=ch)
    except Exception as e:  # noqa: BLE001 — an unread freshness withholds, it must not fail the read
        log.warning(
            "copy stamps unread for org %s; its copy addresses are withheld: %s",
            log_value(org),
            error_summary(e),
        )
        degradations.partial("knowledge", "copy_stamps_unread")
        return None


async def withheld(
    org: str,
    namespaces: Sequence[str],
    *,
    copy_namespaces: Collection[str] | None = None,
    ch: Any = None,
) -> Withheld:
    """What a read of `namespaces` leaves out now: the sources whose stamp is more than
    `bound_seconds()` old, and of those the ones past the copy age bound
    (`Withheld.stale`), a stamp exactly at the bound served; the native sources set to
    withhold whose deletion clock is past its bound (`_native`); and the sources past the
    deadline of an acknowledgement or a declaration they lack (`Withheld.held_copies`,
    `Withheld.ack_sources`), with those due one whose deadline has not come
    (`Withheld.due`), which serve. Each comparison is
    made on every call against the kept rows. The stamps are read for those of
    `namespaces` in `copy_namespaces`, every one when None: a reader that holds addresses
    alone names those that hold a copy address (`withheld_for`). The stamps and the
    withhold cards are read at once. Never raises: stamps that cannot be read leave out
    every copy address of the namespaces they were read for, and the request is noted
    `copy_stamps_unread`; withhold cards that cannot be read follow `_native`'s rule and
    note `source_withhold_unread`."""
    stamped = (
        list(namespaces)
        if copy_namespaces is None
        else [ns for ns in namespaces if ns in copy_namespaces]
    )
    if not stamped:
        return await _native(org, namespaces, ch)
    native, found = await asyncio.gather(
        _native(org, namespaces, ch), _stamps_or_none(org, stamped, ch)
    )
    if found is None:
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
    # An assigned source with a deadline takes its acknowledgement or declaration whatever
    # its card names, so its deadline alone decides.
    acked: list[tuple[str, SourceStamp]] = []
    due = set(native.due)
    for namespace, sources in found.items():
        for source in sources:
            if source.state is None:  # no deadline
                continue
            if exposure.past_due(source.due, now):
                acked.append((namespace, source))
            else:
                due.add(DueSource(namespace, source.name, source.state, source.due))
    return replace(
        native,
        pairs=frozenset(past),
        stale=frozenset(pair for pair, age in past.items() if age > max_age),
        held_copies=frozenset((namespace, source.source_id) for namespace, source in acked),
        ack_sources=native.ack_sources | {(namespace, source.name) for namespace, source in acked},
        due=frozenset(due),
    )


async def kept(
    held: Withheld,
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    strict: bool = False,
    scope: LabelScope | None = None,
    ch: Any = None,
) -> list[str]:
    """`uris` in order, without those `held` leaves out (`Withheld.hides_address`). The
    tags of the addresses that are no copy address are read once for the list, a decision
    statement, and only while a native withhold applies in the namespace
    (`Withheld.needs_tags`): of every row of the namespace at them (`documents.tags_of`),
    or with `scope`, the request's label scope of the namespace whose condition reads a
    label column (another target's raises `ValueError`), of the versions of the name at
    each address whose head a read under that scope serves, as
    `source_claims.served_document` picks it, and of the target whenever the scope admits
    its head, every version of the target and those of a shadow the scope reads, judged by
    ClickHouse's heads and under the Postgres authority by the authority's as well
    (`documents.served_tags`): a document the caller's labels hide withholds no address of
    theirs, nor does a shadow document or version they are not served, and the document
    they are served is judged by its own tags and its target's. Either read takes in rows
    the caller's labels hide, and an address it leaves out answers before the reads an
    address that holds nothing goes on to, so the request holds its store figures back
    before it, for every caller: by `scope` and the org, as the reader that passed it held
    them (`request_work.withhold_store_parts_under`), or with no scope where the org may
    hold a labelled row (`request_work.withhold_store_parts_in`). A tags read that fails
    leaves every such address out and notes `source_withhold_unread`. With `strict`, for a
    caller to whom a missing address means a deleted document, an address left out
    because something was not read raises `StampsUnread` instead: a copy address where
    the stamps were not read, any other where the withhold cards, their sources'
    registrations or clocks rows, or the tags were not."""
    asked = list(uris)
    native = [uri for uri in asked if not is_copy_address(uri)]
    if strict and held.refuses(namespace, asked):
        raise StampsUnread("the namespace's withhold state was not read")
    tags: Mapping[str, Collection[str]] = {}
    if native and held.needs_tags(namespace):
        if scope is not None and scope.targets != (namespace,):
            targets = (
                "every name"
                if scope.targets is None
                else quoted_names(scope.targets) or "other names"
            )
            raise ValueError(f"kept reads {quoted_name(namespace)} under a scope of {targets}")
        if scope is None:
            await request_work.withhold_store_parts_in(org)
        else:  # the reader's own hold: under a label condition the org is not asked
            await request_work.withhold_store_parts_under(org, scope)
        try:
            with query_tag("copy_withheld_tags"), decision_reads():
                if scope is not None and scope.reads_labels:
                    tags = await documents.served_tags(org, scope, native, ch=ch)
                else:  # no label condition: every row of the namespace there
                    tags = await documents.tags_of(org, namespace, native, ch=ch)
        except Exception as e:  # tags that cannot be read leave the addresses out, or refuse
            if strict:
                raise StampsUnread("the documents' tags were not read") from e
            _log_unread(org, e, what="tags")
            degradations.partial("knowledge", "source_withhold_unread")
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
        copy_namespaces={namespace for namespace, uri in pairs if is_copy_address(uri)},
        ch=ch,
    )


async def kept_at(
    org: str, pairs: Iterable[tuple[str, str]], *, strict: bool = False, ch: Any = None
) -> list[tuple[str, str]]:
    """`pairs`, each the (namespace, address) a read checks, in order, without those a
    read leaves out: one `withheld_for` read for them, then one `kept` call for each
    namespace's addresses, run at once."""
    asked = list(pairs)
    by_namespace: dict[str, list[str]] = {}
    for namespace, uri in asked:
        by_namespace.setdefault(namespace, []).append(uri)
    held = await withheld_for(org, asked, ch=ch)
    lists = await asyncio.gather(
        *(
            kept(held, org, namespace, uris, strict=strict, ch=ch)
            for namespace, uris in by_namespace.items()
        )
    )
    served = {
        (namespace, uri)
        for namespace, uris in zip(by_namespace, lists, strict=True)
        for uri in uris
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


async def hidden(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    scope: LabelScope | None = None,
    ch: Any = None,
) -> bool:
    """Whether a read of the one document at `source_uri` leaves it out; `scope` as
    `kept` takes it."""
    return not await served(org, namespace, [source_uri], scope=scope, ch=ch)


async def served(
    org: str,
    namespace: str,
    source_uris: Iterable[str],
    *,
    strict: bool = False,
    scope: LabelScope | None = None,
    ch: Any = None,
) -> list[str]:
    """`source_uris` in order, without the addresses a read of the namespace leaves
    out: a read that takes its addresses from here answers those as addresses that
    hold nothing. What is withheld is read once for the list (`withheld_for`, then
    `kept`, which `strict` and `scope` are passed to), and not at all for no address."""
    uris = list(source_uris)
    if not uris:
        return []
    held = await withheld_for(org, [(namespace, uri) for uri in uris], ch=ch)
    return await kept(held, org, namespace, uris, strict=strict, scope=scope, ch=ch)
