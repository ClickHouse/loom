"""A statement that serves a request reads only its own scope's retired ingestions.

The live-chunk predicate excludes retired ingestions with a subquery over
`loom.chunk_supersessions`. A request's statement names the org and the namespaces it
reads there, a prefix of the table's sort key, so another tenant's retired ingestions
are neither read nor able to change what the statement returns.
"""

from __future__ import annotations

import asyncio
import re
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.app import bm25, source_search
from server.knowledge.app.search import (
    HybridSearchQuery,
    hybrid_search,
    keys_search,
    lexical_search,
)
from server.knowledge.domain.live_chunks import (
    LIVE_CHUNK_SQL_ALL,
    live_chunk_at_sql,
    live_chunk_sql,
)
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import inspect as inspect_repo
from server.knowledge.store import past_time as past_time_repo
from server.knowledge.store import restore as restore_repo
from server.knowledge.store import source_candidates, source_documents, sources
from server.memory.store import term_freq
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ROOT = Path(__file__).resolve().parents[2]
MODEL = "embed-a"
OTHER_MODEL = "embed-b"

_SUBQUERY_HEAD = (
    "NOT IN (SELECT org, namespace, embedding_model, source_uri, doc_version"
    " FROM loom.chunk_supersessions"
)
_SCOPED = re.compile(
    r"^ WHERE org = \{org:String\} AND namespace (= \{\w+:String\}|IN \{\w+:Array\(String\)\})"
    r"( AND embedding_model = \{\w+:String\})?$"
)


def _subquery_scopes(sql: str) -> list[str]:
    """What follows the side table's name in each liveness subquery of `sql`, up to the
    subquery's closing parenthesis: '' for one that names no scope."""
    scopes = []
    for rest in sql.split(_SUBQUERY_HEAD)[1:]:
        depth, end = 0, 0
        for end, char in enumerate(rest):  # noqa: B007 — `end` is the closing parenthesis
            if char == ")" and depth == 0:
                break
            depth += {"(": 1, ")": -1}.get(char, 0)
        scopes.append(rest[:end])
    return scopes


async def _drain(stream: AbstractAsyncContextManager[Any]) -> None:
    """Open a streamed read and read it to its end."""
    async with stream as rows:
        async for _ in rows:
            pass


async def _drive(ch: RecordingCH, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Issue the statements of each request path that reads live chunks; the number of
    statements recorded before each path, by its name."""
    monkeypatch.setattr(source_documents, "get_client", lambda: ch)
    monkeypatch.setattr(source_candidates, "get_client", lambda: ch)
    monkeypatch.setattr(source_documents.pg, "enabled", lambda: False)
    bm25.reset_cache()
    query = HybridSearchQuery(
        org="o",
        namespaces=("a", "b"),
        embedding_model=MODEL,
        query_vec=[0.1] * 8,
        top_k=5,
        tokens=["refund"],
        idfs=[1.0],
        avgdl=10.0,
        keys=["refund"],
    )
    key = ("a", "doc", 0, 1, 1)
    # A read plan whose one source mirrors namespace `a`; the fake answers no candidate,
    # so the plan checks none.
    plan: Any = SimpleNamespace(
        discovery_sources={("mirror", "s1"): "a"},
        discovery_reader=None,
        failed=False,
        unread=False,
    )
    paths: dict[str, Any] = {
        "search vector leg": lambda: hybrid_search(query, ch=ch),
        "search lexical leg": lambda: lexical_search(query, ch=ch),
        "search keys leg": lambda: keys_search(query, ch=ch),
        "list": lambda: documents_repo._live_chunk_counts("o", [("a", "doc"), ("b", "doc")], ch),
        "get": lambda: chunks_repo.list_for_doc("o", "a", "doc", embedding_model=MODEL, ch=ch),
        "document counts": lambda: chunks_repo.count_active_for_doc("o", "a", "doc", ch=ch),
        "revision counts": lambda: chunks_repo.count_revision(
            "o", "a", "doc", revision=1, upto_version=1, ch=ch
        ),
        "version counts": lambda: chunks_repo.count_version("o", "a", "doc", 1, ch=ch),
        "live versions": lambda: chunks_repo.live_versions_by_uri(
            "o", "a", ["doc"], embedding_model=MODEL, ch=ch
        ),
        "retire": lambda: chunks_repo.mark_doc_superseded(
            "o", "a", "doc", embedding_model=MODEL, ch=ch
        ),
        "inspect": lambda: inspect_repo.chunk_models("o", "a", ch=ch),
        "inspect documents": lambda: inspect_repo.document_chunks("o", "a", ["doc"], MODEL, ch=ch),
        "restore": lambda: restore_repo.live_versions("o", "a", "doc", 1, ch=ch),
        "BM25 corpus statistics": lambda: bm25.corpus_stats(
            ch, org="o", namespaces=["a", "b"], embedding_model=MODEL
        ),
        "BM25 term frequencies": lambda: term_freq.rebuild(
            ch, org="o", namespace="a", planes=("knowledge",)
        ),
        "source copy": lambda: sources.document_at("o", "a", "doc", ch=ch),
        "source copies": lambda: sources.assigned_stored_at("o", "a", "s1", ["doc"], ch=ch),
        "source chunk count": lambda: source_documents.list_chunk_count("o", "a", "doc", 1, None),
        "source chunks": lambda: source_candidates.chunks("o", MODEL, [key], ch=ch),
        "source chunk identities": lambda: _drain(
            source_documents.chunk_candidates("o", "a", "doc", MODEL)
        ),
        "source discovery vector leg": lambda: source_search.collect_leg(
            plan, query, "semantic", limit=5
        ),
        "source discovery lexical leg": lambda: source_search.collect_leg(
            plan, query, "lexical", limit=5
        ),
        "source discovery keys leg": lambda: source_search.collect_leg(
            plan, query, "keys", limit=5
        ),
    }
    starts = {}
    for name, issue in paths.items():
        starts[name] = len(ch.calls)
        try:
            await issue()
        except ValueError:
            # A read that requires a row raises on the fake's empty answer, after its
            # statement was recorded.
            pass
    bm25.reset_cache()
    return starts


def test_every_request_path_statement_scopes_the_subquery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request path's liveness subquery lacks `org =` and its namespace term
    (it would read every tenant's retired ingestions), or names a parameter the statement
    does not bind."""
    ch = RecordingCH(strict=False)
    starts = asyncio.run(_drive(ch, monkeypatch))
    ends = [*list(starts.values())[1:], len(ch.calls)]
    for (name, start), end in zip(starts.items(), ends, strict=True):
        scopes = [
            (scope, statement.params)
            for statement in ch.calls[start:end]
            for scope in _subquery_scopes(statement.sql)
        ]
        assert scopes, f"{name}: no statement with the liveness subquery was issued"
        for scope, params in scopes:
            assert _SCOPED.match(scope), f"{name}: the subquery's scope is {scope!r}"
            unbound = set(re.findall(r"\{(\w+):", scope)) - set(params)
            assert not unbound, f"{name}: the subquery names unbound {sorted(unbound)}"


def test_the_search_legs_scope_the_subquery_by_model() -> None:
    """A search reads one embedding model, so its subquery reads that model's retired
    ingestions only: fails when a leg drops the model from the scope."""
    scoped = live_chunk_sql(namespaces="nss", model="model")
    assert scoped.endswith(
        " WHERE org = {org:String} AND namespace IN {nss:Array(String)}"
        " AND embedding_model = {model:String})"
    )
    ch = RecordingCH(strict=False)
    query = HybridSearchQuery(
        org="o",
        namespaces=("a",),
        embedding_model=MODEL,
        query_vec=[0.1] * 8,
        top_k=5,
        tokens=["refund"],
        idfs=[1.0],
        avgdl=10.0,
        keys=["refund"],
    )

    async def legs() -> None:
        await hybrid_search(query, ch=ch)
        await lexical_search(query, ch=ch)
        await keys_search(query, ch=ch)

    asyncio.run(legs())
    assert len(ch.calls) == 3
    for statement in ch.calls:
        assert scoped in statement.sql
        assert statement.params["nss"] == ["a"] and statement.params["model"] == MODEL


def test_only_the_named_readers_use_the_unscoped_form() -> None:
    """The erasure census and the erasure health statement read every namespace in one
    statement. Fails when another module imports the unscoped form or builds it from the
    private helper."""
    importers, builders = set(), set()
    for path in (ROOT / "server").rglob("*.py"):
        text = path.read_text()
        rel = str(path.relative_to(ROOT))
        if "LIVE_CHUNK_SQL_ALL" in text:
            importers.add(rel)
        if "_live_chunk_sql(" in text:
            builders.add(rel)
    assert importers == {
        "server/knowledge/domain/live_chunks.py",
        "server/erasure/store/census.py",
        "server/erasure/store/health.py",
    }
    assert builders == {"server/knowledge/domain/live_chunks.py"}
    assert " WHERE " not in LIVE_CHUNK_SQL_ALL


def test_the_integrity_census_reads_the_retired_ingestions_of_its_candidates() -> None:
    """The census's edge statement scopes the side table by the org and the namespaces
    it computes: fails when it reads every org's retired ingestions again."""
    from server.observability import integrity_census

    sql = integrity_census.graph_sql("namespace > {ns_lo:String}")
    assert _subquery_scopes(sql) == [" WHERE org = {org:String} AND has(candidates, namespace)"]


def _chunk(org: str, namespace: str, uri: str, *, model: str = MODEL) -> str:
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
        "doc_version, embedding_model, embedding_dim, embedding) VALUES "
        f"('{org}', '{namespace}', '{uri}', 0, 'deploy window', 'runbook', 1, '{model}', "
        "3072, arrayWithConstant(3072, toBFloat16(0.1)))"
    )


def _retired(org: str, namespace: str, uri: str, *, model: str = MODEL) -> str:
    return (
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        f"doc_version, superseded_at) VALUES ('{org}', '{namespace}', '{model}', '{uri}', 1, "
        "now())"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_retired_version_in_another_namespace_does_not_hide_a_live_one() -> None:
    """The same address and version is live in namespace `a`, retired in namespace `b`,
    retired in another org's `a` and retired in `a` under another model. Each read
    returns its own scope's live chunks only: fails when a retired ingestion of another
    namespace, org or model hides a live chunk, and when the scope a statement names
    misses its own retired ingestions, which would serve them as live."""
    ch = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk("o", "a", "doc"),
        _chunk("o", "b", "doc"),
        _retired("o", "b", "doc"),
        _chunk("p", "a", "doc"),
        _retired("p", "a", "doc"),
        _chunk("o", "a", "doc", model=OTHER_MODEL),
        _retired("o", "a", "doc", model=OTHER_MODEL),
        _chunk("o", "a", "old"),
        _retired("o", "a", "old"),
    )

    def found(org: str, *namespaces: str, model: str = MODEL) -> set[tuple[str, str]]:
        query = HybridSearchQuery(
            org=org,
            namespaces=namespaces,
            embedding_model=model,
            query_vec=[0.1] * 3072,
            top_k=20,
        )
        return {(h.namespace, h.source_uri) for h in asyncio.run(hybrid_search(query, ch=ch))}

    # The namespace list, with the model: the search legs.
    assert found("o", "a") == {("a", "doc")}
    assert found("o", "a", "b") == {("a", "doc")}
    assert found("o", "b") == set()
    assert found("p", "a") == set()
    assert found("o", "a", model=OTHER_MODEL) == set()
    # One namespace, across models: only the live model's chunk counts.
    assert asyncio.run(chunks_repo.count_active_for_doc("o", "a", "doc", ch=ch)) == 1
    assert asyncio.run(chunks_repo.count_active_for_doc("o", "a", "old", ch=ch)) == 0
    assert asyncio.run(chunks_repo.count_active_for_doc("o", "b", "doc", ch=ch)) == 0
    # One namespace and one model.
    live = chunks_repo.live_versions_by_uri
    assert asyncio.run(live("o", "a", ["doc", "old"], embedding_model=MODEL, ch=ch)) == {"doc": {1}}
    assert asyncio.run(live("o", "a", ["doc"], embedding_model=OTHER_MODEL, ch=ch)) == {}
    # The namespaces of a page of documents, across models.
    counts = asyncio.run(
        documents_repo._live_chunk_counts("o", [("a", "doc"), ("a", "old"), ("b", "doc")], ch)
    )
    assert counts == {("a", "doc"): 1}


def test_the_predicate_at_a_time_bounds_the_stamp_and_the_retirement() -> None:
    """Fails when a read at a record time counts an ingestion written after it, counts
    one retired after it as retired, or reads another namespace's retirements."""
    sql = live_chunk_at_sql(namespace="ns", model="model")
    assert sql.startswith("doc_version <= {k:UInt64} AND doc_superseded_at IS NULL AND ")
    assert sql.endswith(
        "FROM loom.chunk_supersessions WHERE org = {org:String} AND namespace = {ns:String}"
        " AND embedding_model = {model:String} AND superseded_at <= {k_s:DateTime})"
    )
    assert "embedding_model" not in _subquery_scopes(live_chunk_at_sql(namespace="ns"))[0]
    # A statement that reads every model but one reads those models' retirements.
    assert live_chunk_at_sql(namespace="ns", not_model="model").endswith(
        " AND namespace = {ns:String} AND embedding_model != {model:String}"
        " AND superseded_at <= {k_s:DateTime})"
    )


@pytest.mark.parametrize(
    "pair",
    [
        {"source_uri": "uri", "source_uris": "uris"},
        {"model": "model", "not_model": "other"},
    ],
    ids=["the documents", "the models"],
)
def test_the_predicate_at_a_time_takes_one_of_each_pair(pair: dict[str, str]) -> None:
    """Fails when two terms that name the same bound of the subquery are both taken:
    the second would narrow the first without the caller seeing it."""
    with pytest.raises(ValueError, match="at most one of " + " and ".join(pair)):
        live_chunk_at_sql(namespace="ns", **pair)


def test_a_read_of_named_documents_at_a_time_reads_their_retirements_alone() -> None:
    """Fails when the passages of one document, or the ingestions of the documents a
    search judges, are read with a liveness subquery that names no address (it would
    read every retirement row of the namespace), or one the statement does not bind."""
    ch = RecordingCH(strict=False)
    at = datetime(2031, 5, 1, 12, 0, 0)

    async def reads() -> None:
        await past_time_repo.passages_at("o", "a", MODEL, "doc", 7, at, ch=ch)
        await past_time_repo.ingestions_at("o", "a", MODEL, ["doc", "old"], 7, at, ch=ch)

    asyncio.run(reads())
    passages, ingestions = ch.calls
    for statement, address in (
        (passages, "source_uri = {uri:String}"),
        (ingestions, "source_uri IN {uris:Array(String)}"),
    ):
        (scope,) = _subquery_scopes(statement.sql)
        assert scope == (
            " WHERE org = {org:String} AND namespace = {ns:String}"
            f" AND {address} AND superseded_at <= {{k_s:DateTime}}"
        )
        assert not set(re.findall(r"\{(\w+):", scope)) - set(statement.params)
    assert (passages.params["uri"], ingestions.params["uris"]) == ("doc", ["doc", "old"])
