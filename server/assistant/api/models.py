"""Wire models of `assistant.ask`, one question to the Loom assistant answered whole, of
`assistant.feedback.submit`, a label on an answer's run, of `assistant.feedback.list`, the
labelled answers of a namespace, and of `assistant.feedback.close`, an admin settling a
label that waits as an answer report."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, Field

from server.assistant.domain.citation_fields import CITATION_TAGS_MAX, SNIPPET_CHARS, DateKind
from server.assistant.domain.feedback import (
    MAX_LIST_LIMIT,
    MAX_NOTE_CHARS,
    RUN_ID_PATTERN,
    AnswerLabel,
    EffectiveKind,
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
    """What an answer reads: `assistant.ask` takes these as fields, the chat route in its
    `loom` body object. The audience is no option: the op takes it as its `audience` field
    and the chat route as `loom.audience`, each read once by the request's reach."""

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

    kind: Literal["memory", "doc", "help", "code", "sql"]
    # The citation as the answer wrote it.
    text: str
    # True when the answer's own tool calls read the memory key or ran the statement, or
    # the document or this build's documentation page holds the section, or a code
    # result returned the cited path and line span.
    verified: bool = False
    # Why it is not verified ('' when it is).
    reason: str = ""
    # The memory key, document source, documentation page or code path it names ('' for
    # sql).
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
        default=False, description="True when the read covered the cited item completely."
    )
    origin: Annotated[dict[str, Any] | None, CONTENT] = Field(
        default=None, description="Where the cited passage sits in its item (its locator)."
    )
    namespace: str = Field(default="", description="The namespace the read found the item in.")
    source: str = Field(default="", description="The name of the source that wrote the item.")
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
            "answer_feedback_note_chars characters (2,000 by default). Shown only to admins "
            "of the answer's namespace who read every namespace the answer read."
        ),
    )


class AssistantFeedbackSubmitOutput(BaseModel):
    run_id: str
    label: AnswerLabel
    # person or automation, from the credential.
    labeler_kind: LabelerKind
    # When the server stored the label.
    recorded_at: datetime
    # Review drafts (open knowledge reports on the items the answer cited) this label holds:
    # filed now or by an earlier submit of it; 0 for any label but a person's wrong.
    drafts_opened: int = 0
    # True when the label waits for the home namespace's admins as an answer report.
    answer_report: bool = False


class AssistantFeedbackListInput(AudienceInput):
    org: str
    namespace: str
    since: datetime | None = Field(
        None,
        description=(
            "Answers finished at or after this time; default 30 days before `until`, or "
            "answer_feedback_retention_days before it when `run_id` or `open_only` is set."
        ),
    )
    until: datetime | None = Field(
        None, description="Answers finished before this time; default now."
    )
    labels: list[Literal["correct", "partly_correct", "wrong", "unsure"]] = Field(
        default_factory=list,
        max_length=4,
        description="Effective labels to keep; empty keeps every labelled answer.",
    )
    labeler_kind: EffectiveKind | None = Field(
        None, description="Keep answers whose effective label is of this kind; default any."
    )
    run_id: str = Field(
        "",
        pattern=f"^(?:{RUN_ID_PATTERN[1:-1]})?$",
        description=(
            "One answer's run; empty for every run. With a run id, `since` defaults to the "
            "retention window, so the run is found however old it is."
        ),
    )
    include_notes: bool = Field(
        False,
        description=(
            "Return notes; a note shows only when you read every namespace the answer read, "
            "otherwise its label comes with note_withheld."
        ),
    )
    open_only: bool = Field(
        False,
        description=(
            "Only answers with a label that waits as an answer report (a person's label other "
            "than correct, with a note, not closed); `since` then defaults to the retention "
            "window."
        ),
    )
    limit: int = Field(50, ge=1, le=MAX_LIST_LIMIT, description="Answers per page, at most 200.")
    cursor: str = Field(
        "", max_length=512, description="next_cursor of the previous page; empty for the first."
    )


class AnswerLabelItem(BaseModel):
    label: str
    # The person's folded name, the token's principal for automation, or `judge:` and the
    # judge's fingerprint.
    labeler: str
    labeler_kind: EffectiveKind
    # When the label was stored.
    recorded_at: datetime
    # The online judge's fingerprint in force when the label was stored; '' for none.
    fingerprint: str = ""
    # The labeler's note; '' when there is none, when notes were not asked for, or when it
    # is withheld.
    note: Annotated[str, CONTENT] = ""
    # True when the label has a note you may not read: you do not read every namespace the
    # answer read.
    note_withheld: bool = False
    # True once an admin closed the label; a newer label from the same labeler reopens it.
    closed: bool = False
    # True when this label waits for the home namespace's admins as an answer report: a
    # person's label other than correct, with a note, not closed.
    waiting: bool = False


class EffectiveLabel(BaseModel):
    label: str
    labeler_kind: EffectiveKind


class AnswerCitedItem(BaseModel):
    kind: Literal["document", "memory"]
    # The namespace that holds the item; always one you read.
    namespace: str
    # The document's address or the memory key.
    key: str
    # The document revision or memory version the answer cited; 0 when unknown.
    version: int


class AnswerFeedbackItem(BaseModel):
    run_id: str
    # When the answer finished.
    answered_at: datetime
    # The label the answer counts: a person's latest outranks automation's, which outranks
    # the online judge's.
    effective: EffectiveLabel
    # The latest label of each labeler, newest first.
    labels: list[AnswerLabelItem]
    # The items the answer cited in namespaces you read, in citation order; empty when its
    # record is gone.
    cited_items: list[AnswerCitedItem] = Field(default_factory=list)
    # The items it cited in namespaces you do not read, counted and never named.
    cited_hidden: int = 0
    # How many namespaces the answer read, its own included; never named.
    namespaces_read_count: int = 0


class AssistantFeedbackListOutput(AudienceEcho):
    items: list[AnswerFeedbackItem] = Field(default_factory=list)
    # Pass as `cursor` for the next page; '' on the last.
    next_cursor: str = ""


class AssistantFeedbackCloseInput(BaseModel):
    org: str
    run_id: str = Field(..., pattern=RUN_ID_PATTERN, description="The answer's run id.")
    labeler: str = Field(
        ...,
        min_length=1,
        max_length=320,
        description="The labeler of the label to close, as the list and the worklist name it.",
    )


class AssistantFeedbackCloseOutput(BaseModel):
    # False when that labeler's label on the run waits as no answer report: it is not a
    # person's wrong, partly_correct or unsure with a note, or it is closed already.
    closed: bool
