"""A chunk hit obeys the read's filters.

The canonical memory parent supplies the served-status and time gate. Hard
tags additionally require a matching `memory_embeddings` parent, and excluded
tags a parent key no row of which carries one. Both stages and neighbour
windows share the predicates; session-only chunks remain eligible.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit.test_memory_search_service import StubCH, _q

_PARENT_IN = "c.parent_memory_key IN (SELECT memory_key FROM loom.memory_embeddings FINAL"
# A chunk's parent is the row of its identity in the namespace the chunk is stored in.
_PARENT_NOT_IN = (
    "(c.namespace, c.agent, if(c.user_id = '', '-', c.user_id), "
    "if(c.session_id = '', '-', c.session_id), c.parent_memory_key) NOT IN "
    "(SELECT namespace, agent, if(user_id = '', '-', user_id), "
    "if(session_id = '', '-', session_id), memory_key FROM loom.memory FINAL"
)

# The parents of the chunks a statement names, in both anonymous spellings.
_KEYED = (
    "(namespace, agent, user_id, session_id, memory_key) IN (SELECT namespace, agent, "
    "arrayJoin(if(user_id IN ('', '-'), ['', '-'], [user_id])), "
    "arrayJoin(if(session_id IN ('', '-'), ['', '-'], [session_id])), "
    "parent_memory_key FROM loom.memory_chunks WHERE org = {org:String} "
    "AND namespace IN {lk_n:Array(String)} AND "
)


def _parent_reads(pred: str) -> list[str]:
    """Each `memory_embeddings` parent subquery of `pred`, up to its closing parenthesis."""
    out = []
    head = "(SELECT memory_key FROM loom.memory_embeddings FINAL "
    at = pred.find(head)
    while at >= 0:
        depth = 0
        for end in range(at, len(pred)):
            depth += {"(": 1, ")": -1}.get(pred[end], 0)
            if depth == 0:
                break
        out.append(pred[at : end + 1])
        at = pred.find(head, end)
    return out


def _cands(*pairs: tuple[str, int]) -> list[dict[str, Any]]:
    return [
        {"session_id": s, "chunk_index": i, "distance": 0.1 * (k + 1), "parent_memory_key": "p"}
        for k, (s, i) in enumerate(pairs)
    ]


async def _both_stages(q) -> tuple[tuple[str, dict], tuple[str, dict]]:
    from server.memory.app.retrieval.chunks import _search_memory_chunks

    ch = StubCH()
    ch.query_all_returns.append(_cands(("s1", 0), ("s2", 1)))
    ch.query_all_returns.append([])
    await _search_memory_chunks(ch, q, {"q": q.query_vec})
    assert len(ch.query_all_calls) == 2
    return ch.query_all_calls[0], ch.query_all_calls[1]


def test_default_read_excludes_nonserved_known_parents_without_dropping_orphans() -> None:
    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    params: dict[str, Any] = {}
    pred = _chunk_parent_pred(_q(), params)
    assert _PARENT_NOT_IN in pred
    # a parent the read's label scope leaves out is one it would not serve
    assert (
        "NOT (tombstoned_at IS NULL AND status IN ('active', 'conflicted') "
        "AND (namespace = {ls_t0:String}))" in pred
    )
    assert "WHERE org = {org:String} AND namespace IN {lk_n:Array(String)}" in pred
    assert _PARENT_IN not in pred  # A session without a memory parent is still evidence.


def test_soft_tags_are_a_boost_not_a_gate() -> None:
    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    params: dict[str, Any] = {}
    pred = _chunk_parent_pred(_q(tags=["workflow:w"], tags_soft=True), params)
    assert _PARENT_NOT_IN in pred
    assert "hasAny(tags" not in pred


@pytest.mark.asyncio
async def test_hard_tags_gate_both_stages_through_the_parent() -> None:
    (sql1, p1), (sql2, p2) = await _both_stages(_q(tags=["workflow:w"], agent="bot"))
    for sql, params in ((sql1, p1), (sql2, p2)):
        assert _PARENT_IN in sql
        assert "hasAny(tags, {tags:Array(String)})" in sql  # the fact leg's tag clause
        assert "status IN (" in sql and "tombstoned_at IS NULL" in sql
        assert "agent = {agent:String}" in sql  # a private read stays per-agent
        assert params["tags"] == ["workflow:w"] and params["agent"] == "bot"
    # stage 1 stays the shape the codes-first read serves: the predicate is a
    # WHERE term, not a JOIN, and there is no FINAL on the chunk table itself
    assert "FROM loom.memory_chunks AS c\n" in sql1 and "JOIN" not in sql1


def test_every_tag_and_excluded_tags_gate_through_the_parent() -> None:
    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    params: dict[str, Any] = {}
    pred = _chunk_parent_pred(_q(tags=["a", "b"], tags_every=True, exclude_tags=["wip"]), params)
    assert _PARENT_NOT_IN in pred
    assert _PARENT_IN in pred and "hasAll(tags, {tags:Array(String)})" in pred
    # the required tags' subquery holds no exclusion; the exclusion is its own NOT IN
    assert "NOT hasAny" not in pred
    assert "c.parent_memory_key NOT IN (SELECT memory_key FROM loom.memory_embeddings FINAL" in pred
    assert "hasAny(tags, {exclude_tags:Array(String)})" in pred
    assert params["tags"] == ["a", "b"] and params["exclude_tags"] == ["wip"]


def test_a_packs_repositories_leave_out_the_chunks_of_the_others() -> None:
    """Fails when a chunk of another repository's long memory stays a candidate: it would
    take a place in the leg's limit before the pool drops it. A key one row of the pack's
    repositories holds, and a chunk of no memory, stay."""
    from server.memory.app.retrieval.chunks import _chunk_parent_pred
    from server.memory.domain.fact_scope import SAME_REPOSITORY_SQL

    params: dict[str, Any] = {}
    pred = _chunk_parent_pred(_q(repo_tags=("repo:0123456789",)), params)
    assert _PARENT_NOT_IN in pred and _PARENT_IN not in pred
    assert "c.parent_memory_key NOT IN (SELECT memory_key FROM loom.memory_embeddings" in pred
    (elsewhere,) = _parent_reads(pred)
    assert elsewhere.endswith(f"GROUP BY memory_key HAVING NOT max({SAME_REPOSITORY_SQL}))")
    assert params["repo_tags"] == ["repo:0123456789"]
    assert "repo_tags" not in _chunk_parent_pred(_q(), {})


def test_a_read_without_private_notes_leaves_their_chunks_out() -> None:
    """Fails when the chunks of a long private note stay candidates of a pack's search: they
    would take the anchors and the boosts of the rows it prints before the pool drops them.
    A chunk of no memory stays."""
    from server.memory.app.retrieval.chunks import _CAND_CHUNKS, _chunk_parent_pred

    public = "NOT arrayExists(t -> startsWith(t, 'private-to:'), tags)"
    for chunks in ("", _CAND_CHUNKS):
        pred = _chunk_parent_pred(_q(private_tag=""), {}, chunks)
        assert _PARENT_NOT_IN in pred and _PARENT_IN not in pred
        (notes,) = _parent_reads(pred)
        assert f"c.parent_memory_key NOT IN {notes}" in pred
        rows, _, kept = notes.partition(" GROUP BY memory_key HAVING ")
        assert "status IN (" not in rows  # a replaced note's chunks are in the table still
        assert kept.startswith(f"NOT (min({public}) OR max({public} AND tombstoned_at IS NULL")
    assert "private-to:" not in _chunk_parent_pred(_q(), {})


def _without_memory_reads(sql: str) -> str:
    """`sql` less each subquery of `loom.memory`, which the own-row term of a table that
    names no writer reads the writer from."""
    head = "(SELECT agent, user_id, session_id, memory_key FROM loom.memory FINAL"
    while (at := sql.find(head)) >= 0:
        depth = 0
        for end in range(at, len(sql)):
            depth += {"(": 1, ")": -1}.get(sql[end], 0)
            if depth == 0:
                break
        sql = sql[:at] + sql[end + 1 :]
    return sql


def test_a_parent_read_binds_the_readers_own_rows_by_its_own_tables_columns() -> None:
    """Fails when a read of the parents over `loom.memory_embeddings`, which has no writer
    column, binds the reader's own rows by `actor`, as the read of `loom.memory` does: the
    statement fails, and the chunk leg is dropped from every filtered search of a reader
    with a set read on its own rows alone."""
    from server.core.label_scope import LabelScope
    from server.core.naming import shadow_of
    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    label = LabelScope(
        targets=("ns",),
        own_only={shadow_of("ns"): frozenset({12})},
        own_actor="sa:x",
        org="clickhouse",
    )
    q = _q(
        label=label,
        tags=["a"],
        exclude_tags=["wip"],
        repo_tags=("repo:0123456789",),
        private_tag="",
    )
    params: dict[str, Any] = {}
    pred = _chunk_parent_pred(q, params)
    reads = _parent_reads(pred)
    assert len(reads) == 4  # the required tags, the excluded, the repositories, the notes
    for read in reads:
        assert "actor" not in _without_memory_reads(read), read
        assert "(agent, user_id, session_id, memory_key) IN (SELECT" in read
    # The read of the known parents is of `loom.memory`, which names the writer.
    assert "AND actor = {ls_o:String}" in _without_memory_reads(pred.split(_PARENT_IN)[0])
    assert params["ls_o"] == "sa:x"


def test_a_statement_that_names_its_chunks_tests_their_parents_alone() -> None:
    """Fails when stage 2 or a neighbour window, which know their few parents, test the
    tags of every key of the namespace again."""
    from server.memory.app.retrieval.chunks import _CAND_CHUNKS, _chunk_parent_pred

    q = _q(tags=["a"], exclude_tags=["wip"], repo_tags=("repo:0123456789",))
    keyed = (
        "memory_key IN (SELECT parent_memory_key FROM loom.memory_chunks WHERE "
        "org = {org:String} AND namespace IN {lk_n:Array(String)} AND " + _CAND_CHUNKS + ")"
    )
    assert _chunk_parent_pred(q, {}, _CAND_CHUNKS).count(keyed) == 3
    assert "loom.memory_chunks" not in _chunk_parent_pred(q, {})


def test_excluded_tags_alone_keep_session_only_chunks() -> None:
    """A chunk with no memory parent carries no tag: an exclusion keeps it, where a
    required tag would drop it."""
    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    params: dict[str, Any] = {}
    pred = _chunk_parent_pred(_q(tags=["t"], tags_soft=True, exclude_tags=["wip"]), params)
    assert _PARENT_IN not in pred
    assert "c.parent_memory_key NOT IN (SELECT memory_key" in pred
    assert params["exclude_tags"] == ["wip"] and "tags" not in params


def test_a_key_is_tested_among_the_rows_the_read_reaches() -> None:
    """Fails when a row outside the read's user, session or run decides a chunk: under
    `own_session` a row in another session that carries an excluded tag would leave out
    the caller's own chunks, and say through that whether such a row exists."""
    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    params: dict[str, Any] = {}
    q = _q(tags=["t"], exclude_tags=["wip"], user_id="u1", session_id="s1", run_id="r1", agent="*")
    pred = _chunk_parent_pred(q, params)
    subqueries = _parent_reads(pred)
    assert len(subqueries) == 2
    for sub in subqueries:
        assert "user_id = {user_id:String}" in sub
        assert "session_id = {session_id:String}" in sub
        assert "run_id = {run_id:String}" in sub
    assert (params["user_id"], params["session_id"], params["run_id"]) == ("u1", "s1", "r1")
    spanning = _chunk_parent_pred(_q(exclude_tags=["wip"], session_ids=["s1", "s2"]), {})
    assert "session_id IN {session_ids:Array(String)}" in spanning
    unbounded = _chunk_parent_pred(_q(exclude_tags=["wip"], agent="*"), {})
    (sub,) = _parent_reads(unbounded)
    assert "user_id" not in sub and "session_id" not in sub and "run_id" not in sub


def test_cross_agent_read_has_no_agent_term() -> None:
    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    params: dict[str, Any] = {}
    pred = _chunk_parent_pred(_q(tags=["t"], agent="*"), params)
    assert "agent =" not in pred and "agent" not in params


def test_duplicates_admitted_only_when_asked() -> None:
    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    strict = _chunk_parent_pred(_q(tags=["t"]), {})
    loose = _chunk_parent_pred(_q(tags=["t"], include_duplicates=True), {})
    assert "'duplicate'" not in strict and "'duplicate'" in loose


@pytest.mark.asyncio
async def test_a_session_bound_read_gates_both_stages_on_the_session() -> None:
    # An own_session read scope pins session_id; the chunk table carries the
    # column, so another session's transcript never reaches the leg.
    (sql1, p1), (sql2, p2) = await _both_stages(_q(session_id="s1"))
    for sql, params in ((sql1, p1), (sql2, p2)):
        assert "AND c.session_id = {session_id:String}" in sql
        assert params["session_id"] == "s1"
    (sql1, p1), (_sql2, _p2) = await _both_stages(_q(session_ids=["s1", "s2"]))
    assert "AND c.session_id IN {session_ids:Array(String)}" in sql1
    assert p1["session_ids"] == ["s1", "s2"]


@pytest.mark.asyncio
async def test_no_session_bound_leaves_the_leg_unsessioned() -> None:
    (sql1, p1), (sql2, _p2) = await _both_stages(_q())
    assert "c.session_id = {session_id" not in sql1 + sql2
    assert "session_id" not in p1


@pytest.mark.parametrize(
    "bounds",
    [
        {},
        {"user_id": "u1"},
        {"session_id": "s1", "session_ids": ["s1", "s2"]},
        {"run_id": "r1", "tags": ["t"]},
    ],
)
def test_the_neighbour_fallback_binds_every_parameter_its_predicate_names(
    bounds: dict[str, Any],
) -> None:
    """The third statement (an anchor stage 2 did not prefetch) carries the leg's identity
    and parent predicates; every placeholder they name must be bound, or the statement
    fails and the anchors lose their neighbour windows."""
    import re

    from server.memory.app.retrieval.chunks import _chunk_neighbor_sql

    q = _q(query_text="alpha beta", **bounds)
    params: dict[str, Any] = {"q": q.query_vec, "org": q.org, "ns": q.namespace, "model": "m"}
    params["chunk_limit"] = 30  # stage-only keys stay out of the neighbour statement
    sql, bound = _chunk_neighbor_sql([("s1", 3)], q=q, base_params=params)
    named = set(re.findall(r"\{(\w+):", sql))
    assert named <= set(bound), named - set(bound)
    assert "chunk_limit" not in bound
    assert _KEYED + "((session_id = {ns0:String}" in " ".join(sql.split())


@pytest.mark.asyncio
async def test_only_a_statement_that_names_its_chunks_reads_their_parents_by_key() -> None:
    """Stage 1 does not know its chunks before the read; each branch of stage 2 names its own."""
    (sql1, _), (sql2, _) = await _both_stages(_q(query_text="alpha beta"))
    sql2 = " ".join(sql2.split())
    assert _KEYED not in sql1
    assert sql2.count(_KEYED) == 2
    assert _KEYED + "(session_id, chunk_index) IN arrayZip({cand_sess:" in sql2
    assert _KEYED + "(session_id, chunk_index) IN arrayZip({nb_sess:" in sql2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag,status",
    [
        ("include_duplicates", "duplicate"),
        ("include_superseded", "superseded"),
        ("include_proposed", "proposed"),
    ],
)
async def test_default_parent_status_gate_respects_explicit_include_flags(flag, status) -> None:
    for enabled in (False, True):
        (sql1, _), (sql2, _) = await _both_stages(_q(**{flag: enabled}))
        for sql in (sql1, sql2):
            assert _PARENT_NOT_IN in sql
            assert (f"'{status}'" in sql) is enabled


@pytest.mark.asyncio
async def test_hard_tag_lookup_cannot_replace_the_known_parents_status_gate() -> None:
    (sql1, _), (sql2, _) = await _both_stages(_q(tags=["topic"]))
    for sql in (sql1, sql2):
        assert _PARENT_NOT_IN in sql
        assert _PARENT_IN in sql
