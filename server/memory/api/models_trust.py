"""The fields a decision row carries on every read that serves it: where the decision came
from, its outcome quote with the turn it was said in, and the words to check against the
recording. Handlers: server/memory/app/decision_trust.py.

Its own module, imported by every model that serves memory rows: `models_decision`
imports the knowledge models, which import `models_crud`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer

from server.memory.domain.quote_turns import LinkKind

# Where a decision came from (lineage.ORIGINS).
Origin = Literal["meeting", "chat", "document", "recorded"]


class QuoteOut(BaseModel):
    """A mined decision's quote as the document holds it, with the turn it was said in."""

    # The quoted words, as the document holds them (at most 600 characters).
    text: str
    # The turn holding the quote's first character (1-based in the document revision);
    # null when the document has no turn map or the quote was not located.
    turn_id: int | None = None
    # Who said the quoted words, as the transcript or chat labels them; '' when unknown.
    speaker: str = ""
    # Milliseconds from the start of the turn's recording file (recording_file) to the
    # turn's start and end; null for chat.
    offset_start_ms: int | None = None
    offset_end_ms: int | None = None
    # When the turn was said, ISO 8601 UTC; null when unknown.
    said_at: datetime | None = None
    # The chat message's own link; '' for meetings.
    permalink: str = ""
    # Which recording file the turn is in (1-based, ordered by recording start): a meeting
    # recorded, stopped and started again has one file per recording, each playing from
    # 0:00. 0 for chat, a Google Meet export and a quote with no turn.
    recording_file: int = 0
    # How many recording files the meeting's transcript was built from; 0 when not known
    # (no meeting recording, or the document's details could not be read).
    recording_files: int = 0
    # Where the quote starts, for people: "12:34 into the recording", "0:05 into recording
    # 2 of 2", "12:34 into the meeting", or '' with no offset.
    offset_text: str = ""
    # Where the quote can be opened: the recording's share link, the transcript's own link,
    # or the chat message; '' when none is known. A recording link opens the recording at
    # its start.
    link: str = ""
    # What `link` opens: recording, transcript or chat; '' with no link. A meeting whose
    # recording link is not kept links its transcript, where no offset applies.
    link_kind: LinkKind = ""
    # turn | marker | section: how precisely the quote's time is known.
    time_precision: Literal["turn", "marker", "section"] = "section"
    # "10:00–15:00" for a quote with no turn, from its 5-minute section heading, when the
    # meeting has one recording file; else ''.
    section_window: str = ""


class CheckFlagOut(BaseModel):
    """A word of a meeting decision to check against the recording."""

    # number | name | term | term_near: what kind of word to check.
    category: Literal["number", "name", "term", "term_near"]
    # The word as the decision holds it.
    text: str
    # The decision field the word is in.
    field: Literal["outcome", "reasoning", "scenario", "alternatives", "quote"]
    # For a `quote` flag, the index of its quote; null otherwise.
    quote_index: int | None = None
    # [char_start, char_end) of the word in its field.
    char_start: int
    char_end: int
    # Milliseconds from the start of the recording file of the quote the flag's time comes
    # from: its own quote, else the outcome quote.
    offset_ms: int | None = None
    # When the word was said, ISO 8601 UTC; null when unknown.
    said_at: datetime | None = None
    # For a term_near flag, the glossary term it is close to; '' otherwise.
    suggestion: str = ""
    # True once a person confirmed or edited the decision at its current content.
    reviewed: bool = False


class DecisionTrustOut(BaseModel):
    """The fields every decision row carries."""

    # Where the decision came from: meeting (a meeting transcript), chat (a Slack thread or
    # channel-day), document (any other document), recorded (decision.record by an agent or
    # a person).
    origin: Origin = "recorded"
    # Words of a meeting decision to check against the recording: numbers, names, glossary
    # terms; [] outside meetings.
    check_flags: list[CheckFlagOut] = Field(default_factory=list)


# The trust fields a model serving rows of every type leaves out on a row that is no
# decision.
DECISION_TRUST_FIELDS = ("origin", "check_flags")
# The single-row reads' extra fields, left out with them: a row with no origin served.
DECISION_ROW_EXTRAS = ("quote", "source_gone")


class DecisionTrustOptional(BaseModel):
    """The decision row's fields on a model that serves rows of every type: set on a
    decision, left out of the answer for any other row. A model with a serializer of its
    own calls `without_unset_trust` in it."""

    @model_serializer(mode="wrap")
    def _omit_unset_trust(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return without_unset_trust(handler(self), self)

    # A decision's origin, as DecisionRow's: meeting, chat, document or recorded; left out
    # for a row that is no decision.
    origin: Origin | None = None
    # A meeting decision's words to check against the recording; [] for another decision,
    # left out for a row that is no decision.
    check_flags: list[CheckFlagOut] | None = None


def without_unset_trust(data: dict[str, Any], row: BaseModel) -> dict[str, Any]:
    """`data`, a dump of `row`, without the trust fields `row` leaves unset, and without
    `quote` and `source_gone` when it serves no origin."""
    for name in DECISION_TRUST_FIELDS:
        if getattr(row, name, None) is None:
            data.pop(name, None)
    if getattr(row, "origin", None) is None:
        for name in DECISION_ROW_EXTRAS:
            data.pop(name, None)
    return data
