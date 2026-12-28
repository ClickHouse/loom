"""Turn maps written beside the documents they describe (docs/architecture/discussion-contract.md).

A sync pass writes a meeting or chat item only through `write_item`, which hands its map
to the document write; `writes.commit_text` writes it after the document's row, at the
revision the row landed as. Every other write of a discussion row (a move's copy, a
same-text rewrite, an uploaded transcript's ingest) records its map after the row with
`record_turn_map` or `record_turn_maps`. A map write that fails never fails the stored
document: it is counted `deferred`, and the document reads `section`.

Only a write with its source in hand stamps its participants' person identities
(`stamp`): `write_item` and the turn backfill. A move's copy, a carried rewrite and an
upload record the keys their map already holds, so a moved copy never links through its
new namespace's identity streams.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import batched
from typing import Any, NamedTuple

from server.core.ch import own_write_reads
from server.core.error_summary import error_summary
from server.knowledge.app import (
    attribution_optout,
    identity_stream,
    legal_holds,
    source_profile,
    suppression,
)
from server.knowledge.domain import access_list, kinds
from server.knowledge.domain.attribution_optout import OptOut, relabel
from server.knowledge.domain.discussion import (
    DiscussionItem,
    TurnMap,
    discussion_kind,
    turn_mapped_doc,
)
from server.knowledge.domain.legal_holds import EMPTY as EMPTY_HOLDS
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.sources import (
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    home,
    json_object,
)
from server.knowledge.store import discussion_turns
from server.knowledge.store.documents import DocumentInsertRow, DocumentRow, row_of
from server.memory.app import person_identity
from server.memory.domain.person_identity import (
    IDENTITIES_MAX,
    IdentityScope,
    ParticipantRef,
    PersonIdentity,
)
from server.observability.metrics import record_turn_map_write

log = logging.getLogger(__name__)


@dataclass(slots=True)
class _TurnReads:
    """What one source turn has read for its source, each once. An ungated turn keeps the
    suppressor of its namespace (a failed read kept as its SuppressionUnreadable), its
    attribution opt-out list (likewise) and the held set of where its documents live.
    Each first read runs under `lock`, so the writes a turn runs at once (a worker copy
    turn's visits) wait for it rather than read the list again. Gated or not, a turn also
    keeps the keys of the person record each of its participants' store ids links
    (`stamp`), so an id already read is not read again; a failed read is not kept. That
    cache takes no lock: writes running at once may each read an id neither has yet."""

    suppressor: suppression.Suppressor | suppression.SuppressionUnreadable | None = None
    optout: OptOut | attribution_optout.OptOutUnreadable | None = None
    held: HeldSet | None = None
    linked: dict[str, tuple[str, ...]] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_TURN_READS: ContextVar[_TurnReads | None] = ContextVar("turn_reads", default=None)


@contextlib.contextmanager
def turn_reads() -> Iterator[None]:
    """The block's ungated writes, one source turn's, read the source's suppressor, opt-out
    list and held set once, and its writes do not read again a store id's person record
    one of them read (`stamp`). They are dropped when the block ends, so a pass holds the
    keep-out list of each turn in flight and no other, and a later turn reads the entries
    again."""
    token = _TURN_READS.set(_TurnReads())
    try:
        yield
    finally:
        _TURN_READS.reset(token)


async def turn_suppressor(src: KnowledgeSource) -> suppression.Suppressor:
    """The suppressor of `src.namespace` a write of the turn applies: the gate's in a
    gated turn (a gate that cannot read it blocks the turn), else read once a turn.
    SuppressionUnreadable when that read failed, raised again for each later write of the
    turn with no other read: the write stores nothing and its item waits."""
    from server.knowledge.app import source_gate  # source_gate reaches writes

    if (gate := source_gate.current()) is not None:
        assert gate.suppressor is not None  # open_gate reads it
        return gate.suppressor
    turn = _TURN_READS.get()
    if turn is None:
        found = await _read_suppressor(src)
    else:
        async with turn.lock:
            if turn.suppressor is None:
                turn.suppressor = await _read_suppressor(src)
            found = turn.suppressor
    if isinstance(found, suppression.SuppressionUnreadable):
        # A new exception each time: the kept one holds the failed read's traceback.
        raise suppression.SuppressionUnreadable(src.namespace) from found
    return found


async def _read_suppressor(
    src: KnowledgeSource,
) -> suppression.Suppressor | suppression.SuppressionUnreadable:
    """The suppressor of `src.namespace`, or the SuppressionUnreadable its read raised."""
    try:
        return await suppression.suppressor(src.org, src.namespace)
    except suppression.SuppressionUnreadable as e:
        return e


async def turn_optout(src: KnowledgeSource) -> OptOut:
    """The attribution opt-out list of `src.namespace` a meeting map of the turn applies:
    the gate's when it read one (a gate that cannot read it blocks the turn), else read
    once a turn. OptOutUnreadable when that read failed, raised again for each later write
    of the turn: the write stores nothing and its item waits."""
    from server.knowledge.app import source_gate  # source_gate reaches writes

    if (gate := source_gate.current()) is not None and gate.optout is not None:
        return gate.optout
    turn = _TURN_READS.get()
    if turn is None:
        found = await _read_optout(src)
    else:
        async with turn.lock:
            if turn.optout is None:
                turn.optout = await _read_optout(src)
            found = turn.optout
    if isinstance(found, attribution_optout.OptOutUnreadable):
        raise attribution_optout.OptOutUnreadable(src.namespace) from found
    return found


async def _read_optout(src: KnowledgeSource) -> OptOut | attribution_optout.OptOutUnreadable:
    try:
        return await attribution_optout.read(src.org, src.namespace)
    except attribution_optout.OptOutUnreadable as e:
        return e


async def _turn_held(src: KnowledgeSource) -> HeldSet:
    """An ungated turn's held set of where `src`'s documents live (a mirrored source's
    mirror, which reads its namespace's source targets), read once a turn. HoldsUnreadable
    fails the item's write: nothing is stored without the person's turns while a hold may
    keep them."""
    turn = _TURN_READS.get()
    if turn is None:
        return await legal_holds.held_set(src.org, home(src)[0])
    async with turn.lock:
        if turn.held is None:
            turn.held = await legal_holds.held_set(src.org, home(src)[0])
        return turn.held


async def stamp(
    src: KnowledgeSource, maps: Sequence[TurnMap], *, unkeyed: Sequence[Collection[int]] = ()
) -> list[TurnMap]:
    """`maps`, one out per map in and in order, with each participant's person identity
    (`person_identity.identify`): the key of its verified email and, while `src`'s
    identity stream is on, the keys of the person record its own upstream id names in
    that stream, which writes into the registration's namespace, a mirrored source's too;
    a source whose stream is off reads no record. A participant's name is never read, and
    a store id's record a sync turn read is not read again (`turn_reads`). `unkeyed`,
    when given, holds per map the indexes of the participants that get no keys:
    they go to `identify` with no identifier, so nothing of theirs is hashed or read."""
    skips = unkeyed or [()] * len(maps)
    refs = [
        ParticipantRef()
        if i in skip
        else ParticipantRef(p.email, p.email_verified, p.store_id, linkable=bool(p.upstream_id))
        for tm, skip in zip(maps, skips, strict=True)
        for i, p in enumerate(tm.participants)
    ]
    scope = (
        IdentityScope(src.namespace, identity_stream.origin(src)) if src.identity_stream else None
    )
    turn = _TURN_READS.get()
    linked = turn.linked if turn is not None else {}
    found: list[PersonIdentity] = []
    for part in batched(refs, IDENTITIES_MAX):
        found += await person_identity.identify(src.org, part, scope=scope, linked=linked)
    keys = iter(i.keys for i in found)
    return [
        replace(tm, participants=tuple(replace(p, person_keys=next(keys)) for p in tm.participants))
        for tm in maps
    ]


class TurnMapDeferred(Exception):
    """A document row is in and the turn map written beside it is not (`record_turn_map`
    answered False): its writer writes the map again later."""

    def __init__(self, source_uri: str) -> None:
        super().__init__(f"the turn map of {source_uri} was not written")
        self.source_uri = source_uri


async def write_item(
    src: KnowledgeSource,
    f: Mapping[str, Any],
    item: DiscussionItem,
    *,
    ingested_format: str,
    permissions: access_list.AccessList = access_list.UNREAD,
    description: str | None = None,
    modified_at: datetime | None = None,
    kind_tags: Sequence[str] = (),
) -> bool:
    """Write one meeting, chat, issue or page item of a sync pass at `item.meta.address`
    with its turn map (a page's holds its blocks' authors; `source_sync.write_document`):
    titled `item.title`, dated `modified_at` when given (when a meeting's transcript
    completed), else by the item's time (the listing's `modifiedTime` when the item has
    none), carrying `item.metadata` and tagged with its kind's own tags (`kind_tags`). `f`
    stays the listing item, so its revision key is kept byte for byte; its `createdTime`
    (else the meeting's start) and `author` are stamped with the item's type, the author only
    while their turns survive the speaker suppression and the attribution opt-out
    (`suppressed_for_write`). The participants left are stamped with their person
    identities (`stamp`). `description`, when given, is stored instead of one taken from
    the text. False, writing nothing, as `write_document` answers; its exceptions go on, as
    do those of `suppressed_for_write`."""
    from server.knowledge.app import source_sync  # source_sync imports writes

    suppressed = await suppressed_for_write(src, item)
    item, address = suppressed.result.item, item.meta.address
    item = replace(item, turn_map=(await stamp(src, [item.turn_map]))[0])
    when, starts = modified_at or item.meta.item_time, item.meta.starts_at
    stamped = {
        "name": item.title,
        "createdTime": str(f.get("createdTime") or (starts.isoformat() if starts else "")),
        # Read after the suppression and the opt-out: a person either removed takes their
        # name out too.
        "author": kinds.author_after(str(f.get("author") or ""), item.turn_map),
        "item_type": item.meta.item_type,
    }
    written = await source_sync.write_document(
        src,
        {**f, **stamped},
        address,
        item.text,
        ingested_format=ingested_format,
        extra_metadata=dict(item.metadata) or None,
        permissions=permissions,
        turn_map=item.turn_map,
        source_date=when.isoformat() if when is not None else None,
        description=description,
        item_meta=item.meta,
        kind_tags=kind_tags,
        suppressor=suppressed.suppressor,
    )
    if written:
        await after_written(src, address, suppressed)
    return written


async def _suppressed(
    src: KnowledgeSource, suppress: suppression.Suppressor, item: DiscussionItem
) -> tuple[suppression.SuppressionResult, list[int]]:
    """`item` as the namespace's keep-out entries in `suppress` leave it, and the legal
    holds that keep it whole: when an entry drops a turn and a hold of the home namespace
    covers the address, the held answer, which changes nothing. HoldsUnreadable as
    `_turn_held`."""
    from server.knowledge.app import source_gate  # source_gate reaches writes

    gate = source_gate.current()
    address = item.meta.address
    result = suppress.apply(item, held=False)
    hold_ids: list[int] = []
    held = EMPTY_HOLDS
    if result.entries:  # the home namespace's holds, read only when a turn is dropped
        held = gate.held if gate is not None else await _turn_held(src)
    if not held.empty():
        stored = await legal_holds.held_documents(src.org, home(src)[0], [address], held=held)
        hold_ids = sorted({*held.covers({src.name}, address), *stored.get(address, ())})
        if hold_ids:
            result = suppress.apply(item, held=True)
    return result, hold_ids


async def keeps_out(src: KnowledgeSource) -> bool:
    """Whether the namespace holds an active keep-out entry, as the turn's writes read the
    entries (`turn_suppressor`). SuppressionUnreadable as for a write."""
    return bool((await turn_suppressor(src)).entries)


async def as_stored(src: KnowledgeSource, item: DiscussionItem) -> tuple[str | None, int]:
    """The text `write_item` would store of `item`, and the turns the namespace's keep-out
    entries removed from it: none while a legal hold keeps the item whole. The text is the
    entries' version without the boilerplate the source's profile strips
    (`source_profile.strip_for`), which `write_document` strips before its keep-out test
    and the secret screen read it. None for the text when an entry that erased the
    document at its address whole keeps this version out, as `write_document` refuses it.
    Writes nothing: no document, audit row or wait row. SuppressionUnreadable and
    HoldsUnreadable as `write_item`; a failed profile read as `write_document`'s."""
    suppress = await turn_suppressor(src)
    result, _hold_ids = await _suppressed(src, suppress, item)
    stored = result.item
    text = stored.text
    if (strip := await source_profile.strip_for(src)) is not None:
        text = (await strip.off_loop(text)).text
    if await suppress.kept_out_by(stored.meta.address, stored.title, text):
        return None, 0
    return text, result.dropped


class Suppressed(NamedTuple):
    """An item made ready for its write by `suppressed_for_write`: the suppression's
    result, whose item is the one to store, the ids of the legal holds that kept turns of
    it, and the suppressor the write applies to its text again."""

    result: suppression.SuppressionResult
    hold_ids: list[int]
    suppressor: suppression.Suppressor


async def suppressed_for_write(src: KnowledgeSource, item: DiscussionItem) -> Suppressed:
    """`item` of `src` as a write stores it: its suppressed speakers' turns dropped, or
    kept while a legal hold on its address keeps them, and then, for a meeting map
    whatever the source's kind, each person on the namespace's attribution opt-out list
    read as `Participant` (`turn_optout`), so an erased person's words go rather than
    being relabelled. Every write of a discussion item from a source runs it, a sync
    pass's and a source worker's copy alike. Raises SuppressionUnreadable, HoldsUnreadable
    and OptOutUnreadable; the write then stores nothing and its item waits."""
    suppress = await turn_suppressor(src)
    result, hold_ids = await _suppressed(src, suppress, item)
    if result.item.turn_map.kind == "meeting":
        relabelled, _ = relabel(result.item, await turn_optout(src))
        result = replace(result, item=relabelled)
    return Suppressed(result, hold_ids, suppress)


async def after_written(src: KnowledgeSource, address: str, suppressed: Suppressed) -> None:
    """After the write of a `suppressed_for_write` item landed at `address`: the audit rows
    of the turns it dropped and the wait rows of the turns a hold kept
    (`suppression.after_write`, which raises when the wait rows cannot be written)."""
    await suppression.after_write(
        src.org,
        home(src)[0],
        address,
        suppressed.result,
        hold_ids=suppressed.hold_ids,
        source_name=src.name,
        source_id=src.source_id,
        actor=SYNC_WORKER_ACTOR,
    )


def _doc(row: DocumentInsertRow | DocumentRow) -> DocumentRow:
    # not served: the row only keys the turn map written at it
    return row if isinstance(row, DocumentRow) else row_of(row)


async def record_turn_map(
    row: DocumentInsertRow | DocumentRow, turn_map: TurnMap | None, *, strict: bool = False
) -> bool:
    """Write `turn_map` at the key of `row`, a document row that is in; False for no map.
    A failed write is counted `deferred` and logged, then raised when `strict` (a caller
    that takes its row back or keeps its source on it) and otherwise answered False."""
    if turn_map is None:
        return False
    return await _record([(_doc(row), turn_map)], strict=strict)


async def record_turn_maps(
    pairs: Sequence[tuple[DocumentInsertRow | DocumentRow, TurnMap]],
) -> bool:
    """`record_turn_map` for several rows in one insert; never raises. No pair, no insert."""
    if not pairs:
        return False
    return await _record([(_doc(row), tm) for row, tm in pairs], strict=False)


async def _record(pairs: list[tuple[DocumentRow, TurnMap]], *, strict: bool) -> bool:
    try:
        await discussion_turns.write_turn_maps(pairs)
    except Exception as e:  # a stored document's write must not fail on its turn map
        record_turn_map_write(outcome="deferred", n=len(pairs))
        doc = pairs[0][0]
        log.warning(
            "turn map deferred for %s/%s/%s%s: %s",
            doc.org,
            doc.namespace,
            doc.source_uri,
            f" and {len(pairs) - 1} more" if len(pairs) > 1 else "",
            error_summary(e),
        )
        if strict:
            raise
        return False
    record_turn_map_write(outcome="written", n=len(pairs))
    return True


async def head_maps(heads: Sequence[DocumentRow]) -> dict[str, TurnMap]:
    """source_uri -> the turn map of each turn-mapped head's own revision (a discussion's,
    or a page's map of its blocks' authors), one read for them all; none when no head is
    turn-mapped. A head without a map has no entry."""
    keys = {
        h.source_uri: (h.namespace, h.source_uri, h.revision)
        for h in heads
        if turn_mapped_doc(json_object(h.metadata))
    }
    if not keys:
        return {}
    # The heads were read as own writes: a replica without the map of a head just written
    # would leave the windows and the new revision built from it without one for good.
    with own_write_reads():
        found = await discussion_turns.turn_maps_many(heads[0].org, list(keys.values()))
    return {uri: found[key] for uri, key in keys.items() if key in found}


async def carried_maps(
    writes: Sequence[tuple[DocumentRow | None, str, Mapping[str, Any]]],
) -> dict[str, TurnMap]:
    """source_uri -> the head's turn map, for each write of (head, content, metadata) that
    stores its turn-mapped head's own text again (a reindex, a rechunk, an unguarded
    rewrite of the same text) under the same kind: the text is unchanged byte for byte, so
    the turns still sit where they did, and the write's windows snap to them
    (`head_maps`)."""
    return await head_maps(
        [
            head
            for head, content, metadata in writes
            if head is not None
            and content == head.content
            and discussion_kind(metadata) == discussion_kind(json_object(head.metadata))
        ]
    )


async def carried_map(
    head: DocumentRow | None, content: str, metadata: Mapping[str, Any]
) -> TurnMap | None:
    """`carried_maps` of one write: the head's map when the write stores its own text again
    under its kind, else None, read only then."""
    if head is None:
        return None
    return (await carried_maps([(head, content, metadata)])).get(head.source_uri)


__all__ = [
    "Suppressed",
    "TurnMapDeferred",
    "after_written",
    "as_stored",
    "carried_map",
    "carried_maps",
    "head_maps",
    "keeps_out",
    "record_turn_map",
    "record_turn_maps",
    "stamp",
    "suppressed_for_write",
    "turn_optout",
    "write_item",
]
