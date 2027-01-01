"""bench/prefix_dims.py and the `--prefix-dims` mode of both document harnesses: the
prefix is cut as the server cuts one, the scan is exact, the vectors are embedded once,
and the two arms are reports `retrieval_gate.py` judges by their width alone. No server,
network or provider."""

from __future__ import annotations

import json
import math
import random
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bench import beir_knowledge as bk
from bench import knowledge_retrieval as kr
from bench import prefix_dims as pd
from bench.retrieval_gate import check_pair, gate
from server.core.vectors.prefix import project
from server.knowledge.api.models_knowledge import _KnowledgeBulkEntry
from server.knowledge.app.writes import chunk_text, embedding_texts, shape_of
from server.observability import cost_accumulator
from server.settings import settings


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


def test_windows_are_the_writes_chunks_and_their_embedding_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # chat windows smaller than prose ones: a discussion cut as prose would be one window
    monkeypatch.setattr(settings, "knowledge_window_tokens_chat", 32)
    embedder = Embedder()
    long = " ".join(f"word{i}" for i in range(1200))
    thread = " ".join(f"reply{i}" for i in range(200))
    docs = [
        {"source_uri": "a.md", "title": "Refunds", "content": "Refunds take 14 days."},
        {"source_uri": "b.md", "title": "Long", "description": "Many words", "content": long},
        {"source_uri": "c", "content": thread, "metadata": {"source_item_type": "issue_thread"}},
        {"source_uri": "d", "content": thread},
    ]
    got = pd.windows(docs, embedder)
    for doc in docs:
        # the shape a first `knowledge.bulk_add` of the document windows it by
        shape = shape_of(_KnowledgeBulkEntry(**doc), None)
        chunks = chunk_text(doc["content"], shape=shape, counter=embedder)
        mine = [w for w in got if w["source_uri"] == doc["source_uri"]]
        assert [w["content"] for w in mine] == [c.text for c in chunks]
        assert [w["input"] for w in mine] == embedding_texts(chunks)
    # the title heads the embedded text, and a long document is several windows
    assert got[0]["input"].startswith("Refunds\n\n")
    assert sum(w["source_uri"] == "b.md" for w in got) > 1
    # the thread is cut in chat windows, the same text without its metadata in one
    assert sum(w["source_uri"] == "c" for w in got) > 1
    assert sum(w["source_uri"] == "d" for w in got) == 1


def test_vectors_are_embedded_once_and_read_back_by_model_width_and_texts(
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
    # another model, another width or another text is embedded anew
    for other in (Embedder(model="acme-embed-2"), Embedder(dim=12)):
        vecs, asked = pd.embed(other, docs, questions, tmp_path)
        assert other.documents == docs and other.questions == questions
        assert vecs.shape == (2, other.dim) and asked.shape == (1, other.dim)
    pd.embed(embedder, [*docs, "harbor"], questions, tmp_path)
    assert embedder.documents == [*docs, *docs, "harbor"]
    # every file was moved into place whole
    assert not list(tmp_path.glob("*.tmp"))


def test_with_no_store_the_vectors_are_kept_under_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pd, "VECTORS", tmp_path / "vectors")
    pd.embed(Embedder(), ["refund days"], ["how many days"])
    assert len(list((tmp_path / "vectors").glob("*.npy"))) == 2


def test_a_run_stopped_part_way_embeds_again_only_what_it_had_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pd, "BATCH", 2)
    monkeypatch.setattr(pd, "CONCURRENT", 1)
    docs, questions = ["refund days", "regions eu us", "harbor"], ["how many days"]

    class Stops(Embedder):
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            if texts == ["harbor"]:
                raise RuntimeError("the provider went away")
            return await super().embed_many(texts)

    with pytest.raises(RuntimeError, match="went away"):
        pd.embed(Stops(), docs, questions, tmp_path)
    embedder = Embedder()
    vecs, _ = pd.embed(embedder, docs, questions, tmp_path)
    assert embedder.documents == ["harbor"]  # the kept batch is read back
    # each batch's vectors in its own rows, as one uninterrupted run gives them
    assert np.array_equal(vecs, np.asarray([embedder._vector(d) for d in docs], np.float32))


def test_two_runs_keeping_one_batch_at_once_each_move_a_whole_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "documents-0.npy"
    save = np.save

    def other_run_saves_first(file: Any, vecs: np.ndarray) -> None:
        # a second run keeps the same batch after this run opened its file
        monkeypatch.setattr(pd.np, "save", save)
        pd._save(path, vecs + 1)
        save(file, vecs)

    monkeypatch.setattr(pd.np, "save", other_run_saves_first)
    vecs = np.zeros((2, 8), np.float32)
    pd._save(path, vecs)
    assert np.array_equal(np.load(path), vecs)
    assert not list(tmp_path.glob("*.tmp"))


def test_a_write_cut_short_leaves_no_file_to_read_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cut(file: Any, vecs: np.ndarray) -> None:
        file.write(b"\x93NUMPY")  # the start of a file, then the run dies
        raise KeyboardInterrupt

    monkeypatch.setattr(pd.np, "save", cut)
    with pytest.raises(KeyboardInterrupt):
        pd.embed(Embedder(), ["refund days"], ["how many days"], tmp_path)
    assert not list(tmp_path.iterdir())  # no truncated file, and no temporary one
    monkeypatch.undo()
    embedder = Embedder()
    vecs, asked = pd.embed(embedder, ["refund days"], ["how many days"], tmp_path)
    assert embedder.documents == ["refund days"] and vecs.shape == (1, 8)


def test_a_move_that_fails_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(src: str, dst: Path) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(pd.os, "replace", full)
    with pytest.raises(OSError, match="No space"):
        pd._save(tmp_path / "documents-0.npy", np.zeros((2, 8), np.float32))
    assert not list(tmp_path.iterdir())


def test_a_fake_embedder_or_a_width_not_below_the_models_is_refused(tmp_path: Path) -> None:
    docs = [{"source_uri": "a.md", "title": "", "content": "refund days"}]
    fake = Embedder(model="fake-ngram-8")
    with pytest.raises(SystemExit, match="fake"):
        pd.rank_both(fake, docs, ["refund"], 4, 10, tmp_path)
    assert fake.documents == [] and fake.questions == []
    for dims in (0, 8, 9):
        embedder = Embedder()
        with pytest.raises(SystemExit, match="dims"):
            pd.rank_both(embedder, docs, ["refund"], dims, 10, tmp_path)
        # refused before anything is embedded
        assert embedder.documents == [] and embedder.questions == []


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
    assert full["instrument"]["embedding_dim"] == 8 and full["instrument"]["chunks"] == 3
    check_pair(full, prefix, arm_field="dims")  # one measurement, one arm
    assert [r["id"] for r in full["queries"]] == ["q1", "q2"]
    # every question's own document ranks first at either width on this corpus
    for report in (full, prefix):
        assert report["metrics"]["mrr@10"] == 1.0
        assert {r["metrics"]["depth"] for r in report["queries"]} == {3.0}
    # each question embedded once, each window once, for both arms
    assert len(embedder.questions) == 2 and len(embedder.documents) == 3


def test_the_fixture_mode_scores_by_kind_with_the_harness_scorer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    docs, queries = kr.load_fixture(kr.FIXTURE)
    full, prefix = kr.prefix_reports(Embedder(), docs, queries, 4, tmp_path / "v")
    check_pair(full, prefix, arm_field="dims")
    answerable = [q for q in queries if q["gold"]]
    assert [r["id"] for r in full["queries"]] == [q["id"] for q in answerable]
    assert full["instrument"]["fixture"] == kr.fixture_tag(docs)
    assert full["instrument"]["op"] == "exact"
    assert set(full["metrics"]) == {"all", *(q["kind"] for q in answerable)}
    # `--compare` pairs the two reports as the run wrote them
    pd.finish(full, prefix, tmp_path / "fx.json")
    capsys.readouterr()
    kr.print_comparison([tmp_path / "fx.8.json", tmp_path / "fx.4.json"])
    printed = capsys.readouterr().out
    assert '  params {"dims": 4}' in printed and "top_similarity" not in printed
    assert f"all (n={len(answerable)})" in printed


def test_a_prefix_run_refuses_the_flags_of_a_server_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for harness, extra in ((kr, []), (bk, ["--data", "toy"])):
        for flags in (
            ["--param", "rerank=off"],
            ["--op", "search.query"],
            ["--setting", "search_fusion_rrf_k"],
            ["--phase", "search"],
            ["--namespace", "bench-kr-toy"],
        ):
            argv = ["prog", "--prefix-dims", "4", *extra, *flags]
            monkeypatch.setattr("sys.argv", argv)
            with pytest.raises(SystemExit) as stopped:
                harness.main()
            assert stopped.value.code == 2
            assert f"{flags[0]} would be ignored" in capsys.readouterr().err


def test_a_prefix_run_keeps_its_vectors_under_the_vectors_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    toy = _beir(tmp_path / "toy")
    for harness, extra in ((kr, []), (bk, ["--data", str(toy)])):
        name = harness.__name__.rsplit(".", 1)[1]
        monkeypatch.setattr(harness, "get_embedder", Embedder)
        argv = ["prog", "--prefix-dims", "4", *extra, "--out", str(tmp_path / f"{name}.json")]
        monkeypatch.setattr("sys.argv", [*argv, "--vectors", str(tmp_path / name)])
        assert harness.main() == 1  # too few queries to resolve
        assert len(list((tmp_path / name).glob("*.npy"))) == 2
        assert (tmp_path / f"{name}.8.json").exists() and (tmp_path / f"{name}.4.json").exists()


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


def _mean(report: dict) -> float:
    return sum(q["metrics"]["ndcg@10"] for q in report["queries"]) / len(report["queries"])


def test_the_committed_reports_give_the_published_tables() -> None:
    """Every count, mean and delta of the tables from the reports, and the gate's verdict
    and interval at 1,024 on the two smallest sets: its bootstrap takes seconds a set on
    the others."""
    rows = _page_rows()
    ndcg = {row[0]: row for row in rows if len(row) == 8 and row[0] in SETS.values()}
    for name, label in SETS.items():
        full = _committed(name, 3072)
        got = [label, f"{len(full['queries']):,}", f"{full['instrument']['chunks']:,}"]
        got.append(f"{_mean(full):.3f}")
        for width in (1536, 1024):
            prefix = _committed(name, width)
            check_pair(full, prefix, arm_field="dims")
            got += [f"{_mean(prefix):.3f}", f"{100 * (_mean(prefix) - _mean(full)):+.2f}"]
        shown = list(ndcg[label])
        shown[5], shown[7] = shown[5].split(" (")[0], shown[7].split(" (")[0]
        assert got == shown, label
        recall: dict[str, list[str]] = {"recall@10": [], "recall@100": []}
        for width in (3072, 1536, 1024):
            for metric, cells in recall.items():
                cells.append(f"{_committed(name, width)['metrics'][metric]:.3f}")
        assert (label, *recall["recall@10"], *recall["recall@100"]) in rows, label
    for name in ("scifact", "nfcorpus"):
        (verdict,) = gate(_committed(name, 3072), _committed(name, 1024), arm_field="dims")
        assert verdict.verdict == "pass", name
        interval = f"({verdict.lb_pp:+.2f} to {verdict.ub_pp:+.2f})"
        assert ndcg[SETS[name]][7] == f"{verdict.delta_pp:+.2f} {interval}", name
