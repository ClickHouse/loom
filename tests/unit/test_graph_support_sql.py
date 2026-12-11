"""The text of the support test a walk and a path apply to the co-occurrence pairs they
read (`server.memory.store.graph_support`), now and at a past time, and where the hop
and the path frontier place it."""

from __future__ import annotations

import re

import pytest

from server.memory.domain.temporal_sql import EDGE_HOLDER_SQL
from server.memory.store.fact_graph import _edge_set_sql, _path_frontier_sql, _traverse_hop_sql
from server.memory.store.graph_support import (
    NOT_WITHDRAWN_SQL,
    followed_sql,
    read_once_sql,
    support_sql,
)

NOW = "AND (valid_to IS NULL OR valid_to >= now())"
SCOPE = "org = {org:String} AND namespace = {ns:String}"
KEY = "agent, user_id, session_id, memory_key"
PAIR = "(least(src, dst), greatest(src, dst))"
HELD = f"{PAIR} IN (SELECT entity_a, entity_b FROM backed WHERE held)"


def _flat(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip()


def _hop(**kw: object) -> str:
    return _flat(
        _traverse_hop_sql(typed=False, relation_predicate="", validity_predicate=NOW, **kw)
    )


def _frontier(*, supported: bool = False, past: bool = False) -> str:
    edges = _edge_set_sql(
        typed=False,
        relation_predicate="",
        validity_predicate=NOW,
        open_ended=supported and past,
    )
    return _flat(_path_frontier_sql(edges, supported=supported, past=past))


def _supported_reads() -> dict[str, str]:
    """The hop and the path frontier under the support test, now and at a past time."""
    return {
        "hop now": _hop(supported=True),
        "hop ranked": _hop(supported=True, rank_by="specificity"),
        "hop past": _hop(supported=True, past=True),
        "frontier now": _frontier(supported=True),
        "frontier past": _frontier(supported=True, past=True),
    }


@pytest.mark.parametrize("read", sorted(_supported_reads()))
def test_the_links_and_their_rows_are_each_read_once(read: str) -> None:
    # Fails when the test reads the links or the rows again for a second test (a
    # past-time read asks `backed` twice), or finds a row through its stored versions
    # or its key's links: a live row with no stored version, or whose key link an
    # erasure removed, would support nothing.
    sql = _supported_reads()[read]
    assert sql.count("FROM loom.entity_edge_rows") == 1
    assert sql.count("FROM loom.memory FINAL") == 1
    assert sql.count("loom.memory") == 1  # no read of the versions, and no second read
    assert "loom.memory_versions" not in sql and "loom.entity_edge_memories" not in sql
    # Each relation is gathered by a scalar subquery, which a statement evaluates once.
    for name in ("reached", "links", "backed"):
        assert sql.count(f") AS {name}_rows,") == 1
        assert sql.count(f"arrayJoin({name}_rows)") == 1
    assert "{days:UInt32}" not in sql and "{now_s:UInt32}" not in sql


def test_the_links_are_those_of_the_pairs_the_read_reached() -> None:
    # Fails when the links are keyed by anything but the reached pairs in the order the
    # links store them (the read would leave the `by_fact` projection), when a read is
    # not scoped to the namespace, or when a link at no value, which the relink pass
    # writes for a pair its row does not hold, counts as a value of the row.
    sql = _flat(support_sql("SELECT src, dst FROM t", ["src", "dst"]))
    assert (
        f"SELECT entity_a, entity_b, {KEY}, memory_id, content_sha256"
        f" FROM loom.entity_edge_rows WHERE {SCOPE}"
        " AND (entity_a, entity_b) IN (SELECT least(src, dst), greatest(src, dst) FROM reached)"
        " AND content_sha256 != '' ) ) AS links_rows,"
    ) in sql
    assert "FINAL" not in sql.split("AS links_rows,")[0]  # FINAL reads no projection


def test_the_rows_are_read_by_their_whole_sort_key() -> None:
    # Fails when the rows are found by `memory_id`, which is no key of `loom.memory`
    # (the read then goes through a skip index and reads the namespace), when the key
    # is tested after the merge, or when the id, the hash or the row's state is tested
    # before it: a part's older version of a row would then pass for its head.
    sql = _flat(support_sql("SELECT src, dst FROM t", ["src", "dst"]))
    rows = sql.split("FROM loom.memory FINAL", 1)[1]
    assert rows.startswith(
        f" PREWHERE {SCOPE} AND ({KEY}) IN ( SELECT {KEY} FROM links)"
        f" WHERE {NOT_WITHDRAWN_SQL} ) AS h USING ({KEY}, memory_id)"
    )
    prewhere = rows.split(" WHERE ", 1)[0]
    for column in ("memory_id", "content_sha256", "tombstoned_at", "status"):
        assert column not in prewhere
    assert "memory_id IN" not in sql
    # A link is kept only at the head's hash, and only where the head is a holder.
    assert (
        "SELECT l.entity_a AS entity_a, l.entity_b AS entity_b,"
        " max(h.holds AND h.content_sha256 = l.content_sha256) AS held FROM links AS l INNER JOIN"
        f" ( SELECT {KEY}, memory_id, content_sha256, ({EDGE_HOLDER_SQL}) AS holds"
    ) in sql
    assert sql.split("AS h USING")[1].startswith(f" ({KEY}, memory_id) GROUP BY entity_a, entity_b")
    assert NOT_WITHDRAWN_SQL == ("tombstoned_at IS NULL AND status NOT IN ('rejected', 'proposed')")


def test_a_read_now_keeps_a_pair_only_while_a_holder_names_it() -> None:
    # Fails when the present test is keyed by anything but the pairs the read reached,
    # in the order the links store them, or follows a pair a withdrawn or revised row
    # alone names.
    assert _flat(followed_sql(past=False)) == HELD


def test_a_past_time_read_holds_each_kind_of_observation_to_its_own_test() -> None:
    # Fails when a pair with a recorded end is held to a live row, or one with no
    # recorded end is served on a row that is no longer live.
    assert _flat(followed_sql(past=True)) == _flat(
        f"""(
        (open_rows > 0 AND {HELD})
        OR (ended_rows > 0 AND {PAIR} IN (SELECT entity_a, entity_b FROM backed)))"""
    )


def test_several_names_share_one_with_and_each_is_read_once() -> None:
    # Fails when a relation is named by a plain common table expression, which the
    # statement reads again at each place that names it.
    assert _flat(
        read_once_sql(
            ("reached", "SELECT a, b FROM t", ["a", "b"]),
            ("links", "SELECT c FROM reached", ["c"]),
        )
    ) == _flat(
        """
        WITH (
            SELECT groupArray((a, b)) FROM (SELECT a, b FROM t
            )
        ) AS reached_rows,
        reached AS (
            SELECT r.1 AS a, r.2 AS b FROM (SELECT arrayJoin(reached_rows) AS r)
        ),
        (
            SELECT groupArray((c)) FROM (SELECT c FROM reached
            )
        ) AS links_rows,
        links AS (
            SELECT r.1 AS c FROM (SELECT arrayJoin(links_rows) AS r)
        )"""
    )


HOP_COLUMNS = "src, dst, relation, direction, pair_co_occur, provenance"


def test_a_hop_tests_the_pairs_it_reached_before_it_ranks_them() -> None:
    # Fails when the hop trims to the top-K before the support test (a parent whose
    # strongest pairs lost their rows would then yield nothing), tests pairs that end at
    # an entity the walk already visited, or reads the edges more than once.
    for rank_by in ("co_occur", "specificity", "cosine"):
        hop = _hop(rank_by=rank_by, supported=True)
        assert hop.startswith(f"WITH ( SELECT groupArray(({HOP_COLUMNS})) FROM ( SELECT * FROM (")
        reached, rest = hop.split(
            ") WHERE NOT has({visited:Array(String)}, dst) ) ) AS reached_rows,", 1
        )
        assert reached.count("FROM loom.entity_edges") == 2  # the two halves, once
        assert "loom.entity_edges" not in rest and "entity_edge_rows" not in reached
        assert f"SELECT {HOP_COLUMNS} FROM reached WHERE {HELD}" in rest
        assert rest.index(f"WHERE {HELD}") < rest.index("LIMIT {top_k_per_hop:UInt32} BY src")
        assert "open_rows" not in hop and "open_ended" not in hop


def test_a_past_time_hop_counts_the_observations_with_and_without_a_recorded_end() -> None:
    # Fails when a past-time hop cannot tell an observation with a recorded end from one
    # without, which the two tests of `followed_sql` are held apart by.
    hop = _hop(supported=True, past=True)
    assert hop.count("valid_to IS NULL AS open_ended") == 2
    assert "countIf(open_ended) AS open_rows, countIf(NOT open_ended) AS ended_rows" in hop
    assert f"groupArray(({HOP_COLUMNS}, open_rows, ended_rows))" in hop
    assert _flat(followed_sql(past=True)) in hop


def test_a_hop_with_no_support_test_reads_no_link_and_no_row() -> None:
    # Fails when a walk of a namespace the relink pass has not gone past joins the rows:
    # it reads the graph tables alone.
    for hop in (_hop(), _hop(past=True), _hop(rank_by="specificity")):
        assert "entity_edge_rows" not in hop and "loom.memory" not in hop
        assert "reached" not in hop and "open_ended" not in hop


PATH_COLUMNS = "src, dst, relation, direction, pair_co_occur, valid_from, valid_to"


def test_a_path_frontier_tests_its_pairs_before_it_trims_them() -> None:
    # Fails when a path counts or ranks a pair no row stands behind: `degree`, which
    # tells the caller a trim happened, and the top-K are taken after the test.
    for past in (False, True):
        frontier = _frontier(supported=True, past=past)
        test = _flat(followed_sql(past=past))
        counts = ", open_rows, ended_rows" if past else ""
        assert frontier.startswith(f"WITH ( SELECT groupArray(({PATH_COLUMNS}{counts})) FROM (")
        assert f"FROM ( SELECT {PATH_COLUMNS} FROM reached WHERE {test} )" in frontier
        assert frontier.count("FROM loom.entity_edges") == 2  # the two halves, once
        assert ("open_ended" in frontier) == past
    plain = _frontier()
    assert "entity_edge_rows" not in plain and "reached" not in plain
    assert "open_ended" not in plain
