"""Wire models of a source card: the admin description and tags of a document source or a
repository document set (`knowledge.source.add`, `.update`, `.list`, `.inspect` and
`code.repo.set_documents`; docs/features/knowledge.md, Source cards), and the catalogue's
card of each source (`knowledge.catalog`; docs/features/knowledge.md, Catalogue)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime
from typing import Annotated, Any, Literal, get_args

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    StringConstraints,
    model_serializer,
)

from server.core.content_tag import CONTENT
from server.core.naming import NAMESPACE_MAX_LEN
from server.core.read_envelope import AudienceEcho, AudienceInput, Envelope, NextCall
from server.knowledge.api.models_source_progress import KnowledgeSourceProgress
from server.knowledge.domain.catalog_card import (
    COST_WINDOW_DAYS,
    DESCRIPTION_MAX,
    EXAMPLES_MAX,
    ITEM_CARD_ENTRIES_MAX,
    ITEM_DESCRIPTION_MAX,
    ITEM_KEY_MAX,
    ITEM_KEY_RE,
    REPO_ITEM_KEY_RE,
    TAG_CHARS_MAX,
    TAGS_MAX,
    CardExample,
    CardState,
    CardType,
    ProbeOutcome,
    SourceAuthority,
    hidden_char,
)
from server.knowledge.domain.catalog_fill import MAX_CURSOR_CHARS
from server.knowledge.domain.lifecycle import PREFERRED_MAX
from server.knowledge.domain.modes import ClockState, DeletionAction, QualityTier, RungName
from server.knowledge.domain.source_contract import OutsideBodies
from server.live.domain.model import CredentialMode, ProbeState
from server.operations.arguments import PerItemInput
from server.operations.reply_shape import ReplyChars


def _key(key: str, shape: re.Pattern[str], form: str) -> str:
    """An item key of its shape. It is stored and answered as sent, so it holds no character
    a reader cannot see: the lint reads only the texts."""
    if not shape.fullmatch(key):
        raise ValueError(f"an item key is {form}, its id holding no space")
    if hidden := hidden_char(key, prose=False):
        raise ValueError(
            f"an item key holds no control character or character that renders as nothing "
            f"({hidden})"
        )
    return key


CardTag = Annotated[str, StringConstraints(min_length=3, max_length=TAG_CHARS_MAX)]
# The shape is checked after the bounds, not as a schema pattern: a pattern on a map's key
# turns the map's schema into pattern properties, which the SDKs' types do not take.
ItemKey = Annotated[
    str,
    StringConstraints(min_length=3, max_length=ITEM_KEY_MAX),
    AfterValidator(lambda key: _key(key, ITEM_KEY_RE, "<type>:<id>")),
]
RepoItemKey = Annotated[
    str,
    StringConstraints(min_length=3, max_length=ITEM_KEY_MAX),
    AfterValidator(lambda key: _key(key, REPO_ITEM_KEY_RE, "path:<directory>")),
]
ItemText = Annotated[str, StringConstraints(max_length=ITEM_DESCRIPTION_MAX)]
NamespaceName = Annotated[str, StringConstraints(min_length=1, max_length=NAMESPACE_MAX_LEN)]
FilterName = Annotated[str, StringConstraints(min_length=1, max_length=64)]


class CardLintFinding(BaseModel):
    # A lint rule, such as agent_phrase or missing_date_meaning.
    rule: str
    # refuse: the text is not saved, or not served once stored; advise: saved as it is.
    action: Literal["refuse", "advise"]
    # The field: description, item_descriptions.<key>, tags[<i>] or item_tags.<key>[<i>].
    field: str
    # The matched word, phrase, prefix or host; never the whole text.
    detail: Annotated[str, CONTENT]


class CardLifecycle(BaseModel):
    # archived from the date an admin set (UTC) on; current before it and with no date.
    status: Literal["current", "archived"] = "current"
    # The date the source is archived from; null when none is set.
    archived_on: date | None = None
    # The sources that replace it, as namespace/name, only those the caller reaches.
    preferred: list[str] = Field(default_factory=list)
    _named: tuple[str, ...] = PrivateAttr(default=())

    @classmethod
    def of_card(
        cls,
        status: Literal["current", "archived"],
        archived_on: date,
        preferred: list[str],
        named: Sequence[str],
    ) -> CardLifecycle:
        """The lifecycle a card row holds, serving the replacements the caller reaches in
        `preferred` and keeping every one the row names in `named`."""
        out = cls(status=status, archived_on=archived_on, preferred=preferred)
        out._named = tuple(named)
        return out

    @property
    def named(self) -> tuple[str, ...]:
        """Every replacement the card row names, the caller's reach aside: with
        `archived_on`, what an edit of the card changes of its lifecycle. Never served."""
        return self._named


class SourceCardSummary(BaseModel):
    # The admin's description; None when none is set or a refusing finding holds now.
    description: Annotated[str | None, CONTENT] = None
    # The admin's tags of the source.
    tags: list[str] = Field(default_factory=list)
    # Item descriptions by item key; inspect, to a namespace admin only.
    item_descriptions: Annotated[dict[str, str] | None, CONTENT] = None
    # Item tags by item key; inspect, to a namespace admin only.
    item_tags: dict[str, list[str]] | None = None
    # Findings on the stored card, and this call's advice; to a namespace admin only. A
    # list names the description's and the examples' alone; inspect and a card write add
    # the item descriptions'.
    card_lint: list[CardLintFinding] | None = None
    # The admin's grade of the source: primary, authoritative, corroborating or unrated.
    authority: SourceAuthority = "unrated"
    # Whether some of the source's copies may not carry the card's tags yet: a card edit
    # reaches every copy over the next governance passes. Any card edit sets it, one that
    # changes no tag too, until a pass has scanned the copies again. A list and
    # inspect answer it for a source shown to every reader of its namespace; None for a
    # mirrored source, in a card write's answer and when it could not be read.
    tags_pending: bool | None = None
    # Questions the source answers, which the catalogue runs as a plain reader of the
    # namespace on a change and daily; one a refusing lint finding holds now is left out.
    examples: list[CardExample] = Field(default_factory=list)
    # The source's archive; null when no archive date is set.
    lifecycle: CardLifecycle | None = None
    # Of a table or push source: the id of the namespace's webhook that takes the source's
    # erasure notices, '' for none; to a namespace admin only, null for anyone else.
    owner_webhook: str | None = None
    # Whether the source's documents are produced from Loom reads: each entry it stores
    # declares what it came from (`labels` or `derived_from_run`).
    derived: bool = False


# The card fields of `knowledge.source.add` and `.update`: None keeps a field.
CardDescriptionField = Annotated[
    str | None,
    Field(
        max_length=DESCRIPTION_MAX,
        description="What the source holds, what its dates mean and where it stops, at most "
        "500 characters; '' clears it and null keeps it.",
    ),
]
CardTagsField = Annotated[
    list[CardTag] | None,
    Field(
        max_length=TAGS_MAX,
        description="The admin's tags of the source, at most 8, each <prefix>:<value>; [] "
        "clears them and null keeps them.",
    ),
]
ItemDescriptionsField = Annotated[
    dict[ItemKey, ItemText] | None,
    Field(
        max_length=ITEM_CARD_ENTRIES_MAX,
        fail_fast=True,
        description="Item descriptions by item key such as channel:<id>, each at most 300 "
        "characters; '' removes one and null keeps all.",
    ),
]
ItemTagsField = Annotated[
    dict[ItemKey, Annotated[list[CardTag], Field(max_length=TAGS_MAX)]] | None,
    Field(
        max_length=ITEM_CARD_ENTRIES_MAX,
        fail_fast=True,
        description="An item's tags by item key such as channel:<id>, at most 8 each; [] "
        "removes an item's and null keeps all.",
    ),
]
ExamplesField = Annotated[
    list[CardExample] | None,
    Field(
        max_length=EXAMPLES_MAX,
        fail_fast=True,
        description="Questions the source answers, at most 5, each run as a plain reader of "
        "the namespace on a change and daily; [] clears them and null keeps them.",
    ),
]
AuthorityField = Annotated[
    SourceAuthority | None,
    Field(
        description="How far readers may rely on the source: primary, authoritative, "
        "corroborating or unrated (the default); null keeps it.",
    ),
]
ArchivedOnField = Annotated[
    date | Literal[""] | None,
    Field(
        description="The date the source is archived from: searches label its hits "
        "archived and name its replacements; '' clears it and null keeps it. Sync continues.",
    ),
]
PreferredSourcesField = Annotated[
    list[Annotated[str, StringConstraints(min_length=1, max_length=200)]] | None,
    Field(
        max_length=PREFERRED_MAX,
        description="The sources that replace this one, at most 8: a bare name, or this "
        "namespace's namespace/name, must be an active source of this namespace, an entry "
        "of another namespace is not checked; [] clears them and null keeps them. Readers "
        "see only those they can reach.",
    ),
]


# ---- knowledge.catalog

CATALOG_NAMESPACES_MAX = 20  # not a setting: the op's wire contract
CATALOG_SOURCES_MAX = 200  # not a setting: the op's wire contract
CATALOG_KINDS_MAX = 20  # not a setting: the op's wire contract
# Every optional part of a card a request can name in `fields`, declared whole so a later
# change adds no value an older replica refuses. A part this build does not fill answers
# its default; `mode` covers `quality_tier`.
CatalogField = Literal[
    "items",
    "mode",
    "capabilities",
    "clocks",
    "data_sets",
    "card_lint",
    "lifecycle",
    "pending_notice",
    "rate",
    "cost_30d",
    "contract",
    "progress",
    "probe",
    "mode_advice",
]
CATALOG_FIELDS: tuple[CatalogField, ...] = get_args(CatalogField)


class WordView(BaseModel):
    # Whether the source's reader declares the capability word.
    declared: bool
    # Whether a live qualification report of the source's current spec proves it, or for
    # a native kind its release.
    proven: bool
    # When the proving report ran; null while unproven and for a native kind's word.
    proven_at: datetime | None = None
    # Why it is unproven (no_report, unreadable, other_digest, not_claimed, live_pending,
    # no_release_proof, failed:<rule>), or partial when it holds with a limit; '' otherwise,
    # and always '' for a caller who is no admin of the namespace.
    reason: str = ""
    # On a proven person_listing only, to every caller: whether each person's listing
    # holds every item that person can open, so an item missing from it may be read as
    # not open to them; null on every other word.
    enumeration_complete: bool | None = None


class RungView(BaseModel):
    # A rung of the mode ladder: none, live, cache, rolling, index (delegated is reserved).
    name: RungName
    # rolling(N): the window in days; null with no bound.
    days: int | None = None
    # cache(ttl): the TTL in seconds; null with no bound.
    ttl_s: int | None = None


class ModeView(BaseModel):
    # The rung the source is read at: the lowest of the three ceilings it can prove.
    computed: RungView
    # The highest rung the source's proven capability words allow.
    capability_ceiling: RungView
    # The highest rung the upstream's terms allow.
    terms_ceiling: RungView
    # The rung a namespace admin chose; null for none.
    admin_choice: RungView | None = None
    # The unproven capability words of the cheapest way one rung above the capability
    # ceiling.
    missing: list[str] = Field(default_factory=list)


class ClockView(BaseModel):
    # When the clock's evidence was last seen; null when it could not be read or the clock
    # does not apply.
    at: datetime | None = None
    # Seconds the clock may lag before its state changes.
    bound_s: int
    # current, behind, withheld (its copies are not served past the bound) or
    # not_applicable, judged when read from `at` and `bound_s`.
    state: ClockState


class ClocksView(BaseModel):
    # How current the copies' content is: the last complete turn. Of a mirrored source,
    # every caller reads one from the last sync.
    content: ClockView | None = None
    # How current a mirrored source's access lists are: its last complete listing. Of a
    # mirrored source, only its admins read this clock, with a null time.
    permissions: ClockView | None = None
    # How current the reach of shared links is; no source reads it yet.
    discoverability: ClockView | None = None
    # How soon an upstream deletion leaves the copies: the last complete listing. Of a
    # mirrored source, only its admins read this clock, with a null time.
    deletion: ClockView | None = None


class DataSetView(BaseModel):
    # The data set: `documents` for a source whose spec declares none.
    name: str
    # Its mode.
    mode: ModeView


class LagBoundsView(BaseModel):
    # Seconds each clock may lag before its state changes: the tighter of the spec's (or
    # the deployment's) bound and a namespace admin's, the deletion bound cut to
    # `knowledge_source_deletion_lag_max_seconds`.
    content_s: int
    permissions_s: int
    discoverability_s: int
    deletion_s: int


class TermsView(BaseModel):
    # What the upstream's terms let Loom keep, the stricter of the spec's and a namespace
    # admin's: allowed, bounded (copies kept bounded_days) or forbidden.
    storage: str
    # bounded only: the days a copy is kept; null otherwise.
    bounded_days: int | None = None
    # Why, as the spec or the admin wrote it; '' when a card's lint refuses it now.
    note: Annotated[str, CONTENT] = ""
    # Whether a mail source may store the bodies of messages from senders outside the
    # org's verified domains: allow or deny; null when the terms do not say, which stores
    # none.
    outside_bodies: OutsideBodies | None = None


class QualificationView(BaseModel):
    # The stored report's stage: offline or live; only a live report proves a word.
    stage: str
    # The upstream API version the report ran against; '' when unknown.
    api_version: str = ""
    # When the report ran.
    ran_at: datetime
    # Whether a qualification run lost a word an earlier run proved under the same spec:
    # set until a later run proves each lost word again.
    requalify: bool = False


class LinkPatternView(BaseModel):
    # The link template the spec declares, with one {id}: a link it matches names the
    # document whose upstream id stands where {id} is.
    pattern: str
    # Whether the harness's check of it on the spec's recorded fixtures passed under the
    # spec's digest; only then does a link resolve through it.
    proven: bool
    # When the report that holds the passed check ran; null while unproven.
    proven_at: datetime | None = None
    # Why the check failed, the rule and the fixture file, as
    # `link_pattern:no_match (fixture e0/page-2.json)`; '' when it passed or has not run.
    reason: str = ""


class RevisionView(BaseModel):
    # The SHA-256 of the revision of the spec a namespace admin asked to qualify, mounted
    # beside the assigned spec.
    spec_digest: str
    # When the qualification was asked for.
    requested_at: datetime
    # Each capability word as the revision's report holds it; nothing proven before it.
    words: dict[str, WordView] = Field(default_factory=dict)
    # The revision's link pattern and its check; null when it declares none.
    link_pattern: LinkPatternView | None = None
    # The revision's qualification report; null before one is stored.
    qualification: QualificationView | None = None
    # Whether knowledge.source.worker_assign with this digest would pass now.
    approvable: bool = False
    # Why it would not: revision_unqualified, link_pattern_failed or rung_unproven; ''
    # when approvable.
    refusal: str = ""


class ContractView(BaseModel):
    # The contract's format.
    version: Literal[2] = 2
    # native (Loom's own reader) or worker (an MCP source worker's).
    engine: str
    # The digest of the spec the worker source is assigned, to a namespace admin; '' for
    # anyone else and a native kind.
    spec_digest: str = ""
    # Each capability word's state, as the card's `capabilities`.
    words: dict[str, WordView] = Field(default_factory=dict)
    lag_bounds: LagBoundsView
    terms: TermsView
    # service, connected, obo or none.
    credential_mode: str
    # Each data set and its mode: the rung it is read at, its ceilings and the rung a
    # namespace admin chose.
    data_sets: list[DataSetView] = Field(default_factory=list)
    # What reads do once the deletion clock is past its bound: flag shows the clock behind,
    # withhold leaves the source's documents out. Always withhold for a mirrored source or
    # a worker copy.
    deletion_lag_action: DeletionAction = "flag"
    # The stored qualification report of the assigned spec, to a namespace admin; null for
    # anyone else, a native kind, and before a report is stored.
    qualification: QualificationView | None = None
    # When a namespace admin asked for a qualification that no turn claimed since has
    # reported on: it runs at the worker's next turn. Null when none waits, and for anyone
    # but a namespace admin.
    qualify_requested_at: datetime | None = None
    # The link pattern the assigned spec declares and its fixture check; null when it
    # declares none.
    link_pattern: LinkPatternView | None = None
    # The revision of the spec a namespace admin asked to qualify, to a namespace admin;
    # null for anyone else and when none waits for approval.
    revision: RevisionView | None = None


class CatalogItem(BaseModel):
    # The item's key, such as channel:<id> or folder:<id>.
    key: str
    # Its name as the source reads it.
    name: str
    # full, or name_only for a namespace admin whom a mirrored item's access lists do not
    # admit: its name, confirmation, follow state and listing state, nothing counted.
    visibility: Literal["full", "name_only"]
    # How the source follows it, such as ok or not_in_channel for a chat channel; '' for
    # none.
    follow_state: str = ""
    # confirmed, or pending_notice while a channel waits for its notice.
    confirmation: str = ""
    # A mirrored item's access listing: fresh, stale or unknown, judged when read; '' for
    # an item shown to every reader.
    listing_state: str = ""
    # The admin's description of the item; null when none is set, a refusing lint finding
    # holds now, or the item is name_only.
    description: Annotated[str | None, CONTENT] = None
    # The admin's tags of the item, then for a chat channel the channel:<name> facet its
    # copies carry, which knowledge.search filters by; [] when name_only.
    tags: list[str] = Field(default_factory=list)
    # Its copies the caller may read; null when name_only, when they were not counted, or
    # for an item no copy's address names, such as a folder, whose copies count on the
    # card alone.
    documents: int | None = None
    # The oldest date of those copies; null when name_only or not counted.
    oldest_at: datetime | None = None
    # The newest date of those copies; null when name_only or not counted.
    newest_at: datetime | None = None
    # current or behind (past the source's content bound), judged when read; null when
    # name_only.
    content_state: str | None = None


class PendingItem(BaseModel):
    # The namespace of the source.
    namespace: str
    # The source's name.
    source: str
    # The channel's item key, channel:<id>.
    item_key: str
    # Its name as the source reads it.
    name: str
    # Whether only admins see it: its source's copies are kept from other readers, or its
    # source reads private channels.
    private: bool = False
    # When it began to wait for its notice; null when that was not recorded.
    pending_since: datetime | None = None
    # Seconds it has waited, judged when read; null when its start was not recorded.
    age_s: int | None = None


class ExampleResult(BaseModel):
    # The example's place in the list the card shows, from 0.
    example: int
    # ok (its answer shows the expected property), no_hit (it does not, which flags the
    # card) or unknown (the probe could not run it, which flags nothing).
    outcome: ProbeOutcome
    # Why it is no_hit: `min_hits` (fewer hits than the property asks), `from_source` (too
    # few from this source), `contains` (no counted hit holds the text) or
    # `call_refused:<CODE>` (the read was refused with that error code); '' on a no_hit an
    # earlier build recorded. Why it is unknown: an error's kind, or `partial` for a read
    # that missed while it noted a part it could not read. '' for ok.
    reason: str = ""
    # The card's place, from 1, among the catalogue hits a search for the question as a
    # plain reader answers; 0 when it is not in the first 10; null when that search did not
    # rank every card (it failed, or served only the cards the question names), or for a
    # probe that ran before the place was recorded.
    card_rank: int | None = None


class ProbeView(BaseModel):
    # When the probe ran.
    ran_at: datetime
    # Whether it flags the card: an example failed, or `missing_fields` names one.
    failing: bool
    # Each example's outcome, in the card's order.
    examples: list[ExampleResult] = Field(default_factory=list)
    # The share of examples with a `card_rank` whose card ranked first, to three places;
    # null when none has one.
    hit_at_1: float | None = None


class KnowledgeSourceRate(BaseModel):
    """A source's upstream budget as the budget store holds it, shown to namespace admins:
    on `knowledge.source.list` entries, `knowledge.source.inspect` and the catalogue
    card. A connected source's budget is its account connection's: only an admin who owns
    the source reads it, on the list and inspect."""

    # ok, throttled (rate-limit answers in the last 24 hours), paused or unknown (no
    # budget recorded yet).
    state: Literal["ok", "throttled", "paused", "unknown"] = "unknown"
    # Requests a second declared for the source's calls, the lowest over its method
    # classes: an admin's rate_budget, else the upstream's documented rate; null for none.
    declared_rps: float | None = None
    # Requests a second learned from the upstream's rate-limit answers, the lowest over
    # its method classes; null for none.
    learned_rps: float | None = None
    # Requests a second the budget lets out now: the declared or learned limit, else the
    # upstream's stated one, else upstream_budget_unknown_rps.
    rate_rps: float | None = None
    # When the budget lets the next request out, ISO UTC to the second on the store's
    # clock: the same instant on every surface. Empty when not paused.
    paused_until: str = ""
    # Rate-limit answers in the last 24 hours.
    rate_limited_24h: int = Field(default=0, ge=0)


class CostView(BaseModel):
    """A source's spend over the window, from the ledger rows booked to it, shown to
    namespace admins on the catalogue card."""

    # Dollars its embedding calls cost.
    embedding_usd: float = Field(..., ge=0)
    # Dollars its model calls cost: extracting decisions and other records.
    extraction_usd: float = Field(..., ge=0)
    # Whether the spend counts every copy: true for a source shown to every reader of its
    # namespace, false for a mirrored source, whose copies' spend no card reads.
    includes_mirrors: bool
    # The days summed.
    window_days: int = COST_WINDOW_DAYS


class LiveParamView(BaseModel):
    """One parameter of a live operation, as its approved spec declares it."""

    name: str
    # string, int, float, bool, datetime, duration, enum, array_string or array_int.
    type: str
    required: bool = False
    # An enum's allowed values.
    values: list[str] = Field(default_factory=list)
    # On the first datetime of a pair: the widest span between the two, in seconds.
    max_range_s: float | None = None
    # The other datetime of a range.
    pair: str | None = None
    # The approved spec's text for it.
    description: Annotated[str, CONTENT] = ""


class LiveOperationView(BaseModel):
    """The catalogue's view of an approved live operation, with an example `live.query` call."""

    id: str
    # `<namespace>/<source>/<operation>`: what a call names.
    address: str
    # query, get, status or search.
    kind: str
    title: str
    description: Annotated[str, CONTENT] = ""
    params: list[LiveParamView] = Field(default_factory=list)
    # The (name, type) of each column it answers, in order.
    columns: list[tuple[str, str]] = Field(default_factory=list)
    # What its last golden-parameter probe found: ok, failing or unknown.
    probe_state: ProbeState = "unknown"
    # When the last probe ran; null before the first.
    probed_at: datetime | None = None
    # Why the last probe failed; "" when it passed or none ran.
    probe_reason: str = ""
    # Whose credential a call is sent with: the operation's own mode, else the source's.
    credential_mode: CredentialMode = "service"
    # A `live.query` call with the spec's golden parameters, which can be sent unchanged.
    example: NextCall


class LiveCardView(BaseModel):
    """What a live source's card adds: its operations and the schema cards of its tables."""

    source_name: str
    # The engine that reads it, such as clickhouse.
    engine: str
    # The approved spec's digest.
    active_spec: str
    # The approved operations the caller's role and subject admit; under an audience that
    # narrows the read, those the audience may call.
    operations: list[LiveOperationView] = Field(default_factory=list)
    # The addresses of its allowed tables' schema cards (`live-card:<source>:<db.table>`).
    schema_cards: list[str] = Field(default_factory=list)
    # Whether it runs ad hoc SQL.
    ad_hoc_sql: bool = False


class CompositeCardView(BaseModel):
    """What an approved composite read's card adds: its parameters, its parts and a call."""

    # The approved version's digest.
    digest: str
    # The JSON Schema of a call's `params`.
    params: dict[str, Any] = Field(default_factory=dict)
    # A call of it: {"op": "<namespace>/composite/<name>", "params": {...}}, which
    # live.query takes as one of its calls.
    example: dict[str, Any] = Field(default_factory=dict)
    # Its parts in order, each {"id", "kind"}.
    parts: list[dict[str, str]] = Field(default_factory=list)


class ModeMove(BaseModel):
    # The data set to move.
    data_set: str
    # The rung it is read at now.
    current: RungView
    # The rung advised: knowledge.source.update takes it unchanged as the data set's value
    # in `modes`, or a rolling rung's days as `kind_options.rolling_days` on a source
    # whose mode is its rolling window.
    to: RungView
    # Why, as codes: reads_high, latency_over_share, rate_limited, repeats, reads_low,
    # cost_high, and capped_by_terms or capped_by_capability when a ceiling cut the move.
    reasons: list[str] = Field(default_factory=list)
    # The figures the advice read, by name, such as live_calls_per_day or sync_cost_usd;
    # null for anyone but a namespace admin, and where the card's counts are withheld
    # (`counts_withheld`).
    signals: dict[str, float] | None = None
    # Whether the caller holds the namespace's admin grant, the check knowledge.source.update
    # makes.
    applicable: bool = False


class ModeAdvice(BaseModel):
    # When the figures were read.
    computed_at: datetime
    # The days the figures cover.
    window_days: int
    # At most one move per data set.
    moves: list[ModeMove] = Field(default_factory=list)


class CatalogCard(BaseModel):
    # source, repository_set, registration or composite.
    type: CardType = "source"
    # The source's name, unique in its namespace.
    name: str
    # The namespace that registers the source.
    namespace: str
    # The source's kind, such as slack, gdrive or an MCP worker's source kind.
    kind: str
    # native (Loom's own reader) or worker (an MCP source worker's).
    engine: Literal["native", "worker"]
    # The admin's grade of how far readers may rely on the source: primary,
    # authoritative, corroborating or unrated.
    authority: SourceAuthority = "unrated"
    # What kind of owner the copies have: namespace, person or worker; never who.
    owner: Literal["namespace", "person", "worker"]
    # How current the source's copy is: current, behind, not_syncing, paused or unknown,
    # as a read's coverage names it; failed for a live registration that serves while one
    # of its operations failed its scheduled probe three times in a row.
    state: CardState
    # The admin's description; null when none is set or a refusing lint finding holds now.
    description: Annotated[str | None, CONTENT] = None
    # The admin's tags of the source.
    tags: list[str] = Field(default_factory=list)
    # What a hit's date means: updated.
    date_kind: str = "updated"
    # The source's copies the caller may read; null where none may be counted, where they
    # were not counted, and where they are withheld (`counts_withheld`).
    documents: int | None = None
    # True where your labels may hide a document of the namespace, or could not be read,
    # for a source whose copies live in the namespace, which are counted whole, a hidden
    # one's included, and the request fills a part that reads such a figure (`items` or
    # `mode_advice`, both filled by default, `progress`, or `cost_30d` to a namespace
    # admin): `documents`, each
    # item's `documents`, `oldest_at` and `newest_at`, and `cost_30d` are null, `progress`
    # names no figure, as knowledge.source.list answers, and `mode_advice` carries no
    # `signals` and no move that reads the spend or the reads of the copies. Left out when
    # false.
    counts_withheld: bool = False
    # The tag prefixes the source's copies carry, the facets a search filters on, such as
    # created: and author:; [] for a worker source.
    facet_prefixes: list[str] = Field(default_factory=list)
    # How the source is read: its lowest data set's mode, so a card never shows more than
    # every data set is read at; null when `fields` leaves `mode` out.
    mode: ModeView | None = None
    # The source's quality tier, from its computed mode; null when `fields` leaves `mode`
    # out or no tier applies.
    quality_tier: QualityTier | None = None
    # Each capability word's state; {} when `fields` leaves it out.
    capabilities: dict[str, WordView] = Field(default_factory=dict)
    # The four clocks; null when `fields` leaves them out or none was computed yet.
    clocks: ClocksView | None = None
    # The source's data sets and their modes; [] when `fields` leaves them out.
    data_sets: list[DataSetView] = Field(default_factory=list)
    # The source's contract, as knowledge.source.list and .inspect answer it; null unless
    # `fields` names it, and when the source's card could not be read.
    contract: ContractView | None = None
    # The items the caller may see, described ones first; [] when `include_items` is
    # false or `fields` leaves `items` out. A follow-mode chat source lists the followed
    # channels a description names and leaves the others out; its `summary` line counts
    # every followed channel the caller may see. A request whose `sources` names that
    # source alone lists them all and has no line.
    items: list[CatalogItem] = Field(default_factory=list)
    # The channels waiting for their notice, the longest waiting first: a public one to
    # every reader, a private one to admins only; [] when `fields` leaves `pending_notice`
    # out.
    pending_notice: list[PendingItem] = Field(default_factory=list)
    # Whether some copies may not carry the card's tags yet; null for a mirrored source or
    # when it could not be read.
    tags_pending: bool | None = None
    # Whether the source is archived, from when and what replaces it; null when `fields`
    # leaves `lifecycle` out.
    lifecycle: CardLifecycle | None = None
    # Findings on the stored card, to a namespace admin who asked with `lint`.
    card_lint: list[CardLintFinding] | None = None
    # Questions the source answers, as the card stores them, less one a refusing lint
    # finding holds now; [] when `fields` leaves `probe` out.
    examples: list[CardExample] = Field(default_factory=list)
    # The last run of the examples, each as a plain reader of the namespace; null before
    # the examples shown first ran or when `fields` leaves `probe` out.
    probe: ProbeView | None = None
    # Fields the examples rely on that the source's last complete listing did not
    # provide, which flag the card; [] before a complete listing was read, for a mirrored
    # source, or when `fields` leaves `probe` out.
    missing_fields: list[str] = Field(default_factory=list)
    # The source's upstream budget, to a namespace admin; null for anyone else, for a
    # connected source, when `fields` leaves `rate` out, or when the budget store did not
    # answer.
    rate: KnowledgeSourceRate | None = None
    # The source's spend over the last 30 days, to a namespace admin; null for anyone
    # else, when `fields` leaves `cost_30d` out, when the ledger did not answer, or where
    # the card's counts are withheld (`counts_withheld`): it books every copy's writes.
    cost_30d: CostView | None = None
    # A live source's operations and schema cards; null for every other card.
    live: LiveCardView | None = None
    # An approved composite read's parameters, parts and call; null for every other card.
    composite: CompositeCardView | None = None
    # Advice to move a data set's mode, computed each day from its reads, live legs and
    # spend over a window; null when no move holds now or when `fields` leaves
    # `mode_advice` out.
    mode_advice: ModeAdvice | None = None
    # How far the source's current listing has come, as the reader may see it
    # (`knowledge.source.list` `progress`); null unless `fields` names `progress`, and when
    # the sync state was not read.
    progress: KnowledgeSourceProgress | None = None
    # True on the header of a card an earlier page served (the fields that name it, every
    # other at its default), carrying this page's items or waiting channels of it; left
    # out when false.
    continued: bool = False

    @model_serializer(mode="wrap")
    def _flags_when_set(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        out: dict[str, Any] = handler(self)
        if not self.continued:
            out.pop("continued", None)
        if not self.counts_withheld:
            out.pop("counts_withheld", None)
        return out


class KnowledgeCatalogInput(ReplyChars, PerItemInput, AudienceInput):
    """Each source's card in the namespaces you read: what it holds, its items, how it is
    read and how current it is, then the repository and pushed document sets. A mirrored
    item shows only to readers its copies admit. A cut answer's `next` reads on."""

    org: str
    # The namespace to read.
    namespace: str
    # More namespaces to read, at most 20; one you cannot read is left out.
    namespaces: list[NamespaceName] = Field(default_factory=list, max_length=CATALOG_NAMESPACES_MAX)
    # Source names to keep, at most 200; [] keeps every source.
    sources: list[FilterName] = Field(default_factory=list, max_length=CATALOG_SOURCES_MAX)
    # Source kinds to keep, such as slack; [] keeps every kind.
    kinds: list[FilterName] = Field(default_factory=list, max_length=CATALOG_KINDS_MAX)
    # Optional card parts to fill; [] fills every part but `progress` and `contract`, which
    # repeats the mode, capabilities and data sets; a part left out is not read.
    fields: list[CatalogField] = Field(default_factory=list, max_length=len(CATALOG_FIELDS))
    # Whether each card lists its items; true by default.
    include_items: bool = True
    # Namespace admins only: add the stored card's lint findings to each card.
    lint: bool = False
    # The `cursor` of an earlier answer's `next`: reads on after the last entry it served.
    cursor: str | None = Field(default=None, min_length=1, max_length=MAX_CURSOR_CHARS)


class PushedSet(BaseModel):
    # The namespace whose documents carry the tag.
    namespace: str
    # The tag: a set of documents written to the namespace that no source or repository
    # wrote. A writer chose it, so it is content.
    tag: Annotated[str, CONTENT]
    # Its documents every reader of the namespace may read.
    documents: int
    # The newest date of those documents, a document's ingest time standing for the date
    # it does not record.
    newest_at: datetime


class KnowledgeCatalogOutput(Envelope, AudienceEcho):
    # One card a source, then a registration, in namespace and name order.
    sources: list[CatalogCard] = Field(default_factory=list)
    # One card a repository's document set, in namespace and name order; [] when
    # `sources` names any, `kinds` names kinds but not `repository`, or `fields` leaves
    # `items` out.
    repository_sets: list[CatalogCard] = Field(default_factory=list)
    # Each namespace's largest pushed sets, the most documents first; [] when `sources` or
    # `kinds` names any or `fields` leaves `items` out.
    pushed_sets: list[PushedSet] = Field(default_factory=list)
    # One line a source whose items are not listed one by one, such as
    # "<namespace>/<source>: follows 500 channels".
    summary: list[str] = Field(default_factory=list)
    # The call that reads on when the answer was cut; the same as `cut.next`.
    next: NextCall | None = None
