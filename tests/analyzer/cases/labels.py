"""The reads of labelled tables under a label scope that leaves rows out.

With nothing to leave out a read's namespace condition is the plain namespace filter, which
every other case renders. A request that does not hold a lapsed removal ("unheld") renders
a removal test on `reach_removed`, and one whose removal summary could not be read
("unread") a test that the row carries none; each goes where the statement resolves
versions. A search under `own` rows whose scope reads a shadow set that carries items
("own") reads the caller's own rows of it: by the writer on `loom.memory`, and on its
search documents by the memory row each is of (`label_scope.OWN_ACTOR_KEYS`), as the read
of a chunk's parent classes by `memory.get` and `memory.ask`, the reads of a search's
duplicate and successor steps, and the lookups and reports beside search do too. These
cases drive the cases that read memory rows again under each form, with the loader
answering `label_scope.scope` and a leg driven alone reading the same scope
(`_common.NARROWING`), so the analyzer resolves the label columns in every place a
statement puts them. A read under a scope an open publication request widens renders the
requested version's term (`label.requested`), and the counts of what an audience withheld
for their label read those rows alone (`label.withheld_count`, `label.record_audience`). A
list's change watermark reads the newest version among a shadow's rows under the scope
(`label.list_watermark`). The Flow summary's served sums over a namespace read plainly
beside a narrowed one sum the first from the ledger alone and match the second to its rows
(`label.served_sums_split`). A native withhold's tags read of one document's address
judges the names whose heads the scope admits, and under the Postgres authority those its
heads give a say too (`label.served_tags`). The reads of memory at a past time run again
under a scope that reads one of a shadow's two kept sets ("kept"), so their version,
bounds and reduction statements leave out the other's rows
(`label.kept.memory_repo.past_time`), and so does memory.record.query, whose statement at
a past time, and where its record history starts, take only the namespace's rows and the
shadow's records of the set read (`label.kept.record_query`). A source's held list and its
count keep each held row by its document's newest row (`label.held_rows`). A legal hold's
page of documents and its counts per source judge a deleted head by the shadow's heads at
the namespace's deleted addresses too, under a scope that reads one of the shadow's kept
sets and one that reads none (`label.hold_deleted_heads`). The pinned rows
that hold a write's key are read in the target and, for a labelled write, among the shadow
rows of its own set (`label.pinned_key_holders`). In an org that may hold a labelled row,
the decision cascade's counts of a reader every row of the namespace is served to leave
out a decision the reader is served only a move's tombstone of, and a purge's label that
names another namespace (`label.cascade_counts`). There too, a list by time and a folder
that keep deleted documents judge a deleted row across each target and its derived
shadow, one namespace's or two's (`label.superseded_lists`).
"""

from __future__ import annotations

import dataclasses
import functools
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

from server.core import label_scope, naming, per_item_scope
from server.core.label_scope import LabelScope
from server.core.per_item_scope import Items, PerItemScope, Rows
from tests.analyzer.cases import legs, planes, search
from tests.analyzer.cases._common import (
    AGENT,
    KEPT_SETS,
    MODEL,
    NARROWING,
    NS,
    ORG,
    OWN_ACTOR,
    SMALL_VEC,
    label_for,
    rows_by_substring,
)
from tests.analyzer.corpus import Case, Drive, RecordingCH

FORMS = ("unheld", "unread")

# The ranked legs of memory.search and the reads beside them, each driven again under
# "own".
_OWN_BASES = (
    "vector_search.bm25_hybrid_codes_first",
    "vector_search.fact_leg",
    "vector_search.fact_leg_codes_first",
    "vector_search.planes",
    "search_trace",
    "pool.set_chunk_rows",
    "chunk_leg",
    "lexical_fallback",
    "key_match",
    "named_key",
    "replaced_facts",
    "anchor_pool.tag_filters",
    "digest_descent",
    "memory_repo.past_time",
    # Reads beside search that render the condition on the memory table or its search
    # documents: the identifier and chunk lookups, the curation outline, the curator's and
    # `memory.inspect`'s reports and the pull-request decisions' reads.
    "memory_repo.finders",
    "handlers.memory_curation",
    "curator_status",
    "memory_inspect",
    "undecided_pr_decisions",
)

# The cases whose statements read memory rows through a converted read, each at most half
# the combination cap, so its product with `FORMS` stays under it. A case whose reads take
# the namespace names alone (key match's pre-check) renders one shape under every form.
_BASES = (
    "vector_search.bm25_hybrid_codes_first",
    "vector_search.tag_filters",
    "vector_search.served_flags",
    "vector_search.date_window",
    "vector_search.rank_terms.filters",
    "vector_search.fact_leg",
    "vector_search.fact_leg_codes_first",
    "vector_search.windows",
    "vector_search.planes",
    "search_trace",
    "pool.set_chunk_rows",
    "chunk_leg",
    "lexical_fallback",
    "key_match",
    "key_match.category",
    "named_key",
    "replaced_facts",
    "anchor_pool.tag_filters",
    "digest_descent",
    "digest_descent.category",
    "memory_repo.reads",
    "memory_repo.related",
    "memory_repo.past_time",
    "memory_repo.live_revisions",
    "memory_repo.finders",
    "handlers.namespace_inventory",
    "handlers.namespace_worklist",
    "served.sums",
    "handlers.memory_curation",
    "handlers.memory_query",
    "handlers.memory_ops",
    "handlers.memory_for_file",
    "handlers.memory_proposals",
    "memory_proposals",
    "memory_inspect",
    "memory_list_score",
    "memory_list_instruction_filters",
    "curator_status",
    "scope_decisions.reads",
    "served_excerpts",
    "review_queue",
    "undecided_pr_decisions",
    "deep_evidence",
    "source_bodies",
    "evidence_support",
    # the namespace's event refs, read beside the heads that hide them
    "event_refs.reads",
)


async def _load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
    return label_for(targets)


@contextmanager
def _installed(load: label_scope.Loader) -> Iterator[None]:
    """`load` as the label scope loader inside the block. `install` also sets the check that
    every org may hold labelled rows; both are put back after the block, so no later case or
    test reads every org as one that may hold them."""
    previous = label_scope._loader, label_scope._labels_possible
    label_scope.install(load)
    try:
        yield
    finally:
        label_scope._loader, label_scope._labels_possible = previous


@contextmanager
def _narrowed(form: str) -> Iterator[None]:
    """The loader and the scope of a leg driven alone, both under `form`; "own" under the
    rows an earlier release's client's search serves."""
    token = NARROWING.set(form)
    rows = PerItemScope(Items.ADMITTED, Rows.OWN, own_actor=OWN_ACTOR)
    own = per_item_scope.bound(rows) if form == "own" else nullcontext()
    try:
        with _installed(_load), own:
            yield
    finally:
        NARROWING.reset(token)


async def _search_side_reads(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The reads of the found rows beside the legs: their tags, the entities the mention
    boost weighs, and their usage counters, the last two for a read of every user and
    session and for one bounded to a user, a session and a session set."""
    from types import SimpleNamespace

    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import payload, ranking
    from server.memory.app.search_tag_filter import read_row_tags

    await read_row_tags(ORG, [NS], ["k"])
    bounded = {"user_id": "alice", "session_id": "s1", "session_ids": ["s1", "s2"]}
    for bound in ({}, bounded):
        input = MemorySearchInput(
            org=ORG, namespace=NS, query="deploy window", mention_boost=0.5, **bound
        )
        hit = SimpleNamespace(memory_key="k", entities=None)
        ctx = SimpleNamespace(input=input, all_hits=[hit], namespaces=[NS], actual_work={})
        await ranking._apply_mention_boost(ctx)  # type: ignore[arg-type]
        # The counters of a bounded read are also those of its agent and its run.
        counted = input.model_copy(update={"agent": AGENT, "run_id": "run-1"} if bound else {})
        await payload._usage_rows(ch, ORG, [NS], ["k"], **payload._usage_scope(counted))  # type: ignore[arg-type]


async def _parent_classes(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The read of a chunk's parent classes that memory.get and memory.ask run after their
    chunk reads, and under memory.ask's hold the read of the turns a chunk whose row
    stores no class copies."""
    from server.memory.domain import probation
    from server.memory.store import lookups

    chunk = {"memory_key": "chunk:s1:0", "parent_memory_key": "k1", "agent": "a", "user_id": "-"}
    every: dict[str, Any] = {
        "agent": "*",
        "user_id": None,
        "session_id": None,
        "session_ids": [],
        "run_id": None,
    }
    await lookups.with_parent_classes([chunk], org=ORG, namespace=NS, ch=ch, **every)
    with probation.holding_out(True):
        await lookups.with_parent_classes([chunk], org=ORG, namespace=NS, ch=ch, **every)


async def _duplicate_reads(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The reads a search's duplicate and successor steps judge its pooled rows by: their
    status, the canonicals and successors they name, and the ids a read may show."""
    import server.memory.store as M
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.domain.search_types import RowKey

    rows = [RowKey(NS, "a", "-", "-", "k1"), RowKey(NS, "a", "-", "-", "k2")]
    ids = ["00000000-0000-0000-0000-000000000001"]
    await M.status_by_rows(ORG, rows, scope=WHOLE_NAMESPACE, ch=ch)
    await M.canonical_rows_by_ids(ORG, [NS], ids, scope=WHOLE_NAMESPACE, ch=ch)
    await M.superseded_successors(ORG, rows[:1], scope=WHOLE_NAMESPACE, ch=ch)
    await M.successor_ids(ORG, [NS], ids, scope=WHOLE_NAMESPACE, ch=ch)
    await M.read_ids_in_scope(ORG, [NS], ids, scope=WHOLE_NAMESPACE, ch=ch)


def _under_forms(drive: Drive) -> Drive:
    async def narrowed(ch: RecordingCH, c: dict[str, Any]) -> None:
        with _narrowed(c["label"]):
            await drive(ch, c)

    return narrowed


async def _health_and_profile(ch: RecordingCH, c: dict[str, Any]) -> None:
    """memory.health's scan of the live rows and the profile render: no handler case
    drives either. The render runs again under a request that serves no document and
    counts, in a namespace whose shadow holds a label set that carries items, which first
    reads the label sets the shadow's sections carry."""
    from server.auth import namespace_labels
    from server.auth.namespace_labels import ShadowSet, ShadowSets
    from server.memory.api.models_admin import MemoryHealthInput
    from server.memory.api.models_profile import ProfileRenderInput
    from server.memory.app import health
    from server.memory.app.profile import handle_profile_render

    async def carrying(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {s: ShadowSets((ShadowSet(1, ("ops#1",), 1, 1),)) for s in shadows}

    await health._live_rows(
        MemoryHealthInput(org=ORG, namespace=NS), datetime(2026, 1, 1, tzinfo=UTC).date()
    )
    render = ProfileRenderInput(org=ORG, namespace=NS, agent="bot")
    await handle_profile_render(render)
    loaded = namespace_labels.shadow_sets
    namespace_labels.shadow_sets = carrying
    try:
        with per_item_scope.bound(PerItemScope(Items.NONE, Rows.OWN, counts=True)):
            await handle_profile_render(render)
    finally:
        namespace_labels.shadow_sets = loaded


async def _keys_and_decision_tally(ch: RecordingCH, c: dict[str, Any]) -> None:
    """memory.keys' one read of the namespace and the decision tally per document: the
    cases that drive them under the plain filter drive many reads besides."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory import store as M
    from server.memory.store.document_decisions import decisions_by_document

    await M.live_keys(ORG, NS, scope=WHOLE_NAMESPACE, limit=10, ch=ch)
    await decisions_by_document(ORG, NS, ["docs/a.md"], scope=WHOLE_NAMESPACE, ch=ch)


async def _by_id(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The reads by id that resolve versions with argMax, which select the newest version's
    label columns and test them in the HAVING, and the id resolution of one namespace and
    of every namespace, which selects them to judge each head."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import conflicts, reads

    ids = ["00000000-0000-0000-0000-000000000001"]
    await reads.statuses_by_ids(ORG, NS, ids, scope=WHOLE_NAMESPACE, ch=ch)
    await reads.versions_by_ids(ORG, NS, ids, scope=WHOLE_NAMESPACE, ch=ch)
    await conflicts.ids_in_scope(ch, ORG, NS, ids, WHOLE_NAMESPACE)
    await reads.live_heads(ORG, ids, [NS], strong=True, ch=ch)
    await reads.live_heads(ORG, ids, strong=True, ch=ch)


async def _record_writers(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The writer and key of each active record a record read asks, whose memory row it
    judges the record by, then that row's label columns: read only under a scope that
    leaves rows out, which no handler case drives the record reads under. A read by id
    alone, and one keyed by the records' schema and keys. Then where the record history
    starts, which leaves out the versions of the active records those rows hide, the
    record conflicts, whose rows quote only records the request reads, of the namespace
    and of a schema's key, then with the records of a user an erasure's fence holds left
    out, under the scope and under one that leaves out no row, and with the decision
    extractor's records left out, as a person erasure's fence leaves them out, under each
    scope, alone and beside a user's; and memory.record.query's page, which leaves out those
    records before its LIMIT: with no time field, with no predicate and with one, and at a
    past record time and about a world time. Each of those statements also leaves out the
    record of a memory whose row is `high` in any version, as do the reads driven last:
    the versions a record history reads, what a read of them, and a query's page, left
    out for an audience, and a record write's read of the versions of the writer of the
    record it folds onto. Under the Postgres authority a page of conflict rows is
    followed by a read of the writers of the records it quotes, whose memory heads there
    then judge them."""
    from server.core import pg
    from server.core.past_time import Instants
    from server.memory import store as M
    from server.memory.api.models_records import (
        MemoryRecordConflictsInput,
        MemoryRecordQueryInput,
    )
    from server.memory.app import past_time_records, records
    from server.memory.store import record_query

    await record_query.hidden_records(ORG, NS, [_RECORD_ID], ch=ch)
    await record_query.hidden_records(
        ORG, NS, [_RECORD_ID], schema_name="vendor", memory_keys=["k1"], ch=ch
    )
    label = await label_scope.scope(ORG, [NS])
    await record_query.record_history_start(ORG, NS, label, ch=ch)
    conflicts = MemoryRecordConflictsInput(org=ORG, namespace=NS)
    await record_query.record_conflicts(conflicts, label, ch=ch)
    keyed = conflicts.model_copy(update={"schema_name": "vendor", "memory_key": "k1"})
    await record_query.record_conflicts(keyed, label, ch=ch)
    fenced = ["erased-user"]
    await record_query.record_conflicts(conflicts, label, fenced, ch=ch)
    await record_query.record_conflicts(conflicts, LabelScope(targets=(NS,)), fenced, ch=ch)
    await record_query.record_conflicts(
        conflicts, LabelScope(targets=(NS,)), fenced_extractor=True, ch=ch
    )
    await record_query.record_conflicts(conflicts, label, fenced_extractor=True, ch=ch)
    await record_query.record_conflicts(conflicts, label, fenced, fenced_extractor=True, ch=ch)
    await record_query.record_conflicts(
        conflicts, LabelScope(targets=(NS,)), fenced, fenced_extractor=True, ch=ch
    )
    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name="vendor")
    await records._matching(query, label)
    await records._matching(query.model_copy(update={"filters": {"a": "x"}}), label)
    record_ns = 1_700_000_000_000_000_000
    await past_time_records.query_at(query, Instants("record", record_ns))
    world = datetime(2026, 1, 1, tzinfo=UTC)
    await past_time_records.query_at(query, Instants("world", record_ns, world=world))
    await records._record_rows(ORG, NS, [_RECORD_ID], history=True)
    await record_query.history_audience_cost(ORG, NS, _RECORD_ID, label, ch=ch)
    # Sent under a scope that leaves out no row alone (`records._beside_audience_cost`).
    await record_query.audience_cost(query, LabelScope(targets=(NS,)), ch=ch)
    await M.high_identity_keys(ORG, NS, [(ORG, NS, "bot", "-", "-", "k1")], ch=ch)
    quoting = {"schema_name": "vendor", "memory_key": "k1", "prid": _RECORD_ID, "irid": _RECORD_ID}
    with patch.object(pg, "enabled", return_value=True):
        await record_query.quoting_served(ORG, NS, [quoting], ch)


async def _decision_records(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The decision reads that judge an active record by its writer's memory row too, a
    term rendered only under a scope that leaves rows out, which no handler case drives
    them under: the active records of a key, of the namespace's own rows too, with the
    label columns of each writer's row, and a version read by key and id."""
    from server.memory.store import records as record_store

    await record_store.active_decision_records(ORG, NS, ["decision:k"], ch=ch)
    await record_store.active_decision_records(ORG, NS, ["decision:k"], own_rows=True, ch=ch)
    await record_store.active_decision_records(ORG, NS, ["decision:k"], writer_labels=True, ch=ch)
    await record_store.decision_record_versions(ORG, NS, [("decision:k", _RECORD_ID)], ch=ch)


async def _mentor_records(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The insights mentor's count of a namespace's active records, which judges a record by
    its writer's memory row too: the mentor hands its statements the scope it resolved for
    its caller, which no handler case drives under a scope that leaves rows out."""
    from server.insights.store.mentor import ProfileReads

    reads = ProfileReads(
        ORG,
        NS,
        "a",
        86400,
        ops=dict.fromkeys(("sets", "gets", "searches", "packs", "reads"), ()),
        limits=dict.fromkeys(("ttl", "large", "huge", "advisory", "clip", "episodic_chars"), 1),
        scope=await label_scope.scope(ORG, [NS]),
        ch=ch,
    )
    await reads.active_records()


_RECORD_ID = "00000000-0000-4000-8000-000000000002"


async def _record_label_sets(ch: RecordingCH, c: dict[str, Any]) -> None:
    """memory.record.query under a scope that reads a label set of the derived shadow and
    leaves out no removal: with no time field, and at a past record time and about a world
    time, whose statement serves only the records the request reads now, then, its page
    empty, where the record history starts, counted over those records alone."""
    from server.core.past_time import Instants
    from server.memory.api.models_records import MemoryRecordQueryInput
    from server.memory.app import past_time_records, records

    label = await label_scope.scope(ORG, [NS])
    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name="vendor")
    await records._matching(query, label)
    record_ns = 1_700_000_000_000_000_000
    await past_time_records.query_at(query, Instants("record", record_ns))
    world = datetime(2026, 1, 1, tzinfo=UTC)
    await past_time_records.query_at(query, Instants("world", record_ns, world=world))


async def _record_audience(ch: RecordingCH, c: dict[str, Any]) -> None:
    """memory.record.query, with no predicate and with one, and memory.record.history for
    an audience that narrows the read, under a scope whose shadow holds a set the audience
    withheld: the records and versions written for no one user, and beside each read what
    the audience cost it, the rows of that set and those written for one user."""
    from server.auth import reach
    from server.memory.api.models_records import MemoryRecordHistoryInput, MemoryRecordQueryInput
    from server.memory.app import records

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        key = None if targets is None else tuple(sorted(set(targets)))
        return LabelScope(targets=key, withhold={naming.shadow_of(t): (11,) for t in key or (NS,)})

    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name="vendor")
    group = reach.Audience("group", name="g", sent="group:g")
    with _installed(load), reach.bound(reach.Reach(org=ORG, audience=group), metered=False):
        await records.handle_memory_record_query(query)
        await records.handle_memory_record_query(query.model_copy(update={"filters": {"a": "x"}}))
        await records.handle_memory_record_history(
            MemoryRecordHistoryInput(org=ORG, namespace=NS, record_id=_RECORD_ID)
        )


# One active record with a key, so its writer's row is read.
_RECORD_WRITERS = rows_by_substring(
    {
        "identity_agent AS agent, user_id": [
            {
                "rid": _RECORD_ID,
                "org": ORG,
                "namespace": NS,
                "agent": "bot",
                "user_id": "-",
                "session_id": "-",
                "memory_key": "k1",
            }
        ]
    }
)


# An open publication request naming the reader: the version of a kept row its reads admit.
_REQUESTED = label_scope.RequestedRow("00000000-0000-0000-0000-000000000001", 7, "a" * 64, NS)
_REQUEST_ROWS = rows_by_substring(
    {
        # The org's open requests by holder, so the holder's count is above 0.
        "ARRAY JOIN holders": [{"holder": "h@acme.example", "ids": ["r1"]}],
    }
)


async def _requested(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A holder's reads of a requested row: the open requests naming it, a row's requests,
    one request by id and a person's declined ones, then a read by id and the live heads
    under a scope whose shadow admits the requested version by its memory id, label set and
    content hash."""
    from server.auth import namespace_labels
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import publication_requests, reads

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        key = None if targets is None else tuple(sorted(set(targets)))
        shadows = {naming.shadow_of(t): (_REQUESTED,) for t in key or (NS,)}
        return LabelScope(targets=key, requested=shadows)

    await namespace_labels.open_requests_for(ORG, "h@acme.example")
    await publication_requests.of_row(ORG, _REQUESTED.memory_id)
    await publication_requests.by_id(ORG, "r1")
    await publication_requests.declined_for(ORG, ["x@acme.example"], 10)
    with _installed(load):
        await reads.get_by_id(_REQUESTED.memory_id, scope=WHOLE_NAMESPACE, org=ORG, namespace=NS)
        await reads.live_heads(ORG, [_REQUESTED.memory_id], [NS], strong=True, ch=ch)


async def _withheld_count(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The counts of the rows an audience withheld for their label: a knowledge
    namespace's scan of those shadow chunks, their ranking from their text and their order
    by date (`search._label_withheld` with `search._nearest_ranked`,
    `lexical_leg.ranked_in` and `search._recent_ranked`), and a memory namespace's fact
    leg, with the lexical recall beside it, over those rows alone
    (`label_scope.withheld_scope`)."""
    from server.knowledge.app import lexical_leg
    from server.knowledge.app import search as knowledge_search

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        key = None if targets is None else tuple(sorted(set(targets)))
        return LabelScope(targets=key, withhold={naming.shadow_of(t): (11,) for t in key or (NS,)})

    query = knowledge_search.HybridSearchQuery(
        org=ORG,
        namespaces=(NS,),
        embedding_model=MODEL,
        query_vec=SMALL_VEC,
        top_k=4,
        counts_labels=True,
    )
    words = dataclasses.replace(query, tokens=["renewal"], idfs=[1.0], avgdl=3.0)
    with _installed(load):
        await knowledge_search._label_withheld(
            query, "knowledge_vector", functools.partial(knowledge_search._nearest_ranked, ch)
        )
        await knowledge_search._label_withheld(
            words, "knowledge_lexical", functools.partial(lexical_leg.ranked_in, ch)
        )
        await knowledge_search._label_withheld(
            dataclasses.replace(words, recent=True),
            "knowledge_lexical",
            functools.partial(knowledge_search._recent_ranked, ch),
        )
        withheld = label_scope.withheld_scope(await load(ORG, (NS,)))
    await search._vector_search(
        ch,
        search._q(search_mode="hybrid", execution_planes=["fact", "lexical"], label=withheld),
    )


async def _cascade_counts(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The decision cascade's counts of a namespace's edges, of one source's and of
    several sources' at once, under the scope a count loads (`_served_edges`): the
    loader's install says every org may hold a labelled row."""
    from server.memory.store import decision_sources

    scope = label_scope.without_requested(await label_scope.scope(ORG, [NS]))
    await decision_sources.cascade_counts(ORG, NS, scope=scope, ch=ch)
    await decision_sources.cascade_counts(ORG, NS, scope=scope, source_name="drive", ch=ch)
    await decision_sources.cascade_by_sources(ORG, NS, ["drive", "notes"], scope=scope, ch=ch)


async def _superseded_lists(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A list by time and a folder with `include_superseded`, and a stale list's page with
    no document filter and with one that keeps deleted documents, of one namespace and of
    two: the loader's install says every org may hold a labelled row, so each statement
    judges a deleted row across each target and its derived shadow
    (`documents._judged_sql`)."""
    from server.knowledge.store import document_marks, documents

    for names in ([NS], [NS, "n2"]):
        await documents.list_with_chunk_counts(
            ORG, names, include_superseded=True, uri_prefixes=["doc://"], ch=ch
        )
        await documents.directory_entries(
            ORG, names, prefix="doc://", limit=50, include_superseded=True, ch=ch
        )
        filtered = await documents.documents_term(
            ORG,
            names,
            include_superseded=True,
            tag_filter=None,
            tags_none=["draft"],
            dated=None,
            property_equals=None,
            exclude_replaced=False,
            exclude=None,
            uri_prefixes=["doc://"],
        )
        for term in (None, filtered):
            await document_marks.stale_page(
                ORG,
                names,
                repo_id="",
                after=document_marks.STALE_START,
                limit=10,
                uri_prefixes=["doc://"],
                documents_term=term,
                ch=ch,
            )


async def _open_marks(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The weekly reminder's count of a namespace's open marks: over the marks alone under
    the plain filter, and over those of the documents the scope reads under one that leaves
    rows out (`document_marks.open_summary`)."""
    from server.knowledge.store import document_marks

    await document_marks.open_summary(ORG, NS, ch=ch)


async def _count_carriers(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.store import label_removals

    await label_removals.count_carriers(ORG, NS, ["team#0:everyone"])
    await label_removals.distinct_carried(ORG, NS)


async def _served_sums_split(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The Flow summary's served sums over a namespace the request reads plainly beside one
    whose removal it does not hold: the first summed from the ledger alone, the second
    matched to its rows, in one statement."""
    from server.memory.store import served

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        key = None if targets is None else tuple(sorted(set(targets)))
        unheld = {NS: ("team#0:everyone",)} if NS in (key or ()) else {}
        return LabelScope(targets=key, unheld=unheld)

    with _installed(load):
        await served.read_sums(ORG, [NS, "other"], datetime(2026, 1, 1, tzinfo=UTC).date(), ch=ch)


async def _carried_removals(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.store import label_sets

    await label_sets.carried_removals()


async def _list_watermark(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A list's change watermark: the newest version among the namespace's rows a scope
    reads, less those a removal entry the request does not hold leaves out, and among the
    rows of the sets it reads in the namespace's shadow and of a person's kept sets alone;
    each inside a read scope bound to a user's session, and with none."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
    from server.memory.store import reads

    label = LabelScope(
        targets=(NS,), shadows={naming.shadow_of(NS): (3, 4)}, unheld={NS: ("team#0:everyone",)}
    )
    session = ReadFilters(scope="own_session", user_id="u1", session_id="s1")
    for within in (WHOLE_NAMESPACE, session):
        await reads.namespace_version(ORG, NS, label=label, scope=within, ch=ch)
        await reads.readable_shadow_version(ORG, label, scope=within, ch=ch)
        await reads.readable_shadow_version(ORG, label, kept_sets=(3,), scope=within, ch=ch)


async def _not_held(_org: str, _entries: Sequence[str]) -> bool:
    """The gate's answer for an entry the label scope did not find held: not held now
    (`conflict_candidates.pinned_key_holders`'s `held_now`)."""
    return False


async def _pinned_key_holders(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The pinned rows that hold a write's key, under a scope that reads one set of the
    target's shadow: an unlabelled write's in the target alone, a labelled one's beside
    them the rows of its own set (`label_scope.beside_write`). Where the shadow's sets
    could not be read, a labelled write reads no row and is refused, 503
    `label_state_unavailable`."""
    from server.memory.store import conflict_candidates
    from server.memory.store.rows import Identity

    entries = ("r1#0",)
    written = conflict_candidates.WrittenLabel(label_scope.label_identity(entries, 0), entries)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        key = None if targets is None else tuple(sorted(set(targets)))
        read = (written.label_set_id,)
        return LabelScope(targets=key, shadows={naming.shadow_of(t): read for t in key or (NS,)})

    writer = Identity(org=ORG, namespace=NS, agent="bot", user_id="alice", session_id="s1")
    with _installed(load):
        await conflict_candidates.pinned_key_holders(
            ch,
            writer,
            ["k1"],
            ["everywhere"],
            written=conflict_candidates.UNLABELLED if c["set"] == "none" else written,
            held_now=_not_held,
        )


async def _served_tags(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A native withhold's tags read of one document's address under a scope that leaves
    a row out and reads a shadow set (`documents.served_tags`): under the ClickHouse
    authority, and under the Postgres authority, whose heads of the target at one address
    and of the shadow at the other, committed and not published yet, each give their name
    a say."""
    from server.core import pg
    from server.knowledge.store import documents, pg_documents

    shadow = naming.shadow_of(NS)
    label = LabelScope(targets=(NS,), shadows={shadow: (3,)}, unheld={NS: ("team#0:everyone",)})
    uris = ["kb://a.md", "kb://b.md"]
    held = {
        NS: {"source_uri": uris[0], "namespace": NS, "label_set_id": 0},
        shadow: {"source_uri": uris[1], "namespace": shadow, "label_set_id": 3},
    }

    async def heads(
        org: str, namespace: str, asked: list[str], *, columns: Any = ()
    ) -> dict[str, pg_documents.Head]:
        row = {"version": 2, "superseded_at": None, "reach_removed": [], **held[namespace]}
        return {row["source_uri"]: pg_documents.Head(row, owed=True)}

    with (
        patch.object(pg, "enabled", return_value=c["authority"] == "postgres"),
        patch.object(pg_documents, "heads", heads),
    ):
        await documents.served_tags(ORG, label, uris, ch=ch)


async def _held_rows(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A page of a source's held list and the held values' count, each keeping a held row
    by its document's newest row under a scope that leaves rows of the namespace out
    (`held_items._label_admitted_term`). A page's position is a parameter, so a page after
    one renders the same statement."""
    from server.knowledge.store import held_items

    scope = label_for((NS,))
    await held_items.listed(ORG, NS, "handbook", ("", ""), limit=201, scope=scope, ch=ch)
    await held_items.held_counts(ORG, NS, ["handbook", "wiki"], cap=201, scope=scope, ch=ch)


async def _hold_deleted_heads(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A legal hold's page of documents, of every covered one and of those waiting, and
    its counts per source, with the tombstone a labelled write left judged by the shadow's
    rows (`documents.deleted_heads_and`): the loader's install says every org may hold a
    labelled row. A scope that reads a kept set of the shadow leaves out the other's rows
    by its own term, and one that reads no set leaves out every kept set the loader found
    there."""
    from server.knowledge.store import legal_holds

    shadow = naming.shadow_of(NS)
    sets = KEPT_SETS[:1] if c["reads"] == "a kept set" else ()
    scope = LabelScope(
        targets=(NS,), org=ORG, shadows={shadow: sets}, kept={shadow: frozenset(KEPT_SETS)}
    )
    with _installed(_load):
        for waiting in (False, True):
            await legal_holds.documents_page(
                ORG,
                NS,
                7,
                after="",
                limit=101,
                waiting_only=waiting,
                scope=scope,
                deleted_heads=True,
                ch=ch,
            )
        await legal_holds.on_hold_by_source(ORG, NS, scope=scope, deleted_heads=True, ch=ch)


def cases() -> list[Case]:
    by_name = {c.name: c for c in [*search.cases(), *legs.cases(), *planes.cases()]}
    out = []
    for name in _BASES:
        base = by_name[name]
        out.append(
            Case(
                f"label.{name}",
                base.module,
                _under_forms(base.drive),
                {**base.axes, "label": FORMS},
                base.rows,
            )
        )
    out.append(
        Case(
            "label.health_and_profile",
            "server.memory.app.health",
            _under_forms(_health_and_profile),
            {"label": ("", *FORMS)},
        )
    )
    out.append(
        Case(
            "label.keys_and_decision_tally",
            "server.memory.store.reads",
            _under_forms(_keys_and_decision_tally),
            {"label": FORMS},
        )
    )
    out.append(
        Case("label.by_id", "server.memory.store.reads", _under_forms(_by_id), {"label": FORMS})
    )
    out.append(
        Case(
            "label.record_writers",
            "server.memory.store.record_query",
            _under_forms(_record_writers),
            {"label": FORMS},
            _RECORD_WRITERS,
        )
    )
    out.append(
        Case(
            "label.kept.record_query",
            "server.memory.app.past_time_records",
            _under_forms(_record_label_sets),
            {"label": ("kept",)},
        )
    )
    out.append(
        Case(
            "label.decision_records",
            "server.memory.store.records",
            _under_forms(_decision_records),
            {"label": FORMS},
        )
    )
    out.append(
        Case(
            "label.mentor_records",
            "server.insights.store.mentor",
            _under_forms(_mentor_records),
            {"label": FORMS},
        )
    )
    out.append(Case("label.requested", "server.memory.store.reads", _requested, {}, _REQUEST_ROWS))
    out.append(Case("label.withheld_count", "server.knowledge.app.search", _withheld_count, {}))
    out.append(
        Case("label.count_carriers", "server.memory.store.label_removals", _count_carriers, {})
    )
    out.append(
        Case("label.carried_removals", "server.memory.store.label_sets", _carried_removals, {})
    )
    out.append(Case("label.list_watermark", "server.memory.store.reads", _list_watermark, {}))
    out.append(
        Case(
            "label.cascade_counts",
            "server.memory.store.decision_sources",
            _under_forms(_cascade_counts),
            {"label": ("", *FORMS)},
        )
    )
    out.append(
        Case(
            "label.superseded_lists",
            "server.knowledge.store.documents",
            _under_forms(_superseded_lists),
            {"label": ("", *FORMS, "kept")},
        )
    )
    out.append(
        Case("label.served_sums_split", "server.memory.store.served", _served_sums_split, {})
    )
    out.append(
        Case(
            "label.open_marks_summary",
            "server.knowledge.store.document_marks",
            _under_forms(_open_marks),
            {"label": ("", *FORMS)},
        )
    )
    out.append(
        Case(
            "label.pinned_key_holders",
            "server.memory.store.conflict_candidates",
            _pinned_key_holders,
            {"set": ("none", "own")},
        )
    )
    out.append(
        Case(
            "label.served_tags",
            "server.knowledge.store.documents",
            _served_tags,
            {"authority": ("clickhouse", "postgres")},
        )
    )
    for name in _OWN_BASES:
        base = by_name[name]
        out.append(
            Case(
                f"label.own.{name}",
                base.module,
                _under_forms(base.drive),
                {**base.axes, "label": ("own",)},
                base.rows,
            )
        )
    out.append(
        Case(
            "label.own.search_side_reads",
            "server.memory.app.search.payload",
            _under_forms(_search_side_reads),
            {"label": ("", "own")},
        )
    )
    out.append(
        Case(
            "label.own.parent_classes",
            "server.memory.store.lookups",
            _under_forms(_parent_classes),
            {"label": ("own",)},
            # The keyed read of the turns finds none of the chunk's one link, so the read
            # of that turn by its id follows.
            rows_by_substring(
                {
                    "countIf(t.evidence_id = s.turn)": [
                        {"namespace": NS, "session_id": "s1", "chunk_index": 0, "links": 1}
                    ]
                }
            ),
        )
    )
    out.append(
        Case(
            "label.own.duplicate_reads",
            "server.memory.store.dedup",
            _under_forms(_duplicate_reads),
            {"label": ("own",)},
        )
    )
    out.append(Case("label.record_audience", "server.memory.app.records", _record_audience, {}))
    past = by_name["memory_repo.past_time"]
    out.append(
        Case(
            "label.kept.memory_repo.past_time",
            past.module,
            _under_forms(past.drive),
            {**past.axes, "label": ("kept",)},
            past.rows,
        )
    )
    out.append(
        Case(
            "label.held_rows",
            "server.knowledge.store.held_items",
            _under_forms(_held_rows),
            {"label": FORMS},
        )
    )
    out.append(
        Case(
            "label.hold_deleted_heads",
            "server.knowledge.store.legal_holds",
            _hold_deleted_heads,
            {"reads": ("a kept set", "no set")},
        )
    )
    return out
