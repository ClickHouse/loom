"""What a document source's full listing saw and did not read: noted while the listing
runs, recorded once it ends, and served to namespace admins
(docs/architecture/document-sources.md, What Loom has not read).

A native sync turn binds one `Collector` (`collecting`), and the producers note into it:
the sync gate each item a rule or the retention kept out, a chat turn each channel it does
not read, and `write_document` each document a person erasure's keep-out entry keeps out
whole. Outside `collecting()` a note does nothing. Only the turn that ends a complete full
listing records it (`flush`): a delta turn's notes are partial, and dropped. A Slack
listing spans many turns, and the one that ends it records every channel's reason but,
of the items a rule, the retention or a keep-out entry kept out, only its own; when its
channel listing failed or stopped at its page limit, `excluded` is uncounted
(`note_uncounted`). The record is the copies whose access lists are past the source's
permission lag, a sample of the addresses in `loom.knowledge_source_unread` and the
summary the source's sync state keeps, in its namespace row or, for a source whose sync
state lives in the mirror, in its mirror row. A worker source's last commit of a complete
full listing records the counts it carried, with no address (`counted`).

`knowledge.source.list` and `knowledge.source.inspect` serve the summary to namespace
admins alone (`answers`): a platform admin both parts, any other admin the shared part
alone, so nothing it receives is computed from a private entry, and for a source whose
every item is a private entry only that its record is shown to platform admins
(`private_only`)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from server.auth import machines
from server.core.ch import query_tag
from server.core.datetimes import iso_seconds, utc_now
from server.core.diagnostics import private_work
from server.erasure.app import speaker_entries
from server.knowledge.api.models_source_unread import KnowledgeSourceUnread, UnreadItem
from server.knowledge.app.source_passes import MirrorSide
from server.knowledge.domain import catalog_card
from server.knowledge.domain import source_passes as passes
from server.knowledge.domain.source_unread import (
    PERSON_REASON,
    PERSON_RULE,
    SUMMARY_KEY,
    Entry,
    Part,
    PersonLine,
    Reason,
    Summary,
    Tally,
    lined_entries,
    merged,
    person_lines,
    sample,
)
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    NAMESPACE_ACCESS,
    KnowledgeSource,
    home,
)
from server.knowledge.store import source_unread as store
from server.observability import degradations, metrics
from server.settings import settings

log = logging.getLogger(__name__)

QUERY_TAG = "knowledge.source.unread"


@dataclass(slots=True)
class Collector:
    """One listing's notes, in two parts: `private` takes every note of a source whose
    every item is a private entry (`all_private`) and a private item's; `shared` the
    rest. `uncounted`: the reasons the listing could not note whole, uncounted in both
    parts."""

    src: KnowledgeSource
    all_private: bool
    shared: Tally = field(default_factory=Tally)
    private: Tally = field(default_factory=Tally)
    uncounted: set[Reason] = field(default_factory=set)

    def note(
        self,
        reason: Reason,
        address: str,
        *,
        item_key: str = "",
        rule_id: str = "",
        item_private: bool = False,
    ) -> None:
        private = item_private or self.all_private
        entry = Entry(reason, address, item_key, rule_id, private)
        (self.private if private else self.shared).note(entry)

    def note_counts(self, counts: Mapping[str, int]) -> None:
        (self.private if self.all_private else self.shared).add(counts)

    def note_kept_out(self, entry_id: str, address: str) -> None:
        (self.private if self.all_private else self.shared).hold(entry_id, address)


def all_private(src: KnowledgeSource) -> bool:
    """Whether every item of `src` is a private entry: its copies are not shown to every
    reader of its namespace, or they live in the mirror."""
    return src.access != NAMESPACE_ACCESS or passes.copies_in_mirror(src)


_CURRENT: ContextVar[Collector | None] = ContextVar("source_unread", default=None)


@contextmanager
def collecting(src: KnowledgeSource) -> Iterator[Collector]:
    """Bind a collector of `src`'s listing for the block."""
    col = Collector(src, all_private=all_private(src))
    token = _CURRENT.set(col)
    try:
        yield col
    finally:
        _CURRENT.reset(token)


def note(
    reason: Reason,
    address: str,
    *,
    item_key: str = "",
    rule_id: str = "",
    item_private: bool = False,
) -> None:
    """An item the bound listing saw and did not read; nothing outside `collecting()`."""
    if (col := _CURRENT.get()) is not None:
        col.note(reason, address, item_key=item_key, rule_id=rule_id, item_private=item_private)


def note_uncounted(reason: Reason) -> None:
    """A reason the bound listing could not note whole, such as a channel listing that
    failed or stopped at its page limit: its count is left out of the record and the
    reason named uncounted. Nothing outside `collecting()`."""
    if (col := _CURRENT.get()) is not None:
        col.uncounted.add(reason)


def note_kept_out(entry_id: str, address: str) -> None:
    """A document the keep-out entry `entry_id` kept out of the bound listing whole;
    nothing outside `collecting()`. The entry is one of the source's namespace, whose
    entries every write of the source applies, also where its copies live in the mirror.
    The address is never written or logged."""
    if (col := _CURRENT.get()) is not None:
        col.note_kept_out(entry_id, address)


async def flush(col: Collector, *, listing_id: str, mirror: str) -> Summary:
    """Record `col`'s complete full listing `listing_id`, `mirror` being where a private
    entry's copies would be ('' when the source's namespace has none, whose private rows
    are then not stored): the copies past the source's permission lag counted under
    `acl_stale`, a sample of the addresses inserted once every live replica runs the
    table's migration, and each keep-out entry's line dated. A part is truncated when an
    address it noted is not stored, and leaves out the count of a reason the listing
    could not note whole (`note_uncounted`). A failed read of the copies or the dates is
    logged and leaves that reason uncounted or those dates ''; a failed insert raises,
    and the caller keeps the summary it had."""
    src, now = col.src, utc_now()
    with query_tag(QUERY_TAG):
        stale = await _stale_copies(col, mirror, now)
        shared_rows, private_rows = await _insert(col, listing_id, mirror, now)
        shared = col.shared.part(
            stored=shared_rows, uncounted=col.uncounted, person=await _lines(src, col.shared)
        )
        private = col.private.part(
            stored=private_rows,
            uncounted=col.uncounted.union(stale),
            person=await _lines(src, col.private),
        )
    summary = Summary(listing_id, iso_seconds(now), shared, private)
    log.info(
        "source.unread recorded: source %s listing %s counts %s",
        src.source_id,
        listing_id,
        dict(shared.counts),
    )
    return summary


async def _stale_copies(col: Collector, mirror: str, now: datetime) -> tuple[str, ...]:
    """Note the copies of a source whose copies carry access lists (a mirrored one's, in
    its mirror) read before its permission lag, into the private part; the reasons that
    read could not count."""
    src = col.src
    if src.access != MIRRORED_ACCESS or not mirror:
        return ()
    namespace, tag = home(replace(src, mirror=mirror))
    cutoff = now - timedelta(seconds=settings.knowledge_source_acl_stale_seconds)
    try:
        with private_work():
            addresses, total = await store.stale_copies(src.org, namespace, tag, cutoff=cutoff)
    except Exception as e:  # noqa: BLE001 — an unread count is shown unknown, never fails the record
        log.warning("source.unread: stale copies of %s unread: %s", src.source_id, type(e).__name__)
        return ("acl_stale",)
    for address in addresses:
        col.private.note(Entry("acl_stale", address, item_private=True))
    # The copies past the read's limit are counted, their addresses left out.
    col.private.past_sample("acl_stale", total - len(addresses))
    return ()


async def _insert(col: Collector, listing_id: str, mirror: str, now: datetime) -> tuple[int, int]:
    """Store each part's sample once every live replica runs the table's migration, the
    private one only in `mirror`; how many rows the shared and the private part stored."""
    if not await machines.fleet_at_cached(store.UNREAD_MIGRATION):
        return 0, 0
    src = col.src
    shared = [
        store.unread_row(src, listing_id, e, namespace=src.namespace, at=now)
        for e in sample(col.shared.per_reason)
    ]
    private = (
        [
            store.unread_row(src, listing_id, e, namespace=mirror, at=now)
            for e in sample(col.private.per_reason)
        ]
        if mirror
        else []
    )
    await store.insert([*shared, *private])
    return len(shared), len(private)


async def _lines(src: KnowledgeSource, tally: Tally) -> list[PersonLine]:
    """The part's keep-out lines: its lined entries dated by one read of the source's
    namespace, an entry removed since its holds left out; dates that could not be read
    leave the lines undated."""
    ids = lined_entries(tally.held)
    if not ids:
        return []
    try:
        found = await speaker_entries.created_at_of(src.org, src.namespace, ids)
        dated = {entry_id: iso_seconds(at) for entry_id, at in found.items()}
    except Exception as e:  # noqa: BLE001 — a line with no date is still served
        log.warning("source.unread: keep-out dates unread: %s", type(e).__name__)
        dated = dict.fromkeys(ids, "")
    return person_lines(tally.held, dated)


def counted(src: KnowledgeSource, *, listing_id: str, counts: Mapping[str, int]) -> Summary:
    """The summary of a worker source's complete full listing `listing_id` from the
    counts its last commit carried: no address, so no sample and no line."""
    col = Collector(src, all_private=all_private(src))
    col.note_counts(counts)
    return Summary(listing_id, iso_seconds(utc_now()), col.shared.part(), col.private.part())


def recorded(summary: Summary) -> None:
    """Count `summary`'s items by reason (`loom.source.unread_items`), once the sync state
    that holds it is written: a write that fails counts nothing."""
    metrics.record_source_unread(merged(summary.shared, summary.private).counts)


def _lines_of(part: Part) -> list[UnreadItem]:
    return [
        UnreadItem(
            reason=PERSON_REASON,
            rule_id=PERSON_RULE,
            entry_id=line.entry_id,
            created_at=line.created_at,
            count=line.count,
        )
        for line in part.person
    ]


def _row_item(row: Mapping[str, Any]) -> UnreadItem:
    return UnreadItem(
        reason=str(row["reason"]),
        address=str(row["address"]),
        rule_id=str(row["rule_id"]),
        item_key=str(row["item_key"]),
        seen_at=iso_seconds(row["seen_at"]),
    )


async def _view(
    src: KnowledgeSource, detail: Mapping[str, Any], *, whole: bool, mirror: str, rows: bool
) -> KnowledgeSourceUnread | None:
    """The summary the sync-state `detail` holds, to an admin shown every item (`whole`:
    both parts merged) or not (the shared part alone); None before a listing was
    recorded. With `rows` (inspect), the sampled rows follow the lines: the private ones,
    in `mirror` ('' for a source whose listing does not live there), only `whole`.
    Raises when the rows cannot be read."""
    summary = Summary.of(detail.get(SUMMARY_KEY))
    if summary is None:
        return None
    part = merged(summary.shared, summary.private) if whole else summary.shared
    items = _lines_of(part)
    if rows:
        reads_mirror = whole and bool(mirror)
        namespaces = [src.namespace, mirror] if reads_mirror else [src.namespace]
        with query_tag(QUERY_TAG), private_work() if reads_mirror else nullcontext():
            found = await store.read_listing(src.org, namespaces, src.source_id, summary.listing_id)
        items += [_row_item(r) for r in found if whole or not r["item_private"]]
    return KnowledgeSourceUnread(
        listing_id=summary.listing_id,
        at=summary.at,
        counts=dict(part.counts),
        uncounted=list(part.uncounted),
        truncated=part.truncated,
        items=items,
    )


async def answers(
    srcs: Sequence[KnowledgeSource],
    details: Mapping[str, Mapping[str, Any]],
    *,
    admin: Callable[[KnowledgeSource], Awaitable[bool]],
    platform_admin: bool,
    side: MirrorSide,
    op: str,
    rows: bool = False,
) -> dict[str, KnowledgeSourceUnread | None]:
    """{name: unread} of the sources of `srcs` whose namespace the caller administers
    (`admin`), from their sync states `details` by name; a source whose sync state lives
    in the mirror reads it from `side`, the mirror the request read once for a platform
    admin (`source_passes.mirror_side`). An admin shown every item
    (`catalog_card.visible_item` of a private one) gets both parts; any other admin the
    shared part alone, or, for a source whose every item is a private entry
    (`all_private`), `private_only` with nothing else, from its config and no read. A
    source whose summary or rows could not be read answers None, noted as
    `unread_failed`."""
    viewer = catalog_card.Viewer(namespace_admin=True, platform_admin=platform_admin)
    whole = catalog_card.visible_item(True, mirrored=True, admitted=False, viewer=viewer) == "full"
    out: dict[str, KnowledgeSourceUnread | None] = {}
    for src in srcs:
        if not await admin(src):
            continue
        if not whole and all_private(src):
            out[src.name] = KnowledgeSourceUnread(listing_id="", at="", private_only=True)
            continue
        in_mirror = passes.listing_in_mirror(src)
        if in_mirror and side.failed:
            degradations.partial(op, "unread_failed")
            out[src.name] = None
            continue
        detail = side.states.get(src.source_id) if in_mirror else details.get(src.name)
        try:
            out[src.name] = await _view(
                src, detail or {}, whole=whole, mirror=side.mirror if in_mirror else "", rows=rows
            )
        except Exception as e:  # noqa: BLE001 — an unread record must not fail the answer
            degradations.partial(op, "unread_failed", e)
            out[src.name] = None
    return out
