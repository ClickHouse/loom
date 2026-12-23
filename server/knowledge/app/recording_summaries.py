"""The meeting store's summary of a recorded meeting, copied beside its transcript by a
`recording` source with `summaries` on.

A summary lives at its transcript's address with the last path segment `meeting_summary`
in place of `recordings` (`recording_copies.summary_address`), and is written only while
its transcript copy is live: as a machine-authored derived document (`author_kind` `bot`,
class `derived`) whose `derived_from` names the transcript at the revision read after the
transcript's write. Its metadata keeps that revision (`source_transcript_revision`), so a
summary is sent again once its transcript moves to another revision. It is never mined
(`source_sync.UNMINED_FORMATS`), and it retires with its transcript: a privacy removal of
the transcript takes it (`document_removals.privacy_remove`), and a recording turn ends by
retiring the summaries whose transcript holds no live copy (`sweep`). A new summary takes
room under the source's document bound as a new transcript does, and judging a
meeting's summary costs one of the pass bound.

A summary is free text that neither the speaker suppression nor the opt-out relabel can
rewrite, so a meeting that names a person either list holds has no summary written
(`_Lists.withheld`): a person a speaker erasure keeps out of the namespace's writes, whose
meeting's stored summary is then retired as the erasure decided, or a person on the
attribution opt-out list. A stored transcript keeps neither the turns nor the name of a
person the suppression took out, so its meeting is also withheld while a turn of it reads
the suppression's placeholder (`_lost_turns`). An erasure's rewrite of a stored
transcript leaves its summary built from an older revision: while an entry is active,
each turn's sweep retires such a summary when the rewritten map shows the person
(`_retire_erased`). Both lists are the ones the turn's transcript writes apply
(`discussion_writes.turn_suppressor`, `discussion_writes.turn_optout`). A summary written
before the person joined the opt-out list stays until its address is excluded. Neither
the summary's text nor either list is logged.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from server.clients import recording
from server.core.ch import decision_reads, own_write_reads
from server.erasure.domain.speaker_match import match_turn_map
from server.knowledge.api.models_anchors import DerivedFromIn
from server.knowledge.app import attribution_optout, discussion_writes, suppression
from server.knowledge.app import source_sync as sync
from server.knowledge.domain.attribution_optout import OptOut
from server.knowledge.domain.discussion import ItemMeta, Participant, TurnMap
from server.knowledge.domain.recording_copies import (
    SUMMARY_FORMAT,
    clean,
    summary_address,
    summary_revision,
)
from server.knowledge.domain.removals import Decided
from server.knowledge.domain.sources import KnowledgeSource, home
from server.knowledge.domain.speaker_text import PLACEHOLDER
from server.knowledge.domain.transcripts import OPTED_OUT_LABEL
from server.knowledge.store import discussion_turns, documents
from server.knowledge.store import sources as store

log = logging.getLogger("loom.knowledge.source_sync")

ORPHANS_PER_TURN = 500  # not a setting: the orphaned summaries one turn retires
MOVED_PER_TURN = 100  # not a setting: the summaries behind their transcript one turn judges
# The sync-state counts of a turn's summaries: written, read as gone (a 404, the stored
# copy kept) and withheld for a person a speaker erasure or the opt-out list holds.
COUNTS = ("summaries_written", "summary_gone", "summary_withheld")
# Why a meeting's summary is not copied: a speaker erasure's entry names one of its
# people, a person on the opt-out list does, or a list or the stored map cannot be read.
Withheld = Literal["", "erased", "opted_out", "unread"]
# Reads a meeting instance's participants as the store gives them now.
People = Callable[[], Awaitable[Sequence[Participant]]]


def covered(optout: OptOut, turn_map: TurnMap) -> bool:
    """Whether a meeting's map names a person on the opt-out list: a turn or participant
    the relabel rewrites (`attribution_optout.relabel`), or a turn an earlier write
    relabelled already. Decided at write time and never stored."""
    if any(t.speaker == OPTED_OUT_LABEL for t in turn_map.turns):
        return True
    if optout.empty():
        return False
    matched = match_turn_map(optout.person(), turn_map, "", selected=None)
    return bool(matched.turn_ids or matched.participants)


@dataclass(frozen=True, slots=True)
class _Lists:
    """The speaker suppression and attribution opt-out list the turn's transcript writes
    apply."""

    suppressor: suppression.Suppressor
    optout: OptOut

    def withheld(self, turn_map: TurnMap, address: str) -> Withheld:
        """Why the summary of the meeting whose transcript is at `address` and has the map
        `turn_map` is not copied; '' when it may be. A speaker erasure's entry names a
        person by a speaker key or the topic (`Suppressor.named_in`), wherever the
        erasure selected their turns: a summary cannot keep some of them out."""
        if self.suppressor.named_in(turn_map, "", address):
            return "erased"
        return "opted_out" if covered(self.optout, turn_map) else ""

    def may_name(self) -> bool:
        """Whether either list names anyone."""
        return bool(self.suppressor.entries) or not self.optout.empty()


async def _lost_turns(src: KnowledgeSource, transcript_uri: str, turn_map: TurnMap) -> bool:
    """Whether the stored transcript at `transcript_uri`, of map `turn_map`, holds a turn the
    speaker suppression or an erasure's rewrite took out: the renderer leaves it as its
    placeholder paragraph with no speaker (`speaker_text.remove_turns`). The text is read
    only when the map holds a turn of that shape."""
    spans = [
        (t.char_start, t.char_end)
        for t in turn_map.turns
        if not t.speaker and t.char_end - t.char_start == len(PLACEHOLDER)
    ]
    if not spans:
        return False
    # not served: the summary step reads its own source's transcript; the answer decides
    # what an erasure keeps out
    with own_write_reads(), decision_reads():
        doc = await documents.get_one(src.org, home(src)[0], transcript_uri)
    return doc is not None and any(doc.content[a:b] == PLACEHOLDER for a, b in spans)


async def _lists(src: KnowledgeSource) -> _Lists | None:
    """The turn's lists; None when either cannot be read, so nothing is copied that it
    may hold."""
    try:
        return _Lists(
            await discussion_writes.turn_suppressor(src), await discussion_writes.turn_optout(src)
        )
    except (suppression.SuppressionUnreadable, attribution_optout.OptOutUnreadable):
        return None


def _count(turn: sync.TurnResult, key: str) -> None:
    turn.kind_state[key] = turn.kind_state.get(key, 0) + 1


async def _withhold(
    src: KnowledgeSource,
    address: str,
    kept: dict[str, str] | None,
    why: Withheld,
    turn: sync.TurnResult,
) -> None:
    """Count a withheld summary; one a speaker erasure withholds retires its stored copy,
    as a sync write the erasure holds does (`sync.retire_kept_out`)."""
    _count(turn, "summary_withheld")
    if why == "erased" and kept is not None:
        await sync.retire_kept_out(src, address)


async def write_summary(
    src: KnowledgeSource,
    token: str,
    uuid: str,
    transcript_uri: str,
    *,
    meeting_id: str,
    start: datetime,
    turn: sync.TurnResult,
    turn_map: TurnMap | None = None,
    people: People | None = None,
    copies: Mapping[str, dict[str, str]] | None = None,
) -> None:
    """Copy the summary of the meeting instance `uuid` beside its live transcript copy at
    `transcript_uri`, titled by the map's topic. `turn_map`: the map the transcript was
    just written from, before the speaker suppression and the opt-out relabel; None reads
    the stored one, from which they took the people they remove, so it is judged with
    `people` too, read only when the map alone does not withhold the summary, a list
    names anyone, and there is room for a new summary. `copies`: the transcript's and
    the summary's stored copies by address, as the turn read them; None reads them,
    with the transcript's own write in view.

    In order: no live transcript copy writes nothing; a meeting withheld on its map (a
    stored one also when it holds a turn the suppression took out while an entry is
    active, `_lost_turns`) counts `summary_withheld` and asks the store nothing
    (`_withhold`); a summary the turn's gate keeps out, or whose address another writer
    holds or the source's exclusion list names, is not fetched (`sync.fetch_refused`); a
    new summary past the source's document bound waits for room, counted `held`
    (`sync.room_for_new`); a meeting withheld on its people counts as on its map; a
    summary the store does not have counts `summary_gone` and keeps a stored copy (only
    evidence of its deletion retires it); a stored copy at the summary's revision built
    from the transcript's live revision is left; else the summary is written, counted
    `summaries_written`."""
    address = summary_address(transcript_uri)
    if address is None:
        return
    namespace, tag = home(src)
    if copies is None:
        with own_write_reads():  # the transcript's revision is the one just written
            copies = {
                d["source_uri"]: d
                for d in await store.revisions_at(
                    src.org, namespace, tag, [transcript_uri, address]
                )
            }
    transcript = copies.get(transcript_uri)
    if transcript is None:
        return
    kept = copies.get(address)
    revision = int(transcript["revision"])
    stored_map = turn_map is None
    if stored_map:
        found = await discussion_turns.turn_maps_many(
            src.org, [(namespace, transcript_uri, revision)]
        )
        turn_map = found.get((namespace, transcript_uri, revision))
    lists = await _lists(src)
    if lists is None or turn_map is None:
        await _withhold(src, address, kept, "unread", turn)
        return
    why = lists.withheld(turn_map, transcript_uri)
    if not why and stored_map and lists.suppressor.entries:
        why = "erased" if await _lost_turns(src, transcript_uri, turn_map) else ""
    if why:
        await _withhold(src, address, kept, why, turn)
        return
    topic = turn_map.topic
    title = f"Summary: {topic or f'Meeting {meeting_id}'} · {start:%Y-%m-%d %H:%M} UTC"
    item = {"id": f"{uuid}/summary", "name": title, "createdTime": start.isoformat()}
    meta = ItemMeta(
        item_id=item["id"],
        address=address,
        item_type="other_document",
        item_time=start,
        title=title,
        topic=topic,
        meeting_id=meeting_id,
        starts_at=start,
    )
    if await sync.fetch_refused(src, item, address, kept, turn, meta=meta):
        return
    new = kept is None
    if new and not await sync.room_for_new(src, turn):
        return
    if people is not None and lists.may_name():
        joined = replace(turn_map, participants=(*turn_map.participants, *await people()))
        if why := lists.withheld(joined, transcript_uri):
            await _withhold(src, address, kept, why, turn)
            return
    found_summary = await recording.summary(token, uuid)
    if found_summary is None:
        _count(turn, "summary_gone")
        return
    changed = summary_revision(found_summary.modified_at or start)
    built_from = str(revision)
    if kept is not None and (kept["source_revision"], kept["transcript_revision"]) == (
        changed,
        built_from,
    ):
        return
    item["modifiedTime"] = changed
    # The store's number alone, as a transcript's metadata keeps it (`render`).
    numeric = meeting_id.isascii() and meeting_id.isdigit()
    written = await sync.write_document(
        src,
        item,
        address,
        clean(found_summary.markdown),
        ingested_format=SUMMARY_FORMAT,
        extra_metadata={
            **({"source_meeting_id": meeting_id} if numeric else {}),
            "source_transcript_uri": transcript_uri,
            "source_transcript_revision": built_from,
        },
        source_date=changed,
        item_meta=meta,
        derived_from=[DerivedFromIn(source_uri=transcript_uri, revision=revision)],
        source_class="derived",
        author_kind="bot",
    )
    if written:
        _count(turn, "summaries_written")
        if new:
            sync.took_room(turn)


async def sweep(
    src: KnowledgeSource, run: sync.Pass, turn: sync.TurnResult, *, summaries: bool
) -> None:
    """End a turn by retiring the summaries their transcript no longer stands behind,
    while the pass bound holds, each costing one of it: up to ORPHANS_PER_TURN whose
    transcript address holds no live copy (a person's delete, a retirement), the store's
    answer looked up now, then those an erasure's rewrite of their transcript left
    retelling a person it took out (`_retire_erased`). A bound that stops it marks the
    turn cut. Asked with `summaries` on, else only by a turn that read every copy and
    found a summary among them, so a source that never had summaries sends no statement
    for them."""
    if not summaries and not any(
        d.get("ingested_format") == SUMMARY_FORMAT for d in turn.copies or ()
    ):
        return
    if run.cut_by():
        return  # a later turn sweeps
    namespace, tag = home(src)
    orphans = await store.summary_orphans(src.org, namespace, tag, limit=ORPHANS_PER_TURN)
    retired, bound = await sync.retire_within(
        src, orphans, cause="store_retired", decided=Decided("lookup"), run=run
    )
    turn.removed += retired
    if retired:
        log.info(
            "recording source %s: %d summaries retired with their transcript",
            src.source_id,
            retired,
        )
    if not bound:
        bound = await _retire_erased(src, run, turn)
    if bound:
        turn.mark(sync.TurnMark.PASS_BOUND, bound=bound)


async def _retire_erased(src: KnowledgeSource, run: sync.Pass, turn: sync.TurnResult) -> str:
    """While a speaker erasure's entry is active in the namespace, judge up to
    MOVED_PER_TURN summaries built from another revision of their transcript than its
    live one (`store.summaries_moved`, the latest rewrites first) on the live revision's
    map: one whose meeting an entry names there, or whose map holds a turn the erasure
    took out (`_lost_turns`), is retired as the erasure decided and counted
    `summary_withheld`. One the map does not decide, such as that of a person who never
    spoke, waits for a listing that reads its summary. Answers the pass bound that
    stopped it, '' when none did."""
    try:
        suppressor = await discussion_writes.turn_suppressor(src)
    except suppression.SuppressionUnreadable:
        return ""  # nothing is decided on a list that cannot be read
    if not suppressor.entries:
        return ""
    namespace, tag = home(src)
    moved = await store.summaries_moved(src.org, namespace, tag, limit=MOVED_PER_TURN)
    keys = {d["source_uri"]: (namespace, d["transcript_uri"], int(d["revision"])) for d in moved}
    with decision_reads():  # the answer retires
        maps = await discussion_turns.turn_maps_many(src.org, list(keys.values()))
    for address, key in keys.items():
        turn_map = maps.get(key)
        if turn_map is None or not (
            suppressor.named_in(turn_map, "", key[1]) or await _lost_turns(src, key[1], turn_map)
        ):
            continue
        if bound := run.cut_by():
            return bound
        run.left -= 1
        _count(turn, "summary_withheld")
        await sync.retire_kept_out(src, address)
    return ""


__all__ = [
    "COUNTS",
    "MOVED_PER_TURN",
    "ORPHANS_PER_TURN",
    "People",
    "Withheld",
    "covered",
    "sweep",
    "write_summary",
]
