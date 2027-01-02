"""The erasure saga (server/erasure/store/): every step's
count + mutation under the user and namespace scopes, as a single namespace and a
namespace list, and under the session scope, lightweight vs part-rewrite; the vector copy
step's re-centre reads, its centroid generation reads and deletes, a user's delete of the
trained document centroids, and its delete of the rows a namespace and model at a time;
the census (the Substrate registry), the exports, the request ledger reads, the entry
list's reads; under a legal hold, the reads of what it keeps, the document steps and
counts under each filter mode, and the hold-wait rows; a person's entity rows, the plan's
reads and the step's deletes and counts; a label erasure's reads of the turns a capture
stored apart; an org deletion's read of a dedicated shard's database drop."""

from __future__ import annotations

import contextlib
import functools
import importlib
import inspect
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from tests.analyzer.cases._common import ORG, label_for, rows_by_substring
from tests.analyzer.corpus import Case, RecordingCH, is_drive_defect

STEP_MODULES = (
    "server.erasure.store.steps_memory",
    "server.erasure.store.steps_graph",
    "server.erasure.store.steps_ledgers",
    "server.erasure.store.steps_index_vectors",
    "server.erasure.store.steps_discussion_turns",
    "server.erasure.store.steps_labels",
)
# A partition drop is one statement, inside a saga or not.
ONE_FORM_MODULES = ("server.erasure.store.steps_index_vectors",)
# The modules with a session saga's steps (`saga_steps.SESSION_STEPS`).
SESSION_STEP_MODULES = ("server.erasure.store.steps_memory", "server.erasure.store.steps_ledgers")
_SESSION_SCOPE = '{"namespace": "n", "session_id": "s"}'

CENSUS_MODULE = "server.erasure.store.census"
EXPORTS_MODULE = "server.erasure.store.exports"

_ID = "00000000-0000-0000-0000-0000000000a1"

# The mutation runner: the count says "one row" so the ALTER renders; the
# poll finds its mutation done; a saga's pending-mutation lookup finds none.
_ROWS = rows_by_substring(
    {
        # No pre-copy exists: the marker read answers its one aggregate row, empty, so
        # the drive carries on to the reads after the census.
        "FROM loom.authority_copy": [{"m": []}],
        # The receipt stream has a start and one hour of receipts in scope, and the check
        # after the marker insert finds none unmarked, so a receipt step's delete renders.
        # Before "count()", which the hours and the check also hold.
        "AS applied_at FROM loom._migrations": [{"applied_at": datetime(2026, 1, 1)}],
        "SELECT toStartOfHour(ts) AS h": [{"h": datetime(2026, 1, 1), "n": 1}],
        "count() AS unmarked": [{"unmarked": 0}],
        # One memory another writer holds that the user wrote a version of and settled a
        # conflict over before the census, so the writer's and the resolver's counts and
        # rewrites render, bounded and not.
        "AS mid, min(version) AS first": [
            {
                "ns": "n",
                "mid": _ID,
                "first": 1,
                "by_first": 0,
                "by_head": 0,
                "wrote": 1,
                "wrote_at": datetime(2025, 6, 1),
                "resolved": 1,
                "resolved_at": datetime(2025, 6, 1),
            }
        ],
        # The index table's step finds one partition, so its drop renders. Before
        # "count()", which its read also holds.
        "SELECT _partition_id AS partition_id": [{"partition_id": "0a1b", "n": 1}],
        # A centroid generation has a width, so the read of its rows renders.
        "AS dim FROM loom.vector_centroids": [{"dim": 4}],
        "is_done = 0": [],
        # One released hold in the scope, so the scrub's delete of its older versions renders.
        "AND state = 'released' AND toStartOfSecond(placed_at)": [
            {
                "namespace": "n",
                "hold_no": 1,
                "placed_at": datetime(2026, 1, 1),
                "released_at": datetime(2026, 1, 1),
                "erased_at": None,
                "version": 1,
            }
        ],
        "system.mutations": [
            {"mutation_id": "m1", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}
        ],
        # The postings step's count after its delete of term rows finds none left, so its
        # delete of chunk rows renders. Before "count()", which it also holds.
        "count() AS term_rows": [{"term_rows": 0}],
        # The entity name prune finds one name of the user's that no one else holds, so its
        # re-point, deletes and check render.
        "{cands:Array(Tuple(String, String))}": [],
        "AS ns, toString(held) AS name FROM (": [{"ns": "n", "name": "x"}],
        # The conversation export's size pass finds one turn, so its text read renders.
        # Before "count()", which its count of the rows it read also holds.
        "AS rows_read": [
            {
                "namespace": "n",
                "thread_id": "t",
                "ts": datetime(2026, 1, 1),
                "msg_id": "m",
                "row_bytes": 1,
                "rows_read": 1,
            }
        ],
        "count()": [{"n": 1}],
        # A user-scope step's scope reads find one row each, so its bound mutation renders.
        " AS keys": [{"keys": ["k"]}],
        # One chunk row of the user, so the postings step's deletes by chunk render.
        "SELECT namespace, version_id, chunk_idx FROM loom.chunk_terms": [
            {"namespace": "n", "version_id": 1, "chunk_idx": 0}
        ],
        "SELECT DISTINCT namespace, memory_key FROM (": [{"namespace": "n", "memory_key": "k"}],
        # One suggestion of the user or session, so the delete of its versions renders.
        "SELECT DISTINCT namespace, fingerprint FROM loom.memory_suggestions": [
            {"namespace": "n", "fingerprint": b"a" * 64}
        ],
        # One turn map of the user, so its whole-key delete renders.
        "SELECT DISTINCT namespace, source_uri, revision FROM loom.discussion_turns": [
            {"namespace": "n", "source_uri": "doc://a", "revision": 1}
        ],
        # graph keys and document uris are read as hashes of their key columns
        ") AS h FROM ": [{"h": 1}],
        "AS id FROM (SELECT record_id": [{"id": _ID}],
        # one summary of the user's memories, so the steps that retire summaries render
        "toString(memory_id) AS id FROM (SELECT ": [
            {
                "ns": "n",
                "agent": "a",
                "user_id": "bob",
                "session_id": "-",
                "memory_key": "k",
                "id": _ID,
            }
        ],
        "AS id FROM loom.memory ": [{"id": _ID}],
        "SELECT DISTINCT namespace, memory_key FROM loom.shared": [
            {"namespace": "n", "memory_key": "k"}
        ],
        "AS sha FROM loom.document_blobs": [{"namespace": "n", "sha": "a" * 64}],
        "SELECT DISTINCT namespace, correction_id FROM loom.corrections": [
            {"namespace": "n", "correction_id": "cor-" + "a" * 20 + "-01"}
        ],
        "SELECT DISTINCT candidate_id FROM loom.learnings_queue": [{"candidate_id": _ID}],
        "SELECT * FROM loom.learnings_queue FINAL": [
            {"candidate_id": _ID, "status": "pending", "proposed_value": "r", "version": 1}
        ],
        # One embedding key the user saved from unowned, so its delete renders.
        "SELECT DISTINCT namespace, thread_id, msg_id FROM loom.conversation_embeddings": [
            {"namespace": "n", "thread_id": "t", "msg_id": "m"}
        ],
    }
)


# The keyword arguments a step takes beside its scope, as the saga passes them: the legal
# holds scrub is bounded by the second the erasure was recorded.
_STEP_KEYWORDS: dict[str, Any] = {"placed_before": datetime(2026, 1, 1)}
# Steps that run no ClickHouse statement and take no client: the compiler-tier parts are in
# the document bucket. Any other step without `ch` fails its case.
_BUCKET_ONLY_STEPS = {"delete_scip_parts_by_namespace"}


def _steps(module: str, suffix: str) -> list[Any]:
    mod = importlib.import_module(module)
    return [
        f
        for name, f in inspect.getmembers(mod, inspect.isfunction)
        if f.__module__ == mod.__name__
        and name.endswith(suffix)
        and name.split("_")[0]
        in ("tombstone", "delete", "supersede", "scrub", "retire", "drop", "prune")
        and name not in _BUCKET_ONLY_STEPS
    ]


async def _run_steps(
    ch: RecordingCH, c: dict[str, Any], module: str, suffix: str, *scope: Any
) -> None:
    from server.erasure.store import mutations as erasure_mutations

    saga = "erasure-corpus" if c["saga"] else ""
    defect: BaseException | None = None
    with erasure_mutations.saga_scope(saga):
        for fn in _steps(module, suffix):
            params = inspect.signature(fn).parameters
            # A user step keyed by the user id and the user's spellings (the code traces)
            # takes both, and one scoped to the namespaces it claimed (the label scrub)
            # takes them after its scope. A step whose scope is the namespaces (the label
            # settings) takes the scope there.
            spelled = (["alice"],) if {"user_id", "spellings"} <= params.keys() else ()
            # The ledger scrub also takes the spellings that name the user and nobody else.
            named = (["alice"],) if "naming" in params else ()
            claimed = (["n", "n2"],) if "namespaces" in list(params)[1 + len(scope) :] else ()
            keywords = {k: v for k, v in _STEP_KEYWORDS.items() if k in params}
            try:
                await fn(ORG, *scope, *spelled, *named, *claimed, ch=ch, **keywords)
            except Exception as exc:  # noqa: BLE001 — one step's stub mismatch must not hide the rest
                # A drive defect (a moved symbol or signature) fails the case once the
                # other steps have rendered.
                if is_drive_defect(exc):
                    defect = defect or exc
    if defect is not None:
        raise defect


async def _by_namespace(module: str, ch: RecordingCH, c: dict[str, Any]) -> None:
    value = ["n", "n2"] if c["namespaces"] == "list" else "n"
    await _run_steps(ch, c, module, "_by_namespace", value)


async def _by_user(module: str, ch: RecordingCH, c: dict[str, Any]) -> None:
    await _run_steps(ch, c, module, "_by_user", "alice")
    # The index table's user scope is a read: the saga drops the namespaces it names.
    names = getattr(importlib.import_module(module), "namespaces_of_user", None)
    if names is not None:
        await names(ORG, "alice", ch=ch)


async def _by_session(module: str, ch: RecordingCH, c: dict[str, Any]) -> None:
    await _run_steps(ch, c, module, "_by_session", "n", "s")


async def _conversations_by_user(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The conversations user step under the Postgres authority, which first deletes the
    embedding keys the user saved from unowned."""
    from server.erasure.store import steps_ledgers

    await steps_ledgers.delete_conversations_by_user(ORG, "alice", ch=ch)


def _ivf_filter(mode: str) -> Any:
    """The legal-hold filter a copy step runs under: none, or one that skips a held
    document, leaves out a held namespace or keeps to a page's documents."""
    from server.erasure.domain.held_scope import DocFilter

    return {
        "none": None,
        "exclude": DocFilter(mode="exclude", doc_keys=((1,),), namespaces=("n",)),
        "outside": DocFilter(mode="outside", namespaces=("n",)),
        "include": DocFilter(mode="include", doc_keys=((2,),), docs=(("n", "doc://b"),)),
    }[mode]


async def _chunk_ivf_recentre(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The vector copy step of a user's or a namespace's erasure, and its re-verify
    (`before`, the rows written before the census): the (namespace, model) pairs that
    hold an erased row; for a user's erasure but not its re-verify, the delete of the
    document centroids an earlier copy back-fill trained, then the read of the namespaces
    where the user wrote a document; the read of a generation's centroids; a namespace's
    clusters that hold an erased row and the mean of each cluster's rows left; the reads
    of the latest generation and its span, and the delete of every other generation; for
    a user's erasure but not its re-verify, in a namespace whose clusters a purge
    recorded and that it re-centres for no other reason (it holds no erased row and is
    not one of `_clustered_of`'s namespaces), the mean of each recorded cluster's live
    rows and the delete of the generation that re-centre replaced; then the delete of the
    rows a namespace and model at a time. A namespace's step with no legal-hold filter
    deletes its rows whole (`delete_chunk_ivf_by_namespace`)."""
    from server.core.vectors.index import vector_centroids
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_memory as memory
    from server.knowledge.app.vector_ivf_maintenance import NONE_ERASED
    from server.knowledge.store import vector_copy

    user = c["scope"] == "user_id"
    before = datetime(2026, 1, 1) if c["before"] else None
    if not user and c["filter"] == "none" and before is None:
        return
    scope = (
        memory.chunk_ivf_of_user("alice", before=before)
        if user
        else memory.chunk_ivf_of_namespaces(["n", "n2"], before=before)
    )
    with (
        erasure_mutations.saga_scope("erasure-corpus"),
        erasure_mutations.doc_filter_scope(_ivf_filter(c["filter"])),
    ):
        erased = memory.erasable(scope)
        where, params = erased.where, dict(erased.params)
        await vector_copy.erased_namespaces(ORG, where=where, params=params, ch=ch)
        if user and before is None:
            # A user's erasure first deletes the document centroids an earlier copy
            # back-fill trained, under no legal hold's filter
            # (`saga_steps._forget_centroids`), then reads the namespaces where the user
            # wrote a document (`saga_steps._clustered_of`); a re-verify does neither.
            with erasure_mutations.doc_filter_scope(None):
                await memory.delete_document_centroids(ORG, ["n", "n2"], ch=ch)
            await memory.with_documents_of(ORG, "alice", ["n", "n2"], ch=ch)
        # The generation statements take no erasure condition: one form each. The stub
        # answers a width, so the generation's rows (a `raw_bytes` read) are read.
        await vector_centroids.read_generation(
            ORG, "n", "documents", "", model="m", generation=1, ch=ch
        )
        await vector_copy.touched_clusters(ORG, "n", model="m", where=where, params=params, ch=ch)
        await vector_copy.survivor_means(
            ORG, "n", model="m", cids=[1, 2], where=where, params=params, rows={1: 1}, ch=ch
        )
        await vector_centroids.latest_generation(ORG, "n", "documents", "", ch=ch)
        await vector_centroids.generation_span(ORG, "n", "documents", "", ch=ch)
        await vector_centroids.delete_other_generations(
            ORG, "n", "documents", "", generation=2, ch=ch
        )
        if user and before is None:
            # The re-centre of the recorded clusters the docstring describes
            # (`vector_ivf_maintenance._recentre_recorded`), which deletes only the
            # generation it replaced. A namespace's erasure passes every namespace whose
            # record it reads as `whole` (`whole=names`, `namespaces=names`), so none takes
            # `_recentre_recorded`; a re-verify reads none.
            await vector_copy.survivor_means(
                ORG,
                "n",
                model="m",
                cids=[1, 2],
                where=NONE_ERASED.where,
                params=dict(NONE_ERASED.params),
                rows={1: 1},
                ch=ch,
            )
            await vector_centroids.delete_generation(ORG, "n", "documents", "", generation=1, ch=ch)
        await memory.delete_chunk_ivf(ORG, "n", "m", scope, ch=ch)


async def _memory_copies(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The memory copies' erasure step (`memory_copies.delete`): the namespaces where a
    user's memories hold rows of `loom.memory_ivf` or `loom.memory_chunk_ivf`, and the
    delete of both copies' rows and the memory centroids of one namespace and of a list,
    inside a saga or not."""
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_index_vectors, steps_memory

    with erasure_mutations.saga_scope("erasure-corpus" if c["saga"] else ""):
        await steps_index_vectors.memory_copy_namespaces_of_user(ORG, "alice", ch=ch)
        await steps_memory.delete_memory_copies(ORG, "n", ch=ch)
        await steps_memory.delete_memory_copies(ORG, ["n", "n2"], ch=ch)


async def _lineage_steps(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The lineage edge steps: a scrub round's key read, stamp and delete (the stub
    answers a key every round, so the scrub stops at its round bound), the namespace
    delete and the delete of the scope's proposals; with `repair`, re-verify's count and
    the forms bounded to a census."""
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_lineage

    value: Any = ["n", "n2"] if c["scope"] == "namespace_list" else "n"
    before = datetime(2026, 1, 2, 3, 4, 5) if c["repair"] else None
    with erasure_mutations.saga_scope("erasure-corpus"):
        if before is not None:
            census_scope = "user" if c["scope"] == "user_id" else "namespace"
            scope = "alice" if c["scope"] == "user_id" else value
            await steps_lineage.count_before(ORG, census_scope, scope, verified_at=before, ch=ch)
        with contextlib.suppress(RuntimeError):
            if c["scope"] == "user_id":
                await steps_lineage.scrub_user_edges(ORG, "alice", before=before, ch=ch)
            else:
                await steps_lineage.scrub_cross_edges(ORG, value, before=before, ch=ch)
        if c["scope"] == "user_id":
            await steps_lineage.delete_proposals_by_user(ORG, "alice", ch=ch)
        else:
            await steps_lineage.delete_edges_by_namespace(ORG, value, before=before, ch=ch)
            await steps_lineage.delete_proposals_by_namespace(ORG, value, ch=ch)


_LINEAGE_KEY = {
    "namespace": "n",
    "agent": "loom-decisions",
    "user_id": "-",
    "session_id": "-",
    "memory_key": "k",
    "doc_namespace": "n2",
    "source_uri": "a.md",
    "top": 1,
}


def _lineage_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    return [_LINEAGE_KEY] if "AS top FROM loom.decision_sources" in sql else _ROWS(sql, params)


async def _session_census_and_reads(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The session census, and the ledger read a session delete reuses and caps by."""
    from server.erasure.store import census as erasure_census
    from server.erasure.store import ledger as erasure_ledger

    await erasure_census.residue_census(ORG, "session", _SESSION_SCOPE, ch=ch)
    await erasure_ledger.open_session_sagas(ORG, "n", "s", requester="human:alice", ch=ch)


async def _census_and_reads(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.core import replicas
    from server.erasure.store import census as erasure_census
    from server.erasure.store import health as erasure_health
    from server.erasure.store import ledger as erasure_ledger
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import reclaim, stamped, steps_graph, steps_ledgers

    scope_value: Any = (
        ["n", "n2"]
        if c["scope"] == "namespace_list"
        else ("n" if c["scope"] == "namespace" else "alice")
    )
    scope_type = "user_id" if c["scope"] == "user_id" else "namespace"
    spellings = ["alice"] if scope_type == "user_id" else None
    await erasure_census.residue_census(
        ORG, scope_type, scope_value, ch=ch, contact_keys=[], spellings=spellings
    )
    cut = datetime(2026, 1, 1)
    # what an older build's saga stamped, which `loom erasure-re-verify --purge` deletes
    await stamped.count_stamped(ORG, scope_type, scope_value, before=cut, ch=ch)
    await stamped.delete_stamped(ORG, scope_type, scope_value, before=cut, ch=ch)
    from server.erasure.store import steps_pg

    names = scope_value if isinstance(scope_value, list) else [scope_value]
    by_user = scope_type == "user_id"
    async for _ in steps_pg.documents_in_clickhouse(
        ORG, None if by_user else names, "alice" if by_user else None, ch=ch
    ):
        pass
    if not by_user:
        # As a replay after a Postgres restore reads it, under the filter by address:
        # the statement of a namespace leaves out the addresses the filter keeps.
        from server.erasure.domain.held_scope import DocFilter

        kept = DocFilter(
            mode="exclude", docs=tuple((ns, "doc://held") for ns in names), by_address=True
        )
        with erasure_mutations.doc_filter_scope(kept):
            async for _ in steps_pg.documents_in_clickhouse(ORG, names, None, ch=ch):
                pass
    await steps_graph.count_orphan_row_links(ORG, scope_type, scope_value, verified_at=cut, ch=ch)
    await steps_graph.delete_orphan_row_links(ORG, scope_type, scope_value, verified_at=cut, ch=ch)
    # The receipt and credit steps as a re-verify of a completed erasure bounds them, and
    # their counts.
    if by_user:
        await steps_ledgers.delete_read_receipts_by_user(ORG, ["alice"], up_to_recorded=True, ch=ch)
        await steps_ledgers.delete_citation_credits_by_user(
            ORG, ["alice"], up_to_recorded=True, ch=ch
        )
    else:
        await steps_ledgers.delete_read_receipts_by_namespace(ORG, scope_value, before=cut, ch=ch)
        await steps_ledgers.delete_citation_credits_by_namespace(
            ORG, scope_value, before=cut, ch=ch
        )
    for count_late in (
        steps_ledgers.count_late_read_receipts,
        steps_ledgers.count_late_citation_credits,
    ):
        await count_late(ORG, scope_type, scope_value, spellings=["alice"], verified_at=cut, ch=ch)
    if by_user:
        from server.erasure.store import steps_memory

        # The namespaces whose retraction claims the user's label scrub takes.
        await steps_ledgers.usage_label_namespaces(ORG, ["alice"], ch=ch)
        # The checks, locks and writes an older build's erasure left, and their bounded
        # rewrite.
        await steps_memory.count_principals(ORG, ["alice"], before=cut, ch=ch)
        with erasure_mutations.saga_scope("erasure-corpus"):
            await steps_memory.scrub_principals_by_user(ORG, ["alice"], before=cut, ch=ch)
    await erasure_ledger.list_failed_requests(org=ORG, ch=ch)
    await erasure_ledger.list_failed_requests(ch=ch)
    await erasure_ledger.list_completed_requests(since=datetime(2026, 1, 1), org=ORG, ch=ch)
    await erasure_ledger.list_completed_requests(since=datetime(2026, 1, 1), ch=ch)
    await erasure_ledger.list_stuck_in_progress(
        stale_threshold_seconds=300, max_attempts=5, batch_size=10, ch=ch
    )
    await erasure_ledger.list_unabandoned_exhausted(
        stale_threshold_seconds=300, max_attempts=5, batch_size=10, ch=ch
    )
    # A page after the first: the handler case reads the first page, which has no bound.
    await erasure_ledger.list_requests(
        ORG, status=None, limit=20, scope_where="", scope_params={}, after=(cut, _ID), ch=ch
    )
    await erasure_health.orphan_graph_namespaces(org=ORG, ch=ch)
    await erasure_health.orphan_graph_namespaces(ch=ch)
    await erasure_health.integrity_counts(ch=ch)
    await erasure_ledger.fetch_request_status("erasure-1", ch=ch)
    await erasure_ledger.mirror_mark(ORG, _ID, ch=ch)
    await erasure_ledger.promote_mirror_mark(ORG, _ID, ch=ch)
    # The compaction pass: which servers it reads, its listing, a table's masked parts and
    # mutations, its mask, the newest finished one, on one server and on every server of a
    # cluster, and the receipts it reads by page and stamps.
    await replicas.cluster(ch)
    for cluster in ("", "default"):
        await reclaim.masked_tables(ch, cluster)
        await reclaim.is_masked(ch, "loom.memory", cluster)
        await reclaim.mutations_running(ch, "loom.memory", cluster)
        await reclaim.masks(ch, "loom.memory", cluster)
        await reclaim.last_mask_done(ch, "loom.memory", cluster)
    await reclaim.apply_deleted_mask(ch, "loom.memory")
    for after in (None, _ID):
        await erasure_ledger.unstamped_completed(
            before=cut, refused=["held"], after=after, limit=1000, ch=ch
        )
    await erasure_ledger.stamp_storage_clear([_ID], cut, before=cut, ch=ch)
    await erasure_ledger.leave_to_reconcile([(ORG, _ID)], ch=ch)
    await erasure_ledger.live_rows([(ORG, _ID)], ch=ch)
    await erasure_ledger.waiting(ORG, "user_id", "alice", until=cut, ch=ch)
    await erasure_ledger.end_waits([(ORG, _ID)], cut, ch=ch)
    await erasure_mutations.find_pending_mutation("loom.memory", "tag", ch=ch)


async def _writes_left(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.erasure.store import writes_left
    from server.erasure.store.exports import Shown

    # A caller with a principal counts under its org-wide label scope.
    await writes_left.memories_written_left(
        ORG,
        "alice",
        ["alice"],
        shown=Shown(hidden=("h",), collections=("c",)),
        label=label_for(None) if c["label"] else None,
        ch=ch,
    )


async def _exports(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.erasure.store import exports as erasure_exports

    scope_type = c["scope_type"]
    value = "alice" if scope_type == "user_id" else "n"
    await erasure_exports.export_memory(
        ORG, scope_type, value, include_tombstoned=c["include_tombstoned"], limit=100, ch=ch
    )
    await erasure_exports.export_conversations(
        ORG,
        scope_type,
        value,
        include_tombstoned=c["include_tombstoned"],
        limit=100,
        max_bytes=1000,
        as_of=datetime(2026, 1, 2),
        ch=ch,
    )
    await erasure_exports.export_conversation_threads(
        ORG, scope_type, value, include_tombstoned=c["include_tombstoned"], limit=100, ch=ch
    )
    await erasure_exports.export_agent_events(ORG, scope_type, value, limit=100, ch=ch)
    await erasure_exports.export_knowledge(ORG, "namespace", "n", limit=100, ch=ch)
    await erasure_exports.export_knowledge(ORG, "user_id", "u", limit=100, ch=ch)
    await erasure_exports.export_audit_namespaces(ORG, ["n"], limit=100, ch=ch)
    await erasure_exports.export_audit_by_subject_substring(ORG, "alice", limit=100, ch=ch)


# A sort-key value of each cursor parameter type the refusal capture binds.
_PAGE_KEY_VALUES = {
    "String": "x",
    "UInt32": 1,
    "UInt64": 1,
    "FixedString(64)": "a" * 64,
    "DateTime": datetime(2026, 1, 1),
    "UUID": _ID,
}


def _first_page(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """A full first page of each source, so its next page's cursor renders too, and one
    summary of the user's memories, so a user capture's summary pass renders."""
    from server.erasure.store import refusals

    if "page_key" not in sql:
        summary = {"ns": "n", "agent": "a", "user_id": "bob", "session_id": "-"}
        return [{**summary, "memory_key": "k", "id": _ID, "version": 1}]
    if "after0" in params:
        return []
    table = sql.split(" FROM ", 1)[1].split(" ", 1)[0]
    page_key = tuple(
        "private" if column == "scope" else _PAGE_KEY_VALUES[kind]
        for column, kind in refusals._SORT_KEYS[table]
    )
    identity = {"org": ORG, "namespace": "n", "agent": "a", "user_id": "alice", "session_id": "-"}
    row = {"memory_key": "k", "version": 1, "value_json": "{}", "value": '"x"'}
    return [{**identity, **row, "page_key": page_key} for _ in range(refusals._PAGE)]


async def _consent_capture(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.erasure.store import refusals

    for kind, value in (("namespace", "n"), ("user_id", "alice")):
        for table, projection in refusals._sources():
            await refusals._capture_source(ch, table, projection, ORG, kind, value)


_FREE_DOC = {"namespace": "n", "source_uri": "doc://b"}


def _held_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """Namespace `n` holds an active hold over `doc://a` and an unheld `doc://b`: each
    read of what the hold keeps answers a row, so the next read and the filters render."""
    head = " ".join(sql.split())
    if head.startswith("SELECT DISTINCT namespace FROM loom.legal_holds"):
        return [{"namespace": "n"}]
    if head.startswith("SELECT org, namespace, hold_no, state"):
        return []  # the held set reads empty: its reads run against the stub anyway
    if "AS k, arrayFirst" in head:
        return [{"namespace": "n", "source_uri": "doc://a", "k": 1, "stag": "source:wiki"}]
    if head.startswith("SELECT DISTINCT version_id FROM loom.chunk_terms"):
        return [{"version_id": 1}]
    if "toString(sha256) AS sha FROM loom.knowledge_uploads WHERE" in head:
        # no write of the user's not yet stored: the release filter carries its original,
        # so the residue of the user's upload records renders with it bound
        return []
    if head.startswith("SELECT DISTINCT namespace, sha FROM"):
        # the held originals, then (bound with `uid`) the erasable originals
        return [{"namespace": "n", "sha": ("b" if "uid" in params else "a") * 64}]
    if head.startswith("SELECT DISTINCT namespace, toString(sha256) AS sha FROM loom.blob_uploads"):
        # the user's upload record of the held document's original, so the read of the
        # held documents that name it renders
        return [{"namespace": "n", "sha": "a" * 64}]
    if "LIMIT {page:UInt32}" in head and "UNION DISTINCT" in head:
        return [_FREE_DOC]
    if head.startswith("SELECT cityHash64(p.1, p.2)"):
        return [{"k": 2}]
    if head.startswith("SELECT DISTINCT namespace, source_uri, version_id"):
        return [{**_FREE_DOC, "version_id": 2}]
    if head.startswith("SELECT namespace, source_uri, sha FROM"):
        return [{**_FREE_DOC, "sha": "b" * 64}]
    if head.startswith(
        ("SELECT DISTINCT namespace, source_uri, sha FROM", "SELECT source_uri FROM (")
    ):
        return []  # no other head names the bytes; no released document is held again
    if head.startswith("SELECT 1 FROM ("):
        return [{"1": 1}]
    return _ROWS(sql, params)


async def _document_steps(ch: RecordingCH, user: bool, scope: Any) -> None:
    """Every ClickHouse statement of the saga's DOCUMENT_STEPS for the scope, each step
    on its own so one stub mismatch hides no other."""
    from server.erasure.store import steps_discussion_turns as turns
    from server.erasure.store import steps_living_documents as living
    from server.erasure.store import steps_memory as memory
    from server.erasure.store.steps_pg import CatalogRow

    if user:
        steps: list[Any] = [
            functools.partial(memory.delete_chunks_by_user, ORG, "alice"),
            functools.partial(memory.delete_chunk_terms_by_user, ORG, "alice"),
            functools.partial(memory.erase_blobs_by_user, ORG, "alice"),
            functools.partial(memory.delete_ingestions_by_user, ORG, "alice"),
            functools.partial(memory.delete_documents_by_user, ORG, "alice"),
            functools.partial(living.documents_naming, ORG, ["alice"]),
            functools.partial(living.scrub_document_people, ORG, ["alice"]),
            functools.partial(living.resting_pages_by_user, ORG, ["alice"]),
            functools.partial(living.delete_by_user, ORG, ["alice"]),
            functools.partial(living.delete_drafts_by_user, ORG, ["alice"]),
            functools.partial(turns.delete_by_user, ORG, ["alice"]),
        ]
    else:
        steps = [
            functools.partial(memory.delete_chunks_by_namespace, ORG, scope),
            functools.partial(memory.delete_chunk_terms_by_namespace, ORG, scope),
            functools.partial(memory.delete_document_blobs_by_namespace, ORG, scope),
            functools.partial(memory.stamp_blobs_erased, ORG, scope),
            functools.partial(memory.delete_blob_uploads_by_namespace, ORG, scope),
            # A page of a held namespace's catalog, which Postgres holds: one row, so
            # the read of the hashes no bytes row holds renders.
            functools.partial(
                memory._without_bytes,
                ORG,
                "n",
                [CatalogRow("a" * 64, "", False, datetime(2026, 1, 1))],
                "",
            ),
            functools.partial(memory.delete_ingestions_by_namespace, ORG, scope),
            functools.partial(memory.delete_documents_by_namespace, ORG, scope),
            functools.partial(living.resting_pages_by_namespace, ORG, scope),
            functools.partial(living.delete_by_namespace, ORG, scope),
            functools.partial(living.delete_drafts_by_namespace, ORG, scope),
            functools.partial(turns.delete_by_namespace, ORG, scope),
        ]
    for step in steps:
        with contextlib.suppress(Exception):
            await step(ch=ch)


_ERASED_ADDRESS = "n/decision:0123456789abcdef"


def _decision_scrub_rows():
    """A resting page whose decision row names an erased address, so the scrub's
    rewrite renders; each rewrite's count finds the row, then none left, and its
    mutation is done. The mutation read, which counts the replicas that list the
    command, is answered before the counts."""
    from server.knowledge.domain import marks

    change = marks.PartChange(
        key=_ERASED_ADDRESS,
        kind="decision",
        channel="frontmatter",
        declared="",
        state="revised",
        change_kind="",
        commit="",
        author="",
        place=None,
        was=None,
    )
    row = {
        "namespace": "n3",
        "source_uri": "doc://r",
        "mark_id": _ID,
        "parts": marks.encode_parts([marks._new_part(change, datetime(2026, 1, 1))]),
    }
    counts: dict[str, int] = {}

    def rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "AS mark_id, parts FROM loom.document_" in sql:
            return [row]
        if "SELECT DISTINCT namespace, source_uri FROM" in sql:
            return [{"namespace": "n3", "source_uri": "doc://r"}]
        if "system.mutations" in sql:
            return [{"mutation_id": "m1", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]
        if "count()" in sql:
            counts[sql] = counts.get(sql, 0) + 1
            return [{"n": counts[sql] % 2}]
        return []

    return rows


async def _decision_scrub(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A namespace erasure's decision scrub (the pages resting on its decisions, the
    pages its decisions' addresses name, the decision rows of those pages and their
    rewrites) and its unfiltered deletes and link target scrub, a repair's resting pages
    and its scrub of named addresses, and a user erasure's resting pages before its
    census."""
    from server.erasure.store import steps_living_documents as living

    pages = await living.resting_pages_by_namespace(ORG, ["n", "n2"], ch=ch)
    with contextlib.suppress(Exception):
        await living.scrub_namespace_addresses(ORG, pages, ["n", "n2"], ch=ch)
        await living.delete_by_namespace(ORG, ["n", "n2"], ch=ch)
    cut = datetime(2026, 1, 1)
    await living.resting_pages_by_namespace(ORG, ["n", "n2"], before=cut, ch=ch)
    await living.scrub_decision_addresses(ORG, [("n3", "doc://r")], [_ERASED_ADDRESS], ch=ch)
    await living.resting_pages_by_user(ORG, ["alice"], before=cut, ch=ch)


async def _legal_hold_reads(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A scope with a held namespace: its held namespaces, whether it skips a held
    document, the held scope's four reads and for a user those of the user's upload
    records and of the held documents that name their originals, the census's held
    addresses, for a user their rows at given addresses, a page of
    erasable documents, a release runner's keys, and for a namespace the originals the
    held heads name among a catalog page's hashes; then the document steps under the
    `mode` filter (one run excluding the held documents, the run outside the held
    namespaces, an include filter's page or release), the census and the re-verify counts
    with the held rows left out, for a user the held documents that still name them,
    and a release runner's document residue."""
    from server.erasure.store import census as erasure_census
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_held
    from server.erasure.store import steps_living_documents as living

    user = c["scope"] == "user_id"
    scope_type = "user_id" if user else c["scope"]
    scope: Any = "alice" if user else (["n", "n2"] if c["scope"] == "namespace_list" else "n")
    spellings = ["alice"] if user else []
    uid = "alice" if user else ""
    holders = await steps_held.scope_holders(ORG, scope_type, scope, ch=ch)
    await steps_held.scope_has_held_documents(
        ORG, scope_type, scope, user_id=uid, spellings=spellings, ch=ch
    )
    held = await steps_held.held_scope(
        ORG, scope_type, scope, user_id=uid, spellings=spellings, holders=holders, ch=ch
    )
    await steps_held.held_addresses(ORG, scope_type, scope, spellings=spellings, ch=ch)
    if user:
        # The user's rows at the address of another writer's held head not yet published.
        await steps_held._users_rows_at(
            ORG, holders[0], spellings, [("n", "doc://b")], owners=holders[1], ch=ch
        )
    pages = [
        p
        async for p in steps_held.erasable_pages(
            ORG, scope_type, scope, held, user_id=uid, spellings=spellings, ch=ch
        )
    ]
    keys = await steps_held.release_keys(ORG, "n", ["doc://b"], user_id=uid, ch=ch)
    await steps_held.released_have_vectors(ORG, "n", ["doc://b"], user_id=uid, ch=ch)
    if not user:
        holds = await steps_held.namespace_holds(ORG, "n", ch=ch)
        await steps_held.held_originals_among(ORG, "n", ["a" * 64], holds, ch=ch)
    filters = {
        "exclude": steps_held.exclusion(held),
        "outside": held.outside(),
        # A user's pages of originals come first and name no document: under one a
        # document statement's filter is a constant.
        "include": next(p for p in pages if p.docs),
    }
    with (
        erasure_mutations.saga_scope("erasure-corpus"),
        erasure_mutations.doc_filter_scope(filters[c["mode"]]),
    ):
        await _document_steps(ch, user, scope)
    kind = "user_id" if user else "namespace"
    await erasure_census.residue_census(
        ORG, kind, scope, ch=ch, contact_keys=[], spellings=spellings or None
    )
    cut = datetime(2026, 1, 1)
    await living.count_before(ORG, kind, scope, spellings=spellings, verified_at=cut, ch=ch)
    await living.count_drafts_before(ORG, kind, scope, spellings=spellings, verified_at=cut, ch=ch)
    if user:
        await living.count_document_people_before(ORG, spellings, verified_at=cut, ch=ch)
        await living.held_documents_naming_before(
            ORG, spellings, [("n", "doc://b")], before=cut, ch=ch
        )
        # What the count takes off, with the hold condition and with no held namespace.
        bound: dict[str, Any] = {}
        await steps_held.bind_held(bound, ORG, "user_id", "", ch=ch)
        for held_params in (bound, {}):
            await living.count_document_people_at(
                ORG, spellings, [("n", "doc://b")], before=cut, held=held_params, ch=ch
            )
    await erasure_census.document_residue(ORG, kind, scope, keys, spellings=spellings, ch=ch)


async def _hold_waits(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The hold-wait rows: an erasure's stored rows and the addresses it waits on, the
    release leg's discovery, free rows, expired `done` keys and their delete, the status's
    grouped counts and its rows at held addresses, the vectors a rebuild left, and the
    org-wide view's namespaces."""
    from server.erasure.store import hold_waits

    await hold_waits.stored_rows(ORG, "n", _ID, ["doc://a"], ch=ch)
    await hold_waits.waiting_addresses(ORG, _ID, [("n", "doc://a")], ch=ch)
    await hold_waits.waiting_versions(days=30, ch=ch)
    await hold_waits.free_waiting_rows(ORG, "n", 100, ch=ch)
    await hold_waits.expired_done_keys(ORG, "n", days=30, limit=100, ch=ch)
    with contextlib.suppress(RuntimeError):
        await hold_waits.delete_done(ORG, "n", {(_ID, "doc://a"): 2}, ch=ch)
    await hold_waits.hold_counts(ORG, [_ID], ch=ch)
    await hold_waits.waiting_rows_held_otherwise(ORG, [_ID], ["n"], ch=ch)
    for user_id in ("", "alice"):  # a namespace's runner, and a user's
        await hold_waits.released_vectors_left(ORG, "n", ["doc://a"], user_id=user_id, ch=ch)
    await hold_waits.visible_namespaces(
        ["n", "n2"], " AND namespace NOT IN {ns_hidden:Array(String)}", {"ns_hidden": ["r"]}, ch=ch
    )


async def _speaker_suppressions(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The Words kept out list: a page of a namespace's active entries, with Find by
    email and after a cursor, what each entry kept out (its `speaker.suppressed` audit
    rows), and the requesters of the page's erasures; and the bounded reads every write
    of the namespace applies."""
    from server.erasure.store import ledger
    from server.erasure.store import speaker_suppressions as store

    after = (datetime(2026, 12, 3, 10, 12), "sx_41a2c9e0b7d1")
    for email_hash in ("", "f" * 64):
        for cursor in (None, after):
            await store.page(ORG, "n", limit=51, after=cursor, email_hash=email_hash, ch=ch)
    await store.dropped_counts(ORG, "n", ["sx_41a2c9e0b7d1", "sx_0b7d141a2c9e"], ch=ch)
    await ledger.speaker_requesters(ORG, [_ID], ch=ch)
    await store.active_entries(ORG, "n", limit=10_001, ch=ch)
    await store.entries_erased_whole_at(ORG, "n", "0" * 64, limit=10_001, ch=ch)
    await store.entries_erased_whole_among(ORG, "n", ["0" * 64, "1" * 64], limit=10_001, ch=ch)
    await store.entry_ids(ORG, "n", limit=10_001, ch=ch)


async def _outside_rows(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The copies a person erasure left outside its reach: a record, a confirmation's
    pages over every namespace or the ones it names, from the first row and after one, a
    preview's counts and its list from the first row and after one, a mark (its read of the unjudged rows, then their next
    version), and a namespace and a user erasure's delete."""
    from server.erasure.store import outside_rows as store

    person = ["a" * 64]
    left = store.Left("n", '["document", "n", "doc://a"]', "document", "quotes", frozenset())
    await store.record(ORG, _ID, [left], person, ch=ch)
    for namespaces in (None, ["n", "n2"]):
        for after in (None, ("n", "doc://a", _ID)):
            kinds = ("decision",)
            await store.for_person(
                ORG, namespaces, person, kinds=kinds, after=after, limit=1000, ch=ch
            )
        await store.counts(ORG, namespaces, person, ch=ch)
    for listed_after in (None, ("n", "doc://a")):
        await store.listed(
            ORG, ["n"], person, kinds=("decision",), after=listed_after, limit=500, ch=ch
        )
    await store.mark_removed(ORG, [("n", "doc://a", _ID)], _ID, ch=ch)
    await store.delete_namespace(ORG, "n", ch=ch)
    await store.delete_user(ORG, "u", ch=ch)


async def _label_reached_turns(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A label erasure's reads of the turns a capture stored apart in a derived shadow: the
    turns it takes under an org-wide or a scoped plan, without and with its target's
    reach, the taken ids a key it leaves holds too, in the shadow and in the target, the
    memories a held failure names that stay, and the held failures."""
    from server.erasure.store import steps_labels as store
    from server.memory.store import apart_turns

    shadow, entries = "n~derived", ["r#5:everyone"]
    admitted = None if c["plan"] == "org" else [7]
    target = ([8], entries, admitted) if c["target"] else None
    await store.reached_turns(ORG, shadow, [7], entries, admitted, target=target, ch=ch)
    for namespace in (shadow, "n"):
        await store.shared_ids(ORG, namespace, [7], entries, admitted, ch=ch)
    await store.staying_ids(ORG, shadow, [7], entries, admitted, ids=[_ID], ch=ch)
    await apart_turns.held_turns(ORG, [(shadow, "memory_belief_sources_apart")], ch=ch)


async def _speaker_items(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A speaker saga's write-ahead lists, a page at a time from the first and after an
    item, in one namespace and in every one, the values of a page's addresses, the
    preview record a confirmation reads (its marker, then its documents by address, and
    the person hashes it found by a participant's stored identity), what
    its rollout gate reads (a per-item derived row, a copy of the person's), and what a
    person export reads of it (the markers of its namespaces, a page of its rows in the
    namespaces exported, the namespaces that hold a derived row, the keys it holds as a row
    that covers, in a covering state and with no basis that rests on copies, or with the
    per-item mark)."""
    from server.erasure.store import speaker_items as store

    at = datetime(2026, 12, 3, 10, 12)
    for ns in (None, "n"):
        for after in (None, ("n", "doc://a")):
            await store.page(ORG, _ID, "document", ns, after, 1000, requested_at=at, ch=ch)
    await store.values(ORG, _ID, "held", "n", ["doc://a", "doc://b"], ch=ch)
    await store.read_preview(ORG, _ID, "n", ch=ch)
    await store.read_identified(ORG, _ID, ["n", "n2"], limit=21, ch=ch)
    await store.preview_page(ORG, _ID, store.PREVIEW_DOC, "n", "doc://a", 1000, ch=ch)
    await store.preview_values(ORG, _ID, store.PREVIEW_RUNS, "n", ["doc://a", "doc://b"], ch=ch)
    await store.preview_markers(ORG, _ID, ["n", "n2"], younger_than=timedelta(days=1), ch=ch)
    await store.items_page(
        ORG, _ID, store.PREVIEW_DOC, ("n", "doc://a"), 3, namespaces=["n"], ch=ch
    )
    await store.preview_holders(ORG, _ID, store.PREVIEW_DERIVED, ["k"], ch=ch)
    derived = store.PREVIEW_DERIVED
    await store.preview_holds(ORG, _ID, derived, ["n"], ("document",), flag="per_item", ch=ch)
    await store.preview_holds_copies(ORG, _ID, ["acl-0123456789abcdef01234567"], ch=ch)
    await store.preview_keys(
        ORG, _ID, derived, ["k"], except_states=("per_item",), except_flag="from_copies", ch=ch
    )
    await store.preview_keys(ORG, _ID, derived, ["k"], flag="per_item", ch=ch)


def _code_rows() -> Callable[[str, dict[str, Any]], list[dict[str, Any]]]:
    """One change the logins authored, so the strip reaches the read-back rows, and each
    table's rewrite count finds one row, then none once its new version is written, so
    the insert and the delete render."""
    counted: dict[str, int] = {}

    def rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "SELECT DISTINCT pr_number FROM loom.code_pr_history" in sql:
            return [{"pr_number": 7}]
        if sql.startswith("SELECT count() AS n FROM") and " FINAL WHERE " in sql:
            counted[sql] = counted.get(sql, 0) + 1
            return [{"n": counted[sql] % 2}]
        return _ROWS(sql, params)

    return rows


async def _speaker_code_rows(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A person erasure's code rows: the logins found again from their upstream id
    hashes, each table's rows of the person written again without their text and every
    version still holding it deleted, the changes the logins authored a page at a time,
    and the rows left holding text."""
    from server.erasure.store import speaker_code_rows as store

    await store.logins_of(ORG, ["n", "n2"], {"0" * 64}, prefix="k1:uid:github:", ch=ch)
    await store.strip_text_rows(ORG, "n", ["octo"], ch=ch)
    await store.authored_changes(ORG, "n", ["octo"], after=7, limit=1000, ch=ch)
    await store.count_code_rows(ORG, ["n", "n2"], ["octo"], ch=ch)


# A decision a person erasure keeps: its key, a scrubbed record of it, a memory version
# holding that record's text and a pending proposal it deletes.
_KEPT_KEY = ("n", "planner", "u1", "-", "k1")
_KEPT_VERSION = (_KEPT_KEY, 3)
_KEPT_PROPOSAL = (_KEPT_KEY, "p1")


async def _speaker_kept_decisions(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A person erasure's decisions found and kept by their people fields: the namespaces
    holding a decision record, the decisions a page of whose stored records hold the
    person's keys, and those at given keys; the records of a kept decision it rewrites;
    the live rows holding the person's people tags; the memory ids of the scrubbed memory
    versions; the delete of the decision's proposals once one is stored; and the census
    of what the people clear and the scrub left."""
    from server.memory.store import decision_purge as D
    from server.memory.store import records

    keys = ["pk-1"]
    await records.decision_namespaces(ORG, ch=ch)
    await D.keys_holding(ORG, "n", keys, after=_KEPT_KEY, limit=10, ch=ch)
    await D.holding_of(ORG, "n", keys, ["k1"], ch=ch)
    await D.records_holding(ORG, "n", "k1", keys, [_ID], after=_ID, limit=10, ch=ch)
    await D.tagged_heads(ORG, "n", ["k1"], keys, ch=ch)
    await D.version_ids(ORG, [_KEPT_VERSION], ch=ch)
    await D.delete_proposals(ORG, _KEPT_KEY, ["p1"], ch=ch)
    await D.people_left(ORG, "n", ["k1"], keys, ch=ch)
    await D.scrub_left(ORG, "n", ["k1"], [_ID], [_KEPT_VERSION], [_KEPT_PROPOSAL], ch=ch)


# A proposal is still stored, so the delete of the decision's proposals renders.
_KEPT_ROWS = rows_by_substring({"FROM loom.decision_proposals WHERE": [{"n": 1}]})


# A person erasure's entity rows: one record of a person kind and its address.
_RECORD = ("n", "employee", "ada")
_ADDRESS = "entity:employee/ada"


def _entity_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """One alias row of the person's, so each alias table's whole-key delete renders."""
    if " AS k FROM loom.address_alias" in sql:
        return [{"k": [1, "n", _ADDRESS, _ADDRESS]}]
    return _ROWS(sql, params)


async def _entity_person(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A person erasure's entity rows: the plan's reads of the person's records, by their
    person keys and (`user`) their user id, of the records sharing a key, the pair rows
    naming them and the alias rows owned by or keyed by them; then the deletes and counts
    of the mention links, alias rows and pair rows, (`kept`) keeping someone else's
    decision, and of the records; in every namespace of the org or (`reach`) some."""
    from server.erasure.store import steps_entities as steps
    from server.knowledge.store import item_links as links_store
    from server.memory.store import entity_pairs as pairs_store
    from server.memory.store import entity_records as records_store

    reach = ["n", "n2"] if c["reach"] else None
    user = "alice" if c["user"] else None
    await records_store.person_refs(ORG, ["k1"], user, reach, limit=10, ch=ch)
    for history_days in (None, 30):
        await records_store.rows_of_refs(ORG, [_RECORD], history_days=history_days, ch=ch)
    await records_store.refs_holding(
        ORG, ["n"], "employee", ["ada"], per_key=2, history_days=30, ch=ch
    )
    await pairs_store.pairs_naming(ORG, ["n"], ["employee"], [_ADDRESS], limit=10, ch=ch)
    await links_store.entity_aliases_owned(ORG, [("n", _ADDRESS)], limit=10, ch=ch)
    await links_store.entity_alias_targets(ORG, [1], reach, per_key=2, ch=ch)
    kept = [("n", _ADDRESS, "entity:employee/bo", "d1")] if c["kept"] else []
    rows = steps.Dependents(
        address_keys=[1],
        owners=[("n", _ADDRESS), ("n", "decision:d2")],
        keyed=[("n", 1)],
        ends=[("n", _ADDRESS)],
        kept_rows=kept,
        contact_keys=["k1"],
        reach=reach,
    )
    await steps.delete_entity_dependents(ORG, rows, ch=ch)
    await steps.entity_dependents_left(ORG, rows, ch=ch)
    await steps.delete_entity_records_of(ORG, [_RECORD], [_RECORD], ["k1"], user, reach, ch=ch)
    await steps.entity_records_left(ORG, [_RECORD], [_RECORD], ["k1"], user, reach, ch=ch)


def _wait_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    if "SELECT erasure_id, source_uri, version FROM loom.erasure_hold_waits" in sql:
        return [{"erasure_id": _ID, "source_uri": "doc://a", "version": 1}]
    return _ROWS(sql, params)


def _entry_list_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """One account that holds the user id and one verified alias of it, so each of the
    entry list's four reads is sent."""
    if "FROM loom.person_aliases" in sql:
        alias = {"org": ORG, "person": "u1", "address": "u1@old.example.com", "origin": "admin"}
        return [alias | {"state": "verified", "entered_by": "ci", "proved_at": None, "version": 1}]
    account = {"owner_email": "u1", "contact_email": "u1@example.com"}
    return [account | {"active": True, "verified": True}]


async def _entry_list(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The entry list of a user erasure: the ties of the user's account in any state, the
    accounts that hold each spelling, the alias rows of that account and the accounts
    that decide an alias's admission."""
    from server.erasure.app import saga_steps

    await saga_steps.naming_spellings(ORG, "u1", ["u1", "u1@example.com"])


def _replica_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """The org's namespaces counted, so the count's rows read as the job reads them."""
    if "FROM loom.namespaces WHERE org IN" in sql:
        return [{"org": ORG, "n": 1}]
    return _ROWS(sql, params)


async def _replica_reads(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The reads of what each replica holds that an erasure decides on, on the connected
    server and on every server of a cluster: a step's pending mutation, a worker's newest
    one, the wait before a saga's census, the org deletion's running delete and its count
    of `loom.namespaces`, and the index table's partitions before their drop."""
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import org_scope, steps_index_vectors

    async def cluster(_: Any) -> str:
        return str(c["cluster"])

    real = erasure_mutations.replica_cluster
    erasure_mutations.replica_cluster = cluster  # type: ignore[assignment]
    try:
        await erasure_mutations.find_pending_mutation("loom.memory", "erasure:e:", ch=ch)
        since = datetime(2026, 1, 1)
        await erasure_mutations.latest_mutation("loom.memory", "t", since=since, ch=ch)
        with erasure_mutations.saga_scope("erasure-corpus"):
            await erasure_mutations.wait_for_saga_done(wait_s=0, ch=ch)
        await org_scope.delete_running("loom.chunks", ch=ch)
        await org_scope.count_orgs(org_scope.NAMESPACES, [ORG], ch=ch)
        await steps_index_vectors.drop_partitions_by_namespace(ORG, "n", ch=ch)
    finally:
        erasure_mutations.replica_cluster = real


async def _org_delete_dropping(ch: RecordingCH, c: dict[str, Any]) -> None:
    """An org deletion's read of whether ClickHouse still drops a dedicated shard's
    database, on the connected server and on every replica of a cluster."""
    from server.erasure.store import org_content

    await org_content.dropping(ch, "acme_db")  # type: ignore[arg-type]


def _speaker_reads_rows() -> Callable[[str, dict[str, Any]], list[dict[str, Any]]]:
    """An upgraded live fleet and one pending exposure row so the first scrub pass
    reaches the insert (stopped by `RecordingCH.execute` returning 0), and the second
    finds zero unscrubbed rows and one confirmed exposure id so it reaches confirmation
    and deletion."""
    from server.erasure.domain.scopes import EXPOSURE_ID_MIGRATION
    from server.erasure.store import steps_ledgers

    missing_checks = 0

    def rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        nonlocal missing_checks
        if "FROM loom.instances" in sql:
            return [{"instance_id": "i1", "schema_version": EXPOSURE_ID_MIGRATION}]
        if sql.startswith("SELECT count() AS n FROM (") and "loom.memory_exposures" in sql:
            missing_checks += 1
            return [{"n": 1 if missing_checks == 1 else 0}]
        if sql == steps_ledgers._SPEAKER_EXPOSURE_CONFIRMED_IDS:
            return [{"exposure_id": _ID}]
        return _ROWS(sql, params)

    return rows


async def _speaker_reads(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A person erasure's read-record deletes and exposure-actor scrub
    (`delete_speaker_reads`) and its census (`count_speaker_rows`)."""
    from server.core.errors import BackendUnavailableError
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_ledgers

    with erasure_mutations.saga_scope("erasure-corpus"):
        with contextlib.suppress(BackendUnavailableError):
            await steps_ledgers.delete_speaker_reads(ORG, ["n", "n2"], ["alice"], ch=ch)  # type: ignore[arg-type]
        await steps_ledgers.delete_speaker_reads(ORG, ["n", "n2"], ["alice"], ch=ch)  # type: ignore[arg-type]
    await steps_ledgers.count_speaker_rows(ORG, ["n", "n2"], ["alice"], ch=ch)  # type: ignore[arg-type]


def cases() -> list[Case]:
    steps: list[Case] = []
    for module in STEP_MODULES:
        leaf = module.rsplit(".", 1)[1]
        forms = (False,) if module in ONE_FORM_MODULES else (False, True)
        steps += [
            Case(
                f"erasure.{leaf}_by_namespace",
                module,
                functools.partial(_by_namespace, module),
                {"namespaces": ("one", "list"), "saga": forms},
                rows=_ROWS,
            ),
            Case(
                f"erasure.{leaf}_by_user",
                module,
                functools.partial(_by_user, module),
                {"saga": forms},
                rows=_ROWS,
            ),
        ]
    steps += [
        Case(
            f"erasure.{module.rsplit('.', 1)[1]}_by_session",
            module,
            functools.partial(_by_session, module),
            {"saga": (False, True)},
            rows=_ROWS,
        )
        for module in SESSION_STEP_MODULES
    ]
    return [
        *steps,
        Case(
            "erasure.conversations_by_user",
            "server.erasure.store.steps_ledgers",
            _conversations_by_user,
            {"storage_authority": ("postgres",)},
            rows=_ROWS,
        ),
        Case(
            "erasure.chunk_ivf_recentre",
            "server.erasure.store.steps_memory",
            _chunk_ivf_recentre,
            {
                "scope": ("namespace", "user_id"),
                "before": (False, True),
                "filter": ("none", "exclude", "outside", "include"),
            },
            rows=_ROWS,
        ),
        Case(
            "erasure.memory_copies",
            "server.erasure.store.steps_memory",
            _memory_copies,
            {"saga": (False, True)},
            rows=_ROWS,
        ),
        Case(
            "erasure.steps_lineage",
            "server.erasure.store.steps_lineage",
            _lineage_steps,
            {"scope": ("namespace", "namespace_list", "user_id"), "repair": (False, True)},
            rows=_lineage_rows,
        ),
        Case(
            "erasure.session_census_and_ledger",
            CENSUS_MODULE,
            _session_census_and_reads,
            {},
            rows=_ROWS,
        ),
        Case(
            "erasure.consent_capture",
            "server.erasure.store.refusals",
            _consent_capture,
            {},
            rows=_first_page,
        ),
        Case(
            "erasure.census_and_ledger",
            CENSUS_MODULE,
            _census_and_reads,
            {"scope": ("namespace", "namespace_list", "user_id")},
            rows=_ROWS,
        ),
        Case(
            "erasure.writes_left",
            "server.erasure.store.writes_left",
            _writes_left,
            {"label": (False, True)},
            rows=_ROWS,
        ),
        Case(
            "erasure.exports",
            EXPORTS_MODULE,
            _exports,
            {"scope_type": ("namespace", "user_id"), "include_tombstoned": (False, True)},
            rows=_ROWS,
        ),
        Case(
            "erasure.legal_holds",
            "server.erasure.store.steps_held",
            _legal_hold_reads,
            {
                "scope": ("namespace", "namespace_list", "user_id"),
                "mode": ("exclude", "outside", "include"),
            },
            rows=_held_rows,
        ),
        Case(
            "erasure.decision_scrub",
            "server.erasure.store.steps_living_documents",
            _decision_scrub,
            {},
            rows=_decision_scrub_rows(),
        ),
        Case(
            "erasure.hold_waits",
            "server.erasure.store.hold_waits",
            _hold_waits,
            {},
            rows=_wait_rows,
        ),
        Case(
            "erasure.speaker_suppressions",
            "server.erasure.store.speaker_suppressions",
            _speaker_suppressions,
            {},
        ),
        Case("erasure.speaker_items", "server.erasure.store.speaker_items", _speaker_items, {}),
        Case(
            "erasure.speaker_code_rows",
            "server.erasure.store.speaker_code_rows",
            _speaker_code_rows,
            {},
            rows=_code_rows(),
        ),
        Case(
            "erasure.speaker_kept_decisions",
            "server.memory.store.decision_purge",
            _speaker_kept_decisions,
            {},
            rows=_KEPT_ROWS,
        ),
        Case(
            "erasure.entity_person",
            "server.erasure.store.steps_entities",
            _entity_person,
            {"reach": (False, True), "user": (False, True), "kept": (False, True)},
            rows=_entity_rows,
        ),
        Case("erasure.outside_rows", "server.erasure.store.outside_rows", _outside_rows, {}),
        Case(
            "erasure.label_reached_turns",
            "server.erasure.store.steps_labels",
            _label_reached_turns,
            {"plan": ("org", "scoped"), "target": (False, True)},
        ),
        Case(
            "erasure.entry_list",
            "server.auth.alias_rows",
            _entry_list,
            {},
            rows=_entry_list_rows,
        ),
        Case(
            "erasure.replica_reads",
            "server.erasure.store.mutations",
            _replica_reads,
            {"cluster": ("", "default")},
            rows=_replica_rows,
        ),
        Case(
            "erasure.org_delete_dropping",
            "server.erasure.store.org_content",
            _org_delete_dropping,
            {"ch_cluster": ("", "default")},
        ),
        Case(
            "erasure.speaker_reads",
            "server.erasure.store.steps_ledgers",
            _speaker_reads,
            {},
            rows=_speaker_reads_rows(),
        ),
    ]
