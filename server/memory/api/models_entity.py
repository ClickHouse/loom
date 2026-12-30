"""`entity.decide`, `entity.history` and `entity.suggestions`: the identity decisions a
namespace admin records about stored entity names and entity addresses, the history of a
name's cluster or an address's decisions, and the entity suggestions waiting for a decision
(`server.memory.app.entity_decide`, `server.memory.app.entity_history`,
`server.memory.app.entity_suggestions`)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput, Envelope
from server.knowledge.api.models_links import EntityResolution
from server.knowledge.domain.addresses import ENTITY_ADDRESS_CHARS_MAX
from server.memory.domain.entity_identity import GateReason
from server.operations.arguments import PerItemInput
from server.operations.reply_shape import ReplyResume

DecisionKind = Literal["same", "different", "not_entity"]
ConfidenceBand = Literal["high", "medium", "low"]
PreviewCount = Literal[
    "facts_by_name", "facts_no_longer_current", "rows_not_separated", "type_conflict"
]
PairKind = Literal["mention_record", "record_record"]
SuggestionState = Literal["open", "decided", "dropped"]
AddressDecisionKind = Literal["same", "different"]
RecordState = Literal["live", "retired"]


class HiddenRef(BaseModel):
    """The `not_entity` in force that hides a name."""

    decision_id: str
    # Who recorded it, case-folded.
    by: str
    at: datetime
    # Why, as recorded; empty when the read did not fetch it or an erasure emptied it.
    reason: Annotated[str, CONTENT] = ""


class PersonDecisionRef(BaseModel):
    """A person decision a listing names beside what it shapes."""

    decision_id: str
    decision: DecisionKind
    # Who recorded it, case-folded.
    actor: str
    decided_at: datetime


class ClusterMember(BaseModel):
    # A stored name of the cluster.
    name: Annotated[str, CONTENT]
    # How it reads with the cluster's display name: `automatic` (the alias map joins it),
    # `person` (a person's `same` joined its star); null for the display name's own star
    # head.
    source: Literal["automatic", "person"] | None = None
    # An automatic join's strategy in words, such as "spelling variant".
    strategy_label: str | None = None
    # An automatic join's confidence: `high` (0.97 or more), `medium` (0.9 or more) or
    # `low`.
    confidence_band: ConfidenceBand | None = None
    # An automatic join's confidence, 0 to 1.
    confidence: float | None = None
    # The `same` that joined its star (`source: person`).
    decision_id: str | None = None
    # The `not_entity` that hides it; null when it is not hidden.
    hidden: HiddenRef | None = None
    # Its graph degree: the co-occurrence count Loom keeps per name.
    degree: int = 0


class ClusterView(BaseModel):
    # The name the cluster is shown under.
    display_name: Annotated[str, CONTENT]
    # At most 50: the decision's names first, then by graph degree.
    members: list[ClusterMember] = Field(default_factory=list)
    # How many stored names the cluster holds.
    members_total: int = 0


class FactCounts(BaseModel):
    # Triple rows that name it as subject or object.
    triples: int = 0
    # Memory rows whose entity edges name it.
    rows: int = 0


class NoLongerCurrent(BaseModel):
    """A value of a single-valued relation the decision makes no longer current."""

    subject: Annotated[str, CONTENT]
    relation: str
    # The value that stops being current.
    losing_value: Annotated[str, CONTENT]
    # The value seen last, which stays current.
    winning_value: Annotated[str, CONTENT]


class DecisionView(BaseModel):
    """One person decision, in force or revoked."""

    decision_id: str
    decision: DecisionKind
    # The names it names: `entity`, then `other` for `same` and `different`.
    names: Annotated[list[str], CONTENT]
    # The name a `same` keeps as the cluster's display name; null for other decisions.
    display_name: Annotated[str | None, CONTENT] = None
    # Why, as recorded; empty after an erasure of its author.
    reason: Annotated[str, CONTENT] = ""
    # Who recorded it, case-folded; `<erased>` after an erasure of its author.
    actor: str
    decided_at: datetime
    # Who revoked it, when and why; null while it is in force.
    revoked_by: str | None = None
    revoked_at: datetime | None = None
    revoke_reason: Annotated[str | None, CONTENT] = None


class AddressDecisionView(BaseModel):
    """One decision on two entity addresses, in force or revoked."""

    decision_id: str
    decision: AddressDecisionKind
    # The two entity addresses, lesser first.
    left: Annotated[str, CONTENT]
    right: Annotated[str, CONTENT]
    pair_kind: PairKind
    # `same`: the address shown for the pair.
    keep: Annotated[str | None, CONTENT] = None
    # Why, as recorded; empty after an erasure of its author.
    reason: Annotated[str, CONTENT] = ""
    # Who recorded it, case-folded; `<erased>` after an erasure of its author.
    actor: str
    decided_at: datetime
    # Who revoked it, when and why; null while it is in force.
    revoked_by: str | None = None
    revoked_at: datetime | None = None
    revoke_reason: Annotated[str | None, CONTENT] = None


class ReResolved(BaseModel):
    """One mention link a decision on entity addresses resolves differently."""

    # The item whose mention link the decision re-resolves, and its namespace.
    item: Annotated[str, CONTENT]
    namespace: str
    # The entity address the link names.
    address: Annotated[str, CONTENT]
    before: EntityResolution
    after: EntityResolution


class PairEvidenceView(BaseModel):
    # The names of the match keys both ends hold, never their values.
    shared_keys: list[str] = Field(default_factory=list)
    # Deterministic name similarity, 0 to 1.
    name_score: float = 0.0
    # Items of the namespace that mention both ends; 1000 means 1000 or more.
    co_mentions: int = 0


class PairEndView(BaseModel):
    """What one end of a suggested pair is."""

    # `record`: a record of the namespace; `mention`: a name-only mention's address.
    end: Literal["record", "mention"]
    # A record end: at most 3 of its names, its origin, its partition and its state.
    names: Annotated[list[str], CONTENT] = Field(default_factory=list, max_length=3)
    origin: str = ""
    partition: Annotated[str, CONTENT] = ""
    state: RecordState | None = None
    # A mention end: the mention's text, the address of the first item the caller can read
    # that mentions it, and that item's namespace, which may be another namespace the
    # caller reads; both null when no item the caller can read mentions it, or when the
    # read of its mentions ran out of time (`degraded` names
    # `identity: mention_examples_unread`).
    text: Annotated[str, CONTENT] = ""
    example_item: Annotated[str | None, CONTENT] = None
    example_namespace: str | None = None


class SuggestedPair(BaseModel):
    """Two entity addresses the suggestion pass proposes as one entity."""

    kind: str
    # The two entity addresses, lesser first: a name-only mention's address or a record's.
    left: Annotated[str, CONTENT]
    right: Annotated[str, CONTENT]
    # What each end is, in the order of `left` and `right`.
    left_view: PairEndView
    right_view: PairEndView
    pair_kind: PairKind
    evidence: PairEvidenceView
    # `decided` while a decision in force holds the pair, even one whose commit failed
    # before it settled the suggestion row.
    state: SuggestionState
    opened_at: datetime
    # Why a dropped pair was dropped: `over_cap` or `outranked`.
    dropped_reason: str | None = None
    # With `state: decided`: the decision in force; null when none is, as after a revoke
    # that failed before it opened the suggestion again, which a revoke by both
    # addresses finishes.
    decision: AddressDecisionView | None = None


class EntitySuggestionsInput(PerItemInput, AudienceInput):
    """List a namespace's entity suggestions with their evidence (namespace admin)."""

    org: str
    namespace: str
    # Only suggestions of this entity kind.
    kind: str | None = Field(None, min_length=1, max_length=64)
    # `open` (default): waiting for a decision; `decided`: settled by a decision, or held
    # by one in force; `dropped`: over the namespace's cap or outranked.
    state: SuggestionState = "open"
    # At most this many pairs, 1 to 200.
    limit: int = Field(50, ge=1, le=200)
    # The `next_cursor` of the previous page, sent with the same filters.
    cursor: str | None = Field(None, max_length=16384)


class EntitySuggestionsOutput(Envelope, AudienceEcho):
    # The page of suggestions in the requested state, oldest first.
    pairs: list[SuggestedPair] = Field(default_factory=list)
    # The namespace's open suggestions no decision in force holds (of `kind` when sent).
    open_total: int = 0
    # The namespace's dropped suggestions (of `kind` when sent).
    dropped_total: int = 0
    # Continues the list, sent with the same filters; null on its last page.
    next_cursor: str | None = None


class EntityDecideInput(PerItemInput, AudienceInput):
    """Record that two names, or two entity addresses, are the same entity, that they are
    not, or that a name is not an entity; or revoke such a decision. A dry run comes first
    and writes nothing."""

    org: str
    namespace: str
    # `same`: `entity` and `other` are one entity; `different`: `entity` leaves the
    # cluster of `other`; `not_entity`: `entity` is hidden from every read; `revoke`: a
    # decision in force is undone, named by `decision_id` or by its names.
    decision: Literal["same", "different", "not_entity", "revoke"]
    # The first name, as stored or as written (it is canonicalised); or an entity address
    # (`entity:<kind>/<key>`), with `other` one of the same kind. Bounded by the longest
    # entity address; a name past its own bound is refused with `name_invalid`.
    entity: str = Field("", max_length=ENTITY_ADDRESS_CHARS_MAX)
    # The second name or entity address of `same` and `different`, and of a revoke by
    # names or addresses.
    other: str = Field("", max_length=ENTITY_ADDRESS_CHARS_MAX)
    # `same` only: which name the cluster shows, `entity` or `other` (default `other`); on
    # a name-only mention and a record, the record.
    keep: str | None = None
    # `revoke` only: the decision to revoke, in place of its names.
    decision_id: str | None = None
    # Why, 1 to 512 characters; required with `dry_run: false`.
    reason: str = Field("", max_length=512)
    # Preview what the decision changes and write nothing (default); send false to record
    # it.
    dry_run: bool = True
    # Record a `same` on two names that look like different identifiers (digit runs,
    # file paths, URLs, error names), which `identifier_mismatch` refuses without it. Not
    # read for entity addresses.
    allow_identifier_mismatch: bool = False
    # Decide on a name no write has stored yet (a directory sync). Not read for entity
    # addresses.
    allow_unknown: bool = False


class EntityDecideOutput(AudienceEcho):
    # The `dry_run` of the request, echoed: read `applied` with it.
    dry_run: bool
    # The decision: null on a dry run of one the commit would create; the existing one's
    # on a repeat and on a dry run of one already in force; the revoked one's on a revoke.
    decision_id: str | None = None
    # True when this call wrote: false on a dry run and on a repeat.
    applied: bool = False
    # What to do next, in words.
    next: str = ""
    # Whether each name has stored rows.
    known: Annotated[dict[str, bool], CONTENT] = Field(default_factory=dict)
    # The decision in force on a repeat and on a dry run of one already in force, the
    # latest revoked one on a repeated revoke, the one written on a commit.
    decision: DecisionView | None = None
    # The cluster of `entity` before the decision (of the revoked decision's first name
    # on a revoke).
    cluster_before: ClusterView | None = None
    # The same cluster as reads answer it once the decision is in force (or revoked).
    cluster_after: ClusterView | None = None
    # Triple and row counts per name of the two clusters; null when named in
    # `preview_incomplete`, and on a repeat (`applied: false` with a `decision`), which
    # reads no count.
    facts_by_name: dict[str, FactCounts] | None = None
    # Values of single-valued relations that stop being current, at most 20.
    facts_no_longer_current: list[NoLongerCurrent] = Field(default_factory=list)
    # How many values stop being current; null when named in `preview_incomplete`,
    # never 0 then.
    facts_no_longer_current_total: int | None = None
    # Served memory rows stored under one name of the pair while their text names only the
    # other, which a separation cannot reach; 0 when the decision separates no two names,
    # null when named in `preview_incomplete`. Only a `different` or a revoked `same`
    # separates; search's entity filter still matches these rows.
    rows_not_separated: int | None = None
    # Each entity type of the two clusters the decision joins (a `same` or a revoked
    # `different`) and the names of that type when their types differ; null when they
    # agree, when it joins none, on a repeat, or when named in `preview_incomplete`.
    type_conflict: Annotated[dict[str, list[str]] | None, CONTENT] = None
    # The name preview's counts not answered: the slice ended before them, their read
    # failed, or it passed its cap; each named field is null. An address preview's unread
    # mentions are named in `degraded`, not here.
    preview_incomplete: list[PreviewCount] = Field(default_factory=list)
    # What to read before committing: names that look like different identifiers, a name
    # with no stored rows, two entity types, or clusters too large to read whole; with
    # entity addresses, a name-only flag sent that addresses do not read.
    warnings: list[
        Literal[
            "identifier_mismatch",
            "unknown_name",
            "type_conflict",
            "identity_capped",
            "allow_unknown_ignored",
            "allow_identifier_mismatch_ignored",
        ]
    ] = Field(default_factory=list)
    # The nearest stored names of each unknown name, at most 5.
    did_you_mean: Annotated[dict[str, list[str]], CONTENT] = Field(default_factory=dict)
    # With entity addresses: the decision, as `decision` is for names.
    address_decision: AddressDecisionView | None = None
    # With entity addresses: at most 50 mention links the caller can read that the
    # decision resolves differently, each before and after it; null when the read of the
    # mentions ran out of time (`degraded` names `identity: mention_preview_unread`).
    re_resolved: list[ReResolved] | None = None
    # With entity addresses: of the first 1,001 mention links the caller can read, those
    # the decision resolves differently, so a lower bound when there are that many; null
    # with `re_resolved`.
    re_resolved_total: int | None = None
    # True when the caller can read 1,001 mention links or more: more may follow; false
    # when `re_resolved` is null. A link the caller cannot read moves neither it nor the
    # total.
    re_resolved_capped: bool = False


class EntityView(BaseModel):
    # The asked name, canonicalised.
    name: str
    # The name its cluster is shown under.
    display_name: Annotated[str, CONTENT]
    # Whether the name has stored rows; false with empty members for a name never seen,
    # null with null members when identity could not be read (the name as written).
    known: bool | None = None
    # The `not_entity` that hides the asked name; null when it is not hidden.
    hidden: HiddenRef | None = None
    # The cluster's entity type, from the type votes of its names; empty when none.
    entity_type: str = ""
    # The asked name's graph degree.
    degree: int = 0
    # At most 50: the asked name first, then by graph degree. Hidden names are listed.
    # Null when identity could not be read.
    members: list[ClusterMember] | None = None
    # How many stored names the cluster holds; null when identity could not be read.
    members_total: int | None = None


class NameMember(BaseModel):
    name: Annotated[str, CONTENT]
    hidden: bool = False


class NameMatch(BaseModel):
    # A stored name the prefix matches: the whole name, or a path segment or word of it.
    name: Annotated[str, CONTENT]
    # The name its cluster is shown under.
    display_name: Annotated[str, CONTENT]
    # Its graph degree.
    degree: int = 0
    hidden: bool = False
    # The other names of its cluster, at most 10, by graph degree; null when identity
    # could not be read or its gather was cut (`degraded` names `identity_unavailable` or
    # `identity_capped`).
    members: list[NameMember] | None = None
    # How many stored names its cluster holds; null when `members` is.
    members_total: int | None = None


class AutomaticJoin(BaseModel):
    # The joined name and the name its map row points at.
    mention: Annotated[str, CONTENT]
    canonical: Annotated[str, CONTENT]
    strategy: str
    # The strategy in words, such as "spelling variant".
    strategy_label: str
    confidence: float
    # `high` (0.97 or more), `medium` (0.9 or more) or `low`.
    confidence_band: ConfidenceBand
    # When the join's map row was written.
    created_at: datetime | None = None
    # The newest person decision in force on the pair: a `different` that cuts the
    # mention from the star, a `same` naming both, or a `not_entity` on either. The join
    # stays in the map while it is in force.
    person_decision: PersonDecisionRef | None = None


class UpgradeSeparated(BaseModel):
    """A join the upgrade's one-time pass separated because the identifier gate refuses
    it."""

    decision_id: str
    mention: Annotated[str, CONTENT]
    # The name the mention was joined to before the pass.
    former_canonical: Annotated[str, CONTENT]
    gate_reason: str
    separated_at: datetime
    # False when a person can never join the pair: two different commits or versions.
    joinable: bool
    # The `same` in force that joins the pair again; null when none does.
    restored: PersonDecisionRef | None = None


class EntityHistoryInput(ReplyResume, PerItemInput, AudienceInput):
    """A name's cluster, the decisions people made and the automatic joins: by name
    (`entity`), by name prefix (`prefix`) or for the whole namespace; or the decisions
    and suggestions of one entity address (`entity`)."""

    org: str
    namespace: str
    # The name whose cluster, decisions and joins to list; or an entity address, whose
    # decisions and suggestions are listed and which takes only `include_revoked`, `limit`
    # and `cursor` besides.
    entity: str | None = None
    # The start of a stored name, or of a path segment or word of one, 2 to 64
    # characters, not with `entity`: lists the matching names (`matches`), and narrows
    # `decisions` and `upgrade_separated` to the ones naming a match.
    prefix: str | None = Field(None, min_length=2, max_length=64)
    # Which lists answer, `all` with `entity` and `person` without it by default:
    # `person` the decisions (send it to answer who decided something), `automatic` the
    # automatic joins and `upgrade_separated`, `all` both.
    decided_by: Literal["person", "automatic", "all"] | None = None
    # Only `upgrade_separated` entries of this gate reason.
    gate_reason: GateReason | None = None
    # Leave out `upgrade_separated` entries a person's `same` joined again.
    exclude_restored: bool = False
    # Leave out automatic joins a person decision in force applies to.
    exclude_decided: bool = False
    # List revoked decisions too.
    include_revoked: bool = True
    # Answer that one list, not with `entity`: `decisions`, `automatic_joins` (not with
    # `prefix`), `upgrade_separated`, or `matches` (needs `prefix`, takes no
    # `decided_by`).
    only: Literal["decisions", "automatic_joins", "upgrade_separated", "matches"] | None = None
    # At most this many entries per list.
    limit: int = Field(50, ge=1, le=200)
    # The `next_cursor` of the previous page, sent with the same filters.
    cursor: str | None = None


class EntityHistoryOutput(AudienceEcho):
    # With `entity`: the name's cluster.
    entity: EntityView | None = None
    # With `prefix`: up to 20 stored names, whole-name matches first, then by graph
    # degree. Null with a cursor or another `only`.
    matches: list[NameMatch] | None = None
    # Person decisions, newest first with `entity`, else by name.
    decisions: list[DecisionView] = Field(default_factory=list)
    # Automatic joins, lowest confidence first; null when not listed (`decided_by`,
    # `only`, `prefix`), and with `entity` when identity could not be read.
    automatic_joins: list[AutomaticJoin] | None = None
    # True when the joins listed cover only the namespace's first 100,000 map rows by name.
    automatic_joins_capped: bool = False
    # The joins the upgrade separated; null when not listed.
    upgrade_separated: list[UpgradeSeparated] | None = None
    # `upgrade_separated` entries per gate reason under every filter but `gate_reason`.
    upgrade_separated_counts: dict[str, int] | None = None
    # With an entity address: its decisions, newest first.
    address_decisions: list[AddressDecisionView] | None = None
    # With an entity address, on the first page: the suggestions naming it, for a namespace
    # admin only; null when the admin check cannot be read, which `degraded` names.
    address_suggestions: list[SuggestedPair] | None = None
    # Continues each list that has more, sent with the same filters; null when none has,
    # and with `entity` when identity could not be read, where a continuation answers 503
    # `identity_unavailable` and the same cursor resumes later.
    next_cursor: str | None = None
