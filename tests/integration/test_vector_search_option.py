"""`knowledge.vector_search_set` and `knowledge.vector_search_status`, on a real
ClickHouse and through the server: a namespace set to `hnsw` gets an index built from
the documents it holds, searches rank through it and return the rows brute force
returns, and a namespace set back to `brute_force` is ranked by the scan and loses its
partition. A collection's method is read and set on its `col-` address through the
collection's own grants, as the dashboard's collection settings call them, and the
command line prints the phase the status gives.

A defect these fail on: a set that writes no method row or no reset before it, a
build that finds nothing to do after the set, a status that says `serving` while
searches scan, a dry run that writes, a refusal that writes, a `brute_force` set that
leaves searches on the index, a partition left behind once the method is off, a
collection's admin refused on its address or a set there that does not read back, a
viewer of it let set, and an org admin with no grant on it, or another collection's
admin, told it exists.

The deployment's minimum chunk count is lowered for the test and cleared after it; the
build's turns run in the test's process.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.cli import knowledge_vector_search as vs_cli
from server.core.ch import get_client
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import vector_index_build as build
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from tests.integration import _in_process, _vector_index
from tests.integration._eventually import (
    acl_change_adopted_async,
    eventually,
    overrides_adopted,
)
from tests.integration._resources import past_rate_limit, unique_org, without_ids

pytestmark = pytest.mark.oldest_clickhouse

ROOT = Path(__file__).resolve().parents[2]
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
    """The build's turn for a namespace whose method is `brute_force`, with no wait:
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
    assert (before["method"], before["state"], before["serving"]) == ("brute_force", "off", False)
    assert before["chunks_live"] == chunks and before["eligible"] is True, before
    assert before["embedding_model"] == added["embedding_model"]
    assert before["estimate"]["storage_bytes"] > 0 and before["estimate"]["memory_bytes"] > 0

    # A dry run answers what a set would, and writes nothing.
    dry = await ns.op("knowledge.vector_search_set", method="hnsw", dry_run=True)
    assert (dry["changed"], dry["method"], dry["eligible"]) == (False, "brute_force", True)
    assert (await ns.op("knowledge.vector_search_status"))["method"] == "brute_force"

    switched = await ns.op("knowledge.vector_search_set", method="hnsw")
    assert (switched["changed"], switched["method"]) == (True, "hnsw"), switched
    assert (switched["state"], switched["serving"]) == ("building", False), switched
    assert switched["reason"] == "building" and switched["detail"], switched
    again = await ns.op("knowledge.vector_search_set", method="hnsw")
    assert (again["changed"], again["state"]) == (False, "building"), again

    # The build copies the documents the namespace held before the set.
    async with _in_process.stores():
        state = await _vector_index.build_until_ready(ns.org, NS, model=added["embedding_model"])
    assert state.detail["rows"] == chunks, state.detail
    through = await ns.ranked_by(query, "hnsw")
    assert through["vector_index_skipped"] == [] and "degraded" not in through
    assert _rows(through) == _rows(exact)

    ready = await ns.op("knowledge.vector_search_status")
    assert (ready["method"], ready["state"], ready["serving"]) == ("hnsw", "ready", True), ready
    assert (ready["reason"], ready["detail"]) == ("", ""), ready
    assert ready["chunks_indexed"] == chunks and ready["parts"] >= 1, ready
    assert ready["built_at"] and ready["verified_at"] and ready["index_bytes"] > 0, ready

    back = await ns.op("knowledge.vector_search_set", method="brute_force")
    assert (back["changed"], back["method"], back["state"]) == (True, "brute_force", "off"), back
    assert back["serving"] is False
    scanned = await ns.ranked_by(query, "brute_force")
    assert scanned["vector_index_skipped"] == [] and "degraded" not in scanned
    assert _rows(scanned) == _rows(exact)

    assert await _index_rows(ns.org) == chunks  # held until the build's turn drops it
    assert await _turned_off(ns.org) == vi.OFF
    assert await _index_rows(ns.org) == 0
    after = await ns.search(query)
    assert after["vector_methods"] == ["brute_force"] and _rows(after) == _rows(exact)
    off = await ns.op("knowledge.vector_search_status")
    assert (off["method"], off["state"], off["chunks_indexed"]) == ("brute_force", "off", 0), off


async def test_hnsw_is_refused_below_the_minimum_and_writes_nothing(
    http: httpx.AsyncClient, mint_test_token: Any
) -> None:
    ns = _Namespace(http, "vs-refused", mint_test_token)
    added = await ns.op("knowledge.add", source_uri="doc://one", content="one short note")
    assert added["embedding_model"]

    dry = await ns.op("knowledge.vector_search_set", method="hnsw", dry_run=True)
    assert (dry["changed"], dry["eligible"]) == (False, False), dry
    assert "10" in dry["refusal"] and dry["refusal"].endswith("."), dry

    refused = await ns.post("knowledge.vector_search_set", method="hnsw")
    assert refused.status_code == 409, refused.text[:300]
    detail = refused.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("PRECONDITION_FAILED", "not_eligible"), detail
    assert dry["refusal"] in refused.text
    unknown = await ns.post("knowledge.vector_search_set", method="ivf")
    assert unknown.status_code == 422, unknown.text[:300]

    status = await ns.op("knowledge.vector_search_status")
    assert (status["method"], status["state"]) == ("brute_force", "off"), status
    # `brute_force` is never refused, and the method it holds is no change.
    same = await ns.op("knowledge.vector_search_set", method="brute_force")
    assert (same["changed"], same["method"]) == (False, "brute_force"), same
    async with _in_process.stores():
        rows = await _vector_index.state_rows(ns.org)
    assert rows == []


async def _cli_status(url: str, token: str, org: str, namespace: str) -> list[str]:
    """What `loom knowledge vector-search status` prints for `namespace`, run as the
    command line runs."""
    argv = ["knowledge", "vector-search", "status", "--namespace", namespace, "--org", org]
    done = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "server.cli", *argv, "--server-url", url, "--token", token],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-500:]
    return done.stdout.splitlines()


async def test_a_collections_method_is_read_and_set_on_its_address_through_its_grants(
    http: httpx.AsyncClient, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, tag = unique_org("vs-collection"), uuid.uuid4().hex[:6]
    col, theirs, absent = f"col-c-{tag}", f"col-d-{tag}", f"col-none-{tag}"

    def person(subject: str, namespaces: list[str], *roles: str) -> str:
        return mint_test_token(
            org=org, namespaces=namespaces, roles=list(roles), subject=f"{subject}-{tag}"
        )

    admin = person("ada", [col], "admin", "writer")
    viewer = person("vic", [col], "viewer")
    # Neither holds a grant on C, and each token's claim reaches it.
    org_admin = person("oz", ["*"], "org_admin", "admin")
    rival = person("rue", ["*"], "admin", "writer")
    status, change = "knowledge.vector_search_status", "knowledge.vector_search_set"

    async def call(token: str, op: str, namespace: str, **body: Any) -> httpx.Response:
        sent = {"org": org, "namespace": namespace, **body}
        headers = {"Authorization": f"Bearer {token}"}
        return await past_rate_limit(lambda: http.post(f"/v1/{op}", json=sent, headers=headers))

    async def ok(token: str, op: str, namespace: str, **body: Any) -> dict[str, Any]:
        r = await call(token, op, namespace, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
        return dict(r.json())

    await ok(admin, "collection.create", col)
    await ok(rival, "collection.create", theirs)
    grant = {"subject": f"vic-{tag}", "role": "viewer"}
    await ok(admin, "grants.create", col, **grant)
    await acl_change_adopted_async()
    added = await ok(admin, "knowledge.bulk_add", col, entries=_documents())
    chunks = len(SUBJECTS) * len(PLACES)
    assert len(added["written"]) == chunks, added

    # The collection's admin prices a change, then sets the method, on its address.
    dry = await ok(admin, change, col, method="hnsw", dry_run=True)
    assert (dry["changed"], dry["method"], dry["eligible"]) == (False, "brute_force", True), dry
    assert dry["chunks_live"] == chunks, dry
    assert (await ok(admin, status, col))["method"] == "brute_force"
    switched = await ok(admin, change, col, method="hnsw")
    assert (switched["changed"], switched["method"]) == (True, "hnsw"), switched
    read = await ok(admin, status, col)
    assert (read["method"], read["state"]) == ("hnsw", "building"), read

    # The command line prints the phase the op's status gives. A build worker of the server
    # may move the phase on while the command starts, so the status is read on either side
    # of it, and read again with the command until it prints one of the two.
    async def printed_phase() -> list[str] | None:
        before = await ok(admin, status, col)
        printed = await _cli_status(control_plane_url, admin, org, col)
        after = await ok(admin, status, col)
        said = tuple(f"State: {vs_cli.PHASE_TEXT[vs_cli.phase(r)]}" for r in (before, after))
        return printed if printed[1].startswith(said) else None

    printed = await eventually(
        printed_phase, max_wait=120.0, interval=1.0, description="the CLI's phase"
    )
    assert printed[0].startswith("Method: hnsw"), printed

    # A viewer of the collection reads the method and may not set it.
    assert (await ok(viewer, status, col))["method"] == "hnsw"
    for body in ({"method": "brute_force"}, {"method": "hnsw", "dry_run": True}):
        below = await call(viewer, change, col, **body)
        assert below.status_code == 403, below.text[:300]

    back = await ok(admin, change, col, method="brute_force")
    assert (back["changed"], back["method"], back["state"]) == (True, "brute_force", "off"), back
    assert (await ok(admin, status, col))["method"] == "brute_force"

    # No grant on the collection: the answer of a collection nobody created.
    for token in (org_admin, rival):
        for op, body in (
            (status, {}),
            (change, {"method": "brute_force"}),
            (change, {"method": "hnsw", "dry_run": True}),
        ):
            there = await call(token, op, col, **body)
            none = await call(token, op, absent, **body)
            assert there.status_code == none.status_code == 403, (op, there.text[:300])
            assert without_ids(there.json(), col) == without_ids(none.json(), absent), op
