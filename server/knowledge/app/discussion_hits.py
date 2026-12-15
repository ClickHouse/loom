"""The `discussion` object a read serves for a meeting or chat document: the fields of its
turn map and, with include_turns, a page of its turns (docs/architecture/discussion-contract.md).

A document's map is read by the key of the row the read answers, so a page always
describes the text served beside it. Participant emails go to the namespace's admins
only.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Literal

from server.auth import authz
from server.auth.authz import Role
from server.core import cursor_envelope
from server.core.ch import own_write_reads
from server.knowledge.api.models_discussion import (
    DiscussionDocument,
    DiscussionParticipant,
    LowConfidenceSpan,
    Turn,
)
from server.knowledge.domain import discussion, source_fields
from server.knowledge.domain.sources import json_object
from server.knowledge.store import discussion_turns

if TYPE_CHECKING:
    from server.knowledge.store.documents import DocumentRow

INCLUDE_TURNS_PAST_TIME = (
    "include_turns reads the document as it is now; send it without known_as_of or revision"
)
INCLUDE_TURNS_WITH_LINES = (
    "include_turns serves char ranges in the whole document's text; send it without lines"
)
TURNS_CURSOR_ALONE = "turns_cursor needs include_turns: true"
# The budget shapes of a meeting or chat document's read (OP_SHAPE_BUDGETS_P99_MS): its
# turn map's header read after the row's, and a page of turns.
DISCUSSION_SHAPE = "discussion"
TURNS_SHAPE = "turns"
_LAST_TURN = 1_000_000  # not a setting: past any map's turn count; a cursor past the end reads none


def wire_turn(t: discussion.Turn) -> Turn:
    """A turn as the wire serves it, its char range in the document's text."""
    return Turn(
        turn_id=t.turn_id,
        speaker=t.speaker,
        offset_start_ms=t.offset_start_ms,
        offset_end_ms=t.offset_end_ms,
        recording_file=t.recording_file,
        said_at=t.said_at,
        permalink=t.permalink,
        char_start=t.char_start,
        char_end=t.char_end,
    )


def _digest(row: DocumentRow) -> str:
    """What a turns cursor is bound to: the revision of the document it pages."""
    key = {"namespace": row.namespace, "source_uri": row.source_uri, "revision": row.revision}
    return cursor_envelope.filters_digest(key)


def _cursor(row: DocumentRow, index: int) -> str:
    return cursor_envelope.pack({"t": index}, _digest(row))


def turns_start(row: DocumentRow, cursor: str | None) -> int:
    """The index of the first turn `cursor` reads in `row`'s revision, 0 without one.
    CursorFiltersChangedError for a cursor of another revision: a document written since
    may have no map to page, so a caller checks it before any read of the document's."""
    if not cursor:
        return 0
    checks = {"t": cursor_envelope.whole_to(_LAST_TURN)}
    fields = cursor_envelope.unpack(
        cursor, checks, _digest(row), discussion.TURNS_CURSOR_CHARS, position="t"
    )
    return int(fields["t"])


def _source_date(row: DocumentRow) -> datetime | None:
    """The document's source date, the item time of a discussion document."""
    _link, date = source_fields.served(None, json_object(row.metadata).get(source_fields.DATE_KEY))
    return datetime.fromisoformat(date) if date else None


def _spans_in(tm: discussion.TurnMap, page: tuple[discussion.Turn, ...]) -> list[LowConfidenceSpan]:
    """The low-confidence spans that share a char with the page's turns."""
    if not page:
        return []
    lo, hi = page[0].char_start, page[-1].char_end
    return [
        LowConfidenceSpan(char_start=a, char_end=b, asr_confidence=score, offset_ms=offset)
        for a, b, score, offset in tm.low_confidence
        if a < hi and b > lo
    ]


def kind_of(row: DocumentRow) -> discussion.Kind | Literal[""]:
    """`meeting` or `chat` for a discussion document, else ''."""
    return discussion.discussion_kind(json_object(row.metadata))


async def document_discussion(
    org: str, row: DocumentRow, *, include_turns: bool, start: int = 0
) -> DiscussionDocument | None:
    """The meeting or chat fields of `row`'s revision; with `include_turns`, the page of
    its turns from index `start` (`turns_start`). None for a document that is no meeting
    or chat; `section` with no turns for one whose revision has no map. A failed map read
    raises."""
    kind = kind_of(row)
    if not kind:
        return None
    key = (row.namespace, row.source_uri, row.revision)
    # As the row was read: a replica that has the row but not yet its map would read
    # a revision just written as `section`.
    with own_write_reads():
        found = await discussion_turns.turn_maps_many(org, [key], with_turns=include_turns)
    tm = found.get(key)
    if tm is None:
        return DiscussionDocument(
            kind=kind, title=row.title, time_precision="section", item_time=_source_date(row)
        )
    page = tm.turns[start : start + discussion.TURNS_PAGE] if include_turns else ()
    after = start + len(page)
    admin = bool(tm.emails()) and bool(await authz.row_reach(org, row.namespace, Role.ADMIN))
    return DiscussionDocument(
        kind=kind,
        title=row.title,
        topic=tm.topic,
        item_time=tm.item_time,
        recording_link=tm.recording_link or None,
        recording_files=tm.recording_files,
        time_precision=tm.time_precision,
        confidence_available=tm.confidence_available,
        low_confidence_spans=_spans_in(tm, page),
        participants=[
            DiscussionParticipant(name=p.name, email=(p.email or None) if admin else None)
            for p in tm.participants
        ],
        turns=[wire_turn(t) for t in page],
        next_turns_cursor=_cursor(row, after) if include_turns and after < len(tm.turns) else None,
    )


__all__ = [
    "DISCUSSION_SHAPE",
    "INCLUDE_TURNS_PAST_TIME",
    "INCLUDE_TURNS_WITH_LINES",
    "TURNS_CURSOR_ALONE",
    "TURNS_SHAPE",
    "document_discussion",
    "kind_of",
    "turns_start",
    "wire_turn",
]
