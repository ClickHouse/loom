"""The statements of the memory vector index build, run on clickhouse-local against the
tables as schemas/schema.sql has them.

A defect these fail on: a fill that copies a tombstone, a status or a type an unfiltered
search does not serve, a stub, another model or width, or an older version under a
deleted head; a fill that copies a row twice; a walk whose cursor skips or repeats a
key; a dead row (a superseded version, the version under a tombstone, a key the source
no longer holds) counted live, or a live head counted dead; a recall check that compares
the vector's own key or reads across the scopes' partitions; partition rows not
told apart by scope; a key row for a head whose key vector has another width, a key row
that carries the value vector, a recall check that mixes the legs, a spread that leaves
the smaller leg out, a search's candidates that read another scope or return a key
once per row, and a write's rows that fold a key's legs, or a count of its writer's rows
that counts key rows or another user's.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.core.vectors.index import warm
from server.memory.store import vector_index as repo
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
_USE = ["USE loom"]
WIDTH = 3072
# A build unit is one scope of a namespace: every statement of the build reads its rows.
SPAN = {"org": "o", "ns": "n", "model": "m", "dim": WIDTH, "scope": "private"}

# One search document version: its identity, its version, what the row predicate reads,
# and its vector, the unit vector along `axis` turned by `turn` towards the next axis. A
# stub has `embedding_dim` 0 and the codec's placeholder width. Its key vector is built
# the same way from `kaxis` and `kturn`, at the codec's width whatever `kdim` says.
_ROW = (
    "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, scope, "
    "memory_key, memory_type, embedding_model, embedding_dim, embedding, version, status, "
    "tombstoned_at, created_at, memory_key_embedding_dim, memory_key_embedding) "
    "SELECT 'o', {ns:String}, {agent:String}, 'u', 's', "
    "{scope:String}, {key:String}, {type:String}, {model:String}, {dim:UInt16}, "
    "arrayMap(i -> toFloat32(multiIf(i = {axis:UInt32}, 1, "
    "i = {axis:UInt32} + 1, {turn:Float32}, 0)), range(3072)), {v:UInt64}, {status:String}, "
    "if({tomb:Bool}, now(), NULL), toDateTime('2026-01-01 00:00:00'), {kdim:UInt16}, "
    "arrayMap(i -> toFloat32(({kdim:UInt16} > 0) * multiIf(i = {kaxis:UInt32}, 1, "
    "i = {kaxis:UInt32} + 1, {kturn:Float32}, 0)), range(3072))"
)


class _Local:
    """The tables kept under `path`, each statement a clickhouse-local run."""

    def __init__(self, path: Path) -> None:
        self.path = path
        tables = (
            "memory_embeddings",
            "memory_vectors",
            "memory_vectors_staging",
            "memory_vector_state",
        )
        run(["SET enable_quantized_codec = 1", *(ddl(t) for t in tables)], "SELECT 1", path=path)

    def run(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        return run(_USE, sql, params, path=self.path)

    def row(self, key: str, v: int, **over: Any) -> None:
        values = {
            "ns": "n",
            "agent": "a",
            "scope": "private",
            "key": key,
            "type": "semantic",
            "model": "m",
            "dim": WIDTH,
            "axis": 0,
            "turn": 0.0,
            "v": v,
            "status": "active",
            "tomb": False,
            # No key vector: the head takes its value row alone.
            "kdim": 0,
            "kaxis": 0,
            "kturn": 0.0,
        }
        self.run(_ROW, **{**values, **over})


def _cursor(scope: str, agent: str, key: str) -> str:
    return json.dumps([scope, agent, "u", "s", key])


def _all() -> dict[str, str]:
    return {"after": "", "upto": _cursor("shared", "~", "~")}


def _params(after: str, upto: str | None = None, scope: str = "private") -> dict[str, Any]:
    out: dict[str, Any] = {**SPAN, "scope": scope, "after": repo.parse_cursor(after)}
    if upto is not None:
        out["upto"] = repo.parse_cursor(upto)
    return out


_INDEXED = (
    "SELECT toString(scope) AS scope, agent, memory_key, version, created_at, "
    "length(embedding) AS width FROM loom.memory_vectors ORDER BY scope, agent, memory_key, "
    "version"
)


@needs_clickhouse
def test_the_fill_copies_the_servable_heads_of_the_build_model_and_width_once(
    tmp_path: Path,
) -> None:
    ch = _Local(tmp_path)
    ch.row("live", 1)
    ch.row("revised", 1)
    ch.row("revised", 2, axis=2)
    ch.row("deleted", 1)
    ch.row("deleted", 2, tomb=True)  # a tombstone over a live version: nothing copied
    ch.row("superseded", 1, status="superseded")
    ch.row("reflection", 1, type="reflection")
    ch.row("stub", 1, dim=0)
    ch.row("other-model", 1, model="m2")
    ch.row("other-ns", 1, ns="n2")
    ch.row("promoted", 1, agent="_shared", scope="shared")
    params = _params("", _all()["upto"])
    # The private scope's build copies its own heads alone.
    assert int(ch.run(repo.MISSING, **params)[0]["n"]) == 2
    ch.run(repo.FILL, **params, rows=1)  # the limit bounds a statement by rows
    assert int(ch.run(repo.MISSING, **params)[0]["n"]) == 1
    ch.run(repo.FILL, **params, rows=9)
    ch.run(repo.FILL, **params, rows=9)  # run again, it copies nothing
    assert [r["scope"] for r in ch.run(_INDEXED)] == ["private", "private"]
    shared = _params("", _all()["upto"], scope="shared")
    assert int(ch.run(repo.MISSING, **shared)[0]["n"]) == 1
    ch.run(repo.FILL, **shared, rows=9)
    indexed = ch.run(_INDEXED)
    assert [(r["scope"], r["memory_key"], int(r["version"])) for r in indexed] == [
        ("private", "live", 1),
        ("private", "revised", 2),
        ("shared", "promoted", 1),
    ]
    assert {r["width"] for r in indexed} == {WIDTH}
    assert {str(r["created_at"]) for r in indexed} == {"2026-01-01 00:00:00"}
    assert int(ch.run(repo.MISSING, **params)[0]["n"]) == 0


@needs_clickhouse
def test_a_walk_moves_along_the_cursor_and_counts_dead_rows(tmp_path: Path) -> None:
    ch = _Local(tmp_path)
    for key in ("k1", "k2", "k3"):
        ch.row(key, 1)
    ch.row("k3", 2, axis=3)  # a second version of one cursor value
    ch.row("other-scope", 1, agent="_shared", scope="shared")  # no row of the private walk
    end = ch.run(
        repo.BATCH_END,
        org="o",
        ns="n",
        model="m",
        scope="private",
        after=repo.parse_cursor(""),
        n=2,
    )[0]
    assert end["upto"] == ["private", "a", "u", "s", "k2"] and int(end["n"]) == 2
    tail = ch.run(
        repo.BATCH_END,
        org="o",
        ns="n",
        model="m",
        scope="private",
        after=repo.parse_cursor(_cursor("private", "a", "k2")),
        n=9,
    )[0]
    assert tail["upto"] == ["private", "a", "u", "s", "k3"] and int(tail["n"]) == 2
    ch.run(repo.FILL, **_params("", _all()["upto"]), rows=9)
    # Revise k1 (its index row dies), tombstone k2 (dies), and leave a key the source
    # no longer holds.
    ch.row("k1", 2, axis=5)
    ch.row("k2", 2, tomb=True)
    ch.run(
        "INSERT INTO loom.memory_vectors (org, namespace, agent, user_id, session_id, scope, "
        "embedding_model, memory_key, version, created_at, embedding) SELECT 'o', 'n', 'a', "
        "'u', 's', 'private', 'm', 'z-gone', 1, now(), arrayMap(i -> toFloat32(i = 0), "
        "range(3072)) SETTINGS materialize_skip_indexes_on_insert = 0"
    )
    counted = ch.run(repo.COUNTS, **_params("", _cursor("private", "a", "k3")))[0]
    assert {k: int(counted[k]) for k in ("n", "keys", "dead")} == {"n": 3, "keys": 3, "dead": 2}
    tail_counts = ch.run(repo.COUNTS_TAIL, **_params(_cursor("private", "a", "k3")))[0]
    assert {k: int(tail_counts[k]) for k in ("n", "keys", "dead")} == {"n": 1, "keys": 1, "dead": 1}


@needs_clickhouse
def test_the_recall_check_reads_one_scope_without_the_vectors_own_key(tmp_path: Path) -> None:
    ch = _Local(tmp_path)
    ch.row("own", 1)
    ch.row("own", 2)  # a metadata copy: the same vector, a new version
    ch.row("near", 1, turn=0.1)
    ch.row("far", 1, turn=0.5)
    ch.row("promoted", 1, agent="_shared", scope="shared")
    for scope in ("private", "shared"):
        ch.run(repo.FILL, **_params("", _all()["upto"], scope), rows=9)
        ch.run(repo.FILL_STAGING, **_params("", _all()["upto"], scope), rows=9)
    ch.run(
        "INSERT INTO loom.memory_vectors_staging SELECT * FROM loom.memory_vectors_staging "
        "WHERE memory_key = 'own' SETTINGS materialize_skip_indexes_on_insert = 0"
    )  # the own key's head, which the staging table now holds twice
    store = repo.ScopeStore("private")
    of = store._stored("o", "n", "m", ("private", "a", "u", "s", "own", 2, "value"))
    rows = ch.run(repo.NEAREST_KEYS_STAGING, **of, c=160, k=20)
    assert [(r["memory_key"], int(r["version"])) for r in rows] == [("near", 1), ("far", 1)]
    # The staged keys the exact scan keeps are those of the vector's scope alone: three
    # in the private partition, the shared one's left unread.
    one_scope = " SETTINGS max_rows_in_set = 3, set_overflow_mode = 'throw'"
    exact = ch.run(repo.EXACT_NEIGHBOURS_STAGING["value"] + one_scope, **of, dim=WIDTH, k=10)
    assert [(r["memory_key"], int(r["version"])) for r in exact] == [("near", 1), ("far", 1)]
    # The warm-up reads the graph of the scope's partition on the one server, which
    # answers once with its clock's time.
    warmed = ch.run(warm.WARM_SQL.replace("{replicas}", f"({repo.WARM_EACH})"), **of, c=160)
    assert len(warmed) == 1 and float(warmed[0]["at"]) > 0
    # The sample draws each staged key of the scope once, the own key, which the staging
    # table holds twice, too; the shared scope's key is its own build's.
    sampled = ch.run(repo.SAMPLE_STAGING, org="o", ns="n", model="m", scope="private", n=30)
    keys = [(r["scope_name"], r["memory_key"]) for r in sampled]
    assert sorted(keys) == [("private", "far"), ("private", "near"), ("private", "own")]
    held = ch.run(
        repo.HELD_KEYS_STAGING,
        org="o",
        ns="n",
        model="m",
        scope="private",
        keys=[
            ("private", "a", "u", "s", "near", 1, "value"),
            ("private", "a", "u", "s", "near", 1, "key"),  # a leg it does not hold
            ("private", "a", "u", "s", "gone", 1, "value"),
        ],
    )
    assert int(held[0]["n"]) == 1
    for scope in ("private", "shared"):
        ids = ch.run(repo.PARTITION_IDS, org="o", ns="n", model="m", scope=scope)
        assert [r["scope"] for r in ids] == [scope]


_LEGS = (
    "SELECT memory_key, toString(leg) AS leg, embedding[1] AS first, embedding[3] AS third "
    "FROM loom.memory_vectors ORDER BY memory_key, leg"
)


@needs_clickhouse
def test_a_head_with_a_key_vector_of_the_width_takes_a_key_row(tmp_path: Path) -> None:
    """The fill copies a key row, the key vector in `embedding`, beside the value row of
    a head whose key vector has the build's width; the walk counts it apart."""
    ch = _Local(tmp_path)
    ch.row("keyed", 1, kdim=WIDTH, kaxis=2)
    ch.row("narrow", 1, kdim=3, kaxis=2)  # a key vector of another width
    ch.row("plain", 1)
    params = _params("", _all()["upto"])
    assert int(ch.run(repo.MISSING, **params)[0]["n"]) == 4
    ch.run(repo.FILL, **params, rows=9)
    rows = ch.run(_LEGS)
    assert [(r["memory_key"], r["leg"], r["first"], r["third"]) for r in rows] == [
        ("keyed", "key", 0.0, 1.0),
        ("keyed", "value", 1.0, 0.0),
        ("narrow", "value", 1.0, 0.0),
        ("plain", "value", 1.0, 0.0),
    ]
    assert int(ch.run(repo.MISSING, **params)[0]["n"]) == 0
    counted = ch.run(repo.COUNTS, **params)[0]
    assert {k: int(counted[k]) for k in ("n", "keys", "dead")} == {"n": 4, "keys": 4, "dead": 0}


@needs_clickhouse
def test_the_recall_check_scores_each_leg_on_its_own_rows(tmp_path: Path) -> None:
    """A key vector's neighbours are the key rows nearest to it, by the graph and by the
    exact scan of the source's key vectors; the value rows are not among them."""
    ch = _Local(tmp_path)
    ch.row("own", 1, kdim=WIDTH, kaxis=4)
    ch.row("near", 1, axis=4, kdim=WIDTH, kaxis=4, kturn=0.1)  # its value near own's key
    # The key column's codec keeps no full-precision copy: the vectors lie far apart.
    ch.row("far", 1, kdim=WIDTH, kaxis=6)
    ch.run(repo.FILL_STAGING, **_params("", _all()["upto"]), rows=9)
    of = repo.ScopeStore("private")._stored(
        "o", "n", "m", ("private", "a", "u", "s", "own", 1, "key")
    )
    rows = ch.run(repo.NEAREST_KEYS_STAGING, **of, c=160, k=20)
    assert [(r["memory_key"], r["leg_name"]) for r in rows] == [("near", "key"), ("far", "key")]
    exact = ch.run(repo.EXACT_NEIGHBOURS_STAGING["key"], **of, dim=WIDTH, k=10)
    assert [(r["memory_key"], r["leg_name"]) for r in exact] == [("near", "key"), ("far", "key")]


@needs_clickhouse
def test_the_spread_holds_rows_of_the_smaller_leg(tmp_path: Path) -> None:
    ch = _Local(tmp_path)
    for i in range(12):
        ch.row(f"k{i:02}", 1, axis=i, kdim=WIDTH if i == 0 else 0)
    ch.run(repo.FILL_STAGING, **_params("", _all()["upto"]), rows=99)
    sampled = ch.run(
        repo.SAMPLE_STAGING, org="o", ns="n", model="m", scope="private", n=repo.SAMPLE_PER_LEG + 1
    )
    assert sorted(r["leg_name"] for r in sampled).count("key") == 1


@needs_clickhouse
def test_a_searchs_candidates_are_one_scopes_keys_once_each(tmp_path: Path) -> None:
    """The candidates of a query fold a key's value and key rows into one, at the nearer
    distance, with how many rows the graph gave of it, and read one scope's partition."""
    ch = _Local(tmp_path)
    ch.row("both", 1, axis=1, kdim=WIDTH, kaxis=0, kturn=0.2)
    ch.row("value", 1, turn=0.5)
    ch.row("shared", 1, agent="_shared", scope="shared")
    for scope in ("private", "shared"):
        ch.run(repo.FILL, **_params("", _all()["upto"], scope), rows=9)
    query = [1.0] + [0.0] * (WIDTH - 1)
    rows = ch.run(repo.CANDIDATES, org="o", ns="n", model="m", scope="private", q=query, c=10)
    assert [(r["memory_key"], int(r["n"])) for r in rows] == [("both", 2), ("value", 1)]


@needs_clickhouse
def test_a_writes_rows_are_one_scopes_rows_each_with_its_leg_and_its_writers_count_apart(
    tmp_path: Path,
) -> None:
    """A conflict read's rows are one scope's index rows, nearest first, each with its
    leg and none folded, so the read can weigh value rows alone; the scope's value rows
    count apart from its key rows, under a writer's user term or none."""
    ch = _Local(tmp_path)
    ch.row("both", 1, axis=1, kdim=WIDTH, kaxis=0, kturn=0.2)
    ch.row("value", 1, turn=0.5)
    ch.row("shared", 1, agent="_shared", scope="shared")
    ch.run(repo.FILL, **_params("", _all()["upto"]), rows=9)
    query = [1.0] + [0.0] * (WIDTH - 1)
    of = {"org": "o", "ns": "n", "model": "m", "scope": "private"}
    rows = ch.run(repo.LEG_ROWS, **of, q=query, c=10)
    assert [(r["memory_key"], r["leg_name"]) for r in rows] == [
        ("both", "key"),
        ("value", "value"),
        ("both", "value"),
    ]
    writer = repo._scope_rows(["user_id = {scope_uid:String}"])
    assert int(ch.run(repo._scope_rows(), **of)[0]["n"]) == 2
    assert [int(ch.run(writer, **of, scope_uid=u)[0]["n"]) for u in ("u", "v")] == [2, 0]
