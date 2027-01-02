"""memory.* batch / extraction ops — bulk_set, set_from_messages, bulk_get, import_curated."""

from __future__ import annotations

import operator
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from server.core.content_tag import CONTENT
from server.core.ifc import EvidenceClass
from server.core.naming import SENTINEL
from server.core.numbers import WireFloat
from server.core.read_envelope import Applied, AudienceEcho, AudienceInput, Coverage
from server.identity.domain.ontology_notes import Note
from server.memory.api.models_common import (
    AS_OF_HELP,
    HIGH_TEXT,
    KNOWN_AS_OF_HELP,
    ChecksHeld,
    MemorySetPeer,
    MemoryType,
    ReadersField,
    _Identity,
)
from server.memory.api.models_crud import (
    EntityTypes,
    MemoryGetOutput,
    OntologyNote,
    entity_types_field,
    ontology_notes_field,
)
from server.memory.api.models_labels import (
    DerivedFrom,
    LabelFields,
    LabelReply,
    PerItemApplied,
    PerItemOutcomeField,
    PerItemRow,
)
from server.memory.domain.delete_marks import caller_trace
from server.memory.domain.fact_scope import OnlyFor
from server.memory.domain.fix_record import MAX_NAMES, NAME_CHARS
from server.memory.domain.grounding import CITED
from server.memory.domain.labels import LabelSet
from server.memory.domain.memory_import import ALONE_OVER_LIMIT, LABEL_REFUSALS
from server.memory.domain.memory_stage import MemoryStage
from server.memory.domain.protection import REASON
from server.memory.domain.provenance import DeclaredSourceClass
from server.memory.domain.sensitivity import Sensitivity
from server.memory.domain.set_chunk_session import SetChunks
from server.operations.arguments import PerItemInput
from server.operations.base import LEDGER_WITHHELD, MCP_HIDDEN
from server.operations.reply_shape import ReplyResume

# ============================================================
# memory.bulk_set / memory.bulk_get
# ============================================================


# The most entries one memory.bulk_set takes.
MAX_BULK_ENTRIES = 1000  # not a setting: a wire bound the request schema and SDKs publish


class _AppendBatchEntry(BaseModel):
    memory_key: str
    value: dict[str, Any] | list[Any] | str | int | float | bool
    source_trace: str = ""
    # A caller may downgrade the source to derived, external or imported.
    source_class: str | None = None

    @field_validator("source_trace")
    @classmethod
    def _source_trace(cls, v: str) -> str:
        return caller_trace(v)


class MemoryAppendBatchInput(_Identity, PerItemInput, AudienceInput, PerItemOutcomeField):
    """Append distinct episodic occurrences atomically on the Postgres authority.

    Every key must be fresh. Equal values remain separate occurrences. A refused
    entry refuses the entire batch; this operation never splits the request.
    """

    # The occurrences to append, each a fresh key with its value. The ledger row keeps only
    # their length: a refused batch can name a key that holds a row and restate its value,
    # whose tier the call cannot tell.
    entries: Annotated[list[_AppendBatchEntry], LEDGER_WITHHELD] = Field(
        ..., min_length=1, max_length=MAX_BULK_ENTRIES
    )


class _BulkSetEntry(LabelFields):
    memory_key: str
    seq: int | None = Field(
        default=None,
        ge=-(2**63),
        le=2**63 - 1,
        description=(
            "Position of this memory in its run. Omit it to keep the stored position "
            "on a revision, and to store none on a new row."
        ),
    )
    memory_type: MemoryType = "semantic"
    value: dict[str, Any] | list[Any] | str | int | float | bool
    confidence: WireFloat = 1.0
    # Provenance tag of the entry, as memory.set's, with the same prefixes refused.
    source_trace: str = ""
    # `external` / `imported` only — a downgrade the caller may declare; the
    # server decides the rest.
    source_class: str | None = None
    # How the writer knows the fact, as memory.set's.
    evidence_class: EvidenceClass = ""
    ttl_seconds: int | None = None
    tags: list[str] = Field(default_factory=list, fail_fast=True)
    # Who may read this memory, as memory.set's `readers`. Left out keeps the stored list.
    readers: ReadersField = Field(
        default=None,
        max_length=64,
        fail_fast=True,
        description=(
            "Principal ids allowed to read this memory: left out keeps the stored list, "
            "empty keeps today's reach, and any other list replaces that reach so only "
            "these ids can read it."
        ),
    )
    # Whether anyone decided it, and where it applies, as memory.set's.
    stage: MemoryStage = ""
    only_for: OnlyFor = ""
    # Extracted named things for memory.related + search entity_filter. Normally
    # populated by the entity worker; set_from_messages gets them from extraction.
    entities: list[str] = Field(default_factory=list, fail_fast=True)
    # Typed (subject, relation, object) triples → loom.entity_triples; boost
    # memories whose stored triples match query-extracted triples.
    relations: list[tuple[str, str, str]] = Field(default_factory=list, fail_fast=True)
    # The types of the entities the entry names, as MemorySetInput.entity_types.
    entity_types: EntityTypes | None = entity_types_field()
    # Per-occurrence operands (count/sum/date-diff) for multi-hop derived answers
    # → loom.derived_facts. Each: {predicate, object, category, numeric_value, unit, occurred_at}.
    derived: list[dict[str, Any]] = Field(default_factory=list, fail_fast=True)
    # ISO date the fact is ABOUT (distinct from created_at); read by date-overlap
    # rank fusion in graph mode. None = no anchor.
    temporal_anchor: str | None = None
    # How precisely the source pinned temporal_anchor (0..1);
    # 0 = unscored. Scales the date-match boost; unscored keeps full weight.
    temporal_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    # Real-world time the fact became true (distinct from temporal_anchor = the
    # date it's about). None = unknown; as-of reads fall through to the anchor, then
    # created_at, each only when it is before valid_to.
    valid_at: datetime | None = None
    # Real-world time the fact STOPPED being true; flows into entity_edges/triples
    # valid_to so the as-of graph filter excludes facts that ended before the query
    # date. NULL = still valid (common case).
    valid_to: datetime | None = None
    # Char cap on stringified value — same as MemorySetInput.char_limit. Required
    # on bulk-seeding entries or the cap is silently dropped.
    char_limit: int | None = None
    pinned: bool = False  # explicit-save flag; same as MemorySetInput.pinned
    # Code facets: file paths + code concepts (functions/symbols/libraries/error
    # tokens) from the extraction path, persisted as array filters for
    # "what touches this file" / "what fixed this error".
    files: list[str] = Field(default_factory=list, fail_fast=True)
    concepts: list[str] = Field(default_factory=list, fail_fast=True)
    # Concept phrases the fact is ABOUT (extractor `topics`).
    # Graph-only: they become co-occurrence nodes and `about` triples, not a
    # memory column.
    topics: list[str] = Field(default_factory=list, max_length=3)
    # Answer-topic for genuine assistant-answer facts only: the short noun-phrase
    # topic of the answered question. NOT a memory column — when
    # memory_embed_answer_topic is on it is prepended to the EMBEDDED text only,
    # so a topic-only follow-up retrieves the answer while the value stays intact.
    question_topic: str = ""
    # Grounding grade + verbatim quote from the extraction pass; "" when the writer did
    # not grade (memory.set, imports).
    evidence: str = ""
    grounding: str = ""
    # Sensitivity tier; '' = detect from the value.
    sensitivity: Sensitivity = ""
    derived_from: DerivedFrom = None
    # Not on the wire: the ontology notes of the extracted fact this entry writes
    # (`memory.set_from_messages`), answered once its row states its facts; None when the
    # bulk write reads them itself.
    _notes: tuple[Note, ...] | None = PrivateAttr(default=None)
    # Not on the wire: as MemorySetInput's.
    _branch_unknown: str = PrivateAttr(default="")
    # Not on the wire: the types the entry's row is given, by canonical entity: those of
    # `entity_types` that name an accepted type (`bulk_set._entry_notes`), or those an
    # extraction gave its fact (`memory.set_from_messages`); None for no type row.
    _types: dict[str, str] | None = PrivateAttr(default=None)
    # Not on the wire: the label a labelled bulk write computed for the entry, which the
    # call's audit row records; None for an in-process caller that computes none.
    _label: LabelSet | None = PrivateAttr(default=None)

    @field_validator("source_trace")
    @classmethod
    def _source_trace(cls, v: str) -> str:
        return caller_trace(v)

    @field_validator("grounding")
    @classmethod
    def _no_cited_grade(cls, v: str) -> str:
        """`cited` is graded by the write that checked a proposal's citations: an entry
        sets the column directly and carries no checked reference."""
        if v == CITED:
            raise ValueError(
                "`cited` is set by memory.set from a proposal's `citations`, never by an entry"
            )
        return v


class MemoryBulkSetInput(_Identity, PerItemInput, AudienceInput, PerItemOutcomeField):
    """Insert many memory entries in one batched CH insert.

    All entries share the caller's (org, namespace, agent, user_id,
    session_id) identity tuple. Per-entry overrides go in `_BulkSetEntry`.
    Embeddings for searchable types are computed in the same batch.
    """

    # The entries to write, each with its own key, value and per-entry fields; all
    # share the caller's identity. An entry that sends its stored value again keeps the
    # stored row's level, so the ledger row keeps only the entries' length.
    entries: Annotated[list[_BulkSetEntry], LEDGER_WITHHELD] = Field(
        ..., min_length=1, max_length=MAX_BULK_ENTRIES, fail_fast=True
    )
    # Treat this call's entries as one document and prepend a
    # model-written one-line context to what each entry EMBEDS and to its
    # content_excerpt (value untouched). One model call per entry; gated by
    # LOOM_MEMORY_BULK_CONTEXTUALIZE_ALLOWED. Off by default.
    contextualize: bool = False
    # See MemorySetFromMessagesInput.detect_updates (same semantics).
    detect_updates: bool | None = None
    # Not a wire field: set by the extraction pipeline for a capture sent with `proposed`
    # in a namespace that is the caller's own. Every entry lands waiting for its writer's
    # review, and a text that writer dropped in review before is refused.
    _propose: bool = PrivateAttr(default=False)
    # Not a wire field: with `_propose`, each sibling key the pipeline moved a capture to
    # (it was written over a key that holds a fact) -> the ids of the rows holding that
    # key, which the capture's proposal names as the rows it replaces. Set once per
    # extraction, so every admission pass of the batch reads the same map.
    _replaces: dict[str, list[str]] = PrivateAttr(default_factory=dict)
    # Not a wire field: once the batch goes to its commit, what makes its answer (one item),
    # for a caller that must name what it refused though a step after the commit fails.
    _answer: list[Callable[[], MemoryBulkSetOutput]] = PrivateAttr(default_factory=list)
    # Not a wire field: set by the extraction pipeline, whose tags say in full where a fact
    # applies. An entry that repeats a scoped row's text and names no scope then applies
    # everywhere, where a caller's keeps the row's scope.
    _states_scope: bool = PrivateAttr(default=False)
    # Not a wire field: a model wrote the entries' text from messages, so the person whose
    # own call it is verifies none of it (`bulk_rows._full_version_row`).
    _extracted: bool = PrivateAttr(default=False)


class _Message(BaseModel):
    role: str = "user"
    content: str
    # When this message was said. Optional; when present the
    # evidence row's observed_at is this moment, the extractor sees it as
    # `[role @ YYYY-MM-DD HH:MM]` and anchors state-at-the-time facts (a
    # feeling, an activity, an observation) to it, so "how did I feel around
    # 08:10" resolves to the turn, not the session. Facts that name another
    # date keep that date. Absent → the session-level date.
    timestamp: datetime | None = None
    # Who said it, when the role alone does not say (two humans in one
    # transcript, a meeting, an imported chat). Rendered to the extractor as
    # `[user Priya]`; a fact cited to one speaker's turns gets a
    # `speaker:<name>` tag and the name as an entity.
    name: str = Field(default="", max_length=80)
    # The turn's id in its recorded conversation (`conversation.append` msg_id, the thread
    # being the request's session_id), so the turn's evidence opens it. Default "": none.
    # The coding-agent plugin sends none longer than this (`MSG_ID_MAX`, lib/session-memory.mjs).
    msg_id: str = Field(default="", max_length=200)


class _ChangedFile(BaseModel):
    # Relative to the checkout.
    path: str = Field(min_length=1, max_length=1024)
    # When the file was last written, ISO 8601 with its offset.
    modified_at: str = Field(max_length=64)
    # The definitions its changed lines are in, by name (the plugin reads them from
    # `git diff`), as many and as long as a fix record states. A capture whose
    # extractor leaves no fix record, or is asked for none, states the record from them.
    definitions: list[Annotated[str, Field(max_length=NAME_CHARS)]] = Field(
        default_factory=list, max_length=MAX_NAMES
    )


class MemorySetFromMessagesInput(_Identity, PerItemInput, AudienceInput, PerItemOutcomeField):
    """Run LLM extraction on `messages` and write the extracted facts.

    The right path when the caller can't or shouldn't decide what to save
    inline — raw API consumers, batch importers, attention-saturated callers.
    Pre-decided memories should go through memory.set; running the extractor
    on already-clean data wastes tokens.
    """

    # 400, not 100: an unattended session or a grouped batch of sessions is
    # longer than a chat turn, and topic segmentation exists
    # to split exactly that into topic-sized extraction calls. A passage that reads as high
    # is stored with no vector and read by key, so the ledger row keeps only the length of
    # messages that read as high.
    messages: Annotated[list[_Message], HIGH_TEXT] = Field(..., min_length=1, max_length=400)
    # Applied to every extracted fact, merged with the LLM-extracted tags.
    extra_tags: list[str] = Field(default_factory=list, fail_fast=True)
    # A downgrade every extracted fact is stored with in place of `extracted`: `imported`
    # for a transcript an importer brought in. Refused while the deployment setting
    # memory_extract_declared_source_class is off, and `imported` while the namespace
    # does not record conversations (`logging_disabled`); default none. With it, a
    # message whose msg_id names a turn removed from the session's thread under this
    # agent is not extracted, and a request left with none is neither queued nor
    # extracted.
    source_class: DeclaredSourceClass | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # The text the session's own Loom tool calls carried —
    # the values they wrote, the queries they asked, the results they got
    # (the plugin reads them from the transcript at SessionEnd). A fact that
    # restates one is an echo of what the tool already persisted or served.
    session_values: Annotated[list[str], LEDGER_WITHHELD] = Field(
        default_factory=list, max_length=100, json_schema_extra=MCP_HIDDEN
    )
    # The files of the checkout that differ from their state when the session began,
    # with the time each was last written (the plugin reads them from git at
    # SessionEnd). A session capture's fix record takes the session's changes from
    # them. None = not known: the changes are then read from the session's edit-tool
    # observations.
    changed_files: list[_ChangedFile] | None = Field(
        default=None, max_length=200, json_schema_extra=MCP_HIDDEN
    )
    # True records the turns where the user corrects the agent as that person's
    # user-correction events, for a coding session's capture; default false.
    count_user_corrections: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # The memory keys the session was served, first served first, which the corrections
    # call sees when count_user_corrections is true; default none.
    served_keys: list[Annotated[str, Field(max_length=200)]] = Field(
        default_factory=list, max_length=200, json_schema_extra=MCP_HIDDEN
    )
    # Ceiling on the extraction call; default gives headroom for ~40+ facts.
    max_tokens: int = Field(default=4096, ge=128, le=8192, json_schema_extra=MCP_HIDDEN)
    # Select "quality" for more detail or "compact" for shorter facts, or omit to use
    # memory_extract_profile (default "balanced"), except with record_schema, which
    # rejects any explicit profile.
    extract_profile: Literal["balanced", "quality", "compact"] | None = Field(
        default=None, json_schema_extra=MCP_HIDDEN
    )
    # Optional second-pass extractor judge (adds an LLM call); off by default.
    judge_extraction: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Typed extraction. When set, the extractor produces ONE record matching the
    # schema instead of free-form facts. Each field spec is either a type name
    # ("string"|"number"|"integer"|"boolean") or a list of strings (enum — the
    # LLM must pick one; use for category fields so aggregate doesn't fragment).
    # Validated; retries once with a stricter prompt on failure. Requires
    # `memory_key`; recovered fields land in `value` as a JSON object.
    record_schema: dict[str, str | Annotated[list[str], Field(fail_fast=True)]] | None = Field(
        default=None, fail_fast=True
    )
    memory_key: str | None = None  # required iff record_schema is set
    # ISO YYYY-MM-DD anchor for relative time references ("yesterday", "last week").
    # Empty = keep relative references verbatim.
    observation_date: str = ""
    # Per-call pin of the extractor's exact-prompt response
    # cache. None = the traffic class's policy (bench on), else off. A bench that
    # measures extraction itself sends false, as `memory.ask`'s A/Bs do.
    llm_cache: bool | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # Value-update supersession (memory.app.value_updates): after the write,
    # link each new memory that restates an existing one with a different
    # value token, marking the older side superseded. None = deployment
    # setting memory_extract_value_updates (default off).
    detect_updates: bool | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # Prior turns from the SAME session not being extracted this call — lets the
    # extractor resolve pronouns/follow-ups/cross-turn references without
    # re-extracting earlier facts. Capped at 20 to bound prompt cost.
    last_messages: Annotated[list[_Message], HIGH_TEXT] = Field(default_factory=list, max_length=20)
    # Per-request extraction-prompt suffix for workload-specific tuning.
    extraction_instructions: Annotated[str, LEDGER_WITHHELD] = Field(default="", max_length=4096)
    # The coverage sweep (turn- and sentence-level
    # second reading) per call — None = the namespace, then the density gates. A
    # statement-dense ingest (a fact list, a long update) asks for it; a chat
    # transcript keeps the default, which its asides do not repay.
    coverage_sweep: bool | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # None follows memory_extract_agent_learnings (default off); false skips filing the
    # assistant's rules for this call, and true while the setting is off is named in ignored_args.
    agent_learnings: bool | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # Store each extracted fact as waiting for review: served only once its writer keeps
    # it. Needs session_id; applies only in a namespace that is the caller's own
    # (namespace.get own), elsewhere it is named in ignored_args. A call that per-item
    # reads attribute is refused 403 `review_required`: its facts would be stored apart,
    # where nothing is held for review. Default false.
    proposed: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Before writing, reject the caller's waiting session memories in this namespace last
    # written before this instant and older than memory_capture_proposal_ttl_days
    # (`expired`), then the oldest of those past memory_capture_proposal_cap (`backlog`).
    # Applies only where `proposed` would; without `proposed` (review turned off while
    # some still wait) the batch is served as usual. UTC; a later instant counts as now.
    # Default none (with proposed, only the ceiling of three times the cap applies).
    expire_offered_before: datetime | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # Per-call workflow override. Empty = default pipeline
    # (fetch_existing → llm_extract → hash_dedup → bulk_write). Each step ID names
    # a registered step (loom.fetch_existing_memories / loom.llm_extract /
    # loom.hash_dedup / loom.bulk_write, …); an unknown ID is skipped and reported
    # in pipeline_errors. The server makes no outbound call on a caller's behalf,
    # so an HTTP hook step (`hook.*`) is refused.
    pipeline_steps: list[dict[str, Any]] = Field(
        json_schema_extra=MCP_HIDDEN,
        default_factory=list,
        max_length=16,
    )

    @field_validator("pipeline_steps")
    @classmethod
    def _no_hook_steps(cls, v: list[dict[str, Any]]) -> list[dict[str, Any]]:
        hooks = [str(s.get("step_id")) for s in v if str(s.get("step_id", "")).startswith("hook.")]
        if hooks:
            raise ValueError(f"HTTP hook steps are not supported: {', '.join(hooks)}")
        return v

    @model_validator(mode="after")
    def _capture_review(self) -> MemorySetFromMessagesInput:
        if self.proposed and self.session_id == SENTINEL:
            raise ValueError("proposed holds one session's memories: send session_id")
        reviewed = self.proposed or self.expire_offered_before is not None
        if self.record_schema is not None and self.extract_profile is not None:
            raise ValueError("extract_profile does not apply to record_schema")
        if reviewed and self.record_schema is not None:
            raise ValueError("proposed and expire_offered_before do not apply to record_schema")
        return self

    # Fallback valid_at for facts the extractor gave no start, or one on a later day than
    # their end; not taken by a fact that ended on or before it. None = NULL.
    valid_at: datetime | None = None
    # Capture now, extract later. True persists the request to
    # loom.memory_extraction_queue and returns in tens of milliseconds with
    # `deferred=true` + `queue_id`; the extraction_queue worker replays it
    # through this same path. The memories are identical, only later — until
    # then memory.search / memory.ask report `pending_extraction` for the
    # scope. Use on the agent hot path; keep False when the caller needs the
    # written keys back (record_schema flows, tests, backfills that poll). A call that
    # per-item reads attribute is extracted inline whatever `defer` and the deployment's
    # extraction_defer_agents say: the queue's replay could neither attribute its write
    # nor answer its outcome.
    defer: bool = False


class _RefusedFact(BaseModel):
    # The key of an extracted fact the write refused.
    memory_key: str
    # Why: blacklisted | blacklist_unchecked (too long to check in this request's
    # budget; retry in a smaller one, or shorten it) | memory_protected (only a person
    # changes the memory the key holds) | pinned | locked | rejected
    # (close to a pinned row) | forgotten (its writer deleted the value, or text it
    # contains) | checks_required (a required regression suite covers the key and holds
    # no passing results for the extracted text, which is not kept) | review_required
    # (the namespace requires independent review and the key holds an accepted fact,
    # which a writer who is not a person does not change; or, for a capture held for its
    # writer's review (proposed), the key holds an accepted fact) | rejected_before (its
    # writer dropped this text in review before; it is not proposed again) | the reason its
    # label refused it, as on memory.bulk_set's result (`per_item_label_over_limit`,
    # `person_entry_user`, ...).
    verdict: str


class MemorySetFromMessagesOutput(AudienceEcho, PerItemApplied):
    """One entry per extracted fact that was written. `tokens_in` /
    `tokens_out` are reported back so the caller can attribute LLM cost
    to a save batch."""

    # Key and version of each extracted fact written; empty on a deferred call.
    written: list[_BulkSetResult] = Field(default_factory=list)
    # The extracted facts the write refused (a blacklisted or unchecked value, a pinned or
    # locked key, a pinned row close by, a value its writer deleted, a key a required
    # regression suite covers, a key that holds a fact where the namespace requires
    # independent review or the capture is held for its writer's review, or a text its
    # writer dropped in review before), with the verdict;
    # not in `written` or the counts.
    refused: list[_RefusedFact] = Field(default_factory=list)
    # The keys among `written` stored as a proposal, in order: where the namespace
    # requires independent review, a new fact from a writer who is not a person is
    # served once an admin accepts it; with `proposed` in a namespace that is the
    # caller's own, every fact waits until its writer keeps it.
    proposed: list[str] = Field(default_factory=list)
    # Prompt tokens of the extraction LLM calls.
    tokens_in: int = 0
    # Completion tokens of the extraction LLM calls.
    tokens_out: int = 0
    # The LLM provider that ran the extraction; '' when deferred.
    llm_provider: str = ""
    # The model that ran the extraction; '' when deferred.
    llm_model: str = ""
    # Extraction calls made: 1, or the number of topic segments.
    segments: int = 1
    # Facts written as time-bounded `foresight` rows.
    foresight: int = 0
    # Memories retired because the user asked to forget them,
    # and their keys.
    forgotten: int = 0
    # The keys of the memories those forget requests retired.
    forgotten_keys: list[str] = Field(default_factory=list)
    # The keys of the memories left as they are because a person pinned or verified them
    # and the namespace's `memory_protection` lets only a person change one: those a fact in
    # `refused` would have changed, and those a forget request named.
    skipped_protected: list[str] = Field(default_factory=list)
    # Requests to forget read from the user's own sentences and resolved by
    # content (a window's latest 50); with `forgotten` it says how many found
    # a row to retire.
    forget_requests: int = 0
    # Rows written as another person's (`about:other`), whether the extractor
    # said so or the sentence's subject did.
    about_other: int = 0
    # The user's facts read from the assistant's premises ("since you enjoy
    # X…"), added to the batch (at most 50 a window).
    premise_facts: int = 0
    # Rules the assistant stated about itself that wrote to the learnings queue: a
    # new candidate or this session's support of one (a session restating a rule it
    # already backs counts 0). None is written as a memory.
    learning_candidates: int = 0
    # Stored undecided memories this capture's user turns decided: each a new version of
    # that memory (an adoption, memory.history shows both), not a new row.
    adopted: int = 0
    # Extracted facts not written because they repeat one of the caller's private notes,
    # which the team does not get.
    dropped_private: int = 0
    # Request fields the server did not apply: unknown keys, `agent_learnings=true`
    # while memory_extract_agent_learnings is off or with a `source_class`, and
    # `proposed` and `expire_offered_before` outside the caller's own namespace.
    ignored_args: list[str] = Field(default_factory=list)
    # Which planner cut them: whole | size. With `segments`
    # this makes the segmentation fire rate one GROUP BY on agent_events
    # (out_segmenter / out_segments).
    segmenter: str = "whole"
    # Subset of tokens_in the provider served from its prompt cache (billed
    # at a discount). With segments > 1 this is how much of the repeated
    # static prompt was actually shared.
    cached_tokens_in: int = 0
    # Notes on terms the stored facts used that the namespace's vocabulary does not hold
    # as written, each once. A note never means the write failed; nothing needs retrying.
    # Content, as `ontology_warnings`: extraction over the messages chose the terms.
    ontology_notes: Annotated[list[OntologyNote], CONTENT] = ontology_notes_field()
    # The text of each of `ontology_notes` but an alias's: a verb or entity type the
    # namespace's vocabulary does not accept as written. Never blocks the write; empty in
    # a namespace with no accepted verb or type.
    ontology_warnings: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # Evidence-first provenance: set when raw source evidence was persisted before
    # extraction and linked to the written memories.
    evidence_ids: list[str] = Field(default_factory=list)
    # Links written from the new memories to the stored source evidence rows.
    belief_source_links: int = 0
    # Fail-open pipeline steps that logged-and-skipped (operator hook
    # unreachable, fetch_existing failed, unknown step id, ...). Empty on a
    # clean run. Extraction failure itself is fail-closed (502), never here.
    pipeline_errors: list[str] = Field(default_factory=list)
    # Older memories this ingest marked superseded by a value update
    # (memory.app.value_updates; 0 when detection is off).
    value_updates_linked: int = 0
    # Schema mode only: record_schema fields the extractor could not validate
    # after its retries and wrote as null (never a fabricated value). Empty
    # when every field validated or on the messages path.
    stubbed_fields: list[str] = Field(default_factory=list)
    # What the response left out and why: the request's fallbacks, and in schema
    # mode the projections it skipped.
    degraded: list[str] = Field(default_factory=list)
    # defer=true: nothing extracted yet; `written` is empty and `queue_id` is
    # the handle memory.extraction_status_mine (and memory.extraction_status) report on.
    # False for a call that per-item reads attribute, which is extracted inline.
    deferred: bool = False
    # The queued batch's id for `memory.extraction_status_mine` and
    # `memory.extraction_status`; '' when inline.
    queue_id: str = ""
    # "" (inline) | "flag" (the caller passed defer=true) | "allowlist" (the
    # deployment's extraction_defer_agents chose for the caller)
    deferred_by: str = ""
    # Wall time per stage of the ingest: handler stages (evidence_write,
    # pipeline, projections, total), pipeline steps (`step.<id>`) and
    # bulk-write phases (`bulk.<phase>`).
    stage_ms: dict[str, float] = Field(default_factory=dict)
    # Where the observation date the facts were anchored to came from:
    # "caller" | "request_time" | "" (none — undated rows).
    observation_date_source: str = ""
    # True when the extraction ran under an operator's extraction policy; false
    # on a deferred request.
    under_operator_policy: bool = False
    # The sha256 keys of the rendered extractor prompts (one
    # per segment; the exact-prompt cache's own key, no text) and the cache's
    # hit / miss counts over this extraction's calls (0 / 0 = cache off).
    extract_prompt_keys: list[str] = Field(default_factory=list)
    # Extraction calls answered from the exact-prompt response cache.
    llm_cache_hits: int = 0
    # Extraction calls the cache could not answer.
    llm_cache_misses: int = 0


# The verdict of an entry the blacklist refused (memory.set answers 422 BLACKLISTED).
BLACKLISTED = "blacklisted"
# The verdict of an entry the blacklist could not check: the request's values are too long
# for the regexes that apply (memory.set answers 422 BLACKLISTED with an empty
# pattern_id); the same entry in a smaller request is checked, unless the value alone
# is past the budget (its message then says to shorten it).
UNCHECKED = "blacklist_unchecked"
# The verdict of an entry skipped on a pinned key (memory.set answers 409 PINNED_CONFLICT).
PINNED = "pinned"
# The verdict of an entry an agent sends that would change a memory a person pinned or
# verified, or pin beside one, where only people change those (memory.set answers 423
# LOCKED, reason `memory_protected`).
PROTECTED = REASON
# The verdict of an entry skipped on a read_only key (memory.set answers 423 LOCKED).
LOCKED = "locked"
# The verdict of an entry close to a pinned peer (memory.set answers 409 PINNED_CONFLICT, or
# flags a row it answered `pending` conflicted with the peer).
REJECTED = "rejected"
# The verdict of an extracted fact whose value, or text in it, its writer deleted: the
# extraction skips it before the write (memory.set and memory.bulk_set answer 422
# VALIDATION_FAILED with reason `forgotten`).
FORGOTTEN = "forgotten"
# The verdict of an entry whose text a required regression suite holds (memory.set
# answers 409 CHECKS_REQUIRED): its key is covered and the suite holds no satisfied
# checks for that text.
CHECKS_REQUIRED = "checks_required"
# The verdict of an entry over a key that holds an accepted fact, in a namespace that
# requires independent review, from a writer who is not a person (memory.set answers
# 409 KEY_HOLDS_FACT), or, for a capture held for its writer's review (proposed), from
# any writer: the fact is left as it is.
REVIEW_REQUIRED = "review_required"
# The verdict of an extracted fact held for its writer's review (`proposed`) whose text
# that writer dropped in review before: it is not proposed again.
REJECTED_BEFORE = "rejected_before"
# The verdict of an entry written alone for its label whose write refused it with a code
# the batch answers for the whole call (a quota, a char limit, an invalid field), or failed
# with a 5xx a repeat under the call's idempotency key would not write
# (`bulk_labels._write_keys`): `next` names the code and why, or for a 5xx the code and
# what to do. Also of an entry of such a call whose commit's answer was lost, which may be
# stored: `next` says so.
WRITE_REFUSED = "write_refused"
# The verdicts of an entry refused outright (version 0): the message produced no row,
# so nothing it carries attaches to the stored one. A restatement of the stored value
# is not among them.
REFUSED = frozenset(
    {
        BLACKLISTED,
        UNCHECKED,
        PINNED,
        PROTECTED,
        LOCKED,
        REJECTED,
        CHECKS_REQUIRED,
        REVIEW_REQUIRED,
        REJECTED_BEFORE,
        WRITE_REFUSED,
    }
)


class _BulkSetResult(LabelReply, PerItemRow):
    memory_key: str
    version: int
    # The id of the row this entry wrote; empty when nothing was inserted.
    memory_id: str = ""
    # The per-row verdict memory.set returns, so a caller of
    # bulk_set can act on one entry without decoding the aggregate lists, plus
    # `blacklisted`, `blacklist_unchecked` (too long for this request's blacklist regexes:
    # send it in a smaller one, or shorten it if it is too long alone; every later entry
    # of its key is answered so too, to be sent again after it), `memory_protected` (only a
    # person changes the memory the key holds, version 0), `pinned` or
    # `locked` (refused, version 0; a restatement of a pinned or locked key's value is not,
    # unless it says `stage: "undecided"` of a pinned one: a pin decides),
    # or `checks_required` (a required regression suite holds the text, version 0;
    # `skipped_checks_required` names the suite and the hash to record results under),
    # or `review_required` (the namespace requires independent review and the key holds
    # an accepted fact, or, for a capture held for its writer's review (proposed), the
    # key holds an accepted fact, version 0), or `rejected_before` (a fact held for its
    # writer's review whose text that writer dropped in review before, version 0), or
    # the reason a write of the entry alone would be refused for its label
    # (`derivation_required`, `derivation_unknown`, `derived_from_mirror`,
    # `per_item_label_over_limit`, `label_too_wide`, `label_shadow`, `label_person`,
    # `label_alias`, `declares_derivation_required`, `person_entry_user`; version 0, `next`
    # says why), or `labelled_entries_over_limit` (an entry to be written alone for its
    # label past the first 200 of the call, and every later entry of its key; version 0,
    # written when sent again in another call), or `write_refused` (an entry written alone
    # for its label whose write refused it with another code; `next` names the code and why.
    # Or, in a call with an idempotency key that committed a row, or may have: an entry a 5xx
    # left unwritten, to send again under another idempotency key; one, of the batch too,
    # whose commit's answer was lost, which may be stored: read its `memory_key`, and only if
    # it is not there send it again so; or a later entry of that key, which is not written:
    # read the key, then send it again so. `next` says what to do, with the 5xx's code but
    # for that later entry. Version 0). Empty when the entry was not checked
    # (non-searchable, past the cap).
    conflict_verdict: str = ""
    peers: list[MemorySetPeer] = Field(default_factory=list)
    # The op to reach for, as memory.set's `next`. For an entry a later one of this call
    # replaced (stored `superseded`): that entry's key, and the memory.restore call that
    # brings this one back.
    next: str = ""
    # With `pinned`, `memory_protected` or `rejected`: the row that refused the entry, as
    # memory.set's refusal names it ('' when it is outside the read scope).
    pinned_blocker_id: str = ""
    # What the writer should know about the entry: `branch_unknown: ...` for one with
    # `only_for: "branch"` kept for its session, `not_searchable` for non-searchable
    # memory types, and value-shape advisories (base64, double-encoded JSON, oversized),
    # as memory.set says them. Left out when empty.
    advisories: list[str] = Field(default_factory=list, exclude_if=operator.not_)
    # Notes on terms this entry used that the namespace's vocabulary does not hold as
    # written. A note never means the write failed; nothing needs retrying. Empty, and
    # left out of the answer, for an entry whose row states no fact: refused, locked,
    # pinned, unchanged (but for one that sent `entity_types`, which types the row it
    # restates and answers the notes on its types), merged, 'high', or a dry run.
    # Content: in `memory.set_from_messages` extraction chose the terms.
    ontology_notes: Annotated[list[OntologyNote], CONTENT] = ontology_notes_field()
    # Not on the wire: the entry's row states its facts (`bulk_set._mark_stated_facts`);
    # its `ontology_notes` are answered only then.
    _states_facts: bool = PrivateAttr(default=False)
    # Not on the wire: what the chunk step did, or on a dry run would do, with the value
    # of the row the entry stores (`set_chunks.planned`, `SetChunks.stored`), for an entry
    # written alone or of a call that asks for long values' chunks (`handle_memory_bulk_set`).
    _set_chunks: SetChunks = PrivateAttr(default=SetChunks())
    # Not on the wire: the `(label_set_id, reach_removed)` of the row an entry written alone
    # stored, by which a failed evidence link's repair tells whether a later version of
    # the row still stands for it (`projection_failures._retry_apart_links`); None when no
    # row was stored or the entry was not written alone.
    _stored_label: tuple[int, tuple[str, ...]] | None = PrivateAttr(default=None)
    # Not on the wire: with `write_refused`, why in one word (`labels.refusal_word`), which
    # the refusal of a write not yet published names.
    _refusal_word: str = PrivateAttr(default="")


# The verdicts of an entry refused for its label (version 0): the reason a write of it
# alone would be refused, or the call's bound on entries written alone.
LABEL_VERDICTS = frozenset({*LABEL_REFUSALS, ALONE_OVER_LIMIT})


def is_refused(result: _BulkSetResult) -> bool:
    """Whether a refusal wrote no row for `result`'s entry: one of `REFUSED`, or one its
    label refused."""
    return result.conflict_verdict in REFUSED or result.conflict_verdict in LABEL_VERDICTS


def refused_facts(results: list[_BulkSetResult]) -> list[_RefusedFact]:
    """The key and verdict of each bulk_set result a refusal wrote no row for."""
    return [
        _RefusedFact(memory_key=r.memory_key, verdict=r.conflict_verdict)
        for r in results
        if is_refused(r)
    ]


class MemoryBulkSetOutput(AudienceEcho, PerItemApplied):
    # One result per entry, in order: key, version (0 when not inserted) and verdict. A
    # replay of a commit whose answer was lost (`idempotent_replay: committed`) names only
    # the rows the batch committed, in their commit order.
    written: list[_BulkSetResult]
    # Keys a pinned row holds in the entry's scope, this writer's own or another agent's or
    # session's: skipped (result version=0) rather than overwritten or contradicted, where
    # memory.set would answer 409 PINNED_CONFLICT. An entry that pins too is written. An
    # entry that repeats the pinned value with `stage: "undecided"` is skipped too: a pin
    # decides.
    skipped_pinned: list[str] = Field(default_factory=list)
    # Where only people change protected memories, for a batch that is not a person's own
    # call: the keys of the entries that would change one (another text, an earlier end,
    # another scope), or pin beside one. Skipped (result version=0), where memory.set would
    # answer 423 LOCKED, reason `memory_protected`.
    skipped_protected: list[str] = Field(default_factory=list)
    # Keys whose live row is locked read_only: skipped (result version=0), where memory.set
    # would answer 423 LOCKED. Unlocking is the owner's act (memory.unlock).
    skipped_locked: list[str] = Field(default_factory=list)
    # Keys whose entry the blacklist refused or could not check in the request's budget:
    # not written (result version=0), where memory.set would answer 422 BLACKLISTED. The
    # result's conflict_verdict tells them apart: blacklist_unchecked may be retried smaller.
    skipped_blacklisted: list[str] = Field(default_factory=list)
    # Entries whose text a required regression suite holds: not written (result
    # version=0), where memory.set would answer 409 CHECKS_REQUIRED. Each names its suite
    # and `content_sha256`; once an administrator of the namespace records passing
    # results for that hash with knowledge.suites.submit_results, the same entry is
    # written. One per entry, so a key sent twice with two held texts is listed twice.
    skipped_checks_required: list[ChecksHeld] = Field(default_factory=list)
    # When the namespace requires proposals from this caller, the keys that hold
    # an accepted fact. Their entries are skipped (result version=0) where memory.set
    # would answer 409 KEY_HOLDS_FACT.
    skipped_review_required: list[str] = Field(default_factory=list)
    # The keys of the entries stored as a proposal (`status=proposed`), in entry order:
    # under the same rule every other entry of such a batch, served once an admin
    # accepts it. A proposal retires, supersedes and flags no other row.
    proposed: list[str] = Field(default_factory=list)
    # Conflict verdicts, the same four memory.set produces:
    # canonical restatement of an existing row → not inserted, existing row
    # reinforced; close to a pinned peer → not inserted; same fact in other
    # words → inserted as status=duplicate; close-but-different → inserted and
    # cross-linked as status=conflicted.
    merged: list[str] = Field(default_factory=list)
    # Older rows marked superseded by a value update in this batch.
    value_updates_linked: int = 0
    # Keys not inserted because they are too close to a pinned row.
    rejected_pinned: list[str] = Field(default_factory=list)
    # Keys inserted as `status=duplicate`: the same fact as a live row in other words.
    duplicates: list[str] = Field(default_factory=list)
    # Keys inserted and cross-linked with the rows they contradict: stored as
    # `status=conflicted`, or, under the namespace's review rule, as a proposal that
    # records those rows.
    conflicted: list[str] = Field(default_factory=list)
    # Entries past bulk_conflict_check_max_entries, written without a check.
    unchecked: int = 0
    # Entries declared procedural whose value is not a procedure body, stored
    # as semantic tagged retyped_from:procedural.
    retyped: list[str] = Field(default_factory=list)
    # Entries not written because a live row in the same identity already
    # carries the same content: entry key -> the keeper's key.
    # The keeper was reinforced instead.
    identity_duplicates: dict[str, str] = Field(default_factory=dict)
    # memory.bulk_set: how many entries sent `labels` and had their label computed from
    # them; 0 on memory.append_batch, whose entries take none. A server that does not take
    # per-entry labels answers none.
    labels_applied: int = 0
    # Pairs of the entries' entity_types that resolved to an accepted type on a row that
    # states its facts: the pairs the write stores as type rows, counted before it stores
    # them, so a failed store (`entity_types_dropped` in the degradations) leaves the
    # count. A pair of such a row that did not resolve has a note on its entry. 0 on a dry
    # run, which resolves, stores and notes none. Left out when no entry sent entity_types.
    types_resolved: int | None = Field(default=None, exclude_if=lambda n: n is None)
    # Entries in `written` that carry at least one advisory (non-searchable type,
    # value-shape warning, or unknown branch). Left out when zero.
    advisories_count: int = Field(default=0, exclude_if=operator.not_)
    # Wall time per phase of the write (existing_lookup, prepare, embed,
    # verdicts, insert, value_updates, projections, total) —
    # Diagnostic; readers tolerate unknown keys.
    stage_ms: dict[str, float] = Field(default_factory=dict)


MemorySetFromMessagesOutput.model_rebuild()


class MemoryBulkGetInput(_Identity, ReplyResume, PerItemInput, AudienceInput):
    """Fetch many memory entries by key in one CH round-trip."""

    # Keys to read under this identity; a `chunk:memory.set:<key>:<n>` id from a
    # search reads its parent fact when no row is stored under that key, and the
    # parent answers under the id it was asked by.
    memory_keys: list[str] = Field(..., min_length=1, max_length=1000)
    # Whitelist of output field names applied to every entry in `results`, each of which
    # also keeps what a memory.get answer keeps under `fields`. Empty = every field. See
    # MemoryGetInput.fields, except that a decision's people fields (`owner`,
    # `decision_maker` and the rest) are a 422: only a read of one row serves them.
    fields: list[str] = Field(default_factory=list, max_length=64)
    # Record time and world time, as on memory.get: every key is answered from its
    # version history, each entry with its verdict, under one coverage block.
    known_as_of: datetime | None = Field(default=None, description=KNOWN_AS_OF_HELP)
    as_of: datetime | None = Field(default=None, description=AS_OF_HELP)
    # With a time field: withhold a version whose world start its writer did not state.
    stated_dates_only: bool = False


class MemoryBulkGetOutput(AudienceEcho):
    @model_serializer(mode="wrap")
    def _omit_unset_coverage(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self.coverage is None:
            data.pop("coverage", None)
        return data

    # Named `results` (not `found`) to avoid colliding with the per-row
    # `found: bool` inside MemoryGetOutput. Every value is a hit; `missing` is misses.
    # With a time field it holds an entry for every key asked, each with its `verdict`.
    results: dict[str, MemoryGetOutput] = Field(default_factory=dict)
    # Asked keys with no live row under this identity. A row past `expires_at` is served
    # until the expiry sweep, as memory.list serves it, except a high one, which lands here.
    # With a time field: the keys whose entry has `found: false`.
    missing: list[str] = Field(default_factory=list)
    # What the answers for another time cover; only with a time field.
    coverage: Coverage | None = None
    # The `include_per_item` entry of a read whose label scopes left out rows carrying
    # per-item entries: a key whose row they left out is in `missing`, and `left_out`
    # counts the documents of those rows the caller's per-item check admits. Left out when
    # the read counted nothing.
    applied: list[Applied] = Field(default_factory=list, exclude_if=operator.not_)


# memory.import_curated — turn a curated doc (e.g. AGENTS.md / CLAUDE.md) into
# memories. Splits on markdown headings; each section → one memory_key=value,
# written via handle_memory_set so check_on_commit fires (pinned-reject,
# semantic-conflict, canonical-merge), with source_trace=curated_doc://<uri>.
# The import choice is the trust signal — no human review step; write-blocking
# conflicts surface in the response.


class MemoryImportCuratedInput(PerItemInput, AudienceInput):
    org: str
    namespace: str
    # Raw markdown; caller fetches the doc (the server doesn't read the filesystem). Each
    # section is written as a `memory.set` value is, so the ledger row keeps only its
    # length.
    content: Annotated[str, LEDGER_WITHHELD] = Field(..., min_length=1, max_length=2_000_000)
    # Stored in source_trace for lineage.
    source_uri: str = Field(default="", max_length=512)
    # Heading depth to split on; h2 is the typical AGENTS.md / CLAUDE.md layout.
    heading_level: int = Field(default=2, ge=1, le=6)
    # Applied to every imported memory, on top of the auto source-kind + heading tags.
    extra_tags: list[str] = Field(default_factory=list, fail_fast=True)


class MemoryImportCuratedRow(BaseModel):
    memory_key: str
    section_heading: Annotated[str, CONTENT]
    bytes_written: int
    # "written" | "merged" | "duplicate" | "rejected_pinned" | "skipped" |
    # "rejected_checks_required" (a required regression suite holds the section's text;
    # `rejection_reason` names the suite and the hash to record results under) |
    # "rejected_quota" (a new key past the org's memories limit; revisions still go in) |
    # "rejected_protected" (only a person changes the memory the key holds).
    verdict: str
    rejection_reason: str = ""
    pinned_blocker_id: str | None = None


class MemoryImportCuratedOutput(AudienceEcho):
    # One entry per heading section: its key, verdict and bytes written.
    rows: list[MemoryImportCuratedRow]
    # Sections written as memories.
    written: int
    # Sections the write marked as duplicates of an existing memory.
    merged: int
    # Sections refused: their key holds a pinned memory or one only a person changes, or a
    # required regression suite holds their text.
    rejected: int
    # Sections not written: an empty body or another write error.
    skipped: int
    # The keys of the sections refused as `rejected_protected`.
    skipped_protected: list[str] = Field(default_factory=list)


class MemoryExtractionStatusInput(_Identity, ReplyResume):
    """State of deferred set_from_messages batches.

    Scope follows memory.search: agent "*" and the identity sentinel widen the
    view. `queue_id` narrows to one batch; `status` to one lifecycle state.
    """

    agent: str = "*"
    # One batch, by the id a deferred `memory.set_from_messages` returned; '' = every
    # batch in scope.
    queue_id: str = ""
    # Only batches in this state, '' = any (`held`: its model call held for its org or
    # its enqueuer's identity, no attempt spent).
    status: Literal["", "pending", "running", "held", "done", "failed"] = ""
    # At most this many batches returned.
    limit: int = Field(default=50, ge=1, le=500)


class _ExtractionQueueRow(BaseModel):
    queue_id: str
    agent: str
    user_id: str
    session_id: str
    status: str
    attempts: int
    message_count: int
    content_chars: int
    written: int
    # Why the last attempt did not finish: the error's kind, or a Loom error's code
    # and message; `held: ...` while a hold keeps it waiting, `unreachable: ...`
    # when the model provider could not be reached, `dropped: ...` when it waited
    # too long. Empty while claimed and once done. The error's text is in the server log;
    # a row an older build stored with it reads as the label and the kind, or the label
    # alone when the kind's name does not end in Error (`held: ModelCallsDisabled: ...`).
    last_error: str
    enqueued_at: datetime | None = None
    updated_at: datetime | None = None


class MemoryExtractionStatusOutput(BaseModel):
    # The queued batches in scope: state, attempts, sizes and last error.
    batches: list[_ExtractionQueueRow] = Field(default_factory=list)
    # Not yet extracted (pending + running + held) in the requested scope.
    pending: int = 0
    # Of the returned batches, how many ended `failed`.
    failed: int = 0


# The most batch ids one memory.extraction_status_mine or extraction_retry_mine takes.
MAX_OWN_BATCH_IDS = 20  # not a setting: a wire bound the request schema and SDKs publish


class _MineBatches(BaseModel):
    """The deferred batches of yours a status or retry call names."""

    org: str
    namespace: str
    # The ids deferred memory.set_from_messages calls returned. An id past 64 characters
    # refuses the request; a repeated id is answered once.
    queue_ids: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        ..., min_length=1, max_length=MAX_OWN_BATCH_IDS
    )


class MemoryExtractionStatusMineInput(_MineBatches, ReplyResume):
    """Your deferred memory.set_from_messages batches, by the queue_id each call returned.

    Each batch's state (`pending`, `running`, `held`, `done`, `failed`), attempts, sizes and last
    error. Only a batch the calling principal queued in this namespace, inside the token's
    read scope, is answered; any other id is listed in `unknown`, as an id never queued is.
    """


class MemoryExtractionStatusMineOutput(BaseModel):
    # The asked batches you queued, newest first: state, attempts, sizes and last error.
    batches: list[_ExtractionQueueRow] = Field(default_factory=list)
    # The asked ids no batch of yours answers to, in the order asked: queued by another
    # principal, in another namespace or outside the token's read scope, past the queue's
    # 30-day retention, or never queued.
    unknown: list[str] = Field(default_factory=list)
    # Of the returned batches, how many are not extracted yet (`pending`, `running`, `held`).
    pending: int = 0
    # Of the returned batches, how many ended `failed`.
    failed: int = 0


class MemoryExtractionRetryMineInput(_MineBatches):
    """Replay your failed deferred memory.set_from_messages batches once more, by queue_id.

    Each `failed` batch the calling principal queued in this namespace, inside the token's
    read scope, is accepted for one more replay. Status changes to `pending`
    asynchronously; a failed replay ends `failed` again. While the org's model calls
    are switched off no new retry is accepted (one accepted earlier and not yet applied
    stays `requeued`), and a batch queued 29 or more days ago never is.
    Batches still waiting or done are left alone; any other id is listed in `unknown`, as
    an id never queued is.
    """


class MemoryExtractionRetryMineOutput(BaseModel):
    # The asked batches accepted for one more attempt, in the order asked.
    # Status changes to `pending` asynchronously.
    requeued: list[str] = Field(default_factory=list)
    # The asked batches you queued that had not failed (`pending`, `running`, `held` or `done`):
    # nothing to replay.
    not_failed: list[str] = Field(default_factory=list)
    # The asked failed batches left `failed` because the org's model calls are switched
    # off: a replay could only wait. Ask again once they are back on.
    model_calls_off: list[str] = Field(default_factory=list)
    # The asked failed batches queued 29 or more days ago: the queue drops them before its
    # 30-day TTL, so a replay could not run.
    expired: list[str] = Field(default_factory=list)
    # The asked ids no batch of yours answers to, as memory.extraction_status_mine's.
    unknown: list[str] = Field(default_factory=list)
