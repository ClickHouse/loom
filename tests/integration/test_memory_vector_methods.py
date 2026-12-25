"""`memory.search` through a scope's memory vector graph, on a real ClickHouse and
through the server: a namespace of sixty memories searched by its scan, then through
its graph once the build is ready, on the key axis and off it. The graph's page is the
scan's, the build's recall check passes on both legs, a revised memory serves its live
version alone, as `memory.get` reads it, and a search at a past record time returns
what it returned before the graph served.

A defect these fail on: a search that does not read a ready graph, a page through the
graph that differs from the scan's, a recall check below the floor on either leg or
with a leg unscored, a revised memory served at its old version or with its old text
because its old index row proposed it, a past-time search whose answer moves when the
graph serves or that names the graph, and a statement ClickHouse refuses.

The memories are written through the wire under no `method` row; the row is then
written through the state module and the build's turns run in the test's process, so
the build copies every head. The server reads the row once its state of the org, kept
`STATE_CACHE_SECONDS`, expires.
"""

from __future__ import annotations

import random
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.core.vectors.index import domain as vi
from server.memory.app.vector_index_build import MEMORY
from server.memory.domain.vector_index import MEMORY_INDEX
from tests.integration import _in_process, _vector_index
from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity, past_rate_limit

pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.oldest_clickhouse]

AGENT = "writer"
KEYS = 60
SYLLABLES = ("ka", "lo", "mi", "ren", "tu", "sha", "vor", "pel", "dan", "qui", "zor", "bex")
PLACES = ("harbour", "orchard", "foundry", "library", "market", "quarry")
THINGS = ("ledger", "roster", "lease", "budget", "audit")
# The memories a search of their own text ranks first, and those revised.
QUERIED = (3, 31)
REVISED = tuple(range(0, KEYS, 6))
_OF_NS = "org = {org:String} AND namespace = {ns:String}"
# The heads a search ranks, and the keys the version history holds, which a search at a
# past record time reads.
_HELD = (
    f"SELECT (SELECT count() FROM loom.memory_embeddings FINAL WHERE {_OF_NS} "
    "AND tombstoned_at IS NULL) AS heads, "
    f"(SELECT uniqExact(memory_key) FROM loom.memory_versions WHERE {_OF_NS}) AS versions"
)


def _key(i: int) -> str:
    return f"k-{i:03d}"


def _text(i: int, revision: str = "") -> str:
    """A memory's text, unlike every other's, so the write path judges none a near
    duplicate of another and a search of it ranks its own memory first."""
    rng = random.Random(f"{i}-{revision}")
    words = " ".join("".join(rng.choice(SYLLABLES) for _ in range(3)) for _ in range(8))
    return f"{words}: the {THINGS[i % len(THINGS)]} of the {PLACES[i % len(PLACES)]}"


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "mem-methods")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=60,
    ) as c:
        yield c


class _Memories:
    def __init__(self, http: httpx.AsyncClient, me: dict[str, str]) -> None:
        self.http, self.org, self.ns = http, me["org"], me["namespace"]

    async def op(self, name: str, **body: Any) -> dict[str, Any]:
        sent = {"org": self.org, "namespace": self.ns, "agent": AGENT, **body}
        r = await past_rate_limit(lambda: self.http.post(f"/v1/{name}", json=sent))
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:300]}"
        return dict(r.json())

    async def write(self, texts: dict[str, str]) -> None:
        entries = [{"memory_key": key, "value": text} for key, text in texts.items()]
        out = await self.op("memory.bulk_set", entries=entries)
        assert all(w["version"] for w in out["written"]), out

    async def search(self, query: str, **over: Any) -> dict[str, Any]:
        """A semantic search with no similarity floor and no reranker: a whole page of
        ten, from the standard pool of three pages, whose fact statement of 120 rows asks
        a graph for 960 candidates on the key axis, and 1,000 off it, the ceiling."""
        asked = {"search_mode": "semantic", "top_k": 10, "min_similarity": 0.0, **over}
        asked.update(coverage="full", rerank="none")
        return await self.op("memory.search", query=query, **asked)

    async def held(self) -> bool:
        """Whether every memory is in the rows a search ranks and in the history."""
        async with _in_process.stores() as ch:
            row = await ch.query_one(_HELD, {"org": self.org, "ns": self.ns})
        return int(row["heads"]) == int(row["versions"]) == KEYS


def _methods(answer: dict[str, Any]) -> list[str]:
    """The path that ranked the namespace, from `coverage.legs[].vector`."""
    legs = answer["coverage"]["legs"]
    return [v["method"] for leg in legs for v in leg.get("vector") or [] if not v.get("skipped")]


def _page(answer: dict[str, Any]) -> list[tuple[str, int]]:
    return [(hit["memory_key"], int(hit["version"])) for hit in answer["results"]]


def _similarities(answer: dict[str, Any]) -> dict[str, float]:
    return {hit["memory_key"]: hit["similarity"] for hit in answer["results"]}


async def test_a_graph_serves_the_scans_page_live_versions_and_no_past_time_read(
    client: httpx.AsyncClient, me: dict[str, str]
) -> None:
    ns = _Memories(client, me)
    await ns.write({_key(i): _text(i) for i in range(KEYS)})
    await eventually(ns.held, max_wait=30, interval=0.5, description="every memory held")

    # The scan's pages, before any method row: on the key axis and off it.
    scanned: dict[tuple[int, bool], dict[str, Any]] = {}
    for i in QUERIED:
        for axis in (False, True):
            answer = await ns.search(_text(i), key_axis=axis)
            assert _methods(answer) in (["exact"], ["codes_first"]), answer["coverage"]
            # The pool the graph's candidates are sized from (`search`).
            assert answer["retrieval_work"].get("pool_top_k") == 30, answer["retrieval_work"]
            assert _page(answer)[0][0] == _key(i) and len(answer["results"]) == 10
            scanned[(i, axis)] = answer
    at = datetime.now(UTC)
    past = await ns.search(_text(QUERIED[0]), known_as_of=at.isoformat())
    assert _page(past)[0][0] == _key(QUERIED[0]), past

    model = scanned[(QUERIED[0], False)]["embedding_model"]
    async with _in_process.stores():
        await _vector_index.set_method(ns.org, ns.ns, spec=MEMORY_INDEX)
        state = await _vector_index.build_until_ready(ns.org, ns.ns, model=model, plane=MEMORY)
    assert state.detail["rows"] == 2 * KEYS, state.detail  # a value row and a key row each
    legs = state.detail[vi.RECALL_LEGS]
    assert set(legs) == {"value", "key"}, state.detail
    assert min(legs.values()) >= vi.RECALL_FLOOR, state.detail

    async def served() -> bool:
        return _methods(await ns.search(_text(QUERIED[0]))) == ["hnsw"]

    # The server reads the method row once its cached state of the org expires.
    await eventually(served, max_wait=3 * vi.STATE_CACHE_SECONDS, interval=2.0)
    for (i, axis), exact in scanned.items():
        through = await ns.search(_text(i), key_axis=axis)
        assert _methods(through) == ["hnsw"], through["coverage"]
        assert "vector_index" not in str(through.get("degraded")), through["degraded"]
        assert _page(through) == _page(exact), (i, axis)
        for key, similarity in _similarities(exact).items():
            assert abs(_similarities(through)[key] - similarity) < 1e-5, (i, axis, key)

    # A search at a past record time runs its own statement: the same answer, no graph.
    again = await ns.search(_text(QUERIED[0]), known_as_of=at.isoformat())
    assert _page(again) == _page(past)
    assert "hnsw" not in str(again["coverage"])

    await _revised_serve_their_live_version(ns)


async def _revised_serve_their_live_version(ns: _Memories) -> None:
    """Every revised memory is found by its new text at the version `memory.get` reads,
    with that text, and a search of its old text, which its old index row still
    matches, serves it at that version or not at all."""
    revised = {_key(i): _text(i, "revised") for i in REVISED}
    await ns.write(revised)
    for i in REVISED:
        key, text = _key(i), revised[_key(i)]
        held = await ns.op("memory.get", memory_key=key)
        assert held["value"] == text, held

        async def found(key: str = key, text: str = text, version: int = held["version"]) -> bool:
            top = (await ns.search(text))["results"][0]
            return (top["memory_key"], int(top["version"])) == (key, version)

        await eventually(found, max_wait=30, interval=0.5, description=f"{key} at its version")
        answer = await ns.search(text)
        assert _methods(answer) == ["hnsw"], answer["coverage"]
        assert answer["results"][0]["content_excerpt"].startswith(text)
        old = await ns.search(_text(i))
        assert _methods(old) == ["hnsw"], old["coverage"]
        served = [int(h["version"]) for h in old["results"] if h["memory_key"] == key]
        assert served in ([], [int(held["version"])]), (key, served)
        assert not any(h["content_excerpt"].startswith(_text(i)) for h in old["results"]), key
