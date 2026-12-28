"""A namespace's vector search method per vector class and scope, as its admin chooses
it: the scopes each class takes, the refusals, the reason sentences every surface
prints, and what a viewer of the status may see.

A set names one of the four methods, `brute_force` (the scope's scan method, named in
the reply) or `default` (the scope's override cleared, so it reads the scope's default:
the class default, whose later change it follows, or a derived shadow's scan), what a
documents scope reads while its graph cannot serve (`fallback`), or both. A scope is
`''` (the whole namespace) for every class but memory, or `agent:<agent>` for
conversations; memory's are `private` and `shared`, and its status lists `chunks` beside
them, which follows them and no set writes (`READ_ONLY`). Documents, memory and
conversations also take `derived`, the namespace's derived shadow, whose rows a reader
reads by their label set: it takes no graph (`derived_refusal`), the documents scope
takes clusters trained within its label sets besides a scan, and memory's follows the
memory scan of its fact statement, which no set writes (`READ_ONLY`).

Every sentence a surface prints as it arrives names methods in plain words
(`METHOD_WORDS`) and durations in one unit (`duration_text`), so no server text carries
a method id or raw seconds. A refusal names the caller's own scope and figures only,
and of a budget only the setting or table limit it would pass: the budget's remainder
is other orgs' data.

Fail closed: a fact that could not be read (a ClickHouse replica's version, the vector
index memory budget, the index tables' part counts) refuses `hnsw`.

Pure: no I/O.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final, Literal, NamedTuple

from server.core.vectors.index import domain as vi
from server.core.vectors.index.classes import (
    CHUNKS_SCOPE,
    DERIVED_SCOPE,
    MEMORY_SCOPES,
    SHADOWED_CLASSES,
    Method,
    VectorClass,
)
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.settings import (
    VECTOR_BUDGET_SETTING,
    VECTOR_BUILDS_SETTING,
    VECTOR_MIN_CHUNKS_SETTING,
    VECTOR_ORG_BUILDS_SETTING,
    VECTOR_ORG_PARTS_SETTING,
    VECTOR_ORG_SHARE_SETTING,
    VECTOR_PART_BUDGET_SETTING,
)

RequestedMethod = Literal["exact", "codes_first", "hnsw", "ivf", "brute_force", "default"]
# What a documents scope reads while its graph cannot serve: its coded copy, through its
# clusters once they are verified, or a full-precision scan.
RequestedFallback = Literal["copy", "exact"]
# The warnings a dry run or a scope's status gives; a change that adds one widens this.
WarningCode = Literal[
    "below_min_size",
    "budget_share",
    "org_share",
    "part_budget",
    "scoped_graph",
    "cold_load",
    "no_reference",
    "one_cluster",
    "default_not_built",
    "index_rows_expire",
    "kept_by_upgrade",
    "rarely_served",
]

# How every sentence names a method: the dashboard's short method labels.
METHOD_WORDS: Final[Mapping[str, str]] = {
    "exact": "exact scan",
    "codes_first": "compressed scan",
    "hnsw": "HNSW",
    "ivf": "IVF",
}

# A conversations scope of one agent. Its characters are those a slot name may hold.
AGENT_SCOPE: Final = re.compile(r"agent:[A-Za-z0-9_.:-]{1,128}")
_AGENT_PREFIX: Final = "agent:"
# The scopes each class takes, as the invalid-scope sentence lists them.
_SCOPES_TAKEN: Final[Mapping[VectorClass, str]] = {
    "documents": "'' (the whole namespace), mirror or derived",
    "memory": "private, shared or derived",
    "code": "'' (the whole namespace)",
    "conversations": "'' (the whole namespace), agent:<agent> or derived",
    "entities": "'' (the whole namespace)",
    "tracker": "'' (the whole namespace)",
    "other": "'' (the whole namespace)",
}

# Refusals of a set, raised before any write.
NOTHING_TO_SET: Final = "Name a method, a fallback or both."
FALLBACK_NOT_OFFERED: Final = (
    "Only document namespaces read a coded copy when their graph cannot serve; other "
    "scopes take the exact path."
)
INVALID_SCOPE: Final = "{scope} is not a scope of the {cls} class, which takes {scopes}."
# The memory scope `chunks`, which takes the method its two scopes name
# (`classes.chunks_method`): a set of it is refused with these words, and a report of it
# says them in a recommendation's place (`NO_RECOMMENDATION`).
_CHUNKS_FOLLOW: Final = (
    "follows the namespace's private and shared memory scopes; set those scopes to change it."
)
CHUNKS_NOT_SETTABLE: Final = f"The chunks scope {_CHUNKS_FOLLOW}"
METHOD_UNAVAILABLE: Final = "The {cls} class cannot use {method} yet."
# An agent's conversations are a partition of the namespace's conversation graph, which
# one build fills for every agent at once: the graph is set for the whole namespace.
AGENT_GRAPH: Final = (
    "An agent's conversations are read from the namespace's HNSW graph, which holds every "
    "agent's. Set HNSW for the whole namespace (scope ''); an agent's scope takes a scan."
)
BUDGET_EXCEEDED: Final = (
    "This build needs {size} of loaded memory, past the deployment's index memory "
    f"budget ({VECTOR_BUDGET_SETTING}). Ask a platform admin to raise it, or move another "
    "scope off a graph."
)
SWITCHED_OFF: Final = (
    "Graph and cluster indexes are switched off on this deployment "
    f"({VECTOR_BUDGET_SETTING} is 0). Ask a platform admin to turn them back on."
)
ORG_SHARE_EXCEEDED: Final = (
    "Your organization would use {percent}% of its share of loaded memory "
    f"({VECTOR_ORG_SHARE_SETTING} is {{share}}). Ask a platform admin to raise it, or "
    "move another of your scopes off a graph."
)

# The deployment states that refuse a graph (`not_eligible`).
VERSION_UNREAD: Final = "The version of every ClickHouse replica could not be read."
RESERVED: Final = (
    "This namespace is an access mirror or a code store, which Loom keeps for its own "
    "rows. It takes no graph or cluster index."
)

# The documents scope of a namespace's mirrored sources: the access mirror that holds
# its sources' documents with their access lists, read with a per-row access check. It
# is addressed through the namespace that owns it, never by the mirror's own name, and
# takes no method: a search reads the copies of the access lists that may admit the
# reader by compressed scan, or the whole mirror by exact scan.
MIRROR_SCOPE: Final = "mirror"
REASON_MIRROR_REMEDY: Final = "mirror_remedy"
_MIRROR_READ: Final = (
    "Mirrored sources are read with a per-row access check, by compressed scan of the "
    "access lists that may admit the reader or by exact scan of the whole mirror"
)
MIRROR_REMEDY: Final = (
    f"{_MIRROR_READ}. They take no graph or cluster index in this release "
    "(docs/architecture/vector-index-methods.md)."
)
MIRROR_FIXED: Final = f"{_MIRROR_READ}; this scope has no method to set."
NO_MIRROR: Final = "This namespace has no mirrored sources, so it has no mirror scope."

# The scope of a namespace's derived shadow: the rows written from reads of other
# namespaces, each read only by a reader its label set admits. A document shadow's rows
# are read through the coded copy by the reader's label sets as key ranges, scanned or
# through clusters trained within each label set: a graph would rank them before that
# per-reader predicate. A memory search ranks a shadow's memories in the statement that
# ranks the namespace's, by its own scan, so memory's takes no set.
REASON_LABEL_PREDICATE: Final = "label_predicate"
REASON_NO_DERIVED_SCOPE: Final = "no_derived_scope"
LABEL_PREDICATE: Final = (
    "A derived shadow takes no graph: its rows are read through a per-reader label "
    "predicate, which a graph cannot apply. Use an exact or compressed scan, or IVF on "
    "documents (docs/architecture/vector-index-methods.md)."
)
NO_DERIVED_SCOPE: Final = (
    "The {cls} class has no derived shadow: only documents, memory and conversations "
    "are written to a derived shadow."
)
REASON_MEMORY_SCAN: Final = "memory_scan"
MEMORY_SHADOW_FIXED: Final = (
    "A derived shadow's memories are ranked by the memory scan, in the statement that "
    "ranks the namespace's own; this scope has no method to set."
)
DERIVED_NO_FALLBACK: Final = (
    "A derived shadow takes no graph, so it has no fallback to set: its rows are read by "
    "an exact or compressed scan, or through clusters within its label sets."
)
# The methods a derived shadow's scope does not take, each with the reason and the
# sentence a set of it is refused with. A class that serves no `ivf` refuses it on the
# scope as on any other (`unavailable`).
DERIVED_REFUSALS: Final[Mapping[str, tuple[str, str]]] = {
    vi.HNSW: (REASON_LABEL_PREDICATE, LABEL_PREDICATE),
}
BUDGET_UNREAD: Final = "The vector index memory budget could not be read."
PARTS_UNREAD: Final = "The active parts of the vector index tables could not be read."
PART_BUDGET_REFUSAL: Final = (
    "Every index table of this class is at its part budget ({budget} active parts, "
    f"{VECTOR_PART_BUDGET_SETTING}). Ask a platform admin to raise it, or move another "
    "scope off a graph."
)
# The same, with each table's part budget half its max_parts_in_total, under the setting
# (`half_limit_binds`): raising the setting gives no table room.
PART_LIMIT_REFUSAL: Final = (
    "Every index table of this class is at its part budget ({budget} active parts, half "
    "the max_parts_in_total ClickHouse holds each table to). Ask a platform admin to "
    "raise that limit, or move another scope off a graph."
)
ORG_PARTS_REFUSAL: Final = (
    "Your organization holds its share of this class's index parts "
    f"({VECTOR_ORG_PARTS_SETTING} is {{share}}). Ask a platform admin to raise it, or "
    "move another of your scopes off a graph."
)

# The reasons a scope's status can carry besides the read path's skip words.
REASON_ERASURE: Final = "erasure"
REASON_FLEET: Final = "fleet_upgrading"
REASON_DISABLED: Final = "disabled"
REASON_ONE_CLUSTER: Final = "one_cluster"
REASON_DEFAULT_NOT_BUILT: Final = "default_not_built"
REASON_DELETES_PENDING: Final = "deletes_pending"
# A graph past the class's scan threshold whose coded copy is not clustered and verified.
REASON_COPY_NOT_CLUSTERED: Final = "copy_not_clustered"
# A documents whole-namespace scope that follows the class default, a graph, with no
# build asked for: below the graph minimum (the read path's `below_min_size`), or past
# it while a source of the namespace has not completed its first full listing or while
# its graph would pass the memory budget or the org's share of it.
REASON_BELOW_MIN: Final = vi.SKIP_BELOW_MIN
REASON_BACKFILL_PENDING: Final = "backfill_pending"
REASON_OVER_BUDGET: Final = "over_budget"
# The warning of a scope the upgrade kept on its scan although it holds the graph
# minimum's chunks: its class default would serve it a graph.
KEPT_BY_UPGRADE: Final = "kept_by_upgrade"
# A scope whose method follows the memory scopes (`READ_ONLY`).
REASON_FOLLOWS_MEMORY: Final = "follows_memory_scopes"
# A ready graph that a ClickHouse replica has not loaded, or read too slowly: the read
# path's `cold`.
REASON_WARMING: Final = "warming"

# An `ivf` scope read as one cluster, with `{rows}` the rows it waits for: the status
# names the setting beside them, a dry run's warning carries it apart.
ONE_CLUSTER: Final = "Read as one cluster until it holds {rows}; it clusters then on its own."
# A derived shadow's `ivf` scope with no label set to cluster: a set clusters on its own
# rows alone, so the threshold is each set's, not the shadow's.
SHADOW_ONE_CLUSTER: Final = (
    "Each label set is read whole until it holds {rows}; a set clusters then on its own."
)
# The start of a failed `ivf` build's sentence for its unapplied deletes.
_DELETES_LEFT: Final = (
    "ClickHouse left the deletes of the rows the build moved into their clusters "
    "unapplied for an hour (system.mutations says why); "
)

# One sentence for each reason a scope's status carries, and for each warning it carries
# besides. Placeholders: `{serving}`, `{configured}`, `{default}` (methods, through
# METHOD_WORDS; `{default}` the class default), `{limit}` (the setting that queues or
# holds a build), `{recall}` and `{floor}` (a recall check's figure and the bar it
# missed), `{rows}` and `{setting}` (a class's scan threshold and its setting),
# `{deletes}` (the deletes an `ivf` build waits for ClickHouse to apply).
DETAIL: Final[Mapping[str, str]] = {
    vi.SKIP_BUILDING: (
        "The graph is being built; {serving} serves until it passes its recall check."
    ),
    vi.SKIP_MERGING: (
        "ClickHouse is merging the graph's parts; {serving} serves until the graphs are built."
    ),
    vi.SKIP_PAGE_SIZE: (
        "A search that sets only its query asks for more candidates than ClickHouse "
        "searches a graph for, because of the deployment's reranker head "
        "(knowledge_search_rerank_top); {serving} serves it. A search that takes no "
        "reranker can use a ready graph."
    ),
    vi.SKIP_FILTERED: (
        "A search of this namespace leaves out rows its graph cannot filter: a source not "
        "verified within the withhold bound, a source whose state could not be read, a "
        "source set to withhold that is past its deletion bound, or rows the caller does "
        "not read; {serving} serves until its worker verifies the source, a full listing "
        "brings the deletion clock within its bound, or no row is left out."
    ),
    vi.SKIP_UNVERIFIED: (
        "The graph has not been verified in the last ten minutes; {serving} serves until "
        "the index worker verifies it."
    ),
    REASON_WARMING: (
        "A ClickHouse replica has not loaded the graph since it started, has dropped it "
        "from its cache, or read it too slowly; {serving} serves until the index worker "
        "finds it loaded on every replica."
    ),
    REASON_ERASURE: (
        "An erasure is removing vectors from the graph; {serving} serves until the graph "
        "is built again when the erasure ends."
    ),
    REASON_FLEET: (
        "A server that does not write graph rows is running or stopped recently; "
        "{serving} serves until every server runs this release and the graph is built again."
    ),
    vi.RECALL_CHECK_FAILED: (
        "The recall check measured {recall} (needs {floor}); {serving} keeps serving."
    ),
    vi.MATERIALIZE_FAILED: (
        "ClickHouse could not build the graph: the mutation that builds it was killed or "
        "still failed an hour after it was created (system.mutations says why); {serving} "
        "keeps serving. Setting {configured} again builds the graph again."
    ),
    vi.DELETES_UNAPPLIED: _DELETES_LEFT + "{serving} keeps serving.",
    vi.QUEUED: (
        "The build waits for a free slot under {limit}. It starts on its own, oldest "
        "first; {serving} serves until it is ready."
    ),
    vi.HELD: (
        "The build is held: its loaded bytes would pass {limit}; {serving} serves until "
        "memory is freed or the limit is raised."
    ),
    REASON_DISABLED: (
        "Graph and cluster indexes are switched off on this deployment "
        f"({VECTOR_BUDGET_SETTING} is 0); {{serving}} serves."
    ),
    REASON_ONE_CLUSTER: ONE_CLUSTER.format(rows="{rows} rows ({setting})"),
    REASON_DEFAULT_NOT_BUILT: (
        "No build begins for a scope that follows the class default, {configured}; "
        "{serving} serves until {configured} is set for it."
    ),
    REASON_BELOW_MIN: (
        "This namespace holds fewer chunks than a graph pays off from "
        f"({VECTOR_MIN_CHUNKS_SETTING}); {{serving}} serves, and the graph is built on "
        "its own once the namespace passes that size."
    ),
    REASON_BACKFILL_PENDING: (
        f"This namespace is past the graph minimum ({VECTOR_MIN_CHUNKS_SETTING}); "
        "{serving} serves until each of its sources has completed its first full "
        "listing, and the graph is built on its own then."
    ),
    REASON_OVER_BUDGET: (
        f"This namespace is past the graph minimum ({VECTOR_MIN_CHUNKS_SETTING}), and its "
        f"graph would pass {VECTOR_BUDGET_SETTING} or {VECTOR_ORG_SHARE_SETTING}; "
        "{serving} serves, and the graph is built on its own once it fits."
    ),
    REASON_DELETES_PENDING: (
        "The build waits for ClickHouse to apply {deletes} deletes of the rows it moved "
        "into their clusters."
    ),
    REASON_COPY_NOT_CLUSTERED: (
        "The namespace holds at least {rows} rows ({setting}): its graph serves once its "
        "coded copy is clustered and passes its recall check, so a search the graph "
        "cannot serve reads the nearest clusters; {serving} serves until then."
    ),
    KEPT_BY_UPGRADE: (
        "Kept on {configured} by the upgrade although past the minimum size; choose the "
        "class default ({default}) to adopt it."
    ),
    REASON_FOLLOWS_MEMORY: (
        "Follows the private and shared memory scopes; set those scopes to change it."
    ),
    "not_built": "The graph is not built; {serving} serves until it is.",
    "moving": (
        "The index worker checks the recall of {configured} on this namespace before "
        "searches move to it; {serving} serves until it passes."
    ),
    "failed": "The build failed; {serving} keeps serving.",
    "method_not_served": "This release cannot serve {configured} for this class; {serving} serves.",
    "unknown_method": ("The stored method is one this release does not know; {serving} serves."),
    "state_unread": "The method could not be read; {serving} serves.",
    REASON_MIRROR_REMEDY: f"{_MIRROR_READ}; they take no other method in this release.",
    REASON_MEMORY_SCAN: (
        "Ranked by the memory scan, in the statement that ranks the namespace's own "
        "memories. That statement reads the compressed codes first only while "
        "vector_search_quantized_codes is on, the memory default is not an exact scan and "
        "the memory table holds no patch parts; otherwise it reads at full precision."
    ),
}
# Why an `ivf` build failed, by the reason its `build` row names, then what its searches
# read meanwhile (`{read}`, `ivf_read`).
IVF_FAILED: Final[Mapping[str, str]] = {
    vi.RECALL_CHECK_FAILED: (
        "The clusters' recall check measured {recall} (needs {floor}); searches read {read}."
    ),
    vi.DELETES_UNAPPLIED: _DELETES_LEFT + "searches read {read}.",
}
# A queued build that names no setting: the set wrote it, and the next pass of the
# index worker begins it or names the slot it waits for.
QUEUED_FOR_PASS: Final = (
    "The build is queued for the index worker's next pass; {serving} serves until it is ready."
)


# What a threshold report's `share` is a share of, by its binding: every surface that
# words a report (the incident, the CLI, the dashboard) reads these templates. `{share}`
# and `{filtered}` are whole percents, `{method}` the serving method.
# frontend/src/lib/vectorMethods.ts holds the same map, and both are tested against
# frontend/src/lib/vectorBindingText.fixture.json.
BINDING_TEXT: Final[dict[str, str]] = {
    "vector_rows": "{share}% of the {method} row threshold",
    "ivf_clusters": "{share}% of the 32,768-cluster cap",
    "conflict_scan": "write-time conflict check p95 at {share}% of its 200 ms target",
    "graph_memory": "{share}% of the organization's share of index memory",
    "graph_parts": "{share}% of the index part budget",
    "graph_rebuild": "graph rebuild at {share}% of its 22-hour bound",
    "filtered_share": (
        "{filtered}% of reads filtered, key-range or version-resolved, which the graph does "
        "not serve"
    ),
    "below_minimum": "fewer rows than the graph minimum",
}
# What a report with no recommended method says in its place: a scope's no set writes
# (`READ_ONLY`), else the phase of the scope's configured method that serves nothing yet,
# else why a graph or clusters that would help are refused now, else the last.
NO_RECOMMENDATION: Final[dict[str, str]] = {
    "mirror": "No method to change: mirrored sources keep compressed scan in this release.",
    "chunks": f"No method to change: the chunks scope {_CHUNKS_FOLLOW}",
    "queued": (
        "No method to change: the graph or cluster index configured for this scope waits "
        "to be built, and searches scan until it is ready."
    ),
    "building": (
        "No method to change: the graph or cluster index configured for this scope is "
        "building, and searches scan until it is ready."
    ),
    "held": (
        "No method to change: the build of the graph configured for this scope is held, "
        "and searches scan until it is ready."
    ),
    "moving": (
        "No method to change: the method set for this scope serves once its recall check "
        "passes, and the method it moves from serves until then."
    ),
    "indexes_off": (
        "No method to change: a graph or cluster index would bring this scope below its "
        "threshold, but vector indexes are turned off for this deployment while "
        "vector_index_memory_budget_bytes is 0."
    ),
    "fleet_upgrading": (
        "No method to change now: a graph or cluster index would bring this scope below its "
        "threshold, but both are refused until every server runs this release."
    ),
    "clickhouse_release": (
        "No method to change now: a graph would bring this scope below its threshold, but "
        "graphs are refused while a ClickHouse replica is below Loom's floor or its "
        "version cannot be read."
    ),
    "part_budget": (
        "No method to change now: a graph would bring this scope below its threshold, but "
        "every index table it could take is at its part budget or the organization's "
        "share of it, or their parts cannot be read."
    ),
    "memory_budget": (
        "No method to change now: a graph or cluster index would bring this scope below its "
        "threshold, but it would pass the vector index memory budget or the organization's "
        "share of it."
    ),
    "other": "No method this release serves would bring this scope below its threshold.",
}


def whole(value: float) -> int:
    """A figure as a whole number, halves rounded up as the dashboard's `Math.round`
    rounds them: Python's `round` and format specs round halves to even."""
    return math.floor(value + 0.5)


def percent(share: float) -> int:
    """A share as a whole percent, halves rounded up as the dashboard rounds them."""
    return whole(share * 100)


def binding_text(binding: str, share: float, method: str, filtered: float | None) -> str:
    """What `share` is a share of, in `BINDING_TEXT`'s words."""
    return BINDING_TEXT[binding].format(
        share=percent(share), method=method, filtered=percent(filtered or 0.0)
    )


def no_recommendation(scope: str, pending_build: str | None, graph_refused: str | None) -> str:
    """The sentence a report of `scope` with no recommended method ends with, whose
    configured method still to serve is in phase `pending_build`, and whose graph or
    clusters that would help are refused for `graph_refused` (None for none). A scope no
    set writes (`READ_ONLY`), a mirror or memory's `chunks`, names why it has none; a
    `derived` scope, which only memory's leaves unset, takes the other sentences."""
    if scope in _READ_ONLY_SCOPES:
        return NO_RECOMMENDATION[scope]
    key = pending_build or graph_refused or "other"
    return NO_RECOMMENDATION.get(key, NO_RECOMMENDATION["other"])


def report_detail(
    binding: str,
    share: float,
    method: str,
    filtered: float | None,
    *,
    recommended: Sequence[str],
    scope: str,
    pending_build: str | None,
    graph_refused: str | None,
) -> str:
    """One report as a line: its binding text, then the methods recommended, or the
    sentence that says why there are none."""
    text = binding_text(binding, share, method, filtered)
    if recommended:
        return f"{text}; recommended: {', '.join(recommended)}"
    return f"{text}. {no_recommendation(scope, pending_build, graph_refused)}"


# A held build whose row names no setting: one the release before this one wrote as
# failed for the index cache.
HELD_UNNAMED: Final = (
    "The build is held: its loaded bytes would pass the vector index memory budget; "
    "{serving} serves until memory is freed or the budget is raised."
)
# A held build whose graphs fit again, behind a bound on the builds in flight: it filled
# its staging table, and waits to build its graphs there or to check their recall.
HELD_FOR_SLOT: Final = (
    "The build's graphs fit the vector index memory budget, and it waits for a free slot "
    "under {limit} to build them or check their recall; {serving} serves until it is ready."
)
# `one_cluster` of a derived shadow's scope (`SHADOW_ONE_CLUSTER`).
SHADOW_ONE_CLUSTER_DETAIL: Final = SHADOW_ONE_CLUSTER.format(rows="{rows} rows ({setting})")
_SLOT_SETTINGS: Final = frozenset({VECTOR_BUILDS_SETTING, VECTOR_ORG_BUILDS_SETTING})
_METHOD_KEYS: Final = ("serving", "configured", "default")
# A build held before it is placed: every index table it could take is at the part
# budget, or at the org's share of it.
HELD_FOR_PARTS: Final = (
    "The build is held: every index table it could be placed in is at {limit}; {serving} "
    "serves until a table has room or the limit is raised."
)
# The same for a build held at the part budget while each table's is half its
# max_parts_in_total, under the setting (`half_limit_binds`).
HELD_FOR_PART_LIMIT: Final = (
    "The build is held: every index table it could be placed in is at its part budget, "
    "half the max_parts_in_total ClickHouse holds it to; {serving} serves until a table "
    "has room or that limit is raised."
)
_PART_SETTINGS: Final = frozenset({VECTOR_PART_BUDGET_SETTING, VECTOR_ORG_PARTS_SETTING})


def words(method: str) -> str:
    """A method as a sentence names it; an id this release does not know, as it is."""
    return METHOD_WORDS.get(method, method)


class _Facts(dict[str, Any]):
    """A sentence's facts; one the caller did not give reads as ''."""

    def __missing__(self, key: str) -> str:
        return ""


def ivf_read(generation: int, *, label_sets: bool = False) -> str:
    """What the searches of an `ivf` scope read: the clusters of its serving generation,
    or at generation 0 its coded copy as one cluster, or with `label_sets`, a derived
    shadow's, each label set a reader holds whole."""
    if generation:
        return f"the clusters of generation {generation:,}"
    return "each label set they hold whole" if label_sets else "its coded copy as one cluster"


def detail(reason: str, **facts: Any) -> str:
    """The sentence of `reason` formatted with the scope's `facts`, each method through
    METHOD_WORDS; '' for no reason, or one with no sentence. A failed `ivf` build's
    sentence (`read` given) also says what its searches read, a build held for the part
    budget (`half_limit` true) names the tables' limit when the setting is not what holds
    it, and `one_cluster` of the scope `derived` (`scope` given) names the rows each
    label set waits for."""
    limit = str(facts.get("limit") or "")
    if reason in IVF_FAILED and facts.get("read"):
        template = IVF_FAILED[reason]
    elif reason == REASON_ONE_CLUSTER and facts.get("scope") == DERIVED_SCOPE:
        template = SHADOW_ONE_CLUSTER_DETAIL
    elif reason == vi.QUEUED and not limit:
        template = QUEUED_FOR_PASS
    elif reason == vi.HELD and not limit:
        template = HELD_UNNAMED
    elif reason == vi.HELD and limit in _SLOT_SETTINGS:
        template = HELD_FOR_SLOT
    elif reason == vi.HELD and limit == VECTOR_PART_BUDGET_SETTING and facts.get("half_limit"):
        template = HELD_FOR_PART_LIMIT
    elif reason == vi.HELD and limit in _PART_SETTINGS:
        template = HELD_FOR_PARTS
    else:
        template = DETAIL.get(reason, "")
    named = {k: words(str(facts.get(k) or "")) for k in _METHOD_KEYS}
    return template.format_map(_Facts({**facts, **named, "limit": limit}))


class ReadOnly(NamedTuple):
    """A scope the status lists and no set writes: the reason its status names, and the
    sentence a set of it is refused with (`scope_not_settable`)."""

    reason: str
    refusal: str


READ_ONLY: Final[Mapping[tuple[VectorClass, str], ReadOnly]] = {
    ("memory", CHUNKS_SCOPE): ReadOnly(REASON_FOLLOWS_MEMORY, CHUNKS_NOT_SETTABLE),
    ("documents", MIRROR_SCOPE): ReadOnly(REASON_MIRROR_REMEDY, MIRROR_FIXED),
    ("memory", DERIVED_SCOPE): ReadOnly(REASON_MEMORY_SCAN, MEMORY_SHADOW_FIXED),
}
# Their scope names, each read-only in the one class that takes it, which a report names
# in a recommendation's place (`NO_RECOMMENDATION`). Not memory's `derived`: documents
# and conversations take a set of their `derived` scope.
_READ_ONLY_SCOPES: Final = frozenset(scope for _, scope in READ_ONLY) - {DERIVED_SCOPE}


def valid_scope(cls: VectorClass, scope: str) -> bool:
    """Whether a set takes `scope` for `cls`: `private` or `shared` for memory, `''` for
    every other class, `mirror` for documents too (a namespace's mirrored sources, a
    read-only scope), `agent:<agent>` for conversations, and `derived` for each class
    a derived shadow holds rows of (`SHADOWED_CLASSES`)."""
    if scope == DERIVED_SCOPE:
        return cls in SHADOWED_CLASSES
    if cls == "memory":
        return scope in MEMORY_SCOPES
    return (
        scope == ""
        or (cls == "documents" and scope == MIRROR_SCOPE)
        or (cls == "conversations" and AGENT_SCOPE.fullmatch(scope) is not None)
    )


def invalid_scope(cls: VectorClass, scope: str) -> str:
    return INVALID_SCOPE.format(scope=scope or "''", cls=cls, scopes=_SCOPES_TAKEN[cls])


def fallback_refusal(cls: VectorClass, scope: str) -> str | None:
    """The sentence a set of a fallback on a scope of `cls` is refused with: a class but
    documents reads its exact path, and a derived shadow takes no graph whose fallback it
    could read; None for any other documents scope."""
    if cls != "documents":
        return FALLBACK_NOT_OFFERED
    return DERIVED_NO_FALLBACK if scope == DERIVED_SCOPE else None


def derived_refusal(cls: VectorClass, requested: str | None) -> tuple[str, str] | None:
    """The `reason` and the sentence a set of the scope `derived` to `requested` is
    refused with: `no_derived_scope` for a class no derived shadow holds rows of,
    `label_predicate` for a graph; None for a scan, clusters, `brute_force` or
    `default`, which is the scope's scan, and for no method, each of which memory's scope
    then refuses as read-only (`READ_ONLY`)."""
    if cls not in SHADOWED_CLASSES:
        return REASON_NO_DERIVED_SCOPE, NO_DERIVED_SCOPE.format(cls=cls)
    return DERIVED_REFUSALS.get(requested) if requested else None


def listed_scopes(cls: VectorClass, held: Iterable[str]) -> list[str]:
    """The scopes a class's status lists: memory's `private`, `shared` and `chunks`,
    then `derived` where `held` holds it; any other class's whole namespace first, then
    each scope of `held` (those with a row of their own, or the derived shadow's rows)
    in order."""
    held = set(held)
    if cls == "memory":
        derived = [DERIVED_SCOPE] if DERIVED_SCOPE in held else []
        return [*MEMORY_SCOPES, CHUNKS_SCOPE, *derived]
    return ["", *sorted(held - {""})]


def unavailable(cls: VectorClass, method: Method) -> str:
    return METHOD_UNAVAILABLE.format(cls=cls, method=words(method))


def agent_graph(scope: str, requested: str) -> str:
    """The refusal of `hnsw` asked for an agent's scope (`AGENT_GRAPH`): no build fills
    one agent's partition alone, so the scope would wait for a graph forever; '' for any
    other scope or method."""
    return AGENT_GRAPH if requested == vi.HNSW and scope.startswith(_AGENT_PREFIX) else ""


def resolve(requested: RequestedMethod, *, scan: Method, default: Method) -> Method:
    """The method a set asks for: `brute_force` is the scope's scan method (`scan`),
    `default` the scope's default (`default`)."""
    if requested == vi.BRUTE_FORCE:
        return scan
    if requested == vi.DEFAULT:
        return default
    return requested


def budget_refusal(
    limit: str, *, switched_off: bool, need: int, used: float, share: float
) -> tuple[str, str]:
    """The `reason` and the sentence of a graph or router past `limit`, the budget
    setting it would pass: the switched-off budget, the deployment's budget (with the
    scope's own `need` only), or the org's `share` of it, `used` the fraction of that
    share the org would use after the change."""
    if limit == VECTOR_ORG_SHARE_SETTING:
        return "org_share_exceeded", ORG_SHARE_EXCEEDED.format(
            percent=percent(used), share=f"{share:g}"
        )
    if switched_off:
        return "budget_exceeded", SWITCHED_OFF
    return "budget_exceeded", BUDGET_EXCEEDED.format(size=size(need))


def size(count: int) -> str:
    """A byte count as a person reads it: `1.3 GiB`, halves rounded up as the dashboard's
    `toFixed` rounds them, where a format spec rounds them to even. A count over a power of
    1024 is exact, so a half stays a half."""
    value = float(count)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{whole(value * 10) / 10:.1f} {unit}"
        value /= 1024
    return f"{whole(value * 10) / 10:.1f} TiB"


def duration_text(seconds: float) -> str:
    """A duration in one unit, halves rounded up: `45 s`, `12 min`, `4 h`, `7 days`."""
    total = max(0, whole(seconds))
    if total < 60:
        return f"{total} s"
    if (minutes := whole(total / 60)) < 60:
        return f"{minutes} min"
    if (hours := whole(total / 3600)) < 24:
        return f"{hours} h"
    days = whole(total / 86400)
    return f"{days} day" if days == 1 else f"{days} days"


def progress(done: int, total: int) -> int | None:
    """Whole percent of `done` over `total`, rounded down and at most 99, as the copy's
    figure is: what is left to do may grow while it runs. None with nothing to do."""
    if total <= 0:
        return None
    return min(99, max(0, done) * 100 // total)


class Facts(NamedTuple):
    """The deployment states that decide whether a graph or cluster index may be set
    for a namespace. None is a fact that could not be read."""

    # An access mirror's or a code store's name, which Loom keeps for its own rows: a
    # mirror's searches carry each reader's access term, a filter the plan cannot count
    # before the read.
    namespace_is_reserved: bool
    # The oldest version among ClickHouse's replicas, and the refusal Loom's floor gives
    # it ('' when admitted): a replica below the floor may have joined since the server
    # started.
    clickhouse_version: str | None
    clickhouse_refusal: str
    # Whether the vector index memory budget could be read.
    budget_read: bool
    # The setting a new placement of the namespace's index would be held behind:
    # vector_index_part_budget or vector_index_parts_per_org_max, '' when a table has
    # room or the namespace keeps the table it is in, None when the parts could not be
    # read.
    part_refusal: str | None = ""
    # The part budget of the index tables (the largest, where they differ:
    # `budget.part_budget`) and vector_index_parts_per_org_max, for the sentence, and
    # whether half each table's max_parts_in_total bounds that budget, not
    # vector_index_part_budget (`half_limit_binds`).
    part_budget: int = 0
    org_parts_max: float = 1.0
    half_limit: bool = False


def half_limit_binds(budgets: Iterable[int], setting: int) -> bool:
    """Whether half its max_parts_in_total, not vector_index_part_budget (`setting`),
    bounds the part budget of every index table read (`budgets`): raising the setting
    then gives none of them room. False for no table."""
    return max(budgets, default=setting) < setting


def refusal(facts: Facts, method: Method) -> str:
    """Why `method` may not be set for a namespace whatever its size, as one
    sentence; '' when it may. A scan is never refused. `hnsw`: the ClickHouse release,
    a reserved name, an unread budget, the part budget, in that order. `ivf`: a reserved
    name, then an unread budget. A graph in place is none: the move keeps it serving
    until its check passes, and the index build drops it then. A budget or share the
    change would pass depends on the change, so it is no refusal here: the set answers
    it."""
    if method == vi.HNSW:
        if facts.clickhouse_version is None:
            return VERSION_UNREAD
        if facts.clickhouse_refusal:
            return facts.clickhouse_refusal
    if method in (vi.HNSW, vi.IVF):
        if facts.namespace_is_reserved:
            return RESERVED
        if not facts.budget_read:
            return BUDGET_UNREAD
    if method == vi.HNSW:
        if facts.part_refusal is None:
            return PARTS_UNREAD
        if facts.part_refusal == VECTOR_ORG_PARTS_SETTING:
            return ORG_PARTS_REFUSAL.format(share=facts.org_parts_max)
        if facts.part_refusal:
            template = PART_LIMIT_REFUSAL if facts.half_limit else PART_BUDGET_REFUSAL
            return template.format(budget=f"{facts.part_budget:,}")
    return ""


def placed_table(index: vi.IndexState) -> str | None:
    """The index table a documents namespace's index is in: the one its graph slot names,
    the first for a build that holds partitions with none; None when it is not placed
    yet."""
    if index.placed in DOCUMENT_INDEX.tables:
        return index.placed
    if index.asks_graph() and index.holds_partitions():
        return DOCUMENT_INDEX.index_table
    return None


def kept_table(index: vi.IndexState) -> str | None:
    """The index table a set of a graph keeps a documents namespace's index in: the one it
    is in (`placed_table`), but none for an index with no graph slot row whose build
    failed. A set of `hnsw` begins that build again from a `queued` row
    (`methods.Switch.builds`), and a build that begins from it with no slot row places
    the index like a new one (`build._placement`): so the set and the status judge it by
    the part budget, as the build will."""
    failed = index.build == vi.FAILED and not index.failed_for_cache()
    if failed and index.placed not in DOCUMENT_INDEX.tables:
        return None
    return placed_table(index)


def _failed(index: vi.IndexState) -> bool:
    """Whether the build row says the build of the newest reset failed its own check."""
    return (
        index.build == vi.FAILED and index.detail.get("reset") == index.reset and not index.held()
    )


def _held(index: vi.IndexState) -> bool:
    """Whether the build row says the build of the newest reset is held for the memory
    budget. A held row of an older reset is begun again by the next pass."""
    return index.held() and index.detail.get("reset") == index.reset


def failed_reason(index: vi.IndexState) -> str:
    """Why the build of the newest reset failed, as its row names it, one of
    `vi.GRAPH_FAIL_REASONS`; '' when it did not fail or names none of them."""
    reason = str(index.detail.get("reason") or "")
    return reason if _failed(index) and reason in vi.GRAPH_FAIL_REASONS else ""


def rebuild_reason(index: vi.IndexState) -> str:
    """Why a rebuild whose searches still read the graph it is to replace has not
    replaced it: held for the memory budget (`vi.HELD`), or failed (`failed_reason`);
    '' while it is under way."""
    return vi.HELD if _held(index) else failed_reason(index)


def graph_ready(index: vi.IndexState, *, model: str, width: int) -> bool:
    """Whether the build row says the graph of the newest reset, `model` and `width` is
    built: the graph a search reads."""
    return index.build == vi.READY and index.names(model=model, width=width)


def not_serving(
    index: vi.IndexState, skip: str, *, disabled: bool, fleet_ready: bool, below_age_ms: int | None
) -> str:
    """Why a search of a documents namespace whose stored method is `hnsw` that sets
    only its query does not read the graph, as one reason word; '' when it does. `skip`
    is the read path's answer for such a search ('' when it reads the graph), and
    `below_age_ms` the age of the newest beat of a process below the state table's
    migration, None when unread."""
    if disabled:
        return REASON_DISABLED
    if not skip:
        return ""
    if index.reset_pending:
        return REASON_ERASURE
    if _held(index):
        return vi.HELD
    if index.build == vi.QUEUED:
        # A queued row names no reset: it waits for a slot whichever reset is newest.
        return vi.QUEUED
    if _failed(index):
        return failed_reason(index) or vi.SKIP_BUILDING
    if not fleet_ready or (
        index.build == vi.READY and below_age_ms is not None and index.build_age_ms >= below_age_ms
    ):
        return REASON_FLEET
    if skip in (vi.SKIP_PAGE_SIZE, vi.SKIP_FILTERED, vi.SKIP_MERGING):
        # The plan's words for a ready, verified graph whose search asks for more
        # candidates than the ceiling, of a namespace that holds a withheld source, or
        # whose parts rescore too many rows. The status plans with no caller's removals.
        return skip
    if skip == vi.SKIP_COLD:
        return REASON_WARMING
    if skip in (vi.SKIP_UNVERIFIED, vi.SKIP_FAILED):
        return vi.SKIP_UNVERIFIED
    return vi.SKIP_BUILDING


def memory_share(limit: int, share: float, org: int) -> float | None:
    """The org's loaded bytes `org` over its allowance, `share` of the memory budget
    `limit`; None at budget 0, which switches every graph and router off."""
    allowance = share * limit
    return org / allowance if allowance else None


def parts_share(limit: int, share: float, org: int) -> float:
    """The org's active parts `org` in a graph table over its allowance there, `share`
    (vector_index_parts_per_org_max) of the part budget `limit`, which is never 0."""
    return org / (share * limit)


# --- What a viewer of the status sees ---

# The scope fields a viewer reads on every scope, besides the scope's id and label.
VIEWER_FIELDS: Final = frozenset(
    {
        "configured",
        "serving",
        "phase",
        "source",
        "reason",
        "detail",
        "progress",
        "recall",
        "fallback",
        "warnings",
    }
)
# The sizes a viewer reads besides on documents' whole-namespace scope alone: the
# namespace's own document vectors, which its readers already count, whether each
# replica holds its graph, by the replica's place (`ReplicaWarmth.replica`), and the
# index table the graph is in. A table's part figures are a platform admin's alone.
WHOLE_DOCUMENTS_FIELDS: Final = frozenset(
    {
        "rows",
        "indexed_rows",
        "dead_share",
        "memory_bytes",
        "memory_counted_by",
        "storage_bytes",
        "clusters",
        "ivf",
        "replicas",
        "table",
    }
)
# The `ivf` block's fields a viewer never reads, at the value it reads in their place.
IVF_ADMIN_ONLY: Final[Mapping[str, Any]] = {"band": 0, "band_held_by": ""}
_IDENTITY: Final = frozenset({"scope", "label"})


def redact(
    scope: Mapping[str, Any], *, whole_documents: bool, defaults: Mapping[str, Any]
) -> dict[str, Any]:
    """A scope's status as a viewer reads it: every field at its default (`defaults`,
    by field; None for a field with none) but the scope's id, its label and
    VIEWER_FIELDS, and on documents' whole-namespace scope WHOLE_DOCUMENTS_FIELDS too,
    with the `ivf` block's band left out. A field a later change adds is hidden until
    it is named here."""
    kept = VIEWER_FIELDS | _IDENTITY | (WHOLE_DOCUMENTS_FIELDS if whole_documents else set())
    out = {k: (v if k in kept else defaults.get(k)) for k, v in scope.items()}
    if isinstance(block := out.get("ivf"), Mapping):
        out["ivf"] = {**block, **IVF_ADMIN_ONLY}
    return out


def agent_labels(scopes: Iterable[str], *, key: bytes) -> dict[str, str]:
    """`agent#1`, `agent#2`, ... for each `agent:` scope, numbered and listed in the order
    of a hash of the agent id keyed by `key`: a viewer reads no agent id and no order of
    them, and each scope keeps a label of its own. `#` is in no scope a set accepts."""
    agents = sorted(
        {s for s in scopes if s.startswith(_AGENT_PREFIX)},
        key=lambda s: hashlib.blake2b(s.encode(), key=key[:64], digest_size=8).digest(),
    )
    return {s: f"agent#{n}" for n, s in enumerate(agents, start=1)}
