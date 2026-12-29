"""A write's conflict check reads one bounded page of the scope's nearest vectors and those
candidates' rows, and when they hold fewer live peers than it weighs, nothing wider but
the scope's pinned rows past them. A writer narrowed to one user pays, in the conflict
check, its own scoped read plus a read of the namespace's pinned rows' vectors, so at
most about twice a namespace-wide writer's cost; and another user's pinned row blocks it
whatever its vector row says and however many of the writer's rows sit closer. On a
scope whose graph or clusters serve, the check reads them once, then ranks the live heads
of the keys they propose, inside one write's CPU budget. Measured from system.query_log on
the configured ClickHouse; skips without LOOM_CH_HOST."""

from __future__ import annotations

import os
import secrets
from typing import Any

import pytest

from server.core.vectors.index import domain as vi
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.settings import settings
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

_USERS = 20
_ROWS_PER_USER = 500
_NS = "cost"
# The configured width: a coded vector column takes vectors of exactly it.
_DIM = settings.embedding_dim


def _vec(seed: str) -> str:
    return f"arrayMap(j -> toFloat32((cityHash64({seed}, j) % 2000) / 1000.0 - 1.0), range({_DIM}))"


# All semantic, or a quarter semantic (number % 4 = 3: row 47 and every u3 row are).
_TYPES = {
    "one_type": "'semantic'",
    "mixed_types": "if(number % 4 = 3, 'semantic', 'episodic')",
}


async def _seed(ch: Any, org: str, types: str) -> None:
    """20 users x 500 rows, every 47th row pinned: 47 is coprime with 20, so the
    pinned rows spread over every user (and every vector granule)."""
    user = f"concat('u', toString(number % {_USERS}))"
    mt = _TYPES[types]
    key = "concat('k', toString(number))"
    await ch.execute(
        f"""
        INSERT INTO loom.memory
            (org, namespace, agent, user_id, session_id, memory_key, memory_type,
             value, version, pinned)
        SELECT '{org}', '{_NS}', 'bot', {user}, '-', {key}, {mt},
               concat('fact ', toString(number)), 1, number % 47 = 0
        FROM numbers({_USERS * _ROWS_PER_USER})
        """
    )
    await ch.execute(
        f"""
        INSERT INTO loom.memory_embeddings
            (org, namespace, agent, user_id, session_id, memory_key, memory_type, scope,
             content_excerpt, embedding_model, embedding_dim, embedding, memory_key_embedding)
        SELECT '{org}', '{_NS}', 'bot', {user}, '-', {key}, {mt}, 'private',
               concat('fact ', toString(number)), 'fake', {_DIM}, {_vec("number")},
               arrayWithConstant({_DIM}, 0)
        FROM numbers({_USERS * _ROWS_PER_USER})
        """
    )


async def _logged(ch: Any, tag: str) -> list[dict[str, Any]]:
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    return await ch.query_all(
        """
        SELECT query, read_rows, read_bytes, memory_usage,
               ProfileEvents['UserTimeMicroseconds']
                 + ProfileEvents['SystemTimeMicroseconds'] AS cpu_us
        FROM system.query_log
        WHERE type = 'QueryFinish'
          AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))
        ORDER BY event_time_microseconds
        """,
        params={"tag": tag, "tag_sp": f"{tag} "},  # a statement digest may follow the tag
    )


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import CHClient

    c = CHClient()
    await c.connect()
    yield c
    await c.disconnect()


def _cost(logged: list[dict[str, Any]]) -> dict[str, int]:
    return {k: sum(int(q[k]) for q in logged) for k in ("read_rows", "read_bytes", "memory_usage")}


@pytest.mark.parametrize("types", sorted(_TYPES))
async def test_a_narrowed_writers_conflict_reads_cost_at_most_two_namespace_reads(
    ch: Any, types: str
) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.ch import set_query_tag
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app import conflicts

    org = unique_org("conflict-cost")
    await _seed(ch, org, types)
    # Row 47 is u7's and pinned, so it is the write's nearest row.
    emb = [round(float(x), 3) for x in (await ch.query_one(f"SELECT {_vec('47')} AS v"))["v"]]
    params = {
        "org": org,
        "ns": _NS,
        "mt": "semantic",
        "self_key": "new",
        "emb": emb,
        "max_dist": 2.0,
        "dim": _DIM,
    }
    run = secrets.token_hex(4)

    async def measured(phase: str, call: Any) -> Any:
        set_query_tag(f"it.conflict_cost.{run}.{phase}")
        try:
            return await call()
        finally:
            set_query_tag("")

    ew = EVERYWHERE_KEY
    wide = await measured("wide", lambda: conflicts.nearest_peer_rows(ch, params, write_scope=ew))
    set_current_auth(
        AuthInfo(
            subject="sa:bot",
            org=org,
            namespaces=(_NS,),
            roles=("writer",),
            is_service_account=True,
            read_user_id="u3",
        )
    )
    try:
        scope = conflicts._writer_scope("u3")
        own = await measured(
            "scoped", lambda: conflicts.nearest_peer_rows(ch, params, scope, write_scope=ew)
        )
        pinned = await measured(
            "pinned", lambda: conflicts._foreign_pinned_rows(ch, params, scope, write_scope=ew)
        )
    finally:
        set_current_auth(None)

    assert wide[0]["memory_key"] == "k47" and scope is not WHOLE_NAMESPACE
    assert len(own) == 10 and all(r["user_id"] == "u3" for r in own)
    assert [r["memory_key"] for r in pinned][:1] == ["k47"]
    assert all(r["pinned"] and r["user_id"] != "u3" for r in pinned)

    cost = {
        phase: _cost(await _logged(ch, f"it.conflict_cost.{run}.{phase}"))
        for phase in ("wide", "scoped", "pinned")
    }
    for phase, c in cost.items():
        print(f"{phase}: {c['read_rows']} rows, {c['read_bytes']} B, {c['memory_usage']} B mem")
    # With pins spread over every granule the pinned arm reads about as much as
    # the namespace-wide stage A (every vector, brute force, no vector index), so a
    # narrowed write costs its own scoped read on top of what any other writer pays. A
    # bulk write's facts each read as this one does.
    single = cost["scoped"]["read_bytes"] + cost["pinned"]["read_bytes"]
    assert single <= 2 * cost["wide"]["read_bytes"]
    assert cost["scoped"]["read_bytes"] < cost["wide"]["read_bytes"] / 5


@pytest.mark.slow
async def test_a_writes_conflict_check_reads_one_candidate_page_and_those_rows(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every row of the namespace is superseded, so no candidate is a live peer: the
    check still reads the nearest vectors once, at most `memory_conflict_candidates_max`
    of them, then those candidates' memory rows by key, and answers no peer. Prints
    each read's rows, bytes and CPU: at this size the codes-first read's rescoring
    touches most granules, so its bytes say little about a large scope's. The gate's
    read then finds a pinned row past the candidates.

    No CPU bound is asserted. At 10,000 rows any bound passes, and a scope where a CPU
    bound would be meaningful (250,000 vectors of 3,072 dimensions) writes about 3 GB
    and takes minutes to seed, more than the integration job's ClickHouse is given. On
    such a scope the candidate read costs a scan of every vector's codes in scope plus
    one full-precision granule per row its short list rescores: the codes scan sets a
    floor no candidate count lowers, and a read below it needs an index method for
    memory vectors."""
    from server.core.ch import set_query_tag
    from server.memory.app import conflicts

    async def codes_first(org: str, namespace: str) -> str:
        return "codes_first"

    # The method's state is not read: the read and its log hold the two statements alone.
    monkeypatch.setattr(conflicts, "_serving_method", codes_first)

    org = unique_org("conflict-bounded")
    await _seed(ch, org, "one_type")
    await ch.execute(
        f"""
        INSERT INTO loom.memory
            (org, namespace, agent, user_id, session_id, memory_key, memory_type,
             value, version, status)
        SELECT '{org}', '{_NS}', 'bot', concat('u', toString(number % {_USERS})), '-',
               concat('k', toString(number)), 'semantic', concat('fact ', toString(number)),
               2, 'superseded'
        FROM numbers({_USERS * _ROWS_PER_USER})
        """
    )
    k = 20
    monkeypatch.setattr(settings, "memory_conflict_candidates_max", k)
    emb = [round(float(x), 3) for x in (await ch.query_one(f"SELECT {_vec('47')} AS v"))["v"]]
    params = {
        "org": org,
        "ns": _NS,
        "mt": "semantic",
        "self_key": "new",
        "emb": emb,
        "max_dist": 2.0,
        "dim": _DIM,
    }
    sent: list[tuple[str, dict[str, Any]]] = []
    query_all = ch.query_all

    async def recorded(sql: str, *args: Any, params: Any = None, **kw: Any) -> Any:
        sent.append((sql, dict(params or {})))
        return await query_all(sql, *args, params=params, **kw)

    monkeypatch.setattr(ch, "query_all", recorded)
    tag = f"it.conflict_bounded.{secrets.token_hex(4)}"
    set_query_tag(tag)
    try:
        peers = await conflicts.nearest_peer_rows(ch, params, write_scope=EVERYWHERE_KEY)
    finally:
        set_query_tag("")
    statements = list(sent)
    monkeypatch.setattr(ch, "query_all", query_all)

    assert peers == []
    (stage_a,) = [(sql, p) for sql, p in statements if "memory_embeddings" in sql]
    (stage_b,) = [(sql, p) for sql, p in statements if "loom.memory FINAL" in sql]
    assert len(statements) == 2, [sql for sql, _ in statements]
    assert stage_a[1]["k"] == k and "LIMIT {k:UInt32}" in stage_a[0]
    assert 0 < len(stage_b[1]["ids"]) <= k

    logged = await _logged(ch, tag)
    assert len(logged) == 2, [q["query"] for q in logged]
    for q in logged:
        read = "candidates" if "memory_embeddings" in q["query"] else "rows"
        print(
            f"{read}: {q['read_rows']} rows, {q['read_bytes']} B, {int(q['cpu_us']) / 1e6:.3f} CPU-s"
        )

    # A pinned live row of the write's type, farther than every candidate: the gate's
    # read finds it past the page, which held no live peer.
    await ch.execute(
        f"""
        INSERT INTO loom.memory
            (org, namespace, agent, user_id, session_id, memory_key, memory_type,
             value, version, pinned)
        VALUES ('{org}', '{_NS}', 'bot', 'u1', '-', 'rule', 'semantic', 'the rule', 1, 1)
        """
    )
    await ch.execute(
        f"""
        INSERT INTO loom.memory_embeddings
            (org, namespace, agent, user_id, session_id, memory_key, memory_type, scope,
             content_excerpt, embedding_model, embedding_dim, embedding, memory_key_embedding)
        SELECT '{org}', '{_NS}', 'bot', 'u1', '-', 'rule', 'semantic', 'private', 'the rule',
               'fake', {_DIM}, arrayMap(x -> -x, {_vec("47")}), arrayWithConstant({_DIM}, 0)
        """
    )
    gate = await conflicts.nearest_peer_rows(
        ch, {**params, "max_dist": 2.01}, write_scope=EVERYWHERE_KEY, pinned=True
    )
    assert [(r["memory_key"], r["pinned"]) for r in gate] == [("rule", 1)]


def _small(i: int) -> str:
    """A vector at angle i/1000 from [1, 0, ...] in its first two axes: a larger i
    is farther. Zero-padded to the configured width."""
    return f"arrayResize([cos({i} / 1000), sin({i} / 1000)], {_DIM}, 0)"


async def _seed_close_rows(ch: Any, org: str, own_rows: int, vector_type: str) -> None:
    """V's pinned semantic memory row, its embedding row typed `vector_type`, and
    `own_rows` of U's own semantic rows closer to the write than V's."""
    rows = [("V", "v-fact", "V lives in Oslo", 1, 50, vector_type)] + [
        ("U", f"u-{i}", f"U note number {i}", 0, i % 40, "semantic") for i in range(own_rows)
    ]
    for user, key, value, pinned, angle, vtype in rows:
        await ch.execute(
            f"""
            INSERT INTO loom.memory
                (org, namespace, agent, user_id, session_id, memory_key, memory_type,
                 value, version, pinned)
            VALUES ('{org}', '{_NS}', 'bot', '{user}', '-', '{key}', 'semantic',
                    '{value}', 1, {pinned})
            """
        )
        await ch.execute(
            f"""
            INSERT INTO loom.memory_embeddings
                (org, namespace, agent, user_id, session_id, memory_key, memory_type, scope,
                 content_excerpt, embedding_model, embedding_dim, embedding, memory_key_embedding)
            VALUES ('{org}', '{_NS}', 'bot', '{user}', '-', '{key}', '{vtype}', 'private',
                    '{value}', 'fake', {_DIM}, {_small(angle)}, arrayWithConstant({_DIM}, 0))
            """
        )


@pytest.mark.parametrize(("own_rows", "vector_type"), [(0, "episodic"), (40, "semantic")])
async def test_a_foreign_pinned_row_blocks_a_narrowed_write_single_and_bulk(
    ch: Any, monkeypatch: pytest.MonkeyPatch, own_rows: int, vector_type: str
) -> None:
    from types import SimpleNamespace

    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.ch import set_query_tag
    from server.memory.app import bulk_set, conflicts

    org = unique_org("conflict-pinned")
    await _seed_close_rows(ch, org, own_rows, vector_type)
    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    emb = [1.0] + [0.0] * (_DIM - 1)
    keys = ["new0", "new1"]

    def check(key: str) -> Any:
        return conflicts.check_on_commit(
            new_user_id="U",
            org=org,
            namespace=_NS,
            agent="bot",
            memory_type="semantic",
            memory_key=key,
            new_value="U lives in Lisbon",
            new_embedding=emb,
            resolved_threshold=0.85,
            resolved_duplicate_threshold=0.9,
            resolved_policy="auto_reinforce",
            allowlisted_keys={},
            write_scope=EVERYWHERE_KEY,
        )

    put = SimpleNamespace(
        org=org,
        namespace=_NS,
        agent="bot",
        user_id="U",
        session_id="-",
        run_id="-",
        valid_at=None,
    )
    metas = [
        (SimpleNamespace(memory_type="semantic", memory_key=k, valid_at=None), "U lives in Lisbon")
        + ([], None, None)
        for k in keys
    ]
    tag = f"it.conflict_pinned.{secrets.token_hex(4)}.bulk"
    set_current_auth(
        AuthInfo(
            subject="sa:bot",
            org=org,
            namespaces=(_NS,),
            roles=("writer",),
            is_service_account=True,
            read_user_id="U",
        )
    )
    try:
        singles = [await check(k) for k in keys]
        set_query_tag(tag)
        bulk = await bulk_set._bulk_conflict_verdicts(
            put,
            [{"memory_type": "semantic"}] * len(keys),
            metas,
            [(i, None, None, None) for i in range(len(keys))],
            [emb] * len(keys),
            floors={"semantic": (0.85, 0.3)},
            ns_row={"default_conflict_policy": "auto_reinforce", "duplicate_threshold": 0.9},
        )
    finally:
        set_query_tag("")
        set_current_auth(None)
    for i, single in enumerate(singles):
        assert single.verdict == bulk[i].verdict == "rejected"
        assert single.pinned_blocker_id == bulk[i].pinned_blocker_id
        assert all(p.user_id == "U" for p in single.peers + bulk[i].peers), "V's row is unnamed"
    # Each fact read its peers codes-first, as memory.set does: one stage A per fact, no
    # batched join.
    logged = [q["query"] for q in await _logged(ch, tag)]
    assert len([q for q in logged if "embedding.size0" in q]) == len(keys)
    assert not [q for q in logged if "qidx" in q or "length(e.embedding)" in q]


# The rows of the indexed scope a write's conflict read is measured on: few here, and
# 250,000 or 2,500,000 for the scope sizes its CPU budget is stated for.
_INDEXED_ROWS = int(os.environ.get("LOOM_TEST_CONFLICT_ROWS") or 2_000)
# The CPU one namespace-wide write's conflict read may spend on a scope its graph
# serves: one read of the graph, one keyed rank of at most
# `memory_conflict_candidates_max` keys and one keyed read of their memory rows.
_CPU_BUDGET_S = 0.2
# The topics the indexed scope's vectors gather around: a row's nearest neighbours are
# its topic's, as in a real scope, so a graph passes its recall check.
_TOPICS = 50
# The row whose vector the measured write's is, and a topic whose rows carry a key
# vector a hair from it: their key rows are the index's nearest rows to the write, and
# none of them is a peer, since the check weighs value vectors.
_PROBED, _DECOY = 47, 13
# Another user's pinned rows, one in each of as many topics, none of them `_PROBED`'s:
# a write that names its user reads them beside its own peers.
_PINNED, _PINNED_USER = 5, "v"


def _topic_vec(n: str, hair: str = "") -> str:
    """Row `n`'s vector: its topic's centre and a smaller part of its own; with `hair`,
    a far smaller part of row `hair`'s beside, which keeps it apart from row `n`'s and
    from every other such vector, yet nearer row `n`'s than any row of its topic."""
    centre = f"(cityHash64(({n}) % {_TOPICS}, j) % 2000) / 1000.0 - 1.0"
    own = f"(cityHash64({n}, j, 1) % 2000) / 1000.0 - 1.0"
    apart = f" + 0.02 * ((cityHash64({hair}, j, 2) % 2000) / 1000.0 - 1.0)" if hair else ""
    return f"arrayMap(j -> toFloat32({centre} + 0.5 * ({own}){apart}), range({_DIM}))"


async def _seed_topics(ch: Any, org: str, model: str, rows: int, user: str) -> None:
    """`rows` live semantic memories of `user`, none pinned, numbered from 0, and
    `_PINNED` pinned ones of `_PINNED_USER`, numbered past them in every
    `_TOPICS // _PINNED`th topic from the first."""
    past = _TOPICS * (rows // _TOPICS + 1)
    await _seed_rows(ch, org, model, user, "number", rows)
    pinned = f"{past} + number * {_TOPICS // _PINNED}"
    await _seed_rows(ch, org, model, _PINNED_USER, pinned, _PINNED, pinned=True)


async def _seed_rows(
    ch: Any, org: str, model: str, user: str, n: str, rows: int, *, pinned: bool = False
) -> None:
    """`rows` live semantic memories of `user`, row `n` (an expression of `number`) under
    key `k<n>`, each with its search document of `model`; the `_DECOY` topic's rows with
    a key vector a hair from row `_PROBED`'s value vector, every other row with none."""
    key = f"concat('k', toString({n}))"
    decoy = f"({n}) % {_TOPICS} = {_DECOY}"
    await ch.execute(
        f"""
        INSERT INTO loom.memory
            (org, namespace, agent, user_id, session_id, memory_key, memory_type, value,
             version, pinned)
        SELECT '{org}', '{_NS}', 'bot', '{user}', '-', {key}, 'semantic',
               concat('fact ', toString({n})), 1, {int(pinned)}
        FROM numbers({rows})
        """
    )
    await ch.execute(
        f"""
        INSERT INTO loom.memory_embeddings
            (org, namespace, agent, user_id, session_id, memory_key, memory_type, scope,
             content_excerpt, embedding_model, embedding_dim, embedding,
             memory_key_embedding_dim, memory_key_embedding)
        SELECT '{org}', '{_NS}', 'bot', '{user}', '-', {key}, 'semantic', 'private',
               concat('fact ', toString({n})), '{model}', {_DIM}, {_topic_vec(n)},
               if({decoy}, {_DIM}, 0),
               if({decoy}, {_topic_vec(str(_PROBED), n)}, arrayWithConstant({_DIM}, 0))
        FROM numbers({rows})
        """
    )


# Each statement of an indexed conflict read, by a fragment only its text holds, before
# and after the query log puts its parameters' values in.
_INDEXED_READS = {
    "rank": "(agent, user_id, session_id, memory_key) IN ",
    "rows": "FROM loom.memory FINAL",
    "pinned": "m.pinned = 1",
}


@pytest.mark.slow
@pytest.mark.parametrize("user", ["-", "u"], ids=["namespace-wide", "named-user"])
@pytest.mark.parametrize("method", [vi.HNSW, vi.IVF])
async def test_a_writes_conflict_read_on_an_indexed_scope_fits_its_cpu_budget(
    monkeypatch: pytest.MonkeyPatch, method: str, user: str
) -> None:
    """A scope whose method row says `hnsw` or `ivf`, its graph built or its copy
    clustered, its rows `user`'s but for a few pinned rows of another user: one write's
    conflict read, as memory.set sends it for that user (`_writer_scope`,
    `_scoped_and_pinned_peers`), reads the index once, ranks the live heads of at most
    `memory_conflict_candidates_max` of the keys it proposed, and hands stage B no more
    ids. A write that names its user, whose rows are nearly all the scope's, reads the
    index too, and the namespace's pinned rows beside it, which hold the other user's.
    The write's nearest peers are its own topic's, its exact match first, whatever key
    rows sit nearer. Every statement named by the peer read's step in the query log is
    one of those. Prints each read's rows, bytes and CPU.

    `LOOM_TEST_CONFLICT_ROWS` sets the scope's size; CI runs 2,000 rows. The CPU budget
    is asserted for a namespace-wide writer on `hnsw`, the method the budget at 250,000
    rows is stated for: the graph read's cost follows its candidates, and no statement of
    that read scans the scope but the read of the pinned rows past the candidates, which
    reads the vectors of every granule that holds a pinned row and which this case's full
    page leaves unsent. The other figures are printed:
    - On `ivf` the read ranks the codes of every value row of the probed clusters,
      which the scan threshold bounds. A copy below the threshold is read as one
      cluster and the check scans the scope, so this case sets the threshold to half
      the scope's rows, with about one topic a cluster. At the defaults a 250,000-row
      scope is below the threshold, and past it 64 probes of about 10,000 rows rank
      about 640,000 rows.
    - A named user's read adds the read of the namespace's pinned rows, which reads the
      vectors of every granule that holds one: here the other user's few rows, in one
      granule, and with pins spread over every granule about a namespace-wide scan (the
      first case of this file). It also adds two counts of the index's rows, which the
      warm-up keeps, as a writer's later writes within a minute find them."""
    from server.core.ch import set_query_tag
    from server.embedding import get_embedder
    from server.memory.app import conflicts
    from server.memory.app.retrieval.memory_vector_leg import PEER_SCOPE
    from server.memory.app.vector_index_build import MEMORY
    from server.memory.domain.vector_index import MEMORY_INDEX
    from server.memory.store.conflict_candidates import PEER_LIMIT
    from tests.integration import _in_process, _vector_index

    org = unique_org(f"conflict-{method}")
    k = 20
    monkeypatch.setattr(settings, "memory_conflict_candidates_max", k)
    index = "loom.memory_ivf" if method == vi.IVF else "loom.memory_vectors"
    reads = {"index": f"FROM {index} ", **_INDEXED_READS}
    if user == "-":
        del reads["pinned"]  # a namespace-wide writer's own read holds every pinned row
    if method == vi.IVF:
        # The copy clustered at any size, about one topic a cluster.
        monkeypatch.setattr(settings, "vector_method_threshold_memory", _INDEXED_ROWS // 2)
        monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", _INDEXED_ROWS // _TOPICS)
    async with _in_process.stores() as ch:
        model = get_embedder().model_name
        await _seed_topics(ch, org, model, _INDEXED_ROWS, user)
        await _vector_index.set_method(org, _NS, method, spec=MEMORY_INDEX)
        if method == vi.IVF:
            await _vector_index.memory_ivf_until_ready(org, _NS, turns=8 + _INDEXED_ROWS // 10_000)
        else:
            # The graph of the scope the conflict read ranks, a build unit of its own.
            await _vector_index.build_until_ready(
                org, _NS, model=model, plane=MEMORY, scope=PEER_SCOPE
            )
        row = await ch.query_one(f"SELECT {_topic_vec(str(_PROBED))} AS v")
        params = {
            "org": org,
            "ns": _NS,
            "mt": "semantic",
            "self_key": "new",
            "emb": [round(float(x), 3) for x in row["v"]],
            "max_dist": 2.0,
            "dim": _DIM,
        }
        scope = conflicts._writer_scope(user)
        assert scope is not None and scope.narrowed is (user != "-")

        def read() -> Any:
            return conflicts._scoped_and_pinned_peers(
                ch, dict(params), scope, write_scope=EVERYWHERE_KEY, pinned=True
            )

        # The first read loads the method's state, the graph's or the copy's centroids,
        # the fleet's and a named user's share of the scope, which the process keeps: the
        # measured read sends the peer read's statements alone.
        await read()
        sent: list[tuple[str, dict[str, Any]]] = []
        query_all = ch.query_all

        async def recorded(sql: str, *args: Any, params: Any = None, **kw: Any) -> Any:
            sent.append((sql, dict(params or {})))
            return await query_all(sql, *args, params=params, **kw)

        monkeypatch.setattr(ch, "query_all", recorded)
        tag = f"it.conflict_indexed.{secrets.token_hex(4)}"
        set_query_tag(tag)
        try:
            peers = await read()
        finally:
            set_query_tag("")
            monkeypatch.setattr(ch, "query_all", query_all)
        logged = await _logged(ch, f"{tag} {conflicts.PEER_STEP}")

    for name, fragment in reads.items():
        assert len([sql for sql, _ in sent if fragment in sql]) == 1, (name, [s for s, _ in sent])
    (ranked,) = [p for sql, p in sent if reads["rank"] in sql]
    (rows,) = [p for sql, p in sent if reads["rows"] in sql]
    assert ranked["k"] == k and 0 < len(ranked["peer_keys"]) <= k
    assert 0 < len(rows["ids"]) <= k
    own = [r for r in peers if r["user_id"] == user]
    assert own[0]["memory_key"] == f"k{_PROBED}" and len(own) == PEER_LIMIT
    assert all(int(r["memory_key"][1:]) % _TOPICS == _PROBED for r in own), own
    # The other user's pinned rows lie outside a named user's read, inside the reach.
    foreign = [r for r in peers if r["user_id"] != user]
    assert len(foreign) == (0 if user == "-" else _PINNED), foreign
    assert all(r["pinned"] and r["user_id"] == _PINNED_USER for r in foreign), foreign

    # Every statement the step names is counted: a state, centroid or count read the
    # warm-up left uncached would be one more.
    assert len(logged) == len(reads), [q["query"] for q in logged]
    for q in logged:
        name = next(name for name, fragment in reads.items() if fragment in q["query"])
        print(
            f"{method} {user} {name}: {q['read_rows']} rows, {q['read_bytes']} B, "
            f"{int(q['cpu_us']) / 1e6:.3f} CPU-s"
        )
    cpu_s = sum(int(q["cpu_us"]) for q in logged) / 1e6
    print(f"{method} {user}: {cpu_s:.3f} CPU-s on {_INDEXED_ROWS} rows")
    if method == vi.HNSW and user == "-":
        assert cpu_s <= _CPU_BUDGET_S, f"{cpu_s:.3f} CPU-s on {_INDEXED_ROWS} rows"
