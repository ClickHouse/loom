"""bench/content_scale_answers.py with no server or provider: the search, the training, the
directory and the embedder are fakes, and the windows' read runs on clickhouse-local."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import shlex
import sys
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest

from bench import beir_knowledge as beir
from bench import content_scale_answers as answers
from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench.knowledge_retrieval import digest
from server.core import ch, content_directory
from server.core.schema import content_migrate
from server.embedding import content as content_embedding
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import content_search
from server.knowledge.domain.access_groups import (
    NIL_SOURCE,
    PRINCIPAL_ALL,
    PRINCIPAL_NAMESPACE,
    BitmapRow,
)
from server.knowledge.domain.content_vectors import int8_of
from server.llm.embedding_route import Reads
from server.observability import cost_accumulator
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit import test_vector_leg as leg
from tests.unit.clickhouse_local import CLICKHOUSE, STREAM_CHUNK_BYTES, LocalCH, ddl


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
        documents=frozenset({"beir:d0", "beir:d1"}),
        queries={"q1": "first query", "d1": "second query"},
        qrels={"q1": {"d1": 2, "d0": 0}, "d1": {"d0": 1}},
        today={"q1": 0.0, "d1": 1.0},
        instrument={"corpus": "beir:tag", "chunks": 2},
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
        documents=frozenset(w["source_uri"] for w in windows),
        queries={"q1": "first query"},
        qrels={"q1": {"d01": 1}},
        today={"q1": 0.5},
        instrument={"corpus": "beir:tag", "chunks": len(windows)},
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
    results.write_text(json.dumps({"rung": "H1", "kept": kept}))
    named = [a for name in sets for a in ("--set", f"{name}={tmp_path / name}.json")]
    return [
        *named,
        "--rung",
        "H1",
        "--results",
        str(results),
        "--agent-command",
        "agent --flag",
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
    monkeypatch.setenv(answers.AGENT_TOKEN, "agent-token")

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
    monkeypatch.delenv(answers.AGENT_TOKEN)
    argv = _h1_argv(tmp_path, "scidocs", "arguana")
    with pytest.raises(SystemExit, match=f"set {answers.AGENT_TOKEN}"):
        await answers.run(answers.parser().parse_args(argv))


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

    async def slice_stats(client, org_id, models, scope) -> Any:
        assert models == {entry.ns_id: "m"} and scope.ordinary == {entry.ns_id}
        read = rows[PRINCIPAL_NAMESPACE] + sum(rows.get(p, 0) for p in scope.principals)
        return {entry.ns_id: SimpleNamespace(rows=rows[PRINCIPAL_ALL], readable=read)}

    monkeypatch.setattr(content_directory, "search_client", search_client)
    monkeypatch.setattr(answers.vector_codes, "slice_stats", slice_stats)

    def placed(name: str, chunks: int) -> answers.H1Set:
        doc = SimpleNamespace(texts=("t",) * chunks)
        return answers.H1Set(SimpleNamespace(name=name), [doc], [], {})

    sets = {"arguana": placed("arguana", 9000), "scidocs": placed("scidocs", 30000)}

    await answers.readers_of(sets, entry, np.random.default_rng(6))

    for name, p in sets.items():
        assert p.reader is not None
        assert answers.set_principal(name) in p.reader.principals
        assert abs(p.reader.share - answers.DISTRACTOR_SHARE) <= 0.015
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

    async def reach(*args) -> dict[str, Any]:
        return {"means": {}}

    async def search_client(shard) -> Any:
        return "search"

    monkeypatch.setattr(content_search, "search", search)
    monkeypatch.setattr(answers, "reach", reach)
    monkeypatch.setattr(content_directory, "search_client", search_client)
    entry = _placed_entry(3, "ns6", 60)
    reader = answers.Reader(frozenset({b"r" * 16}), 12, 0.3)
    docs = [SimpleNamespace(uri=f"ladder://doc/{base + i}") for i in range(2)]
    p = answers.H1Set(s, docs, ["beir:d0", "beir:d1"], {}, reader=reader)

    row = await answers.distractor_row("arguana", p, entry)

    assert {a[:2] for a in asked} == {(load.ORG, ("ns6",))}
    assert {a[2] for a in asked} == {reader.principals}
    # q1's relevant document at rank 2, behind the corpus document; q2's at rank 1.
    assert row["per_query"] == pytest.approx({"q1": 1 / math.log2(3), "q2": 1.0})
    paired = answers.compared(row["per_query"], s.today)
    assert {k: row[k] for k in paired} == paired
    assert (row["groups"], row["share"], row["reach"]) == (12, 0.3, {"means": {}})


def test_a_hit_is_its_sets_source_uri_only_from_the_sets_own_indexes() -> None:
    named = answers.hit_name("scidocs", ["beir:a", "beir:b"])
    base = answers.SET_BASE["scidocs"]
    assert named(f"ladder://doc/{base + 1}") == "beir:b"
    assert named(f"ladder://doc/{base + 2}") == f"ladder://doc/{base + 2}"
    assert named(f"ladder://doc/{answers.SET_BASE['arguana']}") == (
        f"ladder://doc/{answers.SET_BASE['arguana']}"
    )
    assert named("ladder://doc/7") == "ladder://doc/7"


# -- the distractors' reach ------------------------------------------------------------------


def _block(rows: list[tuple[bytes, int, int, np.ndarray]], dims: int) -> np.ndarray:
    """RowBinary rows of (doc_key, content_version, chunk, vector), as `reach_sql` reads."""
    block = np.zeros(len(rows), answers.row_dtype(dims))
    for i, (key, version, chunk, vector) in enumerate(rows):
        iv = int8_of(vector)
        block[i]["key_hi"] = int.from_bytes(key[:8], "big")
        block[i]["key_lo"] = int.from_bytes(key[8:], "big")
        block[i]["version"], block[i]["chunk"], block[i]["scale"] = version, chunk, iv.scale
        block[i]["length"] = np.frombuffer(answers._varint(dims), np.uint8)
        block[i]["vector"] = iv.values
    return block


def _unit(v: np.ndarray) -> np.ndarray:
    return (v / np.linalg.norm(v)).astype(np.float32)


def test_a_planted_corpus_document_counts_once_and_a_set_document_outside_the_qrels_not() -> None:
    dims = 16
    rng = np.random.default_rng(8)
    query = _unit(rng.normal(size=dims))
    near = lambda scale: _unit(query + scale * _unit(rng.normal(size=dims)))  # noqa: E731
    relevant, other, planted, spread = b"r" * 16, b"o" * 16, b"p" * 16, b"s" * 16
    rows = [
        (planted, 1, 0, query),  # a corpus document nearer the query than its relevant one
        (relevant, 1, 0, near(0.3)),
        (other, 1, 0, near(0.05)),  # a set document the qrels do not name
        *((spread, 1, c, near(0.1)) for c in range(3)),  # one corpus document, three rows
        *((bytes([9, i]) * 8, 1, 0, _unit(rng.normal(size=dims))) for i in range(150)),
    ]
    top = answers.Top(query[None, :])
    for at in range(0, len(rows), 17):  # blocks as the rows arrive
        top.add(_block(rows[at : at + 17], dims))

    best = top.best(0)
    counts = answers.reach_counts(best, {relevant: "d-rel", other: "d-other"}, {"d-rel", "d-x"})

    assert best[0] == (planted, 1, 0)
    assert len(best) == answers.REACH_ROWS == len(set(best))
    # The top 10 rows: the planted document, the other set document, the spread one's three
    # rows and the relevant one, then four of the far corpus documents.
    assert set(best[:6]) == {
        (planted, 1, 0),
        (other, 1, 0),
        *((spread, 1, c) for c in range(3)),
        (relevant, 1, 0),
    }
    assert counts == {
        "corpus_top10": 6,  # the planted, the spread one counted once, and four far ones
        "corpus_top100": 96,  # 100 rows less the two set documents' and two spread rows
        "relevant_top10": 1,
        "relevant_top100": 1,
        "relevant": 2,
    }
    assert list(counts) == list(gates.REACH_COUNTS)


def test_a_row_read_twice_in_a_block_takes_one_place_of_the_top() -> None:
    dims = 8
    query = _unit(np.arange(1, dims + 1, dtype=np.float32))
    best, second = b"a" * 16, b"b" * 16
    rows = [
        (best, 1, 0, query),
        (best, 1, 0, query),  # the same row again, before its part merged
        (second, 1, 0, _unit(query + 0.3)),
        (b"c" * 16, 1, 0, -query),
    ]
    top = answers.Top(query[None, :], k=2)
    top.add(_block(rows, dims))

    assert top.best(0) == [(best, 1, 0), (second, 1, 0)]
    assert top.read == 4


class _Streamed:
    """A search service whose reach read answers `body`, a RowBinary response, in chunks
    cut at odd places."""

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.asked: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    @contextlib.asynccontextmanager
    async def raw_stream(self, sql: str, params: dict[str, Any], *, settings: Any) -> Any:
        self.asked.append((sql, params, {**settings, "bound": ch.statement_timeout_var.get()}))

        async def chunks() -> Any:
            for at in range(0, len(self.body), STREAM_CHUNK_BYTES):
                yield self.body[at : at + STREAM_CHUNK_BYTES]

        yield chunks()


async def test_each_sets_reach_holds_each_querys_counts_and_their_means(monkeypatch) -> None:
    dims = 8
    rng = np.random.default_rng(9)
    first = _unit(rng.normal(size=dims))
    # The set document is the first query's nearest row and the second's farthest.
    vectors = {"first query": first, "second query": -first}
    relevant = b"\x00" * 15 + b"\x01"
    rows = [(relevant, 1, 0, vectors["first query"])]
    rows += [(bytes([7, i % 256, i // 256]) + bytes(13), 1, 0, _unit(rng.normal(size=dims)))
             for i in range(300)]  # fmt: skip
    client = _Streamed(_block(rows, dims).tobytes())
    monkeypatch.setattr(answers, "REACH_BLOCK_ROWS", 64)
    s = dataclasses.replace(
        _set(),
        queries={"q1": "first query", "d1": "second query"},
        qrels={"q1": {"d1": 2, "d0": 0}, "d1": {"d0": 1}},
    )
    entry = dataclasses.replace(_placed_entry(3, "ns6", 60), models=("m",))
    reader = answers.Reader(frozenset({b"r" * 16}), 1, 0.3)

    found = await answers.reach(
        client, entry, reader, s, {t: v.tolist() for t, v in vectors.items()}, {relevant: "d1"}
    )

    assert found["read"] == len(rows) and found["rows"] == answers.REACH_ROWS
    assert found["per_query"] == {
        "q1": dict(zip(gates.REACH_COUNTS, (9, 99, 1, 1, 1), strict=True)),
        "d1": dict(zip(gates.REACH_COUNTS, (10, 100, 0, 0, 1), strict=True)),
    }
    assert found["means"] == dict(zip(gates.REACH_COUNTS, (9.5, 99.5, 0.5, 0.5, 1.0), strict=True))
    [(sql, params, sent)] = client.asked
    assert sql.startswith("/* content:answers_reach */") and sql.endswith("FORMAT RowBinary")
    assert (params["org_id"], params["ns_id"], params["model"]) == (7, 60, "m")
    assert sent == {**answers.vector_codes.TRUTH_READ, "bound": answers.REACH_READ_S}


async def test_a_row_of_another_width_or_cut_short_is_refused() -> None:
    entry = dataclasses.replace(_placed_entry(3, "ns6", 60), models=("m",))
    scope = answers.AccessScope(frozenset({b"r" * 16}), ordinary=frozenset({60}))
    block = _block([(b"k" * 16, 1, 0, np.ones(9, np.float32))], 9)
    block["length"] = np.frombuffer(answers._varint(8), np.uint8)
    with pytest.raises(ValueError, match="another width"):
        async for _ in answers.readable_rows(_Streamed(block.tobytes()), entry, scope, 9):
            pass
    body = _block([(b"k" * 16, 1, 0, np.ones(8, np.float32))], 8).tobytes()
    with pytest.raises(ValueError, match="end inside a row"):
        async for _ in answers.readable_rows(_Streamed(body[:-1]), entry, scope, 8):
            pass


class _StreamedShard(leg.Shard):
    """A `Shard` whose `raw_stream` answers a statement's output in chunks cut at odd
    places, as the server's does."""

    @contextlib.asynccontextmanager
    async def raw_stream(self, sql: str, params: dict[str, Any], **_: Any) -> Any:
        body = clickhouse_local._raw(f"USE loom; {sql}", params, path=self.path)

        async def chunks() -> Any:
            for at in range(0, len(body), STREAM_CHUNK_BYTES):
                yield body[at : at + STREAM_CHUNK_BYTES]

        yield chunks()


@leg.needs_ch
async def test_the_one_pass_top_100_is_the_recall_checks_exact_top_100(
    monkeypatch, tmp_path
) -> None:
    shard = _StreamedShard(tmp_path)
    rng = np.random.default_rng(10)
    vectors = rng.normal(size=(300, leg.DIM)).astype(np.float32)
    vectors[41] = vectors[40]  # two rows of one score, ranked by key
    leg._codes(shard, vectors[:120], group=1)
    leg._codes(shard, vectors[120:240], first=120, group=2)
    leg._codes(shard, vectors[240:], first=240, group=3)  # a group the reader does not read
    leg._bitmaps(
        shard,
        [
            BitmapRow(leg.ANA, NIL_SOURCE, (1, 2), 240),
            BitmapRow(PRINCIPAL_ALL, NIL_SOURCE, (1, 2, 3), 300),
        ],
    )
    scope = answers.AccessScope(frozenset({leg.ANA}), ordinary=frozenset({leg.NS}))
    entry = SimpleNamespace(org_id=leg.ORG, ns_id=leg.NS, models=("m",))
    queries = np.stack([vectors[40], *rng.normal(size=(3, leg.DIM))]).astype(np.float32)
    monkeypatch.setattr(answers, "REACH_BLOCK_ROWS", 50)
    top = answers.Top(queries)

    async for block in answers.readable_rows(shard, entry, scope, leg.DIM):
        top.add(block)

    assert top.read == 240
    for q, query in enumerate(queries):
        sql, params = leg.store.truth_sql(leg.ORG, leg.NS, "m", query, scope, rows=1000, depth=100)
        truth, _ = await leg.store.truth(shard, sql, params, ns_id=leg.NS, threads=2)
        assert top.best(q) == [(key, version, chunk) for (_, key, version, chunk), _ in truth]
    assert top.best(0)[:2] == [(leg._doc(40), 140, 0), (leg._doc(41), 141, 0)]


# -- the agents' tasks -----------------------------------------------------------------------


def test_the_agents_verdict_passes_fails_and_stays_unresolved_under_the_tasks_asked() -> None:
    n = gates.ANSWER_QUERIES
    even = [(i % 3 == 0, i % 3 == 0) for i in range(n)]
    worse = [(i % 3 == 0 and i % 150 != 0, i % 3 == 0) for i in range(n)]
    lost = [(False, i % 2 == 0) if i < n // 5 else (True, True) for i in range(n)]

    passed = answers.agents_row(even, broken=2)
    assert (passed["verdict"], passed["tasks"], passed["broken"]) == ("pass", n, 2)
    assert passed["lower"] == 0.0 and passed["shard_success"] == passed["today_success"]
    assert passed["detail"].startswith(f"lower bound +0.00 points over {n} tasks")
    assert answers.agents_row(worse, broken=0)["verdict"] == "pass"  # two tasks lost
    failed = answers.agents_row(lost, broken=0)
    assert failed["verdict"] == "fail" and failed["lower"] < gates.ANSWER_MARGIN
    short = answers.agents_row(even[:-1], broken=0)
    assert short["verdict"] == "unresolved" and short["detail"].startswith("unresolved: ")
    for row, verdict in ((passed, "pass"), (failed, "fail"), (short, "fail")):
        results = {"answers": {"agents": row}}
        checks = {c.name: c for c in gates.hosted_answers(results, gates.Model()).checks}
        assert checks["agents' tasks"].verdict == verdict


def test_the_tasks_take_each_sets_test_queries_in_turn_the_same_for_a_seed() -> None:
    a = dataclasses.replace(_set(), name="arguana", queries={f"a{i}": f"qa{i}" for i in range(5)})
    b = dataclasses.replace(_set(), name="scidocs", queries={f"b{i}": f"qb{i}" for i in range(2)})

    tasks = answers.agent_tasks([a, b], 6, seed=1)

    assert [t.set for t in tasks] == [
        "arguana",
        "scidocs",
        "arguana",
        "scidocs",
        "arguana",
        "arguana",
    ]
    assert len({(t.set, t.query_id) for t in tasks}) == 6
    assert all(t.text == f"q{t.query_id}" for t in tasks)
    assert answers.agent_tasks([a, b], 6, seed=1) == tasks
    assert answers.agent_tasks([a, b], 6, seed=2) != tasks


MODEL = next(iter(cost_accumulator.PRICE_PER_1K_TOKENS))
# A scripted agent of the contract: it searches once through its endpoint's tool and relies
# on the first passage served, or exits 1 for a request whose text asks it to.
AGENT = """
import json, os, sys, urllib.request
request = json.load(sys.stdin)
if "crash" in request["task"]["request"]:
    sys.exit(1)
endpoint = request["endpoint"]
body = {"org": endpoint["org"], "namespace": endpoint["namespace"],
        "query": request["task"]["request"], **endpoint["fields"]["knowledge.search"]}
call = urllib.request.Request(
    os.environ["LOOM_BASE_URL"] + "/v1/knowledge.search", data=json.dumps(body).encode(),
    headers={"Authorization": "Bearer " + os.environ["LOOM_API_KEY"],
             "Content-Type": "application/json"})
hits = json.load(urllib.request.urlopen(call))["results"]
print(json.dumps({
    "contract": 1,
    "answer": {"text": hits[0]["content"]},
    "relied_on": [{"kind": "document", "namespace": hits[0]["namespace"],
                   "key": hits[0]["source_uri"]}],
    "models": [MODEL],
    "usage": {"calls": 1, "input_tokens": 1000, "output_tokens": 100},
}))
"""


async def test_the_agents_run_on_both_paths_and_their_dollars_join_the_spend(
    monkeypatch, tmp_path
) -> None:
    script = tmp_path / "agent.py"
    script.write_text(AGENT.replace("MODEL", repr(MODEL)))
    base = answers.SET_BASE["arguana"]
    # The shard path serves the relevant document first for "hit", a corpus document first
    # for "miss"; today's serves it first for both.
    served = {"hit": f"ladder://doc/{base + 1}", "miss": "ladder://doc/99"}
    searched: list[tuple[str, str, frozenset[bytes], int]] = []

    async def search(org, namespaces, query, principals, *, limit, lexical_weight) -> Any:
        searched.append((org, namespaces[0], principals, limit))
        hit = SimpleNamespace(source_uri=served[query], title="", text=query, score=1.0)
        return SimpleNamespace(hits=[hit])

    async def today(namespace: str, query: str) -> list[dict[str, Any]]:
        assert namespace == "beir-arguana"
        return [{"namespace": namespace, "source_uri": "beir:d1", "content": query}]

    monkeypatch.setattr(content_search, "search", search)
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
    args = SimpleNamespace(
        org="bench",
        run="r1",
        agent_command=shlex.join([sys.executable, str(script)]),
        agent_tasks=3,
        agent_seconds=60.0,
        agent_calls=2,
        agent_concurrency=2,
        seed=0,
        today_url="",
    )
    monkeypatch.setenv(answers.AGENT_TOKEN, "today-token")
    results: dict[str, Any] = {"answers": {}}

    async with answers.serving(answers.tool_app(today, "today-token")) as today_url:
        args.today_url = today_url
        await answers.h1_agents(
            args, entry, placed, results, lambda r: saved.append(json.loads(json.dumps(r)))
        )

    row = results["answers"]["agents"]
    by_query = {t["query"]: t for t in row["per_task"]}
    assert by_query["q1"] == {"set": "arguana", "query": "q1", "shard": True, "today": True}
    assert by_query["q2"] == {"set": "arguana", "query": "q2", "shard": False, "today": True}
    assert by_query["q3"] == {"set": "arguana", "query": "q3", "shard": None, "today": None}
    assert (row["tasks"], row["broken"], row["unread_runs"]) == (2, 1, 2)
    assert row["verdict"] == "unresolved"
    assert {(o, ns, lim) for o, ns, _, lim in searched} == {(load.ORG, "ns6", answers.AGENT_PAGE)}
    assert {p for *_, p, _ in searched} == {reader.principals}
    # Four replies, each 1,000 tokens in and 100 out, priced at the table's rates.
    one = cost_accumulator.turn_cost_usd(MODEL, input_tokens=1000, output_tokens=100)
    [spend] = results["spend"]
    assert spend["dollars"] == pytest.approx(4 * one) and spend["hours"] == 0.0
    assert saved[-1]["spend"] == results["spend"]
    found = gates.spend("H1", {"spend": [*saved[-1]["spend"]]}, gates.Model())
    assert f"rung H1's answers: the agents' model calls: ${4 * one:,.0f}" in found.checks[0].detail


async def test_the_shard_paths_tool_refuses_another_token_and_a_namespace_of_no_set() -> None:
    async def search(namespace: str, query: str) -> list[dict[str, Any]]:
        if namespace != "beir-arguana":
            raise KeyError(namespace)
        return [{"source_uri": "beir:d1", "content": query}]

    async with (
        answers.serving(answers.tool_app(search, "right")) as url,
        httpx.AsyncClient(base_url=url) as client,
    ):
        body = {"namespace": "beir-arguana", "query": "text"}
        ok = await client.post("/v1/knowledge.search", json=body, headers=_bearer("right"))
        wrong = await client.post("/v1/knowledge.search", json=body, headers=_bearer("wrong"))
        other = await client.post(
            "/v1/knowledge.search",
            json={**body, "namespace": "beir-fiqa"},
            headers=_bearer("right"),
        )
        listed = await client.post("/v1/knowledge.search", json=[body], headers=_bearer("right"))
        broken = await client.post("/v1/knowledge.search", content=b"{", headers=_bearer("right"))
    assert ok.json() == {"results": [{"source_uri": "beir:d1", "content": "text"}]}
    assert (wrong.status_code, other.status_code) == (401, 404)
    assert (listed.status_code, broken.status_code) == (422, 422)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_a_reply_is_priced_from_its_usage_and_refused_where_no_price_holds() -> None:
    one = cost_accumulator.turn_cost_usd(MODEL, input_tokens=10, output_tokens=5)
    usage = {"calls": 1, "input_tokens": 10, "output_tokens": 5}
    assert answers.reply_usd({"models": [MODEL], "usage": usage}) == one
    by_model = {**usage, "by_model": {MODEL: {"input_tokens": 10, "output_tokens": 5}}}
    assert answers.reply_usd({"models": [MODEL, "other"], "usage": by_model}) == one
    assert (
        answers.reply_usd({"models": [], "usage": {**usage, "input_tokens": 0, "output_tokens": 0}})
        == 0
    )
    with pytest.raises(answers.Unpriced, match="no usage by model"):
        answers.reply_usd({"models": [MODEL, "other"], "usage": usage})
    with pytest.raises(answers.Unpriced, match="no price"):
        answers.reply_usd({"models": ["a-model-of-no-price"], "usage": usage})
