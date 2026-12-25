"""Wire models of `assistant.ask`, one question to the Loom assistant answered whole, and
of `assistant.feedback.submit`, a label on an answer's run."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, Field

from server.assistant.domain.citation_fields import CITATION_TAGS_MAX, SNIPPET_CHARS, DateKind
from server.assistant.domain.citations import QUOTE_PARSE_CHARS
from server.assistant.domain.feedback import (
    MAX_NOTE_CHARS,
    RUN_ID_PATTERN,
    AnswerLabel,
    LabelerKind,
)
from server.assistant.domain.limits import MAX_HISTORY, MAX_MESSAGE_CHARS
from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput

# not a setting: the wire's bound on `namespaces`, the most `assistant_max_namespaces` allows
MAX_NAMESPACES: Final = 100
NamespaceName = Annotated[str, Field(min_length=1, max_length=256)]

# What one request carries: the chat route holds its messages to the same bounds.


class AssistantMessage(BaseModel):
    role: Literal["user", "assistant"] = Field(
        ..., description="Who said it: the caller (`user`) or the assistant."
    )
    content: str = Field(
        ...,
        max_length=MAX_MESSAGE_CHARS,
        description="What was said, as text, at most 20,000 characters.",
    )


class AskOptions(BaseModel):
    """What an answer reads and how its citations are held: `assistant.ask` takes these as
    fields, the chat route in its `loom` body object. The audience is no option: the op
    takes it as its `audience` field and the chat route as `loom.audience`, each read once
    by the request's reach."""

    namespaces: list[NamespaceName] | None = Field(
        default=None,
        max_length=MAX_NAMESPACES,
        description=(
            "Namespaces the answer reads besides the home namespace, in order; `@me` is your "
            "personal collection. Omitted or [] reads the home namespace only. Names you "
            "cannot read are left out and counted in namespaces_unread_count; more than "
            "assistant_max_namespaces, the home namespace included, is refused."
        ),
    )
    live: bool | None = Field(
        default=None,
        description=(
            "Live data in this answer: false offers no live operation; null or true offers "
            "the named live operations of the namespaces it reads, when they hold any."
        ),
    )
    citation_retry: bool = Field(
        default=True,
        description=(
            "Give the answer one turn to fix a citation or name that fails its check; true "
            "by default."
        ),
    )
    require_quotes: bool = Field(
        default=False,
        description=(
            "Refuse the answer when a doc, memory or live citation carries no verified "
            "quote; false by default."
        ),
    )


class AssistantAskInput(AskOptions, AudienceInput):
    org: str
    namespace: str
    question: str = Field(
        ...,
        min_length=1,
        max_length=MAX_MESSAGE_CHARS,
        description=(
            "The question about this namespace, answered as the caller, at most 20,000 characters."
        ),
    )
    history: list[AssistantMessage] = Field(
        default_factory=list,
        max_length=MAX_HISTORY,
        description=(
            "Earlier turns of the conversation, oldest first, at most 50; empty by default. "
            "Loom stores none."
        ),
    )


class AssistantCitation(BaseModel):
    """One citation an answer wrote, as Loom checked it when the answer ended."""

    kind: Literal["memory", "doc", "help", "code", "sql", "live"]
    # The citation as the answer wrote it.
    text: str
    # True when the answer's own tool calls read the memory key or ran the statement, or
    # the document or this build's documentation page holds the section, or a code
    # result returned the cited path and line span, or one live call of the answer
    # answered (`ok` or `partial`) under the cited receipt digest.
    verified: bool = False
    # Why it is not verified ('' when it is).
    reason: str = ""
    # The quote it ends with (`| "<quote>"`), as written; '' for none. A verified
    # citation's quote is in the text of the item it matched.
    quote: str = Field(default="", max_length=QUOTE_PARSE_CHARS)
    # The memory key, document source, documentation page or code path it names, the
    # operation of a verified live citation ('' for sql).
    ref: Annotated[str, CONTENT] = ""
    # For a verified help citation, the section's anchor on its rendered page; '' for the
    # whole page and for every other kind.
    anchor: str = ""
    # The fields below are copied from the item of the read a verified citation matched;
    # each is '', empty or false on an unverified or help citation, and where that read
    # carried none.
    title: str = Field(default="", description="The cited item's title.")
    link: str = Field(default="", description="The item's https link at its source.")
    date: str = Field(
        default="",
        description="The date to show, ISO UTC: the modified date, else the created one.",
    )
    date_kind: DateKind = Field(
        default="", description="Which date `date` is: created, modified, or '' for none."
    )
    modified_at: str = Field(
        default="", description="When the item last changed at its source, ISO UTC."
    )
    created_at: str = Field(
        default="", description="When the item was created at its source, ISO UTC."
    )
    synced_at: str = Field(
        default="", description="When its source last confirmed the copy current, ISO UTC."
    )
    status: str = Field(
        default="", description="The item's lifecycle status, such as current or archived."
    )
    authority: str = Field(
        default="", description="How far readers may rely on the item's source, as graded."
    )
    complete: bool = Field(
        default=False,
        description=(
            "True when the read covered the cited item completely; for live, when the call "
            "answered ok with every row, neither truncated nor cut."
        ),
    )
    origin: Annotated[dict[str, Any] | None, CONTENT] = Field(
        default=None, description="Where the cited passage sits in its item (its locator)."
    )
    namespace: str = Field(default="", description="The namespace the read found the item in.")
    source: str = Field(
        default="",
        description="The name of the source that wrote the item, or the live source a call ran on.",
    )
    source_kind: str = Field(default="", description="The kind of that source, such as wiki.")
    tags: Annotated[list[str], CONTENT] = Field(
        default_factory=list,
        max_length=CITATION_TAGS_MAX,
        description="The item's tags, at most 20.",
    )
    snippet: str = Field(
        default="",
        max_length=SNIPPET_CHARS,
        description=(
            "The passage of the cited item that a provider citation points at, else the "
            "start of its text, at most 200 characters."
        ),
    )
    sql_digest: str = Field(
        default="", description="For sql: the digest of the statement the read ran."
    )
    # Live citations only ('' or null otherwise), from the call the citation verified
    # against: what the rows answered, never the rows.
    operation: str = Field(
        default="",
        description="For live: the operation, as <namespace>/<live source>/<operation>.",
    )
    parameter_digest: str = Field(
        default="", description="For live: the digest of the operation and its bound parameters."
    )
    fetched_at: datetime | None = Field(
        default=None, description="For live: when the live source read the rows."
    )
    row_count: int | None = Field(
        default=None, ge=0, description="For live: how many rows the call answered."
    )


class AssistantAskOutput(AudienceEcho):
    mirrored: bool = Field(
        default=False,
        description=(
            "True when this answer is private to the caller's protected session; false by default."
        ),
    )
    # The assistant's answer, with its citations as the agent wrote them.
    answer: str = ""
    # The answer's id: the run its tool calls are ledgered under (agent_events.run_id).
    run_id: str = ""
    # The model that answered.
    model: str = ""
    # Each citation in `answer`, checked when the answer ended.
    citations: list[AssistantCitation] = Field(default_factory=list)
    # How far the answer rests on what Loom holds: supported, unsupported, unchecked or none
    # (no claim, such as a greeting or an abstention); default unchecked.
    support: str = "unchecked"
    # Op names the answer writes in backticks, and LOOM_* names anywhere in it, that this
    # build neither serves nor documents: names it may have invented.
    unknown_names: list[str] = Field(default_factory=list)
    # The namespaces this answer read, the home namespace first: exactly what its token
    # holds. Null from a build that reads the home namespace alone.
    namespaces_read: list[str] | None = None
    # The requested namespaces left out: unknown, unreadable, outside the audience or not
    # delegable, counted together and never named.
    namespaces_unread_count: int | None = Field(default=None, ge=0)
    # The `live` option this answer applied; null when the request left it unset.
    live: bool | None = None
    # True when this answer's record was stored, so assistant.feedback.submit can label
    # its run.
    feedback_recorded: bool = False
    # Characters a feedback note may hold now (answer_feedback_note_chars); 0 when the
    # answer takes no feedback or the server takes no note.
    feedback_note_chars: int = Field(default=0, ge=0)


class AssistantFeedbackSubmitInput(BaseModel):
    org: str
    run_id: str = Field(
        ...,
        pattern=RUN_ID_PATTERN,
        description="The answer's run id: `run_id` on assistant.ask, `id` on the chat stream.",
    )
    label: AnswerLabel = Field(
        ...,
        description=(
            "correct, partly_correct, wrong, unsure, or retracted to withdraw your label."
        ),
    )
    note: str = Field(
        "",
        max_length=MAX_NOTE_CHARS,
        description=(
            "What the answer should have said, in your words; empty by default. At most "
            "answer_feedback_note_chars characters (2,000 by default). No operation returns "
            "it, and it is erased with its labeler."
        ),
    )


class AssistantFeedbackSubmitOutput(BaseModel):
    # The answer's run id, as sent.
    run_id: str
    # The label stored.
    label: AnswerLabel
    # person or automation, from the credential.
    labeler_kind: LabelerKind
    # When the server stored the label.
    recorded_at: datetime
