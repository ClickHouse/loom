"""A split of an oversized cluster on a real ClickHouse, read through the server's `ivf`
read at each step. The namespace serves a generation of three clusters, one at the mean
of each subject's documents, with every copy row in the fresh tier; one subject has
four times the documents of each of the other two. The upkeep's passes assign the rows
to their nearest clusters, split the large subject's cluster, and, the hold over, delete
the rows the split copied from the cluster they left. Before the assignment, after it,
while the split holds (routed by the generation before, as a process whose cached state
predates the switch routes, and by the new one) and after the deletes, a search for the
large subject answers a page, ranked by the clusters, of every document of that subject
and no other, each once.

A defect these fail on: a statement of the assignment, the split or its deletes that
ClickHouse refuses; a row the split copied read twice, or a page short of a row, while
the copies are held under both ids; a row deleted from the cluster it stays in, or a
copy left under both ids after the deletes; a split centroid off the mean of its rows;
and a generation below the serving one left stored.

The documents are written in the test's process with their copy, under a model name of
the test's own: no pass of a server beside the test walks, assigns or splits them.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator

import numpy as np
import pytest

from server.core.ch import get_client
from server.core.vectors.index import budget, build, ivf, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.knowledge.app import ivf_routers, search, vector_index_read, vector_ivf_maintenance
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_centroids
from server.knowledge.store import vector_copy as copy_repo
from server.settings import settings
from tests.integration import _in_process, _mirrored_copy, _vector_index
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

ACTOR = "test"
NS = "split"
LARGE, SMALL = "herons", ("granite", "barley")
SUBJECTS = (LARGE, *SMALL)
DOCS = {LARGE: 24, SMALL[0]: 6, SMALL[1]: 6}
PLACES = ("north ridge", "salt marsh", "birch grove", "tidal flat", "chalk quarry", "fen")
# Rows a cluster aims for: the large subject's cluster holds more than twice as many, the
# others fewer.
TARGET = 4
# Clusters a read probes: after the split, the large subject's two.
PROBES = 2
# How long the test waits for the assignment's deletes, which do not wait, to apply.
APPLIED_WITHIN_S = 30.0

Written = dict[str, np.ndarray]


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
    yield name


@pytest.fixture(autouse=True)
def _small_clusters(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Clusters of a few rows, read two at a time; a count due at every pass, and no
    hold: the test reads in place of the hold, and no other reader routes by the
    generation the split replaces."""
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", TARGET)
    monkeypatch.setattr(settings, "vector_ivf_probes", PROBES)
    monkeypatch.setattr(vi, "SEARCH_HOLD_SECONDS", 0)
    monkeypatch.setattr(vector_ivf_maintenance, "MAINTENANCE_INTERVAL_SECONDS", 0)
    ivf_routers.reset_cache()
    vector_index_read.reset_skips()
    yield
    ivf_routers.reset_cache()


def _subject(uri: str) -> str:
    return uri.split("/")[2]


def _unit_mean(rows: list[np.ndarray]) -> np.ndarray:
    mean: np.ndarray = ivf.unit_rows(np.mean(ivf.unit_rows(np.stack(rows)), axis=0)[None])[0]
    return mean


async def _write(org: str) -> Written:
    """Each subject's documents, one chunk each, and each one's vector, by address."""
    embedder = get_embedder()
    out: Written = {}
    for subject, n in DOCS.items():
        for i in range(n):
            text = f"{subject} {subject} {subject} {subject} at the {PLACES[i % 6]}, mile {i}"
            uri = f"doc://{subject}/{i}"
            await _mirrored_copy.document(org, NS, uri, text, title=subject)
            out[uri] = np.asarray(await embedder.embed(text), dtype=np.float32)
    return out


async def _serve(org: str, written: Written) -> None:
    """Generation 1 serving, each cluster at a subject's mean, as a training leaves it,
    with the copy walked before it: every row in the fresh tier."""
    model = get_embedder().model_name
    await index_state.write_method(DOCUMENT_INDEX, org, NS, vi.IVF, actor=ACTOR)
    await _vector_index.copy_until_ready(org, NS, model=model)
    matrix = np.stack(
        [_unit_mean([v for uri, v in written.items() if _subject(uri) == s]) for s in SUBJECTS]
    )
    await vector_centroids.write_generation(
        org,
        NS,
        "documents",
        "",
        model=model,
        generation=1,
        ids=np.array([1, 2, 3], dtype=np.uint32),
        matrix=matrix,
        rows=[0, 0, 0],
        seed=1,
    )
    detail = {
        "band": 0,
        "clusters": len(SUBJECTS),
        "trained_at": "2026-01-01 00:00:00.000",
        vector_ivf_maintenance.OF_MEMBERS: 1,
    }
    await index_state.write_slot(
        DOCUMENT_INDEX,
        org,
        NS,
        methods.GENERATION_SLOT,
        methods.generation_value(1, "a1"),
        detail=json.dumps(detail),
        actor=ACTOR,
    )
    built = json.dumps({"method": vi.IVF})
    await index_state.write_build(DOCUMENT_INDEX, org, NS, vi.READY, detail=built, actor=ACTOR)


async def _pass(org: str) -> dict[str, int]:
    """One upkeep pass over the namespace."""
    state = await index_state.build_state(DOCUMENT_INDEX, org, NS)

    async def flights() -> budget.Flights:
        return budget.Flights()

    after = build.AfterPass([state], time.monotonic(), [], flights)
    return await vector_ivf_maintenance.run_once(after)


async def _found(org: str, *, routed_by: int = 0) -> tuple[list[str], dict[str, str]]:
    """The addresses a search for the large subject answers, nearest first, read with
    the state and centroids read again, routed by the generation `routed_by` when given;
    and what ranked the namespace and what the scan ranked in its place."""
    embedder = get_embedder()
    q = search.HybridSearchQuery(
        org=org,
        namespaces=(NS,),
        embedding_model=embedder.model_name,
        query_vec=await embedder.embed(f"{LARGE} {LARGE} {LARGE} {LARGE}"),
        top_k=DOCS[LARGE],
    )
    index_state.forget(DOCUMENT_INDEX, org)
    ivf_routers.reset_cache()
    vector_index_read.reset_skips()

    async def before(org: str, namespace: str) -> str:
        return methods.generation_value(routed_by, "before")

    with pytest.MonkeyPatch.context() as patch, vector_index_read.reporting() as report:
        if routed_by:
            patch.setattr(ivf_routers, "serving_value", before)
        hits = await search.hybrid_search(q, ch=get_client())
    return [h.source_uri for h in hits], {**report.ranked, **report.skipped}


def _whole(found: tuple[list[str], dict[str, str]], written: Written) -> None:
    uris, ranked = found
    assert ranked == {NS: vi.IVF}, ranked
    assert len(uris) == len(set(uris)), uris
    assert sorted(uris) == sorted(u for u in written if _subject(u) == LARGE), uris


async def _clusters(org: str, model: str) -> dict[int, dict[str, np.ndarray]]:
    """Each cluster's rows, their vectors by address."""
    rows = await get_client().query_all(
        "SELECT cid, source_uri, CAST(embedding AS Array(Float32)) AS v FROM loom.chunk_ivf "
        "WHERE org = {org:String} AND namespace = {ns:String} AND embedding_model = {m:String}",
        {"org": org, "ns": NS, "m": model},
    )
    out: dict[int, dict[str, np.ndarray]] = {}
    for r in rows:
        out.setdefault(int(r["cid"]), {})[str(r["source_uri"])] = np.asarray(
            r["v"], dtype=np.float32
        )
    return out


async def _assigned(org: str, model: str) -> dict[int, int]:
    """The rows of each cluster once the fresh tier is empty, which the assignment's
    deletes leave it once applied."""
    deadline = time.monotonic() + APPLIED_WITHIN_S
    while (sizes := await copy_repo.cluster_sizes(org, NS, model=model)).get(0):
        assert time.monotonic() < deadline, sizes
        await asyncio.sleep(0.5)
    return sizes


async def test_a_split_answers_every_row_once_before_during_and_after_its_hold(
    model: str,
) -> None:
    org = unique_org("ivf-split")
    written = await _write(org)
    await _serve(org, written)
    assert await copy_repo.cluster_sizes(org, NS, model=model) == {0: len(written)}
    _whole(await _found(org), written)

    # the rows of the fresh tier go to their nearest clusters
    assert await _pass(org) == {"maintenance.assigned": 1}
    assert await _assigned(org, model) == {1: DOCS[LARGE], 2: DOCS[SMALL[0]], 3: DOCS[SMALL[1]]}
    _whole(await _found(org), written)

    # the large subject's cluster splits: reads switch to generation 2 while its rows
    # copied under the new id are still in the cluster they came from
    assert await _pass(org) == {"maintenance.split": 1}
    serving, detail = await vector_ivf_maintenance.generation_row(org, NS)
    assert serving == 2 and detail[vector_ivf_maintenance.OF_MEMBERS] == 2, detail
    held = await _clusters(org, model)
    assert held.keys() == {1, 2, 3, 4} and held[4].keys() < held[1].keys() == {
        u for u in written if _subject(u) == LARGE
    }
    _whole(await _found(org, routed_by=1), written)
    _whole(await _found(org), written)

    # the hold over, the copied rows leave the cluster they came from
    assert await _pass(org) == {"maintenance.split_done": 1}
    held = await _clusters(org, model)
    assert not held[1].keys() & held[4].keys()
    assert {*held[1], *held[4]} == {u for u in written if _subject(u) == LARGE}
    assert await vector_centroids.generation_span(org, NS, "documents", "") == (2, 2)
    generation = await vector_centroids.read_generation(
        org, NS, "documents", "", model=model, generation=2
    )
    assert generation is not None and generation.ids.tolist() == [1, 2, 3, 4]
    for at, cid in enumerate(generation.ids.tolist()):
        assert generation.rows[cid] == len(held[cid]), cid
        mean = _unit_mean(list(held[cid].values()))
        assert float(generation.matrix[at] @ mean) > 1 - 1e-3, cid
    _whole(await _found(org), written)
