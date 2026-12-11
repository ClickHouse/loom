"""The integrity census walks every org a bounded step at a time, keeps its place in
`loom.worker_status`, and exports what a finished walk read (the statements' equality
with the CLIs' is tests/integration/test_state_census_one_pass.py)."""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.observability import integrity_census, otel_probes
from server.settings import settings

Key = tuple[str, str, str, str, str]


class _Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


def _bound(params: dict[str, Any], side: str) -> Key | None:
    if f"slice_{side}_0" not in params:
        return None
    return tuple(params[f"slice_{side}_{i}"] for i in range(5))  # type: ignore[return-value]


class _Store:
    """The census's statements answered from `keys` (org -> memory key -> its counts)
    and `namespaces` (org -> namespace -> its counts), with the walk's state rows."""

    def __init__(
        self,
        keys: dict[str, dict[Key, dict[str, int]]],
        namespaces: dict[str, dict[str, dict[str, int]]] | None = None,
    ) -> None:
        self.keys = {org: dict(sorted(k.items())) for org, k in keys.items()}
        self.namespaces = namespaces or {}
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

    def query(self, sql: str, parameters: dict[str, Any]) -> _Rows:
        p = parameters
        if sql is integrity_census.STATE_SQL:
            self.sent.append("state")
            return _Rows([(self.rows[-1] if self.rows else "",)])
        if sql is integrity_census.NEXT_ORG_SQL:
            self.sent.append("next_org")
            orgs = sorted(o for o in {*self.keys, *self.namespaces} if o > p["after"])
            return _Rows([(orgs[0],)] if orgs else [])
        if "AS embed_pending" in sql:
            self.sent.append("slice")
            keys = self._keys(p["slice_org"], _bound(p, "after"), _bound(p, "upto"))
            counts = [self.keys[p["slice_org"]][k] for k in keys]
            return _Rows(
                [tuple(sum(c.get(n, 0) for c in counts) for n in integrity_census.SLICE_COUNTS)]
            )
        if "LIMIT 1 OFFSET {skip:UInt64}" in sql and "FROM loom.memory" in sql:
            if "{agent:String}" in sql:  # the agent's passed-th key, on a resume
                self.sent.append("agent_key_at")
                agent = [k for k in self.keys.get(p["org"], {}) if k[:2] == (p["ns"], p["agent"])]
                return _Rows([agent[p["skip"]]] if p["skip"] < len(agent) else [])
            self.sent.append("slice_end")
            keys = self._keys(p["slice_org"], _bound(p, "after"), None)
            return _Rows([keys[p["skip"]]] if p["skip"] < len(keys) else [])
        if "uniqExact" in sql:
            self.sent.append("agent_keys")
            keys = self._keys(p["slice_org"], _bound(p, "after"), _bound(p, "upto"))
            return _Rows([(sum(1 for k in keys if k[:2] == (p["agent_ns"], p["agent"])),)])
        names = sorted(self.namespaces.get(p["org"], {}))
        names = [n for n in names if "after" not in p or n > p["after"]]
        if "OFFSET {skip:UInt32}" in sql:
            self.sent.append("namespace_end")
            assert "FROM loom.namespaces" in sql and "FROM loom.memory" not in sql
            return _Rows([(n,) for n in names[p["skip"] : p["skip"] + 2]])
        assert "AS live_ns_unregistered" in sql
        self.sent.append("namespaces")
        names = [n for n in names if "end" not in p or n <= p["end"]]
        counts = [self.namespaces[p["org"]][n] for n in names]
        return _Rows(
            [tuple(sum(c.get(n, 0) for c in counts) for n in integrity_census.NAMESPACE_COUNTS)]
        )


def _key(ns: str, agent: str, user: str, session: str, memory_key: str) -> Key:
    return (ns, agent, user, session, memory_key)


# Two orgs: one memory key in two sessions (a slice boundary may fall between them),
# breaches in both orgs, and an org with namespaces and no memory.
KEYS: dict[str, dict[Key, dict[str, int]]] = {
    "o1": {
        _key("n1", "a", "u", "s1", "k"): {"orphan_vectors": 1},
        _key("n1", "a", "u", "s2", "k"): {},
        _key("n1", "a", "u", "s2", "k2"): {"embed_pending": 2},
        _key("n1", "b", "-", "-", "k"): {"dim0_with_vector": 1},
        _key("n2", "a", "-", "-", "k"): {},
        _key("n2", "a", "-", "-", "k3"): {"divergent_entities": 3},
    },
    "o2": {_key("m", "a", "-", "-", f"k{i:02}"): {"high_with_embedding": i % 2} for i in range(9)},
}
NAMESPACES: dict[str, dict[str, dict[str, int]]] = {
    "o1": {"n1": {"live_ns_unregistered": 1, "live_rows_unregistered": 4}, "n2": {}},
    "o2": {"m": {}},
    "o3": {"g": {"orphan_graph_namespaces": 1}},
}
EXPECTED = {
    "embed_pending": 2,
    "divergent_entities": 3,
    "orphan_vectors": 1,
    "dim0_with_vector": 1,
    "tombstone_status_drift": 0,
    "active_past_valid_to": 0,
    "high_with_embedding": 4,
    "live_ns_unregistered": 1,
    "live_rows_unregistered": 4,
    "orphan_graph_namespaces": 1,
}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    integrity_census.forget()
    monkeypatch.setattr(settings, "otel_invariants_probe_s", 3600)
    monkeypatch.setattr(settings, "otel_invariants_namespaces_per_step", 500)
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
    walk = _walk(_Store(KEYS, NAMESPACES))
    assert walk.last == EXPECTED
    assert walk.totals == {}


def test_a_walk_interrupted_by_restarts_ends_with_the_totals_of_one_that_was_not() -> None:
    store = _Store(KEYS, NAMESPACES)
    walk = _walk(store, restart_every=2)
    assert walk.last == EXPECTED
    # A resumed process found its key again as the agent's passed-th.
    assert "agent_key_at" in store.sent
    # The stored row names no user, session or memory key.
    assert not any(re.search(r'"u"|"s1"|"s2"|"k\d*"', row) for row in store.rows)


def test_a_step_is_a_fixed_number_of_statements(monkeypatch: pytest.MonkeyPatch) -> None:
    """An org with 2,000 namespaces at 500 a step takes four namespace steps; a memory
    step reads its slice end, the slice and the agent's keys passed."""
    store = _Store({}, {"o": {f"n{i:04}": {"live_ns_unregistered": 1} for i in range(2000)}})
    integrity_census.step(store)  # the org's (empty) memory slice
    store.sent.clear()
    for _ in range(4):
        integrity_census.step(store)
    assert store.sent == ["state", "namespace_end", "namespaces", "store"] * 3 + [
        "state",
        "namespace_end",
        "namespaces",
        "next_org",
        "store",
    ]
    walk = integrity_census._parse(store.rows[-1])
    assert walk is not None and walk.last is not None
    assert walk.last["live_ns_unregistered"] == 2000
    store = _Store(KEYS)
    integrity_census.step(store)
    assert store.sent == ["state", "next_org", "slice_end", "slice", "agent_keys", "store"]


def test_the_next_walk_starts_once_the_probe_interval_has_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store(KEYS, NAMESPACES)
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
    store = _Store(KEYS, NAMESPACES)
    held = {"lease": True}
    monkeypatch.setattr(otel_probes, "_census_reads_here", lambda: held["lease"])
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: store)
    monkeypatch.setattr(otel_probes, "_probe_levels", lambda: {"mutations_pending": 0})
    monkeypatch.setattr(otel_probes, "_LEVELS_CACHE", {"at": 0.0, "value": None})
    monkeypatch.setattr(settings, "otel_invariants_step_s", 30)
    clock = {"t": 1000.0}
    monkeypatch.setattr(integrity_census.time, "monotonic", lambda: clock["t"])
    # The first slice of o1 holds an orphan vector: a first walk shows it at once.
    assert otel_probes._probe_invariants_cached() == {"orphan_vectors": 1, "mutations_pending": 0}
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
    class _Down:
        def query(self, *_a: Any, **_k: Any) -> Any:
            raise RuntimeError("ClickHouse away")

    integrity_census._HELD.walk = integrity_census.Walk(started=0, last={"orphan_vectors": 0})
    assert integrity_census.step_when_due(_Down()) == integrity_census._HELD.walk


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
    where = state_inputs().memory_key_slices.range_where("o", None, None, params)
    for sql in (
        integrity_census.slice_sql(where),
        integrity_census.namespace_sql(""),
        integrity_census.namespace_end_sql(""),
    ):
        for table in ("memory", "memory_embeddings", "entity_edges", "namespaces", "chunks"):
            for read in sql.split(f"FROM loom.{table}")[1:]:
                head = read.split("\n", 2)[:2]
                assert re.search(r"org = \{(slice_)?org:String\}", "".join(head)), (table, read)
    assert "org > {after:String}" in integrity_census.NEXT_ORG_SQL
    # One FINAL read of each of the two tables a slice joins, each read once.
    slice_sql = integrity_census.slice_sql(where)
    assert slice_sql.count("FROM loom.memory FINAL") == 1
    assert slice_sql.count("FROM loom.memory_embeddings FINAL") == 1
    assert "entity_vectors" not in slice_sql
    assert "GROUP BY org, namespace, agent, user_id, session_id, memory_key" in slice_sql
