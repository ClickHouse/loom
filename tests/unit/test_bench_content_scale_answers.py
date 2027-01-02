"""bench/content_scale_answers.py with no server or provider: the search, the training, the
directory and the embedder are fakes, and the windows' read runs on clickhouse-local."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import math
import shlex
import socket
import sys
import time
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from bench import agent_command
from bench import beir_knowledge as beir
from bench import content_scale_agents as agents
from bench import content_scale_answers as answers
from bench import content_scale_corpus as corpus
from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench.knowledge_retrieval import digest
from server.core import content_directory
from server.core.schema import content_migrate
from server.embedding import content as content_embedding
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import content_search
from server.knowledge.app.search_legs import fused_rows
from server.knowledge.domain.access_groups import PRINCIPAL_ALL, PRINCIPAL_NAMESPACE
from server.knowledge.domain.content_seal import doc_address
from server.llm.embedding_route import Reads
from server.observability import cost_accumulator
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_bench_content_scale_agents import _today_server


def _per_query(n: int, delta: float = 0.0) -> tuple[dict[str, float], dict[str, float]]:
    today = {f"q{i}": (i % 10) / 10 for i in range(n)}
    return {q: v + delta for q, v in today.items()}, today


def test_the_section_is_what_the_answers_gate_reads_and_judges() -> None:
    shard, today = _per_query(gates.ANSWER_QUERIES)
    short_shard, short_today = _per_query(gates.ANSWER_QUERIES - 1)
    worse, _ = _per_query(gates.ANSWER_QUERIES, delta=-0.05)
    section: dict[str, Any] = {"instrument": {"page": answers.PAGE}}
    for way in gates.ANSWER_WAYS:
        section[way] = {"scifact": answers.compared(shard, today)}

    result = gates.answers({"answers": section}, gates.Model())

    assert result.verdict == "pass"
    assert [c.name for c in result.checks] == [f"{w}: scifact" for w in gates.ANSWER_WAYS]
    section[answers.LISTS]["nfcorpus"] = answers.compared(short_shard, short_today)
    section[answers.EXHAUSTIVE]["arguana"] = answers.compared(worse, today)
    found = {c.name: c for c in gates.answers({"answers": section}, gates.Model()).checks}
    assert found[f"{answers.LISTS}: nfcorpus"].verdict == "fail"
    assert found[f"{answers.LISTS}: nfcorpus"].detail.startswith("unresolved")
    assert found[f"{answers.EXHAUSTIVE}: arguana"].verdict == "fail"
    assert "-5.00 points" in found[f"{answers.EXHAUSTIVE}: arguana"].detail


def test_identical_runs_compare_at_zero_with_no_width() -> None:
    shard, today = _per_query(40)

    row = answers.compared(shard, today)

    assert (row["mean"], row["lower"], row["upper"]) == (0.0, 0.0, 0.0)
    assert row["queries"] == 40
    assert row["wins_losses_ties"] == [0, 0, 40]
    assert row["shard_ndcg@10"] == row["today_ndcg@10"]


def test_a_known_per_query_delta_gives_its_mean_in_points() -> None:
    shard, today = _per_query(30, delta=0.05)
    row = answers.compared(shard, today)
    assert row["mean"] == pytest.approx(5.0)
    assert row["lower"] == pytest.approx(5.0) and row["upper"] == pytest.approx(5.0)

    today = {"a": 0.5, "b": 0.5, "c": 0.5, "d": 0.5}
    shard = {"a": 0.6, "b": 0.48, "c": 0.5, "d": 0.54}
    row = answers.compared(shard, today)
    assert row["mean"] == pytest.approx(3.0)
    assert row["lower"] < row["mean"] < row["upper"]
    assert row["wins_losses_ties"] == [2, 1, 1]
    assert answers.compared(shard, today) == row  # a fixed seed


def _set() -> answers.BeirSet:
    return answers.BeirSet(
        name="toy",
        namespace="beir-toy",
        queries={"q1": "first query", "d1": "second query"},
        qrels={"q1": {"d1": 2, "d0": 0}, "d1": {"d0": 1}},
        today={"q1": 0.0, "d1": 1.0},
        instrument={"corpus": "beir:tag", "chunks": 2},
        titles={"beir:d0": "", "beir:d1": ""},
    )


def _placed() -> answers.Placed:
    def entry(namespace: str, shard: int) -> Any:
        return SimpleNamespace(namespace=namespace, shard_ids=lambda: (shard,))

    return answers.Placed(
        uris=["beir:d0", "beir:d1"],
        exhaustive=entry("toy-x", 1),
        lists=[entry(f"toy-l{i:02d}", 2 + i) for i in range(answers.SLICES)],
        vectors={"first query": [1.0, 0.0], "second query": [0.0, 1.0]},
    )


async def test_each_answer_asks_the_page_lexical_weight_and_depth_of_knowledge_search(
    monkeypatch,
) -> None:
    asked: list[dict[str, Any]] = []

    async def search(org, namespaces, query, principals, **kw) -> Any:
        reads = Reads.of(org, namespaces)
        vector = await content_embedding.documents_vector(query, "prefix:2:m", reads=reads)
        asked.append(
            {
                "org": org,
                "namespaces": namespaces,
                "query": query,
                "vector": vector,
                "principals": principals,
                "depth": settings.knowledge_content_fusion_depth,
                **kw,
            }
        )
        # Both documents, d1's twice: a document scores once, and a query's own id never.
        found = ["ladder://doc/1", "ladder://doc/1", "ladder://doc/0"]
        hits = [SimpleNamespace(source_uri=u) for u in found]
        # A page short loses no part; the first query's deadline cut does.
        coverage = [SimpleNamespace(state="partial", reason=content_search.PAGE_SHORT)]
        if len(asked) == 1:
            coverage.append(SimpleNamespace(state="partial", reason="deadline"))
        return SimpleNamespace(hits=hits, coverage=coverage, shards=2, answered=1)

    monkeypatch.setattr(content_search, "search", search)
    depth = settings.knowledge_content_fusion_depth

    found = await answers.searched(_set(), _placed(), ["toy-x"])

    assert [a["limit"] for a in asked] == [beir.DEPTH, beir.DEPTH]
    want_weight = KnowledgeSearchInput.model_fields["lexical_weight"].default
    assert [a["lexical_weight"] for a in asked] == [want_weight, want_weight]
    assert [a["depth"] for a in asked] == [300, 300]  # three times the page, as main fuses
    assert [a["vector"] for a in asked] == [[1.0, 0.0], [0.0, 1.0]]
    assert {a["org"] for a in asked} == {load.ANSWERS_ORG}
    assert asked[0]["principals"] == load.reader([])
    assert settings.knowledge_content_fusion_depth == depth
    assert found["ndcg"]["q1"] == pytest.approx(
        beir.score(["d1", "d0"], {"d1": 2, "d0": 0})["ndcg@10"]
    )
    assert found["ndcg"]["d1"] == 1.0  # d1's own passage dropped: d0 first
    assert (found["partial"], found["shards_short"]) == ({"deadline": 1}, 2)


async def test_each_way_runs_only_when_its_namespaces_are_read_as_it_names(
    monkeypatch,
) -> None:
    ran: list[tuple[list[str], int]] = []
    read = {"exhaustive": {"exhaustive"}, "lists": {"lists"}}

    async def paths(entries, wait_s) -> set[str]:
        return read["lists" if settings.content_exhaustive_rows == 0 else "exhaustive"]

    async def searched(s, p, namespaces) -> dict[str, Any]:
        ran.append((list(namespaces), settings.content_exhaustive_rows))
        return {"ndcg": dict(s.today), "partial": {}, "shards_short": 0}

    monkeypatch.setattr(answers, "paths", paths)
    monkeypatch.setattr(answers, "searched", searched)
    catalog = settings.content_exhaustive_rows

    rows = await answers.answered(_set(), _placed(), 60.0)

    assert ran == [
        (["toy-x"], catalog),
        ([f"toy-l{i:02d}" for i in range(answers.SLICES)], 0),
    ]
    assert list(rows) == list(gates.ANSWER_WAYS)
    assert rows[answers.LISTS]["per_query"] == {"q1": 0.0, "d1": 1.0}
    assert rows[answers.LISTS]["lower"] == 0.0
    read["lists"] = {"lists", "exhaustive"}  # a slice too small for lists
    with pytest.raises(SystemExit, match="not lists"):
        await answers.answered(_set(), _placed(), 60.0)
    assert settings.content_exhaustive_rows == catalog


def _dataset(root: Path) -> Path:
    data = root / "toy"
    (data / "qrels").mkdir(parents=True)
    rows = [{"_id": "d0", "title": "A", "text": "one"}, {"_id": "d1", "title": "", "text": "two"}]
    (data / "corpus.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    query = {"_id": "q1", "text": "what  is\n two"}
    (data / "queries.jsonl").write_text(json.dumps(query) + "\n")
    (data / "qrels" / "test.tsv").write_text("query-id\tcorpus-id\tscore\nq1\td1\t1\n")
    return data


def _report(
    root: Path, data: Path, params: dict[str, Any] | None = None, **instrument: Any
) -> Path:
    """Today's report of the set in `data`, with `params` and the `instrument` fields given
    in place of its own."""
    docs, queries, qrels = beir.load(data)
    report = {
        "instrument": {
            "op": "knowledge.search",
            "embedding_model": "m",
            "corpus": beir.corpus_tag(docs, "m"),
            "queries": digest(queries),
            "qrels": digest(qrels),
            **instrument,
        },
        "params": {"rerank": "none"} if params is None else params,
        "queries": [{"id": "q1", "cluster": "q1", "metrics": {"ndcg@10": 0.25}}],
    }
    path = root / "report.json"
    path.write_text(json.dumps(report))
    return path


def test_todays_report_must_have_searched_the_same_set_at_the_ops_defaults(tmp_path) -> None:
    data = _dataset(tmp_path)

    s = answers.read_set("toy", _report(tmp_path, data), tmp_path)

    assert s.namespace == "beir-toy"
    assert s.documents == {"beir:d0", "beir:d1"}
    assert s.titles == {"beir:d0": "A", "beir:d1": ""}  # as today's search serves them
    assert s.queries == {"q1": "what is two"}  # as a search embeds it
    assert s.today == {"q1": 0.25}
    for arm in ({"rerank": "cohere"}, {"rerank": "none", "lexical_weight": 1.0}):
        with pytest.raises(SystemExit, match="op's defaults"):
            answers.read_set("toy", _report(tmp_path, data, params=arm), tmp_path)
    with pytest.raises(SystemExit, match="op's defaults"):
        answers.read_set("toy", _report(tmp_path, data, op="search.query"), tmp_path)
    for field in ("corpus", "queries", "qrels"):
        with pytest.raises(SystemExit, match="another corpus"):
            answers.read_set("toy", _report(tmp_path, data, **{field: "other"}), tmp_path)


def test_todays_windows_keep_their_texts_contexts_and_vectors() -> None:
    windows = [
        {"source_uri": "beir:a", "chunk_idx": 0, "content": "a0", "context": "Title A"},
        {"source_uri": "beir:a", "chunk_idx": 1, "content": "a1", "context": "Title A"},
        {"source_uri": "beir:b", "chunk_idx": 0, "content": "b0", "context": ""},
    ]
    vectors = np.eye(3, dtype=np.float32)

    uris, docs = answers.documents(windows, vectors)

    assert uris == ["beir:a", "beir:b"]
    assert [d.index for d in docs] == [0, 1]
    assert [d.texts for d in docs] == [("a0", "a1"), ("b0",)]
    assert [d.contexts for d in docs] == [("Title A", "Title A"), ("",)]
    assert np.array_equal(docs[0].vectors, vectors[:2])
    assert np.array_equal(docs[1].vectors, vectors[2:])
    group = load.access_group(_entry(), None)
    assert load.entry_of(docs[0], group).contexts == ("Title A", "Title A")
    assert load.document_of(docs[1].uri) == 1


def _entry() -> Any:
    return content_directory.Entry(
        org=load.ANSWERS_ORG,
        namespace="toy-x",
        org_id=7,
        ns_id=11,
        shards=(content_directory.ShardRange(0, 0, 3),),
        state="live",
        generation=1,
        writer_buckets=1,
        models=("prefix:2:m",),
    )


class Embedder:
    """Vectors of a text's length, a query's apart from a document's."""

    model_name = "m"
    dim = 3

    def __init__(self) -> None:
        self.documents: list[list[str]] = []
        self.queries: list[str] = []

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.documents.append(list(texts))
        return [[float(len(t)), 1.0, 9.0] for t in texts]

    async def embed(self, text: str) -> list[float]:
        self.queries.append(text)
        return [1.0, float(len(text)), 9.0]


async def test_a_vector_is_embedded_once_by_kind_model_and_text(tmp_path) -> None:
    embedder = Embedder()
    store = answers.Vectors(tmp_path / "vectors.sqlite")
    try:
        got = await store.prefix(embedder, "document", ["ab", "abcd", "ab"], 2)
        again = await store.prefix(embedder, "document", ["abcd", "ab"], 2)
        asked = await store.prefix(embedder, "query", ["ab"], 2)
        embedder.model_name = "other"
        await store.prefix(embedder, "query", ["ab"], 2)
    finally:
        store.close()

    assert embedder.documents == [["ab", "abcd"]]  # each text once, and none on a rerun
    assert embedder.queries == ["ab", "ab"]  # another kind, then another model
    want = np.array([[2, 1], [4, 1], [2, 1]], dtype=np.float32)
    want /= np.linalg.norm(want, axis=1, keepdims=True)
    assert np.allclose(got, want)
    assert np.allclose(again, want[[1, 0]])
    assert np.allclose(asked, np.array([[1, 2]]) / np.sqrt(5))
    reopened = answers.Vectors(tmp_path / "vectors.sqlite")
    try:
        embedder.model_name = "m"
        await reopened.prefix(embedder, "document", ["ab"], 3)
    finally:
        reopened.close()
    assert embedder.documents == [["ab", "abcd"]]  # kept across processes, at any width


def _chunk(
    uri: str, idx: int, content: str, *, version: int = 1, model: str = "m", erased: str = "NULL"
) -> str:
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
        "tags, embedding_model, doc_version, doc_superseded_at) VALUES ('bench', 'beir-toy', "
        f"'{uri}', {idx}, '{content}', 'Title', ['beir:tag'], '{model}', {version}, {erased})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_windows_read_are_the_live_ones_under_the_searchs_label() -> None:
    cell = LocalCH(
        ddl("chunks"),
        ddl("chunk_supersessions"),
        # d0 replaced by a version of fewer windows: the retired one's rows stay in place.
        *(_chunk("beir:d0", i, f"old{i}") for i in range(3)),
        *(_chunk("beir:d0", i, f"new{i}", version=2) for i in range(2)),
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        "doc_version, superseded_at) VALUES ('bench', 'beir-toy', 'm', 'beir:d0', 1, now())",
        # d1 under the search's label and under another one, as after a rebuild.
        _chunk("beir:d1", 0, "d1"),
        _chunk("beir:d1", 0, "d1 of another model", model="other"),
        _chunk("beir:d1", 1, "erased", erased="now()"),
    )
    s = dataclasses.replace(_set(), instrument={"corpus": "beir:tag", "chunks": 3})

    windows = await answers.windows_of(s, cell, "bench", "m")

    assert [(w["source_uri"], w["content"]) for w in windows] == [
        ("beir:d0", "new0"),
        ("beir:d0", "new1"),
        ("beir:d1", "d1"),
    ]
    assert all(w["context"] == "Title" for w in windows)


class _Cell:
    """A cell that returns `windows` for the windows' read."""

    def __init__(self, windows: list[dict[str, Any]]) -> None:
        self.windows = windows
        self.asked: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert sql == answers._WINDOWS
        self.asked.append(params)
        return self.windows


def _windows(documents: int) -> list[dict[str, Any]]:
    """Windows of `documents` documents, one or two each, in document and chunk order."""
    return [
        {
            "source_uri": f"beir:d{d:02d}",
            "content": f"text {d}.{c}",
            "context": f"Title {d}",
            "tagged": 1,
        }
        for d in range(documents)
        for c in range(1 + d % 2)
    ]


def _toy(documents: int) -> answers.BeirSet:
    windows = _windows(documents)
    return answers.BeirSet(
        name="toy",
        namespace="beir-toy",
        queries={"q1": "first query"},
        qrels={"q1": {"d01": 1}},
        today={"q1": 0.5},
        instrument={"corpus": "beir:tag", "chunks": len(windows)},
        titles={w["source_uri"]: w["context"] for w in windows},
    )


async def test_windows_other_than_the_ones_the_report_searched_are_refused() -> None:
    s = _toy(3)
    windows = _windows(3)
    cell = _Cell(windows)

    assert await answers.windows_of(s, cell, "bench", "m") == windows
    assert cell.asked == [
        {"org": "bench", "namespace": "beir-toy", "em": "m", "corpus": "beir:tag"}
    ]
    extra = [*windows, {**windows[0], "source_uri": "beir:other"}]
    other_corpus = [*windows[:-1], {**windows[-1], "tagged": 0}]
    for found, why in (
        (windows[1:], "1 documents missing"),
        (extra, "1 extra"),
        (other_corpus, "1 windows of another corpus or model"),
        (windows[:-1], "where the report counted 4"),  # other chunk settings
    ):
        with pytest.raises(SystemExit, match=why):
            await answers.windows_of(s, _Cell(found), "bench", "m")


def _placed_entry(shard: int, namespace: str, ns_id: int) -> content_directory.Entry:
    return content_directory.Entry(
        org=load.ANSWERS_ORG,
        namespace=namespace,
        org_id=7,
        ns_id=ns_id,
        shards=(content_directory.ShardRange(0, 0, shard),),
        state="live",
        generation=1,
        writer_buckets=1,
        models=("prefix:2:m",),
    )


def _training_settings() -> tuple[Any, ...]:
    return (
        settings.content_exhaustive_rows,
        settings.content_list_rows,
        settings.content_retrain_growth,
        settings.content_writer_idle_release_seconds,
    )


async def test_each_document_is_written_once_to_each_way_the_lists_trained_first(
    monkeypatch, tmp_path
) -> None:
    inside = {"writing": False}
    placed: dict[str, content_directory.Entry] = {}
    writes: list[tuple[str, list[int], Any, tuple[Any, ...], bool]] = []
    waited: list[tuple[list[str], tuple[Any, ...], bool, int]] = []

    @contextlib.asynccontextmanager
    async def writing() -> Any:
        inside["writing"] = True
        try:
            yield
        finally:
            inside["writing"] = False

    async def place(shard, namespaces, org) -> dict[str, content_directory.Entry]:
        [ns] = namespaces
        assert org == load.ANSWERS_ORG
        placed[ns] = _placed_entry(shard, ns, len(placed) + 1)
        return {ns: placed[ns]}

    async def write_batch(entry, docs, layout) -> Any:
        at = _training_settings()
        writes.append((entry.namespace, [d.index for d in docs], layout, at, inside["writing"]))
        return SimpleNamespace(refused=0, vectors_dropped=0)

    async def paths(entries, wait_s) -> set[str]:
        names = [e.namespace for e in entries]
        waited.append((names, _training_settings(), inside["writing"], len(writes)))
        return {"lists"}

    monkeypatch.setattr(load, "writing", writing)
    monkeypatch.setattr(load, "place", place)
    monkeypatch.setattr(load, "write_batch", write_batch)
    monkeypatch.setattr(answers, "paths", paths)
    catalog = _training_settings()
    documents = 20
    embedder = Embedder()
    store = answers.Vectors(tmp_path / "vectors.sqlite")
    cell = _Cell(_windows(documents))
    args = SimpleNamespace(org="bench", run="r1", batch=3, in_flight=2, training_wait=60.0)
    try:
        found = await answers.write_sets([_toy(documents)], cell, store, embedder, range(17), args)
    finally:
        store.close()

    p = found["toy"]
    lists = [f"toy-r1-l{k:02d}" for k in range(answers.SLICES)]
    assert p.uris == sorted(_toy(documents).documents)
    assert (p.exhaustive.namespace, p.exhaustive.shard_ids()) == ("toy-r1-x", (0,))
    assert [(e.namespace, e.shard_ids()) for e in p.lists] == [
        (ns, (k + 1,)) for k, ns in enumerate(lists)
    ]
    assert list(p.vectors) == ["first query"]
    by_namespace: dict[str, list[int]] = defaultdict(list)
    for ns, indices, *_ in writes:
        by_namespace[ns] += indices
    assert sorted(by_namespace["toy-r1-x"]) == list(range(documents))
    for k, ns in enumerate(lists):
        assert by_namespace[ns] == list(range(k, documents, answers.SLICES))
    # Every slice written and trained under training(), then the exhaustive way at the
    # catalog's threshold, all inside the writer's leases.
    [(names, at, waited_inside, before)] = waited
    assert names == lists
    training = (0, answers.LIST_ROWS, hosted.AT_ITS_ROWS, hosted.HOLD_S)
    assert at == training and waited_inside
    assert {w[0] for w in writes[:before]} == set(lists)
    assert {w[0] for w in writes[before:]} == {"toy-r1-x"}
    assert {w[3] for w in writes[:before]} == {training}
    assert {w[3] for w in writes[before:]} == {catalog}
    assert all(w[2] is answers.NAMESPACE_WIDE and w[4] for w in writes)
    assert _training_settings() == catalog
    # The windows read and embedded once, for both ways.
    assert (len(cell.asked), len(embedder.documents)) == (1, 1)
    assert embedder.queries == ["first query"]


async def test_a_stack_is_registered_once_per_database_and_refused_under_other_services(
    monkeypatch,
) -> None:
    warehouses: dict[str, content_directory.Warehouse] = {}
    shards: dict[int, content_directory.Shard] = {}
    migrated: list[int] = []

    async def registry() -> Any:
        return SimpleNamespace(shards=dict(shards), warehouses=dict(warehouses))

    @contextlib.asynccontextmanager
    async def writing() -> Any:
        yield "w"

    async def register_warehouse(w, name, writer, search) -> None:
        warehouses[name] = content_directory.Warehouse(name, writer, search)

    async def register_shard(w, kind, org, warehouse, database, target_bytes) -> int:
        shard = 100 + len(shards)
        row = content_directory.Shard(shard, kind, org, warehouse, database, "live", target_bytes)
        shards[shard] = row
        return shard

    async def apply_shard(shard) -> None:
        migrated.append(shard)

    async def refuse_shared() -> None:
        pass

    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "register_warehouse", register_warehouse)
    monkeypatch.setattr(content_directory, "register_shard", register_shard)
    monkeypatch.setattr(content_migrate, "apply_shard", apply_shard)
    monkeypatch.setattr(load, "refuse_shared", refuse_shared)
    stack = load.Stack("w:1", "s:1", "db", 1 << 40)

    first = await answers.stack(stack)
    again = await answers.stack(stack)

    assert first == again == list(range(100, 117))
    assert [shards[s].database for s in first] == [f"db_{i}" for i in range(17)]
    assert list(warehouses) == [answers.WAREHOUSE] and len(shards) == 17
    assert migrated == first + first
    for other, why in (
        (load.Stack("w:2", "s:1", "db", 1 << 40), "not w:2 and s:1"),
        (load.Stack("w:1", "s:2", "db", 1 << 40), "not w:1 and s:2"),
        (load.Stack("w:1", "s:1", "db", 1 << 30), f"not {1 << 30}"),
    ):
        with pytest.raises(SystemExit, match=why):
            await answers.stack(other)
    assert len(shards) == 17
    # Another database is a stack of its own on the same services, at its own target size.
    beside = await answers.stack(load.Stack("w:1", "s:1", "db2", 1 << 30))
    assert beside == list(range(117, 134))
    assert [(shards[s].database, shards[s].target_bytes) for s in beside] == [
        (f"db2_{i}", 1 << 30) for i in range(17)
    ]
    assert await answers.stack(stack) == first
    with pytest.raises(SystemExit, match=f"not {1 << 30}"):
        await answers.stack(load.Stack("w:1", "s:1", "db", 1 << 30))
    with pytest.raises(SystemExit, match=f"not {1 << 40}"):
        await answers.stack(load.Stack("w:1", "s:1", "db2", 1 << 40))
    with pytest.raises(SystemExit, match="not w:2 and s:1"):
        await answers.stack(load.Stack("w:2", "s:1", "db3", 1 << 40))
    assert len(shards) == 34


async def test_a_set_named_twice_is_refused_before_anything_is_read(monkeypatch, tmp_path) -> None:
    def read_set(name, report, data_dir) -> Any:
        raise AssertionError(f"{name} was read")

    monkeypatch.setattr(answers, "read_set", read_set)
    monkeypatch.setattr(answers.pg, "enabled", lambda: True)
    named = ["scifact=a.json", "nfcorpus=b.json", "scifact=c.json", "nfcorpus=d.json"]
    argv = [a for n in named for a in ("--set", n)] + ["--out", str(tmp_path / "out.json")]

    with pytest.raises(SystemExit, match="^--set names each set once: scifact, nfcorpus$"):
        await answers.run(answers.parser().parse_args(argv))


# -- rung H1 ---------------------------------------------------------------------------------


def _h1_argv(tmp_path: Path, *sets: str) -> list[str]:
    results = tmp_path / "h1.json"
    kept = {"writer": "w:9440", "search": "s:9440", "database": "ladder"}
    results.write_text(json.dumps({"rung": "H1", "kept": kept, "spend_cap": {"usd": 500.0}}))
    named = [a for name in sets for a in ("--set", f"{name}={tmp_path / name}.json")]
    return [
        *named,
        "--rung",
        "H1",
        "--results",
        str(results),
        "--agent-command",
        "agent --flag",
        "--agent-run-usd",
        "7.5",
        "--today-url",
        "http://answers.invalid",
        "--out",
        str(tmp_path / "out.json"),
    ]


async def test_an_h1_run_naming_a_set_but_arguana_or_scidocs_refuses_before_it_writes(
    monkeypatch, tmp_path
) -> None:
    def read_set(name, report, data_dir) -> Any:
        raise AssertionError(f"{name} was read")

    async def written(*args, **kw) -> Any:
        raise AssertionError("something was written")

    monkeypatch.setattr(answers, "read_set", read_set)
    monkeypatch.setattr(answers, "write_set", written)
    monkeypatch.setattr(load, "write_batch", written)
    monkeypatch.setattr(answers.pg, "enabled", lambda: True)
    monkeypatch.setenv(agents.TOKEN, "agent-token")

    for sets, why in (
        (("arguana", "scifact", "scidocs"), "alone, the sets whose licences allow this "),
        (("arguana", "nfcorpus"), "not nfcorpus$"),
        (("scidocs",), "take both arguana and scidocs"),
    ):
        args = answers.parser().parse_args(_h1_argv(tmp_path, *sets))
        with pytest.raises(SystemExit, match=why):
            await answers.run(args)
    # The two sets pass these refusals, and the run still refuses services no H1 run kept.
    argv = _h1_argv(tmp_path, "scidocs", "arguana")
    (tmp_path / "h1.json").write_text(json.dumps({"rung": "H1"}))
    with pytest.raises(SystemExit, match="names no rung H1 run whose services are still kept"):
        await answers.run(answers.parser().parse_args(argv))
    # The agents' tasks stop at the run's spend cap, so a run that recorded none is refused.
    kept = {"writer": "w:9440", "search": "s:9440", "database": "ladder"}
    (tmp_path / "h1.json").write_text(json.dumps({"rung": "H1", "kept": kept}))
    with pytest.raises(SystemExit, match="records no spend cap"):
        await answers.run(answers.parser().parse_args(argv))
    # A run with no priced usage is saved at --agent-run-usd, which has no default.
    argv = _h1_argv(tmp_path, "scidocs", "arguana")
    at = argv.index("--agent-run-usd")
    unbound = argv[:at] + argv[at + 2 :]
    bound = "^--agent-run-usd: a finite number above 0, the most one agent run's model calls cost$"
    for given in ([], *([f"--agent-run-usd={v}"] for v in ("0", "-1", "nan", "inf"))):
        with pytest.raises(SystemExit, match=bound):
            await answers.run(answers.parser().parse_args(unbound + given))
    monkeypatch.delenv(agents.TOKEN)
    argv = _h1_argv(tmp_path, "scidocs", "arguana")
    with pytest.raises(SystemExit, match=f"set {agents.TOKEN}"):
        await answers.run(answers.parser().parse_args(argv))


def _h1_set(name: str) -> answers.BeirSet:
    """Set `name` as `read_set` gives it at rung H1: its namespace, as many test queries as
    the gate asks, each judging d1 relevant, and today's report under this process's
    model."""
    queries = {f"q{i}": f"{name} query {i}" for i in range(gates.ANSWER_QUERIES)}
    return dataclasses.replace(
        _set(),
        name=name,
        namespace=f"{beir.PREFIX}{name}",
        queries=queries,
        qrels={q: {"d1": 1, "d0": 0} for q in queries},
        instrument={"embedding_model": settings.embedding_model},
    )


async def test_an_h1_run_whose_todays_search_finds_nothing_refuses_before_it_writes(
    monkeypatch, tmp_path
) -> None:
    async def opened(*args, **kw) -> Any:
        raise AssertionError("the run went on past today's probe")

    asked: list[tuple[str, str, int]] = []

    async def today(namespaces: Sequence[str], query: str, top_k: int) -> list[dict[str, Any]]:
        [namespace] = namespaces
        asked.append((namespace, query, top_k))
        return [{"source_uri": "beir:d1"}] if namespace == "beir-scidocs" else []

    monkeypatch.setattr(answers, "read_set", lambda name, report, data_dir: _h1_set(name))
    monkeypatch.setattr(answers.pg, "enabled", lambda: True)
    monkeypatch.setattr(answers.pg, "open_pool", opened)
    monkeypatch.setattr(answers, "write_set", opened)
    monkeypatch.setenv(agents.TOKEN, "agent-token")
    args = answers.parser().parse_args(_h1_argv(tmp_path, "scidocs", "arguana"))

    async with agents.serving(_today_server(today, ["beir-arguana", "beir-scidocs"])) as url:
        args.today_url = url + "/0/"
        with pytest.raises(SystemExit, match="found nothing in beir-arguana"):
            await answers.run(args)

    # Each set's namespace asked once, for its first test query, at the tool's page.
    assert asked == [
        ("beir-scidocs", "scidocs query 0", agents.PAGE),
        ("beir-arguana", "arguana query 0", agents.PAGE),
    ]


def test_a_rerun_starts_from_the_spend_an_earlier_run_saved(tmp_path) -> None:
    out = tmp_path / "h1-answers.json"
    assert answers.start_results(out) == {"answers": {}, "spend": []}
    out.write_text(json.dumps({"answers": {"agents": {}}}))
    assert answers.start_results(out) == {"answers": {}, "spend": []}
    spent = [{"what": "rung H1's answers, run r0: the agents' model calls", "dollars": 3.5}]
    out.write_text(json.dumps({"answers": {"agents": {}}, "spend": spent}))
    # The earlier run's answers are measured again; its dollars stay counted.
    assert answers.start_results(out) == {"answers": {}, "spend": spent}


def _principal(n: int) -> bytes:
    return n.to_bytes(16, "big")


def _principal_rows(rng: np.random.Generator) -> dict[bytes, int]:
    """A namespace's rows by principal: 2,000 groups, its namespace-wide rows, both sets'
    groups and the total."""
    rows = {_principal(1000 + g): int(rng.integers(1, 40)) for g in range(2000)}
    rows[PRINCIPAL_NAMESPACE] = 50
    rows[answers.set_principal("arguana")] = 9000
    rows[answers.set_principal("scidocs")] = 30000
    rows[PRINCIPAL_ALL] = sum(rows.values())
    return rows


def test_the_distractor_grant_reaches_the_share_and_holds_every_set_document() -> None:
    rng = np.random.default_rng(3)
    rows = _principal_rows(rng)
    groups = {p for p in rows if p[:12] == bytes(12) and p != PRINCIPAL_NAMESPACE}

    reader = answers.distractor_reader("arguana", rows, rng)

    assert answers.set_principal("arguana") in reader.principals
    assert answers.set_principal("scidocs") not in reader.principals
    granted = reader.principals & groups
    assert len(granted) == reader.groups > 0
    assert reader.principals - granted == load.reader([answers.SET_GROUP["arguana"]])
    others = sum(rows[p] for p in groups) + rows[PRINCIPAL_NAMESPACE]
    share = (sum(rows[p] for p in granted) + rows[PRINCIPAL_NAMESPACE]) / others
    assert share == pytest.approx(reader.share)
    assert abs(share - answers.DISTRACTOR_SHARE) <= 0.05 * answers.DISTRACTOR_SHARE
    # Another seed draws other groups to the same share.
    again = answers.distractor_reader("arguana", rows, np.random.default_rng(4))
    assert again.principals & groups != granted
    assert abs(again.share - answers.DISTRACTOR_SHARE) <= 0.05 * answers.DISTRACTOR_SHARE


async def test_each_readers_share_is_the_servers_count_of_the_other_rows(monkeypatch) -> None:
    rows = _principal_rows(np.random.default_rng(5))
    entry = dataclasses.replace(_placed_entry(3, "ns6", 60), models=("m",))

    class Client:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            assert sql == answers._PRINCIPAL_ROWS
            assert (params["org_id"], params["ns_id"]) == (entry.org_id, entry.ns_id)
            return [{"principal": p, "n": n} for p, n in rows.items()]

    async def search_client(shard) -> Any:
        assert shard == 3
        return Client()

    # Rows the server counts readable beyond the bitmaps' count.
    beyond = 0

    async def slice_stats(client, org_id, models, scope) -> Any:
        assert models == {entry.ns_id: "m"} and scope.ordinary == {entry.ns_id}
        read = rows[PRINCIPAL_NAMESPACE] + sum(rows.get(p, 0) for p in scope.principals)
        return {entry.ns_id: SimpleNamespace(rows=rows[PRINCIPAL_ALL], readable=read + beyond)}

    monkeypatch.setattr(content_directory, "search_client", search_client)
    monkeypatch.setattr(answers.vector_codes, "slice_stats", slice_stats)

    def placed(name: str, chunks: int) -> answers.H1Set:
        doc = SimpleNamespace(texts=("t",) * chunks)
        return answers.H1Set(SimpleNamespace(name=name), [doc], [], {})

    sets = {"arguana": placed("arguana", 9000), "scidocs": placed("scidocs", 30000)}

    await answers.readers_of(sets, entry, np.random.default_rng(6))

    others = rows[PRINCIPAL_ALL] - 39000
    for name, p in sets.items():
        assert p.reader is not None and p.share is not None
        assert answers.set_principal(name) in p.reader.principals
        # The server's count: the rows it reads less its set's, over the rows of no set.
        granted = (
            sum(rows.get(g, 0) for g in p.reader.principals) - rows[answers.set_principal(name)]
        )
        assert p.share == pytest.approx((rows[PRINCIPAL_NAMESPACE] + granted) / others)
        assert abs(p.share - answers.DISTRACTOR_SHARE) <= 0.015
    # A reader the server counts reading a tenth more of the others' rows is refused: the
    # same draw, as the seed is the same.
    beyond = others // 10
    counted = sets["arguana"].share + beyond / others
    with pytest.raises(SystemExit, match=f"^arguana: its reader reads {counted:.4f} of the "):
        await answers.readers_of(sets, entry, np.random.default_rng(6))
    # A set whose chunks do not all have their code row is refused before any grant.
    sets["scidocs"] = placed("scidocs", 30001)
    with pytest.raises(SystemExit, match="scidocs: 30,000 of its 30,001 chunks have a code row"):
        await answers.readers_of(sets, entry, np.random.default_rng(6))


async def test_the_distractor_rows_are_scored_query_by_query_with_corpus_hits_ranked_in(
    monkeypatch,
) -> None:
    s = dataclasses.replace(
        _set(), queries={"q1": "first query", "q2": "second query"}, today={"q1": 0.5, "q2": 1.0}
    )
    s = dataclasses.replace(s, qrels={"q1": {"d1": 1}, "q2": {"d0": 1}})
    base = answers.SET_BASE["arguana"]
    # A corpus document outranks the relevant set document for q1; q2 finds its own first.
    found = {
        "first query": [f"ladder://doc/{12345}", f"ladder://doc/{base + 1}"],
        "second query": [f"ladder://doc/{base}", f"ladder://doc/{base + 1}"],
    }
    asked: list[tuple[str, tuple[str, ...], frozenset[bytes]]] = []

    async def search(org, namespaces, query, principals, **kw) -> Any:
        asked.append((org, tuple(namespaces), principals))
        hits = [SimpleNamespace(source_uri=u) for u in found[query]]
        return SimpleNamespace(hits=hits, coverage=[], shards=1, answered=1)

    reached: list[tuple[Any, ...]] = []

    async def set_reach(*args) -> dict[str, Any]:
        reached.append(args)
        return {"means": {}}

    async def search_client(shard) -> Any:
        return "search"

    monkeypatch.setattr(content_search, "search", search)
    monkeypatch.setattr(answers.reach, "set_reach", set_reach)
    monkeypatch.setattr(content_directory, "search_client", search_client)
    entry = _placed_entry(3, "ns6", 60)
    reader = answers.Reader(frozenset({b"r" * 16}), 12, 0.3)
    docs = [SimpleNamespace(uri=f"ladder://doc/{base + i}") for i in range(2)]
    vectors = {"first query": [1.0, 0.0], "second query": [0.0, 1.0]}
    p = answers.H1Set(s, docs, ["beir:d0", "beir:d1"], vectors, reader=reader, share=0.31)

    row = await answers.distractor_row("arguana", p, entry)

    assert {a[:2] for a in asked} == {(load.ORG, ("ns6",))}
    assert {a[2] for a in asked} == {reader.principals}
    # q1's relevant document at rank 2, behind the corpus document; q2's at rank 1.
    assert row["per_query"] == pytest.approx({"q1": 1 / math.log2(3), "q2": 1.0})
    paired = answers.compared(row["per_query"], s.today)
    assert {k: row[k] for k in paired} == paired
    assert (row["groups"], row["share"], row["drawn_share"]) == (12, 0.31, 0.3)
    # The reach: the reader's scope, each query's vector and relevant documents by its id.
    assert row["reach"] == {"means": {}}
    [(client, at, scope, queries, relevant, keys)] = reached
    assert (client, at, scope.ordinary) == ("search", entry, {60})
    assert scope.principals == reader.principals
    assert queries == {"q1": [1.0, 0.0], "q2": [0.0, 1.0]}
    assert relevant == {"q1": {"d1"}, "q2": {"d0"}}
    assert keys == p.keys


def test_a_hit_is_its_sets_source_uri_only_from_the_sets_own_indexes() -> None:
    named = answers.hit_name("scidocs", ["beir:a", "beir:b"])
    base = answers.SET_BASE["scidocs"]
    assert named(f"ladder://doc/{base + 1}") == "beir:b"
    assert named(f"ladder://doc/{base + 2}") == f"ladder://doc/{base + 2}"
    assert named(f"ladder://doc/{answers.SET_BASE['arguana']}") == (
        f"ladder://doc/{answers.SET_BASE['arguana']}"
    )
    assert named("ladder://doc/7") == "ladder://doc/7"


# -- the agents' tasks -----------------------------------------------------------------------


def test_the_tasks_take_every_test_query_of_the_sets_in_turn_the_same_for_a_seed() -> None:
    a = dataclasses.replace(
        _set(),
        name="arguana",
        queries={f"a{i}": f"qa{i}" for i in range(5)},
        qrels={f"a{i}": {"d1": 1, "d0": 0} for i in range(5)},
    )
    b = dataclasses.replace(
        _set(),
        name="scidocs",
        queries={f"b{i}": f"qb{i}" for i in range(2)},
        qrels={f"b{i}": {"d0": 2} for i in range(2)},
    )

    tasks = answers.agent_tasks([a, b], seed=1)

    assert [t.set for t in tasks] == [
        "arguana",
        "scidocs",
        "arguana",
        "scidocs",
        "arguana",
        "arguana",
        "arguana",
    ]
    assert len({(t.set, t.query_id) for t in tasks}) == 7
    assert all(t.text == f"q{t.query_id}" for t in tasks)
    assert {t.relevant for t in tasks} == {frozenset({"d1"}), frozenset({"d0"})}
    assert answers.agent_tasks([a, b], seed=1) == tasks
    assert answers.agent_tasks([a, b], seed=2) != tasks


MODEL = next(iter(cost_accumulator.PRICE_PER_1K_TOKENS))
# A scripted agent of the contract: it keeps its usage file around one model call, then
# searches once through its endpoint's tool and relies on the first passage served, or on
# none when its search fails, or exits 1 after its model call for a request whose text
# asks it to.
AGENT = """
import json, os, sys, urllib.request
request = json.load(sys.stdin)
def used(calls):
    usage = {"calls": calls, "input_tokens": 1000 * calls, "output_tokens": 100 * calls}
    with open(request["usage_file"] + ".part", "w") as f:
        json.dump({"models": [MODEL], "usage": usage}, f)
    os.replace(request["usage_file"] + ".part", request["usage_file"])
used(0)
used(1)
if "crash" in request["task"]["request"]:
    sys.exit(1)
endpoint = request["endpoint"]
body = {"org": endpoint["org"], "namespace": endpoint["namespace"],
        "query": request["task"]["request"], **endpoint["fields"]["knowledge.search"]}
call = urllib.request.Request(
    os.environ["LOOM_BASE_URL"] + "/v1/knowledge.search", data=json.dumps(body).encode(),
    headers={"Authorization": "Bearer " + os.environ["LOOM_API_KEY"],
             "Content-Type": "application/json"})
try:
    hits = json.load(urllib.request.urlopen(call))["results"][:1]
except OSError:
    hits = []
print(json.dumps({
    "contract": 1,
    "answer": {"text": " ".join(h["content"] for h in hits)},
    "relied_on": [{"kind": "document", "namespace": h["namespace"], "key": h["source_uri"]}
                  for h in hits],
    "models": [MODEL],
    "usage": {"calls": 1, "input_tokens": 1000, "output_tokens": 100},
}))
"""


# The most one agent run's model calls cost (`--agent-run-usd`): no priced run reaches it.
BOUND = 7.5


def _agent_args(results: Path, **kw: Any) -> Any:
    return SimpleNamespace(
        org="bench",
        run="r1",
        agent_tasks=3,
        agent_seconds=60.0,
        agent_calls=2,
        agent_concurrency=2,
        agent_run_usd=BOUND,
        seed=0,
        results=str(results),
        **kw,
    )


KEPT_PRICES = {"svc-w": 5.0, "svc-s": 4.0}
# The set namespace the agent's token reads on today's server, which a tool stands in for.
READS = ["beir-arguana"]


def _kept_run(tmp_path: Path, spent: float = 0.0, cap: float = 1e9, at: float = 0.0) -> Path:
    """Rung H1's results, its services kept since `at` at $9 an hour, `spent` dollars
    spent and its cap."""
    path = tmp_path / "h1.json"
    kept = {"cloud_org": "o", "services": KEPT_PRICES, "at": at, "writer": "w:1", "search": "s:1"}
    spend = [{"what": "rung H1", "hours": 1.0, "dollars": spent}]
    path.write_text(
        json.dumps({"rung": "H1", "spend": spend, "kept": kept, "spend_cap": {"usd": cap}})
    )
    return path


async def test_the_agents_run_on_both_paths_and_their_dollars_join_the_spend(
    monkeypatch, tmp_path
) -> None:
    script = tmp_path / "agent.py"
    script.write_text(AGENT.replace("MODEL", repr(MODEL)))
    base = answers.SET_BASE["arguana"]
    # The shard path serves the relevant document first for "hit", a corpus document first
    # for "miss"; today's serves it first for both.
    served = {"hit": f"ladder://doc/{base + 1}", "miss": "ladder://doc/99"}
    searched: list[tuple[str, str, frozenset[bytes], int, int]] = []

    async def search(org, namespaces, query, principals, *, limit, lexical_weight) -> Any:
        depth = content_search.fusion_depth(limit)
        searched.append((org, namespaces[0], principals, limit, depth))
        hit = SimpleNamespace(source_uri=served[query], title="", text=query, score=1.0)
        return SimpleNamespace(hits=[hit])

    async def today(namespaces: Sequence[str], query: str, top_k: int) -> list[dict[str, Any]]:
        assert list(namespaces) == READS
        return [{"namespace": namespaces[0], "source_uri": "beir:d1", "content": query}]

    monkeypatch.setattr(content_search, "search", search)
    monkeypatch.setattr(agents, "BROKEN_MAX", 0.5)  # the crashing task stays within it
    s = dataclasses.replace(
        _set(),
        name="arguana",
        queries={"q1": "hit", "q2": "miss", "q3": "crash"},
        qrels={"q1": {"d1": 1}, "q2": {"d1": 1}, "q3": {"d1": 1}},
    )
    reader = answers.Reader(frozenset({b"r" * 16}), 1, 0.3)
    placed = {"arguana": answers.H1Set(s, [], ["beir:d0", "beir:d1"], {}, reader=reader)}
    entry = _placed_entry(3, "ns6", 60)
    saved: list[dict[str, Any]] = []
    args = _agent_args(
        _kept_run(tmp_path, at=time.time()), agent_command=shlex.join([sys.executable, str(script)])
    )
    earlier = {"what": "rung H1's answers, run r0: the agents' model calls", "hours": 0.0}
    earlier["dollars"] = 2.0
    results: dict[str, Any] = {"answers": {}, "spend": [earlier]}

    # A tool stands in for today's server, reached under run 0's prefix.
    async with agents.serving(agents.tool_app(today, "today-token", "bench", READS)) as today_url:
        await answers.h1_agents(
            args,
            entry,
            placed,
            agents.Served(f"{today_url}/0", "today-token"),
            results,
            lambda r: saved.append(json.loads(json.dumps(r))),
        )

    row = results["answers"][gates.ANSWER_AGENTS]
    by_query = {t["query"]: t for t in row["per_task"]}
    assert by_query["q1"] == {"set": "arguana", "query": "q1", "shard": True, "today": True}
    assert by_query["q2"] == {"set": "arguana", "query": "q2", "shard": False, "today": True}
    assert by_query["q3"] == {"set": "arguana", "query": "q3", "shard": None, "today": None}
    counts = [row[k] for k in ("tasks", "broken", "unreplied_runs", "unanswered_runs")]
    assert counts == [2, 1, 2, 0]
    assert row["verdict"] == "unresolved"
    # Each search at the page the agent sent, fusing what knowledge.search fuses for it.
    assert {(o, ns, lim, d) for o, ns, _, lim, d in searched} == {
        (load.ORG, "ns6", agents.PAGE, fused_rows(agents.PAGE))
    }
    assert {p for _, _, p, _, _ in searched} == {reader.principals}
    # Four replies and two crashed runs, each one model call of 1,000 tokens in and 100 out,
    # the crashed ones read from their usage files, priced at the table's rates, beside the
    # spend an earlier run saved.
    one = cost_accumulator.turn_cost_usd(MODEL, input_tokens=1000, output_tokens=100)
    earlier_entry, spend = results["spend"]
    assert earlier_entry == earlier
    assert spend["what"] == "rung H1's answers, run r1: the agents' model calls"
    assert spend["dollars"] == pytest.approx(6 * one) and spend["hours"] == 0.0
    # Saved as each run ends, before the row is written.
    arrived = [r["spend"][1]["dollars"] for r in saved[:6]]
    assert arrived == pytest.approx([n * one for n in range(1, 7)])
    assert all(gates.ANSWER_AGENTS not in r["answers"] for r in saved[:6])
    assert saved[-1] == results
    found = gates.spend("H1", {"spend": saved[-1]["spend"]}, gates.Model())
    assert f"run r1: the agents' model calls: ${6 * one:,.0f}" in found.checks[0].detail
    assert "run r0: the agents' model calls: $2" in found.checks[0].detail


async def test_an_agent_call_that_leaves_the_scope_to_the_op_reads_both_sets_on_each_path(
    monkeypatch, tmp_path
) -> None:
    agent = AGENT.replace("MODEL", repr(MODEL))
    fields = 'endpoint["fields"]["knowledge.search"]'
    assert f"**{fields}}}" in agent
    # The agent sends the page alone, so the op searches all_mine, its default.
    script = tmp_path / "agent.py"
    script.write_text(agent.replace(f"**{fields}}}", f'"top_k": {fields}["top_k"]}}'))
    both = ["beir-arguana", "beir-scidocs"]
    shard: list[frozenset[bytes]] = []
    today_asked: list[list[str]] = []

    async def search(org, namespaces, query, principals, *, limit, lexical_weight) -> Any:
        shard.append(principals)
        return SimpleNamespace(hits=[])

    async def today(namespaces: Sequence[str], query: str, top_k: int) -> list[dict[str, Any]]:
        today_asked.append(list(namespaces))
        return []

    monkeypatch.setattr(content_search, "search", search)
    readers = {
        name: answers.Reader(frozenset({f"{name} draw".encode()}), 1, 0.3)
        for name in ("arguana", "scidocs")
    }
    placed = {
        name: answers.H1Set(
            dataclasses.replace(_set(), name=name, queries={"q1": f"{name} query"}),
            [],
            [],
            {},
            reader=reader,
        )
        for name, reader in readers.items()
    }
    args = _agent_args(
        _kept_run(tmp_path, at=time.time()), agent_command=shlex.join([sys.executable, str(script)])
    )
    args.agent_tasks = 2
    results: dict[str, Any] = {"answers": {}, "spend": []}

    async with agents.serving(agents.tool_app(today, "today-token", "bench", both)) as today_url:
        await answers.h1_agents(
            args,
            _placed_entry(3, "ns6", 60),
            placed,
            agents.Served(f"{today_url}/0", "today-token"),
            results,
            lambda r: None,
        )

    # Each call reached both sets on either path, the addressed one first, and on the shard
    # path as its set's reader with the other set's documents.
    assert sorted(today_asked) == [both, both[::-1]]
    assert len(shard) == 2
    assert set(shard) == {
        readers["arguana"].principals | {answers.set_principal("scidocs")},
        readers["scidocs"].principals | {answers.set_principal("arguana")},
    }


async def test_no_agents_row_is_written_when_no_agent_searched_the_shard_paths_tool(
    monkeypatch, tmp_path
) -> None:
    async def ran(tasks, want, served, args, spent, record, estimated) -> dict[str, Any]:
        spent(0.25)
        return {"verdict": "pass", "detail": "no task searched"}

    monkeypatch.setattr(agents, "paired_runs", ran)
    reader = answers.Reader(frozenset({b"r" * 16}), 1, 0.3)
    placed = {"arguana": answers.H1Set(_set(), [], [], {}, reader=reader)}
    results: dict[str, Any] = {"answers": {}, "spend": []}
    saved: list[dict[str, Any]] = []
    today = agents.Served("http://answers.invalid", "today-token")

    with pytest.raises(SystemExit, match="^no agent searched the shard path's tool"):
        await answers.h1_agents(
            _agent_args(_kept_run(tmp_path, at=time.time())),
            _placed_entry(3, "ns6", 60),
            placed,
            today,
            results,
            saved.append,
        )

    assert gates.ANSWER_AGENTS not in results["answers"]
    assert [s["dollars"] for s in saved[-1]["spend"]] == [0.25]


def _one_reader_set(s: answers.BeirSet | None = None) -> dict[str, answers.H1Set]:
    reader = answers.Reader(frozenset({b"r" * 16}), 1, 0.3)
    return {"arguana": answers.H1Set(s or _set(), [], ["beir:d0", "beir:d1"], {}, reader=reader)}


async def test_the_agents_stop_with_no_row_once_the_runs_spend_with_theirs_reaches_its_cap(
    monkeypatch, tmp_path
) -> None:
    replies: list[float] = []

    async def ran(tasks, want, served, args, spent, record, estimated) -> dict[str, Any]:
        for _ in range(10):
            replies.append(0.25)
            spent(0.25)
        return {"verdict": "pass", "detail": "every task"}

    monkeypatch.setattr(agents, "paired_runs", ran)
    monkeypatch.setattr(answers, "time", SimpleNamespace(time=lambda: 7200.0))
    # The run's $80 and its services' two hours at $9, with an earlier answers run's $1.
    earlier = {"what": "rung H1's answers, run r0: the agents' model calls", "hours": 0.0}
    results: dict[str, Any] = {"answers": {}, "spend": [{**earlier, "dollars": 1.0}]}
    saved: list[dict[str, Any]] = []
    args = _agent_args(_kept_run(tmp_path, spent=80.0, cap=100.0))
    today = agents.Served("http://answers.invalid", "today-token")

    reached = r"stopped at the spend cap: its spend, \$100\.00, reached --spend-cap-usd 100\.00$"
    with pytest.raises(SystemExit, match=f"^the agents' tasks wrote no row: {reached}"):
        await answers.h1_agents(
            args,
            _placed_entry(3, "ns6", 60),
            _one_reader_set(),
            today,
            results,
            saved.append,
        )

    # The fourth reply's dollars reach the cap: no other is taken and no row is written, and
    # the dollars are saved.
    assert len(replies) == 4
    assert gates.ANSWER_AGENTS not in results["answers"]
    assert [e["dollars"] for e in saved[-1]["spend"]] == [1.0, 1.0]


def test_the_agents_stop_at_the_cap_the_guard_recorded_whatever_their_own_meter_reads(
    tmp_path,
) -> None:
    run = _kept_run(tmp_path, spent=80.0, cap=100.0, at=time.time())
    answers.held(str(run), KEPT_PRICES, {"spend": []})  # $80 of the $100 on their meter
    # The guard reached the cap with a spend file the answers do not read, and saved it
    # before its drop, whose waits leave the services kept meanwhile.
    found = json.loads(run.read_text())
    found["spend_cap"]["reached"] = 104.0
    run.write_text(json.dumps(found))

    reached = r"its spend, \$104\.00, reached --spend-cap-usd 100\.00"
    with pytest.raises(answers.Stopped, match=f"^stopped at the spend cap: {reached}$"):
        answers.held(str(run), KEPT_PRICES, {"spend": []})


ONE_CALL = {"calls": 1, "input_tokens": 1000, "output_tokens": 100}


async def _stopped(
    monkeypatch, tmp_path: Path, cancelled: str, replied: bool = True, bound: float = BOUND
) -> tuple[list[dict[str, Any]], str]:
    """The spend h1_agents saved last, and why it stopped, when the first task's shard run
    ends while the second task's is in flight, which the stop cancels with `cancelled` in
    its usage file. The first run replies with one call, whose dollars reach the cap, or
    stop the tasks when they pass `bound` (OverBound); not `replied`, it ends with no reply
    and no usage file, which stops the tasks (Unread)."""
    one = cost_accumulator.turn_cost_usd(MODEL, input_tokens=1000, output_tokens=100)
    second_in_flight = asyncio.Event()

    def leave(usage_file: str) -> None:
        Path(usage_file).write_text(cancelled)

    async def agent_run(task, served, held, args, usage_file) -> agent_command.CommandResult:
        if served.base_url.endswith("/1"):
            leave(usage_file)
            second_in_flight.set()
            await asyncio.sleep(600)
        await second_in_flight.wait()
        if not replied:
            return agent_command.CommandResult("agent_error", "agent", 0.1, detail="crashed")
        reply = {"relied_on": [], "models": [MODEL], "usage": ONE_CALL}
        return agent_command.CommandResult("reply", "agent", 0.1, reply=reply)

    monkeypatch.setattr(agents, "agent_run", agent_run)
    monkeypatch.setattr(answers, "time", SimpleNamespace(time=lambda: 0.0))
    # The run's $80 and no hour kept: the first reply's dollars reach the cap.
    args = _agent_args(_kept_run(tmp_path, spent=80.0, cap=80.0 + one / 2))
    args.agent_run_usd = bound
    results: dict[str, Any] = {"answers": {}, "spend": []}
    saved: list[dict[str, Any]] = []
    today = agents.Served("http://answers.invalid", "today-token")

    with pytest.raises(SystemExit) as stop:
        await answers.h1_agents(
            args,
            _placed_entry(3, "ns6", 60),
            _one_reader_set(),
            today,
            results,
            saved.append,
        )
    return saved[-1]["spend"], str(stop.value)


STOPPED = "the agents' tasks wrote no row: stopped at the spend cap: "


async def test_the_runs_a_stop_at_the_cap_cancels_leave_their_dollars_in_the_saved_spend(
    monkeypatch, tmp_path
) -> None:
    one = cost_accumulator.turn_cost_usd(MODEL, input_tokens=1000, output_tokens=100)

    usage = json.dumps({"models": [MODEL], "usage": ONE_CALL})
    spend, why = await _stopped(monkeypatch, tmp_path, usage)

    # The reply that reached the cap, and the call the cancelled run's usage file holds.
    assert why.startswith(STOPPED)
    assert [e["dollars"] for e in spend] == pytest.approx([2 * one])


ESTIMATED = (
    "agent runs with no priced usage, each at --agent-run-usd 7.5 or the most a run cost, if more"
)


async def test_a_cancelled_run_whose_usage_file_prices_nothing_is_saved_at_the_bound(
    monkeypatch, tmp_path
) -> None:
    one = cost_accumulator.turn_cost_usd(MODEL, input_tokens=1000, output_tokens=100)

    spend, why = await _stopped(monkeypatch, tmp_path, "{")

    # The reply that reached the cap is measured; the cancelled run is saved at the bound in
    # an entry of its own, marked estimated.
    assert why.startswith(STOPPED)
    measured, estimate = spend
    assert measured["what"] == "rung H1's answers, run r1: the agents' model calls"
    assert measured["dollars"] == pytest.approx(one)
    assert estimate == {
        "what": f"rung H1's answers, run r1: {ESTIMATED}",
        "hours": 0.0,
        "dollars": BOUND,
        "estimated": True,
        "runs": 1,
    }
    # Every meter counts it, and the judged spend names it.
    assert hosted.metered({}, [{"spend": spend}], 0.0) == pytest.approx(one + BOUND)
    found = gates.spend("H1", {"spend": spend}, gates.Model())
    assert f"{ESTIMATED}: $8" in found.checks[0].detail


async def test_each_run_with_no_priced_usage_is_counted_in_the_one_estimated_entry(
    monkeypatch, tmp_path, capsys
) -> None:
    spend, why = await _stopped(monkeypatch, tmp_path, "{", replied=False)

    # The run that stops the tasks and the run the stop cancels, both at the bound.
    unread = "'s run on the shard path ended with no reply and no usage file: its spend cannot"
    assert why.endswith(f"{unread} be counted")
    measured, estimate = spend
    assert measured["dollars"] == 0.0
    assert (estimate["estimated"], estimate["runs"], estimate["dollars"]) == (True, 2, 2 * BOUND)
    assert hosted.metered({}, [{"spend": spend}], 0.0) == 2 * BOUND
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 2
    assert all(line.startswith("model dollars estimated: ") for line in lines)


async def test_a_run_that_cost_more_than_the_bound_stops_the_agents_and_sets_the_estimates(
    monkeypatch, tmp_path
) -> None:
    one = cost_accumulator.turn_cost_usd(MODEL, input_tokens=1000, output_tokens=100)

    spend, why = await _stopped(monkeypatch, tmp_path, "{", bound=one / 2)

    # The reply is measured and stops the agents; the run its stop cancels is estimated at
    # what the reply cost, as the bound is shown too small.
    over = f"cost ${one}, more than --agent-run-usd {one / 2}: the spend cap's margin is too small"
    assert why.endswith(f"'s run on the shard path {over}")
    measured, estimate = spend
    assert measured["dollars"] == pytest.approx(one)
    assert (estimate["runs"], estimate["dollars"]) == (1, pytest.approx(one))


async def test_the_agents_stop_with_no_row_once_a_drop_took_a_service_they_run_on(
    monkeypatch, tmp_path
) -> None:
    script = tmp_path / "agent.py"
    script.write_text(AGENT.replace("MODEL", repr(MODEL)))
    run = _kept_run(tmp_path, at=time.time())
    searched: list[str] = []

    async def search(org, namespaces, query, principals, *, limit, lexical_weight) -> Any:
        # `drop --service svc-s` while the first task's shard run searches.
        searched.append(query)
        found = json.loads(run.read_text())
        found["kept"]["services"] = {"svc-w": 5.0}
        run.write_text(json.dumps(found))
        return SimpleNamespace(hits=[])

    async def today(namespaces: Sequence[str], query: str, top_k: int) -> list[dict[str, Any]]:
        searched.append(f"today: {query}")
        return []

    monkeypatch.setattr(content_search, "search", search)
    s = dataclasses.replace(
        _set(),
        name="arguana",
        queries={"q1": "a", "q2": "b"},
        qrels={"q1": {"d1": 1}, "q2": {"d1": 1}},
    )
    results: dict[str, Any] = {"answers": {}, "spend": []}
    saved: list[dict[str, Any]] = []
    args = _agent_args(run, agent_command=shlex.join([sys.executable, str(script)]))
    args.agent_concurrency = 1

    async with agents.serving(agents.tool_app(today, "today-token", "bench", READS)) as today_url:
        served = agents.Served(f"{today_url}/0", "today-token")
        with pytest.raises(SystemExit, match="^the agents' tasks wrote no row: a drop took a "):
            await answers.h1_agents(
                args,
                _placed_entry(3, "ns6", 60),
                _one_reader_set(s),
                served,
                results,
                saved.append,
            )

    # The shard run's reply read the drop: its dollars are saved and nothing else ran.
    assert searched == ["a"]
    assert gates.ANSWER_AGENTS not in results["answers"]
    one = cost_accumulator.turn_cost_usd(MODEL, input_tokens=1000, output_tokens=100)
    assert saved[-1]["spend"][0]["dollars"] == pytest.approx(one)


@pytest.mark.parametrize("when", ["before", "after-the-last-run"])
async def test_the_agents_read_a_drop_before_they_start_and_once_they_end(
    when, monkeypatch, tmp_path
) -> None:
    run = _kept_run(tmp_path, at=time.time())
    started: list[str] = []

    def drop_all() -> None:
        found = json.loads(run.read_text())
        del found["kept"]
        run.write_text(json.dumps(found))

    async def ran(tasks, want, served, args, spent, record, estimated) -> dict[str, Any]:
        # A drop after its last run's `spent` read the meter.
        started.append("tasks")
        drop_all()
        return {"verdict": "fail", "detail": "every shard run failed"}

    monkeypatch.setattr(agents, "paired_runs", ran)
    if when == "before":
        drop_all()
    results: dict[str, Any] = {"answers": {}, "spend": []}
    today = agents.Served("http://answers.invalid", "today-token")

    with pytest.raises(SystemExit, match="^the agents' tasks wrote no row: a drop took a "):
        await answers.h1_agents(
            _agent_args(run),
            _placed_entry(3, "ns6", 60),
            _one_reader_set(),
            today,
            results,
            lambda r: None,
        )

    assert started == ([] if when == "before" else ["tasks"])
    assert gates.ANSWER_AGENTS not in results["answers"]


async def test_a_run_todays_server_left_unanswered_is_broken_and_stops_the_tasks(
    monkeypatch, tmp_path
) -> None:
    script = tmp_path / "agent.py"
    script.write_text(AGENT.replace("MODEL", repr(MODEL)))

    async def search(org, namespaces, query, principals, *, limit, lexical_weight) -> Any:
        return SimpleNamespace(hits=[])

    monkeypatch.setattr(content_search, "search", search)
    s = dataclasses.replace(
        _set(),
        name="arguana",
        queries={"q1": "a", "q2": "b", "q3": "c"},
        qrels={"q1": {"d1": 1}, "q2": {"d1": 1}, "q3": {"d1": 1}},
    )
    reader = answers.Reader(frozenset({b"r" * 16}), 1, 0.3)
    placed = {"arguana": answers.H1Set(s, [], ["beir:d0", "beir:d1"], {}, reader=reader)}
    results: dict[str, Any] = {"answers": {}, "spend": []}
    args = _agent_args(
        _kept_run(tmp_path, at=time.time()), agent_command=shlex.join([sys.executable, str(script)])
    )
    with socket.create_server(("127.0.0.1", 0)) as gone:
        today = agents.Served(f"http://127.0.0.1:{gone.getsockname()[1]}", "today-token")

    await answers.h1_agents(
        args, _placed_entry(3, "ns6", 60), placed, today, results, lambda r: None
    )

    # Today's server is down: each run it left unanswered is broken though its agent
    # replied, and once the broken tasks pass a tenth of the three asked no other starts.
    row = results["answers"][gates.ANSWER_AGENTS]
    assert [t["today"] for t in row["per_task"]] == [None, None]
    counts = [row[k] for k in ("tasks", "broken", "unreplied_runs", "unanswered_runs")]
    assert counts == [0, 2, 0, 2]
    assert row["verdict"] == "unresolved"


async def test_the_shard_tool_serves_a_set_hit_with_its_title_at_the_page_asked(
    monkeypatch,
) -> None:
    base = answers.SET_BASE["arguana"]
    asked: list[tuple[Any, ...]] = []

    async def search(org, namespaces, query, principals, *, limit, lexical_weight) -> Any:
        asked.append((org, tuple(namespaces), principals, limit, lexical_weight))
        hits = [
            SimpleNamespace(
                source_uri=f"ladder://doc/{base + 1}", title="", text="set passage", score=2.0
            ),
            SimpleNamespace(
                source_uri="ladder://doc/99", title="A page", text="corpus passage", score=1.0
            ),
        ]
        return SimpleNamespace(hits=hits)

    monkeypatch.setattr(content_search, "search", search)
    s = dataclasses.replace(_set(), name="arguana", titles={"beir:d0": "", "beir:d1": "A paper"})
    reader = answers.Reader(frozenset({b"r" * 16}), 1, 0.3)
    placed = {"arguana": answers.H1Set(s, [], ["beir:d0", "beir:d1"], {}, reader=reader)}
    tool = answers.shard_tool(_placed_entry(3, "ns6", 60), placed)

    found = await tool(["beir-arguana"], "a query", 7)

    assert found == [
        {
            "namespace": "beir-arguana",
            "source_uri": "beir:d1",
            "title": "A paper",
            "content": "set passage",
            "score": 2.0,
        },
        {
            "namespace": "beir-arguana",
            "source_uri": "ladder://doc/99",
            "title": "A page",
            "content": "corpus passage",
            "score": 1.0,
        },
    ]
    assert asked == [(load.ORG, ("ns6",), reader.principals, 7, answers.rig.LEXICAL_WEIGHT)]
    with pytest.raises(KeyError):
        await tool(["beir-scidocs"], "a query", 7)
    with pytest.raises(KeyError):
        await tool(["beir-arguana", "beir-scidocs"], "a query", 7)


async def test_the_shard_tool_reads_the_sets_a_call_reaches_at_one_readers_distractor_share(
    monkeypatch,
) -> None:
    asked: list[frozenset[bytes]] = []
    arguana, scidocs = answers.SET_BASE["arguana"], answers.SET_BASE["scidocs"]

    async def search(org, namespaces, query, principals, *, limit, lexical_weight) -> Any:
        asked.append(principals)
        hits = [
            SimpleNamespace(source_uri=uri, title=f"t{i}", text="passage", score=1.0 / (i + 1))
            for i, uri in enumerate(
                (f"ladder://doc/{scidocs}", "ladder://doc/99", f"ladder://doc/{arguana + 1}")
            )
        ]
        return SimpleNamespace(hits=hits)

    monkeypatch.setattr(content_search, "search", search)
    # Each reader's own draw of distractor groups beside its set's group.
    readers = {
        name: answers.Reader(frozenset({name.encode(), f"{name} draw".encode()}), 1, 0.3)
        for name in ("arguana", "scidocs")
    }
    placed = {
        name: answers.H1Set(
            dataclasses.replace(_set(), name=name, titles={f"{name}:d1": f"A {name} paper"}),
            [],
            [f"{name}:d0", f"{name}:d1"],
            {},
            reader=reader,
        )
        for name, reader in readers.items()
    }
    tool = answers.shard_tool(_placed_entry(3, "ns6", 60), placed)

    found = await tool(["beir-arguana", "beir-scidocs"], "a query", 3)
    again = await tool(["beir-scidocs", "beir-arguana"], "a query", 3)

    # One search as the addressed set's reader with the other set's documents, so the call
    # reads that one reader's share of the distractors, not the union of both draws.
    assert asked == [
        readers["arguana"].principals | {answers.set_principal("scidocs")},
        readers["scidocs"].principals | {answers.set_principal("arguana")},
    ]
    # Each set's hit named by its set, a corpus hit by the namespace the call addressed.
    assert [(h["namespace"], h["source_uri"], h["title"]) for h in found] == [
        ("beir-scidocs", "scidocs:d0", "t0"),
        ("beir-arguana", "ladder://doc/99", "t1"),
        ("beir-arguana", "arguana:d1", "A arguana paper"),
    ]
    assert [h["namespace"] for h in again] == ["beir-scidocs", "beir-scidocs", "beir-arguana"]


# -- the H1 run ------------------------------------------------------------------------------


def _doc(index: int, chunks: int) -> corpus.Document:
    vectors = np.tile(np.asarray([0.6, 0.8], np.float32), (chunks, 1))
    return corpus.Document(index, -1, vectors, ("text",) * chunks, ("",) * chunks)


async def test_a_set_written_before_sends_only_the_vectors_that_did_not_land(
    monkeypatch,
) -> None:
    base = answers.SET_BASE["arguana"]
    docs = [_doc(base, 1), _doc(base + 1, 2), _doc(base + 2, 1)]
    entry = _placed_entry(3, "ns6", 60)
    writes: list[tuple[Any, ...]] = []

    async def written_before(at, indices) -> dict[int, tuple[int, set[int]]]:
        assert at is entry and indices == [d.index for d in docs]
        return {base + 1: (5, {0})}  # its version 5 is live, chunk 0's vector landed

    async def write_batch(at, part, layout, group_index, *, again) -> load.Loaded:
        writes.append((at, [d.index for d in part], layout, group_index, again))
        return load.Loaded()

    monkeypatch.setattr(load, "written_before", written_before)
    monkeypatch.setattr(load, "write_batch", write_batch)
    args = SimpleNamespace(batch=50, in_flight=1)

    await answers.write_set(entry, docs, answers.SET_GROUP["arguana"], args)

    [(at, indices, layout, group, again)] = writes
    assert (at, indices, layout) == (entry, [base, base + 2], answers.NAMESPACE_WIDE)
    assert group == answers.SET_GROUP["arguana"]
    assert [(e.doc_key, e.content_version, e.chunk) for e in again] == [
        (doc_address(docs[1].uri), 5, 1)
    ]


@pytest.mark.parametrize("role", ["content", "served"])
async def test_each_set_is_written_in_its_group_and_whole_in_its_own_namespace_when_self_hosted(
    monkeypatch, role
) -> None:
    base = answers.SET_BASE["arguana"]
    entry = _placed_entry(3, "ns6", 60)
    own = _placed_entry(3, "own", 61)
    done: list[tuple[Any, ...]] = []

    async def embedded(s, cell, store, embedder, dims, org, *, label) -> Any:
        done.append(("embedded", s.name, dims, org, label))
        return ["beir:d0"], [_doc(0, 1)], {"first query": [1.0, 0.0]}

    async def write_set(at, docs, group, args) -> None:
        done.append(("write_set", at.namespace, [d.index for d in docs], group))

    async def one(shard, namespace) -> Any:
        done.append(("placed", shard, namespace))
        return own

    async def dealt(entries, docs, args) -> None:
        done.append(("dealt", [e.namespace for e in entries], [d.index for d in docs]))

    @contextlib.asynccontextmanager
    async def writing() -> Any:
        yield

    monkeypatch.setattr(answers, "embedded", embedded)
    monkeypatch.setattr(answers, "write_set", write_set)
    monkeypatch.setattr(answers, "_one", one)
    monkeypatch.setattr(answers, "dealt", dealt)
    monkeypatch.setattr(load, "writing", writing)
    monkeypatch.setattr(content_embedding, "route_role", lambda model: role)
    s = dataclasses.replace(_set(), name="arguana")
    args = SimpleNamespace(org="bench", run="r1")
    embedder = SimpleNamespace(dim=2)

    placed = await answers.h1_sets([s], entry, "cell", "store", embedder, args)

    assert done[:2] == [
        ("embedded", "arguana", 2, "bench", settings.embedding_model),
        ("write_set", "ns6", [base], answers.SET_GROUP["arguana"]),
    ]
    p = placed["arguana"]
    assert ([d.index for d in p.docs], p.uris) == ([base], ["beir:d0"])
    if role == "content":
        assert done[2:] == [("placed", 3, "arguana-r1-own"), ("dealt", ["own"], [base])]
        assert p.own is own

        # A namespace placed under another model than the distractor namespace's is refused.
        async def other_model(shard, namespace) -> Any:
            return dataclasses.replace(own, models=("x",))

        monkeypatch.setattr(answers, "_one", other_model)
        with pytest.raises(SystemExit, match="^own is not under prefix:2:m$"):
            await answers.h1_sets([s], entry, "cell", "store", embedder, args)
    else:
        assert done[2:] == [] and p.own is None


async def test_the_self_hosted_row_reads_the_sets_own_namespace_once_its_training_settled(
    monkeypatch,
) -> None:
    s = dataclasses.replace(
        _set(), queries={"q1": "first query", "q2": "second query"}, today={"q1": 0.5, "q2": 1.0}
    )
    s = dataclasses.replace(s, qrels={"q1": {"d1": 1}, "q2": {"d0": 1}})
    own = _placed_entry(3, "own", 61)
    asked: list[tuple[Any, ...]] = []

    async def paths(entries, wait_s) -> set[str]:
        asked.append(("paths", [e.namespace for e in entries], wait_s))
        return {"lists", "exhaustive"}

    async def search(org, namespaces, query, principals, **kw) -> Any:
        asked.append(("search", org, tuple(namespaces), principals))
        base = answers.SET_BASE["arguana"]
        hits = [SimpleNamespace(source_uri=f"ladder://doc/{base + (query == 'first query')}")]
        return SimpleNamespace(hits=hits, coverage=[], shards=1, answered=1)

    monkeypatch.setattr(answers, "paths", paths)
    monkeypatch.setattr(content_search, "search", search)
    vectors = {"first query": [1.0, 0.0], "second query": [0.0, 1.0]}
    p = answers.H1Set(s, [], ["beir:d0", "beir:d1"], vectors)

    row = await answers.self_hosted_row("arguana", p, own, 30.0)

    assert asked[0] == ("paths", ["own"], 30.0)
    assert set(asked[1:]) == {("search", load.ANSWERS_ORG, ("own",), load.reader([]))}
    assert row["per_query"] == {"q1": 1.0, "q2": 1.0}
    assert row["read"] == ["exhaustive", "lists"]
    paired = answers.compared(row["per_query"], s.today)
    assert {k: row[k] for k in paired} == paired
