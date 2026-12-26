"""Wire models of `assistant.ask`, one question to the Loom assistant answered whole, and
of `assistant.feedback.submit`, a label on an answer's run."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from server.assistant.domain.citation_fields import CITATION_TAGS_MAX, SNIPPET_CHARS, DateKind
from server.assistant.domain.citations import QUOTE_PARSE_CHARS
from server.assistant.domain.feedback import (
    MAX_NOTE_CHARS,
    RUN_ID_PATTERN,
    AnswerLabel,
    LabelerKind,
)
from server.assistant.domain.fitting import Speaker, default_speaker
from server.assistant.domain.limits import (
    MAX_HISTORY,
    MAX_MESSAGE_CHARS,
    TURN_KEY_MAX,
    TURN_KEY_PATTERN,
)
from server.assistant.domain.outcomes import AnswerOutcome
from server.assistant.domain.steps import LABEL_MAX
from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput, Coverage
from server.knowledge.api.models_docset import DateBasis
from server.knowledge.api.models_knowledge import NamedNamespaces
from server.operations.arguments import PerItemInput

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
    name: str = Field(
        default="",
        max_length=64,
        description=(
            "A display name for who said it, at most 64 characters: an untrusted label the "
            "model sees inside the history fence, never identity or authority; '' for none."
        ),
    )
    speaker: Speaker | None = Field(
        default=None,
        description=(
            "Who said it, an untrusted label: asker (the default for user), person, bot, "
            "or assistant (the default and only value for assistant)."
        ),
    )

    @model_validator(mode="after")
    def _speaker_fits_role(self) -> Self:
        if self.speaker is None:
            self.speaker = default_speaker(self.role)
        elif (self.speaker == "assistant") != (self.role == "assistant"):
            raise ValueError("speaker assistant goes with role assistant only")
        return self


class AssistantHistoryUsed(BaseModel):
    """What the answer did with the caller's earlier messages to fit its history budget.

    The counts cover the earlier user and assistant messages that hold text: a message
    dropped before fitting, one with no text or on the chat route a system or tool
    message, is in no count."""

    read: int = Field(
        default=0, ge=0, description="Earlier messages with text the model read, whole or cut."
    )
    left_out: int = Field(
        default=0, ge=0, description="Earlier messages with text left out to fit the budget."
    )
    cut: int = Field(default=0, ge=0, description="Messages read only up to a cut mark.")


# A reasoning effort; '' takes the deployment's default.
Effort = Literal["", "low", "medium", "high"]


class AskOptions(BaseModel):
    """What one answer may be asked for beyond its question.

    `assistant.ask` takes each option as a top-level field, the chat route in its `loom`
    body object. Every default leaves the answer as it would be without the option. The
    audience is no option: the op takes it as its `audience` field and the chat route as
    `loom.audience`, each read once by the request's reach."""

    answer_chars: int | None = Field(
        default=None,
        ge=1,
        description=(
            "About how many characters (not bytes) the answer should be, a hint the model is "
            "told and never a cut; none by default."
        ),
    )
    # Declared to clients and checked when the answer opens, not here: every string out of
    # shape is refused with one reason (`turn_key_invalid`), which a model error lacks. A
    # value that is not a string is the model's own refusal, as any option's wrong type is.
    turn_key: str | None = Field(
        default=None,
        description=(
            "A client key (1-128 of A-Z, a-z, 0-9, '.', '_', ':', '-') under which a repeat "
            "while this answer runs, or within the turn-key window after it completes, is "
            "refused with its run id; none by default."
        ),
        json_schema_extra={
            "pattern": f"^{TURN_KEY_PATTERN}$",
            "maxLength": TURN_KEY_MAX,
            "minLength": 1,
        },
    )
    history_budget_chars: int | None = Field(
        default=None,
        ge=1000,
        le=1_000_000,
        description=(
            "Most UTF-8 bytes (not characters) of earlier messages the answer keeps; it can "
            "only lower the deployment's history share; none by default."
        ),
    )
    effort: Effort = Field(
        default="",
        description=(
            "How hard the model reasons: low, medium or high, sent where the provider takes "
            "one; '' (the default) takes the deployment's assistant_reasoning_effort."
        ),
    )
    # At most 100 on the wire, the ceiling of `assistant_max_namespaces`, whose value the
    # answer checks when it opens (`namespaces_over_limit`).
    namespaces: NamedNamespaces | None = Field(
        default=None,
        description=(
            "Namespaces to read besides the home namespace (`@me`: your personal "
            "collection); omitted or [] reads the home namespace only."
        ),
    )
    live: bool | None = Field(
        default=None,
        description=(
            "Live data in this answer: false offers no live operation; null or true offers "
            "the named live operations of the namespaces it reads, when they hold any."
        ),
    )
    charts: bool = Field(
        default=True,
        description=(
            "Charts in this answer: false offers no chart tool; true (the default) lets the "
            "answer declare charts over the rows of its own queries."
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
    clarify: bool = Field(
        default=False,
        description=(
            "Let the answer ask the person to choose between up to three readings of an "
            "ambiguous question instead of answering."
        ),
    )


# The options of a request that sets none; shared, so never mutated.
NO_OPTIONS: Final = AskOptions()


class _AskFields(PerItemInput, AudienceInput):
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
            "Loom fits them into a budget of UTF-8 bytes and stores none."
        ),
    )


# Pydantic lists the fields of the last base first: the question and its history, then
# the options, so every option follows the fields a caller must fill.
class AssistantAskInput(AskOptions, _AskFields):
    pass


class DocSetWindow(BaseModel):
    """The dates a document set kept its documents between."""

    since: str = Field(default="", description="The earliest date kept, ISO UTC; '' for none.")
    until: str = Field(default="", description="The latest date kept, ISO UTC; '' for none.")
    date: DateBasis = Field(
        default="modified", description="The date compared: modified or created."
    )


class CitationDocSet(BaseModel):
    """One document set that a sql citation's statement read.

    It holds every filter of the set as the op applied it, each empty or false when not
    sent, and what the statement's answer reported the set held."""

    name: str = Field(description="The set's name: the statement read it as `docs_<name>`.")
    predicate: str = Field(
        default="", description="The literal text its documents hold (`contains`); '' for none."
    )
    contains_whole: bool = Field(
        default=False, description="True when `predicate` matched whole identifiers only."
    )
    query: str = Field(
        default="", description="The words its documents hold (`query`); '' for none."
    )
    match: Literal["any", "all"] = Field(
        default="any", description="With `query`: any word kept a document, or all of them."
    )
    tags: list[str] = Field(
        default_factory=list,
        description="The tags its documents carry: one of them, or each with `tags_every`.",
    )
    tags_every: bool = Field(
        default=False, description="True when its documents carry every tag of `tags`."
    )
    prefix: list[str] = Field(
        default_factory=list,
        description="The address prefixes its documents start with (`uri_prefix`).",
    )
    sources: list[str] = Field(
        default_factory=list, description="The sources its documents came from; empty for all."
    )
    kinds: list[str] = Field(
        default_factory=list,
        description="The kinds of source its documents came from; empty for all.",
    )
    window: DocSetWindow | None = Field(
        default=None, description="The dates its documents fall between; null for no date filter."
    )
    documents: int = Field(default=0, ge=0, description="How many documents it held.")
    truncated: bool = Field(
        default=False, description="True when more documents matched than it held."
    )
    cut: str = Field(
        default="", description="Why it held fewer: cap or deadline; '' when it held every match."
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
            "answered ok with every row, not truncated."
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
        default="",
        description=(
            "For sql: the digest of the statement an insights.query read ran; '' for a "
            "knowledge.query read."
        ),
    )
    doc_sets: list[CitationDocSet] = Field(
        default_factory=list,
        description=(
            "For sql: the document sets an insights.query statement read, in name order; "
            "empty for a knowledge.query read."
        ),
    )
    # Live citations only ('' or null otherwise), from the call the citation verified
    # against: what the rows answered, never the rows.
    operation: str = Field(
        default="",
        description="For live: the operation, as <namespace>/<live source>/<operation>.",
    )
    operation_title: str = Field(
        default="",
        description=(
            "For live: the operation's title, when the answer offered the operation; '' otherwise."
        ),
    )
    parameter_digest: str = Field(
        default="", description="For live: the digest of the operation and its bound parameters."
    )
    fetched_at: datetime | None = Field(
        default=None, description="For live: when the live source read the rows."
    )
    row_count: int | None = Field(
        default=None, ge=0, description="For live: how many rows the call's reply carried."
    )


# How sure an answer's cost is: every part reported by its provider, some of it an estimate
# (a send whose usage never came back is booked at its reservation), or not known at all.
CostStatus = Literal["reported", "estimated", "unknown"]


class AssistantUsage(BaseModel):
    """The tokens of an answer's model turns, summed."""

    input: int = Field(ge=0, description="Input tokens the provider read uncached.")
    output: int = Field(ge=0, description="Output tokens, reasoning included.")
    cache_read: int = Field(ge=0, description="Input tokens read from the provider's cache.")
    cache_write: int = Field(ge=0, description="Input tokens written to the provider's cache.")
    reasoning: int | None = Field(
        default=None,
        ge=0,
        description="Reasoning tokens; null unless every model turn reported a count.",
    )


class AssistantCompletion(BaseModel):
    """How an answer ran: its cost, time, usage, steps, tool calls, ids and outcome.

    Sent once the answer ended and its checks passed."""

    cost_usd: float | None = Field(
        ge=0,
        description=(
            "What the answer cost in USD: its model turns as priced, its tool calls as they "
            "reported, and every estimate; null when not known, never 0 for unknown."
        ),
    )
    cost_status: CostStatus = Field(
        description="reported, estimated (part of the cost is a reservation) or unknown."
    )
    duration_ms: int = Field(ge=0, description="From the answer's start to its end.")
    queue_ms: int = Field(
        ge=0,
        description="From the request's arrival to the answer's start, its admission included.",
    )
    usage: AssistantUsage
    steps: int = Field(ge=0, description="The answer's model turns.")
    tool_calls: int = Field(
        ge=0,
        description=(
            "The tool calls its tool budget counted: host context, each call of a live "
            "request and calls refused as the model can correct; not repeats or calls "
            "refused after the wrap-up."
        ),
    )
    run_id: str = Field(description="The answer's id: its tool calls' run_id on the ledger.")
    model: str = Field(description="The model that answered.")
    request_id: str = Field(description="The request's id, as its response header echoes it.")
    turn_key_checked: bool | None = Field(
        default=None,
        description=(
            "Whether the request's turn key was checked against the answers running and "
            "completed under it: false when the check could not run and the answer ran "
            "anyway; null when the request sent no key."
        ),
    )
    effort_applied: bool = Field(
        default=False,
        description="Whether a model turn was sent with a reasoning effort; false where none was.",
    )
    outcome: AnswerOutcome = Field(
        description=(
            "What a client does with the answer: ok, ok_partial, ok_unsupported, no_answer or "
            "needs_choice, in the vocabulary of an error's detail.outcome."
        )
    )

    @model_validator(mode="after")
    def _unknown_is_null(self) -> Self:
        if (self.cost_usd is None) != (self.cost_status == "unknown"):
            raise ValueError("cost_usd is null exactly when cost_status is unknown")
        return self


# The most calls an answer lists as not checked.
NOT_CHECKED_MAX: Final = 64  # not a setting: the wire bound of an answer's `not_checked`


class AssistantNotChecked(BaseModel):
    """A call an answer asked for after it began wrapping up, which was not sent."""

    op: str = Field(..., max_length=64, description="The op it would have called.")
    label: str = Field(
        ...,
        max_length=LABEL_MAX,
        description=(
            "Its step's one-line label, from catalogue names and fixed words, such as "
            "'Searching Wiki'."
        ),
    )


# not settings: the wire bounds of a chart's declared title, of a column it names and of
# the receipt digest it names
CHART_TITLE_MAX: Final = 120
CHART_COLUMN_MAX: Final = 64
CHART_RECEIPT_MAX: Final = 100
# What a chart's title ends with when its counts are lower bounds.
LOWER_BOUND_NOTE: Final = " (lower bound)"

ChartMark = Literal["bar", "line", "point", "arc"]
# Why a chart an answer declared was left out.
DropReason = Literal[
    "unknown_receipt",
    "missing_column",
    "non_numeric",
    "too_many_points",
    "too_many_series",
    "too_many_charts",
    "rows_cut",
]


class AssistantChart(BaseModel):
    """A chart an answer declared over the rows of one of its own query results."""

    title: str = Field(
        max_length=CHART_TITLE_MAX + len(LOWER_BOUND_NOTE),
        description="The chart's title, ending ' (lower bound)' when `lower_bound` is true.",
    )
    mark: ChartMark = Field(description="How the rows are drawn: bar, line, point or arc.")
    x: Annotated[str, CONTENT] = Field(
        max_length=CHART_COLUMN_MAX,
        description="The result column on the x axis; an arc's slices.",
    )
    y: Annotated[str, CONTENT] = Field(
        max_length=CHART_COLUMN_MAX,
        description="The result column of numbers on the y axis; an arc's angles.",
    )
    color: Annotated[str | None, CONTENT] = Field(
        default=None,
        max_length=CHART_COLUMN_MAX,
        description="The result column that splits the rows into series; null for one series.",
    )
    receipt: str = Field(
        max_length=CHART_RECEIPT_MAX,
        description=(
            "The digest of the query result the chart plots, as the answer read it: an "
            "insights.query sql_digest, a live call's receipt.digest, or a knowledge.query "
            "loom_receipt."
        ),
    )
    points: int = Field(ge=0, description="The rows plotted, nulls included.")
    lower_bound: bool = Field(
        description=(
            "True when a document set or dataset the result read was cut, or its live call "
            "answered partial: its counts are at least those shown."
        )
    )
    spec: Annotated[dict[str, Any], CONTENT] = Field(
        description=(
            "A Vega-Lite v5 spec whose inline values are the result's rows, in order and "
            "unchanged; it names no URL, dataset or transform."
        )
    )


class ChartDropped(BaseModel):
    """A chart an answer declared and left out, with why."""

    title: str = Field(max_length=CHART_TITLE_MAX, description="The title it was declared with.")
    reason: DropReason = Field(
        description=(
            "Why it was left out: unknown_receipt, missing_column, non_numeric, "
            "too_many_points, too_many_series, too_many_charts or rows_cut."
        )
    )


# not settings: the wire bounds of a clarification's question, of a choice's label (the
# button's text) and value (the question the choice asks), and of its choices
CLARIFY_QUESTION_MAX: Final = 300
CHOICE_LABEL_MAX: Final = 60
CHOICE_VALUE_MAX: Final = 300
CHOICES_MAX: Final = 3


class ClarificationChoice(BaseModel):
    """One reading of an ambiguous question, shown as one button."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    label: Annotated[str, CONTENT] = Field(
        min_length=1, max_length=CHOICE_LABEL_MAX, description="The choice's short label."
    )
    value: Annotated[str, CONTENT] = Field(
        min_length=1,
        max_length=CHOICE_VALUE_MAX,
        description="The whole question this choice asks, sent as the next question.",
    )


class Clarification(BaseModel):
    """What an answer asks in place of answering a question with two or more readings."""

    # Its texts are stripped before their checks: a blank one is refused, and two labels or
    # values that differ only in outer spaces are the same.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: Annotated[str, CONTENT] = Field(
        min_length=1, max_length=CLARIFY_QUESTION_MAX, description="The question to the person."
    )
    choices: list[ClarificationChoice] = Field(
        min_length=2, max_length=CHOICES_MAX, description="Two or three readings, in order."
    )
    recommended: int = Field(
        ge=0, le=CHOICES_MAX - 1, description="The index of the recommended choice."
    )

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if self.recommended >= len(self.choices):
            raise ValueError("recommended must be the index of a choice")
        if len({c.label.casefold() for c in self.choices}) < len(self.choices):
            raise ValueError("each choice needs a label of its own")
        if len({c.value for c in self.choices}) < len(self.choices):
            raise ValueError("each choice needs a question of its own")
        return self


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
    searched: list[str] = Field(
        default_factory=list,
        description=(
            "What the answer's searches covered, one entry per distinct set of filters: "
            "the sources named, else 'all sources', then the other filters in parentheses."
        ),
    )
    coverage: Coverage | None = Field(
        default=None,
        description=(
            "The union of the coverage blocks of the answer's searches; null when it made "
            "no search that reports one."
        ),
    )
    wrapped_up: bool = Field(
        default=False,
        description=(
            "True when the answer was asked to finish from the evidence it held before a "
            "hard budget ended it; false by default."
        ),
    )
    not_checked: list[AssistantNotChecked] = Field(
        default_factory=list,
        max_length=NOT_CHECKED_MAX,
        description=(
            "The calls the answer asked for after it began wrapping up, which were not "
            "sent, in call order, at most 64; empty by default."
        ),
    )
    history_used: AssistantHistoryUsed = Field(
        default_factory=AssistantHistoryUsed,
        description=(
            "How many earlier messages with text the model read, whole or cut, how many were "
            "left out to fit the history budget, and how many it read were cut."
        ),
    )
    charts: list[AssistantChart] = Field(
        default_factory=list,
        description="The charts the answer declared over its query results, in order.",
    )
    charts_dropped: list[ChartDropped] = Field(
        default_factory=list,
        description="The charts it declared and left out, each once, with why.",
    )
    clarification: Clarification | None = Field(
        default=None,
        description=(
            "What the answer asks in place of answering, under the clarify option: a "
            "question, its choices and the recommended one; null for an answer."
        ),
    )
    completion: AssistantCompletion | None = Field(
        default=None,
        description="How the answer ran: its cost, time, usage, ids and outcome.",
    )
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
            "Your note on what the answer should have said, at most "
            "answer_feedback_note_chars characters (2,000 by default); empty by default."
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
