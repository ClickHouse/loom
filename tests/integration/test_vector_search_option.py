"""`knowledge.vector_search_set` and `knowledge.vector_search_status`, on a real
ClickHouse and through the server: a namespace set to `hnsw` gets an index built from
the documents it holds, searches rank through it and return the rows brute force
returns, and a namespace set back to `brute_force` is ranked by the class's scan and
loses its partition.

`loom knowledge vector-search`, run against the same server, prints the op's dry run
and words the op's status: the dashboard's change dialog shows that dry run, and its
Vector search tab that status. So it does for the private memory scope set to `ivf`,
before the set and once the namespace's clusters serve. A collection's admin sets the
method of the collection on its `col-` address, and an org admin with no grant on it, or
the admin of another collection, is answered for it in the words of a collection that
does not exist.

A defect these fail on: a set that writes no method row, a build that finds nothing to
do after the set, a status that says a graph serves while searches scan, a dry run that
writes or answers no figure, a refusal that writes, a `brute_force` set that leaves
searches on the index or does not name the scan it resolved to, a partition left behind
once the method is off, a scope listed for a call's latency reading, a fallback set that
writes no row, writes it twice or is not read back, a cold graph whose `exact` fallback
is not what ranks its search, a graph whose copy holds the scan threshold's rows and
that did not serve when its first clusters build was queued read before a generation of
its clusters is verified, a clusters build of such a graph that writes the graph's build
row, never verifies a generation or does not mark a graph that served `graph_kept`, a
cold graph of such a copy whose `copy` fallback reads the whole copy rather than the
clusters it probes, a `codes_first` namespace whose copy is clustered, a command line
whose dry run or status differs from the op's, a memory scope set to `ivf` that its
clusters never serve, a collection's admin refused its own collection, and a refusal
that tells an outsider the collection exists.

The deployment's minimum chunk count is lowered for the test and cleared after it; the
build's turns run in the test's process.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.cli import knowledge_vector_search as cli
from server.core.ch import get_client
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import VECTOR_CLASSES
from server.knowledge.app import vector_copy_state, vector_method_move
from server.knowledge.app import vector_index_build as build
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import MEMORY_INDEX
from server.observability import events_stream
from server.settings import settings
from tests.integration import _in_process, _vector_index
from tests.integration._eventually import acl_change_adopted_async, eventually, overrides_adopted
from tests.integration._resources import past_rate_limit, unique_org
from tests.integration._vector_search import (
    NS,
    PLACES,
    SUBJECTS,
    Namespace,
    corpus,
    document_text,
    whole_scope,
)

pytestmark = pytest.mark.oldest_clickhouse

MIN_CHUNKS = "knowledge_vector_index_min_chunks"
# The documents' scan threshold, set at its least for the case that needs a copy past it.
THRESHOLD, SCAN_ROWS = "vector_method_threshold_documents", 10_000
# A request's finished statements on the coded copy, by its id, which the query tag of
# each of its statements names.
_COPY_READS = (
    "SELECT query FROM system.query_log WHERE type = 'QueryFinish' "
    "AND event_date >= yesterday() AND position(log_comment, {rid:String}) > 0 "
    "AND has(tables, 'loom.chunk_ivf')"
)
ROOT = Path(__file__).resolve().parents[2]
# The memory case's memories, and the syllables their texts are made of.
MEMORIES = 60
_SYLLABLES = ("ka", "lo", "mi", "ren", "tu", "sha", "vor", "pel", "dan", "qui", "zor", "bex")
# The namespace's live memories, which the memory `ivf` build's fill copies.
_MEMORY_HEADS = (
    "SELECT count() AS n FROM loom.memory_embeddings FINAL WHERE org = {org:String} "
    "AND namespace = {ns:String} AND tombstoned_at IS NULL"
)


def _rows(answer: dict[str, Any]) -> set[tuple[str, int]]:
    return {(hit["source_uri"], hit["chunk_idx"]) for hit in answer["results"]}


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


@contextlib.asynccontextmanager
async def _setting(http: httpx.AsyncClient, name: str, value: Any) -> AsyncIterator[None]:
    """The deployment's `name` set to `value` on every server process, cleared after."""
    made = await http.post("/v1/admin/settings.set", json={"name": name, "value": value})
    assert made.status_code == 200, made.text
    await overrides_adopted()
    try:
        yield
    finally:
        cleared = await http.post("/v1/admin/settings.set", json={"name": name, "clear": True})
        assert cleared.status_code == 200, cleared.text
        await overrides_adopted()


async def _state_read_since(written: float) -> None:
    """Wait until every server process reads the org's state written at `written`
    (`time.monotonic()`): none keeps a read past `vi.STATE_CACHE_SECONDS`. A poll would
    show the state of the one process that answers it, and the server runs several."""
    await asyncio.sleep(max(0.0, written + vi.STATE_CACHE_SECONDS - time.monotonic()))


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


async def _moved_to_scan(org: str, model: str) -> tuple[str, str | None]:
    """The check of a namespace's move from its graph to a scan, then the build's turn that
    drops the graph, with no wait: every search of the test has read the method by the time
    this runs, and the fill statements of its build ran in this process and have returned."""

    async def no_fill_runs(*_: Any) -> float:
        return 0.0

    whole_after_ms, engine.whole_after_ms = engine.whole_after_ms, lambda: 0
    unread_after_ms, engine.unread_after_ms = engine.unread_after_ms, lambda: 0
    fill_wait = index_state.fill_wait_seconds
    index_state.fill_wait_seconds = no_fill_runs
    try:
        async with _in_process.stores():
            state = await index_state.build_state(DOCUMENT_INDEX, org, NS)
            checked = await vector_method_move.turn(state, model=model, spent=lambda: False)
            index_state.forget(DOCUMENT_INDEX, org)
            state = await index_state.build_state(DOCUMENT_INDEX, org, NS)
            return checked, await engine.end_move(build.DOCUMENTS, state)
    finally:
        engine.whole_after_ms = whole_after_ms
        engine.unread_after_ms = unread_after_ms
        index_state.fill_wait_seconds = fill_wait


async def test_a_namespace_set_to_hnsw_is_searched_through_its_index_and_back(
    http: httpx.AsyncClient, mint_test_token: Any
) -> None:
    ns = Namespace(http, "vs-option", mint_test_token)
    added = await ns.op("knowledge.bulk_add", entries=corpus())
    chunks = len(SUBJECTS) * len(PLACES)
    assert len(added["written"]) == chunks, added
    query = document_text("herons", "salt marsh")
    exact = await ns.search(query, brute_force=True)
    assert len(_rows(exact)) == 5

    before = await ns.op("knowledge.vector_search_status")
    held = whole_scope(before)
    assert (held["configured"], held["source"]) == ("hnsw", "default"), before
    assert held["serving"] in ("exact", "codes_first") and held["refused"] == {}, before
    # No discovery has run: the namespace that follows the class default reads below the
    # graph minimum until the build's hourly discovery finds it past it.
    assert held["rows"] == chunks and held["reason"] == "below_min_size", before
    assert held["phase"] == "below_minimum", before
    (documents,) = [c for c in before["classes"] if c["vector_class"] == "documents"]
    assert documents["embedding_model"] == added["embedding_model"]
    scan = held["serving"]

    # A dry run answers what a set would cost, and writes nothing.
    dry = await ns.op("knowledge.vector_search_set", method="hnsw", dry_run=True)
    assert dry["changed"] is False and dry["dry_run"]["method"] == "hnsw", dry
    assert dry["dry_run"]["memory_bytes"] > 0 and dry["dry_run"]["storage_bytes"] > 0, dry
    assert [c["vector_class"] for c in dry["classes"]] == ["documents"], dry
    assert whole_scope(await ns.op("knowledge.vector_search_status"))["source"] == "default"

    switched = await ns.op("knowledge.vector_search_set", method="hnsw")
    assert switched["changed"] is True and switched["dry_run"]["method"] == "hnsw", switched
    set_to = whole_scope(switched)
    assert (set_to["configured"], set_to["source"]) == ("hnsw", "override"), switched
    assert set_to["serving"] == scan, switched
    again = await ns.op("knowledge.vector_search_set", method="hnsw")
    assert again["changed"] is False, again

    # The build copies the documents the namespace held before the set.
    async with _in_process.stores():
        state = await _vector_index.build_until_ready(ns.org, NS, model=added["embedding_model"])
    assert state.detail["rows"] == chunks, state.detail
    through = await ns.ranked_by(query, "hnsw")
    assert through["vector_index_skipped"] == [] and "degraded" not in through
    assert _rows(through) == _rows(exact)

    ready = whole_scope(await ns.op("knowledge.vector_search_status"))
    assert (ready["configured"], ready["serving"], ready["phase"]) == ("hnsw", "hnsw", "ready")
    assert (ready["reason"], ready["detail"]) == ("", ""), ready
    assert ready["indexed_rows"] == chunks and ready["parts"] >= 1, ready
    assert ready["built_at"] and ready["verified_at"] and ready["storage_bytes"] > 0, ready

    back = await ns.op("knowledge.vector_search_set", method="brute_force")
    assert back["changed"] is True, back
    # Every field of the entry: a method's set names no bounding setting, reason or count.
    assert back["applied"] == [
        {
            "field": "method",
            "requested": "brute_force",
            "served": scan,
            "setting": None,
            "reason": None,
            "left_out": None,
        }
    ]
    # The graph serves until the check of the scan's recall passes.
    moving = whole_scope(back)
    assert (moving["configured"], moving["serving"]) == (scan, "hnsw"), back
    assert (moving["phase"], moving["reason"]) == ("queued", "moving"), back
    assert _rows(await ns.ranked_by(query, "hnsw")) == _rows(exact)
    assert await _index_rows(ns.org) == chunks  # held until the build's turn drops it

    moved = await _moved_to_scan(ns.org, added["embedding_model"])
    assert moved == (vi.READY, vi.OFF)
    assert await _index_rows(ns.org) == 0
    await _state_read_since(time.monotonic())
    after = await ns.ranked_by(query, "brute_force")
    assert after["vector_index_skipped"] == [] and "degraded" not in after
    assert _rows(after) == _rows(exact)
    off = whole_scope(await ns.op("knowledge.vector_search_status"))
    assert (off["configured"], off["serving"], off["phase"]) == (scan, scan, "ready"), off


async def test_a_dry_run_below_the_minimum_warns_and_a_refusal_writes_nothing(
    http: httpx.AsyncClient, mint_test_token: Any
) -> None:
    ns = Namespace(http, "vs-refused", mint_test_token)
    added = await ns.op("knowledge.add", source_uri="doc://one", content="one short note")
    assert added["embedding_model"]

    # Below the size a graph pays off from: a warning that names the setting, no refusal.
    dry = await ns.op("knowledge.vector_search_set", method="hnsw", dry_run=True)
    warned = {w["code"]: w for w in dry["dry_run"]["warnings"]}
    assert warned["below_min_size"]["setting"] == MIN_CHUNKS, dry
    assert dry["changed"] is False, dry

    # A scope the class does not have, one it lists and no set writes, and a method the
    # class does not serve.
    for body, reason in (
        ({"method": "hnsw", "vector_class": "memory", "scope": "nowhere"}, "invalid_scope"),
        ({"method": "hnsw", "vector_class": "memory"}, "invalid_scope"),
        ({"method": "exact", "vector_class": "memory", "scope": "chunks"}, "scope_not_settable"),
        ({"method": "ivf", "vector_class": "tracker"}, "method_unavailable"),
    ):
        for dry_run in (True, False):
            refused = await ns.post("knowledge.vector_search_set", dry_run=dry_run, **body)
            assert refused.status_code == 422, refused.text[:300]
            assert refused.json()["detail"]["reason"] == reason, refused.text[:300]
    unknown = await ns.post("knowledge.vector_search_set", method="graph9")
    assert unknown.status_code == 422, unknown.text[:300]

    status = await ns.op("knowledge.vector_search_status")
    assert whole_scope(status)["source"] == "default", status
    async with _in_process.stores():
        rows = await _vector_index.state_rows(ns.org)
    assert rows == []


async def test_a_call_over_its_budget_lists_no_scope(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A call over its latency budget leaves a reading on `loom.events` in its namespace
    (`events_stream`), which records that the call ran and holds no vector. A namespace
    that holds nothing else lists no scope of any class; fails when a class counts the
    reading as a row of its vectors."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:
        ns = Namespace(client, "vs-slow-call", mint_test_token)
        reading = events_stream.to_event(
            events_stream.BUDGET_VIOLATION_KIND,
            {"org": ns.org, "namespace": NS, "operation": "knowledge.search", "budget_ms": 0},
        )
        ch_client.insert("loom.events", [list(reading.values())], column_names=list(reading))
        status = await ns.op("knowledge.vector_search_status")
    assert [block["scopes"] for block in status["classes"]] == [[]] * len(VECTOR_CLASSES), status


async def test_a_fallback_set_alone_is_read_back_and_ranks_a_cold_graph_by_the_exact_scan(
    http: httpx.AsyncClient, mint_test_token: Any
) -> None:
    """A set that names the fallback alone writes it, answers `changed` once, leaves the
    method and the ready build as they were, and the status reads the word back. Where
    the namespace's graph is cold, as after a restart, its search is ranked by the
    full-precision scan, which the answer names, with the rows brute force ranks."""
    ns = Namespace(http, "vs-fallback", mint_test_token)
    added = await ns.op("knowledge.bulk_add", entries=corpus())
    query = document_text("herons", "salt marsh")
    exact = await ns.search(query, brute_force=True)
    assert (await ns.op("knowledge.vector_search_set", method="hnsw"))["changed"] is True
    async with _in_process.stores():
        await _vector_index.build_until_ready(ns.org, NS, model=added["embedding_model"])
        # Before any search reads the ready build: no process keeps a warm read of it.
        await _vector_index.restarted(ns.org, NS)

    set_to = await ns.op("knowledge.vector_search_set", fallback="exact")
    assert (set_to["changed"], set_to["applied"]) == (True, []), set_to
    chosen = whole_scope(set_to)
    assert (chosen["configured"], chosen["fallback"]) == ("hnsw", "exact"), set_to
    again = await ns.op("knowledge.vector_search_set", fallback="exact")
    assert again["changed"] is False, again
    asked = time.monotonic()
    async with _in_process.stores():
        state = await index_state.build_state(DOCUMENT_INDEX, ns.org, NS)
    assert (state.method, state.build) == (vi.HNSW, vi.READY), state

    # Every process reads the row the set wrote, and the restarted build's, once the
    # state it keeps is renewed: only the process that answered the set reads it at once.
    await _state_read_since(asked)
    read_back = whole_scope(await ns.op("knowledge.vector_search_status"))
    assert (read_back["configured"], read_back["fallback"]) == ("hnsw", "exact"), read_back
    cold = await ns.search(query, coverage="full")
    assert cold["vector_index_skipped"] == [{"namespace": NS, "reason": "cold"}], cold
    vector = [v for leg in cold["coverage"]["legs"] for v in leg.get("vector") or []]
    assert vector == [{"namespace": NS, "method": "exact", "skipped": "cold"}], vector
    assert cold["vector_methods"] == ["brute_force"] and "degraded" not in cold
    assert _rows(cold) == _rows(exact)


async def test_a_graph_whose_copy_holds_the_scan_threshold_waits_for_verified_clusters(
    http: httpx.AsyncClient, mint_test_token: Any
) -> None:
    """A namespace whose method is `hnsw`, whose copy, as its count says, holds the scan
    threshold's rows, and whose graph did not serve when its first clusters build was
    queued serves no graph though its build is ready: the status names that build's phase
    `clustering`, its progress and `copy_not_clustered`, and its searches are ranked by its
    scan, with the rows brute force ranks. Once its `generation` row names a generation,
    as the clusters' build writes it after their recall check passed, the graph serves.
    The copy's row is written as the daily count writes it over that many rows, and the
    clusters row as a build that moved a quarter of the copy's rows writes it, with no
    `graph_kept`, under a threshold at its least."""
    ns = Namespace(http, "vs-gate", mint_test_token)
    added = await ns.op("knowledge.bulk_add", entries=corpus())
    model = added["embedding_model"]
    query = document_text("herons", "salt marsh")
    exact = await ns.search(query, brute_force=True)
    assert (await ns.op("knowledge.vector_search_set", method="hnsw"))["changed"] is True
    async with _in_process.stores():
        await _vector_index.build_until_ready(ns.org, NS, model=model)
        detail = vector_copy_state.counted("", {}, model=model, rows=SCAN_ROWS)
        await vector_copy_state.write_ready(
            ns.org, NS, detail, actor=DOCUMENT_INDEX.actor, stamp=(vi.READY_AT,)
        )
        await index_state.write_slot(
            DOCUMENT_INDEX,
            ns.org,
            NS,
            methods.CLUSTERS_SLOT,
            vi.CLUSTERING,
            detail=json.dumps({"method": vi.IVF, "rows": 4, "rewritten": 1}),
            actor=DOCUMENT_INDEX.actor,
        )
    counted = time.monotonic()

    async with _setting(http, THRESHOLD, SCAN_ROWS):
        await _state_read_since(counted)
        held = whole_scope(await ns.op("knowledge.vector_search_status"))
        assert (held["configured"], held["phase"], held["progress"]) == ("hnsw", "clustering", 25)
        assert held["reason"] == "copy_not_clustered" and held["serving"] != "hnsw", held
        scanned = await ns.search(query)
        assert scanned["vector_methods"] == ["brute_force"], scanned
        assert scanned["vector_index_skipped"] == [{"namespace": NS, "reason": "building"}]
        assert _rows(scanned) == _rows(exact)

        async with _in_process.stores():
            await index_state.write_slot(
                DOCUMENT_INDEX,
                ns.org,
                NS,
                methods.GENERATION_SLOT,
                methods.generation_value(1, "a1b2c3d4"),
                detail="{}",
                actor=DOCUMENT_INDEX.actor,
            )
        await _state_read_since(time.monotonic())
        through = await ns.search(query)
        assert through["vector_methods"] == ["hnsw"], through
        assert through["vector_index_skipped"] == [] and _rows(through) == _rows(exact)
        served = whole_scope(await ns.op("knowledge.vector_search_status"))
        assert (served["serving"], served["phase"], served["reason"]) == ("hnsw", "ready", "")


async def test_a_cold_graph_past_the_scan_threshold_reads_the_clusters_its_build_verified(
    http: httpx.AsyncClient, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace set to `hnsw` whose copy's count reaches the scan threshold has its copy
    clustered and checked by the worker's `ivf` pass, which leaves the graph's build row
    as it was and marks the clusters row `graph_kept`, since the graph served when that
    build was queued; its graph then waits only for the replicas. While the graph is cold,
    as after a restart, its `copy` fallback reads the clusters nearest the query: the
    answer names the clustered read `cold`, with the rows brute force ranks, and each of
    the request's reads of the copy names the clusters it probes, so it reads those and
    the fresh tier, never the whole copy. A namespace set to `codes_first` whose copy
    counts as many rows gets no clusters, pass after pass. Each copy's row is written as
    the daily count writes it over that many rows, under a threshold at its least: in
    this process for the passes, on the server for its reads."""
    monkeypatch.setattr(settings, THRESHOLD, SCAN_ROWS)
    ns = Namespace(http, "vs-clusters", mint_test_token)
    scan = Namespace(http, "vs-clusters-scan", mint_test_token)
    added = await ns.op("knowledge.bulk_add", entries=corpus())
    model = added["embedding_model"]
    query = document_text("herons", "salt marsh")
    exact = await ns.search(query, brute_force=True)
    assert (await ns.op("knowledge.vector_search_set", method="hnsw"))["changed"] is True
    counted = vector_copy_state.counted("", {}, model=model, rows=SCAN_ROWS)
    slots = [methods.GENERATION_SLOT, methods.CLUSTERS_SLOT]
    async with _in_process.stores():
        await _vector_index.set_method(scan.org, NS, vi.CODES_FIRST)
        graph = await _vector_index.build_until_ready(ns.org, NS, model=model)
        for org in (ns.org, scan.org):
            await vector_copy_state.write_ready(
                org, NS, counted, actor=DOCUMENT_INDEX.actor, stamp=(vi.READY_AT,)
            )
        await _vector_index.clusters_until_ready(ns.org, NS, also=[(scan.org, NS)])
        for _ in range(3):
            await _vector_index.ivf_pass((ns.org, NS), (scan.org, NS))
        held = await index_state.build_state(DOCUMENT_INDEX, ns.org, NS)
        served = await index_state.read_slots(DOCUMENT_INDEX, slots, org=ns.org)
        unclustered = await index_state.read_slots(DOCUMENT_INDEX, slots, org=scan.org)
        # Before any search reads the clustered copy: no process keeps a warm read of it.
        await _vector_index.restarted(ns.org, NS)
    restarted = time.monotonic()

    assert (held.build, held.detail) == (vi.READY, graph.detail), held
    by_slot = {r["slot"]: r for r in served}
    assert methods.generation_of(by_slot[methods.GENERATION_SLOT]["value"]) > 0, served
    clusters = by_slot[methods.CLUSTERS_SLOT]
    assert clusters["value"] == vi.READY and clusters["detail"][vi.GRAPH_KEPT] is True, served
    assert unclustered == [], unclustered

    async with _setting(http, THRESHOLD, SCAN_ROWS):
        await _state_read_since(restarted)
        status = whole_scope(await ns.op("knowledge.vector_search_status"))
        assert (status["phase"], status["reason"]) == ("warming", "warming"), status
        cold = await ns.post(
            "knowledge.search",
            query=query,
            namespace_scope="this",
            search_mode="semantic",
            collapse_sections=False,
            top_k=5,
            coverage="full",
        )
    assert cold.status_code == 200, cold.text[:300]
    answer = cold.json()
    assert answer["vector_index_skipped"] == [{"namespace": NS, "reason": "cold"}], answer
    vector = [v for leg in answer["coverage"]["legs"] for v in leg.get("vector") or []]
    assert vector == [{"namespace": NS, "method": "ivf", "skipped": "cold"}], vector
    assert answer["vector_methods"] == ["ivf"] and _rows(answer) == _rows(exact)

    async with _in_process.stores() as ch:

        async def logged() -> list[dict[str, Any]]:
            await ch.execute("SYSTEM FLUSH LOGS query_log")
            return await ch.query_all(_COPY_READS, {"rid": cold.headers["X-Request-Id"]})

        reads = await eventually(logged, max_wait=30.0, interval=1.0, description="copy reads")
    assert all("cid IN" in r["query"] for r in reads), reads


def _cli(base: str, token: str, *args: str) -> list[str]:
    """What `loom knowledge vector-search <args>` prints against the server at `base`, as
    the principal of `token`, a line an item."""
    done = subprocess.run(
        [sys.executable, "-m", "server.cli", "knowledge", "vector-search", *args]
        + ["--server-url", base, "--token", token],
        cwd=ROOT,
        env=os.environ,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-500:]
    return done.stdout.splitlines()


def _token(ns: Namespace) -> str:
    return ns.headers["Authorization"].removeprefix("Bearer ")


async def test_the_command_line_prints_the_ops_dry_run_and_status(
    http: httpx.AsyncClient, control_plane_url: str, mint_test_token: Any
) -> None:
    ns = Namespace(http, "vs-cli", mint_test_token)
    added = await ns.op("knowledge.bulk_add", entries=corpus())
    assert len(added["written"]) == len(SUBJECTS) * len(PLACES), added
    at = ("--namespace", NS, "--org", ns.org)

    # The dry run `set` prints without `--apply` is the op's, figure for figure. The
    # graph table's active parts are the deployment's, which a background merge of
    # another namespace's parts moves between the two calls.
    dry = await ns.op("knowledge.vector_search_set", method="hnsw", dry_run=True)
    printed = json.loads(
        "\n".join(_cli(control_plane_url, _token(ns), "set", *at, "hnsw", "--json"))
    )
    assert printed["changed"] is False, printed
    op_figures, cli_figures = dict(dry["dry_run"]), dict(printed["dry_run"])
    assert op_figures.pop("table_parts") >= 1 and cli_figures.pop("table_parts") >= 1
    assert cli_figures == op_figures, (cli_figures, op_figures)
    assert op_figures["memory_bytes"] > 0 and op_figures["storage_bytes"] > 0, op_figures
    assert whole_scope(await ns.op("knowledge.vector_search_status"))["source"] == "default"

    # The status, a block of the class with its copy line and a line of the scope. No
    # discovery has run, so the scope on the graph default reads below the graph minimum,
    # a phase its line names, with the sentence that says why under it.
    lines = _cli(control_plane_url, _token(ns), "status", *at, "--class", "documents")
    status = await ns.op("knowledge.vector_search_status", vector_class="documents")
    assert lines == cli.status_lines(status, "documents"), lines
    scope = whole_scope(status)
    assert (scope["phase"], scope["reason"]) == ("below_minimum", "below_min_size"), scope
    assert not cli.follows_unbuilt(scope), scope
    line = (
        f"  whole namespace: configured hnsw; serving {scope['serving']}; below the graph "
        f"minimum; fallback {scope['fallback']}"
    )
    assert line in lines, lines
    assert scope["detail"].startswith("This namespace holds fewer chunks"), scope
    assert lines[lines.index(line) + 1] == f"    {scope['detail']}", lines


def _memory_text(i: int) -> str:
    """A memory's text, unlike every other's, so the write path judges none a near
    duplicate of another."""
    rng = random.Random(f"memory-{i}")
    return " ".join("".join(rng.choice(_SYLLABLES) for _ in range(3)) for _ in range(8))


def _memory_scope(status: dict[str, Any], scope: str) -> dict[str, Any]:
    """The memory scope `scope` in a status answer."""
    (block,) = [c for c in status["classes"] if c["vector_class"] == "memory"]
    return next(s for s in block["scopes"] if s["scope"] == scope)


async def test_the_command_line_prints_a_memory_scopes_dry_run_and_its_clusters(
    http: httpx.AsyncClient,
    control_plane_url: str,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ns = Namespace(http, "vs-cli-memory", mint_test_token)
    entries = [{"memory_key": f"k-{i:03d}", "value": _memory_text(i)} for i in range(MEMORIES)]
    written = await ns.op("memory.bulk_set", agent="writer", entries=entries)
    assert all(w["version"] for w in written["written"]), written

    async def held() -> bool:
        async with _in_process.stores() as ch:
            row = await ch.query_one(_MEMORY_HEADS, {"org": ns.org, "ns": NS})
        return int(row["n"]) == MEMORIES

    await eventually(held, max_wait=30, interval=0.5, description="every memory held")
    at = ("--namespace", NS, "--org", ns.org)
    asked = {"vector_class": "memory", "scope": "private"}

    # The dry run `set` prints without `--apply` is the op's, figure for figure, of the
    # memory class alone, and changes nothing.
    dry = await ns.op("knowledge.vector_search_set", method="ivf", dry_run=True, **asked)
    flags = ("--class", "memory", "--scope", "private", "--json")
    printed = json.loads("\n".join(_cli(control_plane_url, _token(ns), "set", *at, "ivf", *flags)))
    assert printed["changed"] is False and printed["dry_run"] == dry["dry_run"], printed
    assert [c["vector_class"] for c in dry["classes"]] == ["memory"], dry
    before = await ns.op("knowledge.vector_search_status", vector_class="memory")
    private = _memory_scope(before, "private")
    assert (private["configured"], private["source"]) == ("codes_first", "default"), before

    # The set queues the namespace's one `ivf` build. Its turns run here, over a scan
    # threshold the copy's rows pass, until its clusters are checked and serve.
    switched = await ns.op("knowledge.vector_search_set", method="ivf", **asked)
    assert switched["changed"] is True, switched
    private = _memory_scope(switched, "private")
    assert (private["configured"], private["source"]) == ("ivf", "override"), switched
    monkeypatch.setattr(settings, "vector_method_threshold_memory", MEMORIES)
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", MEMORIES // 2)
    async with _in_process.stores():
        await _vector_index.memory_ivf_until_ready(ns.org, NS)
        built = await index_state.copy_state(MEMORY_INDEX, ns.org, NS)
    clusters = built.detail["clusters"]
    assert built.detail["generation"] > 0 and clusters > 0, built.detail
    await _state_read_since(time.monotonic())

    # The status `status --class memory` prints is the op's, line for line: the scope
    # serves the clusters its build trained, and both name their count.
    status = await ns.op("knowledge.vector_search_status", vector_class="memory")
    lines = _cli(control_plane_url, _token(ns), "status", *at, "--class", "memory")
    assert lines == cli.status_lines(status, "memory"), lines
    private = _memory_scope(status, "private")
    assert (private["configured"], private["serving"], private["phase"]) == (
        "ivf",
        "ivf",
        "ready",
    ), status
    assert private["clusters"] == clusters, status
    assert f"  private: configured ivf; serving ivf, {clusters:,} clusters; ready" in lines, lines


def _as_missing(r: httpx.Response, name: str) -> tuple[int, Any]:
    """A refusal's status and body with the namespace it names read as `<ns>` and no
    request id: all that could tell one collection from another."""
    body = json.loads(r.text.replace(name, "<ns>"))
    if isinstance(body, dict):
        body.pop("request_id", None)
        if isinstance(body.get("detail"), dict):
            body["detail"].pop("request_id", None)
    return r.status_code, body


async def test_a_collections_admin_sets_its_method_and_an_outsider_reads_it_as_missing(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org, tag = unique_org("vs-collection"), uuid.uuid4().hex[:6]
    col, theirs, absent = f"col-c-{tag}", f"col-d-{tag}", f"col-none-{tag}"

    def person(namespaces: list[str], roles: list[str], subject: str) -> str:
        token: str = mint_test_token(
            org=org,
            namespaces=namespaces,
            roles=roles,
            subject=f"{subject}@example.com",
            is_service_account=False,
        )
        return token

    admin = person([col], ["admin", "writer"], "ada")
    other_admin = person(["*"], ["admin", "writer"], "bea")
    org_admin = person(["*"], ["org_admin", "admin"], "ops")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:

        async def call(token: str, op: str, namespace: str, **body: Any) -> httpx.Response:
            sent = {"org": org, "namespace": namespace, **body}
            headers = {"Authorization": f"Bearer {token}"}
            return await past_rate_limit(
                lambda: client.post(f"/v1/{op}", json=sent, headers=headers)
            )

        # Each creator holds the admin grant on the collection it creates.
        for token, name in ((admin, col), (other_admin, theirs)):
            made = await call(token, "collection.create", name)
            assert made.status_code == 200, made.text[:300]
        await acl_change_adopted_async()

        set_to = await call(admin, "knowledge.vector_search_set", col, method="ivf")
        assert set_to.status_code == 200, set_to.text[:300]
        assert set_to.json()["changed"] is True, set_to.json()
        read = await call(admin, "knowledge.vector_search_status", col)
        assert read.status_code == 200, read.text[:300]
        status = read.json()
        assert (whole_scope(status)["configured"], whole_scope(status)["source"]) == (
            "ivf",
            "override",
        ), status
        # The suite's server runs no worker (LOOM_BACKGROUND_WORKERS=off), so the queued
        # build keeps its phase between the op's read and the command line's.
        lines = _cli(control_plane_url, admin, "status", "--namespace", col, "--org", org)
        assert lines == cli.status_lines(status), lines

        for outsider in (org_admin, other_admin):
            for op, body in (
                ("knowledge.vector_search_status", {}),
                ("knowledge.vector_search_set", {"method": "hnsw", "dry_run": True}),
                ("knowledge.vector_search_set", {"method": "codes_first"}),
            ):
                held = await call(outsider, op, col, **body)
                none = await call(outsider, op, absent, **body)
                assert held.status_code != 200, (op, held.text[:300])
                assert _as_missing(held, col) == _as_missing(none, absent), (op, held.text[:300])
        kept = await call(admin, "knowledge.vector_search_status", col)
        assert whole_scope(kept.json())["configured"] == "ivf", kept.json()
