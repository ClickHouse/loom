"""The `ivf` method of a document namespace, on a real ClickHouse (and Postgres under the
Postgres authority) and through the server: a namespace whose `method` row says `ivf`
has its coded copy completed by the build's turns, run in the test's process; below the
scan threshold it is `ready` as one cluster, and its searches read the whole copy and
return the rows the exact scan returns.

A defect these fail on: a build that leaves a chunk out of the copy, drops a chunk's
label columns, or never writes `ready`; a search of a complete copy that does not read
it, or that returns other rows than the scan; and a status with no `ivf` block, or one
that does not say why the copy is read whole.

`knowledge.vector_search_set` does not write `ivf`, so the test writes the method row
through the state module.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from server.core.vectors.index import domain as vi
from tests.integration import _in_process, _vector_index
from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit, unique_org

NS = "docs"
SUBJECTS = ("otters", "herons", "badgers", "lynxes", "marmots", "ibises", "tapirs", "gannets")
PLACES = ("north ridge", "salt marsh", "birch grove", "tidal flat", "chalk quarry")
QUERIES = ("herons wading in the salt marsh", "a lynx in the birch grove")
# A search may trust the state it read for one cache period.
STATE_READ_S = vi.STATE_CACHE_SECONDS + 15.0
_COPIED = (
    "SELECT source_uri, chunk_idx, cid, set_id, label_set_id, reach_removed "
    "FROM loom.chunk_ivf WHERE org = {org:String} AND namespace = {ns:String} "
    "ORDER BY source_uri, chunk_idx"
)
_CHUNKS = (
    "SELECT source_uri, chunk_idx, label_set_id, reach_removed FROM loom.chunks "
    "WHERE org = {org:String} AND namespace = {ns:String} AND embedding_dim > 0 "
    "AND doc_superseded_at IS NULL ORDER BY source_uri, chunk_idx"
)


def _documents() -> list[dict[str, str]]:
    return [
        {"source_uri": f"doc://{s}/{p.replace(' ', '-')}", "content": f"{s} {s} at the {p}"}
        for s in SUBJECTS
        for p in PLACES
    ]


def _rows(answer: dict[str, Any]) -> set[tuple[str, int]]:
    return {(hit["source_uri"], hit["chunk_idx"]) for hit in answer["results"]}


@pytest.fixture
async def http(control_plane_url: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
        yield c


async def test_an_ivf_namespace_below_the_threshold_reads_its_whole_copy(
    http: httpx.AsyncClient, mint_test_token: Any
) -> None:
    org = unique_org("ivf-one-cluster")
    admin = mint_test_token(org=org, namespaces=[NS], roles=["admin", "writer"], subject="ada")
    headers = {"Authorization": f"Bearer {admin}"}

    async def op(name: str, **body: Any) -> dict[str, Any]:
        sent = {"org": org, "namespace": NS, **body}
        r = await past_rate_limit(lambda: http.post(f"/v1/{name}", json=sent, headers=headers))
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:300]}"
        return r.json()

    async def search(query: str, **over: Any) -> dict[str, Any]:
        asked = {"search_mode": "semantic", "collapse_sections": False, "top_k": 5, **over}
        return await op("knowledge.search", query=query, namespace_scope="this", **asked)

    async with _in_process.stores():
        await _vector_index.set_method(org, NS, vi.IVF)
    added = await op("knowledge.bulk_add", entries=_documents())
    assert len(added["written"]) == len(SUBJECTS) * len(PLACES), added

    async with _in_process.stores() as ch:
        outcomes = await _vector_index.ivf_until_ready(org, NS)
        params = {"org": org, "ns": NS}
        chunks = await ch.query_all(_CHUNKS, params)
        copied = await ch.query_all(_COPIED, params)
    assert outcomes[-1] == vi.READY, outcomes
    # every live chunk that holds a vector, in the fresh tier and set 0, its labels kept
    assert chunks and [{**r, "cid": 0, "set_id": 0} for r in chunks] == copied

    status = await op("knowledge.vector_search_status")
    assert status["method"] == "brute_force", status
    block = status["ivf"]
    assert (block["generation"], block["clusters"], block["phase"]) == (0, None, vi.READY), block
    assert "vector_method_threshold_documents" in block["detail"], block

    for query in QUERIES:

        async def through_clusters(asked: str = query) -> dict[str, Any] | None:
            answer = await search(asked)
            return answer if answer["vector_methods"] == [vi.IVF] else None

        served = await eventually(
            through_clusters, max_wait=STATE_READ_S, interval=1.0, description="an ivf search"
        )
        exact = await search(query, brute_force=True)
        assert served is not None
        assert _rows(served) == _rows(exact) and len(_rows(served)) == 5, query
