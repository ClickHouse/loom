"""bench/prefix_dims.py and the `--prefix-dims` mode of both document harnesses: the
prefix is cut as the server cuts one, the scan is exact, the vectors are embedded once,
and the two arms are reports `retrieval_gate.py` judges by their width alone. No server,
network or provider."""

from __future__ import annotations

import json
import math
import random
from pathlib import Path

import numpy as np
import pytest

from bench import beir_knowledge as bk
from bench import knowledge_retrieval as kr
from bench import prefix_dims as pd
from bench.retrieval_gate import check_pair, gate
from server.core.vectors.prefix import project
from server.knowledge.app.writes import chunk_text, embedding_texts
from server.knowledge.domain.chunking import TextShape
from server.observability import cost_accumulator


class Embedder:
    """A served model of 8 dims whose vectors weigh a text's words: words of `HEAD` in
    the first 4 coordinates, the rest after them, so a 4-dim prefix keeps the head words
    alone. Counts what it embeds."""

    HEAD = ("refund", "days", "regions", "harbor")

    def __init__(self, model: str = "acme-embed", dim: int = 8) -> None:
        self.model_name = model
        self.dim = dim
        self.max_input_tokens = 512
        self.documents: list[str] = []
        self.questions: list[str] = []

    def count_tokens(self, text: str) -> int:
        return len(text.split())

    def _vector(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        for word in text.lower().replace(".", " ").split():
            slot = sum(word.encode()) % 4
            vec[slot if word in self.HEAD else 4 + slot] += 1.0
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
        return [x / norm for x in vec]

    async def embed(self, text: str) -> list[float]:
        self.questions.append(text)
        return self._vector(text)

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.documents += texts
        # what a provider's answer reports, as the real embedders report its usage
        cost_accumulator.report_embed("text-embedding-3-large", 1000 * len(texts))
        return [self._vector(t) for t in texts]


def test_the_prefix_is_the_servers_cut_of_each_vector() -> None:
    rng = random.Random(7)
    rows = [[rng.uniform(-1, 1) for _ in range(12)] for _ in range(5)]
    rows.append([0.0] * 12)  # a zero head stays zero, as `project` leaves it
    cut = pd.unit_prefix(np.asarray(rows, dtype=np.float32), 4)
    for got, row in zip(cut, rows, strict=True):
        assert got.tolist() == pytest.approx(project(row, 4), abs=1e-6)


def test_the_scan_is_exact_cosine_at_the_width_with_ties_in_window_order() -> None:
    rng = np.random.default_rng(3)
    windows = rng.normal(size=(40, 16)).astype(np.float32)
    windows[7] = windows[3]  # a tie: the earlier window ranks first
    questions = rng.normal(size=(6, 16)).astype(np.float32)
    for dims in (16, 5):
        ranked = pd.rank(questions, windows, dims, depth=10)
        for q, order in zip(questions, ranked, strict=True):
            sims = [
                float(np.dot(project(q.tolist(), dims), project(w.tolist(), dims))) for w in windows
            ]
            want = sorted(range(len(windows)), key=lambda i: (-round(sims[i], 5), i))[:10]
            assert order == want
    order = pd.rank(windows[3:4], windows, 16, depth=40)[0]
    assert order.index(3) == order.index(7) - 1
    # a depth past the corpus returns every window
    assert len(pd.rank(questions, windows[:4], 16, depth=10)[0]) == 4


def test_windows_are_the_writes_chunks_and_their_embedding_input() -> None:
    embedder = Embedder()
    long = " ".join(f"word{i}" for i in range(1200))
    docs = [
        {"source_uri": "a.md", "title": "Refunds", "content": "Refunds take 14 days."},
        {"source_uri": "b.md", "title": "Long", "description": "Many words", "content": long},
    ]
    got = pd.windows(docs, embedder)
    for doc in docs:
        shape = TextShape(
            title=doc["title"], description=doc.get("description", ""), name=doc["source_uri"]
        )
        chunks = chunk_text(doc["content"], shape=shape, counter=embedder)
        mine = [w for w in got if w["source_uri"] == doc["source_uri"]]
        assert [w["content"] for w in mine] == [c.text for c in chunks]
        assert [w["input"] for w in mine] == embedding_texts(chunks)
    # the title heads the embedded text, and a long document is several windows
    assert got[0]["input"].startswith("Refunds\n\n")
    assert sum(w["source_uri"] == "b.md" for w in got) > 1


def test_vectors_are_embedded_once_and_read_back_by_model_and_texts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    embedder = Embedder()
    docs, questions = ["refund days", "regions eu us"], ["how many days"]
    first = pd.embed(embedder, docs, questions, tmp_path)
    assert embedder.documents == docs and embedder.questions == questions
    # the billed tokens and their price in Loom's table
    assert "billed 2000 tokens, $0.0003" in capsys.readouterr().err
    again = pd.embed(embedder, docs, questions, tmp_path)
    assert embedder.documents == docs and embedder.questions == questions  # nothing sent
    assert "billed 0 tokens, $0.0000" in capsys.readouterr().err
    for one, other in zip(first, again, strict=True):
        assert one.dtype == np.float32 and np.array_equal(one, other)
    assert first[0].shape == (2, 8) and first[1].shape == (1, 8)
    # another model, or another text, is embedded anew
    pd.embed(Embedder(model="acme-embed-2"), docs, questions, tmp_path)
    pd.embed(embedder, [*docs, "harbor"], questions, tmp_path)
    assert embedder.documents == [*docs, *docs, "harbor"]


def test_a_fake_embedder_or_a_width_not_below_the_models_is_refused(tmp_path: Path) -> None:
    docs = [{"source_uri": "a.md", "title": "", "content": "refund days"}]
    with pytest.raises(SystemExit, match="fake"):
        pd.rank_both(Embedder(model="fake-ngram-8"), docs, ["refund"], 4, 10, tmp_path)
    for dims in (0, 8, 9):
        with pytest.raises(SystemExit, match="dims"):
            pd.rank_both(Embedder(), docs, ["refund"], dims, 10, tmp_path)


def _beir(root: Path) -> Path:
    (root / "qrels").mkdir(parents=True)
    corpus = [
        {"_id": "d1", "title": "Refunds", "text": "Refunds take 14 days."},
        {"_id": "d2", "title": "", "text": "Regions eu and us."},
        {"_id": "d3", "title": "Harbor", "text": "Harbor keeps objects."},
    ]
    (root / "corpus.jsonl").write_text("".join(json.dumps(r) + "\n" for r in corpus))
    queries = [{"_id": "q1", "text": "refund days"}, {"_id": "q2", "text": "regions"}]
    (root / "queries.jsonl").write_text("".join(json.dumps(q) + "\n" for q in queries))
    (root / "qrels" / "test.tsv").write_text("query-id\tcorpus-id\tscore\nq1\td1\t1\nq2\td2\t1\n")
    return root


def test_the_beir_mode_writes_two_reports_that_differ_in_their_width(tmp_path: Path) -> None:
    embedder = Embedder()
    docs, queries, qrels = bk.load(_beir(tmp_path / "toy"))
    full, prefix = bk.prefix_reports(embedder, docs, queries, qrels, "toy", 4, tmp_path / "v")
    assert full["params"] == {"dims": 8} and prefix["params"] == {"dims": 4}
    assert full["instrument"] == prefix["instrument"]
    assert full["instrument"]["embedding_model"] == "acme-embed"
    assert full["instrument"]["embedding_dim"] == 8 and full["instrument"]["windows"] == 3
    check_pair(full, prefix, arm_field="dims")  # one measurement, one arm
    assert [r["id"] for r in full["queries"]] == ["q1", "q2"]
    # every question's own document ranks first at either width on this corpus
    for report in (full, prefix):
        assert report["metrics"]["mrr@10"] == 1.0
        assert {r["metrics"]["depth"] for r in report["queries"]} == {3.0}
    # each question embedded once, each window once, for both arms
    assert len(embedder.questions) == 2 and len(embedder.documents) == 3


def test_the_beir_mode_refuses_a_corpus_of_discussions(tmp_path: Path) -> None:
    docs, queries, qrels = bk.load(_beir(tmp_path / "toy"))
    docs[0]["metadata"] = {"source_item_type": "issue_thread"}
    with pytest.raises(SystemExit, match="discussion"):
        bk.prefix_reports(Embedder(), docs, queries, qrels, "toy", 4, tmp_path / "v")


def test_the_fixture_mode_scores_by_kind_with_the_harness_scorer(tmp_path: Path) -> None:
    docs, queries = kr.load_fixture(kr.FIXTURE)
    full, prefix = kr.prefix_reports(Embedder(), docs, queries, 4, tmp_path)
    check_pair(full, prefix, arm_field="dims")
    answerable = [q for q in queries if q["gold"]]
    assert [r["id"] for r in full["queries"]] == [q["id"] for q in answerable]
    assert full["instrument"]["fixture"] == kr.fixture_tag(docs)
    assert full["instrument"]["op"] == "exact"
    assert set(full["metrics"]) == {"all", *(q["kind"] for q in answerable)}
    # the harness's comparison pairs the two reports
    assert "all" in kr.compare(full, [prefix])


def test_a_run_writes_each_arm_beside_out_and_exits_on_the_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [{"id": f"q{i}", "cluster": f"q{i}", "metrics": {"ndcg@10": 0.5}} for i in range(300)]
    full = {"instrument": {"dataset": "toy"}, "params": {"dims": 8}, "queries": rows}
    prefix = {**full, "params": {"dims": 4}}
    out = tmp_path / "toy.json"
    assert pd.finish(full, prefix, out) == 0  # equal on 300 queries: non-inferior
    assert json.loads((tmp_path / "toy.8.json").read_text()) == full
    assert json.loads((tmp_path / "toy.4.json").read_text()) == prefix
    assert "toy n=300" in capsys.readouterr().out
    worse = {**prefix, "queries": [{**r, "metrics": {"ndcg@10": 0.4}} for r in rows]}
    assert pd.finish(full, worse, None) == 1
    few = {**full, "queries": rows[:10]}
    assert pd.finish(few, {**few, "params": {"dims": 4}}, None) == 1  # unresolved


ROOT = Path(__file__).resolve().parents[2]
SETS = {
    "scifact": "SciFact",
    "nfcorpus": "NFCorpus",
    "arguana": "ArguAna",
    "fiqa": "FiQA",
    "scidocs": "SCIDOCS",
}


def _committed(name: str, width: int) -> dict:
    return json.loads((ROOT / "bench" / "results" / f"prefix_dims_{name}.{width}.json").read_text())


def _page_rows() -> set[tuple[str, ...]]:
    """Every table row of the results page as its cells, without the padding."""
    lines = (ROOT / "docs" / "benchmarks" / "results.md").read_text(encoding="utf-8").splitlines()
    return {
        tuple(cell.strip() for cell in line.strip().strip("|").split("|"))
        for line in lines
        if line.startswith("|")
    }


def test_the_committed_reports_give_the_published_tables() -> None:
    rows = _page_rows()
    for name, label in SETS.items():
        full = _committed(name, 3072)
        ndcg = [label, f"{len(full['queries']):,}", f"{full['instrument']['windows']:,}"]
        recall: dict[str, list[str]] = {"recall@10": [], "recall@100": []}
        for width in (1536, 1024):
            prefix = _committed(name, width)
            check_pair(full, prefix, arm_field="dims")
            (verdict,) = gate(full, prefix, arm_field="dims")
            assert verdict.verdict == "pass", (name, width)
            if width == 1536:
                ndcg.append(f"{verdict.baseline:.3f}")
            interval = f"({verdict.lb_pp:+.2f} to {verdict.ub_pp:+.2f})"
            ndcg += [f"{verdict.treatment:.3f}", f"{verdict.delta_pp:+.2f} {interval}"]
        for width in (3072, 1536, 1024):
            for metric, cells in recall.items():
                cells.append(f"{_committed(name, width)['metrics'][metric]:.3f}")
        assert tuple(ndcg) in rows, ndcg
        assert (label, *recall["recall@10"], *recall["recall@100"]) in rows, label
