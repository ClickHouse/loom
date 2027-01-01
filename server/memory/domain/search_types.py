"""Core search value types.

SearchQuery / SearchHit / SearchTraceHit + the minimal CH client Protocol.
Kept in a leaf module so the LLM and BM25 helpers can import them without a
cycle.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol

from server.core.ch_params import any_one_of, has_one_of
from server.core.label_scope import LabelScope
from server.core.naming import target_of

if TYPE_CHECKING:
    from clickhouse_connect.driver.external import ExternalData

    from server.memory.domain.decision_filters import DecisionFilter

# The agent of a promoted row's embedding: shared rows are not agent-scoped.
SHARED_AGENT = "_shared"

# The assembler ranks by score again after the fact query and any substitutions.
TAG_DEMOTION = -1000.0

# the score components of the rows a search's anchor and recent tiers place
TIER_COMPONENTS: tuple[str, ...] = ("anchor_first", "recent_first")


class _CHClient(Protocol):
    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = ...,
        *,
        external_data: ExternalData | None = ...,
    ) -> list[dict[str, Any]]: ...


class OverlayTables(NamedTuple):
    """An overlay's documents as the gap leg sends them, external tables in the request's
    body (`server.memory.app.retrieval.gap_leg.overlay`): each document's columns but its
    vectors as one JSONEachRow line numbered `i`, and its value and key vectors as
    RowBinary rows of that number."""

    rows: bytes
    vectors: bytes
    keys: bytes


@dataclass(frozen=True)
class Overlay:
    """A namespace's revisions ClickHouse may not hold yet, as a search under the Postgres
    authority scores them (`server.memory.app.search.overlay`): the search documents the
    publication lanes will send, scored beside the fact leg and encoded once for every leg
    of the pass (`tables`), and for each key, (agent, user_id, session_id, memory_key) as
    `rows.key_in_namespace` reads it, the version through which the fact leg's rows of the
    key are replaced. Built by `gap_leg.overlay`, which encodes `tables` from `documents`."""

    documents: tuple[dict[str, Any], ...]
    replaced: Mapping[tuple[str, str, str, str], int]
    tables: OverlayTables


# The most entity names a leg binds with `hasAny`, which the bloom filter index on
# `entities` (1% false positives a name) prunes granules for: a granule passes falsely
# with probability 1 - 0.99^n, about half at 64 names. A longer set is bound with
# `arrayExists(v -> v IN names, ...)`, which builds one set where `hasAny` compares each
# element with every name, and which the index cannot use, as it would prune nothing.
SKIP_INDEX_NAMES = 64


@dataclass(frozen=True)
class TypeNames:
    """The entity names a typed search's legs bind in one namespace (`type_check`), and
    the term each column binds them in, made on its first use: cutting thousands of names
    into parameters renders every name (`ch_params.any_one_of`), and a search binds the
    same names in each of its legs."""

    names: tuple[str, ...]
    _terms: dict[str, tuple[str, dict[str, list[str]]]] = field(
        default_factory=dict, compare=False, repr=False
    )

    def term(self, column: str) -> tuple[str, dict[str, list[str]]]:
        """The term that keeps a row whose array `column` holds one of the names, and its
        parameters: `hasAny` up to `SKIP_INDEX_NAMES` names, else `arrayExists`."""
        if column not in self._terms:
            bind = has_one_of if len(self.names) <= SKIP_INDEX_NAMES else any_one_of
            self._terms[column] = bind(column, self.names, "etype")
        return self._terms[column]


@dataclass(frozen=True)
class SearchQuery:
    """Inputs to one memory.search call. Everything wire-validated
    Pydantic-side; here we treat it as a flat carrier of the
    parameters the SQL needs."""

    org: str
    namespace: str
    scope: str  # "private" | "shared"
    agent: str  # used when scope == "private"
    embedding_model: str
    query_vec: list[float]
    top_k: int
    memory_type: str | None = None
    # Internal, never on the wire: rows of any of these types, when `memory_type` is unset.
    memory_types: tuple[str, ...] = ()
    user_id: str | None = None
    run_id: str | None = None
    # Position in the run. None = no filter. `seq_window` is the neighbour radius
    # of `near_seq` (1 when that is set and this is None).
    seq: int | None = None
    seq_from: int | None = None
    seq_to: int | None = None
    near_seq: int | None = None
    seq_window: int | None = None
    # Read scope (server/identity/domain/read_scope.py): when set, only rows written
    # under this session are eligible. None = no session filter.
    session_id: str | None = None
    # Restrict to a SET of sessions (the caller's pick).
    # Empty = no restriction. Combines with session_id (AND).
    session_ids: list[str] = field(default_factory=list)
    entity_filter: list[str] = field(default_factory=list)
    # `entity_filter` by entity: the names of one cluster in the namespace's identity are
    # one group. Empty = each name is its own group.
    entity_groups: list[list[str]] = field(default_factory=list)
    # Category hard-filter. When set, the SQL adds a
    # WHERE clause restricting hits to memory_keys present in
    # loom.memory_categories for this category. Empty = no filter.
    category: str = ""
    # Tag filter — rows whose `tags` column intersects with this list
    # are eligible. Empty = no filter. Applied per-namespace in the
    # cross-namespace fan-out, so multi-workspace search honors the
    # filter uniformly across every namespace the search reads.
    tags: list[str] = field(default_factory=list)
    # Under a hard `tags` filter, a row must carry every one of them, not any one.
    tags_every: bool = False
    # Rows carrying any of these tags are not eligible, whatever `tags_soft` says.
    exclude_tags: list[str] = field(default_factory=list)
    # Internal, never on the wire: the `repo:` tags of the request's checkout, or of the
    # capture that looks for what is stored. Rows tagged only with other repositories are
    # not eligible. Empty = every repository's rows.
    repo_tags: tuple[str, ...] = ()
    # Internal, never on the wire: which private notes are eligible
    # (`record_kinds.private_where`). None = every row.
    private_tag: str | None = None
    # Soft-metadata ranking. When *_soft is set, the corresponding filter
    # (tags / category) is dropped from WHERE and instead contributes an
    # additive rank boost (scaled by *_boost), so relevant rows keep surfacing
    # without the coverage loss of a hard filter. `confidence_weight` sizes the
    # stored-confidence term (default 0.1). `demote_tags`
    # pushes tag-matching rows to the bottom (large negative term) without
    # dropping them.
    tags_soft: bool = False
    tag_boost: float = 0.3
    # A `status='duplicate'` row is not served unless asked;
    # the write path's own similarity read keeps seeing every live row.
    include_duplicates: bool = False
    # A `status='superseded'` row (a later write replaced it;
    # `superseded_by` names the successor) is not served unless asked.
    include_superseded: bool = False
    # A `status='proposed'` row (a fact on trial) is served
    # only to a read that asks.
    include_proposed: bool = False
    # Narrow the legs to rows whose search copy carries a live attestation, a process's
    # included: a superset of the rows `reviewed_only` serves, which its check decides.
    reviewed_only: bool = False
    # Narrow the fact leg to a superset of the rows dated inside [since, until] (naive UTC,
    # each bound inclusive, None = open), by the search copy's `valid_at`, else its
    # `created_at` for `since` alone. Other legs take no window: the search's date check
    # decides on each row's head (`date_window`).
    since: datetime | None = None
    until: datetime | None = None
    # Under `entity_type`, narrow every leg built on the query to rows whose search copy
    # names one of these entities: a superset of the rows the search's type check serves
    # (`type_check`). None reads unfiltered; no name reads no row.
    entity_names: TypeNames | None = None
    # Internal, never on the wire: the people and origin a decision read keeps
    # (`server/memory/domain/decision_filters.py`), which every leg built on `_build_where`
    # applies with the request's other filters; its window rides as `since` and `until`.
    # None = no such filter.
    decision_filter: DecisionFilter | None = None
    category_soft: bool = False
    category_boost: float = 0.3
    confidence_weight: float = 0.1
    # Cap on the discretionary-prior group (confidence + soft tag/category)
    # so it acts as a tiebreak, not a re-rank. 0.0 = uncapped. See
    # the rank_score assembly in memory_search for the rationale.
    prior_cap: float = 0.0
    # Additive penalty applied to status='conflicted' rows so unresolved
    # contradictions sink below clean matches without being dropped. 0.0=off.
    conflicted_penalty: float = 0.0
    demote_tags: list[str] = field(default_factory=list)
    # Additive penalty on rows tagged `sensitivity:medium` / `sensitivity:high`
    # so a labelled contact detail does not ride into a window on a question
    # that did not ask for it. The handler sets it to 0 when
    # the query carries contact intent. 0.0 = off.
    sensitivity_penalty: float = 0.0
    # Per-request switch for the RRF adaptive lexical weight. None/True = on;
    # False = equal weights for this call, so a labelled sweep can isolate the
    # lever.
    rrf_adaptive_lexical: bool | None = None
    # Adjacent-word concatenations of the query the corpus
    # knows as one term, set by the BM25 precursor; scored beside the tokens.
    lexical_compounds: tuple[str, ...] = ()
    # Decayed-reinforcement boost: weight * log1p(reinforcement_count-1) *
    # exp(-days_since_last_reinforced / half_life), capped. 0 disables. Makes
    # reported use and evidence feed ranking, and fade over time.
    reinforcement_weight: float = 0.0
    # Rank-relative recency over the fused pool on a
    # recency-intent query; 0.0 = off.
    recency_pool_weight: float = 0.0
    # The share of the window verbatim chunks may
    # take on this read; None = the deployment setting.
    chunk_max_share: float | None = None
    reinforcement_half_life_days: float = 90.0
    # Half-life grows with use: half_life · (1 + scale · log1p(count − 1)).
    # 0 keeps the fixed half-life.
    reinforcement_half_life_use_scale: float = 0.0
    # Hybrid recall. `query_text` is the original caller string used
    # by the lexical branch (substring on content_excerpt). `search_mode`
    # picks ranker, `alpha` blends lexical and semantic when "hybrid".
    query_text: str = ""
    search_mode: str = "semantic"  # "semantic" | "lexical" | "hybrid"
    alpha: float = 0.5
    # Key-embedding axis: score each row by the closer of its
    # value and key embeddings (True), or by the value embedding alone (False,
    # which leaves the key vector column unread). None = server setting.
    key_axis: bool | None = None
    # When > 0, fetch this many extra rows by recency (or `confidence`
    # if no lexical/semantic match), regardless of similarity threshold.
    # Useful only when a reranker is wired up — gives the reranker a
    # wider candidate pool. Handler skips this when no rerank is set.
    include_top_n_unmatched: int = 0
    # Executable route mask from query_planner. Empty enables every route
    # (direct service tests/callers); handler-supplied plans
    # use this to turn chunk, lexical, graph, temporal, and unmatched
    # routes on/off deliberately.
    execution_planes: list[str] = field(default_factory=list)
    # BM25 inputs for the bm25_hybrid mode. Populated by
    # `_fetch_bm25_corpus_stats` (called from vector_search) from the
    # loom.memory_term_freq + loom.memory_doc_stats MVs. Aligned with
    # the lemmatized query tokens. Empty → fall back to token-overlap.
    bm25_tokens: list[str] = field(default_factory=list)
    bm25_idfs: list[float] = field(default_factory=list)
    bm25_avgdl: float = 0.0
    # Graph mode v1: pre-computed expansion of query entities via
    # loom.entity_edges (filled by the handler before vector_search
    # via `_fetch_graph_neighbors`). When non-empty + search_mode
    # is "graph", rows whose `entities` intersect this set get a
    # 0.3 * overlap-fraction boost on rank_score.
    graph_expanded: list[str] = field(default_factory=list)
    # graph mode boost weights.
    graph_overlap_weight: float = 0.3
    graph_triple_weight: float = 0.2
    # Graph mode v2: memory_keys whose stored triples matched
    # query-extracted triples (filled by the handler via
    # `fetch_triple_matched_memories`). Triple match is a stronger
    # signal than co-occurrence overlap — the verb-phrase aligned, not
    # just the entity pair. Rows with memory_key in this set get a
    # 0.5 boost on rank_score in graph mode.
    triple_matched_keys: list[str] = field(default_factory=list)
    # Temporal anchor — ISO date the query resolves to (after
    # `expand_temporal_query` resolves relative dates). Empty string
    # means no temporal context, no boost. Rows whose temporal_anchor
    # falls within ±`anchor_window_days` of this date get +0.4 in
    # graph mode rank_score, scaled by the row's temporal_confidence when
    # the extractor graded the date.
    query_anchor_iso: str = ""
    anchor_window_days: int = 7
    # Preference attribute — extracted from preference-shaped
    # queries ("what theme do I use" → "theme"). Memories tagged
    # `preference:THEME` at write time get a +0.3 boost when this is
    # set. Empty = no preference signal, no boost.
    preference_attribute: str = ""
    # Personalization arm. "full" = the normal ranking. "none"
    # drops every USER-DERIVED term in every mode — the preference boost, the
    # discretionary prior group (confidence / soft tag / soft category) and
    # the reinforcement boost — and keeps the relevance terms (cosine, lexical,
    # entity, recency, chronological, temporal anchor). Per request, so a
    # paired A/B runs against one server.
    personalization: str = "full"
    # source_class values (provenance.SOURCE_CLASSES) whose rows may earn the
    # user-derived terms above. None = every row (neutral). A deployment that
    # names {"asserted","observed","imported","external"} stops an LLM-derived
    # or extracted row from being boosted like something the user said.
    source_class_boost_eligible: list[str] | None = None
    # A search at another time: the statement that selects `(agent, user_id, session_id,
    # memory_key, content hash, applies_when)` of each key's head at the record bound, and its
    # parameters. When set, the fact leg ranks only the stored vectors that statement
    # names, in place of its live-state tests and its filters. None = today's rows.
    as_of_set: tuple[str, dict[str, Any]] | None = None
    # Under the Postgres authority, the namespace's revisions ClickHouse may not hold yet,
    # scored beside the fact leg (`Overlay`). None = the fact leg reads ClickHouse alone.
    overlay: Overlay | None = None
    # What the request may read of the namespace (`label_scope.scope`), loaded once where the
    # search starts (`retrieval.label.labelled`); every leg renders its namespace condition
    # from it. None = not loaded yet: `labelled` fills it, and a leg refuses it while a
    # loader is installed (unit tests and the CLI read the plain filter).
    label: LabelScope | None = None
    # Whether the fact leg records how it ranked the namespace in the request's report and
    # its notes (`memory_vector_leg.record`). A supplemental leg over a namespace the main
    # leg searched (a sub-query, a set-expansion phrase) does not, nor does a pass merged
    # into its parent's answer (the quality recipe's retry) or the count of a namespace
    # the request's audience cut (`audience_count`), which serves none of its rows, so
    # coverage and `degraded` say how the answer's own fact statement was ranked.
    reports_vector_leg: bool = True
    # Recency-intent boost. When the query is asking about
    # CURRENT state ("what is my latest X", "where do I work now",
    # "what is my most recent Y"), bias the rank_score toward rows
    # with the newest `coalesce(valid_at, created_at)`. Detected from
    # the query text by `_detect_recency_intent`. Multiplies a small
    # recency factor (0..0.25) into rank_score so it tips ties without
    # dominating semantic similarity. Empty = no recency boost.
    recency_intent: bool = False
    # 'asc' → bias toward oldest matching memory; 'desc' → newest.
    # Set by detect_chronological_intent on comparative-order
    # questions ("which event happened first, X or Y"). Stronger than
    # recency_intent — the date is the answer, not a tiebreak.
    chronological_intent: str = ""

    def entity_groups_lower(self) -> list[list[str]]:
        """`entity_groups`, else each name of `entity_filter` alone, lower-cased and each
        name once: what a rank term counts the entities a row shares with the filter
        over, so a row naming any name of a group shares that entity once."""
        seen: set[str] = set()
        groups: list[list[str]] = []
        for group in self.entity_groups or [[name] for name in self.entity_filter]:
            names = [n for n in dict.fromkeys(name.lower() for name in group) if n not in seen]
            seen.update(names)
            if names:
                groups.append(names)
        return groups


RowIdentity = tuple[str, str, str]
# The label columns of the row a hit quotes, as its leg read them: `label_set_id`,
# `reach_removed` and `input_namespaces` (`label_scope.admits` takes them).
RowLabel = tuple[int, tuple[str, ...], tuple[str, ...]]
# A memory.set chunk: its writer's (agent, user_id), its index and its content_sha256.
ChunkRef = tuple[str, str, int, str]


class RecordParent(NamedTuple):
    """What a typed record says of the memory it stands for: the id its writer cited (''
    for none) and that writer, whose agent is '' when the write named none."""

    memory_id: str
    agent: str
    user_id: str
    session_id: str


@dataclass(frozen=True)
class SearchHit:
    """One result row. The handler turns these into the wire Pydantic
    model; the service stays decoupled from wire types so it can be
    used by the dashboard's Recall Lab path too."""

    memory_key: str
    memory_type: str
    content_excerpt: str
    distance: float
    # SQL-side rank score: per-mode formula + entity-match bonus. Handler
    # uses this (not raw similarity) for cross-namespace merge ordering
    # so entity_filter boosts survive the union step.
    rank_score: float = 0.0
    # Temporal context — surfaced from loom.memory_embeddings columns
    # so the wire response carries dates directly. Empty string when
    # the row is undated. ISO format (YYYY-MM-DD or full datetime).
    temporal_anchor: str = ""
    # How precisely the source pinned temporal_anchor (0..1; 0 = unscored).
    temporal_confidence: float = 0.0
    valid_at: str = ""
    # Ingestion recency (loom.memory_embeddings.created_at), ISO string or
    # "" when unknown. Feeds the optional recency-decay rank term in the
    # search handler; transient — NOT surfaced on the wire model.
    created_at: str = ""
    # Which storage layer this hit came from. "fact" = distilled from
    # loom.memory_embeddings; "chunk" = verbatim from loom.memory_chunks.
    source: str = "fact"
    # Whether an attestation is live on the row; ranks with
    # source_class when memory_search_trust_weight > 0.
    verified: bool = False
    # For a hit whose text repeats other rows (a chunk hit, a fact hit that shows a copied
    # set chunk's passage under shared scope, a set chunk made its row's hit under shared
    # scope, a session digest hit, a current-state observation hit): whether one of them is
    # an `external` row no attestation covers, a live row of the memory a chunk was cut
    # from, a memory a digest repeats, the row an observation repeats. Probation holds the
    # hit when it is set, whatever class the hit names (`probation.is_probationary`). None
    # for every other hit, which probation judges by its own class and `verified`. Not on
    # the wire.
    repeats_unattested_external: bool | None = None
    # Optional bridge back to the raw source resource (conversation,
    # imported artifact, document, CI run, etc.) the fact came from.
    source_resource_id: str = ""
    # None when the leg did not read the entities. An empty list means
    # the current version has no references, even if a past version did.
    entities: list[str] | None = None
    # The session the memory was written under (loom.memory_embeddings.
    # session_id). Provenance for the caller: a bench scores source recall
    # against gold evidence sessions, an agent groups hits by the
    # conversation they came from. "" for rows without one and for the
    # summary / derived / code planes; a chunk hit carries its row's session, a
    # record hit its own. Surfaced on the wire model.
    session_id: str = ""
    # Who said it: the `speaker:<name>` tag the extractor writes on a fact
    # whose cited turns all come from one named speaker; "" when the fact is
    # unattributed or an exchange. Surfaced on the wire model.
    speaker: str = ""
    # Whose fact this is: True when the row carries the
    # `about:other` tag — a preference or state of someone other than the
    # user. Surfaced on the wire model; the reader is told.
    about_other: bool = False
    # The row's tags (loom.memory_embeddings.tags), read by the dense fact leg
    # for `speaker` / `about_other` and kept here so a caller that asks
    # (`include_tags`) gets them without a memory.get per hit.
    # Empty for conversation chunks, summaries and derived rows; a set-chunk hit
    # under private scope carries its row's.
    tags: list[str] = field(default_factory=list)
    # For a digest hit (source="summary"): the memory keys the digest
    # compressed (`session_summaries.derived_from`). For a current-state observation
    # (source="observation"): the key of the memory row it repeats, as stored. The
    # wire hit serves them, and a cached model response of memory.ask lists the hit
    # under them (`ask.synthesis._quoted_keys`). Empty for every other plane.
    derived_from: list[str] = field(default_factory=list)
    # For a chunk hit (source="chunk"): the memory key of the fact the chunk
    # was written under (`memory_chunks.parent_memory_key`). The
    # reinforcement fold joins the chunk to its parent's reinforcement through it.
    # Not on the wire; "" for every other plane.
    parent_memory_key: str = ""
    # Stable, caller-facing decomposition of the final score. Values are
    # approximate for blended modes but let memory.search callers see the
    # major ranking signals.
    score_components: dict[str, float] = field(default_factory=dict)
    # Provenance class of the row (asserted | extracted | observed | derived |
    # imported | external; '' when unset).
    source_class: str = ""
    # Row state: active | superseded | duplicate | conflicted;
    # "" for chunks, summaries and derived rows. The ask pool drops superseded
    # rows and uses their text to mask the sentences that restate them.
    status: str = ""
    version: int = 0
    content_sha256: str = ""
    # The stored row's (agent, user_id, session_id) for a fact or chunk row; None for a
    # record and every other plane. Not on the wire.
    identity: RowIdentity | None = None
    # The namespace the stored row is in, when the leg read it: a labelled row's derived
    # shadow, which a reply names by its target. '' when the leg did not read it. Not on
    # the wire.
    row_namespace: str = ""
    # The label columns of the row a hit with no head of its own quotes (a chunk, a record,
    # an observation), which a parked page tests the reading caller's label condition
    # against (`guidance._label_denied`); None when the leg did not read them. Not on the
    # wire.
    label: RowLabel | None = None
    # A chunk row's own `content_sha256`: with its index, which value cut it. Not on the wire.
    chunk_sha256: str = ""
    # The set chunk whose passage the hit shows, set by the fold on a chunk made into its
    # row's hit or a row lifting its excerpt: what the Postgres authority checks it by.
    # Not on the wire.
    chunk: ChunkRef | None = None
    # A record hit's memory as the record names it; None on every other plane. Not on the wire.
    record_parent: RecordParent | None = None
    # A chunk can show a different type from the memory that supplied it.
    chunk_parent_type: str = ""


def row_identity(row: Mapping[str, Any]) -> RowIdentity | None:
    """The (agent, user_id, session_id) of the memory row a leg read; None when the leg
    did not read them."""
    if any(c not in row for c in ("agent", "user_id", "session_id")):
        return None
    return str(row["agent"]), str(row["user_id"]), str(row["session_id"])


def row_label(row: Mapping[str, Any]) -> RowLabel | None:
    """The label columns of the row a leg read (`SearchHit.label`); None when the leg did
    not read `label_set_id` and `reach_removed`. `input_namespaces` is empty where the
    table has none (a chunk, a search document), so a capped shadow's term admits the row
    on its set alone."""
    if "label_set_id" not in row or "reach_removed" not in row:
        return None
    return (
        int(row["label_set_id"] or 0),
        tuple(str(e) for e in row["reach_removed"] or ()),
        tuple(str(e) for e in row.get("input_namespaces") or ()),
    )


def row_namespace(row: Mapping[str, Any]) -> str:
    """The namespace of the memory row a leg read (`SearchHit.row_namespace`); '' when the
    leg did not read it."""
    return str(row.get("namespace") or "")


def split_chunk_key(memory_key: str) -> tuple[str, int | None]:
    """`chunk:<session_id>:<chunk_index>` → (session_id, chunk_index); ("", None)
    when the key is not a chunk id. The session id keeps its own colons."""
    if not memory_key.startswith("chunk:"):
        return "", None
    body = memory_key[len("chunk:") :]
    session_id, sep, idx_s = body.rpartition(":")
    if not sep or not session_id:
        return "", None
    try:
        return session_id, int(idx_s)
    except ValueError:
        return "", None


@dataclass(frozen=True)
class ParkedLabelRow:
    """What a later page's label test (`guidance.label_withheld`) reads of a parked row,
    taken off the stored dict without building its hit (`search_pages.label_row`): the
    namespace, key and source it was served with, the identity and the namespace of its
    stored row, and the label columns its leg read. The names are a wire hit's; the
    identity is as stored, which the read scope check judges whatever its length."""

    namespace: str
    memory_key: str
    source: str
    _row_identity: tuple[str, ...] | None
    _row_namespace: str
    _row_label: RowLabel | None


class RecentNote(NamedTuple):
    """Where a `search.query` ordered by date continues: the `knowledge.search` cursor of
    its next documents (None at the end), the digest of the scope its first page read
    (`parked_reads.scope_digest`, "" when it searched no documents), when that page was
    read, the first call's arguments as sent, a named set's readable names alone
    (`continued`), which every page reads with, and the repository namespace its
    documents were searched beside."""

    cursor: str | None
    scope: str
    listed_at: datetime
    args: dict[str, Any]
    repo: str = ""


class RankedHistory(NamedTuple):
    """Decisions on this page that can explain a later result, by hit identity."""

    base: str
    omitted: frozenset[int]
    positions: dict[int, int]
    warned: frozenset[int]


class PageFilters(NamedTuple):
    """The filters a parked `memory.search` page's rows were kept by, which every later page
    of the list checks again: `reviewed_only`, the date window, the hard tag filter, the
    entity type and the tags to demote."""

    reviewed_only: bool
    date_window: list[str | None] | None
    tag_filter: list[Any] | None
    entity_type: str | None = None
    demote_tags: tuple[str, ...] = ()

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> PageFilters:
        return cls(
            bool(payload.get("reviewed_only")),
            payload.get("date_window"),
            payload.get("tag_filter"),
            payload.get("entity_type"),
            tuple(payload.get("demote_tags") or ()),
        )


# What became of the read of the caller's private notes: '' when the read looks for none,
# `cut` when the section that reads them gave no answer, `untyped` when the search's
# `entity_type` names no accepted type in the caller's home, which it then did not read.
NotesRead = Literal["", "read", "failed", "cut", "untyped"]


@dataclass(slots=True)
class Looked:
    """What of its scope a search did not read, and how its read of the caller's private
    notes ended: what an answer that found nothing says (`server.memory.app.searched`)."""

    # The namespaces it ended before, on a close hit of those it reads first.
    unreached: tuple[str, ...] = ()
    # The namespaces whose read failed or ran out of time.
    failed: list[str] = field(default_factory=list)
    notes: NotesRead = ""
    # The caller's home when the search's `entity_type` left its notes unread (`notes` is
    # `untyped`; their answer's `type_check.skipped` names it) or checked them on their
    # ranked hits alone (`type_check.ranked_only` names it). The team's ledger row names
    # it in neither.
    home: str = ""
    # Whether the read of a code scope's repository, which joins the search, was dropped.
    # Apart from `failed`: the search may read the repository's namespace itself.
    repo_dropped: bool = False
    # Whether it read its namespaces one tier at a time in a scoped token's priority
    # order, so `unreached` are the ones a tier ended it before. False for a fan-out read
    # private first, which ends before the public ones, and for a named set, which reads
    # every name.
    token_tiers: bool = False

    @property
    def tier_stopped(self) -> tuple[str, ...]:
        """The namespaces the vector search of the question ended before at a tier of a
        scoped token's order, which the search's memory leg names (`fanout_leg`). The legs
        that read every namespace in scope, the session summaries among them, still read
        those, so a hit of one of them may be served."""
        return self.unreached if self.token_tiers else ()

    def read(self, scope: Iterable[str]) -> list[str]:
        """The namespaces of `scope` it read to the end."""
        return [ns for ns in self.whole(scope) if ns not in self.unreached]

    def whole(self, scope: Iterable[str]) -> list[str]:
        """The namespaces of `scope` it read to the end or ended before."""
        return [ns for ns in scope if ns not in self.failed]


class RowKey(NamedTuple):
    """One stored row: it binds as a tuple of the five columns."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str


class SupersededMatch(NamedTuple):
    """The replaced row a query matched a hit through (`matched_via_superseded`), and what the
    hit had of its own: its similarity, None for one the match alone brought, and whether
    that is below the abstain threshold. A later page checks the row for its own reader."""

    row: RowKey
    similarity: float | None
    weak: bool = False


class IdentityRecord(Protocol):
    """A record read with the five identity columns (frozen dataclasses fit)."""

    @property
    def namespace(self) -> str: ...
    @property
    def agent(self) -> str: ...
    @property
    def user_id(self) -> str: ...
    @property
    def session_id(self) -> str: ...
    @property
    def memory_key(self) -> str: ...


def record_row_key(rec: IdentityRecord) -> RowKey:
    return RowKey(rec.namespace, rec.agent, rec.user_id, rec.session_id, rec.memory_key)


def row_key_of(namespace: str, row: Mapping[str, Any]) -> RowKey:
    """The RowKey of a result row (a mapping) that read the identity columns: in the
    namespace the row read (`row_namespace`), else in `namespace`."""
    agent, user_id, session_id = (str(row[c]) for c in ("agent", "user_id", "session_id"))
    return RowKey(
        row_namespace(row) or namespace, agent, user_id, session_id, str(row["memory_key"])
    )


def _identity(hit: Any) -> RowIdentity | None:
    # `identity` on a SearchHit, the private `_row_identity` on a wire hit
    who = getattr(hit, "_row_identity", None)
    return who if who is not None else getattr(hit, "identity", None)


def stored_namespace(hit: Any) -> str:
    """The namespace a hit's stored row is in, as its leg read it: `row_namespace` on a
    `SearchHit`, the private `_row_namespace` on a wire hit; '' when the leg did not read
    it (a dumped hit has lost it too). A labelled row's is its target's derived shadow,
    where every read of the row by its key finds it, while the wire's `namespace` names
    the target."""
    return str(getattr(hit, "_row_namespace", "") or getattr(hit, "row_namespace", "") or "")


def is_shared_row(hit: Any) -> bool:
    """Whether a hit is a promoted row of `loom.shared` (its vector carries `SHARED_AGENT`)."""
    identity = _identity(hit)
    return identity is not None and identity[0] == SHARED_AGENT


def is_replaced(hit: Any) -> bool:
    """Whether a later write replaced the row a hit came from, which is served only to a
    search that asks (`include_superseded`). Such a row takes no place from a row that
    holds."""
    return str(getattr(hit, "status", "") or "") == "superseded"


def names_row(hit: Any) -> bool:
    """Whether a hit's leg read the identity of its stored row."""
    return _identity(hit) is not None


def hit_row(hit: Any, namespace: str = "") -> tuple[str, str]:
    """(namespace, memory_key) of the stored row a hit came from, for a search hit or a
    wire hit dict alike: a chunk hit (`chunk:<session>:<n>`) is its parent fact's, the
    namespace is the one the row is in (`stored_namespace`), else the hit's, and a hit
    with neither is the read's (`namespace`)."""
    get = hit.get if isinstance(hit, dict) else lambda k: getattr(hit, k, "")
    key = get("parent_memory_key") or get("memory_key")
    return (str(stored_namespace(hit) or get("namespace") or namespace), str(key))


def named_row(hit: Any, namespace: str = "") -> tuple[str, str]:
    """(namespace, memory_key) a reply names a hit's row by (`hit_row`): a labelled row's
    under its target, whose name the reply gives it (`label_scope.present`)."""
    ns, key = hit_row(hit, namespace)
    return target_of(ns), key


def hit_row_key(hit: Any, namespace: str = "") -> RowKey:
    """(namespace, agent, user_id, session_id, memory_key) of the stored row a hit is: one
    key holds a row for each writer and session, so a key alone does not name one row.
    For a `SearchHit` or a wire hit alike; the namespace is the one the row is in
    (`stored_namespace`). A hit whose leg read no identity has only its session."""
    identity = _identity(hit)
    if identity is None:
        identity = ("", "", str(getattr(hit, "session_id", "") or ""))
    agent, user_id, session_id = identity
    return RowKey(
        hit_row(hit, namespace)[0],
        agent,
        user_id,
        session_id,
        str(getattr(hit, "memory_key", "") or ""),
    )


class TraceHit(NamedTuple):
    """A hit a search's trace row lists (`loom.search_trace_log`): its key, and the row it
    came from as the search recorded it (`trace_row`): the namespace that row is stored in
    and its memory id, each '' where the search read none."""

    memory_key: str
    namespace: str = ""
    memory_id: str = ""


class KeyRowsPastCeiling(RuntimeError):
    """A read of the rows stored at a list of keys answered more rows than its keys'
    ceiling: the judgment of each key as a hit that names no row (`reads.hidden_keys`), or
    the read of which keys a live row holds in the read scope (`reads.keys_held_in_scope`).
    None of its keys is judged, since a row left out could hide a key or show one. It lives
    here, not in `reads`, so a caller outside the memory plane's store can catch it."""


def trace_row(hit: Any, namespace: str) -> tuple[str, str]:
    """The (namespace, memory_id) a search of `namespace` records in its trace row for a
    hit it served (`returned_rows`): the id of the head the search's head read found
    holding the hit (`_memory_id`), with the namespace it read that head in (`hit_row`);
    for a hit with no such head, the namespace its leg read the row in, a labelled row's
    derived shadow (`stored_namespace`), else the namespace the hit names when that is
    another target, and '' where the leg read no namespace of a row of `namespace`. A
    current-state hit's leg reads no id: the search names the row it quotes after the
    answer, before the trace row's insert (`telemetry._name_current_state`)."""
    memory_id = str(getattr(hit, "_memory_id", "") or "")
    if memory_id:
        return hit_row(hit, namespace)[0], memory_id
    if stored := stored_namespace(hit):
        return stored, ""
    named = str(getattr(hit, "namespace", "") or "")
    return (named if named and target_of(named) != namespace else ""), ""


def trace_hits(keys: Sequence[Any], rows: Sequence[Any]) -> list[TraceHit]:
    """The hits a trace row lists: each of its `returned_keys` with the row its
    `returned_rows` names at the same place, a tuple or a mapping. A trace row logged
    before the log named rows holds none, and names no row for any key."""
    if len(rows) != len(keys):
        return [TraceHit(str(k)) for k in keys]
    return [TraceHit(str(k), *_trace_row_parts(r)) for k, r in zip(keys, rows, strict=True)]


def _trace_row_parts(row: Any) -> tuple[str, str]:
    if isinstance(row, Mapping):
        return str(row.get("namespace") or ""), str(row.get("memory_id") or "")
    namespace, memory_id = row
    return str(namespace or ""), str(memory_id or "")


@dataclass(frozen=True)
class SearchTraceHit(SearchHit):
    """memory.search_trace result. Adds the entity-boost contribution
    and the final rank_score so the dashboard's Recall Lab can show what blended
    into the ordering."""

    entity_boost: float = 0.0
    rank_score: float = 0.0


# The score_components entry holding a reranked row's own fused score: its rank_score is
# then the score of the rank the reranker gave it (`search/ranking.py`).
RANK_SCORE_PRE_RERANK = "rank_score_pre_rerank"

# On a replaced fact served behind the fact that replaced it (`search/replaced.py`): how far
# that place's score is above its own.
REPLACED_LIFT = "replaced_lift"


def hit_sort_key(h: Any) -> tuple[float, float, str, str, str, str, str]:
    """The one order every ranked list uses: best rank_score, nearest distance, then the
    row (memory_key, namespace, agent, user_id, session_id). Equal scores are common, so
    without the row terms the window would depend on read order, not on the hits."""
    row = hit_row_key(h)
    return (
        -float(getattr(h, "rank_score", 0.0) or 0.0),
        float(getattr(h, "distance", 0.0) or 0.0),
        row.memory_key,
        row.namespace,
        row.agent,
        row.user_id,
        row.session_id,
    )


def is_computed_row(hit: Any) -> bool:
    """Whether a hit is a computed row (a date difference or a derived aggregate), which
    leads the served list: for a search hit or a wire hit dict alike."""
    get = hit.get if isinstance(hit, dict) else lambda k: getattr(hit, k, "")
    return get("source") == "computed" or get("memory_key") == "derived_aggregate"


def governed_after_computed(rows: list[Any], namespace: str = "") -> list[Any]:
    """Governed definitions replace other rows of their namespace/key and follow computed
    rows, each group in its order: for search hits or wire hit dicts alike."""

    def governed(h: Any) -> bool:
        return bool(h.get("governed") if isinstance(h, dict) else getattr(h, "governed", None))

    if not any(governed(h) for h in rows):
        return list(rows)
    computed = [h for h in rows if is_computed_row(h)]
    lead = [h for h in rows if governed(h) and not is_computed_row(h)]
    governed_keys = {named_row(h, namespace) for h in lead}
    rest = [
        h
        for h in rows
        if not governed(h)
        and not is_computed_row(h)
        and named_row(h, namespace) not in governed_keys
    ]
    return computed + lead + rest
