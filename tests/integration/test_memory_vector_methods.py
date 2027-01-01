"""`memory.search` through a scope's memory vector graph, on a real ClickHouse and
through the server: a namespace of sixty memories searched by its scan, then through
its graph once the build is ready, on the key axis and off it. The graph's page is the
scan's, the build's recall check passes on both legs, a revised memory serves its live
version alone, as `memory.get` reads it, and a search at a past record time returns
what it returned before the graph served. A namespace of 3,000 memories, whose graph
holds more rows than a read asks for, serves the scan's page through its graph, and
once most of its memories are deleted, a graph page left short falls to the scan. A
namespace whose private and shared scopes `knowledge.vector_search_set` sets apart
serves private searches through the graph its private `hnsw` builds while shared ones
keep the scan their own row names. A namespace of long memories, whose values are also
cut into chunks, serves the scan's page through its chunk graph once that is ready too,
and a long memory set again with other text is ranked by its new chunks, not by the old
text's rows the graph keeps. A namespace whose scopes take `ivf` serves the scan's page
through its coded copy, read as one cluster, and a revised memory is never served at its
old version: not while the copy holds the old version's rows, and not once its build
deletes them by key. With the build's scan threshold at each copy's rows, a namespace of
short and long memories has its memory copy and its chunk copy each trained into
clusters of a band of its own and checked on every leg, a search reads each copy's
clusters with the scan's page, and a memory written then is filed in each copy's fresh
tier under its band.

A defect these fail on: a search that does not read a ready graph, a page through the
graph that differs from the scan's, or one cut by the candidate count, a recall check
below the floor on either leg or with a leg unscored, a revised memory served at its
old version or with its old text because its old index row proposed it, a past-time
search whose answer moves when the graph serves, that names the graph, or whose report
does not say a graph would have served it, a short page of a graph with more candidates
served as it is or with a deleted memory, a memory scope set that writes no row of its
own or that moves the other scope, a refusal of the namespace-wide scope or of `chunks`
that writes, a chunk graph that holds another count of rows than the namespace's
chunks, that a search does not read, whose page differs from the chunk scan's, or that
ranks a revised chunk by the text it replaced; a copy whose build leaves a head out, a
copy read whose page differs from the scan's, a revised memory served at the old version
a copy row of it proposed, a dead row the copy counts wrong or keeps after its delete by
key, a candidate read of the copy that does not select by the org and namespace of its
primary key, a clustered copy that leaves a row in its fresh tier, whose check scores a
leg below the floor or leaves one unscored, or whose read serves another page than the
scan's, a copy row left outside its namespace's band or filed by a write outside it, and
a statement ClickHouse refuses.

At 3,000 memories the scope's rows lie in a few dozen granules of
`loom.memory_embeddings`, and a graph's thousand candidate keys fall in nearly every one
of them: the two reads touch the same granules at this size, so no bound is drawn on
them here.

The memories are written through the wire under no `method` row; the row is then
written through the state module and the build's turns run in the test's process, so
the build copies every head, the `ivf` build into its copy. The server reads the row
once its state of the org, kept `STATE_CACHE_SECONDS`, expires.
"""

from __future__ import annotations

import json
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.core.vectors.index import domain as vi
from server.core.vectors.index import ivf, methods
from server.core.vectors.index import state as index_state
from server.memory.app import vector_ivf_build as memory_ivf_build
from server.memory.app.vector_index_build import MEMORY, MEMORY_CHUNKS
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.memory.store import vector_copy as memory_copy
from server.settings import settings
from tests.integration import _in_process, _op_timing, _vector_index
from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity, past_rate_limit, unique_org

pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.oldest_clickhouse]

AGENT = "writer"
KEYS = 60
SYLLABLES = ("ka", "lo", "mi", "ren", "tu", "sha", "vor", "pel", "dan", "qui", "zor", "bex")
# The large namespace: its memories, written in batches, and those a delete keeps, fewer
# than the 120 rows of a standard search's fact statement.
LARGE, BATCH, KEPT = 3000, 200, 100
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
# The namespace's rows in its coded copy and the clusters that hold them.
_COPIED = (
    "SELECT count() AS n, arraySort(groupUniqArray(cid)) AS cids FROM loom.memory_ivf "
    f"WHERE {_OF_NS}"
)
# The namespace's rows in its chunk copy and the clusters that hold them.
_CHUNKS_COPIED = (
    "SELECT count() AS n, arraySort(groupUniqArray(cid)) AS cids FROM loom.memory_chunk_ivf "
    f"WHERE {_OF_NS}"
)
# One copy row's scope and vector: a candidate read's parameters.
_COPY_ROW = (
    "SELECT toString(scope) AS scope, CAST(embedding AS Array(Float32)) AS v "
    f"FROM loom.memory_ivf WHERE {_OF_NS} LIMIT 1"
)


def _placed(table: str) -> str:
    """The bands the namespace's rows of a copy take, the partitions they lie in and its
    rows in the fresh tier."""
    return (
        "SELECT arraySort(groupUniqArray(band)) AS bands, min(part_key) AS lo, "
        f"max(part_key) AS hi, countIf(cid = 0) AS fresh FROM {table} WHERE {_OF_NS}"
    )


def _key(i: int) -> str:
    """A key with syllables of its own: keys that differ in a digit alone embed at equal
    distances, and the recall check of the `key` leg counts a tie it breaks otherwise as a
    neighbour it missed."""
    rng = random.Random(f"key-{i}")
    return f"k-{i:03d}-" + "-".join(
        "".join(rng.choice(SYLLABLES) for _ in range(3)) for _ in range(3)
    )


def _large_key(i: int) -> str:
    """The large namespace's key: those past `LARGE - KEPT` are kept by its delete."""
    return f"{'kept' if i >= LARGE - KEPT else 'gone'}-{i:04d}"


def _large_text(i: int) -> str:
    """A shared topic gives each memory close neighbours. Its own words distinguish it."""
    topic = random.Random(f"topic-{i % 60}")
    rng = random.Random(f"large-{i}")
    words = " ".join(
        "".join(source.choice(SYLLABLES) for _ in range(3)) for source in [topic] * 6 + [rng] * 10
    )
    return f"{words}: the {THINGS[i % len(THINGS)]} of the {PLACES[i % len(PLACES)]}, entry {i}"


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

    async def write(self, texts: dict[str, str], *, agent: str = AGENT) -> None:
        entries = [{"memory_key": k, "value": text, "labels": []} for k, text in texts.items()]
        out = await self.op("memory.bulk_set", agent=agent, entries=entries)
        assert all(w["version"] for w in out["written"]), out

    async def write_long(self, texts: dict[str, str]) -> None:
        """Each long text through `memory.set`, which cuts it into chunks as well:
        `memory.bulk_set` stores no chunk."""
        for key, text in texts.items():
            out = await self.op("memory.set", memory_key=key, value=text, labels=[])
            assert out["version"], out

    async def search(self, query: str, **over: Any) -> dict[str, Any]:
        """A semantic search without reranking or a floor on current results: a page of
        ten, from the standard pool of three pages, whose fact statement of 120 rows asks
        a graph for the ceiling's 1,000 candidates on either axis."""
        asked = {"search_mode": "semantic", "top_k": 10, **over}
        if "known_as_of" not in asked:
            asked["min_similarity"] = 0.0
        asked.update(coverage="full", rerank="none")
        return await self.op("memory.search", query=query, **asked)

    async def held(self, keys: int = KEYS) -> bool:
        """Whether every memory is in the rows a search ranks and in the history."""
        async with _in_process.stores() as ch:
            row = await ch.query_one(_HELD, {"org": self.org, "ns": self.ns})
        return int(row["heads"]) == int(row["versions"]) == keys

    async def heads(self, keys: int) -> bool:
        """Whether `keys` live heads are left for a search to rank."""
        async with _in_process.stores() as ch:
            row = await ch.query_one(_HELD, {"org": self.org, "ns": self.ns})
        return int(row["heads"]) == keys


def _methods(answer: dict[str, Any]) -> list[str]:
    """The path that ranked the namespace, from `coverage.legs[].vector`."""
    legs = answer["coverage"]["legs"]
    return [v["method"] for leg in legs for v in leg.get("vector") or [] if not v.get("skipped")]


def _page(answer: dict[str, Any]) -> list[tuple[str, int]]:
    return [(hit["memory_key"], int(hit["version"])) for hit in answer["results"]]


def _similarities(answer: dict[str, Any]) -> dict[str, float]:
    return {hit["memory_key"]: hit["similarity"] for hit in answer["results"]}


def _legs(answer: dict[str, Any]) -> list[dict[str, Any]]:
    """Each fact statement's plan as coverage names it, skipped or not."""
    return [v for leg in answer["coverage"]["legs"] for v in leg.get("vector") or []]


async def test_a_first_graph_below_the_recall_floor_leaves_the_scan_serving(
    client: httpx.AsyncClient, me: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ns = _Memories(client, me)
    await ns.write({_key(i): _text(i) for i in range(KEYS)})
    await eventually(ns.held, max_wait=30, interval=0.5, description="every memory held")
    query = _text(QUERIED[0])
    scan = await ns.search(query)
    assert _methods(scan) in (["exact"], ["codes_first"]) and len(_page(scan)) == 10
    async with _in_process.stores():
        await _vector_index.set_method(ns.org, ns.ns, spec=MEMORY_INDEX)
        # Reject even a perfect graph. Search still uses the ordinary floor.
        with monkeypatch.context() as patch:
            patch.setattr(vi, "RECALL_FLOOR", 1.01)
            failed = await _vector_index.build_until(
                ns.org,
                ns.ns,
                model=scan["embedding_model"],
                plane=MEMORY,
                scope="private",
                done=lambda state: state.build == vi.FAILED,
            )
    assert failed.detail["reason"] == vi.RECALL_CHECK_FAILED, failed.detail
    assert failed.serving_graph() is None

    async def fallback() -> dict[str, Any]:
        # Wait for the server to see the configured method so a cached
        # default cannot pass as the fallback.
        answer = await ns.search(query)
        return answer if any(leg.get("skipped") for leg in _legs(answer)) else {}

    answer = await eventually(fallback, max_wait=3 * vi.STATE_CACHE_SECONDS, interval=2.0)
    (leg,) = _legs(answer)
    assert leg["method"] in ("exact", "codes_first") and leg["skipped"] == vi.SKIP_BUILDING
    assert _page(answer) == _page(scan)
    assert _similarities(answer) == pytest.approx(_similarities(scan), abs=1e-5)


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
    assert [v.get("skipped") for v in _legs(past)] == [None], past["coverage"]

    model = scanned[(QUERIED[0], False)]["embedding_model"]
    async with _in_process.stores():
        await _vector_index.set_method(ns.org, ns.ns, spec=MEMORY_INDEX)
        state = await _vector_index.build_until_ready(
            ns.org, ns.ns, model=model, plane=MEMORY, scope="private"
        )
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
    (plan,) = _legs(again)
    assert plan["method"] in ("exact", "codes_first"), plan
    assert plan["skipped"] == vi.SKIP_VERSION_RESOLVED, plan

    await _revised_serve_their_live_version(ns)


async def _revised_serve_their_live_version(
    ns: _Memories, method: str = vi.HNSW, *, kept: Callable[[], Awaitable[None]] | None = None
) -> None:
    """Every revised memory is found by its new text at the version `memory.get` reads,
    with that text, and a search of its old text, which its old index row still
    matches, serves it at that version or not at all: each through `method`. `kept`
    runs after the write: the index's upkeep a case waits for."""
    revised = {_key(i): _text(i, "revised") for i in REVISED}
    await ns.write(revised)
    if kept is not None:
        await kept()
    for i in REVISED:
        key, text = _key(i), revised[_key(i)]
        held = await ns.op("memory.get", memory_key=key)
        assert held["value"] == text, held

        async def found(key: str = key, text: str = text, version: int = held["version"]) -> bool:
            top = (await ns.search(text))["results"][0]
            return (top["memory_key"], int(top["version"])) == (key, version)

        await eventually(found, max_wait=30, interval=0.5, description=f"{key} at its version")
        answer = await ns.search(text)
        assert _methods(answer) == [method], answer["coverage"]
        # The excerpt starts with the stored JSON string and can include a key hint.
        assert answer["results"][0]["content_excerpt"].startswith(json.dumps(text))
        await _old_text_serves_the_live_version(ns, i, method, int(held["version"]))


async def _old_text_serves_the_live_version(
    ns: _Memories, i: int, method: str, version: int
) -> None:
    """A search of memory `i`'s text before its revision, through `method`, serves it at
    its live `version` or not at all, and never with the old text."""
    old = await ns.search(_text(i))
    assert _methods(old) == [method], old["coverage"]
    served = [int(h["version"]) for h in old["results"] if h["memory_key"] == _key(i)]
    assert served in ([], [version]), (_key(i), served)
    assert all(_text(i) not in h["content_excerpt"] for h in old["results"]), _key(i)


async def test_an_ivf_scope_serves_the_scans_page_and_no_replaced_version(
    client: httpx.AsyncClient, me: dict[str, str]
) -> None:
    """Sixty memories are below the scan threshold: the `ivf` build copies a value row
    and a key row of each into the fresh tier and serves the copy as one cluster, whose
    page is the scan's. A revision leaves the old versions' rows in the copy, dead,
    until the build deletes them by key; a search of an old text serves its memory at the
    live version alone, before the delete and after it. The copy's candidate read selects
    the namespace's rows by the org and namespace of its primary key."""
    ns = _Memories(client, me)
    await ns.write({_key(i): _text(i) for i in range(KEYS)})
    await eventually(ns.held, max_wait=30, interval=0.5, description="every memory held")
    scanned = {i: await ns.search(_text(i)) for i in QUERIED}
    for i, answer in scanned.items():
        assert _methods(answer) in (["exact"], ["codes_first"]), answer["coverage"]
        assert _page(answer)[0][0] == _key(i) and len(answer["results"]) == 10

    model = scanned[QUERIED[0]]["embedding_model"]
    params = {"org": ns.org, "ns": ns.ns}
    async with _in_process.stores() as ch:
        await _vector_index.set_method(ns.org, ns.ns, vi.IVF, spec=MEMORY_INDEX)
        await _vector_index.memory_ivf_until_ready(ns.org, ns.ns)
        copied = await ch.query_one(_COPIED, params)
    assert (int(copied["n"]), list(copied["cids"])) == (2 * KEYS, [0]), copied

    async def served() -> bool:
        return _methods(await ns.search(_text(QUERIED[0]))) == [vi.IVF]

    # The server reads the method and build rows once its cached state of the org expires.
    await eventually(served, max_wait=3 * vi.STATE_CACHE_SECONDS, interval=2.0)
    for i, exact in scanned.items():
        through = await ns.search(_text(i))
        assert _methods(through) == [vi.IVF], through["coverage"]
        assert _page(through) == _page(exact), i
        assert _similarities(through) == pytest.approx(_similarities(exact), abs=1e-5)

    async def audited(want: dict[str, int]) -> dict[str, int] | None:
        async with _in_process.stores():
            await _vector_index.memory_ivf_audited(ns.org, ns.ns)
            held = await memory_copy.counts(memory_copy.FACTS, ns.org, ns.ns, model=model)
        return held if held == want else None

    async def kept() -> None:
        # The audit copies a revised head a write left out; the old versions' value and
        # key rows stay, dead, below their share of the copy.
        dead = {"n": 2 * (KEYS + len(REVISED)), "dead": 2 * len(REVISED)}
        await eventually(lambda: audited(dead), max_wait=30, interval=1.0, description="audited")

    await _revised_serve_their_live_version(ns, vi.IVF, kept=kept)

    async with _in_process.stores():
        assert await _vector_index.memory_dead_deleted(ns.org, ns.ns) == len(REVISED)
        # Each delete is applied before it returns.
        held = await memory_copy.counts(memory_copy.FACTS, ns.org, ns.ns, model=model)
    assert held == {"n": 2 * KEYS, "dead": 0}, held
    for i in REVISED:
        live = await ns.op("memory.get", memory_key=_key(i))
        await _old_text_serves_the_live_version(ns, i, vi.IVF, int(live["version"]))

    async with _in_process.stores() as ch:
        row = await ch.query_one(_COPY_ROW, params)
        sql = f"EXPLAIN indexes = 1 {memory_copy.FACT_CANDIDATES}"
        asked = {**params, "model": model, "scope": row["scope"], "q": list(row["v"])}
        plan = await ch.query_all(sql, {**asked, "cids": [0], "c": 10})
    lines = [str(next(iter(r.values()))).strip(" │└─") for r in plan]
    at = lines.index("Keys:", lines.index("PrimaryKey"))
    condition = next(line for line in lines[at:] if line.startswith("Condition:"))
    assert lines[at + 1 : at + 3] == ["org", "namespace"], lines
    assert "(org in [" in condition and "(namespace in [" in condition, condition


async def _vector_set(ns: _Memories, **body: Any) -> httpx.Response:
    sent = {"org": ns.org, "namespace": ns.ns, "vector_class": "memory", **body}
    return await past_rate_limit(lambda: ns.http.post("/v1/knowledge.vector_search_set", json=sent))


def _scopes(answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The status rows of the memory class in a set's or a status's answer, by scope."""
    (block,) = [c for c in answer["classes"] if c["vector_class"] == "memory"]
    return {s["scope"]: s for s in block["scopes"]}


async def _slots(ns: _Memories) -> dict[str, str]:
    """The namespace's memory state rows, read now: each slot's value."""
    async with _in_process.stores():
        values = await index_state.fresh_slot_values(MEMORY_INDEX, ns.org)
    return {slot: value for (namespace, slot), value in values.items() if namespace == ns.ns}


async def test_the_private_and_shared_scopes_take_a_method_each(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """`hnsw` on the private scope builds that scope's graph under its own rows, which
    private searches read once it is ready, while the shared scope's `exact` keeps shared
    searches on the scan; the status lists both scopes and the chunks, which follow them
    and take no set. Moving the private scope off `hnsw` writes its own row alone."""
    org, name = unique_org("mem-scopes"), "mem-scopes"
    token = mint_test_token(
        org=org, namespaces=["*"], roles=["admin", "writer"], subject="mem-scopes@loom.test"
    )
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=60
    ) as http:
        ns = _Memories(http, {"org": org, "namespace": name})
        await ns.write({_key(i): _text(i) for i in range(KEYS)})
        await eventually(ns.held, max_wait=30, interval=0.5, description="every memory held")
        for i in QUERIED:
            await ns.op("memory.promote", memory_key=_key(i), rationale="test")

        async def shared_held() -> bool:
            top = (await ns.search(_text(QUERIED[0]), scope="shared"))["results"]
            return bool(top) and top[0]["memory_key"] == _key(QUERIED[0])

        await eventually(shared_held, max_wait=30, interval=0.5, description="the shared rows")

        for body, reason in (
            ({"method": "hnsw"}, "invalid_scope"),
            ({"method": "exact", "scope": "chunks"}, "scope_not_settable"),
        ):
            for dry_run in (True, False):
                refused = await _vector_set(ns, dry_run=dry_run, **body)
                assert refused.status_code == 422, refused.text[:300]
                assert refused.json()["detail"]["reason"] == reason, refused.text[:300]
        assert await _slots(ns) == {}

        dry = await _vector_set(ns, method="hnsw", scope="private", dry_run=True)
        assert dry.status_code == 200 and dry.json()["changed"] is False, dry.text[:300]
        assert dry.json()["dry_run"]["memory_bytes"] > 0, dry.text[:300]
        assert await _slots(ns) == {}
        answer: dict[str, Any] = {}
        for scope, method in (("private", "hnsw"), ("shared", "exact")):
            r = await _vector_set(ns, method=method, scope=scope)
            assert r.status_code == 200 and r.json()["changed"] is True, r.text[:300]
            answer = r.json()
        # Each set writes its own scope's rows alone: the private scope's reset and queued
        # build before its method row, the shared scope's move off its scan where that is not
        # `exact`, and no namespace-wide row.
        slots = await _slots(ns)
        assert slots["method/memory/private"] == vi.HNSW, slots
        assert slots["build/memory/private"] == vi.QUEUED, slots
        assert slots["method/memory/shared"] == "exact", slots
        moves = _scopes(dry.json())["shared"]["configured"] != "exact"
        assert slots.get("build/memory/shared") == (vi.QUEUED if moves else None), slots
        assert not {vi.METHOD, vi.BUILD} & set(slots), slots

        # The set's answer reads the state its write left.
        scopes = _scopes(answer)
        assert list(scopes) == ["private", "shared", "chunks"], scopes
        assert (scopes["private"]["configured"], scopes["private"]["phase"]) == (
            "hnsw",
            vi.QUEUED,
        )
        assert (scopes["shared"]["configured"], scopes["shared"]["serving"]) == ("exact", "exact")
        # The chunk graph follows the private scope's `hnsw`: the set turns the chunk
        # method to `hnsw`, so it writes the chunk graph's reset too, and the chunk scan
        # serves until that graph is built.
        chunks = scopes["chunks"]
        assert chunks["configured"] == "hnsw" and chunks["serving"] in ("exact", "codes_first")
        assert chunks["reason"] in ("not_built", "building"), chunks

        model = (await ns.search(_text(QUERIED[0])))["embedding_model"]
        async with _in_process.stores():
            await _vector_index.build_until_ready(
                ns.org, ns.ns, model=model, plane=MEMORY, scope="private"
            )

        async def served() -> bool:
            return _methods(await ns.search(_text(QUERIED[0]))) == ["hnsw"]

        await eventually(served, max_wait=3 * vi.STATE_CACHE_SECONDS, interval=2.0)
        for i in QUERIED:
            private = await ns.search(_text(i))
            assert _methods(private) == ["hnsw"] and _page(private)[0][0] == _key(i)
            shared = await ns.search(_text(i), scope="shared")
            (plan,) = _legs(shared)
            assert plan["method"] in ("exact", "codes_first") and not plan.get("skipped"), plan
            assert _page(shared)[0][0] == _key(i), shared["results"]

        async def ready() -> bool:
            sent = {"org": ns.org, "namespace": ns.ns, "vector_class": "memory"}
            r = await past_rate_limit(
                lambda: ns.http.post("/v1/knowledge.vector_search_status", json=sent)
            )
            private = _scopes(r.json())["private"]
            return (private["serving"], private["phase"]) == ("hnsw", vi.READY)

        await eventually(ready, max_wait=3 * vi.STATE_CACHE_SECONDS, interval=2.0)

        r = await _vector_set(ns, method="codes_first", scope="private")
        assert r.status_code == 200 and r.json()["changed"] is True, r.text[:300]
        slots = await _slots(ns)
        assert slots["method/memory/private"] == "codes_first", slots
        assert slots["method/memory/shared"] == "exact" and vi.METHOD not in slots, slots


@pytest.fixture
async def large(
    control_plane_url: str, mint_test_token: Any
) -> AsyncIterator[tuple[httpx.AsyncClient, dict[str, str]]]:
    """A fresh namespace whose admin can clear each batch after the graph serves."""
    me = {"org": unique_org("mem-methods-large"), "namespace": "mem-methods-large"}
    token = mint_test_token(
        org=me["org"],
        namespaces=[me["namespace"]],
        roles=["admin"],
        subject="mem-methods-large@loom.test",
        ttl_seconds=3600,
    )
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=300
    ) as c:
        yield c, me


@pytest.mark.slow
async def test_a_graph_of_more_rows_than_a_read_asks_for_serves_the_scans_page(
    large: tuple[httpx.AsyncClient, dict[str, str]],
) -> None:
    """A standard search's statement of 120 rows asks the graph for the ceiling's 1,000
    candidates out of 6,000 rows: its page is the scan's. Once all but a hundred memories
    are deleted, the graph's candidates hold too few live heads to fill the statement,
    and its page is read again by the scan, named `filtered`, with no deleted memory."""
    ns = _Memories(*large)
    # Each clear checks the versions of the rows it removes. Keep it to one
    # batch and leave the retained writer's rows in the same graph.
    removed = LARGE - KEPT
    batches: dict[str, int] = {}
    for start in range(0, removed, BATCH):
        writer = f"batch-{start}"
        records = {_large_key(i): _large_text(i) for i in range(start, min(start + BATCH, removed))}
        await ns.write(records, agent=writer)
        batches[writer] = len(records)
    await ns.write({_large_key(i): _large_text(i) for i in range(removed, LARGE)})
    await eventually(
        lambda: ns.held(LARGE), max_wait=60, interval=1.0, description="every memory held"
    )
    queried = (7, 1501, LARGE - KEPT // 2)
    scanned = {i: await ns.search(_large_text(i), agent="*") for i in queried}
    for i, answer in scanned.items():
        assert _methods(answer) in (["exact"], ["codes_first"]), answer["coverage"]
        assert _page(answer)[0][0] == _large_key(i) and len(answer["results"]) == 10

    model = scanned[queried[0]]["embedding_model"]
    async with _in_process.stores():
        await _vector_index.set_method(ns.org, ns.ns, spec=MEMORY_INDEX)
        state = await _vector_index.build_until_ready(
            ns.org, ns.ns, model=model, plane=MEMORY, scope="private"
        )
    # A value row and a key row each: six times the candidates a read asks for.
    assert state.detail["rows"] == 2 * LARGE, state.detail

    async def served() -> bool:
        return _methods(await ns.search(_large_text(queried[0]), agent="*")) == ["hnsw"]

    await eventually(served, max_wait=3 * vi.STATE_CACHE_SECONDS, interval=2.0)
    for i, exact in scanned.items():
        through = await ns.search(_large_text(i), agent="*")
        assert _methods(through) == ["hnsw"], through["coverage"]
        page, scan_page = _page(through), _page(exact)
        assert page[0] == scan_page[0], i
        # The graph's candidates may leave out a row its recall missed, and no more.
        assert len(set(page) & set(scan_page)) >= 9, (i, page, scan_page)
        for key, similarity in _similarities(through).items():
            if key in _similarities(exact):
                assert abs(_similarities(exact)[key] - similarity) < 1e-5, (i, key)

    for writer, count in batches.items():
        cleared = await ns.op("memory.clear", agent=writer, confirm_subject=writer)
        assert cleared["rows_affected"]["loom.memory"] == count, cleared
    await eventually(
        lambda: ns.heads(KEPT), max_wait=60, interval=1.0, description="the deletes applied"
    )
    async with _in_process.stores():
        verified = await _vector_index.build_until_ready(
            ns.org, ns.ns, model=model, plane=MEMORY, scope="private"
        )
    assert verified.detail["rows"] == 2 * LARGE, verified.detail
    kept = queried[-1]

    async def fell() -> dict[str, Any]:
        # Every agent's rows: no filter is counted, so the graph is read and its page
        # alone decides.
        answer = await ns.search(_large_text(kept), agent="*")
        return answer if _legs(answer) and _legs(answer)[0].get("skipped") else {}

    answer = await eventually(fell, max_wait=60, interval=1.0, description="the short page")
    (plan,) = _legs(answer)
    assert plan["method"] in ("exact", "codes_first") and plan["skipped"] == vi.SKIP_FILTERED
    assert "vector_index" not in str(answer.get("degraded")), answer["degraded"]
    assert _page(answer)[0][0] == _large_key(kept) and len(answer["results"]) == 10
    assert all(key.startswith("kept-") for key, _ in _page(answer)), _page(answer)


# The long memories: each value runs well past the excerpt `memory.set` embeds, so it is
# also cut into chunks, and a search of a passage deep in one finds it by its chunks.
LONG = 6
QUERIED_LONG = (1, 4)
# The syllables of a revised long memory: none of `SYLLABLES`.
OTHER_SYLLABLES = ("bo", "fi", "gu", "hy", "jat", "nox", "wim", "yul")
_CHUNKS = (
    "SELECT count() AS n FROM loom.memory_chunks FINAL WHERE org = {org:String} "
    "AND namespace = {ns:String} AND tombstoned_at IS NULL AND embedding_dim > 0"
)
# The chunk index rows of one session of the namespace whose key no live chunk row holds.
_DEAD_OF_SESSION = (
    f"SELECT count() AS n FROM loom.memory_chunk_vectors WHERE {_OF_NS} "
    "AND session_id = {sid:String} AND (chunk_index, content_sha256) NOT IN "
    f"(SELECT chunk_index, content_sha256 FROM loom.memory_chunks FINAL WHERE {_OF_NS} "
    "AND session_id = {sid:String} AND tombstoned_at IS NULL)"
)


def _long_key(i: int) -> str:
    return f"note-{i}"


def _long_text(i: int) -> str:
    """Thirty sentences unlike every other memory's, about 2,500 characters."""
    rng = random.Random(f"long-{i}")
    return " ".join(
        " ".join("".join(rng.choice(SYLLABLES) for _ in range(3)) for _ in range(9))
        + f", part {n} of the {PLACES[i % len(PLACES)]} note."
        for n in range(30)
    )


def _passage(i: int) -> str:
    """A passage of a long memory past the excerpt its fact row embeds."""
    return _long_text(i)[1600:2000]


def _revised_text(i: int) -> str:
    """Another long text for a memory, of syllables no first text holds: far from every
    passage of those."""
    rng = random.Random(f"revised-{i}")
    return " ".join(
        " ".join("".join(rng.choice(OTHER_SYLLABLES) for _ in range(3)) for _ in range(9))
        + f", line {n} of the revision."
        for n in range(30)
    )


async def _chunk_graphs_ready(ns: _Memories) -> dict[int, dict[str, Any]]:
    """The long memories written and their chunks held, then the namespace's memory and
    chunk graphs ready: the scan's answer to a passage of each memory of `QUERIED_LONG`,
    taken before, which ranks that memory first."""
    await ns.write_long({_long_key(i): _long_text(i) for i in range(LONG)})
    await eventually(
        lambda: ns.held(LONG), max_wait=30, interval=0.5, description="every memory held"
    )
    await eventually(
        lambda: _chunks(ns), max_wait=30, interval=0.5, description="the chunks written"
    )
    scanned = {i: await ns.search(_passage(i)) for i in QUERIED_LONG}
    for i, answer in scanned.items():
        assert _page(answer)[0][0] == _long_key(i), answer["results"]

    model = scanned[QUERIED_LONG[0]]["embedding_model"]
    async with _in_process.stores():
        await _vector_index.set_method(ns.org, ns.ns, spec=MEMORY_INDEX)
        await _vector_index.build_until_ready(
            ns.org, ns.ns, model=model, plane=MEMORY, scope="private"
        )
        state = await _vector_index.build_until_ready(
            ns.org, ns.ns, model=model, plane=MEMORY_CHUNKS
        )
    assert state.detail["rows"] == await _chunks(ns), state.detail
    return scanned


async def _chunks(ns: _Memories) -> int:
    """The namespace's live chunks."""
    async with _in_process.stores() as ch:
        row = await ch.query_one(_CHUNKS, {"org": ns.org, "ns": ns.ns})
    return int(row["n"])


async def _through_chunk_graph(
    ns: _Memories, ch_client: Any, query: str, table: str = MEMORY_CHUNK_INDEX.index_table
) -> dict[str, Any] | None:
    """The search's answer once it read the namespace's chunk graph, or the chunk copy
    `table` names; None before. The server reads the method and the chunk build once its
    cached state expires."""
    body = {
        "org": ns.org,
        "namespace": ns.ns,
        "agent": AGENT,
        "query": query,
        "search_mode": "semantic",
        "top_k": 10,
        "min_similarity": 0.0,
        "coverage": "full",
        "rerank": "none",
    }
    r = await past_rate_limit(lambda: ns.http.post("/v1/memory.search", json=body))
    assert r.status_code == 200, r.text[:300]
    rid = r.headers["X-Request-Id"]
    ran = _op_timing.statements_by_call(ch_client, "memory.search", [rid])[rid]
    read = _op_timing.count(ran, "Select", table)
    return dict(r.json()) if read else None


async def test_a_chunk_graph_serves_the_scans_chunk_page(
    client: httpx.AsyncClient, me: dict[str, str], ch_client: Any
) -> None:
    """The chunk index holds a row per chunk, and a search of a passage deep in a long
    memory reads the namespace's chunk graph once it is ready: its page is the scan's."""
    ns = _Memories(client, me)
    scanned = await _chunk_graphs_ready(ns)
    for i, exact in scanned.items():
        answer = await eventually(
            lambda i=i: _through_chunk_graph(ns, ch_client, _passage(i)),
            max_wait=3 * vi.STATE_CACHE_SECONDS,
            interval=2.0,
            description=f"note {i} through the chunk graph",
        )
        assert _page(answer) == _page(exact), (i, _page(answer), _page(exact))
        assert "index_fallback" not in str(answer.get("degraded")), answer["degraded"]


async def test_a_long_memory_set_again_is_ranked_by_its_new_chunks(
    client: httpx.AsyncClient, me: dict[str, str], ch_client: Any
) -> None:
    """A long memory set again with other text, its chunks at the same indexes under the
    same session: a search of the new text finds the memory through the graph, and the
    graph keeps the old text's rows until its audit, each a chunk key no live row holds.
    The case merges no part of `loom.memory_chunks`, whose partitions every test's chunks
    share: that stage 1 then ranks the new chunks by their own text is checked over
    merged parts in `tests/unit/test_memory_chunk_vector_store.py`."""
    ns = _Memories(client, me)
    await _chunk_graphs_ready(ns)
    i = QUERIED_LONG[0]
    await ns.write_long({_long_key(i): _revised_text(i)})
    revised = _revised_text(i)[1600:2000]
    answer = await eventually(
        lambda: _through_chunk_graph(ns, ch_client, revised),
        max_wait=3 * vi.STATE_CACHE_SECONDS,
        interval=2.0,
        description="the revised note through the chunk graph",
    )
    assert _page(answer)[0][0] == _long_key(i), answer["results"]
    async with _in_process.stores() as ch:
        dead = await ch.query_one(
            _DEAD_OF_SESSION,
            {"org": ns.org, "ns": ns.ns, "sid": f"memory.set:{_long_key(i)}"},
        )
    assert int(dead["n"]) > 0, "the graph holds no row of the old text"


async def _chunks_settled(ns: _Memories) -> int:
    """The namespace's live chunks, once two reads a second apart count the same."""
    seen: list[int] = []

    async def settled() -> int:
        seen.append(await _chunks(ns))
        return seen[-1] if len(seen) > 1 and seen[-1] == seen[-2] else 0

    return await eventually(settled, max_wait=30, interval=1.0, description="the chunks written")


async def test_a_clustered_ivf_scope_serves_the_scans_pages_through_both_copies(
    client: httpx.AsyncClient,
    me: dict[str, str],
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sixty short memories and six long ones, whose values are also cut into chunks, in
    a scope set to `ivf`, with the build's scan threshold at each copy's rows: each copy
    takes a band at its training and is trained into three clusters, its rows moved into
    them in the band's partitions and its recall checked on each leg, every cluster
    probed, before its `generation` row serves. A search of a memory's text then reads
    the memory copy's clusters, and a search of a passage the chunk copy's, each with the
    scan's page. A long memory written then is filed in the fresh tier of each copy under
    the copy's band."""
    ns = _Memories(client, me)
    memories = KEYS + LONG
    await ns.write({_key(i): _text(i) for i in range(KEYS)})
    await ns.write_long({_long_key(i): _long_text(i) for i in range(LONG)})
    await eventually(
        lambda: ns.held(memories), max_wait=30, interval=0.5, description="every memory held"
    )
    chunks = await _chunks_settled(ns)
    scanned = {i: await ns.search(_text(i)) for i in QUERIED}
    passages = {i: await ns.search(_passage(i)) for i in QUERIED_LONG}
    for i, answer in scanned.items():
        assert _methods(answer) in (["exact"], ["codes_first"]), answer["coverage"]
        assert _page(answer)[0][0] == _key(i), answer["results"]
    for i, answer in passages.items():
        assert _page(answer)[0][0] == _long_key(i), answer["results"]

    params = {"org": ns.org, "ns": ns.ns}
    copies = (
        (memory_ivf_build.FACTS, 2 * memories, _COPIED),
        (memory_ivf_build.CHUNKS, chunks, _CHUNKS_COPIED),
    )
    bands: dict[str, int] = {}
    async with _in_process.stores() as ch:
        await _vector_index.set_method(ns.org, ns.ns, vi.IVF, spec=MEMORY_INDEX)
        for kind, rows, copied_sql in copies:
            # Past the threshold, in three clusters whose rows a read probes whole.
            monkeypatch.setattr(settings, "vector_method_threshold_memory", rows)
            monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", max(1, rows // 3))
            await _vector_index.memory_ivf_until_ready(ns.org, ns.ns, kind=kind)
            state = await index_state.copy_state(kind.spec, ns.org, ns.ns)
            copied = await ch.query_one(copied_sql, params)
            generation, band = [
                await index_state.read_slots(kind.spec, [slot], org=ns.org, namespace=ns.ns)
                for slot in (kind.generation_slot, kind.band_slot)
            ]
            assert int(copied["n"]) == rows, (kind.table_name, copied)
            assert 0 not in copied["cids"] and len(copied["cids"]) > 1, copied
            assert set(state.detail["recall"]) == set(kind.legs), state.detail
            assert min(state.detail["recall"].values()) >= vi.RECALL_FLOOR_METHOD, state.detail
            assert methods.generation_of(str(generation[0]["value"])) == state.detail["generation"]
            # Every row in the partitions of a band past the shared buckets.
            first = bands[kind.table_name] = int(band[0]["value"])
            placed = await ch.query_one(_placed(kind.copy.table), params)
            assert first >= ivf.SHARED_BUCKETS and list(placed["bands"]) == [first], placed
            assert first <= int(placed["lo"]) <= int(placed["hi"]) < first + ivf.BAND_PARTITIONS

    async def served() -> bool:
        return _methods(await ns.search(_text(QUERIED[0]))) == [vi.IVF]

    await eventually(served, max_wait=3 * vi.STATE_CACHE_SECONDS, interval=2.0)
    for i, exact in scanned.items():
        through = await ns.search(_text(i))
        assert _methods(through) == [vi.IVF], through["coverage"]
        assert _page(through) == _page(exact), i
        assert _similarities(through) == pytest.approx(_similarities(exact), abs=1e-5)
    for i, exact in passages.items():
        answer = await eventually(
            lambda i=i: _through_chunk_graph(
                ns, ch_client, _passage(i), memory_copy.CHUNK_COPY_TABLE
            ),
            max_wait=3 * vi.STATE_CACHE_SECONDS,
            interval=2.0,
            description=f"note {i} through the chunk copy",
        )
        assert _page(answer) == _page(exact), (i, _page(answer), _page(exact))
        assert "index_fallback" not in str(answer.get("degraded")), answer["degraded"]

    # The server reads the `band` rows with the `build` rows that serve.
    await ns.write_long({_long_key(LONG): _long_text(LONG)})

    async def filed() -> dict[str, dict[str, Any]] | None:
        async with _in_process.stores() as ch:
            found = {
                kind.table_name: await ch.query_one(_placed(kind.copy.table), params)
                for kind, _rows, _sql in copies
            }
        return found if all(int(r["fresh"]) for r in found.values()) else None

    found = await eventually(filed, max_wait=30, interval=1.0, description="the copy rows written")
    for table, placed in found.items():
        assert list(placed["bands"]) == [bands[table]], (table, placed)
        assert int(placed["lo"]) == bands[table], (table, placed)
