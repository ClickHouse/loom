"""The meeting store's summary of a recorded meeting, copied beside its transcript by a
`recording` source with `summaries` on.

A summary lives at its transcript's address with the last path segment `meeting_summary`
in place of `recordings` (`summary_address`), and is written only while its transcript
copy is live: as a machine-authored derived document (`author_kind` `bot`, class
`derived`) whose `derived_from` names the transcript at the revision read after the
transcript's write. It is never mined (`source_sync.UNMINED_FORMATS`), and it retires with
its transcript: a privacy removal of the transcript takes it
(`document_removals.privacy_remove`), and a recording turn ends by retiring the summaries
whose transcript holds no live copy (`sweep_orphans`). A new summary takes room under the
source's document bound as a new transcript does.

A meeting that names a person on the namespace's attribution opt-out list has no summary
written, since a summary is free text the relabel cannot rewrite: the list is the one
the turn's transcript writes apply (`discussion_writes.turn_optout`). A summary written
before the person joined the list stays until its address is excluded. Neither the
summary's text nor the list is logged.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime

from server.clients import recording
from server.core.ch import own_write_reads
from server.erasure.domain.speaker_match import match_turn_map
from server.knowledge.api.models_anchors import DerivedFromIn
from server.knowledge.app import attribution_optout, discussion_writes
from server.knowledge.app import source_sync as sync
from server.knowledge.domain.attribution_optout import OptOut
from server.knowledge.domain.discussion import ItemMeta, Participant, TurnMap
from server.knowledge.domain.removals import Decided
from server.knowledge.domain.sources import KnowledgeSource, home
from server.knowledge.domain.transcripts import OPTED_OUT_LABEL
from server.knowledge.store import discussion_turns
from server.knowledge.store import sources as store

log = logging.getLogger("loom.knowledge.source_sync")

SUMMARY_FORMAT = "meeting_summary"
SUMMARY_SEGMENT, TRANSCRIPT_SEGMENT = "meeting_summary", "recordings"
SUMMARY_CHARS = 200_000  # not a setting: a summary longer than this is cut at a paragraph
ORPHANS_PER_TURN = 500  # not a setting: the orphaned summaries one turn retires
# The sync-state counts of a turn's summaries: written, read as gone (a 404, the stored
# copy kept) and withheld for a person on the opt-out list.
COUNTS = ("summaries_written", "summary_gone", "summary_withheld")


def _swapped(uri: str, last: str, into: str) -> str | None:
    """`uri` with its last path segment `last` replaced by `into`, the part from a `#` on
    kept as it is; None when its last segment is not `last`."""
    base, mark, rest = uri.partition("#")
    head, slash, tail = base.rpartition("/")
    if not slash or tail != last:
        return None
    return f"{head}/{into}{mark}{rest}"


def summary_address(transcript_uri: str) -> str | None:
    """The summary's address of a recording transcript's (`…/recordings`, also as
    `<address>#<suffix>`); None for any other address."""
    return _swapped(transcript_uri, TRANSCRIPT_SEGMENT, SUMMARY_SEGMENT)


def transcript_address(summary_uri: str) -> str | None:
    """The transcript's address of a summary's; None for any other address."""
    return _swapped(summary_uri, SUMMARY_SEGMENT, TRANSCRIPT_SEGMENT)


def covered(optout: OptOut, turn_map: TurnMap, people: Sequence[Participant] = ()) -> bool:
    """Whether a meeting names a person on the opt-out list: a turn or participant of its
    map the relabel rewrites (`attribution_optout.relabel`), a turn an earlier write
    relabelled already, or one of `people`, its participants as the store gives them now
    (a stored map keeps none the relabel took out, a covered one who never spoke
    included). Decided at write time and never stored."""
    if any(t.speaker == OPTED_OUT_LABEL for t in turn_map.turns):
        return True
    if optout.empty():
        return False
    judged = replace(turn_map, participants=(*turn_map.participants, *people))
    matched = match_turn_map(optout.person(), judged, "", selected=None)
    return bool(matched.turn_ids or matched.participants)


def clean(markdown: str) -> str:
    """A summary's text as it is stored: trimmed, and past SUMMARY_CHARS cut at the last
    paragraph break within them (at the bound when there is none)."""
    text = markdown.strip()
    if len(text) <= SUMMARY_CHARS:
        return text
    cut = text.rfind("\n\n", 0, SUMMARY_CHARS)
    return text[: cut if cut > 0 else SUMMARY_CHARS].rstrip()


def summary_revision(at: datetime) -> str:
    """A summary copy's revision: its change time, to the second."""
    return at.astimezone(UTC).replace(microsecond=0).isoformat()


async def _withheld(src: KnowledgeSource, turn_map: TurnMap, people: Sequence[Participant]) -> bool:
    """`covered` against the list the turn's transcript writes apply; True when the list
    cannot be read, so nothing is copied that it may cover."""
    try:
        return covered(await discussion_writes.turn_optout(src), turn_map, people)
    except attribution_optout.OptOutUnreadable:
        return True


def _count(turn: sync.TurnResult, key: str) -> None:
    turn.kind_state[key] = turn.kind_state.get(key, 0) + 1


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
    people: Sequence[Participant] = (),
    known: str | None = None,
) -> None:
    """Copy the summary of the meeting instance `uuid` beside its live transcript copy at
    `transcript_uri`, titled by the map's topic. `turn_map`: the map the transcript was
    just written from, before the opt-out relabel; None reads the stored one, judged
    with `people`, the instance's participants as the store gives them now. `known`: the
    summary's revision as a listing gave it (`summary_revision`), so a stored summary at
    it is left with no request.

    In order: no live transcript copy writes nothing; a stored summary at `known` is
    left; a meeting the opt-out list covers, or whose map cannot be read, counts
    `summary_withheld` and asks the store nothing; a new summary past the source's
    document bound waits for room, counted `held` (`sync.room_for_new`); a summary the
    store does not have counts `summary_gone` and keeps a stored copy (only evidence of
    its deletion retires it); a stored copy at the summary's revision is left; else the
    summary is written, counted `summaries_written`."""
    address = summary_address(transcript_uri)
    if address is None:
        return
    namespace, tag = home(src)
    with own_write_reads():  # the transcript's revision is the one just written
        copies = {
            d["source_uri"]: d
            for d in await store.revisions_at(src.org, namespace, tag, [transcript_uri, address])
        }
    transcript = copies.get(transcript_uri)
    if transcript is None:
        return
    stored = (copies.get(address) or {}).get("source_revision")
    if known is not None and stored == known:
        return
    revision = int(transcript["revision"])
    if turn_map is None:
        found = await discussion_turns.turn_maps_many(
            src.org, [(namespace, transcript_uri, revision)]
        )
        turn_map = found.get((namespace, transcript_uri, revision))
    if turn_map is None or await _withheld(src, turn_map, people):
        _count(turn, "summary_withheld")
        return
    new = stored is None
    if new and not await sync.room_for_new(src, turn):
        return
    found_summary = await recording.summary(token, uuid)
    if found_summary is None:
        _count(turn, "summary_gone")
        return
    changed = summary_revision(found_summary.modified_at or start)
    if stored == changed:
        return
    topic = turn_map.topic
    title = f"Summary: {topic or f'Meeting {meeting_id}'} · {start:%Y-%m-%d %H:%M} UTC"
    item = {
        "id": f"{uuid}/summary",
        "name": title,
        "modifiedTime": changed,
        "createdTime": start.isoformat(),
    }
    written = await sync.write_document(
        src,
        item,
        address,
        clean(found_summary.markdown),
        ingested_format=SUMMARY_FORMAT,
        extra_metadata={
            **({"source_meeting_id": meeting_id} if meeting_id.isdigit() else {}),
            "source_transcript_uri": transcript_uri,
        },
        source_date=changed,
        item_meta=ItemMeta(
            item_id=item["id"],
            address=address,
            item_type="other_document",
            item_time=start,
            title=title,
            topic=topic,
            meeting_id=meeting_id,
            starts_at=start,
        ),
        derived_from=[DerivedFromIn(source_uri=transcript_uri, revision=revision)],
        source_class="derived",
        author_kind="bot",
    )
    if written:
        _count(turn, "summaries_written")
        if new:
            sync.took_room(turn)


async def sweep_orphans(
    src: KnowledgeSource, run: sync.Pass, turn: sync.TurnResult, *, summaries: bool
) -> None:
    """Retire up to ORPHANS_PER_TURN of the source's summaries whose transcript address
    holds no live copy (a person's delete, a retirement): the store's answer, looked up
    at the turn's end. Asked with `summaries` on, else only by a turn that read every
    copy and found a summary among them, so a source that never had summaries sends no
    statement for them."""
    if not summaries and not any(
        d.get("ingested_format") == SUMMARY_FORMAT for d in turn.copies or ()
    ):
        return
    namespace, tag = home(src)
    orphans = await store.summary_orphans(src.org, namespace, tag, limit=ORPHANS_PER_TURN)
    if not orphans:
        return
    done = await sync.retire_page(
        src, orphans, cause="store_retired", decided=Decided("lookup"), pass_id=run.pass_id
    )
    turn.removed += len(done)
    log.info(
        "recording source %s: %d summaries retired with their transcript", src.source_id, len(done)
    )


__all__ = [
    "COUNTS",
    "ORPHANS_PER_TURN",
    "SUMMARY_CHARS",
    "SUMMARY_FORMAT",
    "SUMMARY_SEGMENT",
    "TRANSCRIPT_SEGMENT",
    "clean",
    "covered",
    "summary_address",
    "summary_revision",
    "sweep_orphans",
    "transcript_address",
    "write_summary",
]
