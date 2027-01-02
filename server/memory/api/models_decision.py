"""Decisions as first-class records.

`decision.record` writes a typed `decision` record (built-in schema), a
searchable memory row under the same key, and causal edges to what led to it.
`decision.precedents` is semantic search over past decisions, optionally
within a category. `decision.outcome` records what actually happened and credits
the memories the deciding run used. `decision.review` is a person's
confirmation, correction or mark of a decision, or its withdrawal;
`decision.review_queue` lists the decisions that wait for one, from every source the
extractor mines and recorded ones whose owner no person confirmed, and the decisions marked
wrong. Handlers: server/memory/app/decision.py,
server/memory/app/decision_review.py for decision.review and
server/memory/app/review_queue.py for decision.review_queue.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, PrivateAttr, model_validator
from pydantic_core import PydanticCustomError

from server.core.content_tag import CONTENT
from server.core.input_bounds import ClosedModel
from server.core.naming import SENTINEL
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.knowledge.api.models_discussion import LowConfidenceSpan
from server.knowledge.api.models_knowledge import NamedNamespaces
from server.memory.api.models_common import FileRefs, IdentityName, RecordTime, ReviewedVersion
from server.memory.api.models_decision_filters import DecisionFilterFields
from server.memory.api.models_trust import (
    Confirmation,
    DecisionPeopleOut,
    DecisionTrustOut,
    ProposedRevisionOut,
    QuoteOut,
)
from server.memory.api.models_upstream import NotLive, SettledNote
from server.memory.domain.decision_schema import Stage
from server.memory.domain.provenance import DeclaredSourceClass
from server.memory.domain.review_state import MAX_NOTE_CHARS, MAX_REASON_CHARS, CallerReview
from server.memory.domain.use_guidance import UseGuidance
from server.operations.arguments import PerItemInput
from server.operations.base import LEDGER_WITHHELD, MCP_HIDDEN
from server.operations.reply_shape import ReplyChars, ReplyResume


class EvidenceRef(ClosedModel):
    """A stored meeting or chat turn that states who decided, who carries the decision out
    or when it is due, named by its document and its turn or its time in the recording."""

    # The namespace holding the document, one you can read; `@me` for your personal
    # collection; '' is the decision's.
    namespace: str = Field(default="", max_length=200)
    # The document, as knowledge.get names it.
    source_uri: str = Field(min_length=1, max_length=2048)
    # The turn (1-based, as a decision's quote names it); the turns either side are read
    # with it. Send this or `offset_ms`.
    turn: int | None = Field(default=None, ge=1)
    # Milliseconds into the recording; the turns said within 30 seconds of it are read.
    # Send this or `turn`.
    offset_ms: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _one_place(self) -> EvidenceRef:
        if (self.turn is None) == (self.offset_ms is None):
            raise PydanticCustomError(
                "evidence_ref_invalid", "an evidence reference names `turn` or `offset_ms`"
            )
        return self


class DecisionRecordInput(PerItemInput, AudienceInput):
    org: str
    namespace: str
    agent: str
    user_id: IdentityName = Field(default=SENTINEL)
    session_id: IdentityName = Field(default=SENTINEL)
    # The run this decision was made in (run.begin). Joins the decision to the
    # ledger and lets decision.outcome credit the memories the run used.
    run_id: str = Field(default=SENTINEL)
    # category + scenario identify the decision: re-deciding the same scenario
    # supersedes the earlier record (history keeps it).
    category: Annotated[str, LEDGER_WITHHELD] = Field(min_length=1, max_length=120)
    # The situation that needed deciding; `decision.precedents` matches a query against
    # the decision's statement, which opens with the scenario.
    scenario: Annotated[str, LEDGER_WITHHELD] = Field(min_length=1, max_length=2000)
    # Why this outcome was chosen.
    reasoning: Annotated[str, LEDGER_WITHHELD] = Field(min_length=1, max_length=4000)
    # What was decided.
    outcome: Annotated[str, LEDGER_WITHHELD] = Field(min_length=1, max_length=1000)
    # What was considered and not chosen — the field every "why not X"
    # question needs and most decision logs omit. The record keeps each one up to 300
    # characters, a longer one cut at a space (or between two CJK characters) and ending
    # in "…".
    alternatives: Annotated[list[str], LEDGER_WITHHELD] = Field(default_factory=list, max_length=10)
    # The decider's confidence, 0-1; 0 records none (the memory row and edges then
    # carry 1.0).
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    # "decided" (default), or "proposed" for an option put forward and not yet chosen or
    # built (a proposal, a plan, an action item); unrelated to memory.set's `proposed`, a
    # fact on trial. A proposed decision's statement reads "Proposed ..." instead of
    # "Decided ...", and its row is tagged `decision:proposed`; recording it again as
    # "decided", or recording its outcome with decision.outcome, drops both.
    stage: Stage = "decided"
    # Who decided: an agent, or a person's name, email or address; "" records the calling
    # `agent`. The answer's `people` says which values link the person.
    decision_maker: str = Field(default="", max_length=200)
    # Who carries the decision out: a person's name, email or address; "" records none.
    owner: str = Field(default="", max_length=200)
    # The date the owner committed to; null records none.
    due: date | None = None
    # Stored meeting or chat turns that state the decision maker, the owner or the due
    # date, at most 10: the only way a field is stored as `stated`.
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=10)
    # What prompted the decision; never flagged. Each key becomes a `caused` edge
    # (memory.link) with this call as its evidence. Direction: cause → this decision.
    caused_by: list[str] = Field(default_factory=list, max_length=20)
    # What shaped the decision without causing it; never flagged. Each key becomes an
    # `influenced` edge.
    influenced_by: list[str] = Field(default_factory=list, max_length=20)
    # Memory keys of facts that must stay true for this decision to hold: when one
    # changes, the decision is flagged. Each becomes a `depends_on` edge from the
    # decision's key, written again (settling its note) when named again; an edge an
    # earlier call wrote stays until memory.link removes it.
    depends_on: list[str] = Field(default_factory=list, max_length=20)
    # Extra tags on the memory row, beside `decision` and `decision:category:<category>`;
    # a `decision:proposed` tag here is dropped (set it with `stage`).
    tags: list[str] = Field(default_factory=list, max_length=16)
    # Real-world time the decision took effect, between 1970 and 2106; None = now.
    valid_at: RecordTime | None = None
    # The repo files this decision governs (repo-relative path or bare filename);
    # memory.for_file serves it before an edit of them. Unset = detected from the
    # decision's text; a rewrite that detects none keeps the row's; [] clears.
    files: FileRefs | None = None
    # Declare that this decision was derived from other content (`derived`) or came
    # from outside (`external`, `imported`). The server decides every other
    # class from the token and the operation; a body may only downgrade.
    source_class: DeclaredSourceClass | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # The file path, document id or URL this decision was taken from, cited on its hits.
    source_resource_id: str = ""
    # How the person answered, `in_session` for a question your person answered in this
    # session (needs your own run in `run_id`); any other value is not stored as given.
    answered_via: str = Field(default="", max_length=32, json_schema_extra=MCP_HIDDEN)
    # Keys of decisions in this namespace that this one replaces, at most 5: each leaves
    # `superseded` with this decision as its successor, unless `supersedes_skipped` names
    # it; refused with stage `proposed` (422 `supersedes_proposed`).
    supersedes: list[str] = Field(default_factory=list, max_length=5)


class SupersedeSkipped(BaseModel):
    """A `supersedes` key left as it was, with why."""

    key: str
    # `unknown` (no live decision you can read at the key), `same_key` (the key this call
    # records) or `not_permitted` (a decision of another person or session, a pinned,
    # locked or more trusted one, or this decision waits for review).
    reason: Literal["unknown", "same_key", "not_permitted"]
    # The reason in words.
    message: str


class RestingDocumentOut(BaseModel):
    """A document resting on a decision, as you may read it."""

    namespace: str
    source_uri: str
    # Its title, else its source_uri.
    title: str
    # The document's class when it was copied from outside Loom (`imported` or
    # `external`): a synced or mirrored document's title is then fenced as data over MCP;
    # '' otherwise, and for one named by its source_uri.
    source_class: str = ""


class DecisionRecordOutput(AudienceEcho):
    # The decision's key, derived from category + scenario; pass it to
    # `decision.outcome` and `memory.chain`.
    memory_key: str
    # The id of the `decision` record version written.
    record_id: str
    # True when an active decision for the same category + scenario existed
    # and is now superseded by this one.
    superseded_prior: bool = False
    # How many `caused` / `influenced` edges were written; a failed link is skipped.
    edges_written: int = 0
    # The depends_on keys now linked.
    depends_on_linked: list[str] = Field(default_factory=list)
    # depends_on keys no memory has ever been written at, still linked: check them for a
    # typo. Such a key raises nothing until it is written, and its first write raises
    # nothing.
    depends_on_unknown: list[str] = Field(default_factory=list)
    # depends_on keys with memory history and no live row, still linked: rest on the
    # successor_key instead, where there is one.
    upstream_not_live: list[NotLive] = Field(default_factory=list)
    # A depends_on edge written raises a note when its upstream changes.
    watches_upstream: bool = False
    # Each upstream change this call cleared, with every row it cleared it on: a
    # depends_on edge written again clears its note on every row at the decision's key,
    # and new decision text clears every note on the decision's own row. A read in the
    # next few seconds may still show a note listed here.
    notes_settled: list[SettledNote] = Field(default_factory=list)
    # How the answer came, as stored: `in_session` when the call's run is the caller's own,
    # `mcp` over MCP, `agent_http` for a call whose consumer is `loom-cli-agent`; ''
    # otherwise.
    answered_via: str = ""
    # The person the decision is for, set by the server (the run's person for an
    # `in_session` decision); '' for anyone.
    addressed_to: str = ""
    # The `supersedes` keys superseded behind this decision, in the order sent; the same
    # call sent again answers them here again.
    superseded_keys: list[str] = Field(default_factory=list)
    # The `supersedes` keys not superseded, each with why.
    supersedes_skipped: list[SupersedeSkipped] = Field(default_factory=list)
    # Documents you can read that rest on a decision this call changed (one it superseded,
    # or this key when its claims changed). At most 20.
    resting_documents: list[RestingDocumentOut] = Field(default_factory=list)
    # How many you can read of the first 1000 documents resting on those decisions, in
    # (namespace, source_uri) order.
    resting_documents_total: int = 0
    # The people fields as stored, each with the basis the server set and each person's
    # address for you; a field not stored is left out, and `unlinked` names the persons
    # stored as a name alone. An email a Loom account holds verified, or a person address
    # you can read, links the person, stored as sent; any other text is a name alone. A
    # decision maker left out or naming the caller is `self`; a field a person sends from
    # their own session is `reviewed`, one the `evidence` turns you can read state is
    # `stated`, any other `asserted`. A basis sent in the request is never stored and is
    # named in `ignored_args`.
    people: DecisionPeopleOut = Field(default_factory=DecisionPeopleOut)
    # Request fields not applied: `answered_via` when it was not stored as sent, and
    # `decision_maker_basis`, `owner_basis` or `due_basis`, which the server sets.
    ignored_args: list[str] = Field(default_factory=list)
    # Reads that failed and what they left out, as "<plane>: <effect>" notes:
    # `decision_evidence: unread` when the evidence could not be read or checked, so no
    # field was stored as `stated`; `decision_people: person_unread` when a person could
    # not be looked up, so it was stored as a name alone or served with no address.
    degraded: list[str] = Field(default_factory=list)
    # Plain-text hint naming the follow-up operations.
    next: str = ""


class DecisionRow(DecisionTrustOut):
    memory_key: str
    # The namespace the decision is recorded in.
    namespace: str = ""
    # `imported` or `external` for a decision whose row or record was copied from outside
    # Loom, `imported` too for one whose row stores no class Loom knows, whose record
    # stores one Loom does not know or, with no row, stores none, whose text MCP fences
    # as data; '' otherwise, and on a row read for `decision.pr_block`
    # (`decisions_at_keys`), which is not served.
    source_class: str = ""
    # The live row's id, content hash and version: feed memory.get_by_id without another
    # read. '' and 0 when the row was not read.
    memory_id: str = ""
    content_sha256: str = ""
    version: int = 0
    # The outcome quote and its turn; null when the decision has none (recorded, or its
    # edge holds no quote).
    quote: QuoteOut | None = None
    category: str = ""
    scenario: Annotated[str, CONTENT] = ""
    reasoning: Annotated[str, CONTENT] = ""
    outcome: Annotated[str, CONTENT] = ""
    alternatives: Annotated[list[str], CONTENT] = Field(default_factory=list)
    confidence: float | None = None
    run_id: str = ""
    realized_outcome: Annotated[str, CONTENT] = ""
    success: bool | None = None
    # When the decision was made, ISO 8601: its valid_at (for a mined decision, when its
    # source said it), else when it was recorded.
    made_at: str = ""
    # "proposed" when the decision was recorded as put forward, not yet chosen or built, and
    # no outcome is recorded.
    stage: Stage = "decided"
    # Precedent search only: cosine similarity of the decision's statement to the query.
    similarity: float = 0.0
    # How the answer came: `dashboard`, `cli` or `in_session` (a person answered), `mcp`,
    # `agent_http` or `http`; '' when not known.
    answered_via: str = ""
    # The person the decision was for (`human:…`); '' for anyone.
    addressed_to: str = ""
    # The question task this decision answers; '' for none.
    question_id: str = ""
    # The id of the record version this row reads; a later decision on the same key
    # supersedes it, and the version stays readable by this id.
    record_id: str = ""
    # How many of the decision's sources were folded past the lineage cap
    # (LOOM_MEMORY_DECISION_LINEAGE_MAX_SOURCES): kept as sources with their quotes
    # emptied, the first and the latest never among them; left out at 0.
    lineage_folded: int = 0
    # True while one of its versions is stated again from its remaining sources after a
    # privacy removal took another source, and decision.review waits until it ends: when
    # that version is the current one its texts are empty and `quote` is a remaining
    # source's; left out when false.
    rederiving: bool = False
    # `per_item` for a decision mined from a per-item source: only the people the list of
    # the item it governs from admits read it, and `namespace` names the collection it
    # was mined in. Left out for a decision every reader of its namespace reads.
    access: Literal["", "per_item"] = ""

    def _left_out(self) -> list[str]:
        return [
            *super()._left_out(),
            *(() if self.lineage_folded else ("lineage_folded",)),
            *(() if self.rederiving else ("rederiving",)),
            *(() if self.access else ("access",)),
        ]


class DecisionPrecedentsInput(ReplyChars, PerItemInput, AudienceInput, DecisionFilterFields):
    org: str
    namespace: str
    agent: str = "*"
    # The scenario at hand, phrased as the deciding agent sees it.
    query: str = Field(min_length=1, max_length=2000)
    # Only decisions in this category (case-insensitive); "" searches every category.
    category: str = Field(default="", max_length=120)
    # At most this many precedents, 1-25, taken after the decision filters (`owner`,
    # `decision_maker`, `origin`, `since`, `until`).
    top_k: int = Field(default=5, ge=1, le=25)
    # Only decisions whose realized outcome is known (decision.outcome called).
    with_outcome_only: bool = False
    # Other namespaces to search besides `namespace`, each one you can read; up to 10.
    namespaces: Annotated[NamedNamespaces, Field(max_length=10)] = Field(default_factory=list)
    # A page an earlier answer's `cut.next` names: the precedents a reply budget left out
    # of it, each read again by key under the caller's access now, with no search. Empty
    # searches. An unknown or expired page answers no precedents, with `decision.precedents:
    # page_expired` in `degraded`.
    page: str = Field(default="", max_length=120, json_schema_extra=MCP_HIDDEN)


class DecisionPrecedentsOutput(AudienceEcho):
    # Active past decisions of every namespace searched, the most similar decision
    # statement first, `top_k` in all.
    precedents: list[DecisionRow]
    # The embedder the underlying memory search used; '' on a page.
    embedding_model: str = ""
    # The memory search hit each precedent was read from, in the same order: a reply
    # budget's cut parks those of the precedents it leaves out
    # (`search_pages.hit_list_parker`).
    _hits: list[Any] = PrivateAttr(default_factory=list)
    # On a page, the notes the page carried from the answer its hits were ranked in, which
    # a cut of the page parks again in place of the request's own; None for a first answer.
    _page_notes: list[str] | None = PrivateAttr(default=None)


class DecisionOutcomeInput(PerItemInput, AudienceInput):
    org: str
    namespace: str
    # The active decision to update; answers 404 when there is none, or when the record's
    # writer has no live decision row under the key.
    memory_key: str = Field(min_length=1)
    # What actually happened, stored on the decision record.
    realized_outcome: Annotated[str, LEDGER_WITHHELD] = Field(min_length=1, max_length=2000)
    # None keeps the record's verdict; True/False sets it and credits (or marks) the
    # deciding run's memories.
    success: bool | None = None
    agent: str = Field(default="*")


class DecisionOutcomeOutput(AudienceEcho):
    # The decision's key, echoed.
    memory_key: str
    # Always true: a missing decision answers 404 instead.
    updated: bool
    # memories credited through the run ledger (run.complete memories_used).
    memories_credited: int = 0
    # Documents you can read that rest on this decision, when the recorded outcome changed.
    # At most 20.
    resting_documents: list[RestingDocumentOut] = Field(default_factory=list)
    # How many you can read of the first 1000 documents resting on this decision, in
    # (namespace, source_uri) order.
    resting_documents_total: int = 0
    # Plain-text hint naming the documents that rest on this decision, '' when none.
    next: str = ""


class CorrectFields(BaseModel):
    # The decision's new outcome (1-1000 characters); unset keeps it.
    outcome: str | None = Field(default=None, min_length=1, max_length=1000)
    # The new reasoning (1-4000 characters); unset keeps it.
    reasoning: str | None = Field(default=None, min_length=1, max_length=4000)
    # The new rejected alternatives (at most 10, each kept to 300 characters); unset keeps
    # them.
    alternatives: list[str] | None = Field(default=None, max_length=10)
    # Must equal the current category: a correction keeps the decision's key. To change it,
    # record a new decision with decision.record (refused: key_change).
    category: str | None = Field(default=None, max_length=120)
    # Must equal the current scenario, as `category` (refused: key_change).
    scenario: str | None = Field(default=None, max_length=2000)
    # Who carries the decision out, stored as confirmed by you. An email a Loom account
    # holds verified, or a person address you can read, links the person; other text is
    # kept as a name and is not linked. '' clears it, unset keeps it.
    owner: str | None = Field(default=None, max_length=200)
    # The date the owner committed to, stored as confirmed by you; '' clears it, unset
    # keeps it.
    due: date | Literal[""] | None = None
    # Who decided, as `owner`; '' clears it, unset keeps it.
    decision_maker: str | None = Field(default=None, max_length=200)


class DecisionReviewInput(PerItemInput, AudienceInput):
    org: str
    # The namespace the caller works in; the decision's own namespace is found from its id.
    namespace: str
    # The decision row's memory_id (memory.get_by_id, decision.precedents).
    memory_id: str = Field(min_length=1, max_length=64)
    # confirm: you confirm the decision as written (for a decision mined from a meeting, a
    # chat conversation, an email thread or an issue: that its discussion decided it, not
    # that you agree), its owner and decision maker included; correct: edit the outcome,
    # reasoning, alternatives, owner, due date or decision maker and confirm; reject: mark
    # it wrong (it leaves search and is not mined again from this quote); withdraw: undo
    # your own confirmation or mark (a namespace admin also reopens a decision another
    # person marked wrong); accept: make its proposed revision the current version,
    # confirmed as written; decline: leave the decision as it is and drop the revision.
    action: Literal["confirm", "correct", "reject", "withdraw", "accept", "decline"]
    # The content_sha256 you read (64 hex); required for confirm, correct, reject and
    # accept, ignored for withdraw and decline.
    if_match_sha256: str = ""
    # Send version_text from memory.get_by_id to refuse a review of a different memory row.
    if_version: ReviewedVersion | None = None
    # Send review_record_version from the same edit read to check the owner and other
    # record fields. Send the digest unchanged or "absent" for no record.
    if_record_version: str | None = Field(
        default=None, max_length=64, pattern=r"^(absent|[0-9a-f]{64})$"
    )
    # correct only (refused with another action: fields): the fields you changed.
    fields: Annotated[CorrectFields | None, LEDGER_WITHHELD] = None
    # reject only (refused with another action: reason): why it is wrong (at most 500
    # characters), shown to writers of the namespace. It and the note are kept with a
    # review of a decision whose tier the call cannot tell, so the ledger row keeps only
    # their lengths.
    reason: Annotated[str, LEDGER_WITHHELD] = Field(default="", max_length=MAX_REASON_CHARS)
    # A note kept with the review (at most 500 characters), shown to writers of the
    # namespace.
    note: Annotated[str, LEDGER_WITHHELD] = Field(default="", max_length=MAX_NOTE_CHARS)
    # accept and decline only, and required there (refused otherwise:
    # proposed_revision_id): the `proposed_revision_id` of the decision's pending revision.
    proposed_revision_id: str = Field(default="", max_length=64)
    # correct only (refused with another action: dry_run): check whether the correction's
    # text may be stored and what it changes, and answer as the decision stands, storing
    # and recording nothing; the blacklist and the version's other checks run on the save.
    dry_run: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)


class DecisionReviewOutput(AudienceEcho):
    # False when no review record was written: a repeat of the same action by the same
    # caller (a confirm at the same content, the rejecter's or the withdrawer's retry),
    # which still finishes any write an earlier attempt left undone.
    changed: bool
    memory_id: str
    # The decision's namespace (the audit row is filed under it).
    namespace: str
    # `imported` or `external` for a decision copied from outside Loom, `imported` too for
    # one whose row stores no class Loom knows, so the prompt fence reads its people as it
    # reads them on the decision; '' otherwise. Beside `stored_people`, the class of the
    # record that stores them counts as the row's does.
    source_class: str = ""
    # The row's version and content hash after the action.
    version: int
    content_sha256: str
    # The decision's status: active, or rejected after a reject.
    status: str
    # The decision's confirmation after the action.
    confirmation: Confirmation
    # The review record written, or for a repeat the record that stands; '' when none (a
    # decline or a dry run, which write none).
    review_id: str = ""
    # Who that record names: `human:<subject>` for a person, `process:<subject>` for a
    # service account, whose confirm is recorded as a process's check.
    actor: str = ""
    # How many open check flags this confirm or correction marked as checked.
    check_flags_reviewed: int = 0
    # The content_sha256 the action was taken on (the hash you sent; for withdraw and
    # decline, the row's hash when it was read).
    sha256_before: str = ""
    # True when you took part in the item the decision was mined from: one of your
    # verified emails or verified aliases is among its people's recorded emails, or one of
    # your person keys among theirs or its speaker's.
    participant: bool = False
    # True when this withdraw reopened a decision marked wrong.
    reopened: bool = False
    # True when a namespace admin's withdraw undid another person's mark.
    as_admin: bool = False
    # On a per-item decision, what let you review it: `writer` (you write its collection)
    # or `participant` (you took part in the item it governs from); the list of that item
    # admits you either way. '' for a confirm you make as a person who took part in the
    # item a later version quotes, and on any other decision.
    review_rule: Literal["", "writer", "participant"] = ""
    # After confirm, correct and accept: the decision's people fields as its record now
    # stores them, each with its basis, and which of them name no person (`unlinked`); null
    # otherwise and for a dry run. Wherever the prompt fence runs on this answer, a person
    # a source gave (`stated`, `field`, or no basis) is fenced, as on every read of the
    # decision; MCP does not serve this op.
    stored_people: DecisionPeopleOut | None = None
    # Echoes the input's dry_run: nothing was stored, and the other fields describe the
    # decision as it stands, its people fields left out (`stored_people` is null).
    dry_run: bool = False


class ReturnedOut(BaseModel):
    """A version a narrowing stated again from the collection's other sources: its kept
    text moved to a decision only its document's readers see."""

    # The person whose confirmation or correction of the version stood, as the decision's
    # review history names them; '' when it was kept for another reason (a pin, an edit,
    # a recorded outcome).
    confirmed_by: str = ""
    # Whether you are that person.
    by_you: bool = False


# What a reviewer settles on a decision (decision.review_queue's `kind`).
ReviewKind = Literal[
    "proposed_revision",
    "returned",
    "unconfirmed",
    "people_lead",
    "owner_inactive",
    "owner_unadmitted",
]

# The longest `cursor` of decision.review_queue: a page's position sealed
# (`cursors.seal_bound`), padded to 2,048 bytes when the key of the decision it ends at is
# long.
CURSOR_MAX_CHARS = 4096  # not a setting: the length of that sealed text


class DecisionReviewQueueInput(ReplyResume, PerItemInput, AudienceInput):
    org: str
    namespace: str
    # Only decisions mined from that kind of source: meeting, chat, email, issue or
    # document. Unset lists every one and also the recorded decisions whose owner or
    # decision maker no person confirmed (with marked_wrong, every origin).
    origin: Literal["meeting", "chat", "email", "issue", "document"] | None = None
    # Only decisions that wait for this: proposed_revision (a change a later statement made
    # to a confirmed decision), returned (a kept version the collection's other sources
    # stated again when its source stopped being read by the whole collection, at any
    # date, its kept text moved to a decision only its document's readers see), unconfirmed
    # (a mined decision no person confirmed), people_lead (an owner or decision maker no
    # person confirmed), owner_inactive (an open decision whose owner's account was
    # deactivated or removed, at any date: to a writer of the namespace every one, and to
    # anyone else the per-item decisions they review, the list answering 403
    # writer_required below writer only on a namespace with no live mirror read through its
    # items) or owner_unadmitted (a per-item decision whose owner the list of its item no
    # longer admits, at any date, listed to those who review it). Unset lists the first
    # four; a decision that waits only for a new owner is listed only under its own kind.
    kind: ReviewKind | None = None
    # Only decisions mined from this source's documents (its name); '' lists every source.
    source: str = Field(default="", max_length=200)
    # true: only decisions with check flags not yet checked; false: only those with none.
    has_check_flags: bool | None = None
    # true: only decisions a steward asked evidence for; false: only those without.
    needs_evidence: bool | None = None
    # Only decisions mined from an item you took part in (matched by your verified emails
    # and verified aliases, or by your person keys), those whose owner or decision maker is
    # linked to you, and those you confirmed or corrected and did not withdraw.
    participant_mine: bool = False
    # Days back from now by when each decision was said: an unconfirmed decision's item
    # time, a proposed revision's statement, a people lead's version (0 lists every one;
    # default 30). Decisions whose owner left are listed at every date.
    window_days: int = Field(default=30, ge=0, le=3650)
    # Only decisions mined from the document at this address (a meeting's, a
    # conversation's, a thread's or a document's source_uri); '' lists every one.
    source_uri: str = Field(default="", max_length=2048)
    # Only the decision under this memory_key (its one row; send window_days 0 to find it
    # at any date); '' lists every one.
    memory_key: str = Field(default="", max_length=512)
    # true: the decisions marked wrong whose mark stands, newest mark first, from every
    # origin (every mined source and recorded decisions), instead of those waiting for
    # review; only `origin`, `memory_key`, `include_quotes`, `limit` and `cursor` apply,
    # and no date window.
    marked_wrong: bool = False
    # Also answer up to 5 other supporting quotes of each decision.
    include_quotes: bool = False
    # Decisions per page (1-100, default 20).
    limit: int = Field(default=20, ge=1, le=100)
    # The `next_cursor` of the page before; '' reads the first page.
    cursor: str = Field(default="", max_length=CURSOR_MAX_CHARS)


class QueueItem(BaseModel):
    # The title of the item the decision was mined from; '' when its document cannot be
    # read, or for a recorded decision.
    title: str
    # The meeting's topic as its store names it; '' when unknown.
    topic: Annotated[str, CONTENT] = ""
    # When the meeting started or the conversation was held, UTC; null when unknown.
    item_time: datetime | None = None
    # The document's address; '' for a recorded decision.
    source_uri: str
    # The name of the source the document came from; '' when unknown.
    source_name: str = ""
    # The recording's share link, else the document's own link; '' when none is known.
    link: str = ""


class QueueQuote(QuoteOut):
    # Check-flag spans inside `text` ([start, end) character offsets).
    check_spans: list[tuple[int, int]] = Field(default_factory=list)
    # Low-confidence spans inside `text`, with the vendor's score and the offset from the
    # start of the quote's recording file (recording_file; -1 when unknown).
    low_confidence_spans: list[LowConfidenceSpan] = Field(default_factory=list)
    # The turn before and after the quote's turn, "<speaker>: <text>" cut to 300
    # characters; '' when unknown.
    turn_before: Annotated[str, CONTENT] = ""
    turn_after: Annotated[str, CONTENT] = ""


class QueueRow(DecisionTrustOut):
    # The decision row's id, which decision.review takes.
    memory_id: str
    # The decision's namespace, the one the queue lists.
    namespace: str
    # The decision's key; sent as memory_key, it lists this decision alone.
    memory_key: str
    # `imported` or `external` for a decision whose row or record was copied from outside
    # Loom, `imported` too for one whose row stores no class Loom knows or whose record
    # stores one Loom does not know, whose text MCP fences as data; '' otherwise.
    source_class: str = ""
    # '' | low | medium | high. A high decision's content_sha256, outcome, scenario and
    # decision_maker are '', its other people fields are left out, its check_flags and
    # more_quotes are empty, its quote keeps who said it, when and its link with text ''
    # and no turns or spans, and the reviews naming the hash are refused with reason
    # `sensitive`: its read by id (memory.get_by_id, audited) serves them.
    sensitivity: str = ""
    # The hash of the text read, which a review naming the hash sends back; '' for a
    # decision whose sensitivity is high.
    content_sha256: str
    # The decision row's version.
    version: int
    # What was decided; '' for a decision whose sensitivity is high.
    outcome: Annotated[str, CONTENT]
    # The decision record's category; '' when no record stands.
    category: str
    # The situation the decision applies to; '' when no record stands or for a decision
    # whose sensitivity is high.
    scenario: Annotated[str, CONTENT]
    # The item the decision was mined from; empty for a recorded decision.
    item: QueueItem
    # The outcome quote with its turn, check-flag spans and the turns around it; null for
    # a recorded decision.
    quote: QueueQuote | None = None
    # How many other supporting quotes the decision has (0-5), served with or without
    # include_quotes.
    more_quotes_count: int = 0
    # Those quotes, with include_quotes; empty for a decision whose sensitivity is high.
    more_quotes: list[QuoteOut] = Field(default_factory=list)
    # The review actions you may take on the decision (decision.review), in order.
    review_actions: list[str] = Field(default_factory=list)
    # For each action shown refused: why (writer_required, not_participant, sensitive, ...).
    review_refusals: dict[str, str] = Field(default_factory=dict)
    # For each action in review_refusals: the sentence to show beside it, written for you
    # and for where the decision came from. Names your own verified email when the refusal
    # is that you are not on the attendee list; never anyone else's.
    review_refusal_text: dict[str, str] = Field(default_factory=dict)
    # True when you took part in the item the decision was mined from: one of your
    # verified emails or verified aliases is among its people's recorded emails, or one of
    # your person keys among theirs or its speaker's.
    caller_participant: bool = False
    # Your own standing review of this decision: confirm, correct (your edit, which you
    # confirmed) or reject (your mark); '' when none of yours stands.
    caller_review: CallerReview = ""
    # How to use the decision: follow, validate as a lead or recheck its source, with the
    # reasons. Set on every row; absent from an earlier server.
    use_guidance: UseGuidance | None = None
    # What the decision waits for, the first of `kinds`; '' with marked_wrong.
    kind: str = ""
    # Every kind the decision waits for, whatever `kind` listed it, in the order
    # proposed_revision, returned, unconfirmed, people_lead, owner_inactive and
    # owner_unadmitted (those two named only to a person who reviews the decision); [] with
    # marked_wrong.
    kinds: list[str] = Field(default_factory=list)
    # The pending revision a later statement proposed, while `kinds` holds
    # proposed_revision. A decision whose sensitivity is high names the changed fields with
    # `current` and `proposed` '' and quotes with text '', and refuses accept with reason
    # `sensitive`: its read by id serves the words.
    proposed_revision: ProposedRevisionOut | None = None
    # While `kinds` holds returned: who had confirmed the version stated again.
    returned: ReturnedOut | None = None
    # `per_item` for a decision mined from a per-item source: only the people the list of
    # the item it governs from admits are served it, and `namespace` names the collection.
    # Its quotes, check flags and item's title, link and address come from that item alone,
    # and a proposed revision stated in another item names its origin, said times and
    # changed fields alone. Left out for a decision every reader of the namespace reads.
    access: Literal["", "per_item"] = ""

    def _left_out(self) -> list[str]:
        return [*super()._left_out(), *(() if self.access else ("access",))]


class DecisionReviewQueueOutput(AudienceEcho):
    # Newest said first; with marked_wrong, newest mark first.
    rows: list[QueueRow]
    # About how many decisions the filters select: of the namespace's own all pages, an
    # upper bound, and of its per-item decisions those the mirror rows this page read
    # admit, a floor. A page drops the rows it finds confirmed or changed since the count
    # was read, and reads at most 1,000 of the mirror's rows from its position, so the
    # per-item part can change from page to page. A page with no row past the first
    # answers the first page's counts.
    total: int
    # Of `total`, those participant_mine keeps: mined from items you took part in (matched
    # by your verified emails and verified aliases, or by your person keys), owned or
    # decided by you, or confirmed by you; 0 with marked_wrong.
    participant_items: int
    # When a window is set on a view of a kind it bounds (every kind but owner_inactive and
    # owner_unadmitted, which list every date) and the first page holds nothing and names
    # no next_cursor: about how many decisions the same filters select outside the window
    # (window_days 0 lists them); 0 otherwise.
    older_total: int = 0
    # To an admin of the namespace, on a first page naming no kind, memory_key or
    # source_uri: how many of its per-item decisions no person their item's list admits
    # may review, at any date and whatever the other filters. At most 1,000 are read. No
    # view lists them and no content of theirs is served; they wait until a member of the
    # item with writer access, or an admin who can read the item, reviews them. 0 for
    # anyone else.
    no_reviewer_count: int = 0
    # True when `no_reviewer_count` is above 0 and more per-item decisions follow the
    # 1,000 read: the count is then a floor.
    no_reviewer_capped: bool = False
    # Pass as `cursor` for the next page; '' on the last.
    next_cursor: str = ""
    # Reads that failed and what they left out, as "<plane>: <effect>" notes.
    degraded: list[str] = Field(default_factory=list)


class DecisionPurgeOrphanedInput(BaseModel):
    """Delete a collection's orphaned decisions by the hash a dry run counted.

    The orphaned decisions are the per-item decisions no one can read, since no live item
    of their list origin is left. A call without `preview_sha256` is the dry run: it
    answers the count, whether it was capped and the hash of the set, and deletes nothing.
    A call with that hash hands the set to the decision cascade, which deletes each
    decision with every version and copy across its passes; a set changed since the dry
    run is refused `preview_changed`. Every call is refused `cascade_off` before anything
    is read when no decision cascade runs. No answer names a decision, its key or its
    source."""

    org: str
    # The collection whose orphaned decisions are purged: per-item decisions no list admits
    # anyone to, since no live item of their list origin is left.
    namespace: str
    # The hash the dry run answered; '' asks for the dry run, which deletes nothing.
    preview_sha256: str = Field("", pattern=r"^([0-9a-f]{64})?$")


class DecisionPurgeOrphanedOutput(BaseModel):
    # The orphaned decisions of the collection, the first 10,000 by memory id.
    count: int = Field(ge=0)
    # True when more than 10,000 are orphaned: a purge takes the first 10,000.
    capped: bool = False
    # The hash of the counted set: send it back as `preview_sha256` to purge that set.
    preview_sha256: str
    # The decisions handed to the decision cascade, which deletes each with every version
    # and copy across its passes; 0 on a dry run. Below `count` when a decision's lineage
    # changed since it was read: it stays orphaned for the next call.
    queued: int = Field(default=0, ge=0)
