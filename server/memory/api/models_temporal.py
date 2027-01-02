"""memory.* temporal / evidence ops — timeline, history, outcome."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, PrivateAttr, model_validator

from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput, Coverage
from server.memory.api.models_common import IdentityName, MemoryType, _Identity
from server.memory.api.models_decision import RestingDocumentOut
from server.memory.api.models_identity import IdentityEntry, OmitsEmptyIdentity
from server.memory.api.models_trust import DecisionTrustOptional
from server.memory.domain.past_time import ChangeKind, StartBasis
from server.operations.arguments import PerItemInput
from server.operations.base import MCP_HIDDEN
from server.operations.reply_shape import ReplyChars, ReplyResume

# ============================================================
# memory.history — list version history for a memory_key
# ============================================================


class MemoryDigestsInput(_Identity, ReplyResume, PerItemInput, AudienceInput):
    """List the session digests of a namespace. `session_id`
    "*" (the default of a namespace audit) or "-" lists every session; a concrete
    session id lists that one."""

    # One session's digests; "*" or "-" = every session.
    session_id: IdentityName = "*"
    # At most this many digests, oldest session first; `truncated` says more exist.
    limit: int = Field(default=200, ge=1, le=2000)


class _DigestRow(BaseModel):
    session_id: str
    # Empty when the digest reads as high.
    summary_text: Annotated[str, CONTENT]
    # Key facts that read as high are left out.
    key_facts: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # memory keys the digest compressed (its lineage)
    derived_from: list[str] = Field(default_factory=list)
    valid_at: datetime | None = None
    created_at: datetime | None = None
    version: int = 0
    # `imported` or `external` when a memory the digest repeats was copied from outside
    # Loom, so over MCP its text and key facts are fenced as data; '' otherwise.
    source_class: str = ""


class MemoryDigestsOutput(AudienceEcho):
    # The live (not tombstoned) session digests, ordered by creation time then session id.
    rows: list[_DigestRow]
    # True when more digests matched than `limit` returned.
    truncated: bool = False


class MemoryOutlineInput(_Identity, ReplyResume, PerItemInput, AudienceInput):
    """A namespace's table of contents, read from structure alone: row counts by type,
    the dated sessions with their digest's first line, the hub entities by degree, the
    communities when a pass has computed them, and whether a consolidated profile exists
    for `user_id`. No model call; the read an agent makes before it writes."""

    # At most this many sessions, newest first; 0 skips the session read.
    sessions_limit: int = Field(default=50, ge=0, le=500)
    # At most this many hub entities, highest degree first; 0 skips the read.
    hubs_limit: int = Field(default=12, ge=0, le=100)
    # At most this many communities from the latest pass, largest first; 0 skips it.
    communities_limit: int = Field(default=8, ge=0, le=50)


class _OutlineSession(BaseModel):
    session_id: str
    date: str = ""
    # Empty when the digest reads as high.
    headline: Annotated[str, CONTENT] = ""
    key_facts: int = 0
    rows: int = 0
    # `imported` or `external` when a memory the digest repeats was copied from outside
    # Loom, so over MCP its headline is fenced as data; '' otherwise.
    source_class: str = ""


class _OutlineHub(BaseModel):
    # Fenced over MCP whatever its class: a name the graph holds, which keeps no class.
    entity: Annotated[str, CONTENT]
    degree: int = 0


class _OutlineCommunity(BaseModel):
    community_id: int
    # Fenced over MCP as a hub's name is: the community's highest-degree entity.
    label: Annotated[str, CONTENT] = ""
    size: int = 0
    computed_at: str = ""


class MemoryOutlineOutput(AudienceEcho):
    # Count of live, active rows per `memory_type`; document chunks are not counted.
    rows_by_type: dict[str, int] = Field(default_factory=dict)
    # Sessions with a digest, newest first: date, the digest's first sentence,
    # its key-fact count and how many memory keys it compressed.
    sessions: list[_OutlineSession] = Field(default_factory=list)
    # Number of live session digests in the namespace, or for a caller whose label scope
    # leaves out rows of it, of the digests it reads, counted to one past `sessions_limit`;
    # 0 when `sessions_limit` is 0.
    sessions_total: int = 0
    # The entities with the most graph edges, with their degree.
    hubs: list[_OutlineHub] = Field(default_factory=list)
    # Top-level entity communities from the most recent community pass;
    # empty when no pass has run.
    communities: list[_OutlineCommunity] = Field(default_factory=list)
    # Length of `user_id`'s newest profile row; 0 when there is none or `user_id` is `-`.
    profile_chars: int = 0


class MemoryBacklinksInput(_Identity, ReplyResume, PerItemInput, AudienceInput):
    """What points at one memory: its version chain, the
    digests whose lineage names it, the typed links in and out of it, how
    many evidence turns support it, and the memories that share its
    entities. For a decision key, also the documents that rest on it."""

    # The memory whose inbound references are read.
    memory_key: str
    # At most this many entries in each returned list.
    limit: int = Field(default=20, ge=1, le=200)
    # Read only `dependents_total`, every list left empty and every other count 0;
    # default false.
    dependents_only: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)


class _BacklinkVersion(BaseModel):
    version: int
    status: str = ""
    created_at: str = ""


class _BacklinkDigest(BaseModel):
    session_id: str
    date: str = ""


class _BacklinkEdge(BaseModel):
    memory_key: str
    relation: str = ""
    created_at: str = ""


class _BacklinkRelated(BaseModel):
    memory_key: str
    shared_entities: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # `imported` or `external` when any version under the key, a replaced or deleted one
    # included, was copied from outside Loom, or no version is left: the shared names are
    # its versions' names, so over MCP they are fenced as data; '' otherwise.
    source_class: str = ""


class MemoryBacklinksOutput(AudienceEcho):
    # Echo of the requested key.
    memory_key: str
    # True when the key has at least one stored version; a key whose rows you do not read
    # answers as one nothing names, false with nothing listed or counted. False under
    # `dependents_only`, which reads no version.
    found: bool = False
    # The key's versions, newest first, with status and write time.
    versions: list[_BacklinkVersion] = Field(default_factory=list)
    # Live session digests whose `derived_from` names this key, newest first; one whose text
    # its source rows no longer prove, or one of whose source rows you do not read, is left
    # out.
    digests: list[_BacklinkDigest] = Field(default_factory=list)
    # Live operator links pointing at this key: the source key and relation, less those
    # that name a row you do not read, or a session (`summary:<session>`, a key no live row
    # holds) whose latest digest is not proved from rows you read.
    links_in: list[_BacklinkEdge] = Field(default_factory=list)
    # Live operator links from this key: the target key and relation, left out as
    # `links_in` are.
    links_out: list[_BacklinkEdge] = Field(default_factory=list)
    # The `depends_on` and `derived_from` links into this key, a run's reflection links
    # aside, whose source key holds a live memory the reader can see: one per resting key
    # and relation, however many rows that key holds. A change here raises an upstream
    # note through each. Uncapped, unlike `links_in`.
    dependents_total: int = 0
    # Distinct live evidence items (belief sources) of the key's live memories you read;
    # those of a deleted memory or of a row you do not read are not counted.
    evidence_count: int = 0
    # Other memories sharing an entity with this key, most shared first
    # (up to four shared entities listed per memory).
    related: list[_BacklinkRelated] = Field(default_factory=list)
    # For a decision key: the documents you can read that rest on it, at most `limit`.
    resting_documents: list[RestingDocumentOut] = Field(default_factory=list)
    # How many you can read of the first 1000 documents resting on it, in (namespace,
    # source_uri) order.
    resting_documents_total: int = 0


class MemoryHistoryInput(_Identity, ReplyChars, PerItemInput, AudienceInput):
    """Enumerate the version history of one memory_key. Returns rows
    ordered newest-version-first, including tombstoned and redacted
    rows so callers can audit the full timeline."""

    # The key whose versions are listed.
    memory_key: str
    # At most this many versions, newest first.
    limit: int = Field(default=50, ge=1, le=500)
    # Record time, exclusive: only versions recorded after it are listed.
    since: datetime | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # Record time, inclusive: only versions recorded at or before it are listed.
    until: datetime | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # `next_cursor` of the page before, sent with the same identity, key, `since` and
    # `until`; the page continues below the last version that page covered.
    cursor: str | None = Field(default=None, json_schema_extra=MCP_HIDDEN)


class HeldFor(BaseModel):
    """The record-time period one revision was the key's newest listed revision."""

    # When the revision was recorded.
    start: datetime
    # When the next revision the history lists was recorded; null for the newest one.
    end: datetime | None = None


class _MemoryHistoryRow(BaseModel):
    memory_id: str
    version: int
    # The same version as a decimal string, exact for a JavaScript caller (the number is
    # above 2^53, which JSON.parse rounds): send this one to memory.redact. Set from
    # `version`.
    version_text: str = ""
    value: dict[str, Any] | list[Any] | str | int | float | bool | None = None
    confidence: float
    source_trace: Annotated[str, CONTENT] = ""
    pinned: bool = False
    created_at: datetime
    expires_at: datetime | None = None
    tombstoned_at: datetime | None = None
    redacted_at: datetime | None = None
    redaction_reason: Annotated[str, CONTENT] = ""
    content_sha256: str = ""
    # The writer this version stores. A version that changes only the row's state (a
    # lock, an unpin, an attestation, a restore, a delete) carries the writer of the
    # version it was written over: a delete's is the writer of the removed version, and
    # the audit log names who deleted it.
    actor: str = ""
    # The class this version stores; `imported` for one that stores none or a class this
    # build does not know (`provenance.fenced_class`), so the fence reads it as copied.
    source_class: str = ""
    # The writer agent of this version: a namespace-wide
    # history (agent "*") spans every client that wrote the key.
    agent: str = ""
    # When this version was written (`created_at` is the row's first write on
    # every version); the version is the write's epoch nanoseconds, so every
    # stored row has one.
    written_at: datetime | None = None
    # State a version can change with the value unchanged: a reader tells
    # such a version from the one before it by these.
    status: str = "active"
    # The stored reason of a rejected version: `memory.reject`'s, or a proposal's
    # (`proposal rejected` when its reviewer gave none). Null for a version that is not
    # rejected or stores none, and for one whose text is not returned: a redacted one, a
    # `withheld` one, or one whose value the read found no row of.
    rejection_reason: Annotated[str | None, CONTENT] = None
    conflict_with: list[str] = Field(default_factory=list)
    # The version's tags. One whose text is not returned (as for `rejection_reason`) lists
    # no tag that holds `set-aside-note:`, `sensitivity:` or `attribute:`, in any case, and,
    # of a key with a `high` version, no `decision:owner:` or `decision:maker:` tag.
    tags: Annotated[list[str], CONTENT] = Field(default_factory=list)
    verified_at: datetime | None = None
    verified_by: str = ""
    # The content hash the attestation covers, where it equals this version's
    # `content_sha256`: a re-attestation within the same second by the same verifier
    # differs from the one before only here. '' for a version whose text is not returned
    # (as for `rejection_reason`) and for one that carries the attestation of another text.
    verified_sha256: str = ""
    lock_mode: str = ""
    # The lock's reason; '' for a version whose text is not returned (as for
    # `rejection_reason`).
    lock_reason: Annotated[str, CONTENT] = ""
    lock_until: datetime | None = None
    # `refused` when the revision's text matches a deletion and is not returned.
    withheld: Literal["refused"] | None = None
    # When the revision's content starts to hold in the world, and where that time
    # came from: the stated start, else the time its text anchors to, else the key's
    # first write, each stand-in only when it is before the revision's end. Null when
    # none is: it held from an unknown time until its end.
    valid_from: datetime | None = None
    valid_basis: StartBasis | None = None
    # When the content stops holding, when the revision states it.
    valid_to: datetime | None = None
    # When the retirement this revision records took effect; null for a revision that
    # records none, a delete or a later write of a retired key among them.
    retired_at: datetime | None = None
    # The revision is a correction bounded to its own world span.
    amend: bool = False
    # The record-time period the revision stood for.
    held_for: HeldFor | None = None

    @model_validator(mode="after")
    def _version_text(self) -> _MemoryHistoryRow:
        self.version_text = str(self.version)
        return self


class LineageOut(BaseModel):
    """One source of a decision version: the document that said it."""

    # Where it was said: meeting, chat, email, issue or document.
    origin: str
    # The document's title; '' when you cannot read the document's namespace.
    source_title: Annotated[str, CONTENT] = ""
    # Who said it, as the document labels the speaker; '' when unknown or removed.
    speaker: str = ""
    # When the document last said it; null when unknown.
    said_at: datetime | None = None
    # Where it can be opened: the chat message, the meeting's recording or its transcript;
    # '' when none is known or you cannot read the document.
    link: str = ""
    # Milliseconds from the start of the recording to the quoted turn; null when the
    # quote has no turn in a recording.
    offset_ms: int | None = None
    # The 1-based recording file the quoted turn is in, which `offset_ms` counts from: each
    # file of a meeting recorded in several plays from 0:00. 0 for chat, an export and a
    # quote not located in a recording.
    recording_file: int = 0
    # The document's address; '' when you cannot read the document's namespace.
    address: str = ""
    # states (it stated the decision's first version), changes (it changed the decision
    # into this version) or restates (it said this version again); '' when an older
    # build stored none.
    stance: str = ""


class DecisionVersionOut(BaseModel):
    """One version of a decision, as its sources said it."""

    # The version's record id.
    version_id: str
    # When the version was said; null when its record stores no said time.
    said_at: datetime | None = None
    # The version the decision serves now.
    current: bool = False
    # A later version replaced it.
    superseded: bool = False
    # The version as one statement: the outcome and its reason; '' where its text is not
    # returned (an expiry anonymized it, or it matches a deletion).
    statement: Annotated[str, CONTENT] = ""
    # Who wrote the version: the writer of its first memory version; '' for a version found
    # after a later one, which holds none and whose record names no writer.
    changed_by: str = ""
    # The documents that said this version, by said time; a source folded past the
    # lineage limit is left out.
    lineage: list[LineageOut] = Field(default_factory=list)
    # The `rows` versions that hold its text, oldest first, each as a row's `version_text`
    # (a decimal string, exact for a JavaScript caller); [] for a version found after a
    # later one, which never was the decision's text.
    memory_versions: list[str] = Field(default_factory=list)
    # A person stood behind the version and its only source was removed.
    source_gone: bool = False
    # Its remaining sources are stating it again after a privacy removal took another
    # source: its statement is '' until then.
    rederiving: bool = False


class MemoryHistoryOutput(AudienceEcho):
    # Every recorded version of the key, newest first, tombstoned and redacted
    # ones included; empty when the key was never written. A revision's text is
    # returned only where memory.get of that `version` would return it: a key whose
    # head is gone or past its retention window, or that an erasure reaches, lists no
    # version; a revision at or below one an expiry anonymized is a redaction marker;
    # a text that matches a deletion has `withheld: "refused"` and no value.
    rows: list[_MemoryHistoryRow]
    # Present while older revisions remain: send it back as `cursor`, with the same
    # identity, key, `since` and `until`. A page may hold fewer rows than `limit`. A
    # reply cut to its budget sets it to read on below the last row it kept, or, when it
    # kept none, to read the rows from the newest.
    next_cursor: str | None = None
    # What the answer covers: the versions read and what the request's audience withheld.
    coverage: Coverage | None = None
    # A decision's versions, oldest said first, on a first page (no `cursor`) with no
    # `since` or `until` that lists the decision's newest row; left out otherwise. Each
    # names the `rows` versions that hold its text. `limit` bounds the rows, not these,
    # and no later page lists them: a reply cut to its budget leaves out the newest first.
    decision_versions: list[DecisionVersionOut] = Field(
        default_factory=list, exclude_if=lambda versions: not versions
    )
    # `per_item` when the key is a decision mined from a per-item source of the namespace:
    # only the people the list of the item it governs from admits read its history. Left
    # out otherwise.
    access: str = Field(default="", exclude_if=lambda access: not access)
    # The cursor that reads on below a version, which a reply cut to its budget names in
    # its continuation.
    _cursor_below: Callable[[int], str] | None = PrivateAttr(default=None)


# ============================================================
# memory.changes — the keys that changed between two record times
# ============================================================


class MemoryChangesInput(ReplyResume, PerItemInput, AudienceInput):
    """List the keys of a namespace that changed between two record times and how each
    changed. Each entry names the writer its newest version stores: for a `deleted`
    change that is the writer of the removed version, and the audit log names who
    removed it. No entry carries a value: read the two texts with memory.get and
    `version`."""

    org: str
    namespace: str
    # Record time, exclusive: the state the changes are measured from.
    since: datetime
    # Record time, inclusive, that the changes are measured to; unset reads at the time
    # of the first page.
    until: datetime | None = None
    # Keep to one agent's keys; unset or `*` reads every agent the caller may read.
    agent: str | None = None
    # Keep to one user's keys, `-` for keys of no user; unset or `*` reads every user
    # the caller may read.
    user_id: str | None = None
    # Keep to one session's keys, `-` for keys of no session; unset or `*` reads every
    # session the caller may read.
    session_id: str | None = None
    # Keep the page to these kinds. Default: every kind. `counts` is not narrowed.
    kinds: list[ChangeKind] = Field(default_factory=list, fail_fast=True)
    # At most this many changes a page, in key order.
    limit: int = Field(default=500, ge=1, le=5000)
    # `next_cursor` of the page before, sent with the same `since`, `until`, `agent`,
    # `user_id`, `session_id`, `kinds` and audience; `limit` may differ. One sent for
    # another audience, or for none, is refused as not issued.
    cursor: str | None = None


class MemoryChange(BaseModel):
    """One key whose newest version differs between the two record times."""

    agent: str
    user_id: str
    session_id: str
    memory_key: str
    # `deleted`: the newest version at `until` is a delete. `added`: no version at
    # `since`, or one that was not in force. `restored`: in force again after a delete.
    # `retired`: in force at `since` and not at `until`. `revised`: any other change.
    kind: ChangeKind
    # The key's newest version at `since`, as a number and as a decimal string, and
    # when it was recorded; null when the key had none.
    version_before: int | None = None
    version_before_text: str | None = None
    recorded_before: datetime | None = None
    # The key's newest version at `until`, likewise.
    version_after: int
    version_after_text: str = ""
    recorded_after: datetime
    # When the change took effect: the time a judged retirement names, else
    # `recorded_after`.
    changed_at: datetime
    # The writer, class and trace the after version stores. A version that changes only
    # the row's state carries the writer of the version it was written over: for a
    # `deleted` change `actor` is the writer of the removed version, and the audit log
    # (`audit.list`) names who removed it. `source_class` is `imported` for a version
    # that stores no class or one this build does not know (`provenance.fenced_class`), so
    # the fence reads its trace as copied.
    actor: str = ""
    source_class: str = ""
    source_trace: Annotated[str, CONTENT] = ""
    # The texts of the two versions differ. False for a change of state alone, and for a
    # row stored again with the text and status it had (by `memory.touch`, `memory.lock`
    # or `memory.verify`, for example), which is listed as `revised`.
    text_changed: bool
    # How many versions of the key were recorded inside the window.
    versions_in_window: int = Field(ge=0)

    @model_validator(mode="after")
    def _version_texts(self) -> MemoryChange:
        self.version_after_text = str(self.version_after)
        if self.version_before is not None:
            self.version_before_text = str(self.version_before)
        return self


class MemoryChangesOutput(AudienceEcho):
    # The two record times used; `until` is the first page's now when it was not sent.
    since: datetime
    until: datetime
    # One entry a changed key, in key order. A key a read by key would not serve has
    # none: its head is gone or hidden from the caller, stamped by an erasure, past its
    # retention, ahead of the history or, for a `high` key, past its expiry.
    changes: list[MemoryChange]
    # How many keys changed, by kind, over the whole window, whatever `kinds` and
    # `limit` say: the same on every page, except under a retention window, where each
    # page counts again without the keys that have passed their deadline. A key a read
    # by key would not serve is not counted.
    counts: dict[str, int]
    # True when more changes of the asked kinds follow this page.
    truncated: bool = False
    # Present exactly when `truncated`: send it back as `cursor`.
    next_cursor: str | None = None
    # What the answer covers and every reason it may be incomplete.
    coverage: Coverage


# ============================================================
# memory.timeline — temporal-ordered retrieval
# ============================================================


class MemoryTimelineInput(_Identity, ReplyResume, PerItemInput, AudienceInput):
    """Return memories about an entity (or matching a tag filter) in strict
    temporal order — newest first, with optional since/until windows. Serves
    the temporal-reasoning case vector search can't.

    Each event's time is its valid_at, else when it was written, except that an
    undated fact that ended before it was written takes its valid_to. At least one of
    `entity` / `tags` / `memory_key_prefix` must be set to scope the scan.
    """

    # Only memories tagged with this entity, in any spelling a stored node can have for it
    # (`repo` for `repos`), or with another name of its cluster in the namespace's
    # identity; empty = no filter.
    entity: str = ""
    # Only memories carrying at least one of these tags; empty = no filter.
    tags: list[str] = Field(default_factory=list, fail_fast=True)
    # Only memories whose key starts with this; empty = no filter.
    memory_key_prefix: str = ""
    # Inclusive lower bound on each event's time (`valid_at`, else when it was written; an
    # undated fact that ended before it was written, its `valid_to`); `None` = unbounded.
    since: datetime | None = None
    # Inclusive upper bound on the same time; `None` = unbounded.
    until: datetime | None = None
    # At most this many events; `total_matching` counts them all.
    top_k: int = Field(default=50, ge=1, le=500)
    # `desc` returns newest first, `asc` oldest first.
    order: Literal["desc", "asc"] = "desc"


class _MemoryTimelineEntry(DecisionTrustOptional):
    memory_key: str
    memory_type: MemoryType
    content_excerpt: Annotated[str, CONTENT]
    valid_at: datetime | None = None
    created_at: datetime
    namespace: str = ""
    # The row's class when it was copied from outside Loom (`imported` or `external`), so
    # over MCP its excerpt and type are fenced as data; '' otherwise.
    source_class: str = ""
    # `per_item` on a decision mined from a per-item source of the namespace: only the
    # people the list of the item it governs from admits read it, and `namespace` names the
    # namespace asked. Left out on every other event.
    access: str = Field(default="", exclude_if=lambda access: not access)


class MemoryTimelineOutput(OmitsEmptyIdentity, AudienceEcho):
    # The namespace's own rows that match, in time order, each with a content excerpt.
    events: list[_MemoryTimelineEntry]
    # Total matches before top_k truncation, so callers can detect "there's more". It adds
    # the per-item decisions you read among the first 1,000 matching decisions of the
    # namespace's per-item sources, whatever top_k, so those you cannot read change neither
    # it nor the events served; a decision past them is neither served nor counted, and a
    # narrower since or until reaches it.
    total_matching: int = 0
    # The `entity` asked, when the namespace's identity widened it to more stored names
    # or a person hides it (then no event matches it); omitted otherwise.
    identity: list[IdentityEntry] | None = None


# ============================================================
# memory.outcome — usage-driven evidence bump
# ============================================================


class MemoryOutcomeInput(BaseModel):
    """External outcome signal for a memory row.

    Each positive outcome bumps `evidence_count`; a negative records a `harm`
    and a `misled` event — the caller used the row and the work ended badly.
    The fold subtracts the `harm` from the search-side reinforcement at
    LOOM_MEMORY_HARM_REINFORCEMENT_WEIGHT (default 0: counted, not charged),
    floored at the write-time base, so one bad reference takes back earned
    boost but never unlearns the row.
    `used` says the memory went into the agent's work — distinct from
    a recall (the search returned it) and from an outcome (the work ended
    well): it bumps the search-side reinforcement (weighted by
    LOOM_MEMORY_USED_REINFORCEMENT_WEIGHT), not the evidence gate.
    """

    org: str
    namespace: str
    # Address the row by stable id OR by memory_key (resolved server-side).
    # One of memory_id / memory_key is required. memory_key is convenient for
    # callers applying outcomes to keys they just recalled; agent defaults to
    # the "*" wildcard so a cross-agent recaller doesn't need the writer agent.
    memory_id: str = ""
    # The row's key, used when `memory_id` is empty; resolved under `agent`/`user_id`.
    memory_key: str = ""
    agent: str = "*"
    user_id: IdentityName = "-"
    # `positive` adds evidence (from the dashboard also a use), `negative` records harm and
    # that the memory misled (and counts toward the auto-quarantine threshold), `used` adds
    # search-side reinforcement.
    outcome: Literal["positive", "negative", "used"]
    # How many events this outcome counts as.
    weight: int = Field(default=1, ge=1, le=100)
    source: str = ""  # optional caller-supplied tag


class MemoryOutcomeOutput(BaseModel):
    # False when the row was not found or the usage write failed.
    recorded: bool
    evidence_count_after: int  # evidence_count after the bump (0 if unknown)
    # Set when a negative outcome crossed memory_negative_demote_threshold and
    # the memory was auto-quarantined (status -> 'rejected'); a locked memory, or a
    # definition's namespace-wide row, is not.
    quarantined: bool = False


class MemoryOutcomeRunInput(BaseModel):
    """Apply one outcome to many recalled memories in a single call — the bulk
    form of memory.outcome, so callers skip a per-key loop.

    Provide the recalled keys explicitly in `memory_keys` (what you got back
    from search). If `memory_keys` is empty and `run_id` is set, the key set is
    derived from loom.search_trace_log for that run instead (requires the
    telemetry flag AND that the recalls were tagged with that run_id).
    """

    org: str
    namespace: str
    # `positive` records evidence, `negative` harm, `used` reinforcement on each key.
    outcome: Literal["positive", "negative", "used"]
    # The recalled keys to apply the outcome to; empty derives them from `run_id`.
    memory_keys: list[str] = Field(default_factory=list, fail_fast=True)
    # The run whose recalls supply the keys when memory_keys is empty; "" or "-" names
    # no run.
    run_id: str = ""
    # How many events the outcome counts as on each key.
    weight: int = Field(default=1, ge=1, le=100)
    # Optional caller-supplied tag; not stored on the usage events.
    source: str = ""
    # At most this many keys are applied; the rest are dropped.
    max_keys: int = Field(default=1000, ge=1, le=5000)


class MemoryOutcomeRunOutput(BaseModel):
    applied: int  # rows an event was recorded for (evidence / used / harm)
    # Distinct keys recalled under the run, at most max_keys: it leaves out keys your labels
    # hide, keys no row holds, keys that name no memory row and keys whose trace names none
    # of the namespace's own rows.
    keys_matched: int
    run_id: str


# ============================================================
# memory.recall — the raw turns, by text and by time
# ============================================================


class MemoryRecallInput(_Identity, ReplyResume, PerItemInput, AudienceInput):
    """Search the raw conversation turns behind this namespace's memories —
    the messages `memory.set_from_messages` extracted from — by text and by
    time. This is the read for what the extractor did not keep as a fact:
    the exact wording, the date a statement was made, a detail that became
    no memory. `memory.search` ranks facts; this returns turns: the user and
    assistant messages, never a kept document or other evidence row.

    At least one of `query` (with a non-stop-word token), `since`/`until`,
    or `thread` is required so the read is scoped. `match="all"` requires
    every query token in a turn (precise); `"any"` admits a turn carrying
    any of them (broad). Relevance is BM25 over the kept turns.
    `order="auto"` is relevance when there is a query and newest-first
    otherwise. Newest-first pages by `cursor`; relevance pages by `offset`.
    A turn several extraction windows kept is one turn. In a namespace that
    is not the caller's own and does not record conversations, only the
    caller's own sessions are read, and only turns inside the namespace's
    retention window. Under an `audience` that narrows the read, only a
    namespace that records conversations is read, and only its turns of
    no one user. `total_matched` and `has_more` say whether another page
    exists.
    """

    # `*` or `-` reads every agent the caller may read; any other value, that agent's turns.
    agent: str
    # Text to match in turns: lowercased tokens of 3+ characters, stop words dropped,
    # at most 32 kept; empty reads by time window or thread alone.
    query: str = Field(default="", max_length=2000)
    # Inclusive lower bound on the turn's observed time; `None` = unbounded.
    since: datetime | None = None
    # Inclusive upper bound on the turn's observed time; `None` = unbounded.
    until: datetime | None = None
    # Restrict to one conversation (the session_id the turns were ingested
    # under). Distinct from the identity `session_id`, which read scope binds.
    thread: str = Field(default="", max_length=200)
    # Only turns of this speaker (user or assistant); empty returns both.
    role: Literal["", "user", "assistant"] = ""
    # `all`: a turn must carry every query token; `any`: at least one of them.
    match: Literal["all", "any"] = "all"
    # `recent` = newest first, `relevance` = best BM25 score first,
    # `auto` = relevance with a query, else recent.
    order: Literal["auto", "recent", "relevance"] = "auto"
    # At most this many turns per page.
    top_k: int = Field(default=20, ge=1, le=200)
    # `next_cursor` of the previous page in newest-first order; empty starts at the top.
    cursor: str = Field(default="", max_length=400)
    # Turns to skip in relevance order; pass the previous page's `next_offset`.
    offset: int = Field(default=0, ge=0, le=10_000)
    # Per-turn content cap; a long turn is cut and flagged `truncated`.
    max_chars: int = Field(default=600, ge=40, le=4000)
    # Same semantics as memory.search.read_scope.
    read_scope: Literal["namespace", "own_user", "own_session"] = "namespace"


class _RecallTurn(BaseModel):
    evidence_id: str
    session_id: str
    role: str = ""
    actor: str = ""
    observed_at: str = ""
    content: str = ""
    truncated: bool = False
    # Distinct query tokens this turn carries (0 when there was no query).
    matched_tokens: int = 0
    # `imported` or `external` for a turn its request declared copied from outside Loom,
    # or one that names no class; '' for any other.
    source_class: str = ""


class MemoryRecallOutput(AudienceEcho):
    # The matching turns of this page, each with content cut to `max_chars`.
    turns: list[_RecallTurn]
    # Turns matching the filter in the whole namespace scope, not just this
    # page, each counted once: "showing 20 of 124".
    total_matched: int = 0
    # Number of turns in this page.
    returned: int = 0
    # True when another page exists after this one.
    has_more: bool = False
    # Newest-first paging token; empty when exhausted or in relevance order.
    next_cursor: str = ""
    # Relevance paging offset; -1 when exhausted or in newest-first order.
    next_offset: int = -1
    # The order actually used, after `auto` is resolved.
    order: Literal["recent", "relevance"] = "recent"
    # The tokens the query was reduced to and matched on.
    query_tokens: list[str] = Field(default_factory=list)
    # Estimated prompt tokens of the returned content (chars / 4).
    tokens_returned: int = 0
