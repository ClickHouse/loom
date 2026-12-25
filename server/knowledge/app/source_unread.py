"""What a document source's full listing saw and did not read: noted while the listing
runs, recorded once it ends, and served to namespace admins
(docs/architecture/document-sources.md, What Loom has not read).

A native sync turn binds one `Collector` (`collecting`), and the producers note into it:
the sync gate each item a rule or the retention kept out, a chat turn each channel it does
not read, and `write_document` each document a person erasure's keep-out entry keeps out
whole. Outside `collecting()` a note does nothing. Only the turn that ends a complete full
listing records it (`flush`): a delta turn's notes are partial, and dropped. The record is
the copies whose access lists are past the source's permission lag, a sample of the
addresses in `loom.knowledge_source_unread` and the summary the source's sync state keeps,
in its namespace row or, for a source whose sync state lives in the mirror, in its mirror
row. A worker source's last commit of a complete full listing records the counts it
carried, with no address (`counted`).

`knowledge.source.list` and `knowledge.source.inspect` serve the summary to namespace
admins alone (`answers`): a platform admin both parts, any other admin the shared part
alone, so nothing it receives is computed from a private entry."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from server.auth import machines
from server.core import request_work
from server.core.ch import query_tag
from server.core.datetimes import as_aware_utc, utc_now
from server.core.diagnostics import private_work
from server.erasure.app import speaker_entries
from server.knowledge.api.models_source_unread import KnowledgeSourceUnread, UnreadItem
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
    json_object,
)
from server.knowledge.store import source_unread as store
from server.knowledge.store import sources as source_store
from server.observability import degradations, metrics
from server.settings import settings

log = logging.getLogger(__name__)

QUERY_TAG = "knowledge.source.unread"


@dataclass(slots=True)
class Collector:
    """One listing's notes, in two parts: `private` takes every note of a source whose
    copies are mirrored (`mirrored`), a private item's, and a hold in a namespace other
    than the source's own; `shared` the rest."""

    src: KnowledgeSource
    mirrored: bool
    shared: Tally = field(default_factory=Tally)
    private: Tally = field(default_factory=Tally)

    def note(
        self,
        reason: Reason,
        address: str,
        *,
        item_key: str = "",
        rule_id: str = "",
        item_private: bool = False,
    ) -> None:
        private = item_private or self.mirrored
        entry = Entry(reason, address, item_key, rule_id, private)
        (self.private if private else self.shared).note(entry)

    def note_counts(self, counts: Mapping[str, int]) -> None:
        (self.private if self.mirrored else self.shared).add(counts)

    def note_kept_out(self, entry_id: str, address: str, *, namespace: str) -> None:
        private = self.mirrored or namespace != self.src.namespace
        (self.private if private else self.shared).hold(namespace, entry_id, address)


def _mirrored(src: KnowledgeSource) -> bool:
    """Whether every item of `src` is a private entry: its copies are not shown to every
    reader of its namespace, or they live in the mirror."""
    return src.access != NAMESPACE_ACCESS or passes.copies_in_mirror(src)


_CURRENT: ContextVar[Collector | None] = ContextVar("source_unread", default=None)


@contextmanager
def collecting(src: KnowledgeSource) -> Iterator[Collector]:
    """Bind a collector of `src`'s listing for the block."""
    col = Collector(src, mirrored=_mirrored(src))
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


def note_kept_out(entry_id: str, address: str, *, namespace: str) -> None:
    """A document the keep-out entry `entry_id` of `namespace` kept out of the bound
    listing whole; nothing outside `collecting()`. The address is never written or
    logged."""
    if (col := _CURRENT.get()) is not None:
        col.note_kept_out(entry_id, address, namespace=namespace)


def _iso(at: datetime) -> str:
    return as_aware_utc(at).isoformat(timespec="seconds")


async def flush(col: Collector, *, listing_id: str, mirror: str) -> Summary:
    """Record `col`'s complete full listing `listing_id`, `mirror` being where a private
    entry's copies would be ('' when the source's namespace has none, whose private rows
    are then not stored): the copies past the source's permission lag counted under
    `acl_stale`, a sample of the addresses inserted once every live replica runs the
    table's migration, and each keep-out entry's line dated. A failed read of the copies
    or the dates is logged and leaves that reason uncounted or those dates ''; a failed
    insert raises, and the caller keeps the summary it had."""
    src, now = col.src, utc_now()
    with query_tag(QUERY_TAG):
        uncounted = await _stale_copies(col, mirror, now)
        await _insert(col, listing_id, mirror, now)
        shared = col.shared.part(person=await _lines(src.org, col.shared))
        private = col.private.part(uncounted=uncounted, person=await _lines(src.org, col.private))
    summary = Summary(listing_id, _iso(now), shared, private)
    log.info(
        "source.unread recorded: source %s listing %s counts %s",
        src.source_id,
        listing_id,
        dict(shared.counts),
    )
    metrics.record_source_unread(merged(shared, private).counts)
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
    # The copies past the sample are counted with no address.
    col.private.add({"acl_stale": total - len(addresses)})
    return ()


async def _insert(col: Collector, listing_id: str, mirror: str, now: datetime) -> None:
    if not await machines.fleet_at_cached(store.UNREAD_MIGRATION):
        return
    src = col.src
    rows = [
        store.unread_row(src, listing_id, e, namespace=src.namespace, at=now)
        for e in sample(col.shared.per_reason)
    ]
    if mirror:
        rows += [
            store.unread_row(src, listing_id, e, namespace=mirror, at=now)
            for e in sample(col.private.per_reason)
        ]
    await store.insert(rows)


async def _lines(org: str, tally: Tally) -> list[PersonLine]:
    """The part's keep-out lines: each lined entry dated by one read per namespace, an
    entry removed since its holds left out; a namespace whose dates could not be read
    keeps its lines with no date."""
    dated: dict[tuple[str, str], str] = {}
    for namespace, ids in lined_entries(tally.held).items():
        try:
            found = await speaker_entries.created_at_of(org, namespace, ids)
        except Exception as e:  # noqa: BLE001 — a line with no date is still served
            log.warning("source.unread: keep-out dates unread: %s", type(e).__name__)
            dated.update(((namespace, i), "") for i in ids)
            continue
        dated.update(((namespace, i), _iso(at)) for i, at in found.items())
    return person_lines(tally.held, dated)


def counted(src: KnowledgeSource, *, listing_id: str, counts: Mapping[str, int]) -> Summary:
    """The summary of a worker source's complete full listing `listing_id` from the
    counts its last commit carried: no address, so no sample and no line."""
    col = Collector(src, mirrored=_mirrored(src))
    col.note_counts(counts)
    shared, private = col.shared.part(), col.private.part()
    metrics.record_source_unread(merged(shared, private).counts)
    return Summary(listing_id, _iso(utc_now()), shared, private)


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
    at = as_aware_utc(row["seen_at"])
    return UnreadItem(
        reason=str(row["reason"]),
        address=str(row["address"]),
        rule_id=str(row["rule_id"]),
        item_key=str(row["item_key"]),
        seen_at=at.isoformat(timespec="seconds") if at is not None else "",
    )


async def unread_view(
    src: KnowledgeSource,
    detail: Mapping[str, Any],
    *,
    viewer: catalog_card.Viewer,
    mirror: str,
    rows: bool,
) -> KnowledgeSourceUnread | None:
    """The summary the sync-state `detail` holds as `viewer` is shown it; None unless a
    namespace admin, and before a listing was recorded. A viewer shown every item
    (`catalog_card.visible_item` of a private one) gets both parts merged; any other
    admin the shared part alone. With `rows` (inspect), the sampled rows follow the lines:
    the private ones, in `mirror`, only to a viewer shown every item. Raises when the rows
    cannot be read."""
    if not viewer.namespace_admin:
        return None
    summary = Summary.of(detail.get(SUMMARY_KEY))
    if summary is None:
        return None
    whole = catalog_card.visible_item(True, mirrored=True, admitted=False, viewer=viewer) == "full"
    part = merged(summary.shared, summary.private) if whole else summary.shared
    items = _lines_of(part)
    if rows:
        namespaces = [src.namespace, mirror] if whole and mirror else [src.namespace]
        with query_tag(QUERY_TAG), private_work() if len(namespaces) > 1 else nullcontext():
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
    org: str,
    namespace: str,
    srcs: Sequence[KnowledgeSource],
    details: Mapping[str, Mapping[str, Any]],
    *,
    admin: Callable[[KnowledgeSource], Awaitable[bool]],
    platform_admin: bool,
    op: str,
    rows: bool = False,
) -> dict[str, KnowledgeSourceUnread | None]:
    """{name: unread} of the sources of `srcs` whose namespace the caller administers
    (`admin`), from their sync states `details` by name; a source whose sync state lives
    in the mirror reads its mirror row, one read for every such source, which a caller
    who administers none of them never causes. A source whose summary or rows could not
    be read answers None, noted as `unread_failed`."""
    shown = [s for s in srcs if await admin(s)]
    if not shown:
        return {}
    viewer = catalog_card.Viewer(namespace_admin=True, platform_admin=platform_admin)
    # A platform admin's rows include the private ones, which live in the mirror.
    mirror, mirrored = await _mirror_states(
        org, namespace, shown, op=op, rows_in_mirror=rows and platform_admin
    )
    out: dict[str, KnowledgeSourceUnread | None] = {}
    for src in shown:
        in_mirror = passes.listing_in_mirror(src)
        if in_mirror and mirrored is None:
            out[src.name] = None
            continue
        detail = (mirrored or {}).get(src.source_id, {}) if in_mirror else details.get(src.name)
        try:
            out[src.name] = await unread_view(
                src, detail or {}, viewer=viewer, mirror=mirror, rows=rows
            )
        except Exception as e:  # noqa: BLE001 — an unread record must not fail the answer
            degradations.partial(op, "unread_failed", e)
            out[src.name] = None
    return out


async def _mirror_states(
    org: str,
    namespace: str,
    srcs: Sequence[KnowledgeSource],
    *,
    op: str,
    rows_in_mirror: bool,
) -> tuple[str, dict[str, dict[str, Any]] | None]:
    """The namespace's live mirror ('' for none) and, by source id, the sync state each
    of `srcs` keeps there; ('', {}) unread when none keeps it there and no row is read
    there (`rows_in_mirror`), and ('', None) when the read fails or the call is unbound,
    noted as `unread_failed`."""
    from server.knowledge.app import mirrors  # it reaches the sync modules

    listed = [s for s in srcs if passes.listing_in_mirror(s)]
    if not listed and not rows_in_mirror:
        return "", {}
    try:
        mirror = await mirrors.live_mirror(org, namespace)
        if not listed or not mirror:
            return mirror, {}
        if not request_work.mark_mirrored():
            raise RuntimeError("unbound")  # an unbound direct call reads no mirror
        with private_work():
            states = await source_store.read_states(
                org, mirror, {s.source_id: s.source_id for s in listed}
            )
    except Exception as e:  # noqa: BLE001 — a failed mirror read leaves those sources' unread null
        degradations.partial(op, "unread_failed", e)
        return "", None
    return mirror, {sid: json_object(row.get("detail", "")) for sid, row in states.items()}
