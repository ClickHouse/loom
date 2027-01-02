"""Pure statement builders and worker passes outside the search path:
reconcile / sweep / usage-fold workers, the recall builder, the
integrity and census constants, the response cache, the admin readers,
the instance export's shadow probe."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from tests.analyzer.cases._common import NS, ORG, rows_by_substring
from tests.analyzer.corpus import Case, RecordingCH

# The fragment `collection_clause` gives an org admin with one grant (pinned to the builder
# in tests/unit/test_ops_incidents.py).
SOURCES_SCOPE = (
    " AND (NOT startsWith(namespace, {col_prefix:String})"
    " OR namespace IN {col_readable:Array(String)})"
)
SOURCES_SCOPE_PARAMS = {"col_prefix": "col-", "col_readable": ["col-board"]}


async def _pure_builders(ch: RecordingCH, c: dict[str, Any]) -> None:
    from bench.code_grep_replay import RECOUNT_SQL
    from server.identity.app.traffic_class_registry import REGISTRY_CLASS_SQL
    from server.identity.store import namespace_census as nc
    from server.insights.store.admin import _orgs_filter, budget_violations_sql
    from server.llm.cache import read_sql
    from server.memory.app import chunk_links as cl
    from server.memory.app import sensitivity_sweep as sw
    from server.memory.app.reinforcement import folds_by_memory_sql, reinforcement_lookup_sql
    from server.memory.store import integrity as ir
    from server.memory.store import sensitivity_sweep_sql as sweep_sql
    from server.memory.store.sweeps import entity_vectors_live_sql
    from server.memory.workers.orphan_vector_reconcile import orphan_identities_sql
    from server.memory.workers.usage_fold import (
        ACTED_STATEMENT,
        FOLDED_STATEMENT,
        IDENTITY_STATEMENT,
    )

    scoped = c["scoped"]
    # a bound on no column, on one key, and past (or up to the end of) one agent
    bounds = ((), sweep_sql.SORT_KEY, sweep_sql.AGENT_KEY)
    for sql in (
        read_sql(),
        ir.integrity_counts_sql(),
        ir.DIM0_WITH_VECTOR_SQL,
        ir.TOMBSTONE_STATUS_DRIFT_SQL,
        ir.ACTIVE_PAST_VALID_TO_SQL,
        ir.HIGH_WITH_EMBEDDING_SQL,
        # over every org, and with the scope bound in the head read and both subqueries
        ir.high_with_chunk_sql(org=ORG if scoped else None, namespace=NS if scoped else None),
        nc.UNREGISTERED_LIVE_SQL,
        nc.BENCH_GC_CANDIDATES_SQL,
        # the fragment the scoped reader sends, so the corpus holds no text of its own
        budget_violations_sql(_orgs_filter([ORG] if scoped else None)[0]),
        cl.KEYS_SQL,
        *(
            build(
                org=ORG if scoped else None,
                namespace=NS if scoped else None,
                since_days=7 if scoped else None,
                after=after,
            )
            for build in (sweep_sql.keys_sql, sweep_sql.scan_sql)
            for after in bounds
        ),
        *(  # a pass that went back to the first key, or rereads an agent it moved past
            sweep_sql.keys_sql(
                org=ORG if scoped else None,
                namespace=NS if scoped else None,
                since_days=7 if scoped else None,
                after=after,
                stop=stop,
            )
            for after in bounds
            for stop in bounds[1:]
        ),
        sw.HIGH_WITH_EMBEDDING_SQL,
        *(  # a page of the keys whose live `high` head has a live embedding row or chunk
            sweep_sql.under_high_keys_sql(
                org=ORG if scoped else None, namespace=NS if scoped else None, after=after
            )
            for after in bounds[:2]
        ),
        reinforcement_lookup_sql(),
        folds_by_memory_sql(),
        REGISTRY_CLASS_SQL,
        entity_vectors_live_sql(),
        orphan_identities_sql(),
        ACTED_STATEMENT,
        IDENTITY_STATEMENT,
        FOLDED_STATEMENT,
        RECOUNT_SQL,
    ):
        await ch.query_all(sql, {})


async def _recall(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.knowledge.domain.session_reach import NamespaceReach, Reach
    from server.knowledge.store import session_lexical as L

    f = L.TurnFilter(
        org=ORG,
        namespaces=[NS],
        reach=Reach(
            me="human:a@x.io",
            mine=("human:a@x.io",),
            by_ns={NS: NamespaceReach(NS, False, False, False, 0, "")},
        ),
        narrow="all" if c["filters"] else "any",
        narrow_tokens=["deploy", "window"],
        since=datetime(2026, 1, 1, tzinfo=UTC) if c["filters"] else None,
        until=datetime(2026, 2, 1, tzinfo=UTC) if c["filters"] else None,
        role="user" if c["filters"] else None,
        agent="bot" if c["filters"] else None,
        user_id="alice" if c["user_id"] else None,
        thread_id="s1" if c["user_id"] else None,
        # The class memory.ask's dated-turn recall leaves out under its hold.
        exclude_class="external" if c["filters"] else None,
    )
    relevance = c["order"] == "relevance"
    scoring = L.Scoring(tokens=["deploy", "window"], idfs=[1.2, 0.7], avgdl=12.0)
    await L.evidence_page(
        f,
        scoring if relevance else None,
        counted=["deploy", "window"],
        order=c["order"],
        limit=21,
        offset=0 if c["cursor"] else 10,
        cursor=(datetime(2026, 1, 15, tzinfo=UTC), "k1") if c["cursor"] else None,
        ch=ch,
    )
    await L.evidence_count(f, ch=ch)


async def _worker_passes(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.insights.store import admin as admin_repo
    from server.memory.app import sensitivity_sweep as sw
    from server.memory.store import integrity as ir
    from server.memory.workers import orphan_vector_reconcile as ovr

    org = ORG if c["scoped"] else None
    await ovr.run_pass(ch=ch)
    await sw.scan(
        org=org,
        namespace=NS if c["scoped"] else None,
        since_days=7 if c["scoped"] else None,
        limit=10,
        page_size=10,
        pages=1,
        ch=ch,
    )
    await ir.integrity_counts(ch=ch)
    # The closing count of `loom sensitivity-sweep`: live `high` rows with a live chunk.
    await sw.high_with_chunk_count(org=org, namespace=NS if c["scoped"] else None, ch=ch)
    await ir.dangling_links(limit=5, org=org, namespace=NS if c["scoped"] else None, ch=ch)
    await admin_repo.list_loom_tables(ch=ch)
    await admin_repo.budget_violations(3600, 50, orgs=[org] if org else None, ch=ch)
    # The worker_status reads the admin handler and the
    # supervisor make (latest row per key, the resume cursor, the last passes).
    from server.workers import status_store

    await status_store.latest_rows(ch=ch)
    await status_store.resume_cursor("embedding_worker", ch=ch)
    await status_store.resume_cursor("embedding_worker", this_host=True, ch=ch)
    await status_store.last_passes("embedding_worker", "deploy:workers:", this_host=True, ch=ch)
    # What one worker's passes of 28 days counted: its own range of the sort key.
    await status_store.counts_reading(status_store.COUNTS_READING_WORKER, ch=ch)
    # The integrity census's newest row and its age, from which a pass reads a count.
    from server.observability import integrity_census

    await integrity_census.stored_reading("high_with_embedding", "high_with_chunk", ch=ch)
    # ops.incidents: the deployment's failing workers, the org's request failures and its
    # failing document sources.
    from server.insights.store import ops as ops_store
    from server.knowledge.store import sources as source_store

    await status_store.failing_streaks(["embedding_worker"], "deploy:web:blue", 3, 6, ch=ch)
    await ops_store.request_errors_by_class(ORG, 15, ch=ch)
    # The ClickHouse-only mode's read: the failures and the latency objective's windows.
    await ops_store.request_objectives(ORG, 15, ch=ch)
    # A platform admin's read of every collection, and an org admin's, which leaves out
    # the collections it cannot read (`collection_clause`).
    await source_store.failing_sources(ORG, sample=5, scope="", scope_params={}, ch=ch)
    await source_store.failing_sources(
        ORG, sample=5, scope=SOURCES_SCOPE, scope_params=SOURCES_SCOPE_PARAMS, ch=ch
    )
    # The entity catalogue partitions the removal guard holds, under the same scope.
    from server.knowledge.store import entity_catalog_state

    await entity_catalog_state.held_catalogues(
        ORG, scope=SOURCES_SCOPE, scope_params=SOURCES_SCOPE_PARAMS, ch=ch
    )
    # The sources whose oldest followed channel waits for its notice past the cutoff.
    await source_store.notice_waiting_sources(
        ORG,
        sample=5,
        cutoff="2026-01-01T00:00:00+00:00",
        scope=SOURCES_SCOPE,
        scope_params=SOURCES_SCOPE_PARAMS,
        ch=ch,
    )
    # namespace.worklist: the members of each Slack source's state its count of the
    # channels waiting for their notice reads.
    await source_store.read_follow_states(ORG, NS, {"chat": "s1", "eng": "s2"}, ch=ch)
    # The source governance pass's link repair: the removal marks of an org's sources
    # retired in the last day, the member alone, in one read across namespaces.
    await source_store.read_removal_marks(
        ORG, {(NS, "decks"): "s1", ("team-ops", "runbooks"): "s2"}, ch=ch
    )
    # The cost-cap verdict for a pass's namespaces in one statement.
    from server.observability import budget

    await budget.namespaces_over_cap([(ORG, NS), (ORG, "n2")], ch=ch)
    # The usage fold's batch: the cut, the totals page, the identity read, the
    # reinforcement rows.
    from server.memory.workers import usage_fold as uf

    now = datetime(2026, 1, 1, tzinfo=UTC)
    await uf._fold_batch(ch, uf.UsageFoldConfig(), uf.UsageFoldResult(), (now, ORG, NS, "m1"))
    # The conversation embedding repair walk: a first page, and one past its cursor.
    from server.knowledge.store import conversations as conversation_repo

    since = datetime(2026, 1, 1)
    until = datetime(2026, 1, 2)
    edge = conversation_repo.WalkedTurn(since, "", "", "", "", "")
    first = await conversation_repo.turns_to_embed(edge, since=since, until=until, limit=9, ch=ch)
    after = conversation_repo.WalkedTurn(since, ORG, NS, "t1", "a1", "m1")
    await conversation_repo.turns_to_embed(
        first[-1] if first else after, since=since, until=until, limit=9, ch=ch
    )
    await conversation_repo.backfill_embedding_repos(since=since, ch=ch)
    await conversation_repo.backfill_embedding_repos(since=since, exclude_orgs=("off-org",), ch=ch)


# The usage fold's cut always answers one row; backfill_embedding_repos answers one
# open namespace and candidate scope so all three statements' shapes are recorded.
_FOLD_CUT_ROWS = rows_by_substring(
    {
        "max(b) AS last": [{"n": 1, "last": datetime(2026, 1, 1), "read_at": datetime(2026, 1, 2)}],
        "SELECT DISTINCT e.org, e.namespace": [{"org": ORG, "namespace": NS}],
        "LIMIT 50 BY e.org, e.namespace": [{"org": ORG, "namespace": NS, "thread_id": "t1"}],
    }
)


async def _usage_reconcile(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The usage reconcile walk's step: the next org, a slice end, the slice's totals,
    from an org's first key or from a key inside it, to a key or to the org's end."""
    from server.memory.store import usage

    after = (NS, "6b47c9b7-0000-0000-0000-000000000001") if c["inside"] else None
    upto = (NS, "6b47c9b7-0000-0000-0000-000000000009") if c["bounded"] else None
    await usage.next_usage_org(ORG, ch=ch)
    await usage.usage_slice_end(ORG, after, rows=100_000, ch=ch)
    at = datetime(2026, 1, 1, tzinfo=UTC)
    await usage.usage_slice_totals(ORG, after, upto, since=at, before=at, ch=ch)


def _many() -> list[str]:
    """1,100 names of 64 characters: more than one bound parameter carries
    (`ch_params.FIELD_BYTES`), so a statement binds them in two."""
    return [f"m{i:063d}" for i in range(1100)]


async def _capacity_reading(ch: RecordingCH, c: dict[str, Any]) -> None:
    from unittest.mock import patch

    from server.core import pg
    from server.insights.store import ops

    # Under the Postgres authority: no org owes a delivery (`current`), or one does and
    # leaves the mirror count, with no active row on the head (`empty`) or with one.
    owing = [] if c["registry"] == "current" else [{"org": ORG}]
    rows = [{"active": True}] if c["registry"] == "active" else []
    with (
        patch.object(pg, "enabled", return_value=True),
        patch.object(pg, "fetch", side_effect=[owing, rows]),
    ):
        await ops.capacity_class_reading(ch=ch)


async def _admin_readers(ch: RecordingCH, c: dict[str, Any]) -> None:
    """Every reader of the admin store, by its signature: as an operator and as any other
    caller, over one org and over an org list that needs two parameters, with no hidden
    pair and with a pair list that needs two parameters, and `fleet_cost` in each
    grouping. The combination holds a flag for each list, not its names: a drive's error
    line prints the combination whole."""
    import inspect

    from server.insights.store import admin as admin_repo

    org = ORG if c["scoped"] else None
    orgs = _many() if c["orgs"] == "two_parameters" else [ORG]
    hidden = [(ORG, name) for name in _many()] if c["hidden"] == "two_parameters" else []
    for name, fn in inspect.getmembers(admin_repo, inspect.iscoroutinefunction):
        if name.startswith("_") or name == "list_loom_tables":
            continue
        sig = inspect.signature(fn)
        kwargs: dict[str, Any] = {}
        args: list[Any] = []
        for pname, p in sig.parameters.items():
            if pname == "ch":
                kwargs["ch"] = ch
                continue
            if p.default is not inspect.Parameter.empty:
                if pname in ("org", "namespace") and org is not None:
                    kwargs[pname] = org if pname == "org" else NS
                elif pname == "orgs" and org is not None:
                    kwargs[pname] = orgs
                elif pname == "operator":
                    kwargs[pname] = c["operator"]
                elif pname == "hidden":
                    kwargs[pname] = hidden
                elif pname == "collections":
                    # A signed-in summary always names the collections it reads.
                    kwargs[pname] = [(ORG, "col-x")] if c["scoped"] else None
                continue
            value: Any
            if pname == "group_by":
                value = c["group_by"]
            elif pname == "org":
                value = ORG
            elif pname in ("namespace", "ns"):
                value = NS
            elif pname == "served":
                value = [(ORG, "")]
            elif p.annotation in ("int", int):
                value = 10
            elif p.annotation in ("float", float):
                value = 1.0
            elif p.annotation in ("bool", bool):
                value = c["scoped"]
            elif "list" in str(p.annotation):
                value = ["x"]
            elif "datetime" in str(p.annotation):
                value = datetime(2026, 1, 1, tzinfo=UTC)
            else:
                value = "x"
            if p.kind is inspect.Parameter.KEYWORD_ONLY:
                kwargs[pname] = value
            else:
                args.append(value)
        try:
            await fn(*args, **kwargs)
        except Exception:  # noqa: BLE001 — a reader whose stub answer does not fit still rendered its statement
            continue


_ADMIN_ROWS = rows_by_substring(
    {"system.columns": [{"name": "consumer", "n": 1}], "count()": [{"n": 1}]}
)


async def _restricted_sets(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The restricted or closed directory rows of the orgs a platform-admin diagnostic
    reads: of one org, and of an org list that needs two parameters."""
    from server.identity.app import namespace_classification

    orgs = _many() if c["orgs"] == "two_parameters" else [ORG]
    await namespace_classification.restricted_sets(orgs)


async def _scope_totals(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.cli import authority_mover

    await authority_mover._scope_totals(ch, (ORG, NS), threads=1)


async def _usage_credit(ch: RecordingCH, c: dict[str, Any]) -> None:
    """run.retract_credit's check for a mutation still rewriting the events, its check
    that a run has a label at all, and its read of the labels still counting: a run's or
    a window's, every principal's (an admin on a run) or the caller's own; and
    run.complete's reads of the memories it names, in the whole namespace and in one
    user's scope, and of what the run reported before, and the labels `run.list` answers of
    a page's runs; an import's read of the rows its agent already reinforced; and the
    totals of rows of the namespace and its shadow, and what a run reported before for
    them, a kept version among them."""
    from server.core.naming import shadow_of
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
    from server.memory.store import usage, usage_credit

    mid = "00000000-0000-0000-0000-000000000001"
    rows = [(NS, mid, False), (shadow_of(NS), mid, True)]
    for scope in (WHOLE_NAMESPACE, ReadFilters("own_user", user_id="u", session_id=None)):
        await usage.live_memories_by_key(ch, ORG, NS, ["k1"], scope=scope)
    pairs = [(ns, m) for ns, m, _k in rows]
    await usage.evidence_recorded_by(ORG, pairs, "okf-import", ch=ch)
    await usage.usage_totals_of(ORG, pairs, ch=ch)
    await usage_credit.mutation_running(ch)
    await usage_credit.run_has_labels(ORG, NS, "r1", ch=ch)
    await usage_credit.reported_kinds(ORG, "r1", rows, ch=ch)
    await usage_credit.run_labels(ORG, NS, ["r1", "r2"], ch=ch)
    at = datetime(2026, 1, 1)
    by_run = c["form"] == "run"
    await usage_credit.net_credit(
        ORG,
        NS,
        ts_from=at,
        run_id="r1" if by_run else None,
        since=None if by_run else at,
        until=None if by_run else datetime(2026, 1, 2),
        actors=["user:a"] if c["own"] else None,
        limit=10,
        ch=ch,
    )


async def _first_pass(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The empty-table first-pass read, one statement per
    owned table, for every table a worker declares today."""
    from server.tracker.workers.links import OWNED_TABLES as _links_tables
    from server.tracker.workers.test_daily import OWNED_TABLES as _daily_tables
    from server.workers import first_pass as fp

    for owned in (*_links_tables, *_daily_tables, fp.OwnedTable("loom.code_symbol_stats")):
        await fp.held_namespaces(owned, [(ORG, NS)], ch=ch)


async def _profile_fold(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The profile fold's scan, with an identity held (its NOT IN) and without."""
    from server.memory.workers import profile_consolidation as pc
    from server.workers import holds

    if c["held"]:
        pc._HELD.hold([(ORG, NS, "alice")], 600)
    try:
        await pc.run_pass(pc.ProfileConsolidationConfig(max_identities_per_pass=2))
    finally:
        holds._reset_for_tests()


async def _observe_extract(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A session's READY observations and the whole-session context the notes are
    written from (a buffer trigger only binds a parameter)."""
    from server.memory.workers import observe_extract as ox

    session = {
        "org": ORG,
        "namespace": NS,
        "agent": "bot",
        "user_id": "alice",
        "session_id": "s1",
    }
    await ox._load_session_observations(session, ox.ObserveExtractConfig(), ch)
    await ox._load_session_context(session, ch=ch)


async def _capture_inbox(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The capture inbox's reads and its delete: the sweep's aged entries and depth, the
    entries of one session that crystallize lands, and the landed entries."""
    from server.memory.store import capture_inbox

    await capture_inbox.aged(datetime(2026, 1, 1), limit=10, per_org=5, skip=["held-org"], ch=ch)
    await capture_inbox.of_session(
        org=ORG, namespace=NS, agent="bot", user_id="alice", session_id="s1", limit=10, ch=ch
    )
    await capture_inbox.depth(["held-org"], ch=ch)
    await capture_inbox.delete(["entry-1"], ch=ch)


async def _resolver_cluster(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A queue row's cluster: its nearest rows, its key's other sessions, their rows."""
    from server.memory.store import conflict_resolver as queue

    row = {
        "org": ORG,
        "namespace": NS,
        "agent": "bot",
        "user_id": "alice",
        "session_id": "s1",
        "memory_key": "office_city",
        "memory_type": "semantic",
        "embedding": [0.1, 0.2, 0.3],
        "embedding_model": "fake",
    }
    await queue.cluster_peers(row, floor=0.5, limit=4, ch=ch)


# A candidate row for each of the cluster's reads, so the peer-row read runs.
_CLUSTER_ROWS = rows_by_substring(
    {
        "dist": [
            {"agent": "bot", "user_id": "alice", "session_id": "s2", "memory_key": "k", "dist": 0.1}
        ]
    }
)


async def _summary_pages(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.store.summary_pages import verified_summary_page

    await verified_summary_page(
        ch,
        org=ORG,
        namespace=NS,
        where="org={org:String} AND namespace={ns:String}",
        params={"org": ORG, "ns": NS},
        limit=1,
        order=c["order"],
    )


def _summary_page_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    if params.get("after") is not None:
        return []
    return [
        dict(
            agent="bot",
            user_id="alice",
            session_id="s1",
            embedding_model="fake",
            created_at=datetime(2026, 1, 1),
            d=datetime(2026, 1, 1),
            summary_text="legacy",
            key_facts=[],
            derived_from=[],
        )
    ] * params["lim"]


async def _period_sources(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The facts a period's digests compressed: their ids and entities."""
    from server.memory.app import period_digest

    period = period_digest.Period(
        org=ORG, namespace=NS, agent="bot", user_id="alice", digests=({"derived_from": ["k"]},)
    )
    await period_digest._source_memories(ch, period)


async def _period_keys(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The period keys a pass skips, a deleted one included."""
    from server.memory.app import period_digest

    ident = {"org": ORG, "namespace": NS, "agent": "bot", "user_id": "alice"}
    await period_digest._skipped_period_keys(ch, ident, ["period_digest_first_last"], rewrite=False)
    for after in (None, (datetime(2026, 1, 1), "s1")):
        async for _ in period_digest._fetch_digests(ch, ident, after=after):
            pass


async def _conflict_resolver(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.store import conflict_resolver as queue

    held = [(ORG, NS, "bot", "alice", "s1", "fact")] if c["held"] else []
    await queue.owed_rows(limit=10, held=held, ch=ch)
    await queue.unjudged_conflicted_rows(limit=10, held=held, ch=ch)
    value = ("00000000-0000-0000-0000-000000000001", "a" * 64)
    await queue.asserted_versions(ORG, NS, [value], sessions=[value[0]], ch=ch)
    await queue.kept_session_ids(ORG, NS, dict([value]), ch=ch)


async def _audit_publish(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The delivery pass's retried audit insert: the read of what already landed."""
    from server.memory.store import pg_publish

    ts = datetime(2026, 1, 1, tzinfo=UTC)
    row = {"org": ORG, "namespace": NS, "ts": ts, "row_hash": "a" * 64}
    await pg_publish.insert_audit_rows([row], ch=ch, retried=True)


async def _registry_columns(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The columns the repository registry's table has, which its copy at the first Postgres
    boot and a restore read."""
    from server.core import pg_code_repos

    await pg_code_repos.clickhouse_columns(ch)


async def _authority_record(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The boot's read of the recorded authority, and of whether ClickHouse holds memory."""
    from server.core import pg_profile

    await pg_profile._ch_record(ch)
    await pg_profile._ch_holds_memory(ch)


async def _export_shadow_probe(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The instance export's probe of a namespace's derived shadow for a deletion
    refusal."""
    from server.cli import instance_export

    await instance_export.refuse_shadow_refusals(ch, {ORG: [NS]})


async def _export_erasures(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.cli import instance_export

    await instance_export._erasures(ch, [ORG])


async def _absorb_source(ch: RecordingCH, c: dict[str, Any]) -> None:
    """Absorb reads the source through a synchronous client, including the turn stream."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from server.cli import consolidate_people, instance_absorb

    class Source:
        def query(self, sql: str, parameters: dict[str, Any], settings: Any) -> Any:
            ch.calls.append(("query_all", sql, parameters, None))
            return SimpleNamespace(result_rows=[])

        def query_row_block_stream(self, sql: str, **kwargs: Any) -> Any:
            self.query(sql, **kwargs)
            return nullcontext(())

    source = Source()
    instance_absorb._wait_for_erasures(source, "loom", [ORG], 0, lambda: False)
    instance_absorb._check_rename(source, "loom", ORG)
    consolidate_people.People()._participant_keys((source, "loom"), ORG, "target", b"", b"")


async def _export_history(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The head scan in both modes and the history lookup for a revised key."""
    from collections.abc import AsyncIterator
    from unittest.mock import patch

    from server.cli import instance_export
    from server.cli.instance_bundle import TransferRefused

    async def stream(
        client: RecordingCH, sql: str, params: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]:
        for row in await client.query_all(sql, params):
            yield row

    with patch.object(instance_export, "stream_rows", stream):
        async for _ in instance_export.memory_heads(ch, ORG, NS, history=c["history"]):
            pass
    if c["history"]:
        head = {"agent": "a", "user_id": "-", "session_id": "-", "memory_key": "key"}
        try:
            await instance_export._revisions(ch, ORG, NS, head)
        except TransferRefused:
            pass  # the recorder's empty answer has no head


async def _activity(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.cli import instance_activity as activity
    from server.cli import instance_mirrored
    from server.core.label_scope import ItemRef
    from server.tasks.api.models_task import TaskCreateInput

    params = {"org": ORG, "ns": NS}
    await ch.query_all(activity._TURNS, {**params, "days": 0, "shadow": False})
    await instance_mirrored._proofs(ch, ORG, (ItemRef("acl-" + "a" * 24, "doc:one"),))
    await ch.query_all(activity._TODOS, params)
    await activity._inbox(
        ch,
        TaskCreateInput(org=ORG, namespace=NS, title="task", kind="todo", inbox="work"),
        dry=True,
    )


async def _import_history(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.cli import instance_import

    head = {
        "org": ORG,
        "namespace": NS,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "key",
        "memory_id": "00000000-0000-0000-0000-000000000001",
        "version": 2,
    }
    await instance_import._verify_history(ch, [head, {**head, "version": 1}], retry=True)
    await instance_import._missing_versions(ch, [head, {**head, "version": 1}])


async def _reextract_sessions(ch: RecordingCH, c: dict[str, Any]) -> None:
    """`loom reextract`'s read of a namespace's stored transcripts, each turn with the
    class it was stored with, and of the classes of the facts linked to the turns stored
    with none."""
    from server.memory.app.reextract import load_sessions

    await load_sessions(ch, org=ORG, namespace=NS)


# A turn stored with no class, so the read of its facts' classes follows.
_REEXTRACT_ROWS = rows_by_substring(
    {
        "memory_belief_sources": [],
        "loom.memory_evidence": [
            {
                "eid": "00000000-0000-0000-0000-000000000001",
                "session_id": "s",
                "agent": "a",
                "user_id": "-",
                "content": "x",
                "created_at": "2026-01-01 00:00:00",
                "idx": 0,
                "source_class": "",
            }
        ],
    }
)


async def _offload_rows(ch: RecordingCH, c: dict[str, Any]) -> None:
    """Context offloads under the Postgres authority: the read of an offload's bytes from
    its row, the reconcile's check of the rows a restore kept, and the boot copy's page."""
    from server.memory.store import offload_rows

    await offload_rows.content(ORG, NS, "#offload/" + "a" * 32, "b" * 64, ch=ch)
    await offload_rows.held(ORG, [(NS, "tool/log", "b" * 64)], ch=ch)
    await offload_rows.copy_page((ORG, NS, "tool/log"), 2000, pages="page/", ch=ch)


async def _held_documents(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The delivery pass's read of the search documents ClickHouse already holds."""
    from server.memory.store import pg_publish

    await pg_publish.held_document_keys([(ORG, NS, "a", "-", "-", "k1", 7)], ch=ch)


async def _retired_purge(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The retired-version purge's statements: the keyset walk over the retired versions,
    the documents of a namespace whose versions may go, whether it holds a posting, the
    deletes of chunks, their vector copies, postings and retirement rows, the read of
    unfinished mutations, and the read and delete of the turn maps of revisions no longer
    served. The old-tombstone page, without and with the namespaces whose held documents
    stay."""
    from datetime import datetime

    from server.knowledge.domain.legal_holds import held_params
    from server.knowledge.store import discussion_turns, document_purge
    from server.knowledge.store import retired_purge as store

    before = datetime(2031, 5, 1)
    versions = [("fake-ngram-1024", "doc://a", 7)]
    await store.retired_before(ch, before, store.START, 10)
    await store.retired_before(ch, before, (ORG, NS, *versions[0]), 10)
    written = 1_900_000_000 * 10**9
    await store.purgeable_documents(
        ch, ORG, NS, ["doc://a"], deleted_before=before, written_before=written
    )
    await store.holds_postings(ch, ORG, NS)
    await store.delete_chunks(ch, ORG, NS, versions)
    await store.delete_copies(ch, ORG, NS, versions)
    await store.delete_postings(ch, ORG, NS, versions)
    await store.delete_supersessions(ch, ORG, NS, versions)
    await store.unfinished_mutations(ch)
    # the turn maps of the revisions the batch's documents no longer serve
    await discussion_turns.revisions_of(ch, ORG, NS, ["doc://a"])
    await discussion_turns.delete_revisions(ch, ORG, NS, [("doc://a", 2)])
    await document_purge.purge_page(ORG, "loom.document_parses", None, ch=ch)
    held = held_params(ORG, [NS], owners={})
    await document_purge.purge_page(ORG, "loom.document_parses", None, holds=held, ch=ch)


async def _catalogue_removals(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A catalogue's removals of entity records: a key-ordered page of the origin's live
    records a snapshot's write retires from, the whole rows of the keys it retires, the
    keys retired before the history window, their deletes up to each key's retired
    version, whether any retired record of the origin is left, and the deployment's count
    of held partitions the storage gauges read."""
    from server.memory.domain.entity_kinds import PUT_ROWS_MAX
    from server.memory.store import entity_records as store
    from server.observability import otel_probes

    origin = "catalog:directory/accounts"
    await store.live_of_origin(ORG, NS, "account", origin, after="a0", limit=PUT_ROWS_MAX, ch=ch)
    await store.retire(ORG, NS, "account", origin, ["a1", "a2"], datetime(2026, 1, 1), ch=ch)
    await store.expired(ORG, NS, "account", origin, history_days=180, limit=2_000, ch=ch)
    await store.delete_up_to(ORG, NS, "account", {"a1": 7, "a2": 9}, ch=ch)
    await store.retired_left(ORG, NS, "account", origin, ch=ch)
    await ch.query_all(otel_probes._HELD_CATALOGUES_SQL)


async def _parse_currency(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The anchor reconcile's reads of the parse records: each record's currency, which
    reads whether its frontmatter names decisions; the list rows' counts, `decisions`
    link warnings among them; and the page of version-6 records naming decisions that the
    decision links gate's opening re-parses, from the start and after a key."""
    from server.knowledge.store import document_parses as P

    await P.currency(ORG, [(NS, "doc://a")], ch=ch)
    await P.link_targets(ORG, {(NS, "doc://a"): ("sha", 1)}, links_since=4, ch=ch)
    await P.page_parses(ORG, {(NS, "doc://a"): ("sha", 1)}, warnings=True, ch=ch)
    await P.decisions_behind_page(ORG, None, batch=200, version=6, ch=ch)
    await P.decisions_behind_page(ORG, (NS, "doc://a"), batch=200, version=6, ch=ch)


# A purge's step 0 finds one address with one older version, one parse, one chunk
# version and one dataset, and the original stays needed; a whole purge finds one item
# set holding the address, and one below a revision finds one retracted key in each
# owner-keyed table (step 8c), which the residue counts no longer hold. So every delete
# renders but the originals' (`blobs.delete`).
_PURGE_ROWS = rows_by_substring(
    {
        # First: the residue count's SQL wraps the retracted-key reads below, so it must match
        # before them.
        "SELECT owner AS source_uri, count() AS n FROM (": [],
        "AS top FROM loom.item_links": [
            {"owner": "doc://a", "k": [NS, "doc://a", "stated:text", "mentions", 11, 12], "top": 6}
        ],
        "AS top FROM loom.address_alias_owners": [
            {"owner": "doc://a", "k": [21, NS, "doc://b", "doc://a"], "top": 6}
        ],
        "AS top FROM loom.document_facet_items": [
            {"owner": "doc://a", "k": [NS, "team", "core", "doc://a"], "top": 6}
        ],
        # No pre-copy exists: the marker read answers its one aggregate row, empty, so the
        # drive carries on to the residue counts after the purge.
        "FROM loom.authority_copy": [{"m": []}],
        "AS vfloor": [
            {
                "source_uri": "doc://a",
                "vfloor": 5,
                "blobs": ["sha-a"],
                "artifacts": [],
                "doc_ids": ["00000000-0000-0000-0000-00000000000a"],
            }
        ],
        "AS pfloor": [{"source_uri": "doc://a", "pfloor": 3}],
        "SELECT DISTINCT source_uri, doc_version": [{"source_uri": "doc://a", "doc_version": 4}],
        "SELECT DISTINCT source_uri, dataset_id": [{"source_uri": "doc://a", "dataset_id": "ds-1"}],
        "SELECT sha FROM (": [{"sha": "sha-a"}],
        "SELECT DISTINCT item_set_id": [{"item_set_id": 7}],
    }
)


async def _document_purge(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The privacy purge of documents: step 0's reads, every delete of a whole purge or one
    below a revision, the read of the pre-copy's marker, the residue counts, the read of
    unfinished mutations and, for a whole purge, the read of the records at a change's
    closing owner, which only such an address sends. The vector request writes nothing
    here (no namespace has an index); the memory index's case renders the purge window's
    write."""
    from server.knowledge.store import document_purge as P

    uri = "doc://a"
    if c["whole"]:
        floors: dict[str, Any] = {
            "removed_doc_ids": {uri: {"00000000-0000-0000-0000-00000000000a"}},
            "removed_at": {uri: datetime(2031, 1, 1)},
        }
    else:
        floors = {"below_revision": {uri: 3}}
    await P.purge_documents(ORG, NS, [uri], vectors="window", **floors, ch=ch)
    await P.residue_by_uri(ORG, NS, [uri], **floors, ch=ch)
    await P.unfinished_mutations(postings=True, ch=ch)
    if c["whole"]:
        await P._closing_records(ORG, NS, ["code:closing/github://o/n/pull/5"], ch)


async def _document_removals(ch: RecordingCH, c: dict[str, Any]) -> None:
    """Every statement on `loom.document_removals`: the record reads by address, the
    keyset pages by state with each filter, the purge worker's walk and lag, the hold
    release's reads, a rewrite and the finished records' selection and delete."""
    from server.knowledge.app.removal_audit import address_sha256
    from server.knowledge.domain.legal_holds import held_params
    from server.knowledge.domain.removals import Removal
    from server.knowledge.store import document_removals as R

    h = address_sha256("doc://a")
    await R.latest(ORG, NS, [h], ch=ch)
    await R.records_of_cause(ORG, NS, [h], "retention", ch=ch)
    await R.removed_records(ORG, NS, [h], ch=ch)
    await R.removals_where(ORG, NS, state="deferred", limit=10, ch=ch)
    await R.removals_where(
        ORG,
        NS,
        state="candidate",
        kind="privacy",
        cause="rule",
        change_id="c1",
        source_name="drive",
        after=(h, "r1"),
        limit=10,
        ch=ch,
    )
    await R.deferred_uris(ORG, NS, source_name="drive", ch=ch)
    await R.deferred_of(ORG, NS, [h], source_name="drive", ch=ch)
    await R.deferred_namespaces(ch=ch)
    held = held_params(ORG, [NS], owners={})
    await R.free_deferred(ORG, NS, holds=held, after=("", ""), upto="g", limit=1000, ch=ch)
    await R.due_for_purge(("", "", "", ""), 10, ch=ch)
    await R.purges([("o", "n", "a" * 64)], ch=ch)
    await R.oldest_removed_age_s(ch=ch)
    record = Removal(
        removal_id="r1",
        kind="privacy",
        cause="retention",
        state="removed",
        source_name="drive",
        item_type="other_document",
        item_time=None,
        hold_ids=(),
        pass_id="p1",
        source_uri="doc://a",
        address_sha256=h,
    )
    await R.rewrite(ORG, NS, [record], state="purged", hold_ids=None, pass_id="p2", ch=ch)
    cut, _ = await R.expired_finished_keys(ch=ch)
    await R.delete_finished(ORG, NS, [(h, "r1")], cut=cut, ch=ch)


async def _decision_purge(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The decision purge's statements: the ids, records and shared keys read first, every
    delete, the graph rows only the purged keys link, the reads of unfinished mutations
    and of what each mutation table still holds, each mutation, and the residue; the
    versions under a key's other name that state a text a version plan purges or that of
    a memory version it scrubs under the namespace's name; and the derived purge's: the
    identities at its keys, a writer's records of any schema and its deletes with a row
    kept at a key, the tables only a derived row fills, the key tables and suggestions of
    the keys it takes whole, and the shared identity's residue."""
    from server.core.naming import shadow_of
    from server.memory.store import decision_purge as D

    keys = ["decision:a"]
    ids = {"decision:a": {_PURGED_ID}}
    await D.incarnations(ORG, NS, keys, ch=ch)
    await D.record_ids(ORG, NS, keys, ch=ch)
    await D.shared_keys(ORG, NS, keys, ch=ch)
    await D.delete_rows(ORG, NS, keys, ids, ["rec-1"], ch=ch)
    for pair in D.GRAPH_PAIRS:
        await D.graph_owned_only(pair, ORG, NS, keys, ch=ch)
        await D.delete_graph(pair, ORG, NS, [11], ch=ch)
    await D.delete_links(ORG, NS, keys, ch=ch)
    await D.delete_after_graph(ORG, NS, keys, ids, ch=ch)
    await D.delete_heads(ORG, NS, keys, ch=ch)
    # One row's id an entity table holds, another's only its history: every mutation.
    rows = {(*D.EXTRACTOR, "decision:a"): {_PURGED_ID}, (*_PERSON, "note:b"): {_OTHER_ID}}
    await D.send_mutations(ORG, NS, rows, ch=ch)
    await D.residue(ORG, NS, keys, ids, ch=ch)
    await D.versions_stating(
        ORG,
        (shadow_of(NS), *D.EXTRACTOR, "decision:a"),
        ["ab" * 32],
        scrubbed=[2],
        scrubbed_in=NS,
        keeping=["cd" * 32],
        ch=ch,
    )
    await D.versions_stating(
        ORG,
        (shadow_of(NS), *D.EXTRACTOR, "decision:a"),
        [],
        keeping=["cd" * 32],
        written_by=["worker:knowledge-source-sync"],
        ch=ch,
    )
    # Every version there up to a version, not redacted, whatever its text.
    await D.versions_stating(
        ORG, (shadow_of(NS), *D.EXTRACTOR, "decision:a"), [], every_through=7, ch=ch
    )
    kept = [("bot", "u1", "s2", "note:b")]
    await D.identities_at(ORG, NS, ["note:b"], ch=ch)
    await D.record_ids(ORG, NS, ["note:b"], identity=_PERSON, derived=True, ch=ch)
    await D.delete_rows(
        ORG, NS, ["note:b"], {}, ["rec-2"], identity=_PERSON, derived=True, kept=kept, ch=ch
    )
    for identity in (_PERSON, D.SHARED):
        await D.delete_derived(ORG, NS, ["note:b"], identity=identity, kept=(), side_kept=(), ch=ch)
    await D.delete_key_derived(
        ORG, NS, ["note:c"], [(*_PERSON, "note:b")], cited=["note:b", "note:c"], ch=ch
    )
    await D.residue(ORG, NS, ["note:b"], {}, identity=D.SHARED, ch=ch)


_PURGED_ID = "00000000-0000-0000-0000-00000000000a"
_OTHER_ID = "00000000-0000-0000-0000-00000000000b"
_PERSON = ("bot", "u1", "s1")
# An entity table holds the first row's id, the history the second row, and a suggestion
# names a purged key, so every mutation and the suggestions' deletes render.
_DECISION_PURGE_ROWS = rows_by_substring(
    {
        "AS id FROM": [{"id": _PURGED_ID}],
        "SELECT DISTINCT agent, user_id, session_id, memory_key FROM loom.memory_versions": [
            {"agent": "bot", "user_id": "u1", "session_id": "s1", "memory_key": "note:b"}
        ],
        "SELECT DISTINCT fingerprint": [{"fingerprint": "ab" * 32}],
    }
)


def _relink_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """A retired row's sort key for the first read of the retired rows, so the read of
    their heads is rendered too, a key link for a page of key links, so the read of the
    rows of its key is, and a triple a row links, so the read of the links of what it
    carries is."""
    if "status = 'superseded'" in sql and "FINAL" not in sql:
        return [{"agent": "bot", "user_id": "u1", "session_id": "s1", "memory_key": "k1"}]
    if "ORDER BY subject, relation, object, memory_key" in sql:
        return [{"subject": "alice", "relation": "know", "object": "bob", "memory_key": "k1"}]
    if "ORDER BY entity_a, entity_b, memory_key" in sql:
        return [{"entity_a": "alice", "entity_b": "bob", "memory_key": "k1"}]
    if "SELECT DISTINCT subject, relation, object" in sql:
        return [{"subject": "alice", "relation": "know", "object": "bob"}]
    return []


async def _graph_relink(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The relink pass's statements: the namespaces holding links, a slice of row links
    with the count of those without their row's key (a leg's first slice, a later one,
    and the same rows read again), the insert that keys a slice, a page of key links
    (the first page, one after a key link and one inside a key link, every key link and
    those seen since a time) and the rows of its keys that lack a link, the rest of what
    a page's rows lack, a page of the row ids the links name and one of the sort keys
    written since a time, the rows linking a fact at another value (of given ids, and of
    given sort keys written since a time), the rows retired behind another and their
    heads, the links and values of a page's rows, and the write path's judgement of a
    page's rows as the relink reads it, with heads in two steps: the triples and pairs a
    row holds by its key's link, the links of what a row carries, and the rows along a
    retirement."""
    from datetime import datetime
    from types import SimpleNamespace

    from server.memory.app import graph_holders, projections, triple_follow, triple_projections
    from server.memory.store import graph_relink as store

    scope = {"org": ORG, "namespace": NS}
    row = "7f4d7a5e-3a0e-4c53-9c0c-1f6d2b9d2a11"
    since = datetime(2031, 5, 1)
    await store.namespaces_from(ch, org="", namespace="", limit=10)
    for tables, key in (
        (store.TRIPLES, ("alice", "know", "bob", "k1")),
        (store.PAIRS, ("alice", "bob", "k1")),
    ):
        await store.key_slice(ch, tables, **scope, after="", limit=10)
        await store.key_slice(ch, tables, **scope, after=row, limit=10)
        await store.key_slice(ch, tables, org=ORG, namespace=NS, after=row, last=row)
        await store.key_links(ch, tables, **scope, after="", last=row)
        await store.key_links(ch, tables, **scope, after=row, last=row)
        await store.unlinked_page(ch, tables, **scope, after=(), limit=10, since=None)
        await store.unlinked_page(ch, tables, **scope, after=(*key, ""), limit=10, since=since)
        await store.unlinked_page(ch, tables, **scope, after=(*key, row), limit=10, since=None)
        await store.link_page(ch, tables, **scope, after="", limit=10, links=200)
        await store.link_page(ch, tables, **scope, after=row, limit=10, links=200)
        await store.rows_linking_another_value(ch, tables, **scope, rows=[row])
        await store.written_rows_linking_another_value(
            ch, tables, **scope, keys=[("bot", "u1", "s1", "k1")], since=since
        )
    await store.written_keys(ch, **scope, after=(), limit=10, since=since)
    await store.written_keys(ch, **scope, after=("bot", "u1", "s1", "k1"), limit=10, since=since)
    await store.unlinked_of_rows(ch, store.PAIRS, **scope, rows=[row])
    await store.retired_page(ch, **scope, after=(), limit=10, since=None)
    await store.retired_page(ch, **scope, after=("bot", "u1", "s1", "k1"), limit=10, since=since)
    await store.triple_links_of(ch, **scope, rows=[row])
    await store.values_of(ch, **scope, rows=[row])
    await projections.pairs_held_by_key(ch, **scope, pairs=[("alice", "bob")], rows=[row])
    space = SimpleNamespace(**scope)
    winner = "0b5e7c1d-2f3a-4b6c-8d9e-0a1b2c3d4e5f"
    await graph_holders.unlinked_holders(ORG, NS, [("alice", "know", "bob")], ch=ch, rows=[row])
    await triple_projections.link_carried_facts(space, [row], ch=ch, two_step=True)
    await triple_follow.kept_links(space, [(row, winner)], ch=ch)


async def _vector_retirement(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The keyed reads of a key's live vectors before an unembedded row retires them: the
    whole rows a copy needs, or only the sort key a bare tombstone keeps. And the read of a
    copy that retires nothing, which need not be sequentially consistent."""
    from server.memory.store.embeddings import (
        reemit_embedding_rows_for_keys,
        retire_vectors_for_keys,
    )

    key = (ORG, NS, "a", "-", "-", "k1")
    await retire_vectors_for_keys([(key, 7)], ch=ch, bare=c["bare"])
    await reemit_embedding_rows_for_keys([(key, {"expires_at": None})], ch=ch)


async def _vector_method_watch(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The vector method threshold watch's reads: the scope sizes of every vector base
    table, the rows and parts of every graph table, the ledger's vector legs and conflict
    check p95, and the threshold and not-helping slots of every org, of one org and of one
    namespace."""
    from server.core.vectors.index.classes import VECTOR_CLASSES
    from server.knowledge.store import vector_method_watch as store

    await store.scope_rows(model="m", ch=ch)
    await store.graph_rows(ch=ch)
    await store.ledger_legs(window_s=3600, ch=ch)
    await store.conflict_p95(window_s=3600, ch=ch)
    await store.report_slots(ch=ch)
    await store.report_slots(ORG, ch=ch)
    await store.namespace_slots(ORG, NS, VECTOR_CLASSES, ch=ch)


async def _kind_records(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A kind's record retired with its writer's row and a decision's superseded once none
    of its rows stands (under Postgres a reconcile's, against the writers whose heads the
    authority holds: one, and none, an empty typed array, by the server's send deadline),
    the record a live decision writer holds, each writer's active kind record, the decision
    record versions pairs name, the decision keys of runs and the records of ids. Under
    Postgres the heads answer, here with none, and the versions and records no head holds
    are read from the history and the projection, with no FINAL."""
    from server.core import rmt_carry
    from server.memory.app import records as record_ops
    from server.memory.store import pg_records, records

    async def _none(*_: Any, **__: Any) -> Any:
        return []

    async def _no_head(*_: Any, **__: Any) -> Any:
        return None

    async def _no_heads_by_ids(*_: Any, **__: Any) -> Any:
        return [], {}

    async def _deadline(*_: Any) -> float:
        return 1_700_000_000.0

    stubs = {
        "live_writer_head": _no_head,
        "heads_of_pairs": _none,
        "current_records": _none,
        "heads_by_ids": _no_heads_by_ids,
        "writer_records": _none,
    }
    real = {name: getattr(pg_records, name) for name in stubs}
    deadline = rmt_carry.measured_send_deadline
    for name, stub in stubs.items():
        setattr(pg_records, name, stub)
    rmt_carry.measured_send_deadline = _deadline  # type: ignore[assignment]
    try:
        for live in ([("k1", "a", "-", "-")], []):
            await records.tombstone_kind_records(
                ORG, NS, ["k1"], schema="hypothesis", version=7, ch=ch, live=live
            )
            await records.tombstone_kind_records(
                ORG, NS, ["k1"], schema="decision", version=7, ch=ch, status="superseded", live=live
            )
        await records.live_writer_record(ORG, NS, "k1", ch=ch)
        await records.active_kind_records(ORG, NS, "hypothesis", [("k1", "a", "-", "-")], ch=ch)
        await records.decision_record_versions(ORG, NS, [("decision:k", _RECORD_ID)], ch=ch)
        await records.run_decision_keys(ORG, NS, ["r1"], per_run=50, ch=ch)
        await record_ops._records_by_ids(ORG, NS, [_RECORD_ID], schema_name="vendor")
    finally:
        for name, f in real.items():
            setattr(pg_records, name, f)
        rmt_carry.measured_send_deadline = deadline


_RECORD_ID = "00000000-0000-4000-8000-000000000002"
# A field row names a record, so the states read follows, and a record with no key its
# field states read.
_KIND_RECORD_ROWS = rows_by_substring(
    {
        "AND memory_key = '' AND record_id IN": [
            {
                "rid": _RECORD_ID,
                "memory_key": "",
                "mid": "",
                "record_json": "{}",
                "status": "active",
                "valid_at": None,
                "valid_to": None,
                "updated_at": datetime(2026, 1, 1),
            }
        ],
        "FROM loom.memory_record_fields": [
            {"rec": _RECORD_ID, "rid": "r1", "field_name": "f", "value_state": "value"}
        ],
    }
)


async def _records_copy(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The first boot's copy of the keyed records' heads and of their field rows into
    Postgres, from the start and past a page's last key: the next keys with no FINAL,
    then the page's rows FINAL; and the reconcile's reads after a restore."""
    from server.memory.store import records_copy

    await records_copy.copy_heads_page(None, ch=ch)
    await records_copy.copy_heads_page((ORG, NS, "vendor", "k1"), ch=ch)
    await records_copy.copy_fields_page(None, ch=ch)
    await records_copy.copy_fields_page((ORG, NS, "vendor", "rating", _RECORD_ID), ch=ch)
    await records_copy.projection_keys_since(datetime(2026, 1, 1), ch=ch)
    await records_copy.projection_of_keys(ORG, NS, [("vendor", "k1")], ch=ch)


# Each first read answers one key, so the page's FINAL read follows.
_RECORDS_COPY_ROWS = rows_by_substring(
    {
        "SELECT org, namespace, schema_name, memory_key FROM": [
            {"org": ORG, "namespace": NS, "schema_name": "vendor", "memory_key": "k1"}
        ],
        "SELECT org, namespace, schema_name, field_name, record_id FROM": [
            {
                "org": ORG,
                "namespace": NS,
                "schema_name": "vendor",
                "field_name": "rating",
                "record_id": _RECORD_ID,
            }
        ],
    }
)


# One experiment record holding the assessment id read.
_ASSESSED_ROWS = rows_by_substring(
    {
        "value_string": [
            {
                "rec": "00000000-0000-0000-0000-000000000001",
                "field_name": "assessment_id",
                "value_string": "a1",
            }
        ]
    }
)


async def _assessed_fields(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The assessed fields of the experiment records holding some assessment ids, and
    which of those records lie inside a caller's narrowed read scope."""
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.store import records

    scope = ReadFilters(c["scope"], "u1", "s1" if c["scope"] == "own_session" else None)
    await records.assessed_fields(ORG, NS, "experiment", {"a1", "a2"}, scope=scope, ch=ch)


async def _active_records_of_key(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The key's newest active record under a target and its derived shadow, which a
    ClickHouse record write folds onto: any writer's, and one writer's."""
    from server.memory.store import records

    await records.active_records_of_key(ORG, NS, "vendor", "k1", ch=ch)
    await records.active_records_of_key(ORG, NS, "vendor", "k1", identity=("a", "u1", "-"), ch=ch)


async def _scoped_record_rows(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The newest active record of each key a finding names: a links read's, which leaves
    out one past its end, and a record write's, whatever its end."""
    from server.memory.store import records

    refs = [(NS, "finding", "k1"), (NS, "finding", "k2")]
    await records.scoped_record_rows(ORG, refs, ch=ch)
    await records.scoped_record_rows(ORG, refs, for_write=True, ch=ch)


async def _resting_pages(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The documents resting on some decisions: the reverse table's prefix, from its
    start and on from the last document a read took; of one decision, a read on one
    thread."""
    from server.knowledge.store import document_links

    keys = ["decision:0123456789abcdef", "decision:fedcba9876543210"]
    await document_links.resting_pages(ORG, NS, keys, limit=1000, ch=ch)
    await document_links.resting_pages(ORG, NS, keys, limit=1000, after=(NS, "a.md"), ch=ch)
    await document_links.resting_pages(ORG, NS, keys[:1], limit=1000, after=(NS, "a.md"), ch=ch)


async def _derived_into_reads(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The pages built from some documents: the first keys of each in the reverse table,
    then those of one document on from the last key a read took, and the edges at the keys
    taken."""
    from server.knowledge.store import document_links

    docs = [(NS, "kb/one.md"), (NS, "kb/two.md")]
    edge = "0f4e6b0a-5d7e-4c1a-9a51-3c0d6c9b2e11"
    await document_links.reverse_keys(ORG, docs, kind="derived_from", per_target=101, ch=ch)
    await document_links.reverse_keys(
        ORG, docs[:1], kind="derived_from", per_target=202, after=(NS, "p.md", edge), ch=ch
    )
    taken = {docs[0]: [(NS, "p.md", edge), (NS, "q.md", edge)]}
    await document_links.edges_at(ORG, taken, kind="derived_from", ch=ch)


async def _decision_link_reads(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The decision-link pass's reads: the namespaces with rests_on edges, an org's
    probes, the keys among some decisions that edges name, a namespace's oldest live
    edge and next slice, the edges by key and by target hash; the decision mark rows of
    some pages, and the pages and rows naming some addresses."""
    from server.knowledge.store import document_links, document_marks

    keys = ["decision:0123456789abcdef", "decision:fedcba9876543210"]
    docs = [(NS, "doc://a"), ("n2", "doc://b")]
    needles = ['"n/decision:0123456789abcdef"']
    await document_links.rests_on_namespaces(["refused"], ch=ch)
    await document_links.link_probes(ORG, ch=ch)
    await document_links.linked_among(ORG, NS, keys, ch=ch)
    await document_links.oldest_live_version(ORG, NS, ch=ch)
    await document_links.linked_slice(ORG, NS, after=7, limit=100, ch=ch)
    await document_links.naming(ORG, [(NS, k) for k in keys], kind="rests_on", limit=None, ch=ch)
    await document_links.rests_on_edges(ORG, NS, [11], ch=ch)
    await document_marks.decision_episodes(ORG, docs, ch=ch)
    await document_marks.decision_episodes(ORG, docs, needles=needles, ch=ch)
    await document_marks.decision_open_rows(ORG, docs, ch=ch)
    await document_marks.pages_naming(ORG, needles, limit=10_000, ch=ch)
    await document_marks.decision_rows_naming(ORG, needles, outside=[NS], ch=ch)


async def _source_retirements(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.knowledge.store import source_retirements as queue

    item = queue.Retirement(
        ORG,
        NS,
        "decks",
        "00000000-0000-0000-0000-000000000001",
        "gdrive",
        "acl-" + "a" * 24,
    )
    await queue.page(("", ""), ch=ch)
    await queue.pending(item, ch=ch)
    # The copy freshness read: the sources whose switch to mirrored still waits for the
    # retirement it queued in their namespace, several namespaces in one statement.
    await queue.switched_in(ORG, [NS, "team-ops"], limit=10_001, ch=ch)
    await queue.write(item, pending=True, ch=ch)
    await queue.write(item, pending=False, ch=ch)
    # An assigned source's copies, by the key range its id names: one page of addresses,
    # and how many are still live.
    from server.knowledge.store import sources

    await sources.assigned_copies(ORG, NS, item.source_id, "", 500, ch=ch)
    await sources.count_assigned_copies(ORG, NS, item.source_id, ch=ch)
    # The absent share's base: the source's documents, an email thread once, in total
    # and in each of its largest partitions; and the partition of each observed copy.
    await sources.count_assigned_documents_by_partition(
        ORG, NS, item.source_id, besides="", limit=257, ch=ch
    )
    await sources.assigned_partitions(ORG, NS, item.source_id, [f"{item.source_id}/a"], ch=ch)
    # The source list's count of withheld copies: several sources' copies in one
    # statement, grouped by the source id each address names.
    await sources.count_copies_by_source(
        ORG, NS, [item.source_id, "00000000-0000-0000-0000-000000000002"], ch=ch
    )
    # The withheld counts list and inspect answer a reader of the namespace who does not
    # hold a removal entry a copy may carry: the same key ranges, less those copies.
    from server.core.label_scope import LabelScope

    unheld = LabelScope(targets=(NS,), unheld={NS: ("ops#0:everyone",)})
    await sources.count_assigned_copies(ORG, NS, item.source_id, labels=unheld, ch=ch)
    await sources.count_copies_by_source(
        ORG, NS, [item.source_id, "00000000-0000-0000-0000-000000000002"], labels=unheld, ch=ch
    )
    # A mirrored source's copies whose access list is past each source's own cutoff, in
    # the namespace's mirror: several sources in one statement.
    cut = datetime(2026, 1, 1, tzinfo=UTC)
    await sources.count_stale_lists(
        ORG, item.home, {item.source_id: cut, "00000000-0000-0000-0000-000000000002": cut}, ch=ch
    )
    # The copies of the documents a turn names: at most 500 addresses, each a point of
    # the documents' sort key inside (org, namespace) and a granule of the chunks',
    # which sort by embedding model before address.
    await sources.assigned_stored_at(
        ORG, NS, item.source_id, [f"source-doc:{item.source_id}:" + "a" * 64], ch=ch
    )
    # The copy at one address, as a put reads it: whether its chunks are live.
    await sources.document_at(ORG, NS, f"source-doc:{item.source_id}:" + "a" * 64, ch=ch)
    # The list of a mail source's newest thread from one mailbox: one row.
    await sources.mailbox_access(ORG, item.home, item.source_id, "help@example.com", ch=ch)
    # The threads a mail source holds, by mailbox, as its acknowledgement shows them: one
    # statement over the source's key range, grouped by the mailbox each thread names.
    await sources.count_mailbox_threads(ORG, NS, item.source_id, ch=ch)
    # The copies mail uploads wrote for one mailbox whose list a turn's end renews, those
    # off its entries first, then the oldest, a page of them.
    entries = '{"anyone":false,"emails":["help@example.com"],"unread":false}'
    await sources.uploaded_threads(
        ORG, item.home, item.source_id, "b" * 64, entries, 1_770_109_200_000, 500, ch=ch
    )
    # The copies at a batch's addresses, as a put_batch reads them, the addresses sent as
    # an external table.
    await sources.documents_at(
        ORG,
        NS,
        [f"source-doc:{item.source_id}:" + digit * 64 for digit in "ab"],
        ch=ch,
    )
    # The copy age scan: every org's active assigned sources, from the start and from a
    # cursor.
    await sources.assigned_sources_page(("", "", ""), ch=ch)
    await sources.assigned_sources_page(("AB" * 32, NS, "decks"), ch=ch)
    # A worker subject with no home of its own: the sources that name it in every
    # namespace of its org, then the sync state of each in one read.
    await sources.assigned_across(ORG, "sa:docs-sync", ch=ch)
    await sources.read_states_of(
        ORG,
        {(NS, "decks"): item.source_id, ("team-ops", "runbooks"): item.source_id},
        ch=ch,
    )
    # The advice of a changed copy bound: every org's active assigned sources whose
    # stored gap between verified turns is above the bound.
    await sources.sources_with_gap_above(3600, limit=20, ch=ch)
    # The stamp read of the withhold bound: the active assigned sources of a request's
    # namespaces.
    await sources.assigned_in(ORG, [NS, "team-ops"], limit=10_001, ch=ch)
    # The read gate's native sources holding an acknowledgement deadline, and the grace
    # stamp pass over every org's collection-wide sources, without a deadline and with
    # one, from the start and from a cursor.
    await sources.ack_due_in(ORG, [NS, "team-ops"], limit=10_001, ch=ch)
    await sources.collection_wide_page(stamped=False, after=("", "", ""), limit=500, ch=ch)
    await sources.collection_wide_page(stamped=True, after=(ORG, NS, "decks"), limit=500, ch=ch)
    # Who declared the upstream rights of a namespace's sources, a row per source within
    # its declaration's span.
    jan, feb = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)
    await sources.declarers(
        ORG,
        NS,
        [
            sources.Declaration("decks", "per_item", jan, jan + timedelta(minutes=10)),
            sources.Declaration("wiki", "none", feb, feb + timedelta(minutes=10)),
        ],
        events=["knowledge.source.update", "knowledge.source.worker_assign"],
        ch=ch,
    )
    # Whether a namespace was made as an agent's home, by its directory tag.
    await sources.trust_made(
        ORG, NS, prefix="machine:", claim_tag="machine:agent-signup:claimed", ch=ch
    )


async def _source_exclusions(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.knowledge.store import source_exclusions as lists
    from server.knowledge.store import sources

    # The lists of a namespace's sources in one read by key, and one list's write.
    await lists.read(ORG, NS, ["decks", "runbooks"], ch=ch)
    await lists.write(
        ORG, NS, "decks", source_id="00000000-0000-0000-0000-000000000001", detail="", ch=ch
    )
    # The copies an exclusion names, each a point of the documents' sort key inside
    # (org, namespace): an assigned source's by its key range, any other's by its tag.
    uri = "source-doc:00000000-0000-0000-0000-000000000001:" + "a" * 64
    await sources.copies_named(ORG, NS, [uri], prefix=uri[:-64], scope=None, ch=ch)
    await sources.copies_named(
        ORG, NS, ["https://docs.example.com/d/1"], tag="source:decks", scope=None, ch=ch
    )


async def _source_requests(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.knowledge.store import source_requests as markers

    # The scan of every org's pending markers, from the start and from a cursor.
    await markers.page(("", "", ""), ch=ch)
    await markers.page((ORG, NS, "decks"), ch=ch)
    await markers.read(ORG, NS, "decks", ch=ch)
    await markers.write(ORG, NS, "decks", pending=True, ch=ch)
    await markers.write(ORG, NS, "decks", pending=False, ch=ch)


async def _transcribe_queue_age(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.knowledge.store import ingestions
    from server.knowledge.store.ingestions import Lane

    # The queue-age gauge's read: the transcribe lane's oldest job of each format and org,
    # quota, spend and source_busy waits in force left out.
    await ingestions.oldest_open(Lane.TRANSCRIBE, ch=ch)


def _refusal_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """The scope holds an anchor, which one run of the long passage hits: the check then
    reads the anchors and the passage behind it."""
    if "toInt64(units)" in sql:
        return [{"units": 0}]
    if "anchors" in params:
        return [{"units": 12, "anchor": params["anchors"][0]}]
    return []


async def _refusal_publication(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.memory.app import extraction_queue as queue
    from server.memory.domain.refusals import inspect
    from server.memory.store import refusals

    key = (ORG, NS, "alice")
    await refusals._matches_clickhouse(ch, key, [inspect("a removed passage")])
    await refusals._matches_clickhouse(ch, key, [inspect("a removed passage")], erasure_only=True)
    # A landing of captures also reads the erasures requested since their acceptance.
    with refusals.landing_captures(datetime(2026, 1, 1, 12, 0, 0, 250000)):
        await refusals._matches_clickhouse(ch, key, [inspect("a removed passage")])
    long = " ".join(f"word{i}" for i in range(12))
    await refusals._matches_clickhouse(ch, key, [inspect(long)])
    await refusals._matches_clickhouse(ch, key, [inspect(long)], erasure_only=True)
    # the whole texts of a page of deleted rows, looked up in one statement
    await refusals.refused_whole_texts(ch, ORG, NS, [("alice", "a removed passage")])
    await refusals._delete_old_vector(
        ch,
        {
            "org": ORG,
            "namespace": NS,
            "agent": "a",
            "user_id": "alice",
            "session_id": "s",
            "memory_key": "k",
            "scope": "private",
            "embedding_model": "m",
            "version": 7,
        },
    )
    await refusals._delete_old_shared(
        ch, {"org": ORG, "namespace": NS, "memory_key": "k", "version": 7}
    )
    row = queue._mirror(
        {
            "org": ORG,
            "namespace": NS,
            "agent": "a",
            "user_id": "alice",
            "session_id": "s",
            "queue_id": "q",
            "payload": '{"messages":[]}',
            "version": 6,
        },
        status="done",
    )
    await queue._source_present(ch, row)
    await queue._drop_refused(ch, row)


async def _moved_away(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """The boot's read of a move away from these stores."""
    from server.core import moved_away

    await moved_away.moved_refusal(ch)


async def _deployment_status(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """What `deployment.status` reads, and what an org create or a sign-up reads of the
    absorbs begun here: the ClickHouse version, the moves listing and the absorbs not landed."""
    from server.core import absorbs_here
    from server.identity.store import deployment_moves

    await deployment_moves.clickhouse_version(ch=ch)
    await deployment_moves.recent(10, ch=ch)
    await absorbs_here.begun(ch)
    await absorbs_here.unlanded(ch, [ORG])


async def _transfer_ledger(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """The transfer ledger's reads, an absorb's columns among them: one transfer, a page, the
    latest, the open ones with a refused org (which adds the kinds a refused org never holds
    back, uploads and absorbs), the absorbs that apply, what a cut-off run left behind, and an
    erasure's end of a transfer."""
    from server.erasure.store import steps_ledgers
    from server.identity.store import instance_transfers

    await instance_transfers.get("t", ch=ch)
    await instance_transfers.page("t", 10, ch=ch)
    await instance_transfers.recent(10, ch=ch)
    await instance_transfers.open_transfers(
        10, datetime(2026, 1, 1, tzinfo=UTC), refused=[ORG], ch=ch
    )
    await instance_transfers.open_absorbs(ch=ch)
    await instance_transfers.leftovers(10, ch=ch)
    await steps_ledgers._end_ledger_transfers(["t"], ch)


async def _label_item_upkeep(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """The label item upkeep's reads: the orgs, a page of item-carrying label sets after a
    key, the stored states of a page, a page of the stored gone sets after a key, a shadow's
    gone sets, and the heads that carry them."""
    from server.memory.store import label_item_upkeep as store

    shadow = f"{NS}~derived"
    await store.orgs(refused=[ORG])
    await store.carried_sets(ORG, (shadow, 7), store.PAGE)
    await store.states(ORG, [(shadow, 7), (shadow, 9)])
    await store.stored_gone(ORG, (shadow, 7), store.STORED_MAX)
    await store.gone_in(ORG, shadow)
    await store.rows_carrying(ORG, shadow, [7, 9])


def _share_rows(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
    """An aggregate with no GROUP BY answers one row."""
    return [{"row_count": 0, "deleted_rows": 0}]


async def _derived_share(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """The deleted-row share's read of each derived table: its rows and tombstone rows."""
    from server.knowledge.store import derived_share

    for table in derived_share.DERIVED_TABLES:
        await derived_share.table_share(table, ch=ch)


def cases() -> list[Case]:
    return [
        Case(
            "workers.derived_share",
            "server.knowledge.store.derived_share",
            _derived_share,
            {},
            rows=_share_rows,
        ),
        Case(
            "memory.summary_pages",
            "server.memory.store.summary_pages",
            _summary_pages,
            {"order": ("oldest", "newest", "session")},
            rows=_summary_page_rows,
        ),
        Case(
            "memory.refusal_publication",
            "server.memory.store.refusals",
            _refusal_publication,
            {},
            rows=_refusal_rows,
        ),
        Case(
            "workers.source_retirements",
            "server.knowledge.store.source_retirements",
            _source_retirements,
            {},
        ),
        Case(
            "workers.source_requests",
            "server.knowledge.store.source_requests",
            _source_requests,
            {},
        ),
        Case(
            "workers.source_exclusions",
            "server.knowledge.store.source_exclusions",
            _source_exclusions,
            {},
        ),
        Case(
            "workers.transcribe_queue_age",
            "server.knowledge.store.ingestions",
            _transcribe_queue_age,
            {},
        ),
        Case(
            "workers.kind_records",
            "server.memory.store.records",
            _kind_records,
            {"storage_authority": ("clickhouse", "postgres")},
            rows=_KIND_RECORD_ROWS,
        ),
        Case(
            "workers.records_copy",
            "server.memory.store.records",
            _records_copy,
            {},
            rows=_RECORDS_COPY_ROWS,
        ),
        Case(
            "workers.assessed_fields",
            "server.memory.store.records",
            _assessed_fields,
            {"scope": ("own_user", "own_session")},
            rows=_ASSESSED_ROWS,
        ),
        Case(
            "records.active_records_of_key",
            "server.memory.store.records",
            _active_records_of_key,
            {},
        ),
        Case(
            "records.scoped_record_rows",
            "server.memory.store.records",
            _scoped_record_rows,
            {},
        ),
        Case(
            "knowledge.resting_pages",
            "server.knowledge.store.document_links",
            _resting_pages,
            {},
        ),
        Case(
            "knowledge.derived_into_reads",
            "server.knowledge.store.document_links",
            _derived_into_reads,
            {},
        ),
        Case(
            "knowledge.decision_link_reads",
            "server.knowledge.store.document_links",
            _decision_link_reads,
            {},
        ),
        Case("workers.audit_publish", "server.memory.store.pg_publish", _audit_publish, {}),
        Case("workers.held_documents", "server.memory.store.pg_publish", _held_documents, {}),
        Case("memory.offload_rows", "server.memory.store.offload_rows", _offload_rows, {}),
        Case(
            "workers.graph_relink",
            "server.memory.store.graph_relink",
            _graph_relink,
            {},
            rows=_relink_rows,
        ),
        Case("workers.retired_purge", "server.knowledge.store.retired_purge", _retired_purge, {}),
        Case(
            "workers.catalogue_removals",
            "server.memory.store.entity_records",
            _catalogue_removals,
            {},
        ),
        Case(
            "workers.parse_currency",
            "server.knowledge.store.document_parses",
            _parse_currency,
            {},
        ),
        Case(
            "workers.document_purge",
            "server.knowledge.store.document_purge",
            _document_purge,
            {"whole": (True, False)},
            rows=_PURGE_ROWS,
        ),
        Case(
            "workers.document_removals",
            "server.knowledge.store.document_removals",
            _document_removals,
            {},
            rows=rows_by_substring({"AS cut": [{"cut": datetime(2031, 1, 1, tzinfo=UTC)}]}),
        ),
        Case(
            "workers.decision_purge",
            "server.memory.store.decision_purge",
            _decision_purge,
            {},
            rows=_DECISION_PURGE_ROWS,
        ),
        Case(
            "workers.vector_retirement",
            "server.memory.store.embeddings",
            _vector_retirement,
            {"bare": (False, True)},
        ),
        Case(
            "workers.vector_method_watch",
            "server.knowledge.store.vector_method_watch",
            _vector_method_watch,
            {},
        ),
        Case("boot.authority_record", "server.core.pg_profile", _authority_record, {}),
        Case("boot.registry_columns", "server.core.pg_code_repos", _registry_columns, {}),
        Case("cli.export_shadow_probe", "server.cli.instance_export", _export_shadow_probe, {}),
        Case("cli.export_erasures", "server.cli.instance_export", _export_erasures, {}),
        Case("cli.absorb_source", "server.cli.instance_absorb", _absorb_source, {}),
        Case("cli.import_history", "server.cli.instance_import", _import_history, {}),
        Case("cli.activity", "server.cli.instance_activity", _activity, {}),
        Case(
            "cli.export_history",
            "server.cli.instance_export",
            _export_history,
            {"history": [False, True]},
        ),
        Case(
            "cli.reextract_sessions",
            "server.memory.app.reextract",
            _reextract_sessions,
            {},
            rows=_REEXTRACT_ROWS,
        ),
        Case(
            "workers.conflict_resolver",
            "server.memory.store.conflict_resolver",
            _conflict_resolver,
            {"held": (False, True)},
        ),
        Case("workers.first_pass", "server.workers.first_pass", _first_pass, {}),
        Case("authority.scope_totals", "server.cli.authority_mover", _scope_totals, {}),
        Case(
            "memory.usage_credit",
            "server.memory.store.usage_credit",
            _usage_credit,
            {"form": ("run", "window"), "own": (False, True)},
        ),
        Case(
            "workers.resolver_cluster",
            "server.memory.store.conflict_resolver",
            _resolver_cluster,
            {},
            rows=_CLUSTER_ROWS,
        ),
        Case("workers.period_sources", "server.memory.app.period_digest", _period_sources, {}),
        Case("boot.moved_away", "server.core.moved_away", _moved_away, {}),
        Case("deployment_status", "server.core.absorbs_here", _deployment_status, {}),
        Case("transfer_ledger", "server.identity.store.instance_transfers", _transfer_ledger, {}),
        Case(
            "workers.label_item_upkeep",
            "server.memory.store.label_item_upkeep",
            _label_item_upkeep,
            {},
        ),
        Case("workers.period_keys", "server.memory.app.period_digest", _period_keys, {}),
        Case(
            "workers.observe_extract",
            "server.memory.workers.observe_extract",
            _observe_extract,
            {},
        ),
        Case(
            "workers.capture_inbox",
            "server.memory.store.capture_inbox",
            _capture_inbox,
            {},
        ),
        Case(
            "workers.profile_fold",
            "server.memory.workers.profile_consolidation",
            _profile_fold,
            {"held": (False, True)},
        ),
        Case(
            "builders.pure",
            "server.memory.store.integrity",
            _pure_builders,
            {"scoped": (False, True)},
        ),
        Case(
            "workers.usage_reconcile",
            "server.memory.store.usage",
            _usage_reconcile,
            {"inside": (False, True), "bounded": (False, True)},
        ),
        Case(
            "memory_recall.builder",
            "server.knowledge.store.session_lexical",
            _recall,
            {
                "user_id": (False, True),
                "filters": (False, True),
                "order": ("recent", "relevance"),
                "cursor": (False, True),
            },
        ),
        Case(
            "workers.passes",
            "server.memory.workers.orphan_vector_reconcile",
            _worker_passes,
            {"scoped": (False, True)},
            rows=_FOLD_CUT_ROWS,
        ),
        Case(
            "ops.capacity_class_reading",
            "server.insights.store.ops",
            _capacity_reading,
            {"registry": ("current", "empty", "active")},
        ),
        Case(
            "admin_repo.readers",
            "server.insights.store.admin",
            _admin_readers,
            {
                "scoped": (False, True),
                "operator": (False, True),
                "orgs": ("one", "two_parameters"),
                "hidden": ("none", "two_parameters"),
                "group_by": ("namespace", "agent", "org"),
            },
            rows=_ADMIN_ROWS,
        ),
        Case(
            "namespace_classification.restricted_sets",
            "server.identity.app.namespace_classification",
            _restricted_sets,
            {"orgs": ("one", "two_parameters")},
        ),
    ]
