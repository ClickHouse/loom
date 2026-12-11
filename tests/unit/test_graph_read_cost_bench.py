"""bench/graph_read_cost.py: the fixture rows, the report and the bar."""

from __future__ import annotations

import functools
import time
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import httpx
import pytest

from bench import graph_read_cost as grc
from server.core.hashing import sha256_value_json
from server.memory.app import projections
from server.memory.domain.graph_quality import canonical_entity_text, canonical_relation
from server.memory.store import rows as memory_rows
from server.memory.store.inserts import check_memory_rows
from tests.unit.clock_fake import ManualClock

NOW = datetime(2030, 1, 1, 12, 0, 0)
SMALL = grc.Fixture("hub-test", rows=1000, relations=1)
WIDE = grc.Fixture("relations-test", rows=1000, relations=10)


@functools.cache
def _built(fixture: grc.Fixture) -> dict[str, list[dict[str, Any]]]:
    return grc.fixture_rows(fixture, "acme", range(fixture.rows), now=NOW)


def test_the_fixture_rows_are_built_by_the_servers_row_builders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A row dict written by hand in the harness is not counted here and fails the totals.
    calls: dict[str, int] = {}

    def counted(module: Any, name: str) -> None:
        real = getattr(module, name)

        def call(*args: Any, **kwargs: Any) -> Any:
            calls[name] = calls.get(name, 0) + 1
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, call)

    for name in ("entity_edge_row", "edge_row_link", "entity_triple_row", "triple_row_link"):
        counted(projections, name)
    for name in ("build_first_version_row", "build_revision_row", "build_memory_version_row"):
        counted(memory_rows, name)
    counted(memory_rows, "search_document_row")

    built = _built.__wrapped__(WIDE)

    assert calls["entity_edge_row"] == len(built["loom.entity_edges"])
    assert calls["edge_row_link"] == len(built["loom.entity_edge_rows"])
    assert calls["entity_triple_row"] == len(built["loom.entity_triples"])
    assert calls["triple_row_link"] == len(built["loom.entity_triple_rows"])
    assert calls["build_first_version_row"] == WIDE.rows
    assert calls["build_revision_row"] == WIDE.rows // 10
    # Every version goes through the version builder: the first, a revision, a tombstone.
    assert calls["build_memory_version_row"] == WIDE.rows + 2 * (WIDE.rows // 10)
    assert calls["search_document_row"] == len(built["loom.memory_embeddings"])
    check_memory_rows(built["loom.memory"])
    # Every row is the namespace's own, and its names are the ones a write stores.
    for table, rows in built.items():
        assert rows, table
        assert {(r["org"], r["namespace"]) for r in rows} == {("acme", WIDE.name)}, table
    for triple in built["loom.entity_triples"][::97]:
        assert canonical_entity_text(triple["subject"]) == triple["subject"]
        assert canonical_entity_text(triple["object"]) == triple["object"]
        assert canonical_relation(triple["relation"]).verb == triple["relation"]


def test_a_fixture_holds_its_pairs_relations_and_hub() -> None:
    hub, wide = _built(SMALL), _built(WIDE)

    pairs = {(r["entity_a"], r["entity_b"]) for r in hub["loom.entity_edges"]}
    assert len(pairs) == SMALL.rows
    assert all(a <= b for a, b in pairs)
    with_hub = [pair for pair in pairs if grc.HUB in pair]
    assert len(with_hub) == SMALL.rows // 10
    # The hub's pairs are with entities of its own: a read from another entity never
    # reaches the hub, so what it reads does not grow with the namespace.
    assert all(a.startswith("h") and b == grc.HUB for a, b in with_hub)
    assert {a for a, _ in with_hub}.isdisjoint({grc.entity(i) for i in range(SMALL.entities)})
    triples = {(r["subject"], r["relation"], r["object"]) for r in wide["loom.entity_triples"]}
    assert len(triples) == WIDE.rows * 10
    # A link names a value of a row of the fixture, and every fact has one.
    values = {(r["memory_id"], r["content_sha256"]) for r in wide["loom.memory"]}
    links = wide["loom.entity_triple_rows"]
    assert {(r["memory_id"], r["content_sha256"]) for r in links} <= values
    assert {(r["subject"], r["relation"], r["object"]) for r in links} == triples
    assert {(r["entity_a"], r["entity_b"]) for r in hub["loom.entity_edge_rows"]} == pairs


def test_a_tenth_of_the_rows_are_tombstoned_and_a_tenth_revised() -> None:
    built = _built(SMALL)
    by_key: dict[str, list[dict[str, Any]]] = {}
    for row in built["loom.memory"]:
        by_key.setdefault(row["memory_key"], []).append(row)

    assert len(by_key) == SMALL.rows
    heads = {key: max(rows, key=lambda r: r["version"]) for key, rows in by_key.items()}
    tombstoned = {key for key, head in heads.items() if head["tombstoned_at"] is not None}
    revised = {key for key, rows in by_key.items() if len(rows) == 2} - tombstoned
    assert len(tombstoned) == SMALL.rows // 10
    assert len(revised) == SMALL.rows // 10
    for key in revised:
        first, second = sorted(by_key[key], key=lambda r: r["version"])
        assert first["memory_id"] == second["memory_id"]
        assert first["content_sha256"] != second["content_sha256"]
        assert second["content_sha256"] == sha256_value_json(second["value"])
    # A tombstone keeps its row's value, and no search document is written for it.
    for key in tombstoned:
        first, second = sorted(by_key[key], key=lambda r: r["version"])
        assert first["content_sha256"] == second["content_sha256"]
    assert {r["memory_key"] for r in built["loom.memory_embeddings"]} == set(heads) - tombstoned
    # The revision states its row's facts again: both values are linked.
    linked = {(r["memory_id"], r["content_sha256"]) for r in built["loom.entity_edge_rows"]}
    assert len(linked) == SMALL.rows + SMALL.rows // 10
    # No entity the reads name loses every row to one state: each of these two has one
    # tombstoned and one revised.
    states = [grc.row_shape(i, SMALL.entities) for i in range(SMALL.rows)]
    for entity in (grc.entity(0), grc.entity(7)):
        mine = [s for s in states if s.first == entity]
        assert sum(s.tombstoned for s in mine) == 1
        assert sum(s.revised for s in mine) == 1


def _measure(p50: float, p95: float, read_rows: int) -> dict[str, Any]:
    return {"calls": 50, "p50_ms": p50, "p95_ms": p95, "read_rows": read_rows, "read_bytes": 1}


def _result(over: dict[tuple[str, str], dict[str, Any]] | None = None) -> dict[str, Any]:
    reads = {
        fixture: {read.name: _measure(10.0, 20.0, 1000) for read in grc.READS}
        for fixture in grc.FIXTURES
    }
    for (fixture, read), measure in (over or {}).items():
        reads[fixture][read] = measure
    return {"reads": reads}


def test_the_report_names_every_read_and_fixture() -> None:
    assert set(grc.FIXTURES) == {"hub-large", "relations-large", "hub-small", "relations-small"}
    assert grc.FIXTURES["hub-large"].rows == 1_000_000
    assert grc.FIXTURES["relations-large"].rows * grc.FIXTURES["relations-large"].relations == (
        10_000_000
    )
    assert grc.FIXTURES["hub-small"].rows * 10 == grc.FIXTURES["hub-large"].rows
    assert {read.op for read in grc.READS} == {
        "facts.list",
        "facts.related",
        "facts.traverse",
        "facts.path",
        "memory.search",
    }
    assert len(grc.READS) == 9

    table = grc.report(_result())

    for fixture in grc.FIXTURES:
        for read in grc.READS:
            assert f"| `{read.name}` | `{fixture}` |" in table, (read.name, fixture)
    # A fixture the run left out is named as missing, never as a row of zeros.
    partial = _result()
    del partial["reads"]["hub-large"]
    assert "| `facts.path` | `hub-large` | not run |" in grc.report(partial)


def test_a_read_that_returns_nothing_is_a_harness_error() -> None:
    for read in grc.READS:
        body = read.body(SMALL, 0)
        assert "org" not in body and "namespace" not in body
        with pytest.raises(grc.HarnessError, match=read.name):
            grc.answered(read, SMALL, {"rows": [], "related": [], "nodes": [], "path": []})
        grc.answered(read, SMALL, {read.found: ["something"]})
    # 50 calls of a walk are 50 walks: no two share the arguments a walk is kept under.
    for read in grc.READS:
        if read.op != "facts.traverse":
            continue
        bodies = [read.body(SMALL, call) for call in range(grc.CALLS)]
        assert len({repr(sorted(body.items())) for body in bodies}) == grc.CALLS, read.name
        # The hub's walks differ by a ceiling above the widest walk, which cuts nothing.
        assert all(body.get("max_nodes", 5000) >= 420 for body in bodies), read.name


def test_a_read_over_its_bar_is_reported_as_over() -> None:
    baseline = _result()
    assert grc.over_bar(_result(), baseline) == []
    # At the bar is inside it.
    at = _result({("hub-small", "facts.path"): _measure(12.5, 30.0, 1000)})
    assert grc.over_bar(at, baseline) == []

    slow_p50 = _result({("hub-small", "facts.path"): _measure(12.6, 20.0, 1000)})
    assert grc.over_bar(slow_p50, baseline) == [
        "facts.path on hub-small: p50 12.6 ms is over 1.25 times the baseline 10.0 ms"
    ]
    slow_p95 = _result({("relations-large", "facts.related"): _measure(10.0, 30.1, 1000)})
    assert grc.over_bar(slow_p95, baseline) == [
        "facts.related on relations-large: p95 30.1 ms is over 1.5 times the baseline 20.0 ms"
    ]
    # A read filtered by a name does not grow with the namespace; one that reads the
    # namespace may.
    by_name = next(read.name for read in grc.READS if read.by_name)
    whole = next(read.name for read in grc.READS if not read.by_name)
    grown = _result(
        {
            ("relations-large", by_name): _measure(10.0, 20.0, 2001),
            ("relations-large", whole): _measure(10.0, 20.0, 9000),
        }
    )
    assert grc.over_bar(grown, baseline) == [
        f"{by_name} on relations-large: read_rows 2001 is over twice the 1000 of relations-small"
    ]
    assert "over" in grc.report(grown, baseline)
    assert "over" not in grc.report(_result(), baseline)
    # A read the baseline lacks cannot be held to it, and says so.
    del baseline["reads"]["hub-small"]["facts.path"]
    assert grc.over_bar(_result(), baseline) == ["facts.path on hub-small: no baseline"]


class _Wire(httpx.SyncByteStream):
    """A body the client reads from the transport, as a server's is: a response is
    timed up to the end of that read."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    def __iter__(self) -> Iterator[bytes]:
        yield self.body


def _refusing(clock: ManualClock, refusals: int) -> httpx.MockTransport:
    """A server that takes 4 ms a request and refuses the first `refusals` of them."""
    sent = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        # Past the cap the harness must have given up: a call sent again here would be
        # sent for as long as the server refuses.
        assert sent <= 9, "sent again after eight waits"
        clock.advance(0.004)
        if sent <= refusals:
            return httpx.Response(429, headers={"Retry-After": "2"}, json={"detail": "slow down"})
        return httpx.Response(200, headers={"X-Request-Id": "r-1"}, stream=_Wire(b'{"rows": [1]}'))

    return httpx.MockTransport(handler)


def test_a_refused_call_is_sent_again_and_its_wait_is_not_in_its_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    monkeypatch.setattr(time, "sleep", clock.sleep)
    monkeypatch.setattr(time, "perf_counter", clock)

    with httpx.Client(base_url="http://loom", transport=_refusing(clock, 2)) as http:
        took, request_id, out = grc._call(http, "facts.list", {"limit": 50})

    assert (request_id, out) == ("r-1", {"rows": [1]})
    assert clock.sleeps == [2.0, 2.0]
    assert took == pytest.approx(4.0)


def test_a_server_that_keeps_refusing_ends_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = ManualClock()
    monkeypatch.setattr(time, "sleep", clock.sleep)

    with (
        httpx.Client(base_url="http://loom", transport=_refusing(clock, 9)) as http,
        pytest.raises(httpx.HTTPStatusError, match="slow down"),
    ):
        grc._call(http, "facts.list", {"limit": 50})

    assert clock.sleeps == [2.0] * 8
