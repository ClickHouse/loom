"""The integrity census walks every org a bounded step at a time, keeps its place in
`loom.worker_status`, and exports what a finished walk read (the statements' equality
with the CLIs' is tests/integration/test_state_census_one_pass.py). A pass reads a count
back from the stored row, or that the census gives no reading."""

from __future__ import annotations

import re
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from server.observability import integrity_census, otel_probes
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptClient, ddl, run

Key = tuple[str, str, str, str, str]


class _Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


def _bound(params: dict[str, Any], side: str) -> Key | None:
    if f"slice_{side}_0" not in params:
        return None
    return tuple(params[f"slice_{side}_{i}"] for i in range(5))  # type: ignore[return-value]


class _Store:
    """The census's statements answered from `keys` (org -> memory key -> its counts, and
    `live`: 0 for a tombstoned key), the registered namespaces, the namespaces holding
    entity edges and those holding live chunks, with the walk's state rows."""

    def __init__(
        self,
        keys: dict[str, dict[Key, dict[str, int]]],
        registry: dict[str, set[str]] | None = None,
        edges: dict[str, set[str]] | None = None,
        chunks: dict[str, set[str]] | None = None,
    ) -> None:
        self.keys = {org: dict(sorted(k.items())) for org, k in keys.items()}
        self.registry = registry or {}
        self.edges = edges or {}
        self.chunks = chunks or {}
        self.rows: list[str] = []
        self.sent: list[str] = []

    def _keys(self, org: str, after: Key | None, upto: Key | None) -> list[Key]:
        return [
            k
            for k in self.keys.get(org, {})
            if (after is None or k > after) and (upto is None or k <= upto)
        ]

    def command(self, sql: str, parameters: dict[str, Any]) -> None:
        assert sql is integrity_census.STORE_SQL
        self.sent.append("store")
        self.rows.append(parameters["detail"])

    def _slice(self, p: dict[str, Any]) -> tuple[Any, ...]:
        org = p["slice_org"]
        keys = self._keys(org, _bound(p, "after"), _bound(p, "upto"))
        counts = [self.keys[org][k] for k in keys]
        live: dict[str, int] = {}
        if "ns_lo" in p:
            live[p["ns_lo"]] = p["open_live"]
        for k in keys:
            live[k[0]] = live.get(k[0], 0) + self.keys[org][k].get("live", 1)
        closed = {ns: n for ns, n in live.items() if ns != p.get("ns_hi")}
        unregistered = [n for ns, n in closed.items() if ns not in self.registry.get(org, ())]
        return (
            # every count but the two of the registry, which are the last
            *(sum(c.get(n, 0) for c in counts) for n in integrity_census.SLICE_COUNTS[:-2]),
            sum(1 for n in unregistered if n > 0),
            sum(unregistered),
            [ns for ns, n in closed.items() if n == 0],
            live.get(p.get("ns_hi"), 0),
        )

    def _graph(self, sql: str, p: dict[str, Any]) -> int:
        org = p["org"]
        memory = {k[0] for k in self.keys.get(org, {})}
        found = 0
        for ns in self.edges.get(org, ()):
            gap = "(0 AND" not in sql
            gap = gap and ("ns_lo" not in p or ns > p["ns_lo"])
            gap = gap and ("ns_hi" not in p or ns < p["ns_hi"])
            if ns in p["emptied"] or (gap and ns not in memory):
                found += ns not in self.chunks.get(org, ())
        return found

    def query(self, sql: str, parameters: dict[str, Any]) -> _Rows:
        p = parameters
        if sql is integrity_census.STATE_SQL:
            self.sent.append("state")
            return _Rows([(self.rows[-1] if self.rows else "", 0)])  # the text, its age
        if sql is integrity_census.NEXT_ORG_SQL:
            self.sent.append("next_org")
            orgs = sorted(o for o in {*self.keys, *self.edges} if o > p["after"])
            return _Rows([(orgs[0],)] if orgs else [])
        if "AS embed_pending" in sql:
            self.sent.append("slice")
            return _Rows([self._slice(p)])
        if "FROM loom.entity_edges" in sql:
            self.sent.append("graph")
            return _Rows([(self._graph(sql, p),)])
        if "namespace = {ns:String}" in sql:  # the passed-th key, on a resume
            self.sent.append("agent_key_at")
            agent = [k for k in self.keys.get(p["org"], {}) if k[:2] == (p["ns"], p["agent"])]
            return _Rows([agent[p["skip"]]] if p["skip"] < len(agent) else [])
        if "LIMIT 1 OFFSET {skip:UInt64}" in sql:
            self.sent.append("slice_end")
            keys = self._keys(p["slice_org"], _bound(p, "after"), None)
            return _Rows([keys[p["skip"]]] if p["skip"] < len(keys) else [])
        assert "uniqExact" in sql
        self.sent.append("agent_keys")
        keys = self._keys(p["slice_org"], _bound(p, "after"), _bound(p, "upto"))
        return _Rows([(sum(1 for k in keys if k[:2] == (p["agent_ns"], p["agent"])),)])


def _key(ns: str, agent: str, user: str, session: str, memory_key: str) -> Key:
    return (ns, agent, user, session, memory_key)


# Two orgs: one memory key in two sessions (a slice boundary may fall between them),
# breaches in both orgs, and an org with entity edges and no memory. In o1, n1 holds live
# memory and no registry row, n3 holds only tombstoned memory and edges, n0 only edges,
# n4 edges and chunks, and n2 edges and live memory.
KEYS: dict[str, dict[Key, dict[str, int]]] = {
    "o1": {
        _key("n1", "a", "u", "s1", "k"): {"orphan_vectors": 1},
        _key("n1", "a", "u", "s2", "k"): {},
        _key("n1", "a", "u", "s2", "k2"): {"embed_pending": 2},
        _key("n1", "b", "-", "-", "k"): {"dim0_with_vector": 1},
        _key("n2", "a", "-", "-", "k"): {},
        _key("n2", "a", "-", "-", "k3"): {"divergent_entities": 3},
        _key("n3", "a", "-", "-", "k"): {"live": 0},
        _key("n3", "a", "-", "-", "k2"): {"live": 0},
    },
    "o2": {
        _key("m", "a", "-", "-", f"k{i:02}"): {
            "high_with_embedding": i % 2,
            "high_with_chunk": int(i % 3 == 0),
        }
        for i in range(9)
    },
}
REGISTRY = {"o1": {"n2", "n3"}, "o2": {"m"}}
EDGES = {"o1": {"n0", "n2", "n3", "n4"}, "o3": {"g"}}
CHUNKS = {"o1": {"n4"}}
EXPECTED = {
    "embed_pending": 2,
    "divergent_entities": 3,
    "orphan_vectors": 1,
    "dim0_with_vector": 1,
    "tombstone_status_drift": 0,
    "active_past_valid_to": 0,
    "high_with_embedding": 4,
    "high_with_chunk": 3,
    "live_ns_unregistered": 1,
    "live_rows_unregistered": 4,
    "orphan_graph_namespaces": 3,
}


def _store() -> _Store:
    return _Store(KEYS, REGISTRY, EDGES, CHUNKS)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    integrity_census.forget()
    monkeypatch.setattr(settings, "otel_invariants_probe_s", 3600)
    monkeypatch.setattr(settings, "repair_slice_rows", 2)


def _walk(store: _Store, *, restart_every: int = 0) -> integrity_census.Walk:
    walk = integrity_census.step(store)
    for i in range(1, 200):
        assert walk is not None
        if walk.org is None:
            return walk
        if restart_every and i % restart_every == 0:
            integrity_census.forget()  # a restart, a deploy or a lease move
        walk = integrity_census.step(store)
    raise AssertionError("the walk did not end")


@pytest.mark.parametrize("rows", [1, 2, 7, 1000])
def test_a_walk_at_any_slice_size_reads_every_key_once(
    monkeypatch: pytest.MonkeyPatch, rows: int
) -> None:
    monkeypatch.setattr(settings, "repair_slice_rows", rows)
    walk = _walk(_store())
    assert walk.last == EXPECTED
    assert walk.totals == {}


def test_a_walk_interrupted_by_restarts_ends_with_the_totals_of_one_that_was_not() -> None:
    store = _store()
    walk = _walk(store, restart_every=2)
    assert walk.last == EXPECTED
    # A resumed process found its key again as the agent's passed-th.
    assert "agent_key_at" in store.sent
    # The stored row names no user, session or memory key.
    assert not any(re.search(r'"u"|"s1"|"s2"|"k\d*"', row) for row in store.rows)


def test_a_step_is_a_fixed_number_of_statements() -> None:
    """A step reads its slice end, the slice and the agent's keys passed, and the edges
    of its gap and of the namespaces it ends with no live memory; a step inside one
    namespace has neither, and reads no edge."""
    keys = {_key("n", "a", "-", "-", f"k{i}"): {} for i in range(6)}
    store = _Store({"o": keys}, edges={"o": {"g"}})
    integrity_census.step(store)
    assert store.sent == ["state", "next_org", "slice_end", "slice", "graph", "agent_keys", "store"]
    store.sent.clear()
    integrity_census.step(store)
    assert store.sent == ["state", "slice_end", "slice", "agent_keys", "store"]
    walk = _walk(store)
    assert walk.last is not None
    assert walk.last["live_ns_unregistered"] == 1 and walk.last["live_rows_unregistered"] == 6
    assert store.sent[-6:] == ["state", "slice_end", "slice", "graph", "next_org", "store"]


def test_a_namespace_split_across_slices_counts_once_with_all_its_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace's live rows carry from slice to slice, through restarts too: one
    namespace counted once, an emptied one found where its last key is."""
    keys = {_key("n", "a", "-", "-", f"k{i}"): {} for i in range(5)}
    keys |= {_key("t", "a", "-", "-", f"k{i}"): {"live": 0} for i in range(5)}
    for rows in (1, 2, 3):
        monkeypatch.setattr(settings, "repair_slice_rows", rows)
        store = _Store({"o": keys}, edges={"o": {"n", "t"}})
        walk = _walk(store, restart_every=2)
        assert walk.last is not None
        assert walk.last["live_ns_unregistered"] == 1
        assert walk.last["live_rows_unregistered"] == 5
        assert walk.last["orphan_graph_namespaces"] == 1


def test_the_next_walk_starts_once_the_probe_interval_has_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store()
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(integrity_census.time, "time", lambda: clock["t"])
    walk = _walk(store)
    clock["t"] += 600
    assert integrity_census.step(store) == walk  # not due: nothing read, nothing stored
    assert store.sent[-1] == "state"
    # Between walks the probe's refreshes send nothing at all.
    sent = len(store.sent)
    monkeypatch.setattr(integrity_census.time, "monotonic", lambda: clock["t"])
    assert integrity_census.step_when_due(store) == walk
    assert len(store.sent) == sent
    clock["t"] += 3000
    walk = integrity_census.step_when_due(store)
    assert walk is not None and walk.org == "o1" and walk.last == EXPECTED


def test_readings_follow_the_last_walk_and_a_breach_shows_at_once() -> None:
    walk = integrity_census.Walk(started=0, org="o1", totals={"orphan_vectors": 0})
    # The first walk: no point for a count it has read as 0 so far, one for a breach.
    assert integrity_census.readings(walk) == {}
    walk.totals = {"orphan_vectors": 2, "embed_pending": 5}
    assert integrity_census.readings(walk) == {"orphan_vectors": 2, "embed_pending": 5}
    last = dict.fromkeys(integrity_census.COUNTS, 0) | {"divergent_entities": 1, "embed_pending": 3}
    walk = integrity_census.Walk(
        started=0, org="o1", totals={"orphan_vectors": 2, "embed_pending": 9}, last=last,
        last_seconds=420,
    )  # fmt: skip
    out = integrity_census.readings(walk)
    # An invariant reads the greater of the last walk's and the running total; the embed
    # backlog drains, so it reads the last walk's.
    assert out["orphan_vectors"] == 2 and out["divergent_entities"] == 1
    assert out["embed_pending"] == 3 and out["census_walk_seconds"] == 420
    assert set(out) == {*integrity_census.COUNTS, "census_walk_seconds"}
    assert integrity_census.readings(None) == {}


def test_the_census_runs_on_the_lease_and_stops_when_it_is_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store()
    held = {"lease": True}
    monkeypatch.setattr(otel_probes, "_census_reads_here", lambda: held["lease"])
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: store)
    monkeypatch.setattr(otel_probes, "_probe_levels", lambda: {"mutations_pending": 0})
    monkeypatch.setattr(otel_probes, "_LEVELS_CACHE", {"at": 0.0, "value": None})
    monkeypatch.setattr(settings, "otel_invariants_step_s", 30)
    clock = {"t": 1000.0}
    monkeypatch.setattr(integrity_census.time, "monotonic", lambda: clock["t"])
    # The first slice of o1 holds an orphan vector: a first walk shows it at once.
    assert otel_probes._probe_invariants_cached() == {
        "orphan_vectors": 1,
        "orphan_graph_namespaces": 1,  # n0, below o1's first slice
        "mutations_pending": 0,
    }
    stored = len(store.rows)
    otel_probes._probe_invariants_cached()  # within the step interval: no step
    assert len(store.rows) == stored == 1
    held["lease"] = False
    assert otel_probes._probe_invariants_cached() == {}
    assert integrity_census._HELD == integrity_census._Held()
    # Back on the lease, the walk goes on from its stored row.
    held["lease"] = True
    clock["t"] += 30
    otel_probes._probe_invariants_cached()
    assert len(store.rows) == 2 and "agent_key_at" in store.sent


def test_a_failed_step_keeps_the_walk_and_the_fast_readings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FastOnly:
        """Answers the fast statement and fails every census read."""

        def query(self, sql: str, **_k: Any) -> _Rows:
            if "AS vectors_stored_rows" in sql:
                return _Rows([(7, 0, 0, 0, 0, 0, 0.0)])
            raise RuntimeError("ClickHouse away")

    walk = integrity_census.Walk(started=0, last={"orphan_vectors": 2})
    integrity_census._HELD.walk = walk
    monkeypatch.setattr(otel_probes, "_census_reads_here", lambda: True)
    monkeypatch.setattr(otel_probes, "_probe_client", _FastOnly)
    # The levels were read an hour ago and are due again.
    monkeypatch.setattr(
        otel_probes, "_LEVELS_CACHE", {"at": 1.0, "value": {"mutations_pending": 3}}
    )
    monkeypatch.setattr(otel_probes.time, "monotonic", lambda: 3602.0)
    out = otel_probes._probe_state()
    assert out["vectors_stored_rows"] == 7
    assert out["orphan_vectors"] == 2 and out["mutations_pending"] == 3
    assert integrity_census._HELD.walk is walk


def test_the_stored_state_reads_back() -> None:
    walk = integrity_census.Walk(
        started=5, org="o", agent=("n", "a"), passed=3, totals={"orphan_vectors": 1}
    )
    assert integrity_census._parse(integrity_census._text(walk)) == walk
    assert integrity_census._parse("") is None
    assert integrity_census._parse("[1, 2") is None  # cut short: a new walk


def test_every_statement_fixes_the_org() -> None:
    from server.observability.state_inputs import state_inputs

    params: dict[str, Any] = {}
    where = state_inputs().memory_key_slices.slice_bounds_where("o", None, None, params)
    for sql in (
        integrity_census.slice_sql(where, bounded_below=True, bounded_above=True),
        integrity_census.graph_sql("namespace > {ns_lo:String}"),
    ):
        tables = ("memory", "memory_embeddings", "memory_chunks", "entity_edges", "namespaces",
                  "chunks", "chunk_supersessions")  # fmt: skip
        for table in tables:
            for read in sql.split(f"FROM loom.{table}")[1:]:
                head = read.split("\n", 2)[:2]
                assert re.search(r"org = \{(slice_)?org:String\}", "".join(head)), (table, read)
    assert "org > {after:String}" in integrity_census.NEXT_ORG_SQL
    # One FINAL read of each of the two tables a slice joins, each read once.
    slice_sql = integrity_census.slice_sql(where, bounded_below=False, bounded_above=False)
    assert slice_sql.count("FROM loom.memory FINAL") == 1
    assert slice_sql.count("FROM loom.memory_embeddings FINAL") == 1
    # The chunks of the slice's `high` keys, found by a read of the slice without FINAL.
    assert slice_sql.count("FROM loom.memory_chunks FINAL") == 1
    assert slice_sql.count("FROM loom.memory\n") == 1
    assert "entity_vectors" not in slice_sql
    assert "GROUP BY org, namespace, agent, user_id, session_id, memory_key" in slice_sql


class _Served:
    """The server's client over the census's newest row: its text and its age in seconds
    (`age_s` None: the row has none), or no row (`detail` None)."""

    def __init__(self, detail: str | None, age_s: int | None = 0) -> None:
        self.detail, self.age_s = detail, age_s

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        assert sql is integrity_census.STATE_SQL
        if self.detail is None:
            return None
        row: dict[str, Any] = {"detail": self.detail}
        return row if self.age_s is None else row | {"age_s": self.age_s}


def _stored(**walk: Any) -> str:
    return integrity_census._text(integrity_census.Walk(started=0, **walk))


_NONE_COUNTED = dict.fromkeys(integrity_census.COUNTS, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("detail", "reading"),
    [
        (None, None),
        ("", None),
        ("[1, 2", None),
        ('{"org": "o"}', None),
        (_stored(org="o"), None),
        (_stored(org="o", totals={"high_with_embedding": 2}), 2),
        (_stored(last=_NONE_COUNTED), 0),
        (_stored(last=_NONE_COUNTED | {"high_with_embedding": 4}), 4),
        (_stored(org="o", last=_NONE_COUNTED, totals={"high_with_embedding": 3}), 3),
    ],
    ids=[
        "no row",
        "an empty text",
        "a text cut short",
        "a text that is no walk",
        "a first walk that has counted none yet",
        "a first walk that has counted some",
        "a walk that counted none",
        "a walk that counted some",
        "a later walk that has counted some",
    ],
)
async def test_the_stored_reading_tells_no_reading_from_a_count_of_none(
    detail: str | None, reading: int | None
) -> None:
    got = await integrity_census.stored_reading("high_with_embedding", ch=_Served(detail))
    assert got == reading and (got is None) is (reading is None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("detail", "reading"),
    [
        (_stored(org="o"), None),
        (_stored(org="o", totals={"high_with_chunk": 2}), 2),
        (_stored(last=_NONE_COUNTED), 0),
        (_stored(last=_NONE_COUNTED | {"high_with_embedding": 5}), 5),
        (_stored(last=_NONE_COUNTED | {"high_with_embedding": 1, "high_with_chunk": 4}), 4),
        (_stored(org="o", last=_NONE_COUNTED, totals={"high_with_chunk": 3}), 3),
    ],
    ids=[
        "a first walk that has counted neither yet",
        "a first walk that has counted one of them",
        "a walk that counted neither",
        "a walk that counted the first",
        "a walk that counted both",
        "a later walk that has counted the second",
    ],
)
async def test_a_stored_reading_of_several_counts_is_the_greatest_of_them(
    detail: str, reading: int | None
) -> None:
    got = await integrity_census.stored_reading(
        "high_with_embedding", "high_with_chunk", ch=_Served(detail)
    )
    assert got == reading and (got is None) is (reading is None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("probe_s", "step_s", "age_s", "reading"),
    [
        (3600, 30, 3 * 3600, 0),
        (3600, 30, 3 * 3600 + 1, None),
        (0, 30, 180, 0),
        (0, 30, 181, None),
        (0, 100, 300, 0),
        (0, 100, 301, None),
        (3600, 30, None, None),
    ],
    ids=[
        "as old as three walk intervals",
        "older than three walk intervals",
        "walks back to back, as old as three metric exports",
        "walks back to back, older than three metric exports",
        "walks back to back, as old as three steps",
        "walks back to back, older than three steps",
        "a row with no age",
    ],
)
async def test_a_stopped_census_gives_no_reading(
    monkeypatch: pytest.MonkeyPatch,
    probe_s: int,
    step_s: int,
    age_s: int | None,
    reading: int | None,
) -> None:
    """A census whose newest row is older than three of its longest wait between two rows
    (a walk's start to the next, a step or a metric export) has stopped, and its last
    count is no reading; a row as old as three waits is one. A row with no age is no
    reading either, rather than a fresh one."""
    monkeypatch.setattr(settings, "otel_invariants_probe_s", probe_s)
    monkeypatch.setattr(settings, "otel_invariants_step_s", step_s)
    monkeypatch.setattr(settings, "otel_metrics_export_interval_s", 60)
    served = _Served(_stored(last=_NONE_COUNTED), age_s=age_s)
    got = await integrity_census.stored_reading("high_with_embedding", ch=served)
    assert got == reading and (got is None) is (reading is None)


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_row_the_census_stored_is_read_back_through_the_servers_client(
    tmp_path: Path,
) -> None:
    """The census stores its walk in `loom.worker_status` with its own statement, and the
    reading comes back from the newest row, with the row's age, as the server's client
    answers it."""
    run([ddl("worker_status")], "SELECT 1", path=tmp_path)
    census = KeptClient(tmp_path)
    answered: list[dict[str, Any]] = []

    class _Server:
        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            rows = run(["USE loom"], sql, params, path=tmp_path)
            answered.extend(rows)
            return rows[0] if rows else None

    read = partial(integrity_census.stored_reading, "high_with_embedding", ch=_Server())
    assert await read() is None  # no row
    walk = integrity_census.Walk(started=0, org="o", totals={"high_with_embedding": 2})
    integrity_census._store(census, walk, None)  # a step of a first walk
    assert await read() == 2
    integrity_census._finish(walk, 5)
    integrity_census._store(census, walk, None)  # the row that ends it
    assert await read() == 2
    integrity_census._finish(walk, 9)  # a walk after it that counted none
    integrity_census._store(census, walk, None)
    assert await read() == 0
    assert [set(row) for row in answered] == [{"detail", "age_s"}] * 3
    assert all(0 <= int(row["age_s"]) < 3600 for row in answered)
    # The walk's own read of the statement takes the text, its first column.
    newest = integrity_census._first_row(census, integrity_census.STATE_SQL, {})
    assert newest[0] == integrity_census._text(walk)
    integrity_census.forget()
