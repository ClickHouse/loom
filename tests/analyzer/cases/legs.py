"""The additive arms and helper legs of memory.search
(server/memory/app/retrieval/, memory/app/search/,
memory/store/, memory/app/deep_evidence.py): the chunk
leg's stages, the lexical union fallback, the key-match arm, graph / triple
/ derived / summary / state / temporal fetches, the keyed memory reads."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from server.core import label_scope
from server.core.naming import key_names
from server.core.tag_sql import TagFilter
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.domain import probation
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.pack_rule import PackRule
from server.memory.domain.past_time import list_served_statuses
from server.memory.domain.search_types import SKIP_INDEX_NAMES, RowKey, TypeNames
from tests.analyzer.cases._common import (
    AGENT,
    MODEL,
    NS,
    ORG,
    VEC,
    chunk_cand,
    decision_filter,
    label_for,
    rows_by_substring,
)
from tests.analyzer.cases.search import _q
from tests.analyzer.corpus import Case, RecordingCH
from tests.unit.memory_rows import memory_head

MS = "server.memory.app.retrieval"
HS = "server.memory.app.search.sql"
MR = "server.memory.store"
DE = "server.memory.app.deep_evidence"

_AS_OF = datetime(2026, 1, 1, tzinfo=UTC)
# A caller's scope of NS that leaves out the rows carrying a removal entry it does not hold.
_REMOVED_OUT = label_scope.LabelScope((NS,), unheld={NS: ("other#1:everyone",)}, org=ORG)
# The decision filters a leg case binds (`decision_filter`).
_DECISION_KINDS = ("chat", "recorded", "person")


def _stage2_row(session: str, index: int) -> dict[str, Any]:
    from tests.unit.test_chunk_two_stage import _stage2_row as real

    return dict(real(session, index))


_CHUNK_ROWS = rows_by_substring(
    {
        "system.columns": [{"n": 1}],
        "concat('chunk:'": [_stage2_row("s1", 3), _stage2_row("s2", 0)],
        "loom.memory_chunks": [chunk_cand("s1", 3), chunk_cand("s2", 0)],
    }
)


async def _chunks(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.app.retrieval.chunks import _search_memory_chunks

    q = _q(
        entity_filter=["nate"] if c["entities"] else [],
        query_text="binoculars trip" if c["words"] else "42",
        top_k=5,
        session_ids=["s1"] if c["session_ids"] else [],
        user_id="alice" if c["user_id"] else None,
    )
    await _search_memory_chunks(ch, q, {"q": q.query_vec})


async def _chunk_graph(ch: RecordingCH, c: dict[str, Any]) -> None:
    """Stage 1 over the chunks a namespace's chunk graph proposed, under the read's
    identity and parent terms, the chunks named to the reads of their parents."""
    from server.memory.app.retrieval import chunks
    from server.memory.app.retrieval.memory_vector_leg import ChunkPlan

    q = _q(
        top_k=5,
        user_id="alice" if c["user_id"] else None,
        exclude_tags=["draft"] if c["exclude_tags"] else [],
    )
    params: dict[str, Any] = {"q": q.query_vec, "org": ORG, "ns": NS, "model": MODEL}
    identity = chunks._chunk_identity_pred(q, params)
    pred = f"{identity}\n{chunks._chunk_parent_pred(q, params, chunks._GRAPH_CHUNKS)}"
    plan = ChunkPlan((("s1", 3, "a" * 64, 0.1),))
    await chunks._stage_one(ch, None, "", {**params, "chunk_limit": 30}, (plan, pred))


async def _chunk_neighbours(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The chunk leg's own neighbour window, for an anchor its prefetch did not cover."""
    from server.memory.app.retrieval.chunks import _chunk_anchor_windows

    q = _q(top_k=5, user_id="alice" if c["user_id"] else None)
    params = {"q": q.query_vec, "org": ORG, "ns": NS, "model": MODEL}
    await _chunk_anchor_windows(
        ch, [("s9", 2)], prefetched=[], window_rows=[], q=q, chunk_params=params
    )


async def _recency_backfill(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The newest rows of a tag-scoped recency read, joined to the pool before the rank."""
    from server.memory.app.retrieval.pool import _recency_backfill as backfill

    q = _q(
        top_k=5,
        recency_intent=True,
        recency_pool_weight=0.5,
        tags=["kind:lesson"],
        user_id="alice" if c["user_id"] else None,
    )
    await backfill(ch, q, [])


async def _ask_bridge(ch: RecordingCH, c: dict[str, Any]) -> None:
    """memory.ask's second hop: the bridge entity's own rows, read by the key slug."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.ask.completion import bridge_rows_by_key

    asked = MemorySearchInput(
        org=ORG,
        namespace=NS,
        agent=AGENT,
        query="Where was Ambroise Dufresnel born?",
        user_id="alice" if c["user_id"] else None,
        tags=["kind:fact"] if c["tags"] else [],
    )
    await bridge_rows_by_key(asked, "Ambroise Dufresnel")


async def _ask_trust_read(ch: RecordingCH, c: dict[str, Any]) -> None:
    """memory.ask's premise check: the pinned or verified rows of the window's keys, of
    one agent or across agents, with and without a user and a session bound."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.ask.reader import _trusted_in_pool

    asked = MemorySearchInput(
        org=ORG,
        namespace=NS,
        agent=AGENT if c["agent"] else "*",
        query="Since the release shipped, what is left?",
        user_id="alice" if c["user_id"] else None,
        session_id="s1" if c["session_id"] else None,
    )
    await _trusted_in_pool(asked, [SimpleNamespace(memory_key="release_status")])


async def _search_trace(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.app.retrieval import vector_search_trace

    await vector_search_trace(_q(entity_filter=["nate"] if c["entities"] else []), ch=ch)


async def _search_trace_log(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The read of the search trace log, each row with the class of its query, and with
    the agent and run filters a caller names."""
    from server.memory.api.models_search import SearchTraceLogInput
    from server.memory.app.search.trace import handle_memory_search_trace_log

    named = {"agent": "a", "run_id": "r1"} if c["filtered"] else {}
    await handle_memory_search_trace_log(SearchTraceLogInput(org=ORG, namespace=NS, **named))


async def _lexical(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.app.retrieval.side_legs import _lexical_recall_fallback

    q = _q(
        query_text="grace hash join bucket spilling bug",
        top_k=5,
        scope=c["scope"],
        memory_type="preference" if c["memory_type"] else None,
        user_id="alice" if c["user_id"] else None,
        tags=["kind:lesson"] if c["tags"] else [],
    )
    # a full ranking of two rows at two scores: the rows above the cut and at it are read
    await _lexical_recall_fallback(ch, q, limit=2, max_distance=0.9)


def _ranked_row(key: str, score: float) -> dict[str, Any]:
    return {
        "agent": AGENT,
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "lex_score": score,
    }


_LEXICAL_ROWS = rows_by_substring(
    {"ORDER BY lex_score DESC": [_ranked_row("k1", 2.0), _ranked_row("k2", 1.0)]}
)


def _leg_input(c: dict[str, Any]) -> Any:
    """A request as the handler's leg predicates read it (agent, run, tags, a decision
    read's filter). `tags` is False, True (any one tag) or "every" (every one of two, with
    an excluded tag, for the checkout of one repository); `decision` a `decision_filter`
    kind."""
    from types import SimpleNamespace

    every = c.get("tags") == "every"
    tags: list[str] = []
    if every:
        tags = ["kind:lesson", "kind:fact"]
    elif c.get("tags"):
        tags = ["kind:lesson"]
    return SimpleNamespace(
        org=ORG,
        namespace=NS,
        agent=AGENT if c.get("agent") else "*",
        run_id="r" if c.get("run_id") else "",
        scope="private",
        memory_type="procedural" if c.get("typed") else None,
        category="instructions" if c.get("typed") else "",
        tags=tags,
        tags_soft=False,
        tags_every=every,
        exclude_tags=["wip"] if every else [],
        _repo_tags=("repo:0123456789",) if every else (),
        include_duplicates=None,
        _decision_filter=decision_filter(c.get("decision", "")),
    )


# The entity names an `entity_type` search binds on a leg (`SearchQuery.entity_names`): a
# few, bound with `hasAny`, or more than `SKIP_INDEX_NAMES`, bound with `arrayExists`
# (the anchor pool alone: the term is built the same way on every leg, and the label
# forms that multiply the other legs' cases would pass the cap).
_ETYPE = {
    "few": TypeNames(("acme", "globex")),
    "many": TypeNames(tuple(f"entity-{i:03d}" for i in range(SKIP_INDEX_NAMES + 1))),
}


def _etype(c: dict[str, Any]) -> TypeNames | None:
    return _ETYPE.get(c.get("entity_type") or "")


async def _anchor_pool(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The entity / temporal anchor pool, with the tag, agent and entity type filters."""
    from server.memory.app.search.sql import _anchor_pool_where, anchor_pool_sql

    params: dict[str, Any] = {"org": ORG, "limit": 30, "qv": VEC, "model": MODEL}
    where = _anchor_pool_where(_leg_input(c), params, label_for([NS]), _etype(c))
    preds = []
    if c["entities"]:
        params["ents"] = ["nate"]
        preds.append("hasAny(e.entities, {ents:Array(String)})")
    if c["dates"]:
        params["anchor_dates"] = ["2026-01-01"]
        preds.append(
            "arrayExists(d -> (e.temporal_anchor IS NOT NULL AND abs(dateDiff('day', e.temporal_anchor, "
            "parseDateTimeBestEffortOrNull(d))) <= 14) OR (e.valid_at IS NOT NULL AND "
            "abs(dateDiff('day', e.valid_at, parseDateTimeBestEffortOrNull(d))) <= 14), {anchor_dates:Array(String)})"
        )
    if not preds:
        return
    await ch.query_all(
        anchor_pool_sql(" AND ".join(where) + " AND (" + " OR ".join(preds) + ")", params["limit"]),
        params,
    )


async def _digest_descent(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The digest descent's per-session read, with the tag and entity type filters."""
    from server.memory.app.search.sql import _digest_descent_where, digest_descent_sql

    params: dict[str, Any] = {"org": ORG, "sid": "s1", "k": 5, "qv": VEC, "model": MODEL}
    where = _digest_descent_where(_leg_input(c), params, label_for([NS]), _etype(c))
    await ch.query_all(digest_descent_sql(" AND ".join(where)), params)


_KEY_PARAMS = {
    "org": ORG,
    "model": MODEL,
    "agent": AGENT,
    "run_id": "r",
    "stems": ["task", "worktre", "path"],
    "limit": 30,
    "min_strength": 0.5,
    "qv": [0.0] * 8,
    "pool_keys": ["user_task_worktree", "user_task_status"],
}


async def _key_match(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.app.search.sql import (
        _key_match_where,
        key_match_component_sql,
        key_match_sql,
    )

    params: dict[str, Any] = dict(_KEY_PARAMS)
    label = label_for([NS])
    where = " AND ".join(
        _key_match_where(_leg_input({**c, "agent": True}), params, label, _etype(c))
    )
    names_only = label_scope.key_sql(label, params)
    if c["component"]:
        # The search fills the component's label columns (`key_match._key_match_rows`).
        sql = label_scope.fill(key_match_component_sql(where, names_only), label, params)
    else:
        sql = key_match_sql(where, names_only)
    await ch.query_all(sql, params)


async def _named_key(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.app.search.sql import named_key_sql

    q = _q(
        scope=c["scope"],
        reviewed_only=c["reviewed"],
        user_id="alice" if c["user"] else None,
        entity_names=_etype(c),
        decision_filter=decision_filter(c.get("decision", "")),
    )
    sql, params = named_key_sql(q, "billing/invoices", per_key=1)
    await ch.query_all(sql, params)


async def _key_match_precheck(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The keys-only pass before the key-match arm, over the rows the arm may reach: every
    row of the namespace, or those of a named agent (with the shared rows), a user, a
    session and a session set."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.sql import key_match_precheck_sql, key_match_precheck_where

    bound: dict[str, Any] = (
        {"agent": AGENT, "user_id": "alice", "session_id": "s1", "session_ids": ["s1", "s2"]}
        if c["bounded"]
        else {}
    )
    read = MemorySearchInput(org=ORG, namespace=NS, query="deploy window", **bound)
    params: dict[str, Any] = {"org": ORG, "stems": _KEY_PARAMS["stems"]}
    names = label_scope.key_sql(label_for([NS]), params)
    reach = key_match_precheck_where(read, params)
    await ch.query_all(key_match_precheck_sql(names, reach), params)


async def _replaced_facts(ch: RecordingCH, c: dict[str, Any]) -> None:
    """What the found facts replaced, under the fact leg's own conditions."""
    from server.memory.app.search.sql import replaced_facts_sql
    from server.memory.domain.search_sql import _build_where, names_key_sql

    q = _q(
        include_superseded=True,
        category="storage" if c["category"] else "",
        user_id="alice" if c["user_id"] else None,
    )
    where, params = _build_where(q)
    names = names_key_sql(q, params, alias="")
    params |= {"qv": params.pop("q"), "page": [RowKey(NS, AGENT, "-", "-", "engine")]}
    await ch.query_all(replaced_facts_sql(" AND ".join(where), names), params)


async def _superseded_naming(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The replaced facts that use a name of the query, under the fact leg's conditions."""
    from server.memory.app.search.sql import superseded_naming_sql
    from server.memory.domain.replaced_names import names as names_of
    from server.memory.domain.search_sql import _build_where, names_key_sql
    from server.memory.store.names_replaced import naming_sql

    q = _q(include_superseded=True, user_id="alice" if c["user_id"] else None)
    where, params = _build_where(q)
    names = names_key_sql(q, params, alias="")
    uses = naming_sql(names_of(c["query"]), params)
    params["qv"] = params.pop("q")
    await ch.query_all(superseded_naming_sql(" AND ".join(where), names, uses), params)


async def _graph_legs(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.app.retrieval import (
        fetch_derived_aggregate,
        fetch_graph_neighbors,
        fetch_triple_matched_memories,
    )

    acc = ["n", "n2"] if c["accessible"] else None
    await fetch_graph_neighbors(
        ch,
        org=ORG,
        namespace=NS,
        seed_entities=["clickhouse", "nate"],
        hops=c["hops"],
        hub_skip_degree=0 if c["triples"] else 500,
        accessible_namespaces=acc,
    )
    await fetch_triple_matched_memories(
        ch,
        org=ORG,
        namespace=NS,
        query_triples=[("user", "likes", "tea")],
        verb_sets=[["likes", "enjoy"]] if c["triples"] else None,
    )
    await fetch_derived_aggregate(
        ch,
        org=ORG,
        namespace=NS,
        subject="user",
        predicate="likes" if c["triples"] else None,
        category="food" if c["hops"] == 2 else None,
        object_like="tea" if c["triples"] else None,
        subject_canonical_expanded=["user", "me"] if c["accessible"] else None,
        since=_AS_OF if c["accessible"] else None,
        rule=_PACK_RULE if c["accessible"] else None,
        probation=c["triples"],  # as memory.ask's searches read it
        session_id=None,
        session_ids=[],
        run_id="run-1" if c["accessible"] else None,
        agent="*",
        user_id=None,
    )


# What a pack asks its computed rows to rest on: the memories it would serve.
_PACK_RULE = PackRule(ServeLine(), ("repo:0123456789",))
# A search's hard tag filter at its widest: every one of two tags, none of another.
_SUMMARY_TAGS = TagFilter(("kind:lesson", "kind:fact"), "exact_all", ("wip",))


async def _summary_legs(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.app.retrieval import (
        fetch_current_state_observation,
        fetch_entity_summaries,
        fetch_session_summaries,
        fetch_temporal_diff,
    )

    user = "alice" if c["user_id"] else None
    await fetch_session_summaries(
        ch,
        org=ORG,
        namespace=NS,
        agent=AGENT,
        user_id=user,
        query_vec=VEC,
        embedding_model=MODEL,
        run_id="run-1" if c["user_id"] else None,
        session_id=None,
        session_ids=[],
    )
    await fetch_entity_summaries(
        ch,
        org=ORG,
        namespace=NS,
        agent=AGENT,
        user_id=user,
        query_vec=VEC,
        embedding_model=MODEL,
        entity_filter=["nate"],
    )
    # The observation and the date difference of a read bounded to a user are bounded to
    # a session and a session set here too.
    sessions: dict[str, Any] = (
        {"session_id": "s1", "session_ids": ["s1", "s2"]}
        if c["user_id"]
        else {"session_id": None, "session_ids": []}
    )
    await fetch_current_state_observation(
        ch,
        org=ORG,
        namespace=NS,
        agent=AGENT,
        user_id=user,
        query_vec=VEC,
        embedding_model=MODEL,
        entity_filter=["nate"],
        tag_filter=_SUMMARY_TAGS if c["tag_filter"] else None,
        run_id="run-1" if c["user_id"] else None,
        **sessions,
    )
    await fetch_temporal_diff(
        ch,
        org=ORG,
        namespace=NS,
        agent=AGENT,
        user_id=user,
        operand_vecs=[VEC, VEC],
        embedding_model=MODEL,
        observation_date="2026-01-01" if c["observed"] else None,
        to_observation=c["observed"],
        run_id="run-1" if c["user_id"] else "",
        tag_filter=_SUMMARY_TAGS if c["tag_filter"] else None,
        **sessions,
    )


async def _related_by_entities(ch: RecordingCH, c: dict[str, Any]) -> None:
    """memory.related past its source row: the namespace scan of the rows sharing an
    entity, then the excerpts of the matches."""
    from server.memory import store as M
    from server.memory.store import Identity

    ident = Identity(org=ORG, namespace=NS, agent=AGENT, user_id="-", session_id="-")
    await M.find_related_by_entities(ident, "k1", ch=ch, scope=WHOLE_NAMESPACE)


_RELATED_ROWS = rows_by_substring(
    {
        "SELECT entities, sensitivity": [{"entities": ["alice"], "sensitivity": "low"}],
        "AS overlap_count": [
            {
                "memory_id": "00000000-0000-0000-0000-000000000001",
                "memory_key": "k2",
                "memory_type": "decision",
                "version": 1,
                "agent": AGENT,
                "user_id": "-",
                "session_id": "-",
                "shared_entities": ["alice"],
                "overlap_count": 1,
            }
        ],
    }
)


async def _memory_reads(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory import store as M
    from server.memory.store import Identity

    ident = Identity(org=ORG, namespace=NS, agent=c["agent"], user_id=c["user_id"], session_id="-")
    as_of = _AS_OF if c["as_of"] else None
    await M.get_many_by_keys(ident, ["k1", "k2"], ch=ch, scope=WHOLE_NAMESPACE)
    # What a write's label reads of the memories it cites, and of the sets they carry.
    await M.label_heads_by_keys(ident, ["k1", "k2"], ch=ch, scope=WHOLE_NAMESPACE)
    await M.label_rows_by_keys(ORG, f"{NS}~derived", ["k1", "k2"], ch=ch, scope=WHOLE_NAMESPACE)
    await M.get_by_key(
        ident,
        "k1",
        ch=ch,
        include_expired=not c["as_of"],
        include_tombstoned=c["as_of"],
        scope=WHOLE_NAMESPACE,
    )
    await M.get_by_id(
        "00000000-0000-0000-0000-000000000001",
        org=ORG,
        ch=ch,
        include_tombstoned=c["as_of"],
        include_usage_totals=c["as_of"],
        scope=WHOLE_NAMESPACE,
        namespace=NS,
    )
    await M.heads_by_ids(
        ORG, NS, ["00000000-0000-0000-0000-000000000001"], ch=ch, strong=c["as_of"]
    )
    await M.list_by_namespace(
        ident,
        memory_type="preference" if c["as_of"] else None,
        pinned_only=c["as_of"],
        key_prefix="user_" if c["as_of"] else None,
        order_by=c["order_by"],
        # memory.list's tag match (every tag, both sides lowercased), or memory.search's exact one.
        tag_filter=(
            TagFilter(("kind:lesson", "kind:fact"), "folded_all")
            if c["as_of"]
            else TagFilter(("kind:lesson",), "exact_any")
        ),
        include_tombstoned=c["as_of"],
        exclude_high_sensitivity=c["as_of"],
        ch=ch,
        include_duplicates=c["as_of"],
        include_lapsed=c["as_of"],
        exclude_transcripts=not c["as_of"],
        exclude_memory_types=[] if c["as_of"] else ["episodic", "reflection"],
        repo_tags=None if c["as_of"] else ["repo:0123456789"],
        scope=WHOLE_NAMESPACE,
    )
    await M.count_by_namespace(
        ident,
        memory_type="preference" if c["as_of"] else None,
        key_prefix="user_" if c["as_of"] else None,
        source_trace="s" if c["as_of"] else None,
        tag_filter=TagFilter(("kind:lesson", "kind:fact"), "folded_all") if c["as_of"] else None,
        created_since=as_of,
        ch=ch,
        include_duplicates=c["as_of"],
        scope=WHOLE_NAMESPACE,
    )
    await M.list_history(ident, "k1", ch=ch, scope=WHOLE_NAMESPACE)
    await M.list_history(
        ident,
        "k1",
        without=[("00000000-0000-0000-0000-000000000001", 1)],
        ch=ch,
        scope=WHOLE_NAMESPACE,
    )
    # a shadow's history, judged by its target's label scope
    shadow = ident.model_copy(update={"namespace": f"{NS}~derived"})
    await M.list_history(shadow, "k1", ch=ch, scope=WHOLE_NAMESPACE)
    await M.find_related_by_entities(ident, "k1", ch=ch, scope=WHOLE_NAMESPACE)
    # the head of each key that carries an id, and the consolidation run that names a
    # deleted id as a source at its tombstone's second
    from server.memory.store import consolidation_runs

    one = "00000000-0000-0000-0000-000000000001"
    await M.live_heads(ORG, [one], [NS], strong=c["as_of"], ch=ch)
    await consolidation_runs.merged_into(
        ORG, [(NS, one, datetime(2026, 1, 1))], strong=c["as_of"], ch=ch
    )


async def _past_time_search(ch: RecordingCH, scope: Any, record_ns: int, *, narrowed: bool) -> None:
    """The two legs of a search at another time over the as-of set: about the record
    alone, where the set applies the served statuses, expiry and validity end, and about
    a world time, where it does not; unfiltered, and with every filter of a search."""
    from server.memory.app.retrieval.lexical import _lexical_score_expr
    from server.memory.store import past_time, past_time_search

    words = _q(query_text="binoculars trip", search_mode="lexical")
    tag_filters = (
        (
            TagFilter(("kind:fact",), "exact_any"),
            TagFilter(("kind:fact", "kind:lesson"), "exact_all", ("wip",)),
        )
        if narrowed
        else (None,)
    )
    # About a world time the set also answers before 1970, which no stored start is at or
    # before, and past the end of a DateTime column, which every stored start is at or
    # before, as a list's statements do.
    worlds = (
        (
            datetime(2023, 11, 1, tzinfo=UTC),
            datetime(1960, 1, 1, tzinfo=UTC),
            datetime(2200, 1, 1, tzinfo=UTC),
        )
        if narrowed
        else (datetime(2023, 11, 1, tzinfo=UTC),)
    )
    asked = [(("active", "conflicted"), None), *((None, world) for world in worlds)]
    for (served, world), tag_filter in itertools.product(asked, tag_filters):
        search = past_time_search.SearchSet(
            query=past_time.ScopeQuery(
                org=ORG,
                namespace=NS,
                agent="bot" if narrowed else "*",
                user_id="u1" if narrowed else "*",
                session_id="s1" if narrowed else "*",
            ),
            served=served,
            memory_type="preference" if narrowed else None,
            excluded_types=() if narrowed else ("episodic", "profile", "reflection"),
            tag_filter=tag_filter,
            run_id="run-1" if narrowed else None,
            session_ids=("s1", "s2") if narrowed else (),
            exclude_keys=("k9",) if narrowed else (),
        )
        as_of = past_time_search.as_of_set(
            search,
            record_ns,
            world=world,
            scope=scope,
            label=label_for([NS]),
            since_s=1_700_000_000,
            margin_s=60,
            today=past_time_search.HeadsToday(1_700_000_000, 30 if narrowed else None),
        )
        sql, params = past_time_search.vector_leg(
            as_of, ORG, NS, MODEL, VEC, 60, label=label_for([NS])
        )
        await past_time_search.candidates(sql, params, "value_distance", ch=ch)
        score_params: dict[str, Any] = {}
        score = _lexical_score_expr(words, score_params)
        sql, params = past_time_search.words_leg(as_of, score, 60, label=label_for([NS]))
        await past_time_search.candidates(sql, params | score_params, "score", ch=ch)


# A hypothesis version the ladder reads, and the request may read (`readable`, no
# removal), so `ladder_versions` reads the kind versions' states with its second statement.
_LADDER_ROWS = rows_by_substring(
    {
        "AS aside": [
            {
                "namespace": NS,
                "reach_removed": [],
                "label_set_id": 0,
                "readable": 1,
                "agent": AGENT,
                "user_id": "-",
                "session_id": "-",
                "memory_key": "k1",
                "memory_id": "00000000-0000-0000-0000-000000000001",
                "version": 1_700_000_000_000_000_000,
                "status": "active",
                "sha256": "a" * 64,
                "actor": "",
                "memory_type": "hypothesis",
                "tombstoned_at": None,
                "invalid_at": None,
                "expires_at": None,
                "valid_to": None,
                "on_expire": "",
                "superseded_by": "",
                "duplicate_of": "",
                "verified_by": "",
                "verified_at": None,
                "verified_sha256": "",
                "redacted_at": None,
                "redaction_reason": "",
                "pinned": 0,
                "lock_mode": "",
                "lock_until": None,
                "correction": 0,
                "aside": 0,
                "moved": "",
            }
        ]
    }
)


async def _upstream_reads(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The statements of upstream notes: the watched edges out of keys and into them, the
    namespace's edge windows, the versions of keys without their text and their changes
    since a time, and the keys moved rows went to."""
    from datetime import UTC, datetime

    from server.identity.domain.read_scope import ReadFilters
    from server.memory.store import operator_edges, reads, upstream_reads

    scope = (
        ReadFilters(scope="own_session", user_id="u1", session_id="s1")
        if c["narrowed"]
        else WHOLE_NAMESPACE
    )
    await operator_edges.counted_edges(ORG, NS, ["k1", "k2"], ch=ch)
    # Every stored column of the watched edges out of one key, for an edge write to copy.
    await operator_edges.watched_edge_rows(ORG, NS, "k1", ch=ch)
    # The evidence edges out of experiments, whose hypotheses a status recompute reads.
    await operator_edges.edge_rows_out(
        ORG, NS, ["k1", "k2"], relations=("supports", "refutes", "tests", "validates"), ch=ch
    )
    # The live edges among exact triples, which an accepted link suggestion reads first.
    await operator_edges.live_between(
        ORG, NS, [("k1", "k2", "depends_on"), ("k3", "k2", "refutes")], ch=ch
    )
    # An erased user's experiment keys by namespace (the user erasure's `kinds.recompute`).
    await reads.experiment_keys_of_user(ORG, "u1", ch=ch)
    await upstream_reads.ladder_versions(ORG, NS, ["k1", "k2"], scope=scope, ch=ch)
    # `memory.chain`'s ladder, each name's list apart with its label columns, and beside it
    # the oldest version of each row the scope admits.
    await upstream_reads.ladder_versions_by_name(ORG, NS, ["k1", "k2"], scope=scope, ch=ch)
    await operator_edges.edges_into(ORG, NS, ["k1"], ch=ch)
    # The worklist's walk: each edge read, under a scope bound below the namespace, takes
    # only the edges out of keys holding a row the request reads, and a window there is
    # one statement; elsewhere a window is where it ends, then its edges.
    await operator_edges.edges_into(ORG, NS, ["k1"], scope=scope, ch=ch)
    await operator_edges.edge_window(ORG, NS, after="", rows=100_000, scope=scope, ch=ch)
    await operator_edges.window_end(ORG, NS, after="", rows=100_000, ch=ch)
    await operator_edges.counted_edge_window(ORG, NS, after="", end="k9", ch=ch)
    await operator_edges.counted_edge_window(ORG, NS, after="k9", end=None, ch=ch)
    await operator_edges.any_counted_edge(ORG, NS, scope=scope, ch=ch)
    since = datetime(2026, 1, 1, tzinfo=UTC)
    # Whether the namespace holds kind rows, and the changes with and without their states.
    await upstream_reads.holds_state_rows(ORG, NS, scope=scope, ch=ch)
    for states in (False, True):
        await upstream_reads.changed_upstreams(
            ORG,
            NS,
            {"k1": since, "k2": since},
            scope=scope,
            limit=2_000,
            states=states,
            declared={"k1": since},
            ch=ch,
        )
    # The keys the rows a move retired went to.
    moved = "00000000-0000-0000-0000-000000000001"
    await upstream_reads.keys_of_ids(ORG, NS, [moved], scope=scope, ch=ch)


async def _past_time_reads(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The statements of a read of memory at another time, whole-namespace and narrowed."""
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.store import past_time, refusals

    scope = (
        ReadFilters(scope="own_session", user_id="u1", session_id="s1")
        if c["narrowed"]
        else WHOLE_NAMESPACE
    )
    ids = [("bot", "u1", "s1", "k1"), ("bot", "u1", "s1", "k2")]
    record_ns = 1_700_000_000_000_000_000
    await past_time.versions_at(ORG, NS, ids, record_ns, scope=scope, ch=ch)
    # a list's page: the versions without their text, then the text of the ones it serves
    await past_time.versions_at(ORG, NS, ids, record_ns, scope=scope, text=False, ch=ch)
    await past_time.version_rows(ORG, NS, [(ids[0], 3), (ids[1], 1)], scope=scope, ch=ch)
    # the versions held of the keys a run was served, the versions at or below each
    # one it names with the text of those alone, today's rows of those that changed,
    # and the passages of its documents
    await past_time.ladder(ORG, NS, ["k1", "k2"], scope=scope, ch=ch)
    named = [(ids[0], 3), (ids[1], 1), (ids[0], 5)]
    await past_time.versions_naming(ORG, NS, named, whole=named[:2], scope=scope, ch=ch)
    await past_time.rows_today(ORG, NS, ids, scope=scope, ch=ch)
    from server.knowledge.store import past_time as documents_then

    await documents_then.passages_named(ORG, NS, [("doc://a", 3, 0)], [("doc://b", 4)], ch=ch)
    # whether the namespace holds a document the retired-version purge reaches
    await documents_then.holds_imported(ORG, NS, ch=ch)
    await past_time.bounds_and_heads(ORG, NS, ids, record_ns, scope=scope, ch=ch)
    # with no key asked, the directory leg alone
    await past_time.bounds_and_heads(ORG, NS, [], record_ns, scope=scope, ch=ch)
    # the erasure ledger alone, and with the sizes leg of the probes' refusal scopes
    await past_time.ledger_and_sizes(ORG, NS, 1_700_000_000, 60, [], ch=ch)
    passage = "a removed passage of more tokens than one anchor hashes, to its end"
    probes = [
        refusals.read_probe((ORG, NS, user), [passage], erasure_only=erasure_only)
        for user, erasure_only in (("u1", False), ("u1", True), ("u2", False))
    ]
    await past_time.ledger_and_sizes(ORG, NS, 1_700_000_000, 60, probes, ch=ch)
    # the digest match of those probes: the candidates, then the anchors of a long text
    await refusals.refused_sized(ch, [(probe, [3, 0]) for probe in probes])
    # the sizes leg as a statement of its own, as a write reads it to name the rows of a
    # batch a deletion refuses
    await refusals._read_sizes(ch, probes)
    await past_time.holders_at(
        ORG, NS, ["k1"], record_ns, user_id="u1" if c["narrowed"] else None, scope=scope, ch=ch
    )
    await past_time.key_of_id(ORG, NS, "00000000-0000-0000-0000-000000000001", scope=scope, ch=ch)
    await past_time.namespaces_of_id(ORG, "00000000-0000-0000-0000-000000000001", ch=ch)
    held = label_for([NS])
    await past_time.before_retained_history(ORG, NS, record_ns, label=held, scope=scope, ch=ch)
    await _past_time_search(ch, scope, record_ns, narrowed=c["narrowed"])
    await past_time.oldest_version(ORG, NS, label=held, scope=scope, ch=ch)
    # the text of the first ranked shared copies the history serves
    await past_time.shared_rows(ORG, NS, [("k1", 3), ("k2", 1)], 5, ch=ch)
    # the versions the shared copies hold of the keys a run was served, and the current
    # copy of each
    await past_time.shared_ladder(ORG, NS, ["k1", "k2"], ch=ch)
    await past_time.shared_heads(ORG, NS, keys=["k1", "k2"], ch=ch)
    # the keys that changed in a window: the key that ends a page's span, the page to
    # the end of the scope and up to a key, its detail rows and the counts; narrowed,
    # with a retention window and without what a user erasure's fence drops, which the
    # two statements of the history start leave out too
    changed = past_time.ChangeQuery(
        org=ORG,
        namespace=NS,
        agent="bot" if c["narrowed"] else None,
        user_id="u1" if c["narrowed"] else None,
        session_id=None,
        since_ns=record_ns - 86_400_000_000_000,
        until_ns=record_ns,
        retention_days=30 if c["narrowed"] else None,
        now_s=1_700_000_000,
        fenced_users=("u2",) if c["narrowed"] else (),
    )
    await past_time.changed_keys(
        changed,
        scope=scope,
        kinds=["added", "deleted"] if c["narrowed"] else [],
        after=ids[0] if c["narrowed"] else None,
        limit=10,
        ch=ch,
    )
    await ch.query_all(
        *past_time._changes(changed, scope=scope, label=label_for([NS]), after=ids[0], up_to=ids[1])
    )
    await past_time._change_details(ch, changed, label_for([NS]), [(ids[0], 3)])
    await past_time.change_counts(changed, scope=scope, ch=ch)
    fenced = changed.fenced_users
    await past_time.before_retained_history(
        ORG, NS, record_ns, label=held, scope=scope, fenced_users=fenced, ch=ch
    )
    await past_time.oldest_version(ORG, NS, label=held, scope=scope, fenced_users=fenced, ch=ch)
    # a list's keys: the first page of a whole namespace by its head at the record time,
    # and a later page of one identity under a prefix, for a world time
    head = past_time.HeadFilters(
        served=("active", "conflicted"),
        memory_type="preference",
        tag_filter=TagFilter(("kind:lesson", "kind:fact"), "folded_all"),
        source_trace="s",
        pinned_only=True,
        conflicted_only=True,
    )
    listed = (
        past_time.ScopeQuery(ORG, NS, "bot", "u1", "s1", prefix="user_")
        if c["narrowed"]
        else past_time.ScopeQuery(ORG, NS, "*", "*", "*", head=head)
    )
    # about a world time; before 1970, which no stored start is at or before; and past the
    # end of a DateTime column, which every stored start is at or before
    worlds = (
        (
            datetime(2023, 11, 1, tzinfo=UTC),
            datetime(1960, 1, 1, tzinfo=UTC),
            datetime(2200, 1, 1, tzinfo=UTC),
        )
        if c["narrowed"]
        else (None,)
    )
    for world in worlds:
        await past_time.keys_at(
            listed,
            record_ns,
            scope=scope,
            after=ids[0] if c["narrowed"] else None,
            limit=101,
            since_s=1_700_000_000,
            margin_s=60,
            world=world,
            ch=ch,
        )
        # the heads of the page's keys the list names none of, those a hidden deciding
        # version leaves out among them; narrowed, between two keys under a window
        await past_time.heads_behind(
            listed,
            record_ns,
            scope=scope,
            after=ids[0] if c["narrowed"] else None,
            up_to=ids[1] if c["narrowed"] else None,
            since_s=1_700_000_000,
            margin_s=60,
            listed=past_time.Listed(
                world,
                30 if c["narrowed"] else None,
                datetime(2023, 11, 14, tzinfo=UTC),
                list_served_statuses(),
                stated_dates_only=False,
            ),
            ch=ch,
        )
    # a search's heads the history holds no readable row of
    await past_time.heads_behind(
        listed,
        record_ns,
        scope=scope,
        after=None,
        up_to=None,
        since_s=1_700_000_000,
        margin_s=60,
        ch=ch,
    )
    # the first page again under a tag filter that names a people tag, which names no key
    # that is `high` in any version, and the heads of the keys it leaves out for a hidden
    # deciding version, which leave such a key out too
    people = past_time.HeadFilters(
        served=("active", "conflicted"),
        tag_filter=TagFilter(("kind:lesson", "decision:owner:k1"), "folded_any"),
    )
    await past_time.keys_at(
        past_time.ScopeQuery(ORG, NS, "*", "*", "*", head=people),
        record_ns,
        scope=scope,
        after=None,
        limit=101,
        since_s=1_700_000_000,
        margin_s=60,
        world=None,
        ch=ch,
    )
    await past_time.heads_behind(
        past_time.ScopeQuery(ORG, NS, "*", "*", "*", head=people),
        record_ns,
        scope=scope,
        after=None,
        up_to=None,
        since_s=1_700_000_000,
        margin_s=60,
        listed=past_time.Listed(
            None,
            None,
            datetime(2023, 11, 14, tzinfo=UTC),
            list_served_statuses(),
            stated_dates_only=False,
        ),
        ch=ch,
    )


async def _credit_pick(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The row a usage credit lands on: the newest live row of a key, for a request with
    no caller and under a caller's label condition, inside a read scope and the agent,
    user, session, session set and run a read was bounded to."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
    from server.memory.store import usage

    scope = ReadFilters("own_session", "alice", "s1") if c["bounded"] else WHOLE_NAMESPACE
    bounds: dict[str, Any] = (
        {
            "agent": AGENT,
            "user_id": "alice",
            "session_id": "s1",
            "session_ids": ["s1", "s2"],
            "run_id": "r1",
        }
        if c["bounded"]
        else {"agent": None, "user_id": None, "session_id": None, "session_ids": [], "run_id": None}
    )
    for label in (None, _REMOVED_OUT):
        await usage.newest_key_ids(ORG, {NS: ["k1"]}, scope=scope, label=label, ch=ch, **bounds)


async def _memory_finders(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory import store as M

    user = "alice" if c["user_id"] else None
    vec = VEC if c["vector"] else None
    # The session, the session set and the run a read is bounded to, as memory.ask hands
    # them on.
    bound: dict[str, Any] = {
        "session_id": "s1" if c["session"] else None,
        "session_ids": ["s1", "s2"] if c["session"] else [],
        "run_id": "run-1" if c["session"] else None,
    }
    await M.find_by_content_terms(
        org=ORG,
        namespace=NS,
        terms=["deploy", "window"],
        scope=c["scope"],
        agent=AGENT,
        user_id=user,
        cues=["friday"] if c["vector"] else None,
        ch=ch,
        **bound,
    )
    await M.find_by_identifier(
        org=ORG,
        namespace=NS,
        identifiers=["PR-1"],
        query_embedding=vec,
        scope=c["scope"],
        agent=AGENT,
        user_id=user,
        case_insensitive=c["vector"],
        order="cosine" if c["vector"] else "recent",
        ch=ch,
        **bound,
    )
    await M.find_by_key_facet(
        org=ORG,
        namespace=NS,
        facets=["deploy"],
        scope=c["scope"],
        agent=AGENT,
        user_id=user,
        ch=ch,
        **bound,
    )
    await M.find_by_key_prefix(
        org=ORG,
        namespace=NS,
        prefixes=["user_"],
        scope=c["scope"],
        agent=AGENT,
        user_id=user,
        ch=ch,
        **bound,
    )
    await M.find_chunks_by_identifier(
        org=ORG,
        namespace=NS,
        identifiers=["PR-1"],
        query_embedding=vec,
        scope=c["scope"],
        agent=AGENT,
        user_id=user,
        case_insensitive=c["vector"],
        markers=["fixed"] if c["vector"] else None,
        order="cosine" if c["vector"] else "recent",
        ch=ch,
        **bound,
    )
    await M.find_chunks_by_session_date(
        org=ORG,
        namespace=NS,
        start_date="2026-01-01",
        end_date="2026-01-31",
        query_embedding=vec,
        scope=c["scope"],
        agent=AGENT,
        user_id=user,
        ch=ch,
        **bound,
    )
    # The keyed read of the chunks' parent classes that memory.ask and memory.get run after
    # their chunk reads, inside the bounds the chunks were read under, and under
    # memory.ask's hold the read of the turns a chunk whose row stores no class copies,
    # under the agent and user of that row.
    chunk = {"memory_key": "chunk:s1:0", "parent_memory_key": "k1", "agent": AGENT, "user_id": "-"}
    reach: dict[str, Any] = {"scope": c["scope"], "agent": AGENT, "user_id": user, **bound}
    await M.with_parent_classes([chunk], org=ORG, namespace=NS, ch=ch, **reach)
    with probation.holding_out(True):
        await M.with_parent_classes([chunk], org=ORG, namespace=NS, ch=ch, **reach)
    # The keyed read of the heads that memory.ask and memory.get run after their chunk
    # reads over the chunks of a long value: one whose writer holds a live `high` head of
    # the key is served by neither.
    long_value = chunk | {"memory_key": "chunk:memory.set:k1:0", "namespace": NS}
    await M.without_chunks_under_high([long_value], org=ORG, namespace=NS, ch=ch)
    # The same read with sequential consistency, which a chunk writer runs after its
    # insert: it keeps the chunks only while its writer holds no `high` head of the key.
    await M.holds_high_head(ORG, (NS, AGENT, "-", "k1"), ch=ch)
    await M.find_history_target(ORG, "00000000-0000-0000-0000-000000000001", 7, ch=ch)
    # A namespace restore's match of its payload rows to stored versions, and the count a
    # snapshot gives of the kept rows it leaves out.
    await M.find_history_targets(ORG, [("00000000-0000-0000-0000-000000000001", 7, 7)], ch=ch)
    await M.kept_row_count(ORG, f"{NS}~derived", ch=ch)
    copy_key = (ORG, NS, AGENT, "-", "-", "k1")
    await M.copy_traces(copy_key, "00000000-0000-0000-0000-000000000001", 8, 9, ch=ch)
    await M.canonical_refs(ORG, NS, ["00000000-0000-0000-0000-000000000001"], ch=ch)
    await M.consolidated_dependents_of(ORG, NS, "k1", ch=ch)
    await M.live_source_keys(ORG, NS, ["k1"], ch=ch)
    # The user_id axis drives a rollback's two history reads with and without a retention
    # window in force.
    window = {"retention_days": 30, "now_s": 1_700_000_000} if c["user_id"] else {}
    await M.earliest_version_in_namespace(ORG, NS, **window, ch=ch)
    await M.fetch_version_rows(ORG, NS, [("k1", 1)], ch=ch)
    await M.status_before(
        memory_head(org=ORG, namespace=NS, agent=AGENT, memory_key="k1", version=7),
        skipping=("superseded", "tombstoned"),
        ch=ch,
    )
    await M.rollback_change_rows(
        ORG, NS, 5, memory_keys=["k1"] if c["vector"] else None, **window, ch=ch
    )
    # Its reads of the derived shadow under the caller's label terms: the keys it sees
    # change, or (the vector axis) a page of those whose head it does not read, which it
    # writes apart, a range of keys after one up to another, of named keys too (the
    # user_id axis), with the end of the next page, and with the protection's mark (the
    # user_id axis), and the oldest version it reads.
    from server.memory.app import namespace_rollback
    from server.memory.domain.rollback import Page

    shadow = f"{NS}~derived"
    terms = await namespace_rollback.label_terms(ORG, shadow)
    named = ["k1"] if c["vector"] and c["user_id"] else None
    await M.rollback_change_rows(
        ORG,
        shadow,
        5,
        memory_keys=named,
        terms=terms.others() if c["vector"] else terms,
        keep_protected=bool(c["user_id"]),
        page=Page(("a", "-", "-", "k1"), ("a", "-", "-", "k9")) if c["vector"] else None,
        **window,
        ch=ch,
    )
    if c["vector"]:
        after = (shadow, "a", "-", "-", "k9")
        await M.slice_end(ORG, after, rows=5000, namespace_filter=shadow, memory_keys=named, ch=ch)
    elif c["user_id"]:
        # The caller's read of named keys, and the read of the labels of those that come
        # into its reads, which an applied call notes.
        await M.rollback_change_rows(
            ORG, shadow, 5, memory_keys=["k1"], terms=terms, keep_protected=True, **window, ch=ch
        )
        await M.rollback_incoming_labels(
            ORG, shadow, 5, memory_keys=["k1"], terms=terms, **window, ch=ch
        )
    # The oldest version of the shadow the caller reads, and of the namespace's own rows
    # when a removal hides some of them, with the namespace's change read under its terms.
    await M.earliest_readable_version(ORG, shadow, **window, ch=ch)
    await M.earliest_readable_version(ORG, NS, **window, ch=ch)
    await M.rollback_change_rows(
        ORG, NS, 5, terms=await namespace_rollback.label_terms(ORG, NS), **window, ch=ch
    )
    await M.find_duplicate_clusters(ORG, NS, ch=ch)
    await M.chained_duplicates(ORG, await label_scope.scope(ORG, [NS]), ch=ch)
    await M.find_orphan_duplicates(ORG, NS, rings=[], ch=ch)
    # The served-duplicate truth read, the canonical read, the collapse worklist
    # The user_id axis drives both forms: a read bounded to one user and the whole namespace.
    dup_scope = (
        ReadFilters(scope="own_user", user_id="u1", session_id=None)
        if c["user_id"]
        else WHOLE_NAMESPACE
    )
    rows = [RowKey(NS, "a", "-", "-", "k1"), RowKey(NS, "a", "-", "-", "k2")]
    await M.status_by_rows(ORG, rows, scope=dup_scope, ch=ch)
    await M.canonical_rows_by_ids(
        ORG, [NS], ["00000000-0000-0000-0000-000000000001"], scope=dup_scope, ch=ch
    )
    await M.superseded_successors(ORG, rows[:1], scope=dup_scope, ch=ch)
    await M.read_ids_in_scope(
        ORG, [NS], ["00000000-0000-0000-0000-000000000001"], scope=dup_scope, ch=ch
    )
    await M.find_duplicate_pairs(ORG, NS, key_prefix="user_" if c["vector"] else "", ch=ch)
    await M.embedding_mirror_for_keys(ORG, NS, ["k1"], ch=ch)
    await M.divergent_namespaces(ORG, since_days=7 if c["vector"] else 0, ch=ch)
    await M.live_embedding_rows_for_key(
        ch, org=ORG, namespace=NS, agent=AGENT, user_id="-", session_id="-", memory_key="k1"
    )
    await M.live_shared_embedding_rows_for_key(ch, org=ORG, namespace=NS, memory_key="k1")
    await M.live_shared_embedding_rows_for_key(
        ch, org=ORG, namespace=NS, memory_key="k1", strong=True
    )


_STUB_KEY = {
    "org": ORG,
    "namespace": NS,
    "agent": AGENT,
    "user_id": "-",
    "session_id": "s1",
    "scope": "private",
    "embedding_model": MODEL,
    "memory_key": "k1",
}
# A stub key from the first statement, so the selection reaches its FINAL read.
_STUB_ROWS = rows_by_substring({"HAVING argMax(embedding_dim": [_STUB_KEY]})


# A long value's chunk and its neighbour, as memory.get's chunk read answers them.
_LONG_VALUE_CHUNKS = rows_by_substring(
    {
        "FROM loom.memory_chunks FINAL": [
            {
                "chunk_index": index,
                "content": f"passage {index}",
                "parent_memory_key": "k1",
                "embedding_dim": 8,
                "source_url": "memory.set:k1",
                "namespace": NS,
                "label_set_id": 0,
                "reach_removed": [],
                "agent": AGENT,
                "user_id": "-",
            }
            for index in (0, 1)
        ]
    }
)


async def _chunk_get(ch: RecordingCH, c: dict[str, Any]) -> None:
    """memory.get of a long value's chunk id: the chunk and its neighbours, with their
    writer, then the heads of that writer at the key, then the parent key's classes. The
    user_id axis bounds the chunk read to one user's rows."""
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app import handlers

    read = MemoryGetInput(org=ORG, namespace=NS, agent=AGENT, memory_key="chunk:memory.set:k1:0")
    if c["user_id"]:
        read = read.model_copy(update={"user_id": "u1"})
    await handlers._get_chunk_with_neighbors(read)


async def _embedding_stubs(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The embedding worker's reads exclude held rows before their limits; the heads of
    the stubs it picked are one keyed read."""
    from server.memory import store as M

    await M.find_embedding_stubs(batch_size=10, max_attempts=3, ch=ch, exclude_orgs=frozenset())
    await M.stub_heads([(ORG, NS, AGENT, "-", "s1", "k1")], ch=ch)


# A qualifying physical row, so the expiry read goes past its probe.
_EXPIRED_ROWS = rows_by_substring({"SELECT 1": [{"1": 1}]})


async def _expired_candidates(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The expiry sweep's batch statement: the keys that hold a qualifying physical row,
    of their heads the ones still due, and the projection of those."""
    from server.memory import store as M

    org = ORG if c["filters"] else None
    ns = NS if c["filters"] else None
    refused = ("held",) if c["filters"] else ()
    await M.find_expired_candidates(org_filter=org, namespace_filter=ns, ch=ch, refused=refused)
    if c["filters"]:
        # memory.sweep_expired's caller's removal entries, beside the namespace it names
        await M.find_expired_candidates(
            org_filter=org, namespace_filter=ns, label=_REMOVED_OUT, ch=ch, refused=refused
        )


# A live head that no embedding row mirrors, so the queue reaches its keyed read of the
# key's embedding rows.
_QUEUE_ROWS = rows_by_substring(
    {
        "FROM loom.memory AS m FINAL": [
            {
                "org": ORG,
                "namespace": NS,
                "agent": AGENT,
                "user_id": "-",
                "session_id": "-",
                "memory_key": "k1",
                "memory_type": "semantic",
                "content_excerpt": "a copied fact",
                "content_sha256": "a" * 64,
                "created_at": datetime(2026, 1, 1, tzinfo=UTC),
                "version": 1,
            }
        ]
    }
)


async def _queue_for_embedding(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A writer's stub for a memory stored without its vector: the keys' live heads,
    then the scope, model and hash of each key's live embedding rows."""
    from server.memory import store as M

    await M.queue_for_embedding([(ORG, NS, AGENT, "-", "-", "k1")], embedding_model=MODEL, ch=ch)


async def _keys_and_fence(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory import store as M
    from server.memory.api.models_evidence_transfer import MemoryExportEvidenceInput
    from server.memory.app import evidence_transfer, link_ends
    from server.memory.store import operator_edges, reads, shared

    # memory.keys' one read of the namespace, and the write fence's reads before an insert:
    # the versions above, then the column hashes of a copy and the row it copies
    await M.live_keys(ORG, NS, scope=WHOLE_NAMESPACE, limit=10, ch=ch)
    # A chunk page, from the beginning and past one user's copy of a shared position.
    for cursor in ("", evidence_transfer._encode_cursor("s", 0, "u1", "a" * 64, 0)):
        await evidence_transfer.handle_memory_export_evidence(
            MemoryExportEvidenceInput(org=ORG, namespace=NS, cursor=cursor)
        )
    # memory.export_evidence's reads of the rows its links and chunks name, by key and by a
    # chunk's writer and parent key
    await M.hidden_keys(ORG, NS, ["k1", "k2"], ch=ch)
    # memory.provenance's read of the link ends a live row inside one user's read scope holds
    one_user = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    await M.keys_held_in_scope(ORG, NS, ["k1", "k2"], scope=one_user, ch=ch)
    parents = [M.WriterKey(AGENT, "-", "k1"), M.WriterKey(AGENT, "u1", "k2")]
    await M.withheld_writer_keys(ORG, NS, parents, ch=ch)
    # the check of the session digests the links of an export page or of memory.backlinks
    # name: the latest digest of each session
    await link_ends.withheld_digests(ORG, NS, ["summary:s1", "summary:s2"], scope=WHOLE_NAMESPACE)
    # and, inside its read scope, those of memory.provenance for a request bound to one user
    await link_ends.withheld_digests(ORG, NS, ["summary:s1"], scope=one_user)
    # memory.backlinks' links into and out of a key: a first page, and one past a cursor
    for direction in ("in", "out"):
        for after in (None, ("2026-01-01 00:00:00", "k2", "supports")):
            await operator_edges.key_links(
                ORG, NS, "k1", direction=direction, limit=10, after=after, ch=ch
            )
    # memory.provenance's author rows of the links touching a key: a first page, and one
    # past a cursor
    for row_at in (None, ("2026-01-01 00:00:00", "k1", "k2", "supports", "u")):
        await operator_edges.touching_rows(ORG, NS, "k1", limit=10, after=row_at, ch=ch)
    row = {"agent": AGENT, "user_id": "-", "session_id": "-", "memory_key": "k", "version": 1}
    await M.versions_above(ORG, NS, [row], ch=ch)
    await M.copy_hashes(ORG, NS, [(AGENT, "-", "-", "k", 1), (AGENT, "-", "-", "k", 2)], ch=ch)
    # memory.search's guidance heads, then the procedure fields of its procedural heads
    await reads.guidance_heads([(ORG, NS, AGENT, "-", "-", "k")])
    # namespace.worklist's kind states: the head of each listed row's identity
    await reads.kind_state_heads([(ORG, NS, AGENT, "-", "-", "k")])
    # a kept version's trust read: whether the shared row beside it is served, and the
    # label entries of a listed row's own head
    await reads.served_live_heads([(ORG, NS, AGENT, "-", "-", "k")])
    # a parked search page's label test: every head, whatever the request may read
    await reads.judged_heads([(ORG, NS, AGENT, "-", "-", "k")])
    await shared.guidance_heads(ORG, [(NS, "k")])
    await reads.procedure_fields({(ORG, NS, AGENT, "-", "-", "k"): 1})
    # memory.search's date window: the served rows' dates, read before the cut
    await reads.row_dates([(ORG, NS, AGENT, "-", "-", "k")])
    # memory.import's read of each key's newest version in every session of the identity
    pinned = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    for user_id, scope in (("-", WHOLE_NAMESPACE), ("u1", pinned)):
        await M.key_heads_across_sessions(ORG, NS, AGENT, user_id, ["k1", "k2"], scope=scope, ch=ch)
    # and its read of the category links already stored for its keys
    from server.memory.store import categories

    await categories.link_states(ORG, NS, ["k1", "k2"], ch=ch)


async def _kind_heads(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The read of the rows at keys behind a chain (`kind_heads`): the served rows in the
    caller's scope, with `first` the row of the identity it names leading its key; then a
    write's read over the whole namespace."""
    from server.memory.store import reads

    pinned = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    first = (AGENT, "-", "-") if c["first"] else None
    await reads._kind_heads(
        ORG,
        ["k1", "k2"],
        label=label_for([NS]),
        scope=pinned if first else WHOLE_NAMESPACE,
        first=first,
        ch=ch,
        served=True,
    )
    await reads.kind_heads_for_write(ORG, NS, ["k1"], first=first, ch=ch)


# The citation read's answer: one row, so the keyed value read runs.
_CITED_ROWS = rows_by_substring(
    {
        "AS id, version, sensitivity": [
            {
                "namespace": NS,
                "input_namespaces": [],
                "label_set_id": 0,
                "reach_removed": [],
                "memory_key": "k",
                "id": "00000000-0000-0000-0000-000000000001",
                "version": 1,
                "sensitivity": "",
                "value_len": 10,
                "redacted": False,
                "agent": AGENT,
                "user_id": "-",
                "session_id": "-",
                "memory_type": "semantic",
                "source_class": "tool",
                "updated_at": _AS_OF,
            }
        ],
    }
)


async def _live_revisions(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.store.reads import live_revisions

    # A finding can name ids or identities. A review excludes expired copies
    # and a review decision also notes the label on the selected version.
    review = c["named"] in {"review", "decision"}
    await live_revisions(
        ORG,
        NS,
        scope=WHOLE_NAMESPACE,
        memory_ids=[]
        if review or c["named"] == "identity"
        else ["00000000-0000-0000-0000-000000000001"],
        include_expired=not review,
        noted=c["named"] == "decision",
        identities=[] if c["named"] == "id" else [(AGENT, "-", "-", "k")],
        hash_max_bytes=1 << 16,
        ch=ch,
    )


async def _proposal_decision_reads(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.store.reads import pending_heads_by_keys, whole_rows

    # memory.proposal_decide: every pending head of its keys, then the picked rows whole
    await pending_heads_by_keys(ORG, NS, ["k1", "k2"], cap=2000, ch=ch)
    await pending_heads_by_keys(ORG, NS, ["k1", "k2"], cap=2000, unambiguous_only=True, ch=ch)
    head = {"memory_id": "00000000-0000-0000-0000-000000000001", "version": 1}
    await whole_rows(ORG, NS, [head], ch=ch)


async def _any_decision_record(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The probe of whether a mirror holds a decision record (`any_decision_record`): one
    row on the sort key's (org, namespace, schema_name) prefix."""
    from server.memory.store import records

    await records.any_decision_record(ORG, NS, ch=ch)


async def _judged_record_labels(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The id and label columns of the record each decision key is judged by
    (`judged_record_labels`): one row a key on the sort key's (org, namespace, schema_name,
    memory_key) prefix, under no label condition."""
    from server.memory.store import records

    await records.judged_record_labels(ORG, NS, ["k1", "k2"], ch=ch)


async def _memory_webhooks(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.store import webhooks

    await webhooks.namespace_webhooks(ORG, NS, ch=ch)
    await webhooks.live_webhooks(ch=ch)


async def _memory_workers(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory import store as M
    from server.memory.domain.repair_walk import KeySlice
    from server.memory.store import key_slices

    org = ORG if c["filters"] else None
    ns = NS if c["filters"] else None
    since = 3600 if c["filters"] else None
    await M.find_embedding_stubs(
        batch_size=10,
        max_attempts=3,
        org_filter=org,
        namespace_filter=ns,
        ch=ch,
        exclude_orgs=frozenset(),
    )
    # whom a job's call over a session is for: its newest live version's writer
    await M.session_writers([(ORG, NS, AGENT, "-", "s1")], ch=ch)
    # the orphan scan: the windowed one against the served slot's rows by content hash,
    # and one slice of the walk on the identity
    await M.find_memories_without_embedding_rows(
        batch_size=10,
        embedding_model=MODEL,
        since_seconds=3600,
        org_filter=org,
        namespace_filter=ns,
        ch=ch,
    )
    after = (NS, AGENT, "-", "-", "k1") if c["filters"] else None
    key_slice = KeySlice(ORG, after, (NS, AGENT, "-", "-", "k9"))
    await M.find_orphans_in_slice(batch_size=10, key_slice=key_slice, namespace_filter=ns, ch=ch)
    # the walk's reads: the next org, the end of a slice, the agent's keys a step passed
    # and the key a resumed walk goes on from
    await key_slices.next_memory_org(ORG, org_filter=org, namespace_filter=ns, ch=ch)
    await M.slice_end(ORG, after, rows=50_000, namespace_filter=ns, ch=ch)
    await key_slices.agent_keys_through(ORG, after, (NS, AGENT, "-", "-", "k9"), ch=ch)
    await key_slices.agent_key_at(ORG, NS, AGENT, 7, ch=ch)
    # memory.reindex's read, with and without the missing-model filter, from the
    # newest memory and below a cursor's position, under a caller's removal entries too
    for below in (None, M.ReindexPosition(1_700_000_000, AGENT, "-", "-", "k9")):
        for label in (label_scope.LabelScope((NS,)), _REMOVED_OUT):
            await M.find_memories_to_reindex(
                ORG,
                NS,
                embedding_model="m",
                force=not c["filters"],
                limit=10,
                label=label,
                after=below,
                ch=ch,
            )
    await M.find_unentitied_keys(
        batch_size=10,
        org_filter=org,
        namespace_filter=ns,
        since_seconds=since,
        ch=ch,
        exclude_orgs=frozenset(),
    )
    await M.find_unentitied_keys(
        batch_size=10,
        key_slice=key_slice,
        namespace_filter=ns,
        ch=ch,
        exclude_orgs=frozenset(),
    )
    await M.find_unentitied_memories(
        batch_size=10,
        org_filter=org,
        namespace_filter=ns,
        since_seconds=since,
        ch=ch,
        exclude_orgs=frozenset(),
    )
    await M.find_expired_candidates(org_filter=org, namespace_filter=ns, ch=ch, refused=())
    await M.reconcile_embedding_status(ORG, NS, dry_run=not c["filters"], ch=ch)
    await M.heal_divergent_entities(ch=ch)
    # The entity extractor's batched write and its exact-key read
    await M.memory_rows_by_identity_keys([(ORG, NS, AGENT, "-", "-", "k1")], ch=ch)
    # bulk_set's live-row lookup reads the same keys with sequential consistency
    await M.memory_rows_by_identity_keys([(ORG, NS, AGENT, "-", "-", "k1")], ch=ch, sequential=True)
    # namespace.rollback's reinstate reads each key's head, a deleted one included
    await M.memory_rows_by_identity_keys(
        [(ORG, NS, AGENT, "-", "-", "k1")], ch=ch, sequential=True, include_tombstoned=True
    )
    # A write's key pair reads the label columns of each key's live head, and stewardship
    # the newest head's, a deleted one included, with its deletion
    await M.label_heads_by_identity_keys([(ORG, NS, AGENT, "-", "-", "k1")], ch=ch)
    await M.label_heads_by_identity_keys(
        [(ORG, NS, AGENT, "-", "-", "k1")], ch=ch, include_tombstoned=True
    )
    # A restore's and a capture recheck's read of every head of their ids in a shadow,
    # deleted ones too, which locates the ids' keys through an external table of the ids
    await M.heads_of_ids_for_write(
        ORG,
        NS,
        ["00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"],
        ch=ch,
        strong=True,
        include_tombstoned=True,
    )
    # and each key's live vector row, whose resolver mark a stub of the same text keeps
    await M.conflict_marks([(ORG, NS, AGENT, "-", "-", "k1")], model="m", ch=ch)
    # The sensitivity sweep's owed facts read ClickHouse's head version
    await M.clickhouse_head_versions([(ORG, NS, AGENT, "-", "-", "k1")], ch=ch)
    await ch.query_all(M.status_divergence_sql(), {})


_ENTITY_KEY = {
    "org": ORG,
    "namespace": NS,
    "agent": AGENT,
    "user_id": "-",
    "session_id": "-",
    "memory_key": "k1",
}
_ENTITY_SHA = "a" * 64


def _entity_rows() -> Any:
    """A head at the version extracted and one search document of it, so the entity pass
    reaches its commit and its mirror copy."""
    from server.memory import store as M
    from tests.unit.memory_rows import projection_row

    head = projection_row(
        org=ORG, namespace=NS, agent=AGENT, memory_key="k1", version=1, content_sha256=_ENTITY_SHA
    )
    document = {
        **M.EMBEDDING_PERSISTED_COLS,
        **_ENTITY_KEY,
        "scope": "private",
        "embedding_model": MODEL,
        "embedding": VEC,
        "embedding_dim": len(VEC),
        "content_sha256": _ENTITY_SHA,
        "version": 1,
    }
    return rows_by_substring(
        {
            "FROM loom.memory_embeddings FINAL": [document],
            "SELECT DISTINCT": [{**_ENTITY_KEY, "scope": "private", "embedding_model": MODEL}],
            "FROM loom.memory FINAL": [head],
        }
    )


async def _entity_write(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The entity extractor's candidate read and its batched write over the head read."""
    from server.memory import store as M

    await M.read_unentitied_rows([_ENTITY_KEY], ch=ch)
    item = {**_ENTITY_KEY, "version": 1, "content_sha256": _ENTITY_SHA, "entities": ["alice"]}
    await M.apply_entities_batch([item], ch=ch)


def _memory_hits(c: dict[str, Any]) -> list[SimpleNamespace]:
    """Hits that name their row, records that cite a memory or name no agent, or both."""
    cited = "00000000-0000-0000-0000-000000000002"
    named = SimpleNamespace(memory_key="k1", _row_identity=("a", "u", "-"))
    records = [
        SimpleNamespace(memory_key="k2", _record_parent=(cited, "a", "u", "-")),
        SimpleNamespace(memory_key="k3", _record_parent=("", "", "u", "-")),
    ]
    return {"named": [named], "record": records, "both": [named, *records]}[c["hits"]]


async def _deep_evidence(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The two reads behind the memories the hits name, with and without the read of
    whether the ask's probation holds a link's memory."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.deep_evidence import fetch_raw_evidence

    asked = {"agent": "a", "user_id": "u", "session_id": "s"} if c["asked"] else {}
    await fetch_raw_evidence(
        search_input=MemorySearchInput(org=ORG, namespace=NS, query="q", **asked),
        hits=_memory_hits(c),
        max_chars_per_memory=800,
        max_chars_total=4000,
        held_out=c["held"],
        ch=ch,
    )


async def _literal_turns(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The user turns that hold a value a count question names and that the caller's
    session reach reads, with and without the turns the ask's probation holds; `asked`
    names a user in a namespace that keeps its turns for a window."""
    from server.knowledge.domain.session_reach import NamespaceReach, Reach
    from server.memory.app.ask_literal_evidence import fetch_turns_with_literal

    asked = c["asked"]
    # A shared namespace with recording off, with a retention window when asked.
    reach = Reach(
        me="human:a@x.io",
        mine=("human:a@x.io",),
        by_ns={
            NS: NamespaceReach(
                NS,
                everyone=False,
                own=False,
                recording=False,
                not_before_s=1_700_000_000 if asked else 0,
                owner_email="",
            )
        },
    )
    await fetch_turns_with_literal(
        org=ORG,
        namespace=NS,
        literal="Chicago",
        limit=5,
        held_out=c["held"],
        reach=reach,
        session_id="s1" if asked else None,
        session_ids=["s1", "s2"] if asked else [],
        user_id="u1" if asked else None,
        ch=ch,
    )


async def _waiting_batches(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The batches still waiting for extraction that the caller's session reach and the
    request's read scope read, with and without a retention window and the batches the
    ask's probation holds; `narrowed` is a token bounded to one session whose ask names
    its agent and user."""
    from server.knowledge.domain.session_reach import NamespaceReach, Reach
    from server.memory.app.pending_evidence import pending_batches

    narrowed = c["narrowed"]
    # A shared namespace with recording off. The reach is bound as arrays, so a caller
    # who reads every session sends the same statement.
    reach = Reach(
        me="human:a@x.io",
        mine=("human:a@x.io",),
        by_ns={
            NS: NamespaceReach(
                NS,
                everyone=False,
                own=False,
                recording=False,
                not_before_s=1_700_000_000 if c["window"] else 0,
                owner_email="",
            )
        },
    )
    own = ReadFilters(scope="own_session", user_id="u1", session_id="s1")
    await pending_batches(
        org=ORG,
        namespace=NS,
        scope=own if narrowed else WHOLE_NAMESPACE,
        reach=reach,
        held_out=c["held"],
        session_id="s1" if narrowed else None,
        session_ids=["s1", "s2"] if narrowed else [],
        agent="a" if narrowed else None,
        user_id="u1" if narrowed else None,
        limit=5,
        ch=ch,
    )


# One link, so the evidence read runs.
_LINK_ROWS = rows_by_substring(
    {
        "loom.memory_belief_sources": [
            {
                "name": [NS, "a", "u", "-", "k1"],
                "namespace": NS,
                "evidence_id": "00000000-0000-0000-0000-000000000003",
            }
        ]
    }
)


async def _source_bodies(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The two reads behind the passages of `bodies="source"`."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.payload import _expand_source_bodies

    asked = {"agent": "a", "user_id": "u", "session_id": "s", "run_id": "r"} if c["asked"] else {}
    await _expand_source_bodies(
        _memory_hits(c),
        MemorySearchInput(org=ORG, namespace=NS, query="q", bodies="source", **asked),
    )


async def _evidence_support(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The count of the links of the memories a search's hits name, beside a computed row
    that names none: rows and records (`_memory_hits`), a shared copy alone, whose source
    its `promoted_from` names, or all of them."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.evidence_support import _evidence_support_count

    asked = {"agent": "a", "user_id": "u", "session_id": "s"} if c["asked"] else {}
    computed = SimpleNamespace(memory_key="derived_aggregate")
    copy = SimpleNamespace(memory_key="k5", _row_identity=("_shared", "-", "-"))
    hits = {
        "copied": [copy],
        "all": [*_memory_hits({"hits": "both"}), copy],
    }.get(c["hits"]) or _memory_hits(c)
    await _evidence_support_count(
        MemorySearchInput(org=ORG, namespace=NS, query="q", **asked), [computed, *hits]
    )


async def _stored_session_digest(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The stored digest of a session, then the heads of the keys it names."""
    from server.memory.store.summary_sources import stored_session_digest

    await stored_session_digest(
        ch,
        org=ORG,
        namespace=NS,
        agent=AGENT,
        user_id="-",
        session_id="s1",
        embedding_model=MODEL,
        max_value_chars=4000,
    )


async def _served_sums(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The served sums of `namespace.worklist`, `namespace.summary` and the Flow summary,
    one namespace's and several's."""
    from server.memory.store import served

    since = datetime(2026, 1, 1, tzinfo=UTC).date()
    await served.read_sum(ORG, NS, since, ch=ch)
    await served.read_sums(ORG, [NS, "other"], since, ch=ch)


async def _item_lost_at(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The newest lost-read marker of a writer identity key, which a write's hold waits
    out."""
    from server.memory.store import run_reads

    await run_reads.item_lost_at(ORG, "wid:tok:jti-1", datetime(2026, 1, 1))


async def _sharing_agents(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The Flow summary's per-agent read with the pack sizes."""
    from server.identity.app.me_routes import (
        _CROSS_NAMESPACE_SCOPES,
        _SHARING_RECALL_OPS,
        _SHARING_WRITE_OPS,
        _sharing_agent_statement,
    )

    await ch.query_all(
        _sharing_agent_statement("SELECT {ns:String}"),
        {
            "org": ORG,
            "ns": NS,
            "wops": _SHARING_WRITE_OPS,
            "rops": _SHARING_RECALL_OPS,
            "cross": list(_CROSS_NAMESPACE_SCOPES),
        },
    )


async def _stale_links(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.store.code_links import stale_of_served

    await stale_of_served(
        ORG,
        NS,
        ["changed", "missing"],
        ["k"] if c["keys"] else None,
        trunk="",
        tag_namespaces=[("repo:acme/a", "code-a")],
        readable=["code-a"],
        limit=5,
        ch=ch,
    )


async def _link_pages(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.store import code_links

    after = (ORG, NS, AGENT, "-", "-", "k") if c["after"] else None
    await code_links.backfill_page(after, 5, ["code-a"], ch=ch)
    key = (ORG, "code-a", "p.py", "f", NS, "00000000-0000-0000-0000-000000000001")
    await code_links.sweep_page(key if c["after"] else None, 5, ch=ch)
    await code_links.pending(
        ORG,
        "code-a",
        days=14,
        after=(1, "A" * 32) if c["after"] else None,
        before=10,
        limit=5,
        ch=ch,
    )
    await code_links.deps_unchecked(ORG, "code-a", after="p.py", limit=5, ch=ch)
    await code_links._heads(ch, [(ORG, NS, AGENT, "-", "-", "k")], ["code-a"])
    # under Postgres: a page's links of every org, and the delete of those no head holds
    mid = "00000000-0000-0000-0000-000000000001"
    await code_links.for_memories_in([(ORG, mid)], ch=ch)
    await _unlinkable_under_postgres(ch, {ORG: {mid}}, code_links.TABLE)


async def _revision_cursors(ch: RecordingCH, c: dict[str, Any]) -> None:
    """Postgres mode's link worker: a rescan page of namespaces and whole orgs (one shape
    from the ranges' start or after an identity), the first pass's queue-tail and view
    reads, a read of named cursors, and the erasure's scrub and delete of the cursors and
    rescan entries of the erased namespaces."""
    from server.code.store.index.base import CodeRepoBase
    from server.erasure.store import steps_memory
    from server.memory.store import code_links

    after = (ORG, NS, AGENT, "-", "-", "k")
    await code_links.rescan_page([(ORG, ""), (ORG, NS)], after, 5, ["code-a"], ch=ch)
    await code_links.queue_namespaces(0, ch=ch)
    await code_links.queue_view_listed(ch=ch)
    await CodeRepoBase(ch).state_of_keys(ORG, "memory_code_links", [f"seq/{ORG}/{NS}"])  # type: ignore[arg-type]
    await steps_memory._scrub_rescan_entries(ORG, {NS}, "bob", ch)  # type: ignore[arg-type]
    await steps_memory._delete_namespace_cursors(ORG, {NS}, ch)  # type: ignore[arg-type]


class _Runner:
    """The migrate runner's clickhouse_connect client, recorded in `ch`. Each read counts
    one, so the step reaches its drop."""

    def __init__(self, ch: RecordingCH) -> None:
        self.ch = ch

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        self.ch.calls.append(("query_all", sql, dict(parameters or {}), None))
        return SimpleNamespace(result_rows=[(1,)])

    def command(self, sql: str, settings: Any = None) -> None:
        self.ch.calls.append(("command", sql, {}, None))

    def close(self) -> None: ...


async def _queue_view_drop(ch: RecordingCH, c: dict[str, Any]) -> None:
    """Postgres mode's drop of the code-link queue's view, once the worker's marker is
    written: the view and marker reads and the drop, on a client of its own."""
    from unittest import mock

    from server.core.schema import link_queue_view, migrate

    runner = _Runner(ch)
    with mock.patch.object(migrate, "client", lambda **_: runner):
        link_queue_view.drop(runner)  # type: ignore[arg-type]


# The scrub finds one rescan entry whose `after` names a memory of the erased namespace.
_RESCAN_ROWS = rows_by_substring(
    {
        "startsWith(state_key": [
            {
                "state_key": f"rescan/{ORG}/{NS}",
                "state_value": f'{{"after": ["{ORG}", "{NS}", "{AGENT}", "-", "-", "k"]}}',
                "version": 3,
            }
        ],
    }
)


async def _unlinkable_under_postgres(
    ch: RecordingCH, by_org: dict[str, set[str]], table: str
) -> None:
    """The sweep's delete of `table` under Postgres, where no head holds these memories."""
    from server.memory.store import code_links, pg_memory

    async def none(ids: Any) -> set[tuple[str, str]]:
        return set()

    real = pg_memory.linkable_ids
    pg_memory.linkable_ids = none  # type: ignore[assignment]
    try:
        await code_links._drop_unlinkable_pg(ch, by_org, table=table)
    finally:
        pg_memory.linkable_ids = real  # type: ignore[assignment]


async def _live_links_under_postgres(ch: RecordingCH, ident: tuple[str, ...]) -> None:
    """The links of a hit's memory under Postgres, where the authority serves its id."""
    from server.memory.store import code_links, pg_memory

    async def served(org: str, idents: Any, label: Any) -> list[str]:
        return [_REF_MID]

    real = pg_memory.served_ids_at
    pg_memory.served_ids_at = served  # type: ignore[assignment]
    try:
        await code_links._live_links_pg(ch, ORG, [ident])  # type: ignore[list-item]
    finally:
        pg_memory.served_ids_at = real  # type: ignore[assignment]


async def _unlinked_reads(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.store import code_links

    await code_links.linkable_of_namespace(ORG, NS, ["k"] if c["scoped"] else None, limit=5, ch=ch)
    await code_links.code_namespaces([(ORG, "code-a")] if c["scoped"] else None, ch=ch)
    await code_links.link_states(ORG, NS, ["00000000-0000-0000-0000-000000000001"], ch=ch)


_REF_MID = "00000000-0000-0000-0000-000000000001"
_REF = {"org": ORG, "namespace": NS, "memory_id": _REF_MID, "code_namespace": "code-a", "ref": "12"}
# The ref sweep reads a page and finds its memory gone and one ref long tombstoned; an
# insert lands in an org with an erasure under way.
_REF_ROWS = rows_by_substring(
    {
        "ORDER BY org, namespace, memory_id, code_namespace, ref LIMIT": [_REF],
        "FROM loom.memory_event_refs FINAL WHERE (": [_REF | {"version": 3}],
        "version FROM loom.memory_event_refs WHERE": [_REF | {"version": 2}],
        "FROM loom.erasure_requests": [{"org": ORG}],
    }
)


async def _change_requests(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.store import change_requests

    own_user = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    own_session = ReadFilters(scope="own_session", user_id="u1", session_id="s1")
    # the namespace's open changes its caller is shown, then those below the last one read:
    # of one user's session, or the older ones of the memories a list of one user's holds;
    # the change a decision names, the texts of a page's changes, and one change's history
    label = label_for([NS])
    found = await change_requests.open_changes(ORG, NS, label=label, ch=ch)
    if c["scoped"]:
        await change_requests.open_changes(ORG, NS, read=own_user, label=label, ch=ch)
        below = found.changes[-1].place
        await change_requests.open_changes(
            ORG, NS, memory_ids=[_REF_MID], read=own_user, label=label, below=below, ch=ch
        )
        await change_requests.open_change(ORG, NS, _REF_MID, "a" * 64, read=own_user, ch=ch)
        await change_requests.texts(ORG, NS, [(_REF_MID, "a" * 64)], read=own_user, ch=ch)
        await change_requests.for_change(ORG, NS, _REF_MID, "a" * 64, read=own_user, ch=ch)
    else:
        await change_requests.open_changes(
            ORG, NS, read=own_session, label=_REMOVED_OUT, below=found.changes[-1].place, ch=ch
        )
        await change_requests.open_change(ORG, NS, _REF_MID, "a" * 64, ch=ch)
        await change_requests.texts(ORG, NS, [(_REF_MID, "a" * 64)], ch=ch)
        await change_requests.for_change(ORG, NS, _REF_MID, "a" * 64, ch=ch)
    # the labelled asks a decision move records the labels of
    await change_requests.labelled_asks(ORG, NS, [_REF_MID], ch=ch)
    # a redaction's purge of a key's rows, then a background pass's of the changes asked
    # on what the key held below a version: the read of them, and the purge it then sends
    await change_requests.purge_keys(ORG, tuple(key_names(NS)), [("a", "-", "-", "k")], ch=ch)
    await change_requests.purge_below(ORG, tuple(key_names(NS)), {("a", "-", "-", "k"): 2}, ch=ch)


# One open change, so the page below it renders: two cuts, so a range bound below, one
# bound on both sides and one bound above render; the change waiting in each range; its
# whole read, whose decision read carries the waiting read inside it; and what one change
# holds, which one row answers.
_CHANGE_ROWS = rows_by_substring(
    {
        # One change asked on what the key held below the version, so the purge renders.
        "count() AS n FROM loom.memory_change_requests": [
            {"memory_id": _REF_MID, "fingerprint": "a" * 64, "n": 1}
        ],
        " AS agents": [
            {
                "mid": _REF_MID,
                "fp": "a" * 64,
                "last_value_sha256": "b" * 64,
                "last_memory_key": "k",
                "last_action": "text",
                "last_base_version": 1,
                "last_base_sha256": "",
                "last_agent": AGENT,
                "last_user_id": "-",
                "last_session_id": "-",
                "last_asked_by": "",
                "last_asked_agent": "",
                "last_version": 1,
                "asked": 1,
                "agents": 1,
                "last_asked": datetime(2026, 1, 1),
                "labels": [],
            }
        ],
        " AS cuts": [{"cuts": [(_REF_MID, "1" * 16), (_REF_MID, "8" * 16)]}],
        "HAVING asked > 0": [
            {
                "memory_id": _REF_MID,
                "fingerprint": "a" * 64,
                "last_asked": datetime(2026, 1, 1),
                "keys": 1,
            }
        ],
        " AS stored": [{"labels": [], "stored": 1, "mine": 0}],
    }
)


async def _event_refs(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.store import code_links, event_refs

    keys = [(NS, _REF_MID)]
    await event_refs.refs_for_memories(ORG, keys, ch=ch)
    await event_refs.cued_for_memories(ORG, keys, ch=ch)
    await event_refs.cued_in_namespace(
        ORG,
        NS,
        scope=WHOLE_NAMESPACE,
        cns="code-a" if c["scoped"] else "",
        keys=["k"] if c["scoped"] else (),
        limit=5,
        ch=ch,
    )
    await event_refs.code_namespaces_of(ORG, NS, scope=WHOLE_NAMESPACE, ch=ch)
    repos = ["code-a", "repo:0123456789"]
    await event_refs.has_cued_refs(ORG, NS, repos, scope=WHOLE_NAMESPACE, ch=ch)
    memory = code_links.StoredAt(NS, AGENT, "u1", "s1", "k", _REF_MID)
    await code_links.heads_by_identity(ORG, [memory], scope=WHOLE_NAMESPACE, ch=ch)
    # the links of a hit's memory, by the ids served at its identity, and the heads behind
    # its code state, read by the identity
    await code_links.live_links(ORG, [memory[:5]], ch=ch)
    await _live_links_under_postgres(ch, memory[:5])
    await code_links.served_heads(ORG, [memory[:5]], scope=WHOLE_NAMESPACE, ch=ch)
    if c["scoped"]:
        # a session-start slot narrowed to one session: its refs, its gap check, its heads,
        # and the heads behind the code state of its listing's rows; memory.health's
        # repositories under that scope
        own = ReadFilters(scope="own_session", user_id="u1", session_id="s1")
        await event_refs.cued_in_namespace(ORG, NS, scope=own, cns="code-a", limit=5, ch=ch)
        await event_refs.has_cued_refs(ORG, NS, repos, scope=own, ch=ch)
        await event_refs.code_namespaces_of(ORG, NS, scope=own, ch=ch)
        await code_links.heads_by_identity(ORG, [memory], scope=own, ch=ch)
        await code_links.served_heads(ORG, [memory[:5]], scope=own, ch=ch)
    await event_refs.ref_repos(ch=ch)
    head = {"namespace": NS, "agent": AGENT, "user_id": "-", "session_id": "-", "memory_key": "k"}
    await event_refs.first_written(ORG, [head | {"mid": _REF_MID, "sha": "a" * 64}], ch=ch)
    # under Postgres, a page's refs and first writes of every org
    await event_refs.refs_for_memories_in([(ORG, NS, _REF_MID)], ch=ch)
    page = [head | {"org": ORG, "mid": _REF_MID, "sha": "a" * 64}]
    await event_refs.first_written_in(page, ch=ch)
    await _unlinkable_under_postgres(ch, {ORG: {_REF_MID}}, event_refs.TABLE)
    after = (ORG, NS, _REF_MID, "code-a", "12") if c["scoped"] else None
    await code_links.sweep_page(after, 5, table=event_refs.TABLE, ch=ch)
    row = event_refs.ref_row(_REF, written_at=datetime(2026, 1, 1))
    await event_refs.insert([row], ch=ch)


async def _scope_ended_runs(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The runs read behind a session memory's end: the whole namespace's, and the one a
    request narrowed to one session sends."""
    from server.memory.store import scope_ended

    await scope_ended.session_runs(ORG, NS, {"s1": ["s1"]}, WHOLE_NAMESPACE, ch=ch)
    if c["scoped"]:
        own = ReadFilters(scope="own_session", user_id="u1", session_id="s1")
        await scope_ended.session_runs(ORG, NS, {"s1": ["s1"]}, own, ch=ch)


async def _instruction_refs(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.store import instructions

    own = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    await instructions.locate_repo_keys(
        ORG,
        [NS],
        "repo:0123456789",
        scope=own if c["narrowed"] else WHOLE_NAMESPACE,
        prefixes=["01234567-89ab"] if c["prefixes"] else (),
        ch=ch,
    )
    # Two shadows' sets that carry items.
    await instructions.locate_per_item_keys(
        ORG,
        {f"{NS}~derived": frozenset({21, 22}), "n2~derived": frozenset({23})},
        "repo:0123456789",
        user_id="u1",
        scope=own if c["narrowed"] else WHOLE_NAMESPACE,
        cap=20,
        ch=ch,
    )
    # The names a hide or a plan reads, a sync's with the ids it names, and a plan's under
    # a token narrowed to one user or one session.
    names = [NS, f"{NS}~derived"]
    await instructions.refs_for_repo(ORG, "0123456789", names, ch=ch)
    await instructions.refs_for_repo(ORG, "0123456789", names, ids=["01234567-89ab"], ch=ch)
    if c["narrowed"]:
        session = ReadFilters(scope="own_session", user_id="u1", session_id="s1")
        for scope in (own, session):
            await instructions.refs_for_repo(ORG, "0123456789", names, scope=scope, ch=ch)
    await instructions.refs_for_memories(ORG, [(NS, "00000000-0000-0000-0000-000000000001")], ch=ch)
    await instructions.org_has_refs(ORG, ch=ch)
    # Under an erasure (the rows below answer one), a ref of a gone memory is deleted again.
    ref = instructions.RefRow(namespace=NS, memory_id="00000000-0000-0000-0000-000000000001")
    await instructions.insert_refs(ORG, "0123456789", [ref], ch=ch)


async def _consolidation_candidates(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The rows `memory.consolidate` reads to merge, and `memory.consolidate_apply` reads
    again by the ids a preview answered; the ids and keys are bound values, so the whole
    identity's read is the same statement."""
    from server.memory.api.models_common import _Identity
    from server.memory.app import consolidate

    one = "00000000-0000-0000-0000-000000000001"
    await consolidate.candidates(
        ch,
        _Identity(org=ORG, namespace=NS, agent=AGENT, user_id="u1"),
        age_cutoff=datetime(2026, 1, 1),
        limit=100,
        model=MODEL,
        ids=[one],
        keys=["k1"],
    )


def _filtered_legs() -> list[Case]:
    # Leave room to cross every combination with both label scopes.
    return [
        Case(
            name + suffix,
            HS,
            drive,
            {
                switch: (False, True),
                "run_id": (False, True),
                "tags": (False, True, "every"),
                "typed": (typed,),
                "entity_type": (False, "few"),
            },
        )
        for name, drive, switch in (
            ("key_match", _key_match, "component"),
            ("digest_descent", _digest_descent, "agent"),
        )
        for suffix, typed in (("", False), (".category", True))
    ]


def cases() -> list[Case]:
    return [
        Case(
            "chunk_leg",
            f"{MS}.chunks",
            _chunks,
            {
                "words": (True, False),
                "entities": (False, True),
                "session_ids": (False, True),
                "user_id": (False, True),
            },
            rows=_CHUNK_ROWS,
        ),
        Case(
            "chunk_graph",
            f"{MS}.chunks",
            _chunk_graph,
            {"user_id": (False, True), "exclude_tags": (False, True)},
            rows=_CHUNK_ROWS,
        ),
        Case("chunk_neighbours", f"{MS}.chunks", _chunk_neighbours, {"user_id": (False, True)}),
        Case("recency_backfill", f"{MS}.pool", _recency_backfill, {"user_id": (False, True)}),
        Case(
            "ask_bridge",
            "server.memory.app.ask.completion",
            _ask_bridge,
            {"user_id": (False, True), "tags": (False, True)},
        ),
        Case(
            "ask_trust_read",
            "server.memory.app.ask.reader",
            _ask_trust_read,
            {"agent": (False, True), "user_id": (False, True), "session_id": (False, True)},
        ),
        Case(
            "search_trace",
            f"{MS}.search",
            _search_trace,
            {"entities": (False, True)},
        ),
        Case(
            "search_trace_log",
            "server.memory.app.search.trace",
            _search_trace_log,
            {"filtered": (False, True)},
        ),
        Case(
            "lexical_fallback",
            f"{MS}.side_legs",
            _lexical,
            {
                "scope": ("private", "shared"),
                "memory_type": (False, True),
                "user_id": (False, True),
                "tags": (False, True),
            },
            rows=_LEXICAL_ROWS,
        ),
        *_filtered_legs(),
        Case(
            "named_key",
            HS,
            _named_key,
            {
                "scope": ("shared", "private"),
                "reviewed": (False, True),
                "user": (False, True),
                "entity_type": (False, "few"),
            },
        ),
        # A decision read's filter: the semi-join on the lineage edges for a mined origin
        # and for `recorded`, and a person's tag group beside an origin.
        Case(
            "key_match.decision_filter",
            HS,
            _key_match,
            {"component": (False, True), "run_id": (False,), "decision": _DECISION_KINDS},
        ),
        Case(
            "named_key.decision_filter",
            HS,
            _named_key,
            {
                "scope": ("private",),
                "reviewed": (False,),
                "user": (False,),
                "entity_type": (False,),
                "decision": _DECISION_KINDS,
            },
        ),
        Case("key_match_precheck", HS, _key_match_precheck, {"bounded": (False, True)}),
        Case(
            "replaced_facts",
            HS,
            _replaced_facts,
            {"category": (False, True), "user_id": (False, True)},
        ),
        Case(
            "superseded_naming",
            HS,
            _superseded_naming,
            {"query": ("redis", "redis or REDIS_URL"), "user_id": (False, True)},
        ),
        # The arms that read loom.memory_embeddings outside the fact leg
        Case(
            "anchor_pool",
            HS,
            _anchor_pool,
            {
                "entities": (True, False),
                "dates": (False, True),
                "agent": (False, True),
                "run_id": (False, True),
                "tags": (False, True),
                # codes first, and the exact statement with its one sort
                "vector_search_quantized_codes": (True, False),
            },
        ),
        Case(
            "anchor_pool.tag_filters",
            HS,
            _anchor_pool,
            {
                "typed": (False, True),
                "entities": (True, False),
                "dates": (False, True),
                "agent": (False, True),
                "tags": ("every",),
                "vector_search_quantized_codes": (True, False),
            },
        ),
        Case(
            "anchor_pool.entity_type",
            HS,
            _anchor_pool,
            {
                "entities": (True, False),
                "dates": (False, True),
                "agent": (False, True),
                "entity_type": ("few", "many"),
            },
        ),
        Case(
            "anchor_pool.decision_filter",
            HS,
            _anchor_pool,
            {
                "entities": (True,),
                "dates": (False,),
                "decision": _DECISION_KINDS,
                "vector_search_quantized_codes": (True, False),
            },
        ),
        Case("digest_descent.decision_filter", HS, _digest_descent, {"decision": _DECISION_KINDS}),
        Case(
            "graph_legs",
            f"{MS}.graph",
            _graph_legs,
            {"hops": (1, 2), "triples": (False, True), "accessible": (False, True)},
            # A count above zero, so the aggregate goes on to its item list.
            rows=rows_by_substring({"SELECT count() AS cnt, sum(numeric_value)": [{"cnt": 1}]}),
        ),
        Case(
            "summary_legs",
            f"{MS}.summaries",
            _summary_legs,
            {
                "user_id": (False, True),
                "observed": (False, True),
                "tag_filter": (False, True),
            },
        ),
        Case(
            "memory_repo.reads",
            MR,
            _memory_reads,
            {
                "agent": ("*", "bot"),
                "user_id": ("-", "alice"),
                "as_of": (False, True),
                "order_by": ("created_at_desc", "created_at_asc"),
            },
        ),
        Case("memory_repo.related", MR, _related_by_entities, {}, rows=_RELATED_ROWS),
        Case("memory_repo.past_time", MR, _past_time_reads, {"narrowed": (False, True)}),
        Case(
            "memory_repo.upstream",
            MR,
            _upstream_reads,
            {"narrowed": (False, True)},
            rows=_LADDER_ROWS,
        ),
        Case("memory_repo.credit_pick", MR, _credit_pick, {"bounded": (False, True)}),
        Case(
            "memory_repo.finders",
            MR,
            _memory_finders,
            {
                "scope": ("private", "shared"),
                "user_id": (False, True),
                "vector": (False, True),
                "session": (False, True),
            },
        ),
        Case(
            "memory_get.chunk",
            "server.memory.app.handlers",
            _chunk_get,
            {"user_id": (False, True)},
            rows=_LONG_VALUE_CHUNKS,
        ),
        Case("memory_repo.webhooks", MR, _memory_webhooks, {}),
        Case("memory_repo.workers", MR, _memory_workers, {"filters": (False, True)}),
        Case("memory_repo.entity_write", MR, _entity_write, {}, rows=_entity_rows()),
        Case(
            "memory_repo.embedding_stubs",
            MR,
            _embedding_stubs,
            {},
            rows=_STUB_ROWS,
        ),
        Case(
            "memory_repo.expired_candidates",
            MR,
            _expired_candidates,
            {"filters": (False, True)},
            rows=_EXPIRED_ROWS,
        ),
        Case(
            "memory_repo.queue_for_embedding",
            MR,
            _queue_for_embedding,
            {},
            rows=_QUEUE_ROWS,
        ),
        Case("memory_repo.keys_and_fence", MR, _keys_and_fence, {}),
        Case(
            "consolidation_candidates",
            "server.memory.app.consolidate",
            _consolidation_candidates,
            {},
        ),
        Case("memory_repo.kind_heads", MR, _kind_heads, {"first": (False, True)}),
        Case(
            "memory_repo.live_revisions",
            MR,
            _live_revisions,
            {"named": ("id", "identity", "both", "review", "decision")},
            rows=_CITED_ROWS,
        ),
        Case("memory_repo.proposal_decision_reads", MR, _proposal_decision_reads, {}),
        Case("memory_repo.any_decision_record", MR, _any_decision_record, {}),
        Case("memory_repo.judged_record_labels", MR, _judged_record_labels, {}),
        Case(
            "deep_evidence",
            DE,
            _deep_evidence,
            {"hits": ("named", "record", "both"), "asked": (False, True), "held": (False, True)},
            rows=_LINK_ROWS,
        ),
        Case(
            "literal_turns",
            "server.memory.app.ask_literal_evidence",
            _literal_turns,
            {"held": (False, True), "asked": (False, True)},
        ),
        Case(
            "waiting_batches",
            "server.memory.app.pending_evidence",
            _waiting_batches,
            {"narrowed": (False, True), "window": (False, True), "held": (False, True)},
        ),
        Case(
            "source_bodies",
            "server.memory.app.search.payload",
            _source_bodies,
            {"hits": ("named", "record", "both"), "asked": (False, True)},
            rows=_LINK_ROWS,
        ),
        Case(
            "evidence_support",
            "server.memory.app.search.evidence_support",
            _evidence_support,
            {"hits": ("named", "record", "both", "copied", "all"), "asked": (False, True)},
        ),
        Case(
            "summary_sources.stored_session_digest",
            "server.memory.store.summary_sources",
            _stored_session_digest,
            {},
            rows=rows_by_substring(
                {
                    "SELECT derived_from, key_facts": [
                        {"derived_from": ["k"], "key_facts": ["a fact"]}
                    ]
                }
            ),
        ),
        Case("served.sums", "server.memory.store.served", _served_sums, {}),
        Case("run_reads.item_lost_at", "server.memory.store.run_reads", _item_lost_at, {}),
        Case("me_routes.sharing_agents", "server.identity.app.me_routes", _sharing_agents, {}),
        Case(
            "scope_ended.runs",
            "server.memory.store.scope_ended",
            _scope_ended_runs,
            {"scoped": (False, True)},
        ),
        Case(
            "code_links.stale_of_served",
            "server.memory.store.code_links",
            _stale_links,
            {"keys": (False, True)},
        ),
        Case(
            "code_links.pages",
            "server.memory.store.code_links",
            _link_pages,
            {"after": (False, True)},
        ),
        Case(
            "code_links.revision_cursors",
            "server.memory.store.code_links",
            _revision_cursors,
            {},
            rows=_RESCAN_ROWS,
        ),
        Case(
            "code_links.queue_view_drop",
            "server.core.schema.link_queue_view",
            _queue_view_drop,
        ),
        Case(
            "code_links.unlinked_reads",
            "server.memory.store.code_links",
            _unlinked_reads,
            {"scoped": (False, True)},
        ),
        Case(
            "event_refs.reads",
            "server.memory.store.event_refs",
            _event_refs,
            {"scoped": (False, True)},
            rows=_REF_ROWS,
        ),
        Case(
            "change_requests.reads",
            "server.memory.store.change_requests",
            _change_requests,
            {"scoped": (False, True)},
            rows=_CHANGE_ROWS,
        ),
        Case(
            "instruction_refs.reads",
            "server.memory.store.instructions",
            _instruction_refs,
            {"prefixes": (False, True), "narrowed": (False, True)},
            rows_by_substring({"loom.erasure_requests": [{"org": ORG}]}),
        ),
    ]
