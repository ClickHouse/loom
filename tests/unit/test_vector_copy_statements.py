"""The reads that take a document chunk's vector from its coded copy (`loom.chunk_ivf`):
the vector leg's scans, the lexical leg's distances and tie groups, and the
near-duplicate check's vectors. Each is checked against the statement it sends: the copy
rows the scope holds, or those of exactly the keys the chunks' side selects, and the
settings it sends."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.core import naming
from server.core.vectors import codes_state
from server.knowledge.app import lexical_leg
from server.knowledge.domain import vector_copy
from server.knowledge.domain.near_duplicates import VectorPage
from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS
from server.knowledge.store import lexical, source_candidates
from server.knowledge.store import near_duplicates as nd_store
from server.knowledge.store import vector_copy as copy_repo
from server.knowledge.store.lexical import ranked_sql
from server.settings import settings

_KEY = lexical.KEY
_EMBEDDING = re.compile(r"\bembedding\b(?!_)")


@dataclass
class _Reads:
    """Records each statement with its parameters and settings; answers `rows(sql,
    params)` or no row, or raises `error`."""

    rows: Any = None
    error: Exception | None = None
    calls: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = field(default_factory=list)

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        settings: dict[str, Any] | None = None,
        **_: Any,
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {}), settings))
        if self.error is not None:
            raise self.error
        return list(self.rows(sql, params or {})) if self.rows else []

    async def raw_bytes(self, sql: str, params: dict[str, Any] | None = None) -> bytes:
        self.calls.append((sql, dict(params or {}), None))
        return b""


@pytest.fixture
def codes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The codes-first read applies to both tables."""
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    monkeypatch.setattr(codes_state, "codes_apply", lambda table, column: True)


@pytest.mark.parametrize("copy_coded", [False, True])
def test_the_copy_is_ranked_codes_first_where_its_own_column_is_coded(
    monkeypatch: pytest.MonkeyPatch, copy_coded: bool
) -> None:
    """Fails when a ranking of the copy follows the chunks' column, which a fresh install
    creates plain and an older one may still hold coded, rather than the copy's own:
    every vector but a derived shadow's is ranked from the copy, an access mirror's
    per-item read aside, which ranks its chunks' own."""
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    coded = {"loom.chunk_ivf": copy_coded, "loom.chunks": not copy_coded}
    monkeypatch.setattr(codes_state, "codes_apply", lambda table, column: coded[table])
    ch = _Reads()
    asyncio.run(copy_repo.ranked(["k"], {}, keyed=False, limit=10, ch=ch))
    asyncio.run(copy_repo.ranked(["k"], {}, keyed=True, limit=10, ch=ch))
    statements = [sql for sql, _, _ in ch.calls]
    statements.append(lexical.nearest_sql("t", places=10, copy=True))
    for sql in statements:
        assert ("vector_search_use_quantized_codes = 1" in sql) is copy_coded


def test_the_stores_spelled_out_table_is_the_copy() -> None:
    """The store spells the copy's table out for the statement censuses that read it."""
    assert copy_repo.COPY_TABLE == vector_copy.TABLE


def test_the_copy_ranking_reads_the_copy_rows_of_the_keys_the_chunks_select() -> None:
    """Fails when the keyed ranking reads a copy row of a key the chunks' side does not
    select, takes another namespace, org or model's rows, keeps the copy's set as a term (a
    record-time read ranks every version the scope holds), reads the scope's chunks more
    than once, or loses the bare order the codes-first read needs."""
    sql = ranked_sql(
        "org = {org:String} AND k", keyed=True, limit="{n:UInt32}", settings="SETTINGS x = 1"
    )
    assert sql == (
        f"SELECT {_KEY}, cosineDistance(embedding, {{q:Array(Float32)}}) AS distance "
        "FROM loom.chunk_ivf WHERE org = {org:String} AND namespace IN {nss:Array(String)} "
        "AND embedding_model = {model:String} "
        f"AND ({_KEY}) IN (SELECT {_KEY} FROM loom.chunks WHERE org = {{org:String}} AND k) "
        "ORDER BY distance ASC LIMIT {n:UInt32} SETTINGS x = 1"
    )
    assert "set_id" not in sql


def test_the_direct_ranking_reads_the_copy_rows_under_the_scope_itself() -> None:
    """Fails when the ranking of a scope the copy rows carry reads `loom.chunks` (a set of
    every key the scope selects, held in memory), drops the scope or the org, namespace and
    model, or loses the columns it measures from the copy row."""
    sql = ranked_sql(
        "hidden = 0 AND k",
        keyed=False,
        limit="{n:UInt32}",
        settings="",
        columns=", cosineDistance(embedding, {m:Array(Float32)}) AS query_distance",
    )
    assert sql == (
        f"SELECT {_KEY}, cosineDistance(embedding, {{q:Array(Float32)}}) AS distance, "
        "cosineDistance(embedding, {m:Array(Float32)}) AS query_distance "
        "FROM loom.chunk_ivf WHERE org = {org:String} AND namespace IN {nss:Array(String)} "
        "AND embedding_model = {model:String} AND hidden = 0 AND k "
        "ORDER BY distance ASC LIMIT {n:UInt32}"
    )
    assert "loom.chunks " not in sql
    assert ranked_sql("", keyed=False, limit="{n:UInt32}", settings="").endswith(
        "AND embedding_model = {model:String} ORDER BY distance ASC LIMIT {n:UInt32}"
    )


def test_a_with_clause_the_condition_reads_opens_the_keys_subquery() -> None:
    words = ranked_sql("w", keyed=True, limit="{p:UInt32}", settings="", words="WITH a AS words ")
    assert words.count("(WITH a AS words SELECT ") == 1
    assert words.endswith("ORDER BY distance ASC LIMIT {p:UInt32}")


@pytest.mark.usefixtures("codes")
@pytest.mark.parametrize("keyed", [False, True])
def test_a_scans_ranking_binds_its_limit_and_sends_the_copys_codes_first_read(
    keyed: bool,
) -> None:
    """Fails when the ranking's LIMIT and its settings' limit part, when it sends no
    codes-first read for the copy, or when a row it ranked is lost on the way back."""
    ch = _Reads(
        rows=lambda sql, params: [
            {
                "namespace": "kb",
                "source_uri": "doc://a",
                "chunk_idx": 2,
                "doc_version": 3,
                "distance": 0.25,
            }
        ]
    )
    where = ["org = {org:String}", "hasAnyTokens(content, {toks:Array(String)})"]
    got = asyncio.run(
        copy_repo.ranked(where, {"org": "acme", "q": [0.1]}, keyed=keyed, limit=30, ch=ch)
    )
    assert got == [
        {"namespace": "kb", "source_uri": "doc://a", "chunk_idx": 2, "doc_version": 3}
        | {"distance": 0.25}
    ]
    ((sql, params, sent),) = ch.calls
    assert ("FROM loom.chunks" in sql) is keyed
    assert params == {"org": "acme", "q": [0.1], "n": 30}
    assert "ORDER BY distance ASC LIMIT {n:UInt32} SETTINGS " in sql
    assert "vector_search_use_quantized_codes = 1" in sql
    # A text-index term keeps direct reads off, as the chunks' scan does.
    assert sent == lexical.text_index_settings(where)["settings"]


@pytest.mark.parametrize("keys", [copy_repo.KEYED_ROWS, copy_repo.KEYED_ROWS + 1])
def test_a_keyed_ranking_is_sent_only_for_a_scope_of_no_more_keys_than_its_bound(
    keys: int,
) -> None:
    """Fails when the keyed ranking is sent for a scope that selects more chunk rows than
    `KEYED_ROWS`, when the count that tells it reads past one row over the bound, sends the
    query's vectors or loses the text-index settings, or when the ranking bounds a set
    the scope's own terms build (a namespace's retired ingestions can outnumber the
    bound)."""
    where = ["org = {org:String}", "hasAnyTokens(content, {toks:Array(String)})"]
    ch = _Reads(rows=lambda sql, params: [{"n": keys}] if "count()" in sql else [])
    params = {"org": "acme", "q": [0.1], "from_q": [0.2], "toks": ["a"]}
    got = asyncio.run(copy_repo.ranked_within(where, params, limit=5, ch=ch))
    within = keys <= copy_repo.KEYED_ROWS
    assert got == ([] if within else None)
    (sql, bound, sent), *ranking = ch.calls
    assert sql == (
        "SELECT count() AS n FROM (SELECT 1 FROM loom.chunks WHERE "
        "org = {org:String} AND hasAnyTokens(content, {toks:Array(String)}) "
        "LIMIT {past:UInt32})"
    )
    assert bound == {"org": "acme", "toks": ["a"], "past": copy_repo.KEYED_ROWS + 1}
    assert sent == lexical.text_index_settings(where)["settings"]
    assert len(ranking) == within
    for ranked, _params, settings_sent in ranking:
        assert "FROM loom.chunks" in ranked and "max_rows_in_set" not in ranked
        assert settings_sent == lexical.text_index_settings(where)["settings"]


def _run_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """Two runs of a keyed ranking, the first ending at `doc://c`, and in each run's
    ranking the copy rows of its addresses: `doc://b` and `doc://c` in the first,
    `doc://y` in the second."""
    after = (params.get("run_ns_after", ""), params.get("run_after", ""))
    if "LIMIT 1 OFFSET {past:UInt32}" in sql:
        return [{"namespace": "kb", "source_uri": "doc://c"}] if after < ("kb", "doc://c") else []
    last = (params.get("run_ns_last", "kb"), params.get("run_last", "doc://z"))
    near = {"doc://b": 0.3, "doc://c": 0.1, "doc://y": 0.2}
    return sorted(
        (
            {"namespace": "kb", "source_uri": u, "chunk_idx": 0, "doc_version": 1, "distance": d}
            for u, d in near.items()
            if after < ("kb", u) <= last
        ),
        key=lambda r: r["distance"],
    )[: params["n"]]


_RUN_PAST = (
    "(namespace > {run_ns_after:String} "
    "OR (namespace = {run_ns_after:String} AND source_uri > {run_after:String}))"
)
_RUN_UPTO = (
    "(namespace < {run_ns_last:String} "
    "OR (namespace = {run_ns_last:String} AND source_uri <= {run_last:String}))"
)


def test_a_keyed_ranking_of_too_many_keys_ranks_them_a_run_at_a_time() -> None:
    """Fails when the keys a scope selects past `KEYED_ROWS` are ranked in one statement,
    when a run's ranking reads keys outside its range of the sort key (a key ranked
    twice, or a set past the bound), when a run's end is not read in the order of the
    sort key past the run before, when it sends the query's vectors or loses the
    text-index settings, or when the runs' rankings are not merged by distance."""
    where = ["org = {org:String}", "hasAnyTokens(content, {toks:Array(String)})"]
    params = {"org": "acme", "q": [0.1], "from_q": [0.2], "toks": ["a"]}
    ch = _Reads(rows=_run_rows)
    got = asyncio.run(copy_repo.ranked_in_runs(where, params, limit=2, ch=ch))
    assert [(r["source_uri"], r["distance"]) for r in got] == [("doc://c", 0.1), ("doc://y", 0.2)]
    first_end, first, second_end, second = ch.calls
    scope = "WHERE org = {org:String} AND hasAnyTokens(content, {toks:Array(String)})"
    order = " ORDER BY namespace, source_uri LIMIT 1 OFFSET {past:UInt32}"
    for (sql, bound, sent), past, after in (
        (first_end, "", {}),
        (second_end, f" AND {_RUN_PAST}", {"run_ns_after": "kb", "run_after": "doc://c"}),
    ):
        assert sql == f"SELECT namespace, source_uri FROM loom.chunks {scope}{past}{order}"
        assert bound == {"org": "acme", "toks": ["a"], "past": copy_repo.KEYED_ROWS - 1, **after}
        assert sent == lexical.text_index_settings(where)["settings"]
    sql, bound, sent = first
    assert f"{scope} AND {_RUN_UPTO}) ORDER BY" in sql and _RUN_PAST not in sql
    assert (bound["run_ns_last"], bound["run_last"], bound["n"]) == ("kb", "doc://c", 2)
    sql, bound, sent = second
    assert f"{scope} AND {_RUN_PAST}) ORDER BY" in sql and _RUN_UPTO not in sql
    assert (bound["run_ns_after"], bound["run_after"], bound["n"]) == ("kb", "doc://c", 2)
    for sql, bound, sent in (first, second):
        assert "FROM loom.chunks WHERE" in sql and bound["q"] == [0.1]
        assert sent == lexical.text_index_settings(where)["settings"]


def test_a_keyed_ranking_whose_first_run_holds_every_key_ranks_them_once() -> None:
    """Fails when a scope whose keys number no more than `KEYED_ROWS` by the time the runs
    are cut sends a second ranking or leaves keys unranked: the one run is every key."""
    ch = _Reads()
    assert asyncio.run(copy_repo.ranked_in_runs(["k"], {}, limit=3, ch=ch)) == []
    end, (ranked, bound, _sent) = ch.calls
    assert "LIMIT 1 OFFSET" in end[0] and "run_" not in ranked and "n" in bound


def test_the_distances_are_read_64_keys_a_statement_with_their_addresses() -> None:
    """Fails when a statement binds more keys than a keyed read of the chunks, leaves the
    addresses out (the copy's bloom index skips by them), sends a codes-first read (the
    distance must be the exact one), or sends a statement for no key."""
    keys = [("kb", f"doc://{i:03d}", i % 3, 1) for i in range(130)]
    ch = _Reads(
        rows=lambda sql, params: [
            {
                "namespace": k[0],
                "source_uri": k[1],
                "chunk_idx": k[2],
                "doc_version": k[3],
                "distance": 0.5,
            }
            for k in params["keys"]
        ]
    )
    got = asyncio.run(copy_repo.distances("acme", "m-1", [0.2, 0.4], keys, ch=ch, at_once=1))
    assert got == dict.fromkeys(keys, 0.5)
    assert [len(params["keys"]) for _, params, _ in ch.calls] == [64, 64, 2]
    for sql, params, sent in ch.calls:
        assert sent is None and "SETTINGS" not in sql
        assert params["uris"] == sorted({k[1] for k in params["keys"]})
        assert (params["org"], params["nss"], params["model"]) == ("acme", ["kb"], "m-1")
        assert "AND source_uri IN {uris:Array(String)} AND " in sql
        assert sql.split(" FROM ")[1].startswith("loom.chunk_ivf WHERE org = {org:String}")
    assert asyncio.run(copy_repo.distances("acme", "m-1", [0.2], [], ch=ch, at_once=1)) == {}
    assert len(ch.calls) == 3


@pytest.mark.parametrize(("at_once", "most"), [(8, 3), (2, 2), (1, 1)])
def test_the_distance_statements_run_at_once_as_the_caller_bounds_them(
    at_once: int, most: int
) -> None:
    """Fails when the statements of a page past one batch are sent one after another,
    beside a row read that sends its own at once, or past the caller's bound."""
    keys = [("kb", f"doc://{i:03d}", 0, 1) for i in range(135)]
    running = peak = 0

    class _Slow:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0)
            running -= 1
            return [
                {**dict(zip(_KEY.split(", "), k, strict=True)), "distance": 0.1}
                for k in params["keys"]
            ]

    got = asyncio.run(copy_repo.distances("acme", "m-1", [0.2], keys, ch=_Slow(), at_once=at_once))
    assert got == dict.fromkeys(keys, 0.1)
    assert peak == most


@pytest.mark.usefixtures("codes")
@pytest.mark.parametrize("copy", [False, True])
def test_a_tie_group_reads_the_table_its_namespaces_vectors_are_in(copy: bool) -> None:
    """Fails when a tie group over the copies ranks the chunks' own vectors, or one over a
    readable shadow, whose copy may lack rows until its fill, reads the copy, or when
    either loses the shortlist it asks for."""
    sql = lexical.nearest_sql("t", places=40, copy=copy, fetch_multiplier=12.5)
    assert sql.startswith(f"SELECT {_KEY}, cosineDistance(embedding, {{q:Array(Float32)}})")
    table = "loom.chunk_ivf" if copy else "loom.chunks"
    assert f" AS distance FROM {table} WHERE " in sql
    assert "ORDER BY distance ASC LIMIT {places:UInt32} SETTINGS " in sql
    assert "vector_search_index_fetch_multiplier = 12.5" in sql


def _tied(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """A tie group's nearest rows: the copy's of `kb`, and the chunks' of the shadow."""
    if "FROM loom.chunk_ivf" in sql:
        rows = [("kb", "doc://a", 0.4), ("kb", "doc://b", 0.1)]
    else:
        rows = [(naming.shadow_of("kb"), "doc://s", 0.2)]
    return [
        {"namespace": n, "source_uri": u, "chunk_idx": 0, "doc_version": 1, "distance": d}
        for n, u, d in rows
    ]


@pytest.mark.parametrize("shadowed", [False, True])
def test_a_tie_group_over_a_copy_ranks_a_readable_shadow_on_its_chunks_beside_it(
    shadowed: bool,
) -> None:
    """Fails when a tie group drops a readable shadow's chunks, whose copy may lack rows,
    or ranks the other namespaces' chunks on their own vectors for it; when the copy
    statement ranks the shadow's copy rows too, a second rank of each of its keys; or
    when the two lists are not merged by distance to the group's places."""
    shadow = naming.shadow_of("kb")
    nss = ["kb", shadow] if shadowed else ["kb"]
    params = {"org": "acme", "nss": nss, "model": "m-1", "q": [0.3], "toks": ["a"], "top_k": 5}
    ch = _Reads(rows=_tied)
    got = asyncio.run(lexical.tie_group(ch, ["org = {org:String}"], params, bits=7, places=2))
    tables = sorted(
        "chunk_ivf" if "FROM loom.chunk_ivf" in sql else "chunks" for sql, *_ in ch.calls
    )
    if not shadowed:
        assert tables == ["chunk_ivf"]
        assert all(lexical.IN_SHADOWS not in sql for sql, _p, _s in ch.calls)
        return
    assert tables == ["chunk_ivf", "chunks"]
    (beside,) = [call for call in ch.calls if "FROM loom.chunk_ivf" not in call[0]]
    assert f"AND {lexical.IN_SHADOWS} ORDER BY distance ASC" in beside[0]
    assert beside[1]["shadows"] == [shadow] and beside[1]["places"] == 2
    (copied,) = [call for call in ch.calls if "FROM loom.chunk_ivf" in call[0]]
    assert f"AND NOT {lexical.IN_SHADOWS}" in copied[0] and copied[1]["shadows"] == [shadow]
    assert [(r["namespace"], r["source_uri"]) for r in got] == [
        ("kb", "doc://b"),
        (shadow, "doc://s"),
    ]


@pytest.mark.parametrize("shadowed", [False, True])
def test_a_key_the_copy_ranks_twice_takes_one_place_of_a_tie_group(shadowed: bool) -> None:
    """Fails when a key whose copy row was written again before the delete of the first
    applied takes two places of a tie group over the copy, which leaves the page short:
    the copy is ranked `CANDIDATE_SPARE_KEYS` rows past the group's places, and each key
    keeps its nearest row."""
    shadow = naming.shadow_of("kb")

    def rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        found = (
            [("kb", "doc://a", 0.1), ("kb", "doc://a", 0.15), ("kb", "doc://b", 0.2)]
            if "FROM loom.chunk_ivf" in sql
            else [(shadow, "doc://s", 0.3)]
        )
        return [
            {"namespace": n, "source_uri": u, "chunk_idx": 0, "doc_version": 1, "distance": d}
            for n, u, d in found
        ][: params["places"]]

    nss = ["kb", shadow] if shadowed else ["kb"]
    params = {"org": "acme", "nss": nss, "model": "m-1", "q": [0.3], "toks": ["a"]}
    ch = _Reads(rows=rows)
    got = asyncio.run(lexical.tie_group(ch, ["org = {org:String}"], params, bits=7, places=2))
    assert [(r["source_uri"], r["distance"]) for r in got] == [("doc://a", 0.1), ("doc://b", 0.2)]
    bound = {"chunk_ivf" if "FROM loom.chunk_ivf" in sql else "chunks": p for sql, p, _ in ch.calls}
    assert bound["chunk_ivf"]["places"] == 2 + CANDIDATE_SPARE_KEYS
    assert bound.get("chunks", {"places": 2})["places"] == 2


def test_a_statement_that_ranks_nothing_sends_only_the_vectors_it_names() -> None:
    """Fails when a statement that ranks nothing, a keyed read among them, is sent the
    leg's limit or a query vector it does not name, or loses one it names."""
    params = {"org": "acme", "nss": ["kb"], "q": [0.1], "from_q": [0.2], "top_k": 5}
    assert source_candidates.unranked(params) == {"org": "acme", "nss": ["kb"]}
    named = "content, cosineDistance(embedding, {q:Array(Float32)}) AS distance"
    assert source_candidates.unranked(params, named) == {"org": "acme", "nss": ["kb"], "q": [0.1]}


def test_a_tie_group_over_shadows_alone_sends_no_copy_statement() -> None:
    """Fails when a tie group whose scope holds only readable shadows, whose chunks it
    ranks on their own vectors, still sends the copy's statement, which would rank each
    key a second time."""
    shadow = naming.shadow_of("kb")
    params = {"org": "acme", "nss": [shadow], "model": "m-1", "q": [0.3], "toks": ["a"]}
    ch = _Reads(rows=_tied)
    got = asyncio.run(lexical.tie_group(ch, ["org = {org:String}"], params, bits=7, places=2))
    [(sql, bound, _)] = ch.calls
    assert "FROM loom.chunks WHERE " in sql and f"AND {lexical.IN_SHADOWS} " in sql
    assert bound["shadows"] == [shadow]
    assert [(r["namespace"], r["source_uri"]) for r in got] == [(shadow, "doc://s")]


def _shadow_readable(monkeypatch: pytest.MonkeyPatch) -> str:
    """Let the request read a label set of `docs`'s derived shadow, and name it."""
    from server.core import label_scope

    shadow = naming.shadow_of("docs")

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, shadows={shadow: (7,)})

    monkeypatch.setattr(label_scope, "_loader", loader)
    return shadow


@pytest.mark.parametrize("copy", [False, True])
def test_a_near_duplicate_read_of_a_copy_reads_a_readable_shadows_chunks_beside_it(
    monkeypatch: pytest.MonkeyPatch, copy: bool
) -> None:
    """Fails when the near-duplicate check's page or sections over the copy drop a
    readable shadow's chunks, whose copy may lack rows until its fill, or read the
    namespace's own vectors from the chunks for it. A read of the chunks takes the shadow
    in its one scope."""
    shadow = _shadow_readable(monkeypatch)
    ch = _Reads()
    asyncio.run(
        nd_store.section_vectors_page(
            "acme", "docs", model="m-1", dim=8, page=_page(), copy=copy, ch=ch
        )
    )
    asyncio.run(
        nd_store.section_vectors(
            "acme",
            "docs",
            model="m-1",
            dim=8,
            sections=[("docs", "doc://a", 0, '["S0"]')],
            versions={("docs", "doc://a"): 1},
            copy=copy,
            ch=ch,
        )
    )
    for sql, params, _ in ch.calls:
        flat = " ".join(sql.split())
        assert ("UNION ALL" in flat) is copy and ("chunk_ivf" in flat) is copy
        if not copy:
            assert "shadows" not in params and shadow in params.values()
            continue
        joined, beside = flat.split(" UNION ALL ")
        assert params["shadows"] == [shadow]
        assert "cp.embedding" in joined and not _EMBEDDING.search(
            joined.split("FROM loom.chunks")[1].split(") AS c")[0]
        )
        assert beside.startswith("SELECT namespace, source_uri, ")
        assert " FROM loom.chunks WHERE " in beside
        assert f"AND {lexical.IN_SHADOWS} AND " in beside and "CAST(embedding AS" in beside


def test_a_near_duplicate_read_of_a_copy_with_no_readable_shadow_reads_the_copy_alone() -> None:
    ch = _Reads()
    asyncio.run(
        nd_store.section_vectors_page(
            "acme", "docs", model="m-1", dim=8, page=_page(), copy=True, ch=ch
        )
    )
    ((sql, params, _),) = ch.calls
    assert "UNION ALL" not in sql and "shadows" not in params


def _page() -> VectorPage:
    return VectorPage(
        namespaces=("docs", "docs"),
        uris=("doc://a", "doc://b"),
        versions=(1, 2),
        doc_ords=(0, 1),
        rows=12,
        to_idx=40,
    )


@pytest.mark.parametrize("copy", [False, True])
def test_a_near_duplicate_page_takes_its_vectors_from_one_table(copy: bool) -> None:
    """Fails when a page over the copy reads the chunks' vectors, joins a copy row
    the chunks' side does not select (another namespace, version or chunk), multiplies a
    key held in two copy rows, or changes the RowBinary layout the decoder reads."""
    ch = _Reads()
    asyncio.run(
        nd_store.section_vectors_page(
            "acme", "docs", model="m-1", dim=8, page=_page(), copy=copy, ch=ch
        )
    )
    ((sql, params, _),) = ch.calls
    flat = " ".join(sql.split())
    assert flat.startswith(
        "SELECT toUInt16(indexOf({versions:Array(Tuple(String, String, UInt64))}, "
        "(namespace, source_uri, doc_version)) - 1) AS doc_ord,"
    )
    assert flat.endswith(
        "ORDER BY source_uri, namespace, chunk_idx LIMIT {n:UInt32} FORMAT RowBinary"
    )
    assert params["versions"] == [("docs", "doc://a", 1), ("docs", "doc://b", 2)]
    assert params["dim"] == 8 and params["n"] == 12
    if copy:
        assert "cp.embedding AS v FROM (" in flat
        assert f"SELECT {_KEY}, toUInt32(JSONExtractUInt(chunk_metadata, 'section_idx'))" in flat
        assert f") AS cp USING ({_KEY})" in flat
        assert f"LIMIT 1 BY {_KEY}" in flat
        copied = flat.split("INNER JOIN (")[1].lstrip()
        assert copied.startswith(
            f"SELECT {_KEY}, embedding FROM loom.chunk_ivf WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND embedding_model = {model:String} "
            "AND source_uri >= {first:String}"
        )
        chunks = flat.split("INNER JOIN (")[0]
        assert "embedding_dim = {dim:UInt16}" in chunks
        assert "length(embedding)" not in flat
        assert not _EMBEDDING.search(chunks.split("FROM loom.chunks")[1])
    else:
        assert "CAST(embedding AS Array(BFloat16)) AS v FROM loom.chunks" in flat
        assert "chunk_ivf" not in flat


@pytest.mark.parametrize("copy", [False, True])
def test_a_sections_vectors_take_their_chunks_from_one_table(copy: bool) -> None:
    """Fails when the sections' sums over the copy read the chunks' vectors, or
    when the join holds the copy rows of the documents' every chunk in its table: the copy
    rows stream through it, and the table holds the candidate sections' chunk keys alone."""
    ch = _Reads()
    asyncio.run(
        nd_store.section_vectors(
            "acme",
            "docs",
            model="m-1",
            dim=8,
            sections=[("docs", "doc://a", 0, '["S0"]'), ("docs", "doc://b", 1, "")],
            versions={("docs", "doc://a"): 1, ("docs", "doc://b"): 2},
            copy=copy,
            ch=ch,
        )
    )
    ((sql, params, _),) = ch.calls
    flat = " ".join(sql.split())
    assert "CAST(sumForEach(v) AS Array(Float32)) AS vector" in flat
    assert params["uris"] == ["doc://a", "doc://b"]
    if copy:
        assert "CAST(cp.embedding AS Array(Float32)) AS v" in flat
        copied, chunks = flat.split("INNER JOIN (")
        assert copied.endswith(f"LIMIT 1 BY {_KEY}) AS cp ")
        assert "FROM loom.chunk_ivf" in copied and "loom.chunk_ivf" not in chunks
        joined, _outer = chunks.split(f") AS c USING ({_KEY})")
        assert joined.endswith(
            "AND (namespace, source_uri, section_idx, path_raw) "
            "IN {sections:Array(Tuple(String, String, UInt64, String))} "
        )
        assert not _EMBEDDING.search(joined) and "length(embedding)" not in flat
    else:
        assert "CAST(embedding AS Array(Float32)) AS v FROM loom.chunks" in flat
        assert "chunk_ivf" not in flat


# --- The lexical leg's row reads ---

_ROW = {"content": "text", "context": "", "tags": [], "chunk_metadata": "{}", "revision": 0}


def _leg_reads() -> _Reads:
    """A client that holds every key's row, and the copy's distance of every key but
    `doc://gone`'s. Every namespace but a readable shadow holds its copy."""

    def rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        keys = params["keys"]
        if "FROM loom.chunk_ivf" in sql:
            return [
                {
                    "namespace": n,
                    "source_uri": u,
                    "chunk_idx": i,
                    "doc_version": v,
                    "distance": 0.125,
                }
                for n, u, i, v in keys
                if u != "doc://gone"
            ]
        distance = {"distance": 0.5} if "AS distance" in sql else {}
        return [
            {"namespace": n, "source_uri": u, "chunk_idx": i, "doc_version": v, **_ROW, **distance}
            for n, u, i, v in keys
        ]

    return _Reads(rows=rows)


_COMMON = {"org": "acme", "nss": ["kb"], "model": "m-1", "q": [0.3], "top_k": 5}
_KEYS = [("kb", "doc://a", 0, 1), ("kb", "doc://gone", 1, 1)]


def test_the_leg_reads_its_distances_from_the_copy_beside_the_rows() -> None:
    """Fails when the row read reads a vector, when the distances are not read from the
    copy, or when a key the copy lacks takes a distance that orders it ahead of any read
    one."""
    ch = _leg_reads()
    rows = asyncio.run(lexical_leg._rows(ch, _KEYS, ["org = {org:String}"], dict(_COMMON)))
    assert {key: row["distance"] for key, row in rows.items()} == {
        _KEYS[0]: 0.125,
        _KEYS[1]: lexical_leg._UNREAD_DISTANCE,
    }
    row_read, distances = sorted(ch.calls, key=lambda call: "chunk_ivf" in call[0])
    assert not _EMBEDDING.search(row_read[0]) and "q" not in row_read[1]
    assert "FROM loom.chunk_ivf" in distances[0] and distances[1]["q"] == [0.3]


def test_the_leg_reads_a_shadows_distances_with_its_rows_and_the_rest_from_the_copy() -> None:
    """Fails when a key of a readable shadow, whose copy may lack rows until its fill,
    takes its distance from the copy, or when a key of a namespace beside it reads its
    vector from the chunks."""
    ch = _leg_reads()
    shadow = (naming.shadow_of("kb"), "doc://s", 0, 1)
    common = {**_COMMON, "nss": ["kb", shadow[0]]}
    rows = asyncio.run(lexical_leg._rows(ch, [_KEYS[0], shadow], ["org = {org:String}"], common))
    assert {key: row["distance"] for key, row in rows.items()} == {_KEYS[0]: 0.125, shadow: 0.5}
    copied = [params["keys"] for sql, params, _ in ch.calls if "FROM loom.chunk_ivf" in sql]
    assert copied == [[_KEYS[0]]]
    read = [
        (bool(_EMBEDDING.search(sql)), params["keys"])
        for sql, params, _ in ch.calls
        if "FROM loom.chunk_ivf" not in sql
    ]
    assert read == [(False, [_KEYS[0]]), (True, [shadow])]


def test_a_failed_read_of_the_copys_distances_fails_the_row_read() -> None:
    """Fails when a failed read of the distances from the copy is answered from the
    chunks' vectors: the row read fails with it, as with a failed read of the chunks."""
    ch = _leg_reads()
    rows = ch.rows

    def copy_fails(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "FROM loom.chunk_ivf" in sql:
            raise RuntimeError("copy part unreadable")
        return rows(sql, params)

    ch.rows = copy_fails
    with pytest.raises(RuntimeError, match="unreadable"):
        asyncio.run(lexical_leg._rows(ch, _KEYS, ["org = {org:String}"], dict(_COMMON)))
    assert not any(_EMBEDDING.search(sql) for sql, _, _ in ch.calls if "chunk_ivf" not in sql)


def test_a_read_of_the_rows_alone_asks_for_no_vector() -> None:
    ch = _leg_reads()
    asyncio.run(lexical_leg._rows(ch, _KEYS, ["org = {org:String}"], dict(_COMMON), distance=False))
    ((sql, params, _),) = ch.calls
    assert not _EMBEDDING.search(sql) and "q" not in params
    assert not _EMBEDDING.search(lexical_leg._FIELDS)
