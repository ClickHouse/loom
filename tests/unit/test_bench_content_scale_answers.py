"""bench/content_scale_answers.py: the section it writes is what the answers gate reads and
judges, the paired bootstrap of identical runs is 0 with no width and a known per-query
delta gives its mean, each answer asks knowledge.search's page, lexical weight and fusion
depth with the query's own vector, each way runs only when its namespaces are read as it
names, today's report is refused unless it searched the same set at the op's defaults,
today's windows keep their texts, contexts and vectors, and a vector is embedded once. No
server, no provider: the search, the training and the embedder are fakes."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from bench import beir_knowledge as beir
from bench import content_scale_answers as answers
from bench import content_scale_gates as gates
from bench import content_scale_load as load
from bench.knowledge_retrieval import digest
from server.core import content_directory
from server.embedding import content as content_embedding
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import content_search
from server.settings import settings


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
        instrument={},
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


async def test_each_answer_asks_knowledge_searchs_page_lexical_weight_and_depth(
    monkeypatch,
) -> None:
    asked: list[dict[str, Any]] = []

    async def search(org, namespaces, query, principals, **kw) -> Any:
        vector = await content_embedding.documents_vector(query, "prefix:2:m")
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
        return SimpleNamespace(hits=hits, coverage=["cut"], shards=2, answered=1)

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
    assert (found["coverage_notes"], found["shards_short"]) == (2, 2)


async def test_each_way_runs_only_when_its_namespaces_are_read_as_it_names(
    monkeypatch,
) -> None:
    ran: list[tuple[list[str], int]] = []
    read = {"exhaustive": {"exhaustive"}, "lists": {"lists"}}

    async def paths(entries, wait_s) -> set[str]:
        return read["lists" if settings.content_exhaustive_rows == 0 else "exhaustive"]

    async def searched(s, p, namespaces) -> dict[str, Any]:
        ran.append((list(namespaces), settings.content_exhaustive_rows))
        return {"ndcg": dict(s.today), "coverage_notes": 0, "shards_short": 0}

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
