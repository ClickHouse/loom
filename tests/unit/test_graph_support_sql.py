"""The text of the support test a walk and a path apply to the co-occurrence pairs they
read (`server.memory.store.graph_support`), now and at a past time, and where the hop
and the path frontier place it."""

from __future__ import annotations

import re

from server.memory.domain.temporal_sql import EDGE_HOLDER_SQL
from server.memory.store.fact_graph import _edge_set_sql, _path_frontier_sql, _traverse_hop_sql
from server.memory.store.graph_support import (
    NOT_WITHDRAWN_SQL,
    followed_sql,
    named_pairs_sql,
    read_once_sql,
    supported_pairs_sql,
)
from server.memory.store.history import RETAINED_SQL

PAIRS = "SELECT a, b FROM asked"
NOW = "AND (valid_to IS NULL OR valid_to >= now())"
SCOPE = "org = {org:String} AND namespace = {ns:String}"


def _flat(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip()


def _heads(columns: str, test: str) -> str:
    """The current row of each key that names a pair asked for, where it passes `test`:
    the keys by pair, the identities of the links' users that hold them by key, the rows
    by identity."""
    return f"""
        SELECT {columns}
        FROM loom.memory FINAL
        PREWHERE {SCOPE}
          AND (agent, user_id, session_id, memory_key) IN (
              SELECT agent, user_id, session_id, memory_key
              FROM loom.memory_versions
              WHERE {SCOPE}
                AND memory_key IN (
                    SELECT memory_key
                    FROM loom.entity_edge_memories
                    WHERE {SCOPE} AND (entity_a, entity_b) IN ({PAIRS}))
                AND user_id IN (
                    SELECT user_id
                    FROM loom.entity_edge_rows
                    WHERE {SCOPE} AND (entity_a, entity_b) IN ({PAIRS})))
        WHERE {test}"""


def test_the_supported_pairs_are_those_a_holder_links_at_its_current_value() -> None:
    # Fails when the link of a value the row no longer holds counts, when the row's
    # state is not the edge holder's, or when a read is not scoped to the namespace.
    assert _flat(supported_pairs_sql(PAIRS, windowed=False)) == _flat(
        f"""
        SELECT entity_a, entity_b
        FROM loom.entity_edge_rows
        WHERE {SCOPE}
          AND (entity_a, entity_b) IN ({PAIRS})
          AND (memory_id, content_sha256) IN ({_heads("memory_id, content_sha256", EDGE_HOLDER_SQL)})
        GROUP BY entity_a, entity_b
        """
    )


def test_the_named_pairs_are_those_of_a_row_that_was_not_withdrawn_at_any_value() -> None:
    # Fails when a past-time read asks for the row's current value or for a live row,
    # takes the link of a deleted, rejected or proposed row, or counts a link at no
    # value, which the relink pass writes for a pair the row does not hold.
    assert _flat(named_pairs_sql(PAIRS, windowed=False)) == _flat(
        f"""
        SELECT entity_a, entity_b
        FROM loom.entity_edge_rows
        WHERE {SCOPE}
          AND (entity_a, entity_b) IN ({PAIRS})
          AND content_sha256 != ''
          AND memory_id IN ({_heads("memory_id", NOT_WITHDRAWN_SQL)})
        GROUP BY entity_a, entity_b
        """
    )
    assert NOT_WITHDRAWN_SQL == ("tombstoned_at IS NULL AND status NOT IN ('rejected', 'proposed')")


def test_the_rows_are_read_by_their_keys_and_each_table_no_more_than_it_needs() -> None:
    # Fails when a test finds the rows by `memory_id`, which is no key of `loom.memory`
    # (the read then goes through a skip index and reads the namespace), or reads a
    # table more often: the links for the pairs and for their users, the rest once.
    for test in (
        supported_pairs_sql(PAIRS, windowed=False),
        named_pairs_sql(PAIRS, windowed=False),
    ):
        for table, reads in (
            ("FROM loom.entity_edge_rows", 2),
            ("FROM loom.entity_edge_memories", 1),
            ("FROM loom.memory_versions", 1),
            ("FROM loom.memory FINAL", 1),
        ):
            assert test.count(table) == reads, table
        rows = _flat(test).split("FROM loom.memory FINAL", 1)[1]
        assert rows.startswith(
            f" PREWHERE {SCOPE} AND (agent, user_id, session_id, memory_key) IN ("
        )
        assert "memory_id IN" not in rows
    assert followed_sql("reached", past=False, windowed=False).count("loom.entity_edge_rows") == 2
    assert followed_sql("reached", past=True, windowed=False).count("loom.entity_edge_rows") == 4


def test_a_windowed_test_drops_a_row_past_the_retention_window() -> None:
    # Fails when a test under a retention window finds a row whose versions the window
    # removes, by any spelling but the one the history reads test a version with, or
    # when a test with no window names the window's parameters.
    for build in (supported_pairs_sql, named_pairs_sql):
        plain = _flat(build(PAIRS, windowed=False))
        windowed = _flat(build(PAIRS, windowed=True))
        assert "{days:UInt32}" not in plain and "{now_s:UInt32}" not in plain
        head, tail = plain.rsplit(" GROUP BY ", 1)
        assert head.endswith(")")
        assert windowed == f"{head[:-1]}{RETAINED_SQL}) GROUP BY {tail}"
    assert RETAINED_SQL == (
        " AND created_at + INTERVAL {days:UInt32} DAY > toDateTime({now_s:UInt32}, 'UTC')"
    )
    for past in (False, True):
        followed = followed_sql("reached", past=past, windowed=True)
        assert followed.count(RETAINED_SQL) == (2 if past else 1)
        assert RETAINED_SQL in _hop(supported=True, past=past, windowed=True)
        assert RETAINED_SQL not in _hop(supported=True, past=past, windowed=False)


def test_a_read_now_keeps_a_pair_only_while_it_is_supported() -> None:
    # Fails when the present test is keyed by anything but the pairs the read reached,
    # in the order the links store them.
    asked = "SELECT least(src, dst), greatest(src, dst) FROM reached"
    assert _flat(followed_sql("reached", past=False, windowed=False)) == _flat(
        f"(least(src, dst), greatest(src, dst)) IN ({supported_pairs_sql(asked, windowed=False)})"
    )


def test_a_past_time_read_holds_each_kind_of_observation_to_its_own_test() -> None:
    # Fails when a pair with a recorded end is held to a live row, or one with no
    # recorded end is served on a row that is no longer live.
    asked = "SELECT least(src, dst), greatest(src, dst) FROM reached"
    pair = "(least(src, dst), greatest(src, dst))"
    open_pairs = supported_pairs_sql(asked + " WHERE open_rows > 0", windowed=False)
    ended_pairs = named_pairs_sql(asked + " WHERE ended_rows > 0", windowed=False)
    assert _flat(followed_sql("reached", past=True, windowed=False)) == _flat(
        f"""(
        (open_rows > 0 AND {pair} IN ({open_pairs}))
        OR (ended_rows > 0
            AND {pair} IN ({ended_pairs})))"""
    )


def test_the_pairs_a_read_reached_are_read_once() -> None:
    # Fails when the pairs are named by a plain common table expression, which the
    # statement reads again for the links and again for their keys.
    assert _flat(read_once_sql("reached", "SELECT a, b FROM t", ["a", "b"])) == _flat(
        """
        WITH (
            SELECT groupArray((a, b)) FROM (SELECT a, b FROM t
            )
        ) AS reached_rows,
        reached AS (
            SELECT r.1 AS a, r.2 AS b FROM (SELECT arrayJoin(reached_rows) AS r)
        )"""
    )


def _hop(*, windowed: bool, **kw: object) -> str:
    return _flat(
        _traverse_hop_sql(
            typed=False, relation_predicate="", validity_predicate=NOW, windowed=windowed, **kw
        )
    )


HOP_COLUMNS = "src, dst, relation, direction, pair_co_occur, provenance"


def test_a_hop_tests_the_pairs_it_reached_before_it_ranks_them() -> None:
    # Fails when the hop trims to the top-K before the support test (a parent whose
    # strongest pairs lost their rows would then yield nothing), tests pairs that end at
    # an entity the walk already visited, or reads the edges more than once.
    for rank_by in ("co_occur", "specificity", "cosine"):
        hop = _hop(rank_by=rank_by, supported=True, windowed=False)
        assert hop.startswith(f"WITH ( SELECT groupArray(({HOP_COLUMNS})) FROM ( SELECT * FROM (")
        reached, rest = hop.split(
            ") WHERE NOT has({visited:Array(String)}, dst) ) ) AS reached_rows,", 1
        )
        assert reached.count("FROM loom.entity_edges") == 2  # the two halves, once
        assert "loom.entity_edges" not in rest and "entity_edge_rows" not in reached
        test = _flat(followed_sql("reached", past=False, windowed=False))
        assert f"SELECT {HOP_COLUMNS} FROM reached WHERE {test}" in rest
        assert rest.index(test) < rest.index("LIMIT {top_k_per_hop:UInt32} BY src")
        assert "open_rows" not in hop and "open_ended" not in hop


def test_a_past_time_hop_counts_the_observations_with_and_without_a_recorded_end() -> None:
    # Fails when a past-time hop cannot tell an observation with a recorded end from one
    # without, which the two tests of `followed_sql` are held apart by.
    hop = _hop(supported=True, past=True, windowed=False)
    assert hop.count("valid_to IS NULL AS open_ended") == 2
    assert "countIf(open_ended) AS open_rows, countIf(NOT open_ended) AS ended_rows" in hop
    assert f"groupArray(({HOP_COLUMNS}, open_rows, ended_rows))" in hop
    assert _flat(followed_sql("reached", past=True, windowed=False)) in hop


def test_a_hop_with_no_support_test_reads_no_link_and_no_row() -> None:
    # Fails when a walk of a namespace the relink pass has not gone past joins the rows:
    # it reads the graph tables alone.
    for hop in (
        _hop(windowed=False),
        _hop(past=True, windowed=False),
        _hop(rank_by="specificity", windowed=False),
    ):
        assert "entity_edge_rows" not in hop and "loom.memory" not in hop
        assert "reached" not in hop and "open_ended" not in hop


def _frontier(*, supported: bool = False, past: bool = False) -> str:
    edges = _edge_set_sql(
        typed=False,
        relation_predicate="",
        validity_predicate=NOW,
        open_ended=supported and past,
    )
    return _flat(_path_frontier_sql(edges, supported=supported, past=past, windowed=False))


PATH_COLUMNS = "src, dst, relation, direction, pair_co_occur, valid_from, valid_to"


def test_a_path_frontier_tests_its_pairs_before_it_trims_them() -> None:
    # Fails when a path counts or ranks a pair no row stands behind: `degree`, which
    # tells the caller a trim happened, and the top-K are taken after the test.
    for past in (False, True):
        frontier = _frontier(supported=True, past=past)
        test = _flat(followed_sql("reached", past=past, windowed=False))
        counts = ", open_rows, ended_rows" if past else ""
        assert frontier.startswith(f"WITH ( SELECT groupArray(({PATH_COLUMNS}{counts})) FROM (")
        assert f"FROM ( SELECT {PATH_COLUMNS} FROM reached WHERE {test} )" in frontier
        assert frontier.count("FROM loom.entity_edges") == 2  # the two halves, once
        assert ("open_ended" in frontier) == past
    plain = _frontier()
    assert "entity_edge_rows" not in plain and "reached" not in plain
    assert "open_ended" not in plain
