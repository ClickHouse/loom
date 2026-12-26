"""The reads that take a chunk's vector from a complete coded copy answer as the chunks'
own vectors do, on a real ClickHouse: the vector leg's scan ranks the same keys at the
same distances, at every past time of a history of revisions and under a filter, and
those keys are the exact nearest of what was live then; the lexical leg measures the same
distances and its tie group orders the same rows; a write's lookup reuses the same
vectors bit for bit by address and by probe; the near-duplicate check reads the same
bytes; a move's and a re-flag's copy rows hold their source's vectors bit for bit; and
while the fleet still runs a build before the copy's gate migration, the reads take the
chunks' vectors and answer alike. The copy holds the BFloat16 values the chunks hold, so
each answer is equal, not close.

A defect these fail on: a copy read that ranks, measures or reuses another row than the
chunks' read (a retired version, another namespace's or model's row, a key the scope does
not select), loses a key the chunks' read returns, or changes a vector's bytes.
"""

from __future__ import annotations

import math
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.ch import get_client
from server.core.past_time import record_bound_ns
from server.knowledge.app import lexical_leg, search
from server.knowledge.domain.near_duplicates import VectorPage
from server.knowledge.store import lexical
from server.knowledge.store import near_duplicates as nd_store
from server.knowledge.store import vector_copy as copy_repo
from tests.integration import _copy_vectors, _in_process
from tests.integration._copy_vectors import NAMESPACE, VERSION
from tests.integration._resources import unique_org

Key = tuple[str, int, int]

pytestmark = pytest.mark.usefixtures("ch_target_required")


@pytest.fixture(autouse=True)
async def _stores_connected():
    async with _in_process.stores():
        yield


@pytest.fixture
async def written() -> _copy_vectors.Written:
    return await _copy_vectors.write(unique_org("copy-reads"))


async def _both(gate: dict[str, bool], read: Any) -> tuple[Any, Any]:
    """`read()` with the copy gate off, then on."""
    gate["on"] = False
    chunks = await read()
    gate["on"] = True
    return chunks, await read()


async def test_a_past_times_search_ranks_the_copy_as_the_chunks(
    written: _copy_vectors.Written, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _copy_vectors.serving(monkeypatch, written.org)
    q = await _copy_vectors.past_time_query(written, _copy_vectors.text(1, written.uris[1]))

    async def ranked() -> list[tuple[str, int, int, float, str]]:
        hits = await search._scan(q, get_client())
        return [(h.source_uri, h.chunk_idx, h.doc_version, h.distance, h.content) for h in hits]

    chunks, copied = await _both(gate, ranked)
    assert len(chunks) == 4 and chunks[0][0] == written.uris[1]
    assert copied == chunks


async def test_the_lexical_leg_measures_the_copy_as_the_chunks(
    written: _copy_vectors.Written, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _copy_vectors.serving(monkeypatch, written.org)
    q = await _copy_vectors.past_time_query(written, "herons and otters at the fen")
    hits = [
        search.ChunkHit(
            namespace=NAMESPACE,
            source_uri=uri,
            chunk_idx=0,
            doc_version=VERSION,
            content="",
            tags=[],
            distance=0.0,
        )
        for uri in written.uris
    ]

    async def measured() -> dict[Any, float]:
        return await lexical_leg.distances(q, hits, ch=get_client())

    chunks, copied = await _both(gate, measured)
    assert len(chunks) == len(written.uris)
    assert copied == chunks


async def test_a_lookup_reuses_the_copys_vectors_bit_for_bit(
    written: _copy_vectors.Written,
) -> None:
    """By address and by the namespace-wide probe, from the copy as from the chunks."""
    found = {}
    for from_copy in (False, True):
        for at in (list(written.uris), None):
            found[(from_copy, at is None)] = await copy_repo.vectors_by_input(
                written.org,
                NAMESPACE,
                written.model,
                written.dim,
                list(written.digests[:3]),
                from_copy=from_copy,
                source_uris=at,
            )
    first = found[(False, False)]
    assert sorted(first) == sorted(written.digests[:3])
    assert all(vectors == first for vectors in found.values())


async def test_the_near_duplicate_check_reads_the_copys_bytes(
    written: _copy_vectors.Written,
) -> None:
    uris = written.uris[:3]
    page = VectorPage(uris=uris, versions=(VERSION,) * 3, doc_ords=(0, 1, 2), rows=3)
    sections = [(uri, 0, "") for uri in uris]
    read = {}
    for copy in (False, True):
        read[copy] = (
            await nd_store.section_vectors_page(
                written.org, NAMESPACE, model=written.model, dim=written.dim, page=page, copy=copy
            ),
            await nd_store.section_vectors(
                written.org,
                NAMESPACE,
                model=written.model,
                dim=written.dim,
                sections=sections,
                versions=dict.fromkeys(uris, VERSION),
                copy=copy,
            ),
        )
    assert all(read[False]) and read[True] == read[False]


async def _vectors(org: str, namespace: str = NAMESPACE) -> dict[Key, list[float]]:
    """Every chunk row's vector, by key, as `loom.chunks` holds it."""
    rows = await get_client().query_all(
        "SELECT source_uri, chunk_idx, doc_version, CAST(embedding AS Array(Float32)) AS v "
        "FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": namespace},
    )
    return {(r["source_uri"], int(r["chunk_idx"]), int(r["doc_version"])): r["v"] for r in rows}


def _distance(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    return 1.0 - dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def _nearest(
    query: list[float], vectors: dict[Key, list[float]], keys: list[Key], k: int
) -> list[tuple[Key, float]]:
    """The exact `k` nearest of `keys` to `query`, nearest first."""
    measured = sorted((round(_distance(query, vectors[key]), 6), key) for key in keys)
    return [(key, distance) for distance, key in measured[:k]]


def _same_ranking(hits: list[tuple[Key, float]], exact: list[tuple[Key, float]]) -> None:
    """`hits` are the keys of `exact` in its order, each at its distance up to the
    rounding of ClickHouse's Float32 arithmetic."""
    assert [key for key, _ in hits] == [key for key, _ in exact]
    for (_, got), (_, want) in zip(hits, exact, strict=True):
        assert abs(got - want) < 1e-5, (got, want)


async def test_each_past_time_ranks_the_exact_nearest_of_what_was_live_then(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Eight documents written an hour ago; four of them revised forty minutes ago, and two
    of those again twenty minutes ago, each revision retiring the version before. A search
    at each time between, unfiltered (ranked over the copy rows themselves) and under an
    address filter (among the chunk keys the filter selects), ranks the exact nearest
    chunks of the versions live then, as the chunks' own vectors rank them."""
    now = datetime.now(UTC).replace(microsecond=0)
    times = [now - timedelta(minutes=m) for m in (60, 40, 20)]
    stamps = [record_bound_ns(t) for t in times]
    written = await _copy_vectors.write(unique_org("copy-history"), version=stamps[0])
    await _copy_vectors.revise(
        written, dict.fromkeys(range(4), stamps[0]), version=stamps[1], retired_at=times[1]
    )
    await _copy_vectors.revise(
        written, dict.fromkeys(range(2), stamps[1]), version=stamps[2], retired_at=times[2]
    )
    vectors = await _vectors(written.org)
    assert len(vectors) == 8 + 4 + 2
    live = {
        times[0] + timedelta(minutes=10): {uri: stamps[0] for uri in written.uris},
        times[1] + timedelta(minutes=10): {
            uri: stamps[1] if i < 4 else stamps[0] for i, uri in enumerate(written.uris)
        },
        now + timedelta(minutes=5): {
            uri: stamps[2] if i < 2 else stamps[1] if i < 4 else stamps[0]
            for i, uri in enumerate(written.uris)
        },
    }
    gate = _copy_vectors.serving(monkeypatch, written.org)
    query = _copy_vectors.revised(1, written.uris[1], stamps[1])
    prefix = "doc://docs/"
    for at, versions in live.items():
        for filters in ({}, {"uri_prefixes": [f"{prefix}1", f"{prefix}5", f"{prefix}6"]}):
            q = await _copy_vectors.past_time_query(written, query, at=at, top_k=3, **filters)
            selected = [
                (uri, 0, v)
                for uri, v in versions.items()
                if not filters or any(uri.startswith(p) for p in filters["uri_prefixes"])
            ]
            exact = _nearest(q.query_vec, vectors, selected, 3)

            async def ranked(q: search.HybridSearchQuery = q) -> list[tuple[Key, float]]:
                hits = await search.hybrid_search(q, ch=get_client())
                return [((h.source_uri, h.chunk_idx, h.doc_version), h.distance) for h in hits]

            chunks, copied = await _both(gate, ranked)
            assert copied == chunks, (at, filters)
            _same_ranking(copied, exact)


async def test_the_tie_group_orders_its_copy_rows_as_the_chunks(
    written: _copy_vectors.Written, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documents whose text scores alike for the query's token are one tie group: its
    places are filled with its exact nearest rows, from the copy as from the chunks. The
    statement orders by distance alone and the leg breaks a tie by key, so the rows are
    compared in that order."""
    q = await _copy_vectors.past_time_query(written, "herons and otters at the salt marsh")
    ch = get_client()
    where, common = await search._where(q, ch)
    scored = lexical_leg._scored(q, common)
    ranking = await lexical.ranked(ch, where, scored, window=50)
    bits, size = Counter(int(r["lexical_bits"]) for r in ranking).most_common(1)[0]
    assert size >= 4, ranking
    members = [
        (r["source_uri"], int(r["chunk_idx"]), int(r["doc_version"]))
        for r in ranking
        if int(r["lexical_bits"]) == bits
    ]
    exact = _nearest(q.query_vec, await _vectors(written.org), members, 3)
    group = {}
    for copy in (False, True):
        rows = await lexical.tie_group(ch, where, scored, bits=bits, places=3, copy=copy)
        group[copy] = sorted(
            (
                (
                    (r["source_uri"], int(r["chunk_idx"]), int(r["doc_version"])),
                    float(r["distance"]),
                )
                for r in rows
            ),
            key=lambda row: (row[1], row[0]),
        )
    assert group[True] == group[False]
    _same_ranking(group[True], exact)


async def _copy_rows(org: str, uri: str) -> dict[tuple[str, int], tuple[int, list[float]]]:
    """The copy rows of `uri` in every namespace: by (namespace, version), each one's
    hidden flag and vector."""
    rows = await get_client().query_all(
        "SELECT namespace, doc_version, hidden, CAST(embedding AS Array(Float32)) AS v "
        "FROM loom.chunk_ivf WHERE org = {org:String} AND source_uri = {uri:String}",
        params={"org": org, "uri": uri},
    )
    return {(r["namespace"], int(r["doc_version"])): (int(r["hidden"]), r["v"]) for r in rows}


async def test_a_move_and_a_reflag_copy_the_sources_vectors_bit_for_bit(
    written: _copy_vectors.Written, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move's copy of a document into another namespace and a re-flag of its chunk at a
    new version (`chunk_writes.copy_revision`) write copy rows that hold the source
    chunk's vector bit for bit: the BFloat16 values widen to Float32 exactly, so equal
    floats are equal bits. The moved namespace's scan ranks its copy as its chunks."""
    from server.knowledge.app import chunk_writes
    from server.knowledge.store.chunks import ChunkFlags

    _copy_vectors.copies_written(monkeypatch)
    org, uri, moved = written.org, written.uris[3], f"{NAMESPACE}-moved"
    source = (await _vectors(org))[(uri, 0, VERSION)]
    assert await chunk_writes.copy_revision(
        org,
        NAMESPACE,
        uri,
        revision=0,
        upto_version=VERSION,
        to_namespace=moved,
        to_version=VERSION + 1,
        to_revision=0,
    )
    flags = ChunkFlags(idx=(0,), reason=("white_text",), passage=("p0",), hidden=(1,))
    assert await chunk_writes.copy_revision(
        org,
        NAMESPACE,
        uri,
        revision=0,
        upto_version=VERSION,
        to_namespace=NAMESPACE,
        to_version=VERSION + 2,
        to_revision=0,
        flags=flags,
    )
    held = await _copy_rows(org, uri)
    assert held == {
        (NAMESPACE, VERSION): (0, source),
        (moved, VERSION + 1): (0, source),
        (NAMESPACE, VERSION + 2): (1, source),
    }
    assert (await _vectors(org, moved))[(uri, 0, VERSION + 1)] == source

    gate = _copy_vectors.serving(monkeypatch, org)
    q = await _copy_vectors.past_time_query(
        written, _copy_vectors.text(3, uri), namespace=moved, brute_force=True
    )

    async def ranked() -> list[tuple[str, int, float]]:
        hits = await search.hybrid_search(q, ch=get_client())
        return [(h.source_uri, h.doc_version, h.distance) for h in hits]

    chunks, copied = await _both(gate, ranked)
    assert chunks == [(uri, VERSION + 1, chunks[0][2])] and copied == chunks


async def test_a_fleet_behind_the_gate_reads_the_chunks_and_answers_alike(
    written: _copy_vectors.Written, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mixed-version case. The copy back-fill's walk leaves the namespace's copy
    `ready`; while a replica of an earlier build still beats (the fleet is behind the
    back-fill's gate migration), the gate as it is (`vector_copy_fill.copies_serve`) sends
    every read to the chunks' vectors, and once the fleet is past it, to the copy: the
    scan, the lexical distances and the lookup answer alike either way."""
    from server.auth import machines
    from server.core.vectors.index import state as index_state
    from server.knowledge.app import vector_copy_fill, vector_reuse
    from server.knowledge.domain.vector_index import DOCUMENT_INDEX

    org = written.org
    fleet = {"current": True}

    async def fleet_state(ch: Any, migration: int) -> bool | None:
        return fleet["current"]

    monkeypatch.setattr(machines, "fleet_state", fleet_state)
    monkeypatch.setattr(vector_copy_fill, "settle_ms", lambda: 0)

    async def no_stop(_detail: dict[str, Any]) -> bool:
        return True

    for _ in range(6):
        walked = await vector_copy_fill.walk(
            org,
            NAMESPACE,
            model=written.model,
            cents=None,
            spent=lambda: False,
            before=no_stop,
            actor="test",
        )
        if walked == "ready":
            break
    assert walked == "ready"

    ranked_from_copy: list[int] = []
    unread = copy_repo.ranked

    async def counted(*args: Any, **kw: Any) -> Any:
        ranked_from_copy.append(1)
        return await unread(*args, **kw)

    monkeypatch.setattr(copy_repo, "ranked", counted)
    # Every document, so the page does not end inside a group of chunks at one distance
    # (two texts that differ in one digit of their address): a bare `ORDER BY distance
    # LIMIT` keeps any of them, on either table, and returns them in any order, so each
    # page is compared by distance and then by key.
    q = await _copy_vectors.past_time_query(
        written, _copy_vectors.text(4, written.uris[4]), top_k=len(written.uris)
    )
    hits = [
        search.ChunkHit(
            namespace=NAMESPACE,
            source_uri=uri,
            chunk_idx=0,
            doc_version=VERSION,
            content="",
            tags=[],
            distance=0.0,
        )
        for uri in written.uris
    ]
    answers = {}
    for current in (False, True):
        fleet["current"] = current
        machines._fleet.clear()
        index_state.forget(DOCUMENT_INDEX, org)
        ranked_from_copy.clear()
        assert await vector_copy_fill.copies_serve(org, [NAMESPACE], model=written.model) is current
        scanned = await search.hybrid_search(q, ch=get_client())
        assert bool(ranked_from_copy) is current
        answers[current] = (
            sorted((h.distance, h.source_uri, h.doc_version) for h in scanned),
            await lexical_leg.distances(q, hits, ch=get_client()),
            await vector_reuse._lookup(
                org,
                NAMESPACE,
                _Width(written),
                list(written.digests[:3]),
                list(written.uris),
                [],
                "upsert",
            ),
        )
    assert answers[True] == answers[False] and all(answers[True])


class _Width:
    """The model and width `vector_reuse._lookup` reads of an embedder."""

    def __init__(self, written: _copy_vectors.Written) -> None:
        self.model_name, self.dim = written.model, written.dim
