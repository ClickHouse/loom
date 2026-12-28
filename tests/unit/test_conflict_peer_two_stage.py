"""The write-time conflict peer read is two statements, each sent once — stage A
takes at most `memory_conflict_candidates_max` of the namespace's nearest vectors from
its serving vector method (the shape the Quantized codec answers codes-first), stage B
reads the candidates' rows by sort key with the row-side filters. It never widens and
never scans the scope; the conflict gate reads the scope's pinned rows past a page that
left places empty when a row inside the reach may lie past it: every candidate of a scan
was inside the reach, or, on an indexed read, the index holds keys inside the reach that
it did not propose (`PeerKeys.reaches`). A Postgres-authority set's stage B reads the
candidates' heads instead. On a scope whose graph or clusters serve, stage A ranks the
live heads of the keys they propose alone. A read narrowed to a user or a session reads
the index when the writer holds at least `vector_filter_postfilter_min_share` of the
scope, and scans below it; a read under label removals scans. Each statement names the
peer read's step in the query log. The gate's read alone is the write's `conflict`
stage."""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.core import label_scope, naming
from server.core import request_work as rw
from server.core.vectors.index import state as index_state
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.app import conflicts as cf
from server.memory.app.retrieval import memory_vector_leg
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.memory.domain.search_types import SHARED_AGENT
from server.memory.store import conflict_candidates as conflict_candidates
from server.memory.store.reads import CURRENT_ROWS
from server.settings import Settings, settings
from tests.unit import clickhouse_local

_BASE = {
    "org": "o",
    "ns": "n",
    "mt": "semantic",
    "self_key": "me",
    "emb": [0.1, 0.2],
    "max_dist": 0.3,
    "dim": 2,
}


class _TwoStageCH:
    """Vectors (stage A) and live rows (stage B) kept apart, as in ClickHouse:
    a vector whose row is superseded / another type is in `vectors` only. `pinned`:
    the pinned rows of the write's type the pinned statement finds, with distances.
    `shared`: promoted copies' vectors (`scope = 'shared'`, agent `_shared`), which a
    stage A that does not ask for private vectors reads too, and which have no row."""

    def __init__(
        self,
        vectors: list[tuple[str, float]],
        live: set[str],
        pinned: Sequence[tuple[str, float]] = (),
        shared: Sequence[tuple[str, float]] = (),
    ) -> None:
        self.vectors = [("a", k, d) for k, d in vectors]
        self.shared = [(SHARED_AGENT, k, d) for k, d in shared]
        self.live = live
        self.pinned = list(pinned)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        params = params or {}
        self.calls.append((sql, params))
        if "m.pinned = 1" in sql:
            return [
                {**_pinned_row(k), "dist": d}
                for k, d in self.pinned
                if d <= float(params["max_dist"])
            ]
        if "loom.memory_embeddings FINAL" in sql and "JOIN" not in sql:
            read = self.vectors if "scope = 'private'" in sql else self.vectors + self.shared
            if "peer_keys" in params:  # a keyed stage A ranks the proposed keys alone
                proposed = {key for *_identity, key in params["peer_keys"]}
                read = [v for v in read if v[1] in proposed]
            return [
                {"namespace": "n", "agent": a, "user_id": "-", "session_id": "-"}
                | {"memory_key": k, "dist": d}
                for a, k, d in sorted(read, key=lambda v: v[2])[: int(params["k"])]
            ]
        if "{ids:Array(Tuple" in sql:
            return [
                {
                    "memory_id": f"id-{k}",
                    "memory_key": k,
                    "value": f"v {k}",
                    "pinned": False,
                    "namespace": n,
                    "agent": a,
                    "user_id": u,
                    "session_id": s,
                    "run_id": "-",
                    "valid_at": None,
                    "scope_tags": [],
                }
                for (n, a, u, s, k) in params["ids"]
                if a != SHARED_AGENT and k in self.live
            ]
        raise AssertionError(f"unexpected statement: {sql[:80]}")


def _pinned_row(key: str) -> dict[str, Any]:
    return {
        "memory_id": f"id-{key}",
        "memory_key": key,
        "value": f"v {key}",
        "pinned": 1,
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "valid_at": None,
        "scope_tags": [],
    }


def _run(ch: _TwoStageCH) -> list[dict[str, Any]]:
    return asyncio.run(cf.nearest_peer_rows(ch, dict(_BASE), write_scope=EVERYWHERE_KEY))


def test_the_nearest_live_rows_come_back_nearest_first_ties_by_key() -> None:
    ch = _TwoStageCH([("b", 0.10), ("a", 0.10), ("c", 0.05), ("far", 0.9)], {"a", "b", "c", "far"})
    out = _run(ch)
    assert [r["memory_key"] for r in out] == ["c", "a", "b"]
    assert all(r["dist"] <= 0.3 for r in out) and len(ch.calls) == 2


def _stage_a(ch: _TwoStageCH) -> list[int]:
    return [p["k"] for sql, p in ch.calls if "k" in p]


def test_stage_a_reads_once_at_the_candidates_max(monkeypatch: pytest.MonkeyPatch) -> None:
    """Vectors of superseded / other-type rows sit nearest: the write weighs the live
    peers among the first `memory_conflict_candidates_max` and reads no further."""
    monkeypatch.setattr(settings, "memory_conflict_candidates_max", 12)
    dead = [(f"dead{i:02d}", 0.01 + i * 0.001) for i in range(8)]
    alive = [(f"live{i:02d}", 0.2 + i * 0.001) for i in range(12)]
    ch = _TwoStageCH(dead + alive, {k for k, _ in alive})
    out = _run(ch)
    assert [r["memory_key"] for r in out] == [f"live{i:02d}" for i in range(4)]
    assert _stage_a(ch) == [12] and "LIMIT {k:UInt32}" in ch.calls[0][0]
    assert len(ch.calls) == 2 and len(ch.calls[1][1]["ids"]) == 12


def test_every_candidate_dead_answers_no_peer_after_one_read_of_each_stage() -> None:
    ch = _TwoStageCH([(f"d{i:04d}", 0.01) for i in range(3000)], set())
    assert _run(ch) == []
    assert _stage_a(ch) == [settings.memory_conflict_candidates_max]
    assert len(ch.calls) == 2, "no second stage A, no join"
    assert len(ch.calls[1][1]["ids"]) == settings.memory_conflict_candidates_max


def test_promoted_copies_near_the_write_leave_the_candidates_to_private_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A promoted copy's vector has no `loom.memory` row, so stage B never keeps it: a
    page of copies nearer than the live rows takes none of the candidates' places."""
    monkeypatch.setattr(settings, "memory_conflict_candidates_max", 12)
    copies = [(f"copy{i:02d}", 0.01 + i * 0.001) for i in range(12)]
    alive = [(f"live{i:02d}", 0.2 + i * 0.001) for i in range(4)]
    ch = _TwoStageCH(alive, {k for k, _ in alive}, shared=copies)
    assert [r["memory_key"] for r in _run(ch)] == [k for k, _ in alive]
    assert all(a == "a" for _n, a, *_ in ch.calls[1][1]["ids"])


def test_a_candidate_past_max_dist_ends_the_search() -> None:
    ch = _TwoStageCH([("x", 0.1), ("y", 0.5)] + [(f"z{i}", 0.6) for i in range(40)], {"x"})
    assert [r["memory_key"] for r in _run(ch)] == ["x"]
    assert len(_stage_a(ch)) == 1
    assert ch.calls[1][1]["ids"] == [("n", "a", "-", "-", "x")], "stage B reads the ones inside"


def _gate(monkeypatch: pytest.MonkeyPatch, ch: _TwoStageCH, user_id: str = "-") -> Any:
    """`check_on_commit` for a semantic write of `me` on `ch`, at threshold 0.85 with
    the resolver off, so the reach is a distance of 0.15."""

    async def threshold(*_a: Any, **_k: Any) -> float:
        return 0.85

    async def no_allowlist(*_a: Any, **_k: Any) -> dict[str, tuple[str, str]]:
        return {}

    monkeypatch.setattr(cf, "get_client", lambda: ch)
    monkeypatch.setattr(cf, "_resolve_threshold", threshold)
    monkeypatch.setattr(cf, "_allowlisted_keys", no_allowlist)
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", False)
    return asyncio.run(
        cf.check_on_commit(
            org="o",
            namespace="n",
            agent="a",
            memory_type="semantic",
            memory_key="me",
            new_value="deploys go out on fridays",
            new_embedding=[0.1, 0.2],
            new_user_id=user_id,
            resolved_policy="auto_reinforce",
            resolved_duplicate_threshold=0.97,
            write_scope=EVERYWHERE_KEY,
        )
    )


def test_a_close_pinned_row_past_the_candidates_still_refuses_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sixty nearer vectors of another type fill the candidate page inside the reach, so
    stage B keeps none of them: the gate reads the scope's pinned rows past the page, and
    the close pinned row of the write's type refuses the write."""
    other_type = [(f"other{i:02d}", 0.01 + i * 0.001) for i in range(60)]
    ch = _TwoStageCH(other_type, set(), pinned=[("rule", 0.1), ("far_rule", 0.5)])
    res = _gate(monkeypatch, ch)
    assert res.verdict == "rejected" and res.pinned_blocker_id == "id-rule"
    pinned = [sql for sql, _ in ch.calls if "m.pinned = 1" in sql]
    assert len(pinned) == 1 and "user_id = {scope_uid:String}" not in pinned[0]
    assert _stage_a(ch) == [settings.memory_conflict_candidates_max]


def test_a_named_users_pinned_row_past_the_candidates_is_read_in_its_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write that names its user reads its own pinned rows past a full page bounded to
    that user, beside the namespace's pinned rows for the foreign arm."""
    other_type = [(f"other{i:02d}", 0.01 + i * 0.001) for i in range(60)]
    ch = _TwoStageCH(other_type, set())
    _gate(monkeypatch, ch, user_id="alice")
    pinned = [(sql, p) for sql, p in ch.calls if "m.pinned = 1" in sql]
    scoped = [p for sql, p in pinned if "m.user_id = {scope_uid:String}" in sql]
    assert len(pinned) == 2 and len(scoped) == 1 and scoped[0]["scope_uid"] == "alice"


@pytest.mark.parametrize(
    ("vectors", "live"),
    [
        # the scope holds fewer vectors than the page: nothing lies past it
        ([(f"other{i}", 0.01) for i in range(5)], set()),
        # a candidate past the reach: every row past the page is farther
        ([(f"other{i:02d}", 0.01) for i in range(49)] + [("far", 0.5)], set()),
        # the page holds every peer the gate weighs
        ([(f"live{i:02d}", 0.01) for i in range(50)], {f"live{i:02d}" for i in range(50)}),
    ],
)
def test_the_pinned_rows_past_the_page_are_read_only_when_it_may_hide_one(
    monkeypatch: pytest.MonkeyPatch, vectors: list[tuple[str, float]], live: set[str]
) -> None:
    monkeypatch.setattr(settings, "memory_conflict_candidates_max", 50)
    ch = _TwoStageCH(vectors, live, pinned=[("rule", 0.1)])
    _gate(monkeypatch, ch)
    assert not [sql for sql, _ in ch.calls if "m.pinned = 1" in sql]


def test_a_read_without_pinned_never_reads_past_the_page() -> None:
    """Value-update links and key-identified types weigh no pinned row specially."""
    ch = _TwoStageCH([(f"other{i:02d}", 0.01) for i in range(60)], set(), pinned=[("rule", 0.1)])
    assert _run(ch) == [] and len(ch.calls) == 2


@pytest.mark.parametrize(("memory_type", "pinned_reads"), [("semantic", 1), ("decision", 0)])
def test_the_postgres_peer_read_reads_pinned_rows_past_the_page_as_the_gate_does(
    monkeypatch: pytest.MonkeyPatch, memory_type: str, pinned_reads: int
) -> None:
    """`peer_rows`, the Postgres authority's peer read, reads the pinned rows past a full
    page only for a type a pinned row refuses, as `_read_peers` does: a key-identified
    type sends no such statement."""
    ch = _TwoStageCH([(f"other{i:02d}", 0.01) for i in range(60)], set(), pinned=[("rule", 0.1)])
    monkeypatch.setattr(cf, "get_client", lambda: ch)
    asyncio.run(
        cf.peer_rows(
            org="o",
            namespace="n",
            memory_type=memory_type,
            memory_key="me",
            embedding=[0.1, 0.2],
            max_distance=0.3,
            user_id="-",
            write_scope=EVERYWHERE_KEY,
        )
    )
    assert len([sql for sql, _ in ch.calls if "m.pinned = 1" in sql]) == pinned_reads


@pytest.mark.parametrize(
    ("method", "quantized"),
    [("exact", False), ("codes_first", None), ("hnsw", None), ("ivf", None)],
)
def test_stage_a_reads_on_the_scopes_serving_method(
    monkeypatch: pytest.MonkeyPatch, method: str, quantized: bool | None
) -> None:
    """`exact` keeps the codes flag out of stage A whatever the deployment says; the other
    methods read the codes first where they apply, `hnsw` and `ivf` when their index does
    not serve the read."""
    built: list[tuple[int, bool | None, bool]] = []
    real = conflict_candidates._peer_candidates_sql

    def recording(
        limit: int, in_scope: str = "", *, quantized: bool | None = None, keyed: bool = False
    ) -> str:
        built.append((limit, quantized, keyed))
        return real(limit, in_scope, quantized=quantized, keyed=keyed)

    async def serving(org: str, namespace: str) -> str:
        assert (org, namespace) == ("o", "n")
        return method

    async def unserved(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(conflict_candidates, "_peer_candidates_sql", recording)
    monkeypatch.setattr(cf, "_serving_method", serving)
    monkeypatch.setattr(cf.memory_vector_leg, "peer_keys", unserved)
    _run(_TwoStageCH([("x", 0.1)], {"x"}))
    assert built == [(settings.memory_conflict_candidates_max, quantized, False)]


def _indexed(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    keys: Sequence[str] | None,
    beyond: float | None = None,
) -> list[dict[str, Any]]:
    """The scope serves `method`, and its index proposes `keys`, nearest first, the keys
    it did not propose from `beyond` on (None for `keys`: it does not serve the read);
    the calls `peer_keys` took."""
    asked: list[dict[str, Any]] = []

    async def serving(org: str, namespace: str) -> str:
        return method

    async def peer_keys(org: str, namespace: str, served: str, **kw: Any) -> Any:
        asked.append({"org": org, "namespace": namespace, "method": served, **kw})
        if keys is None:
            return None
        return memory_vector_leg.PeerKeys(tuple(("a", "-", "-", k) for k in keys), beyond)

    monkeypatch.setattr(cf, "_serving_method", serving)
    monkeypatch.setattr(cf.memory_vector_leg, "peer_keys", peer_keys)
    return asked


@pytest.mark.parametrize("method", ["hnsw", "ivf"])
def test_an_indexed_scope_ranks_the_live_heads_of_the_keys_its_index_proposes(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """The graph or the clusters propose the keys; stage A ranks only those keys' rows,
    exactly, at most `memory_conflict_candidates_max` of them, nearest first, and stage
    B receives no more ids. A key whose head is not live (another type, superseded) is
    dropped by stage B as on the scan, and a nearer row the index did not propose is
    not read."""
    from server.embedding import get_embedder

    monkeypatch.setattr(settings, "memory_conflict_candidates_max", 12)
    proposed = [f"near{i:02d}" for i in range(16)] + ["dead"]
    asked = _indexed(monkeypatch, method, proposed)
    vectors = [("unproposed", 0.001), ("dead", 0.002)] + [
        (f"near{i:02d}", 0.01 + i * 0.001) for i in range(16)
    ]
    ch = _TwoStageCH(vectors, {k for k, _ in vectors} - {"dead"})
    out = _run(ch)
    assert asked == [
        {
            "org": "o",
            "namespace": "n",
            "method": method,
            "model": get_embedder().model_name,
            "vector": _BASE["emb"],
            "limit": 12,
            "read_scope": WHOLE_NAMESPACE,
            "skipped": {"me"},
        }
    ]
    [(stage_a, sent_a)] = [(sql, p) for sql, p in ch.calls if "k" in p]
    assert sent_a["peer_keys"] == [("a", "-", "-", k) for k in proposed] and sent_a["k"] == 12
    assert "(agent, user_id, session_id, memory_key) IN {peer_keys:" in stage_a
    assert "LIMIT {k:UInt32}" in stage_a and "vector_search_use_quantized_codes" not in stage_a
    assert stage_a.rstrip().endswith("SETTINGS ignore_data_skipping_indices = 'memory_key_ngram'")
    [ids] = [p["ids"] for _sql, p in ch.calls if "ids" in p]
    assert len(ids) == 12 and "unproposed" not in {key for *_i, key in ids}
    assert [r["memory_key"] for r in out] == [f"near{i:02d}" for i in range(10)]


def test_a_narrowed_writer_asks_the_index_for_the_keys_of_its_own_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write that names its user hands its scope to the index read, which keeps the
    keys of that user alone, and a move's renamed key beside its own; stage A keeps the
    scope's own clause."""
    asked = _indexed(monkeypatch, "hnsw", ["x"])
    alice = ReadFilters(scope="own_user", user_id="alice", session_id=None)
    ch = _TwoStageCH([("x", 0.1)], {"x"})
    params = {**_BASE, "renamed_key": "old"}
    asyncio.run(cf.nearest_peer_rows(ch, params, alice, write_scope=EVERYWHERE_KEY))
    [read] = asked
    assert read["read_scope"] == alice and read["skipped"] == {"me", "old"}
    [stage_a] = [sql for sql, p in ch.calls if "k" in p]
    assert "peer_keys" in stage_a and "user_id = {scope_uid:String}" in stage_a


def test_an_index_that_proposes_no_key_sends_no_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _indexed(monkeypatch, "hnsw", [])
    ch = _TwoStageCH([("x", 0.1)], {"x"})
    assert _run(ch) == [] and ch.calls == []


@pytest.mark.parametrize("method", ["exact", "codes_first"])
def test_a_scope_its_scan_serves_asks_no_index(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A scan method proposes no key and needs none of the write's index inputs: the
    read with only the scope's parameters ranks the scope."""
    asked = _indexed(monkeypatch, method, ["x"])
    ch = _TwoStageCH([("x", 0.1)], {"x"})
    params = {"org": "o", "ns": "n", "max_dist": 0.3}
    asyncio.run(cf.nearest_peer_rows(ch, params, write_scope=EVERYWHERE_KEY))
    [stage_a] = [sql for sql, p in ch.calls if "k" in p]
    assert asked == [] and "peer_keys" not in stage_a


_SHADOW = label_scope.LabelScope(targets=("n",), shadows={naming.shadow_of("n"): (7,)})
_REMOVALS = label_scope.LabelScope(targets=("n",), unheld={"n": ("restricted",)})


@pytest.mark.parametrize(
    ("memory_type", "label"),
    [("semantic", _REMOVALS), ("semantic", _SHADOW), ("reflection", None)],
    ids=["label-removals", "readable-shadow", "type-left-out-of-the-index"],
)
def test_a_read_the_index_cannot_serve_scans_the_scope(
    monkeypatch: pytest.MonkeyPatch, memory_type: str, label: Any
) -> None:
    """The index holds the namespace's servable rows and no label column: a read under
    label removals the request does not hold, beside a readable shadow, or of a type no
    unfiltered search serves, asks it for nothing and reads the codes-first scan."""
    asked = _indexed(monkeypatch, "hnsw", ["x"])
    if label is not None:

        async def peer_label(*_a: Any) -> Any:
            return label

        monkeypatch.setattr(cf, "_peer_label", peer_label)
    ch = _TwoStageCH([("x", 0.1)], {"x"})
    params = {**_BASE, "mt": memory_type}
    asyncio.run(cf.nearest_peer_rows(ch, params, write_scope=EVERYWHERE_KEY))
    [stage_a] = [sql for sql, p in ch.calls if "k" in p]
    assert asked == [] and "peer_keys" not in stage_a
    assert "embedding.size0 = {dim:UInt16}" in stage_a


def test_a_close_pinned_row_past_the_proposed_keys_still_refuses_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The graph proposes the write's own key first, then twelve keys of another type
    inside the reach and more past them: the own key takes no place, so the page is
    full, and the gate reads the scope's pinned rows past it, whose close pinned row of
    the write's type refuses the write."""
    from server.memory.app.retrieval.memory_vector_leg import _candidate_count

    k = 12
    monkeypatch.setattr(settings, "memory_conflict_candidates_max", k)
    near = [(f"other{i:02d}", 0.01 + i * 0.001) for i in range(k + 4)]
    graph = [("me", 0.0), *near]
    rows = [
        {"agent": "a", "user_id": "-", "session_id": "-", "memory_key": key}
        | {"leg_name": "value", "distance": d}
        for key, d in graph
    ]
    count = _candidate_count(k) or 0
    rows += [rows[-1] | {"memory_key": f"far{i:03d}", "distance": 0.5} for i in range(count)]

    class _Verified:
        """A vouched graph of the namespace's `private` scope, within the rescoring
        bound."""

        def __init__(self) -> None:
            self.states = {("n", "private"): self}

        def refusal(self, namespace: str, scope: str = "", *, model: str, width: int) -> str:
            return ""

        def rescored_rows(self) -> int:
            return 0

    verified = _Verified()

    async def serving(org: str, namespace: str) -> str:
        return "hnsw"

    async def verified_states(*_a: Any) -> Any:
        return verified

    async def graph_read(*_a: Any, **kw: Any) -> list[dict[str, Any]]:
        assert kw["count"] == count
        return rows

    memory_vector_leg.reset_caches()
    monkeypatch.setattr(cf, "_serving_method", serving)
    monkeypatch.setattr(index_state, "verified_states", verified_states)
    monkeypatch.setattr(memory_vector_leg.repo, "leg_rows", graph_read)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    ch = _TwoStageCH(near, set(), pinned=[("rule", 0.1)])
    res = _gate(monkeypatch, ch)
    [sent_a] = [p for _sql, p in ch.calls if "peer_keys" in p]
    assert [key for *_identity, key in sent_a["peer_keys"]] == [key for key, _ in near[:k]]
    assert res.verdict == "rejected" and res.pinned_blocker_id == "id-rule"
    assert len([sql for sql, _ in ch.calls if "m.pinned = 1" in sql]) == 1


@pytest.mark.parametrize(
    ("beyond", "read"),
    [(0.12, True), (0.5, False), (None, False)],
    ids=["unproposed-keys-inside-the-reach", "unproposed-keys-past-it", "every-key-proposed"],
)
def test_the_pinned_rows_past_proposed_keys_are_read_when_the_index_holds_more_inside(
    monkeypatch: pytest.MonkeyPatch, beyond: float | None, read: bool
) -> None:
    """The proposed keys' rows are all inside the reach, of another type or dead: the
    gate reads the pinned rows past them when the index holds keys inside the reach it
    did not propose (`PeerKeys.reaches`), whatever stage A kept of the proposed ones."""
    monkeypatch.setattr(settings, "memory_conflict_candidates_max", 12)
    near = [(f"other{i:02d}", 0.01 + i * 0.001) for i in range(6)]
    _indexed(monkeypatch, "hnsw", [k for k, _ in near] + ["gone"], beyond)
    ch = _TwoStageCH(near, set(), pinned=[("rule", 0.1)])
    res = _gate(monkeypatch, ch)
    assert bool([sql for sql, _ in ch.calls if "m.pinned = 1" in sql]) is read
    assert (res.verdict == "rejected") is read


def test_every_statement_of_the_peer_read_names_its_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stage A, stage B, the pinned rows past a full page, the namespace's pinned rows a
    narrowed writer reads beside them, and the state the read waits on carry the
    request's tag with the peer read's step, once, so the query log tells the conflict
    read of a write from the rest of its request."""
    from server.core.ch import current_query_tag, set_query_tag

    tags: list[str] = []
    ch = _TwoStageCH([(f"other{i:02d}", 0.01) for i in range(60)], set(), pinned=[("rule", 0.1)])
    query_all = ch.query_all

    async def tagged(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        tags.append(current_query_tag())
        return await query_all(sql, params)

    serving, peer_label = cf._serving_method, cf._peer_label

    async def tagged_method(*a: Any) -> Any:
        tags.append(current_query_tag())
        return await serving(*a)

    async def tagged_label(*a: Any) -> Any:
        tags.append(current_query_tag())
        return await peer_label(*a)

    monkeypatch.setattr(ch, "query_all", tagged)
    monkeypatch.setattr(cf, "_serving_method", tagged_method)
    monkeypatch.setattr(cf, "_peer_label", tagged_label)
    alice = ReadFilters(scope="own_user", user_id="alice", session_id=None)
    set_query_tag("memory.set 0123abcd")
    try:
        asyncio.run(
            cf._scoped_and_pinned_peers(
                ch, dict(_BASE), alice, write_scope=EVERYWHERE_KEY, pinned=True
            )
        )
    finally:
        set_query_tag("")
    # The method, two labels, stage A, stage B, the scope's pinned rows past the page
    # and the namespace's.
    assert len(tags) == 7 and set(tags) == {f"memory.set 0123abcd {cf.PEER_STEP}"}


def test_a_full_precision_stage_a_sends_no_codes_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    exact = conflict_candidates._peer_candidates_sql(50, quantized=False)
    assert "vector_search_use_quantized_codes" not in exact
    assert exact.rstrip().endswith(
        "SETTINGS merge_tree_min_rows_for_concurrent_read = "
        f"{settings.vector_scan_concurrent_read_min_rows}"
    )
    assert "LIMIT {k:UInt32}" in exact and "ORDER BY dist ASC" in exact


@pytest.mark.parametrize(
    ("values", "serving"),
    [
        (None, "codes_first"),  # an unreadable state: the class's scan
        ({}, "codes_first"),  # no row: the class default
        ({("n", "method"): "hnsw"}, "codes_first"),  # a graph memory does not serve
        ({("n", "method"): "brute_force"}, "codes_first"),
        ({("n", "method"): "exact"}, "exact"),
        ({("n", "method/memory/private"): "exact", ("n", "method"): "hnsw"}, "exact"),
        ({("n2", "method"): "exact"}, "codes_first"),  # another namespace's row
    ],
)
def test_the_serving_method_is_the_private_memory_scopes(
    monkeypatch: pytest.MonkeyPatch, values: dict[tuple[str, str], str] | None, serving: str
) -> None:
    async def slot_values(spec: Any, org: str) -> index_state.SlotValues | None:
        assert spec.state_table == "loom.memory_vector_state" and org == "o"
        return None if values is None else index_state.SlotValues(values)

    monkeypatch.setattr(index_state, "slot_values", slot_values)
    monkeypatch.setattr(settings, "vector_method_default_memory", "codes_first")
    assert asyncio.run(cf._serving_method("o", "n")) == serving


def test_the_gate_read_alone_is_the_writes_conflict_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The conflict gate's read charges its own wall to `conflict`, which the threshold
    watch reads, and what the write did before it to no stage."""

    async def slot_values(spec: Any, org: str) -> None:
        return None

    async def gate_read() -> rw.RequestWork:
        bag = rw.begin()
        bag.last_mark -= 5.0  # the write's five seconds before its conflict check
        await cf.nearest_peer_rows(ch, dict(_BASE), write_scope=EVERYWHERE_KEY, pinned=True)
        return bag

    monkeypatch.setattr(index_state, "slot_values", slot_values)
    ch = _TwoStageCH([("a", 0.1)], {"a"})
    bag = asyncio.run(gate_read())
    assert set(bag.stage_ms) == {"conflict"} and bag.stage_ms["conflict"] < 5000
    assert [leg.rsplit("|", 1)[1] for leg in bag.vector_legs] == ["conflict"]


@pytest.mark.parametrize("value", [conflict_candidates.PEER_LIMIT - 1, 1001])
def test_the_candidates_max_is_bounded(value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(memory_conflict_candidates_max=value)


def test_the_candidates_max_can_hold_every_peer_the_check_weighs() -> None:
    peers = conflict_candidates.PEER_LIMIT
    assert Settings(memory_conflict_candidates_max=peers).memory_conflict_candidates_max == peers


def test_the_gates_own_stage_a_reads_every_type() -> None:
    assert "memory_type" not in conflict_candidates._peer_candidates_sql(32)


def test_the_pinned_arm_takes_type_from_the_memory_row_never_the_vector() -> None:
    sql = conflict_candidates.pinned_peers_sql()
    assert "m.pinned = 1" in sql and "m.memory_type" in sql
    # Every type read is the memory row's (`m.`); a bare one would be the vector row's.
    assert not re.search(r"(?<![.\w])memory_type", sql)
    assert "LIMIT 10" in sql
    # `pinned_skip` prunes under FINAL, and the exact mode keeps a newer unpinned version.
    assert sql.rstrip().endswith(
        "SETTINGS use_skip_indexes_if_final = 1, use_skip_indexes_if_final_exact_mode = 1"
    )


def test_stage_a_keeps_the_codes_first_shape_and_never_decodes_the_column() -> None:
    sql = conflict_candidates._peer_candidates_sql(32)
    assert "ORDER BY dist ASC" in sql and "LIMIT {k:UInt32}" in sql
    assert "embedding.size0 = {dim:UInt16}" in sql
    # length()/notEmpty() read the full-precision column: codes-first off.
    assert "length(embedding)" not in sql and "notEmpty(embedding)" not in sql
    assert "value" not in sql and "JOIN" not in sql
    assert "memory_key != {self_key:String}" in sql
    rows = conflict_candidates._PEER_ROWS_SQL
    assert "PREWHERE" in rows and "memory_type = {mt:String}" in rows
    assert "status IN ('active', 'conflicted')" in rows and "tombstoned_at IS NULL" in rows


def test_a_renamed_key_is_excluded_by_every_peer_statement_and_only_when_named() -> None:
    """The destination write of a move stands for the row it renames. A peer statement
    that leaves the clause out weighs that row, and the write merges into it."""
    renaming = {**_BASE, "renamed_key": "old"}
    for params, clause in (
        (renaming, " AND memory_key != {renamed_key:String}"),
        (dict(_BASE), ""),
    ):
        ch = _TwoStageCH([(f"d{i:04d}", 0.01) for i in range(3000)], set())
        asyncio.run(cf.nearest_peer_rows(ch, params, write_scope=EVERYWHERE_KEY))
        stage_a = [sql for sql, p in ch.calls if "k" in p]
        assert len(stage_a) == 1 and ("{renamed_key:String}" in stage_a[0]) == bool(clause)
        assert clause in stage_a[0] and "memory_key != {self_key:String}" in stage_a[0]
        assert conflict_candidates.not_renamed_key(params) == clause
        pinned = conflict_candidates.pinned_peers_sql(
            conflict_candidates.not_renamed_key(params, "m")
        )
        # Both reads of the pinned rows: the keys whose vectors are read, and the rows.
        assert pinned.count("m.memory_key != {renamed_key:String}") == (2 if clause else 0)
        assert pinned.count("m.memory_key != {self_key:String}") == 2


def test_a_check_after_its_own_insert_weighs_only_rows_stored_before_it() -> None:
    """Stage B of a check made once its row is in keeps pinned rows and rows stored before
    it, by `updated_at` and then `version`; any other check adds nothing. Stage A, whose
    vector rows a status mirror re-emits at later versions, is left as it is. The filter
    of the rows a search serves holds either way, so a row past its end is no peer."""
    inserted = {**_BASE, "before_s": 1_800_000_000, "before_version": 42}
    for params, filtered in ((inserted, True), (dict(_BASE), False)):
        ch = _TwoStageCH([("near", 0.01)], {"near"})
        asyncio.run(cf.nearest_peer_rows(ch, params, write_scope=EVERYWHERE_KEY))
        [stage_a] = [sql for sql, p in ch.calls if "k" in p]
        [(stage_b, sent)] = [(sql, p) for sql, p in ch.calls if "ids" in p]
        assert "before_version" not in stage_a
        clause = conflict_candidates.written_before(params)
        assert (clause in stage_b) and bool(clause) is filtered
        assert CURRENT_ROWS in stage_b
        assert ("{before_version:UInt64}" in stage_b) is filtered
        if filtered:
            assert (sent["before_s"], sent["before_version"]) == (1_800_000_000, 42)
            assert "pinned OR (toUnixTimestamp(updated_at), version)" in clause


def test_a_postgres_head_is_dated_by_its_updated_at() -> None:
    """A head read from the Postgres authority is a peer of a check made once its row is in
    as the clause dates a ClickHouse row: by its `updated_at` second, then its version. A
    revision of a key first written long before keeps that `created_at`, and is no peer of a
    check whose row was stored before the revision."""
    inserted = {"before_s": 1_800_000_000, "before_version": 42}
    first = datetime.fromtimestamp(1_700_000_000, UTC).replace(tzinfo=None)

    def head(updated_s: int, version: int, *, pinned: bool = False) -> dict[str, Any]:
        updated = datetime.fromtimestamp(updated_s, UTC).replace(tzinfo=None)
        return {"created_at": first, "updated_at": updated, "version": version, "pinned": pinned}

    assert conflict_candidates.head_written_before(head(1_799_999_999, 99), inserted)
    assert conflict_candidates.head_written_before(head(1_800_000_000, 41), inserted)
    assert not conflict_candidates.head_written_before(head(1_800_000_000, 42), inserted)
    assert not conflict_candidates.head_written_before(head(1_800_000_001, 7), inserted)
    assert conflict_candidates.head_written_before(head(1_800_000_001, 7, pinned=True), inserted)
    assert conflict_candidates.head_written_before(head(1_800_000_001, 7), {})


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_stage_b_after_its_own_insert_keeps_pinned_rows_and_rows_stored_before_it() -> None:
    """Fails when the comparison or its pinned arm is wrong: in the check's own second only
    a lower version was stored before it, an earlier second was whatever its version, and a
    later row is a peer only when pinned, however long before its key was first written. Run
    on clickhouse-local, as the server sends it."""
    before_s, before_version = 1_800_000_000, 42
    rows = {
        "same_second_lower": (0, 41, 0),
        "same_second_higher": (0, 43, 0),
        "earlier_second_higher": (-1, 99, 0),
        "later_second": (1, 1, 0),
        "later_second_pinned": (1, 1, 1),
    }
    ch = _TwoStageCH([(k, 0.01) for k in rows], set(rows))
    params = {**_BASE, "before_s": before_s, "before_version": before_version}
    asyncio.run(cf.nearest_peer_rows(ch, params, write_scope=EVERYWHERE_KEY))
    [(stage_b, sent)] = [(sql, p) for sql, p in ch.calls if "ids" in p]
    values = ", ".join(
        f"('o', 'n', 'a', '-', '-', '{k}', 'semantic', 'v {k}', {pinned}, 'active', "
        f"toDateTime({before_s - 60}, 'UTC'), toDateTime({before_s + ds}, 'UTC'), {version})"
        for k, (ds, version, pinned) in rows.items()
    )
    insert = (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_type, value, pinned, status, created_at, updated_at, version) VALUES {values}"
    )
    got = clickhouse_local.run([clickhouse_local.ddl("memory"), insert], stage_b, sent)
    assert sorted(r["memory_key"] for r in got) == [
        "earlier_second_higher",
        "later_second_pinned",
        "same_second_lower",
    ]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(("k", "ranked"), [(10, ["near", "far"]), (1, ["near"])])
def test_a_keyed_stage_a_ranks_the_live_heads_of_the_proposed_keys_alone(
    k: int, ranked: list[str]
) -> None:
    """Fails when the keyed statement ranks a key by a version its head replaced, keeps a
    key whose head is tombstoned, of another width or of the shared scope, reads a row the
    index did not propose (another key, or the same key of another user), or ranks the
    write's own key. Run on clickhouse-local, against the production table."""
    dim = 3072
    # (key, user, scope, version, angle from the write's vector, dim, tombstoned)
    rows = [
        ("near", "-", "private", 1, 0.0, dim, False),
        ("near", "-", "private", 2, 0.2, dim, False),
        ("far", "-", "private", 1, 0.6, dim, False),
        ("gone", "-", "private", 1, 0.05, dim, False),
        ("gone", "-", "private", 2, 0.05, dim, True),
        ("me", "-", "private", 1, 0.01, dim, False),
        ("narrow", "-", "private", 1, 0.01, 1536, False),
        ("shared", "-", "shared", 1, 0.0, dim, False),
        ("near", "u2", "private", 1, 0.0, dim, False),
        ("unproposed", "-", "private", 1, 0.0, dim, False),
    ]
    values = ", ".join(
        f"('o', 'n', 'a', '{user}', '-', '{key}', 'semantic', '{scope}', 'x', 'm', {version}, "
        f"{width}, arrayResize([cos({angle}), sin({angle})], {dim}, 0), "
        f"arrayWithConstant({dim}, 0), {'now()' if gone else 'NULL'})"
        for key, user, scope, version, angle, width, gone in rows
    )
    insert = (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_type, scope, content_excerpt, embedding_model, version, "
        f"embedding_dim, embedding, memory_key_embedding, tombstoned_at) VALUES {values}"
    )
    setup = [*clickhouse_local.EMBEDDINGS, insert]

    class _LocalCH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return clickhouse_local.run(setup, sql, params)

    keys = [("a", "-", "-", key) for key in ("near", "far", "gone", "me", "narrow", "shared")]
    params = {"org": "o", "ns": "n", "self_key": "me", "emb": [1.0] + [0.0] * (dim - 1)}
    got = asyncio.run(
        conflict_candidates.peer_candidates(
            _LocalCH(),
            {**params, "dim": dim},
            "",
            k,
            label=label_scope.every_row("n"),
            method="hnsw",
            keys=keys,
        )
    )
    assert [r["memory_key"] for r in got] == ranked
    # The head's distance, not its older version's (which matched the write exactly).
    assert float(got[0]["dist"]) == pytest.approx(1 - math.cos(0.2), abs=1e-3)


def test_a_check_given_its_insert_binds_it_for_its_peer_read(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []

    async def peers(_ch: Any, params: dict[str, Any], *_: Any, **__: Any) -> list[Any]:
        seen.append(params)
        return []

    monkeypatch.setattr(cf, "get_client", lambda: object())
    monkeypatch.setattr(cf, "_scoped_and_pinned_peers", peers)
    for inserted in ((1_800_000_000, 42), None):
        asyncio.run(
            cf._read_peers(
                "o",
                "n",
                memory_type="semantic",
                memory_key="me",
                embedding=[0.1, 0.2],
                threshold=0.8,
                scope=None,
                write_scope=EVERYWHERE_KEY,
                inserted=inserted,
            )
        )
    assert (seen[0]["before_s"], seen[0]["before_version"]) == (1_800_000_000, 42)
    assert "before_version" not in seen[1]


def test_the_pinned_arm_of_a_check_inside_a_move_excludes_the_renamed_key() -> None:
    """`_own_keys` names the renamed key only inside `renaming`, and the pinned
    statement a narrowed writer adds carries its clause."""
    seen: list[tuple[str, dict[str, Any]]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            seen.append((sql, params))
            return []

    assert cf._own_keys("new") == {"self_key": "new"}
    with cf.renaming("old"):
        params = {**_BASE, **cf._own_keys("new")}
        asyncio.run(cf._foreign_pinned_rows(_CH(), params, None, write_scope=EVERYWHERE_KEY))
    assert cf._own_keys("new") == {"self_key": "new"}
    (sql, sent), *_ = seen
    assert (sent["self_key"], sent["renamed_key"]) == ("new", "old")
    assert "m.memory_key != {renamed_key:String}" in sql


def _head(key: str, **more: Any) -> dict[str, Any]:
    """A candidate's Postgres head: live, active, of the write's type, embedded."""
    return {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_id": f"id-{key}",
        "memory_type": "semantic",
        "status": "active",
        "value": f"v {key}",
        "pinned": 0,
        "run_id": "-",
        "valid_at": None,
        "tags": [],
        "sensitivity": "",
        "redacted_at": None,
        "tombstoned_at": None,
        **more,
    }


def _from_heads(
    monkeypatch: pytest.MonkeyPatch,
    ch: _TwoStageCH,
    heads: dict[str, dict[str, Any]],
    **inserted: int,
) -> tuple[list[dict[str, Any]], list[tuple[str, ...]]]:
    """`nearest_peer_rows` with stage B from `heads` (a deleted head is absent, as
    `heads_by_keys` leaves it out), and the keys it asked for. `inserted`: the check is made
    once its own row is in (`before_s`, `before_version`)."""
    from server.memory.store import pg_memory

    asked: list[tuple[str, ...]] = []

    async def heads_by_keys(keys: list[tuple[str, ...]], **_kw: Any) -> dict[Any, Any]:
        asked.extend(keys)
        return {k: heads[k[5]] for k in keys if k[5] in heads}

    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    out = asyncio.run(
        cf.nearest_peer_rows(ch, {**_BASE, **inserted}, write_scope=EVERYWHERE_KEY, from_heads=True)
    )
    return out, asked


def test_stage_b_from_the_heads_keeps_what_the_row_statement_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The heads of the candidates inside the reach, in place of the `loom.memory` read:
    another type, a retired head, a deleted one, one with no search document and one of
    another scope key are left out, and a head's stage and scope tags are read as the
    statement's SQL twins compute them."""
    near = ["keep", "idea", "other_type", "retired", "high", "gone", "session"]
    ch = _TwoStageCH([(k, 0.01 * (i + 1)) for i, k in enumerate(near)] + [("far", 0.9)], set())
    heads = {
        "keep": _head("keep", status="conflicted"),
        "idea": _head("idea", tags=["decision:proposed"]),
        "other_type": _head("other_type", memory_type="procedural"),
        "retired": _head("retired", status="superseded"),
        "high": _head("high", sensitivity="high"),
        "session": _head("session", tags=["scope:session"]),
    }
    out, asked = _from_heads(monkeypatch, ch, heads)
    assert [r["memory_key"] for r in out] == ["keep", "idea"]
    assert [(r["undecided"], r["scope_tags"], r["dist"]) for r in out] == [
        (False, [], 0.01),
        (True, [], 0.02),
    ]
    assert out[0]["memory_id"] == "id-keep" and out[0]["value"] == "v keep"
    assert [k[5] for k in asked] == near, "every candidate inside the reach, none past it"
    assert len(ch.calls) == 1 and "{ids:" not in ch.calls[0][0], "no row read in ClickHouse"


def test_stage_b_from_the_heads_after_its_own_insert_keeps_pinned_rows_and_rows_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the heads are not held to the rule the statement applies
    (`written_before`): in the check's own second only a lower version was stored before it,
    an earlier second was whatever its version, and a later head is a peer only when
    pinned."""
    before_s, before_version = 1_800_000_000, 42
    rows = {
        "same_second_lower": (0, 41, 0),
        "same_second_higher": (0, 43, 0),
        "earlier_second_higher": (-1, 99, 0),
        "later_second": (1, 1, 0),
        "later_second_pinned": (1, 1, 1),
    }
    ch = _TwoStageCH([(k, 0.01) for k in rows], set())
    heads = {
        k: _head(
            k,
            # each key first written an hour before the check's row, revised as the row says
            created_at=_utc(before_s - 3600),
            updated_at=_utc(before_s + ds),
            version=version,
            pinned=pinned,
        )
        for k, (ds, version, pinned) in rows.items()
    }
    out, _ = _from_heads(monkeypatch, ch, heads, before_s=before_s, before_version=before_version)
    assert sorted(r["memory_key"] for r in out) == [
        "earlier_second_higher",
        "later_second_pinned",
        "same_second_lower",
    ]
    everyone, _ = _from_heads(monkeypatch, ch, heads)
    assert len(everyone) == len(rows), "a check before its insert weighs every head"


def _utc(seconds: int) -> datetime:
    """A naive UTC time, as a head stores it, at the whole `seconds`."""
    return datetime.fromtimestamp(seconds, UTC).replace(tzinfo=None)


def test_dropped_heads_leave_fewer_peers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Candidates whose heads stage B drops leave their places empty: stage A is not read
    again."""
    monkeypatch.setattr(settings, "memory_conflict_candidates_max", 16)
    dead = [(f"dead{i:02d}", 0.01 + i * 0.001) for i in range(12)]
    alive = [(f"live{i:02d}", 0.2 + i * 0.001) for i in range(12)]
    ch = _TwoStageCH(dead + alive, set())
    heads = {k: _head(k) for k, _ in alive}
    out, asked = _from_heads(monkeypatch, ch, heads)
    assert [r["memory_key"] for r in out] == [f"live{i:02d}" for i in range(4)]
    assert [p["k"] for _, p in ch.calls] == [16] and len(asked) == 16


def _peer_columns(sql: str) -> str:
    """The columns a peer statement reads of its rows: its outer SELECT up to the first
    FROM of `loom.memory`."""
    return sql.split("FROM loom.memory", 1)[0]


@pytest.mark.parametrize("stored", ["external", "asserted", ""])
def test_a_peer_carries_the_class_its_row_was_stored_with(stored: str) -> None:
    """The peer reads, a Postgres head and the conflict peer keep the row's class, which a
    write's `peers` names when it is copied, so a copied peer's excerpt is fenced. Fails
    when either statement stops reading the column, or a step on the way drops it."""
    for sql in (conflict_candidates._PEER_ROWS_SQL, conflict_candidates.pinned_peers_sql()):
        assert re.search(r"\bsource_class\b", _peer_columns(sql)), sql
    head = {
        "memory_id": "11111111-1111-1111-1111-111111111111",
        "memory_key": "k",
        "value": '"Deploys happen on Tuesday"',
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "source_class": stored,
    }
    peer = cf._peer_of({**cf.peer_row(head), "dist": 0.1})
    assert peer.source_class == stored
