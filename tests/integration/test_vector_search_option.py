"""`knowledge.vector_search_set` and `knowledge.vector_search_status`, on a real
ClickHouse and through the server: a namespace set to `hnsw` gets an index built from
the documents it holds, searches rank through it and return the rows brute force
returns, and a namespace set back to `brute_force` is ranked by the class's scan and
loses its partition.

A defect these fail on: a set that writes no method row, a build that finds nothing to
do after the set, a status that says a graph serves while searches scan, a dry run that
writes or answers no figure, a refusal that writes, a `brute_force` set that leaves
searches on the index or does not name the scan it resolved to, and a partition left
behind once the method is off.

The deployment's minimum chunk count is lowered for the test and cleared after it; the
build's turns run in the test's process.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from server.core.ch import get_client
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import vector_index_build as build
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from tests.integration import _in_process, _vector_index
from tests.integration._eventually import eventually, overrides_adopted
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.oldest_clickhouse

NS = "docs"
MIN_CHUNKS = "knowledge_vector_index_min_chunks"
SUBJECTS = ("otters", "herons", "badgers", "lynxes", "marmots", "ibises", "tapirs", "gannets")
PLACES = ("north ridge", "salt marsh", "birch grove", "tidal flat", "chalk quarry")
# A search may trust the state it read for one cache period.
STATE_READ_S = vi.STATE_CACHE_SECONDS + 15.0


def _text(subject: str, place: str) -> str:
    """A document's text: its subject's five documents are the nearest to it by far."""
    return f"{subject} {subject} {subject} {subject} at the {place}"


def _documents() -> list[dict[str, str]]:
    return [
        {"source_uri": f"doc://{s}/{p.replace(' ', '-')}", "content": _text(s, p)}
        for s in SUBJECTS
        for p in PLACES
    ]


def _whole(status: dict[str, Any], cls: str = "documents") -> dict[str, Any]:
    """The whole-namespace scope of a class in a status answer; {} when it lists none."""
    (block,) = [c for c in status["classes"] if c["vector_class"] == cls]
    return next((s for s in block["scopes"] if s["scope"] == ""), {})


def _rows(answer: dict[str, Any]) -> set[tuple[str, int]]:
    return {(hit["source_uri"], hit["chunk_idx"]) for hit in answer["results"]}


class _Namespace:
    def __init__(self, http: httpx.AsyncClient, label: str, mint: Any) -> None:
        self.http, self.org = http, unique_org(label)
        admin = mint(org=self.org, namespaces=[NS], roles=["admin", "writer"], subject="ada")
        self.headers = {"Authorization": f"Bearer {admin}"}

    async def post(self, name: str, **body: Any) -> httpx.Response:
        sent = {"org": self.org, "namespace": NS, **body}
        return await past_rate_limit(
            lambda: self.http.post(f"/v1/{name}", json=sent, headers=self.headers)
        )

    async def op(self, name: str, **body: Any) -> dict[str, Any]:
        r = await self.post(name, **body)
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:300]}"
        return r.json()

    async def search(self, query: str, **over: Any) -> dict[str, Any]:
        asked = {"search_mode": "semantic", "collapse_sections": False, "top_k": 5, **over}
        return await self.op("knowledge.search", query=query, namespace_scope="this", **asked)

    async def ranked_by(self, query: str, method: str) -> dict[str, Any]:
        """The search, once the process that answers has read the namespace's state."""

        async def answered() -> dict[str, Any] | None:
            answer = await self.search(query)
            return answer if answer["vector_methods"] == [method] else None

        return await eventually(
            answered, max_wait=STATE_READ_S, interval=1.0, description=f"a search by {method}"
        )


@pytest.fixture
async def http(control_plane_url: str) -> AsyncIterator[httpx.AsyncClient]:
    """A client of a deployment whose minimum chunk count is below the test's
    namespace, cleared again after the test."""
    token = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0, headers=headers) as c:
        lowered = await c.post("/v1/admin/settings.set", json={"name": MIN_CHUNKS, "value": 10})
        assert lowered.status_code == 200, lowered.text
        await overrides_adopted()
        try:
            yield c
        finally:
            cleared = await c.post(
                "/v1/admin/settings.set", json={"name": MIN_CHUNKS, "clear": True}
            )
            assert cleared.status_code == 200, cleared.text
            await overrides_adopted()


async def _index_rows(org: str) -> int:
    ch = get_client()
    await ch.connect()
    try:
        row = await ch.query_one(
            "SELECT count() AS n FROM loom.chunk_vectors WHERE org = {org:String}", {"org": org}
        )
        return int((row or {}).get("n") or 0)
    finally:
        await ch.disconnect()


async def _turned_off(org: str) -> str:
    """The build's turn for a namespace whose method is a scan, with no wait:
    every search of the test has read the method by the time this runs, and the fill
    statements of its build ran in this process and have returned."""

    async def no_fill_runs(spec: vi.IndexSpec, org: str, namespaces: Any) -> float:
        return 0.0

    whole_after_ms, engine.whole_after_ms = engine.whole_after_ms, lambda: 0
    unread_after_ms, engine.unread_after_ms = engine.unread_after_ms, lambda: 0
    fill_wait = index_state.fill_wait_seconds
    index_state.fill_wait_seconds = no_fill_runs
    try:
        async with _in_process.stores():
            state = await index_state.build_state(DOCUMENT_INDEX, org, NS)
            return await engine.turn_off(build.DOCUMENTS, state)
    finally:
        engine.whole_after_ms = whole_after_ms
        engine.unread_after_ms = unread_after_ms
        index_state.fill_wait_seconds = fill_wait


async def test_a_namespace_set_to_hnsw_is_searched_through_its_index_and_back(
    http: httpx.AsyncClient, mint_test_token: Any
) -> None:
    ns = _Namespace(http, "vs-option", mint_test_token)
    added = await ns.op("knowledge.bulk_add", entries=_documents())
    chunks = len(SUBJECTS) * len(PLACES)
    assert len(added["written"]) == chunks, added
    query = _text("herons", "salt marsh")
    exact = await ns.search(query, brute_force=True)
    assert len(_rows(exact)) == 5

    before = await ns.op("knowledge.vector_search_status")
    held = _whole(before)
    assert (held["configured"], held["source"]) == ("hnsw", "default"), before
    assert held["serving"] in ("exact", "codes_first") and held["refused"] == {}, before
    assert held["rows"] == chunks and held["reason"] == "default_not_built", before
    (documents,) = [c for c in before["classes"] if c["vector_class"] == "documents"]
    assert documents["embedding_model"] == added["embedding_model"]
    scan = held["serving"]

    # A dry run answers what a set would cost, and writes nothing.
    dry = await ns.op("knowledge.vector_search_set", method="hnsw", dry_run=True)
    assert dry["changed"] is False and dry["dry_run"]["method"] == "hnsw", dry
    assert dry["dry_run"]["memory_bytes"] > 0 and dry["dry_run"]["storage_bytes"] > 0, dry
    assert [c["vector_class"] for c in dry["classes"]] == ["documents"], dry
    assert _whole(await ns.op("knowledge.vector_search_status"))["source"] == "default"

    switched = await ns.op("knowledge.vector_search_set", method="hnsw")
    assert switched["changed"] is True and switched["dry_run"]["method"] == "hnsw", switched
    assert (_whole(switched)["configured"], _whole(switched)["source"]) == ("hnsw", "override")
    assert _whole(switched)["serving"] == scan, switched
    again = await ns.op("knowledge.vector_search_set", method="hnsw")
    assert again["changed"] is False, again

    # The build copies the documents the namespace held before the set.
    async with _in_process.stores():
        state = await _vector_index.build_until_ready(ns.org, NS, model=added["embedding_model"])
    assert state.detail["rows"] == chunks, state.detail
    through = await ns.ranked_by(query, "hnsw")
    assert through["vector_index_skipped"] == [] and "degraded" not in through
    assert _rows(through) == _rows(exact)

    ready = _whole(await ns.op("knowledge.vector_search_status"))
    assert (ready["configured"], ready["serving"], ready["phase"]) == ("hnsw", "hnsw", "ready")
    assert (ready["reason"], ready["detail"]) == ("", ""), ready
    assert ready["indexed_rows"] == chunks and ready["parts"] >= 1, ready
    assert ready["built_at"] and ready["verified_at"] and ready["storage_bytes"] > 0, ready

    back = await ns.op("knowledge.vector_search_set", method="brute_force")
    assert back["changed"] is True, back
    assert back["applied"] == [{"field": "method", "requested": "brute_force", "served": scan}]
    assert (_whole(back)["configured"], _whole(back)["serving"]) == (scan, scan), back
    scanned = await ns.ranked_by(query, "brute_force")
    assert scanned["vector_index_skipped"] == [] and "degraded" not in scanned
    assert _rows(scanned) == _rows(exact)

    assert await _index_rows(ns.org) == chunks  # held until the build's turn drops it
    assert await _turned_off(ns.org) == vi.OFF
    assert await _index_rows(ns.org) == 0
    after = await ns.search(query)
    assert after["vector_methods"] == ["brute_force"] and _rows(after) == _rows(exact)
    off = _whole(await ns.op("knowledge.vector_search_status"))
    assert (off["configured"], off["serving"], off["phase"]) == (scan, scan, "ready"), off


async def test_a_dry_run_below_the_minimum_warns_and_a_refusal_writes_nothing(
    http: httpx.AsyncClient, mint_test_token: Any
) -> None:
    ns = _Namespace(http, "vs-refused", mint_test_token)
    added = await ns.op("knowledge.add", source_uri="doc://one", content="one short note")
    assert added["embedding_model"]

    # Below the size a graph pays off from: a warning that names the setting, no refusal.
    dry = await ns.op("knowledge.vector_search_set", method="hnsw", dry_run=True)
    warned = {w["code"]: w for w in dry["dry_run"]["warnings"]}
    assert warned["below_min_size"]["setting"] == MIN_CHUNKS, dry
    assert dry["changed"] is False, dry

    # A scope the class does not have, and a method the class does not serve.
    for body, reason in (
        ({"vector_class": "memory", "scope": "nowhere"}, "invalid_scope"),
        ({"vector_class": "memory"}, "method_unavailable"),
    ):
        for dry_run in (True, False):
            refused = await ns.post(
                "knowledge.vector_search_set", method="hnsw", dry_run=dry_run, **body
            )
            assert refused.status_code == 422, refused.text[:300]
            assert refused.json()["detail"]["reason"] == reason, refused.text[:300]
    unknown = await ns.post("knowledge.vector_search_set", method="graph9")
    assert unknown.status_code == 422, unknown.text[:300]

    status = await ns.op("knowledge.vector_search_status")
    assert _whole(status)["source"] == "default", status
    async with _in_process.stores():
        rows = await _vector_index.state_rows(ns.org)
    assert rows == []
