"""A user erasure across the document vector methods on a real ClickHouse: one namespace
a method (`exact`, `codes_first`, `hnsw` with a ready graph, `ivf` serving a generation
beside an older one), each holding the documents of two users, read through its method.
After the user's saga steps for the documents' chunks, their vector copies, their index
rows and the documents themselves, the census counts no row of the user; the `ivf`
namespace holds one generation, with the ids it had, each centroid the mean of the rows
its cluster holds now and the clusters only the erased user filled emptied; and a search
of each namespace ranks the other user's documents as before. A user erased while an
`hnsw` build waits for its graphs in the staging table, or right before or after the
build swaps its staging partition into the index table, leaves no row of the user in
either table, and the build begun again is ready with the other user's chunks alone.

A defect these fail on: a statement ClickHouse refuses (the namespaces and clusters that
hold the user's copy rows, the means of the rows left, the generations held, the
deletes, the drops); a copy, staging or index row of the user left in a namespace of any
method; a swap that moves the user's staged rows into the index table after the drop; a
centroid that still counts an erased vector, or one moved off the mean of the rows its
cluster holds; an older generation left stored; and a row of the other user deleted.

The documents are written in the test's process with their copy, under a model name of
the test's own: no pass of a server beside the test walks, assigns or splits the copies
of another model.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import numpy as np
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core.ch import get_client
from server.core.vectors.index import domain as vi
from server.core.vectors.index import ivf, methods, staging
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.erasure.store import census
from server.erasure.store import steps_memory as memory_steps
from server.knowledge.app import ivf_routers, search, vector_index_read, vector_ivf_maintenance
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_centroids
from tests.integration import _in_process, _mirrored_copy, _vector_index
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

ACTOR = "test"
EXACT, CODES_FIRST = "exact", "codes_first"
METHODS = (EXACT, CODES_FIRST, vi.HNSW, vi.IVF)
# What ranks each namespace's search while its method serves.
RANKED_BY = {EXACT: vi.BRUTE_FORCE, CODES_FIRST: vi.BRUTE_FORCE, vi.HNSW: vi.HNSW, vi.IVF: vi.IVF}
# The erased user writes of every subject, the other user of the first two: a cluster
# that takes the third holds only rows the erasure deletes.
SUBJECTS = ("herons", "granite", "barley")
PLACES = ("north ridge", "salt marsh", "birch grove", "tidal flat", "chalk quarry", "fen")
ERASED, KEPT = "alice", "bob"
# Each user's subjects, and documents a subject.
WRITTEN = {ERASED: (len(SUBJECTS), 4), KEPT: (len(SUBJECTS) - 1, 6)}
DOCUMENTS = sum(subjects * each for subjects, each in WRITTEN.values())
KEPT_DOCUMENTS = WRITTEN[KEPT][0] * WRITTEN[KEPT][1]
STEPS = (
    "chunks.supersede",
    "chunk_terms.erase",
    "chunk_ivf.recentre",
    "chunk_vectors.drop",
    "documents.tombstone",
)

Written = dict[str, tuple[str, np.ndarray]]


@pytest.fixture(autouse=True)
async def _stores_connected() -> AsyncIterator[None]:
    async with _in_process.stores():
        yield


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A model name of the test's own, which the chunks it writes carry."""
    embedder = get_embedder()
    name = f"{embedder.model_name}-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(embedder, "model_name", name)
    vector_index_read.reset_skips()
    yield name


async def _no_wait(seconds: float) -> None:
    """The steps' sleep: no fill of the test's org runs, and no search reads beside it."""


def _text(subject: str, i: int, user: str) -> str:
    """A document's text: a subject's documents are far nearer each other than any of
    another subject."""
    return f"{subject} {subject} {subject} {subject} at the {PLACES[i]}, a note of {user}"


async def _write(org: str, namespace: str) -> Written:
    """Both users' documents, one chunk each; each one's writer and vector, by address."""
    embedder = get_embedder()
    out: Written = {}
    for user, (subjects, each) in WRITTEN.items():
        for s in range(subjects):
            for i in range(each):
                uri, text = f"doc://{user}/{SUBJECTS[s]}/{i}", _text(SUBJECTS[s], i, user)
                await _mirrored_copy.document(
                    org, namespace, uri, text, title=SUBJECTS[s], user_id=user
                )
                out[uri] = (user, np.asarray(await embedder.embed(text), dtype=np.float32))
    return out


def _unit_mean(rows: list[np.ndarray]) -> np.ndarray:
    mean: np.ndarray = ivf.unit_rows(np.mean(ivf.unit_rows(np.stack(rows)), axis=0)[None])[0]
    return mean


async def _cluster(org: str, namespace: str, written: Written) -> None:
    """Generation 1 at the subjects' means, as a training leaves it, and generation 2,
    which serves, at the means of the rows each of its clusters takes, as a re-centre
    leaves it; then the copy, each row in its nearest cluster of generation 2."""
    model = get_embedder().model_name
    ids = np.array([1, 2, 3], dtype=np.uint32)
    vectors = np.stack([v for _user, v in written.values()])
    subjects = [uri.split("/")[3] for uri in written]
    trained = np.stack(
        [
            _unit_mean([v for v, s in zip(vectors, subjects, strict=True) if s == x])
            for x in SUBJECTS
        ]
    )
    taken = ivf.assign(vectors, trained, ids)
    moved = np.stack([_unit_mean(list(vectors[taken == i])) for i in ids])
    counts = [int((taken == i).sum()) for i in ids]
    for generation, matrix in ((1, trained), (2, moved)):
        await vector_centroids.write_generation(
            org,
            namespace,
            "documents",
            "",
            model=model,
            generation=generation,
            ids=ids,
            matrix=matrix,
            rows=counts,
            seed=generation,
        )
    detail = {"band": 0, "clusters": len(ids), "trained_at": "2026-01-01 00:00:00.000"}
    await index_state.write_slot(
        DOCUMENT_INDEX,
        org,
        namespace,
        methods.GENERATION_SLOT,
        methods.generation_value(2, "a1"),
        detail=json.dumps(detail),
        actor=ACTOR,
    )
    cents = await ivf_routers.load_generation(org, namespace, model, "2:a1")
    assert cents is not None
    await _vector_index.copy_counted(org, namespace, model=model)
    built = json.dumps({"method": vi.IVF})
    await index_state.write_build(
        DOCUMENT_INDEX, org, namespace, vi.READY, detail=built, actor=ACTOR
    )


async def _scope(org: str) -> None:
    """The four namespaces, each holding both users' documents and their copy, read
    through its method."""
    model = get_embedder().model_name
    for method in METHODS:
        await index_state.write_method(DOCUMENT_INDEX, org, method, method, actor=ACTOR)
        written = await _write(org, method)
        if method == vi.IVF:
            await _cluster(org, method, written)
            continue
        await _vector_index.copy_counted(org, method, model=model)
        if method == vi.HNSW:
            state = await _vector_index.build_until_ready(org, method, model=model)
            assert state.detail["rows"] == DOCUMENTS, state.detail


async def _kept_rows(org: str) -> dict[str, int]:
    """The other user's rows in the chunks and the copy."""
    out = {}
    for table in ("loom.chunks", "loom.chunk_ivf"):
        row = await get_client().query_one(
            f"SELECT count() AS n FROM {table} WHERE org = {{org:String}} "
            "AND user_id = {uid:String}",
            {"org": org, "uid": KEPT},
        )
        out[table] = int((row or {}).get("n") or 0)
    return out


async def _ranked(org: str, namespace: str) -> tuple[list[str], dict[str, str], dict[str, str]]:
    """The other user's ten documents a search of the namespace ranks first for the
    first subject; what ranked the namespace; and what the scan ranked in place of its
    method, with the reason."""
    embedder = get_embedder()
    q = search.HybridSearchQuery(
        org=org,
        namespaces=(namespace,),
        embedding_model=embedder.model_name,
        query_vec=await embedder.embed(f"{SUBJECTS[0]} {SUBJECTS[0]} at the salt marsh"),
        top_k=DOCUMENTS,
    )
    index_state.forget(DOCUMENT_INDEX, org)
    with vector_index_read.reporting() as report:
        hits = await search.hybrid_search(q, ch=get_client())
    kept = [h.source_uri for h in hits if h.source_uri.startswith(f"doc://{KEPT}/")]
    return kept[:10], dict(report.ranked), dict(report.skipped)


async def _clusters_now(org: str) -> dict[int, list[tuple[str, np.ndarray]]]:
    """The writer and vector of each row each cluster of the `ivf` namespace holds."""
    rows = await get_client().query_all(
        "SELECT cid, user_id, CAST(embedding AS Array(Float32)) AS v FROM loom.chunk_ivf "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": org, "ns": vi.IVF},
    )
    out: dict[int, list[tuple[str, np.ndarray]]] = {}
    for r in rows:
        held = (str(r["user_id"]), np.asarray(r["v"], dtype=np.float32))
        out.setdefault(int(r["cid"]), []).append(held)
    return out


async def _residue(org: str) -> dict[str, int]:
    """The census of the erased user: each table that holds a row of theirs, and how many."""
    found = await census.table_residue(org, "user_id", ERASED, contact_keys=[], spellings=[ERASED])
    return {table: n for table, n in found.items() if n}


async def _erase(org: str) -> None:
    """The saga's steps for these tables, in its order."""
    assert [name for name, _step in saga_steps.USER_STEPS if name in STEPS] == list(STEPS)
    await memory_steps.delete_chunks_by_user(org, ERASED)
    await saga_steps._step_erase_chunk_terms_by_user(org, ERASED, sleep=_no_wait)
    await saga_steps._step_delete_chunk_ivf_by_user(org, ERASED, sleep=_no_wait)
    await saga_steps._step_drop_chunk_vectors_by_user(org, ERASED, sleep=_no_wait)
    await saga_steps._step_delete_documents_by_user(org, ERASED)


async def test_a_user_erasure_leaves_no_row_and_no_centroid_of_the_user_in_any_method(
    model: str,
) -> None:
    org = unique_org("erase-methods")
    await _scope(org)
    held = await _residue(org)
    assert {"loom.chunks", "loom.chunk_ivf", "loom.chunk_vectors"} <= held.keys(), held
    kept = await _kept_rows(org)
    before = {ns: await _ranked(org, ns) for ns in METHODS}
    for ns, (top, ranked, skipped) in before.items():
        assert len(top) == 10 and (ranked, skipped) == ({ns: RANKED_BY[ns]}, {}), before[ns]
    alone = {
        cid for cid, rows in (await _clusters_now(org)).items() if {u for u, _v in rows} == {ERASED}
    }
    assert alone, "no cluster holds the erased user's rows alone"

    await _erase(org)

    assert await _residue(org) == {}
    assert await _kept_rows(org) == kept
    for ns in METHODS:
        top, ranked, skipped = await _ranked(org, ns)
        assert top == before[ns][0], ns
        if ns == vi.HNSW:  # dropped with the user's rows, and scanned until built again
            assert ranked == {ns: vi.BRUTE_FORCE} and ns in skipped, (ranked, skipped)
        else:
            assert (ranked, skipped) == ({ns: RANKED_BY[ns]}, {}), ns

    # one generation left, with the ids it had: each centroid at the mean of the rows its
    # cluster holds, and those that held only the erased user's rows emptied
    serving, _detail = await vector_ivf_maintenance.generation_row(org, vi.IVF)
    assert serving > 2
    span = await vector_centroids.generation_span(org, vi.IVF, "documents", "")
    assert span == (serving, serving)
    generation = await vector_centroids.read_generation(
        org, vi.IVF, "documents", "", model=model, generation=serving
    )
    assert generation is not None and generation.ids.tolist() == [1, 2, 3]
    clusters = await _clusters_now(org)
    assert not alone & clusters.keys()
    for at, cid in enumerate(generation.ids.tolist()):
        left = [v for _user, v in clusters.get(cid, ())]
        assert generation.rows[cid] == len(left), cid
        if not left:
            assert cid in alone and not generation.matrix[at].any(), cid
        else:
            assert float(generation.matrix[at] @ _unit_mean(left)) > 1 - 1e-3, cid


async def _graph_namespace(org: str) -> None:
    """One namespace whose method is `hnsw`, holding both users' documents."""
    await index_state.write_method(DOCUMENT_INDEX, org, vi.HNSW, vi.HNSW, actor=ACTOR)
    await _write(org, vi.HNSW)


async def _rebuilt_without_the_user(org: str, model: str) -> None:
    """The build the erasure began again reaches `ready` with the other user's chunks
    alone, and the census still counts no row of the erased user."""
    ready = await _vector_index.build_until_ready(org, vi.HNSW, model=model)
    assert ready.detail["rows"] == KEPT_DOCUMENTS, ready.detail
    assert await _residue(org) == {}


async def test_a_user_erased_while_the_graphs_build_leaves_no_row_of_the_user(
    model: str,
) -> None:
    """The user is erased while the namespace's build waits for the mutation that builds
    its graphs in the staging table: the step finds the namespace by its staging rows and
    drops them before the index rows, so no row of the user is left in either table."""
    org = unique_org("erase-staged")
    await _graph_namespace(org)
    await _vector_index.build_until(
        org, vi.HNSW, model=model, done=lambda s: s.detail.get("phase") == vi.PHASE_MATERIALIZE
    )
    assert "loom.chunk_vectors_staging" in await _residue(org)

    await _erase(org)

    assert await _residue(org) == {}
    await _rebuilt_without_the_user(org, model)


@pytest.mark.parametrize("swap", ["after the drop", "before the drop"])
async def test_a_swap_racing_a_user_erasure_leaves_no_row_of_the_user(
    model: str, monkeypatch: pytest.MonkeyPatch, swap: str
) -> None:
    """The erasure lands after the build last read that the state still asks for it,
    with the build's staging rows filled before the user's chunks were removed: right
    before the build swaps its staging partition into the index table, or right after.
    The step drops the staging partition first, so a swap after the drop moves no row,
    and one before it moves rows the index table's drop then removes."""
    org = unique_org("erase-swap")
    await _graph_namespace(org)
    replace = staging.replace
    erased: list[str] = []

    async def racing(spec: vi.IndexSpec, pid: str, **kw: Any) -> None:
        if erased:
            await replace(spec, pid, **kw)
            return
        erased.append(pid)
        if swap == "before the drop":
            await replace(spec, pid, **kw)
        await _erase(org)
        if swap == "after the drop":
            await replace(spec, pid, **kw)

    monkeypatch.setattr(staging, "replace", racing)
    try:
        await _vector_index.build_until(org, vi.HNSW, model=model, done=lambda _s: bool(erased))
    except DatabaseError:
        # A ClickHouse that refuses to swap in a partition the drop emptied stops the
        # turn there, as it stops a pass.
        assert erased and swap == "after the drop"

    assert await _residue(org) == {}
    await _rebuilt_without_the_user(org, model)
