"""The copy back-fill on a real ClickHouse: namespaces whose chunks were written with no
copy row are ordered by their searches, copied once, at the background traffic class
under the back-fill's tag, with the status and the command's line giving one progress
figure during the walk, scanned from `loom.chunks` until the copy is ready, and then
read from their copy with the rows the scan of `loom.chunks` ranks, reading only the
hits' rows from `loom.chunks`; a namespace whose `hnsw` method row and rows past the
scan threshold make it train first has its centroids before its first copy row, and
each of its vectors is copied once, into its cluster, with no walk past the builds in
flight; a copy row lost after the copy is ready sends it back to its walk once its
check is due; a user erasure in the middle of a walk leaves no copy row of the user once
the walk completes; and a user erasure forgets the clusters the back-fill trained and
deletes their centroids.

A defect these fail on: a statement ClickHouse refuses (the namespaces and their rows,
the searches of each over both receipt tables, the rows written since a check that have
no copy row, the walks under way, the wait on a batch's or a training's start, the
centroid delete); a search counted once per returned item, or a mirror's searches left
out; a copy marked ready with a chunk uncopied, or a chunk copied twice; a copy insert
without the background class or the tag; a status whose progress is not the copied share
of the total, or a command line that prints another; a copy read before the copy is
ready, one that ranks other rows than the scan, or one that reads the chunks' vectors; a
trained namespace copied before its centroids, into the fresh tier, or rewritten into
its clusters later; more walks at once than the builds in flight; a lost copy row left
unread; a copy row of an erased user that a walk keeps or copies back; and a trained
generation an erasure leaves stored or named.

The chunks are written in the test's process, as a release before the copy wrote them,
with no copy row, and the back-fill runs here over the test's org alone, under a model
name of the test's own: the server's back-fill walks only copies of the model it serves,
so none of its passes walks the test's namespaces beside the test's.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime
from typing import Any

import numpy as np
import pytest

from server.auth import machines
from server.cli import knowledge_vector_search
from server.core import org_registry
from server.core.ch import get_client, query_tag
from server.core.vectors.index import budget, build
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.erasure.store import mutations
from server.erasure.store import steps_memory as memory_steps
from server.knowledge.app import (
    search,
    vector_copy_backfill,
    vector_copy_fill,
    vector_index_build,
    vector_index_read,
    vector_ivf_build,
    vector_search_option,
)
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_centroids
from server.knowledge.store import vector_copy as copy_repo
from server.settings import settings
from tests.integration import _in_process, _mirrored_copy
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

ACTOR = "test"
_EPOCH = datetime(1970, 1, 1)
PLACES = ("north ridge", "salt marsh", "birch grove", "tidal flat", "chalk quarry", "fen")


async def _write(org: str, namespace: str, count: int, *, user_id: str = "-") -> list[str]:
    """`count` documents of one chunk each, with no copy row, written for `user_id` alone
    when it names one; their addresses."""
    at = "" if user_id == "-" else f"{user_id}/"
    uris = [f"doc://{namespace}/{at}{i}" for i in range(count)]
    for i, uri in enumerate(uris):
        place = PLACES[i % len(PLACES)]
        text = f"herons and otters at the {place} of {uri}"
        await _mirrored_copy.document(org, namespace, uri, text, title=place, user_id=user_id)
    return uris


@pytest.fixture(autouse=True)
async def _stores_connected():
    async with _in_process.stores():
        yield


@pytest.fixture
def backfill(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A pass of the back-fill over `org` alone, with every replica past its gate, no
    settle wait, and slots to spare beside the builds of the other tests' orgs. The
    embedder names a model of the test's own, which the chunks the test writes carry."""
    embedder = get_embedder()
    monkeypatch.setattr(embedder, "model_name", f"{embedder.model_name}-{uuid.uuid4().hex[:8]}")

    async def fleet_at_cached(migration: int) -> bool:
        return True

    async def work_refused() -> list[str]:
        return []

    monkeypatch.setattr(machines, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(vector_copy_fill, "settle_ms", lambda: 0)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 10_000)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 10_000)
    vector_copy_backfill.reset()

    async def run(org: str) -> dict[str, int]:
        names, shares, read_pass = (
            copy_repo.copy_namespaces,
            copy_repo.read_shares,
            vector_ivf_build.read_pass,
        )

        async def own_names(**kw: Any) -> dict[tuple[str, str], int]:
            return {k: n for k, n in (await names(**kw)).items() if k[0] == org}

        async def own_shares(**kw: Any) -> dict[tuple[str, str], int]:
            return {k: n for k, n in (await shares(**kw)).items() if k[0] == org}

        async def own_pass(after: build.AfterPass) -> vector_ivf_build.Pass:
            env = await read_pass(after)
            env.slots = {k: v for k, v in env.slots.items() if k[0] == org}
            return env

        held: list[budget.Flights] = []

        async def flights() -> budget.Flights:
            if not held:
                held.append(await build.pass_flights(vector_index_build.DOCUMENTS, [], {}, []))
            return held[0]

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(copy_repo, "copy_namespaces", own_names)
            patch.setattr(copy_repo, "read_shares", own_shares)
            patch.setattr(vector_ivf_build, "read_pass", own_pass)
            vector_copy_backfill.reset()
            return await vector_copy_backfill.run_once(
                build.AfterPass([], time.monotonic(), [], flights)
            )

    return run


async def _until_ready(run: Any, org: str, namespaces: list[str]) -> int:
    """Passes until every one of `namespaces` has a ready copy: for each, a walk, its
    catch-up, and one more for a catch-up that found rows. The most of them that were
    walking after a pass: a walk begun takes at least two passes."""
    model = get_embedder().model_name
    walking = 0
    for _ in range(3 * len(namespaces) + 4):
        await run(org)
        states = [await vector_copy_fill.copy_state(org, ns) for ns in namespaces]
        walking = max(walking, sum(v == vi.BACKFILLING for v, _d, _age in states))
        if all(v == vi.READY and d.get("model") == model for v, d, _age in states):
            return walking
    raise AssertionError(f"copies not ready: {states}")


async def _census(org: str, namespace: str) -> dict[str, int]:
    """The namespace's copy rows, its distinct keys, and those stored in a cluster."""
    model = get_embedder().model_name
    return await get_client().query_one(
        "SELECT count() AS n, uniqExact(source_uri, chunk_idx, doc_version) AS keys, "
        "countIf(cid != 0) AS clustered FROM loom.chunk_ivf WHERE org = {org:String} "
        "AND namespace = {ns:String} AND embedding_model = {model:String}",
        {"org": org, "ns": namespace, "model": model},
    )


def _logged(ch_client: Any, tag: str) -> list[tuple[Any, ...]]:
    """The statements that finished under `tag`: their kind, tables, columns and the
    priority they ran at."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    return ch_client.query(
        "SELECT query_kind, tables, columns, Settings['priority'] FROM system.query_log "
        "WHERE event_date >= yesterday() AND type = 'QueryFinish' "
        "AND startsWith(log_comment, {tag:String})",
        parameters={"tag": tag},
    ).result_rows


async def test_the_namespaces_searched_most_are_copied_first_and_read_from_their_copy(
    backfill: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("copy-fill")
    model = get_embedder().model_name
    # The back-fill's tag, told apart from the passes of other processes by the org, and
    # the background class it copies at.
    tag = f"{vector_copy_backfill.QUERY_TAG} {org}"
    monkeypatch.setattr(vector_copy_backfill, "QUERY_TAG", tag)
    monkeypatch.setattr(settings, "ch_settings_by_traffic_class", '{"background": {"priority": 5}}')
    await _write(org, "large", 6)
    await _write(org, "searched", 4)
    # Two searches named `searched` in the receipts, one of them twice, and a third in
    # the receipts of a mirror; and an add, which is no search.
    receipts = [
        ("loom.read_receipts", "r1", "knowledge.search"),
        ("loom.read_receipts", "r1", "knowledge.search"),
        ("loom.read_receipts", "r2", "search.query"),
        ("loom.read_receipts_private", "r3", "knowledge.search"),
        ("loom.read_receipts", "r4", "knowledge.add"),
    ]
    for table, request, operation in receipts:
        row = {
            "org": org,
            "namespace": "searched",
            "kind": "chunk",
            "item_key": uuid.uuid4().hex,
            "operation": operation,
            "request_id": request,
        }
        await get_client().insert(table, [row])

    rows = await copy_repo.copy_namespaces(model=model)
    reads = await copy_repo.read_shares(days=vector_copy_backfill.READ_SHARE_DAYS)
    assert (rows[(org, "large")], rows[(org, "searched")]) == (6, 4)
    assert reads[(org, "searched")] == 3 and (org, "large") not in reads
    ranked = vector_copy_backfill.rank(
        {k: n for k, n in rows.items() if k[0] == org},
        {k: n for k, n in reads.items() if k[0] == org},
    )
    assert [r.namespace for r in ranked] == ["searched", "large"]

    vector = await get_embedder().embed("herons and otters at the salt marsh of doc://large/1")
    q = search.HybridSearchQuery(
        org=org, namespaces=("large",), embedding_model=model, query_vec=vector, top_k=3
    )
    ch = get_client()

    async def routed() -> frozenset[str]:
        index_state.forget(DOCUMENT_INDEX, org)
        return (await vector_index_read.plan(q, ch)).routed()

    # Before each batch of two documents: the status's copy block as the op answers it,
    # the line the command prints from it, and for `large` whether its search would
    # read the copy.
    seen: list[tuple[str, dict[str, Any], str]] = []
    read_while_walking: list[bool] = []
    stamp_batches = vector_copy_fill.stamp_batches

    def watched(org: str, ns: str, *, actor: str) -> Any:
        stamp = stamp_batches(org, ns, actor=actor)

        async def before(row: dict[str, Any]) -> bool:
            block = await vector_search_option._copy(
                org, ns, model=model, chunks_live=rows[(org, ns)]
            )
            assert block is not None, ns
            shown = block.model_dump(mode="json")
            seen.append((ns, shown, knowledge_vector_search.copy_line(shown)))
            if ns == "large":
                read_while_walking.append("large" in await routed())
            return await stamp(row)

        return before

    monkeypatch.setattr(vector_copy_fill, "FILL_URIS_MAX", 2)
    monkeypatch.setattr(vector_copy_fill, "stamp_batches", watched)
    # Before its copy is ready the namespace is scanned from `loom.chunks`.
    assert "large" not in await routed()
    await _until_ready(backfill, org, ["searched", "large"])
    assert read_while_walking and not any(read_while_walking), read_while_walking
    # During the walk the status says `backfilling`, with the rows copied and to copy and
    # one progress figure, which the command's line prints.
    assert any(ns == "large" and 0 < shown["copied"] < 6 for ns, shown, _line in seen), seen
    for ns, shown, line in seen:
        assert shown["state"] == "backfilling" and shown["total"] == rows[(org, ns)], shown
        assert shown["progress"] == min(99, shown["copied"] * 100 // shown["total"]), shown
        figure = f"{shown['progress']}% ({shown['copied']:,} of {shown['total']:,} rows)"
        assert line.startswith(f"Vector copy: backfilling {figure}"), line
    for ns, count in (("searched", 4), ("large", 6)):
        _value, detail, _age = await vector_copy_fill.copy_state(org, ns)
        assert detail["total"] == count, detail
        assert not await copy_repo.missing_since(org, ns, model=model, since=_EPOCH)
        # One copy row a vector, each in the fresh tier: the namespace trained nothing.
        census = await _census(org, ns)
        assert census == {"n": count, "keys": count, "clustered": 0}, census
    copies = [row for row in _logged(ch_client, tag) if "loom.chunk_ivf" in row[1]]
    inserts = [row for row in copies if row[0] == "Insert"]
    assert inserts and {row[3] for row in inserts} == {"5"}, copies

    index_state.forget(DOCUMENT_INDEX, org)
    plan = await vector_index_read.plan(q, ch)
    exact = "large" in plan.exact
    assert "large" in (*plan.copy, *plan.exact), plan
    read_tag = f"test.copy_read {org}"
    with query_tag(read_tag):
        copied = await vector_index_read.copy_page(q, ("large",), ch, exact=exact)
    scanned = await search._scan(q, ch)
    # The candidates come from the copy; the chunks give the hits' rows, not their vectors.
    read = _logged(ch_client, read_tag)
    assert any("loom.chunk_ivf" in tables for _kind, tables, _cols, _p in read), read
    keyed = [cols for _kind, tables, cols, _p in read if "loom.chunks" in tables]
    assert keyed and not any("loom.chunks.embedding" in cols for cols in keyed), read
    assert copied is not None and len(copied) == 3
    assert [(h.source_uri, h.chunk_idx) for h in copied] == [
        (h.source_uri, h.chunk_idx) for h in scanned
    ]
    for a, b in zip(copied, scanned, strict=True):
        assert abs(a.distance - b.distance) < 1e-5, (a, b)


async def test_a_namespace_past_the_threshold_trains_first_and_copies_each_vector_once(
    backfill: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`trained` (an `hnsw` method row, rows at the threshold) trains its centroids
    before its first copy insert and copies each vector once, into its cluster; `small`
    (an `hnsw` row below the threshold) and `plain` (no method row) are copied as one
    cluster. One build in flight: the walks follow one another."""
    org = unique_org("copy-train")
    tag = f"{vector_copy_backfill.QUERY_TAG} {org}"
    monkeypatch.setattr(vector_copy_backfill, "QUERY_TAG", tag)
    monkeypatch.setattr(settings, "vector_method_threshold_documents", 6)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 1)
    # Indexes on, whatever the deployment's memory budget: a copy trains only then.
    monkeypatch.setattr(budget, "switched_off", lambda: False)
    counts = {"trained": 6, "small": 2, "plain": 3}
    for ns, count in counts.items():
        await _write(org, ns, count)
    for ns in ("trained", "small"):
        await index_state.write_method(DOCUMENT_INDEX, org, ns, vi.HNSW, actor=ACTOR)
    index_state.forget(DOCUMENT_INDEX, org)

    assert await _until_ready(backfill, org, list(counts)) == 1
    clustered = {"trained": 6, "small": 0, "plain": 0}
    for ns, count in counts.items():
        census = await _census(org, ns)
        assert census == {"n": count, "keys": count, "clustered": clustered[ns]}, (ns, census)

    # The largest namespace walks first, so every copy insert of the back-fill follows
    # the training's centroids; none is a delete or a rewrite of a copy row.
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    logged = ch_client.query(
        "SELECT query_kind, tables, query_start_time_microseconds AS began, "
        "event_time_microseconds AS ended FROM system.query_log "
        "WHERE event_date >= yesterday() AND type = 'QueryFinish' "
        "AND startsWith(log_comment, {tag:String})",
        parameters={"tag": tag},
    ).result_rows
    inserts = [(tables, began, ended) for kind, tables, began, ended in logged if kind == "Insert"]
    trained_at = [ended for tables, _began, ended in inserts if vector_centroids.TABLE in tables]
    copied_at = [began for tables, began, _ended in inserts if copy_repo.COPY_TABLE in tables]
    assert len(trained_at) == 1 and copied_at, logged
    assert trained_at[0] <= min(copied_at), logged
    copy_kinds = {kind for kind, tables, *_times in logged if copy_repo.COPY_TABLE in tables}
    assert copy_kinds <= {"Insert", "Select"}, logged


async def test_a_copy_row_lost_after_the_copy_is_ready_sends_it_back_to_its_walk(
    backfill: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("copy-repair")
    model = get_embedder().model_name
    uris = await _write(org, "docs", 3)
    await _until_ready(backfill, org, ["docs"])
    await mutations.delete_scoped(
        copy_repo.COPY_TABLE,
        org=org,
        scope_where="namespace = {ns:String} AND source_uri = {uri:String}",
        params={"ns": "docs", "uri": uris[1]},
        ch=None,
    )
    assert await copy_repo.missing_since(org, "docs", model=model, since=_EPOCH)

    # The copy became ready just now, so its hourly check is made due at once. The check
    # reads from the copy's ready time, less the settle margin: the rows were written
    # just before it.
    monkeypatch.setattr(vi, "AUDIT_SECONDS", 0)
    monkeypatch.setattr(vector_copy_fill, "settle_ms", lambda: 600_000)
    await backfill(org)
    value, detail, _age = await vector_copy_fill.copy_state(org, "docs")
    assert value == vi.BACKFILLING, detail
    assert detail["reason"] == vector_copy_backfill.COPY_ROWS_MISSING

    monkeypatch.setattr(vector_copy_fill, "settle_ms", lambda: 0)
    await _until_ready(backfill, org, ["docs"])
    assert not await copy_repo.missing_since(org, "docs", model=model, since=_EPOCH)


async def _rows_of(org: str, namespace: str, user_id: str) -> int:
    """The namespace's copy rows of the test's model written for `user_id`."""
    row = await get_client().query_one(
        "SELECT count() AS n FROM loom.chunk_ivf WHERE org = {org:String} "
        "AND namespace = {ns:String} AND embedding_model = {model:String} "
        "AND user_id = {uid:String}",
        {"org": org, "ns": namespace, "model": get_embedder().model_name, "uid": user_id},
    )
    return int(row["n"])


async def test_a_user_erasure_mid_walk_leaves_no_copy_row_of_the_user(
    backfill: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walk stopped after a batch that copied rows of the user, then the user's
    erasure, then the walk to its end: the copy holds no row of the user, and one row
    for each live chunk row. The erasure's copy step waits out the walk's batch, whose
    start the copy's row holds."""
    org = unique_org("copy-erase")
    model = get_embedder().model_name
    await _write(org, "docs", 4, user_id="u-gone")
    await _write(org, "docs", 4, user_id="u-kept")
    monkeypatch.setattr(vector_copy_fill, "FILL_URIS_MAX", 2)
    stamp_batches = vector_copy_fill.stamp_batches

    def one_batch(org_: str, ns: str, *, actor: str) -> Any:
        stamp = stamp_batches(org_, ns, actor=actor)

        async def before(row: dict[str, Any]) -> bool:
            if (await _census(org, "docs"))["n"]:
                return False  # a batch has copied rows: the walk stops here
            return await stamp(row)

        return before

    monkeypatch.setattr(vector_copy_fill, "stamp_batches", one_batch)
    await backfill(org)
    value, detail, _age = await vector_copy_fill.copy_state(org, "docs")
    assert value == vi.BACKFILLING and detail["cursor"], detail
    assert await _rows_of(org, "docs", "u-gone") > 0

    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    await memory_steps.delete_chunks_by_user(org, "u-gone")
    await saga_steps._step_delete_chunk_ivf_by_user(org, "u-gone", sleep=sleep)
    assert waits and 0 < waits[-1] <= vi.COPY_FILL_LIMIT_SECONDS, waits
    assert await _rows_of(org, "docs", "u-gone") == 0

    monkeypatch.setattr(vector_copy_fill, "stamp_batches", stamp_batches)
    await _until_ready(backfill, org, ["docs"])
    assert await _rows_of(org, "docs", "u-gone") == 0
    census = await _census(org, "docs")
    assert census == {"n": 4, "keys": 4, "clustered": 0}, census
    assert await copy_repo.chunk_rows(org, "docs", model=model) == 4


async def test_a_user_erasure_forgets_the_clusters_the_backfill_trained() -> None:
    """`trained` is copied by a generation the back-fill trained, which the erasure
    reaches; `other` holds one it does not reach and keeps."""
    org = unique_org("copy-forget")
    embedder = get_embedder()
    model, width = embedder.model_name, embedder.dim
    trained = vector_ivf_build.Trained(
        ids=np.arange(1, 3, dtype=np.uint32),
        matrix=np.eye(2, width, dtype=np.float32),
        rows=[1, 1],
        capped="",
        sample_rows=2,
    )
    for ns, generation in (("trained", 5), ("other", 7)):
        await vector_ivf_build.write_trained(
            org, ns, model=model, generation=generation, trained=trained
        )
        # Checked just now: a back-fill pass running beside the test rewrites no row.
        detail = {"model": model, "generation": generation, "band": 16}
        await vector_copy_fill.rewrite_ready(
            org, ns, detail, actor=ACTOR, stamp=(vector_copy_backfill.CHECKED_TO,)
        )
        await index_state.write_slot(
            DOCUMENT_INDEX,
            org,
            ns,
            vector_copy_backfill.GENERATION_SLOT,
            str(generation),
            detail="{}",
            actor=ACTOR,
        )
    copy_fill = memory_steps.COPY_FILL
    assert await memory_steps.fill_wait_seconds(copy_fill, org, ["trained"]) >= 0
    assert await memory_steps.fill_wait_seconds(copy_fill, org, None) >= 0

    await saga_steps._forget_centroids(org, ["trained"])

    async def held(ns: str, generation: int) -> bool:
        found = await vector_centroids.read_generation(
            org, ns, "documents", "", model=model, generation=generation
        )
        return found is not None

    assert not await held("trained", 5) and await held("other", 7)
    value, detail, _age = await vector_copy_fill.copy_state(org, "trained")
    assert value == vi.READY and "generation" not in detail and "band" not in detail
    slots = await index_state.read_slots(
        DOCUMENT_INDEX, [vector_copy_backfill.GENERATION_SLOT], org=org
    )
    assert {str(r["namespace"]): str(r["value"]) for r in slots} == {"trained": "", "other": "7"}
