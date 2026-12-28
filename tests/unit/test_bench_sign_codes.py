"""bench/sign_codes.py and `beir_knowledge.py --sign-codes`: the recall of the int8 scan
against the float scan and of the code candidates rescored by int8 against the int8 scan,
computed with the server's own vector of record and sign code, the gate's bounds, and the
committed reports behind the published table. No server, network or provider."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

from bench import beir_knowledge as bk
from bench import sign_codes as sc
from bench.prefix_dims import unit_prefix
from server.knowledge.domain import content_vectors as cv

ROOT = Path(__file__).resolve().parents[2]
RNG = np.random.default_rng(3)


def _unit(n: int, dims: int) -> np.ndarray:
    x = RNG.standard_normal((n, dims)).astype(np.float32)
    return x / np.linalg.norm(x, axis=1, keepdims=True)


def _top(scores: np.ndarray, k: int = sc.K) -> set[int]:
    return {int(i) for i in np.argsort(-scores, kind="stable")[:k]}


def test_the_int8_recall_is_the_int8_scans_top_10_against_the_float_scans() -> None:
    windows, questions = _unit(400, 96), _unit(30, 96)
    found = sc.measure(windows, questions, 64)
    docs, asked = unit_prefix(windows, 64), unit_prefix(questions, 64)
    scale = np.abs(docs).max(axis=1) / 127
    values = np.rint(docs / scale[:, None])
    expected = np.mean([len(_top(docs @ q) & _top(values @ q * scale)) / sc.K for q in asked])
    assert found["int8_recall_at_10"] == round(float(expected), 4)
    assert found["int8_recall_at_10"] >= 0.9


def test_codes_rescored_at_a_depth_past_the_corpus_keep_the_int8_top_10() -> None:
    found = sc.measure(_unit(150, 64), _unit(20, 64), 64)
    # Fewer windows than either depth: every window is rescored.
    assert found[f"codes_{sc.CANDIDATES}_recall_at_10"] == 1.0
    assert found[f"codes_{sc.NARROW}_recall_at_10"] == 1.0


def test_codes_rank_the_candidates_by_the_servers_code_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At a depth of 10 the candidates are the code score's top 10 alone, so the recall is
    their overlap with the int8 top 10."""
    monkeypatch.setattr(sc, "CANDIDATES", 10)
    windows, questions = _unit(300, 64), _unit(10, 64)
    found = sc.measure(windows, questions, 64)
    stored = [cv.int8_of(w) for w in unit_prefix(windows, 64)]
    values = np.stack([s.values for s in stored]).astype(np.float32)
    scales = np.array([s.scale for s in stored], dtype=np.float32)
    codes = np.array([cv.sign_code(s.values) for s in stored], dtype=np.uint64)
    expected = np.mean(
        [
            len(
                _top(cv.code_scores(codes, cv.query_levels(q)).astype(np.float64))
                & set(cv.exact_int8_top_k(q, values, scales, sc.K))
            )
            / sc.K
            for q in unit_prefix(questions, 64)
        ]
    )
    assert found["codes_10_recall_at_10"] == round(float(expected), 4)


@pytest.mark.parametrize(
    ("int8", "codes", "verdict"),
    [
        (0.991, 0.995, True),
        (0.986, 1.0, True),
        (0.999, 0.999, True),
        # A scan that keeps more of the float top 10 than the reference measured passes.
        (0.9995, 1.0, True),
        (1.0, 1.0, True),
        (0.985, 1.0, False),
        (0.993, 0.9949, False),
    ],
)
def test_the_gate_holds_int8_and_codes_to_their_floors(
    int8: float, codes: float, verdict: bool
) -> None:
    metrics = {"int8_recall_at_10": int8, f"codes_{sc.CANDIDATES}_recall_at_10": codes}
    assert sc.passed(metrics) is verdict


class _Embedder:
    """A served model of 8 dims whose vectors count a text's letters."""

    model_name = "acme-embed"
    dim = 8
    max_input_tokens = 512

    def count_tokens(self, text: str) -> int:
        return len(text.split())

    def _vector(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        for ch in text.lower():
            if ch.isalpha():
                vec[ord(ch) % self.dim] += 1.0
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
        return [x / norm for x in vec]

    async def embed(self, text: str) -> list[float]:
        return self._vector(text)

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]


def _beir(root: Path) -> Path:
    (root / "qrels").mkdir(parents=True)
    corpus = [
        {"_id": "d1", "title": "Refunds", "text": "Refunds take 14 days."},
        {"_id": "d2", "title": "", "text": "Regions eu and us."},
    ]
    (root / "corpus.jsonl").write_text("".join(json.dumps(r) + "\n" for r in corpus))
    queries = [{"_id": "q1", "text": "refund days"}, {"_id": "q2", "text": "regions"}]
    (root / "queries.jsonl").write_text("".join(json.dumps(q) + "\n" for q in queries))
    (root / "qrels" / "test.tsv").write_text("query-id\tcorpus-id\tscore\nq1\td1\t1\nq2\td2\t1\n")
    return root


def test_a_report_names_its_instrument_and_writes_its_verdict(tmp_path: Path) -> None:
    docs, queries, _ = bk.load(_beir(tmp_path / "toy"))
    found = sc.report(
        _Embedder(), docs, list(queries.values()), 8, tmp_path / "v", {"dataset": "toy"}
    )
    assert found["instrument"] == {
        "dataset": "toy",
        "embedding_model": "acme-embed",
        "embedding_dim": 8,
        "chunks": 2,
        "questions": 2,
    }
    assert found["params"] == {"dims": 8, "candidates": sc.CANDIDATES, "narrow": sc.NARROW}
    out = tmp_path / "toy.json"
    assert sc.finish(found, out) == (0 if found["passed"] else 1)
    assert json.loads(out.read_text()) == found


def test_a_fake_embedder_or_a_width_past_the_models_is_refused(tmp_path: Path) -> None:
    docs = [{"source_uri": "a.md", "title": "", "content": "refund days"}]
    fake = _Embedder()
    fake.model_name = "fake-ngram-8"
    with pytest.raises(SystemExit, match="fake"):
        sc.report(fake, docs, ["refund"], 4, tmp_path, {})
    for dims in (0, 9):
        with pytest.raises(SystemExit, match="dims"):
            sc.report(_Embedder(), docs, ["refund"], dims, tmp_path, {})


def test_a_sign_codes_run_keeps_its_vectors_and_writes_its_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    toy = _beir(tmp_path / "toy")
    out = tmp_path / "toy.json"
    monkeypatch.setattr(bk, "get_embedder", _Embedder)
    argv = ["prog", "--data", str(toy), "--sign-codes", "8", "--out", str(out)]
    monkeypatch.setattr("sys.argv", [*argv, "--vectors", str(tmp_path / "v")])
    code = bk.main()
    found = json.loads(out.read_text())
    assert code == (0 if found["passed"] else 1)
    assert found["instrument"]["dataset"] == "toy" and found["params"]["dims"] == 8
    assert len(list((tmp_path / "v").glob("*.npy"))) == 2


@pytest.mark.parametrize(
    ("flags", "said"),
    [
        (["--param", "rerank=off"], "--sign-codes asks no server, so --param would be ignored"),
        (["--op", "search.query"], "so --op would be ignored"),
        (["--setting", "search_fusion_rrf_k"], "so --setting would be ignored"),
        (["--phase", "search"], "so --phase would be ignored"),
        (["--namespace", "bench-kr-toy"], "so --namespace would be ignored"),
        (["--prefix-dims", "4"], "not allowed with argument"),
    ],
)
def test_a_sign_codes_run_refuses_a_server_runs_flags_and_the_prefix_mode(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    said: str,
) -> None:
    monkeypatch.setattr("sys.argv", ["prog", "--data", "toy", "--sign-codes", "4", *flags])
    with pytest.raises(SystemExit) as stopped:
        bk.main()
    assert stopped.value.code == 2
    assert said in capsys.readouterr().err


SETS = {
    "scifact": "SciFact",
    "nfcorpus": "NFCorpus",
    "arguana": "ArguAna",
    "fiqa": "FiQA",
    "scidocs": "SCIDOCS",
}


def _page_rows() -> set[tuple[str, ...]]:
    lines = (ROOT / "docs" / "benchmarks" / "results.md").read_text(encoding="utf-8").splitlines()
    return {
        tuple(cell.strip() for cell in line.strip().strip("|").split("|"))
        for line in lines
        if line.startswith("| ")
    }


def test_the_committed_reports_pass_and_give_the_published_table() -> None:
    rows = _page_rows()
    for name, label in SETS.items():
        path = ROOT / "bench" / "results" / f"sign_codes_{name}.json"
        found = json.loads(path.read_text(encoding="utf-8"))
        assert found["passed"] and sc.passed(found["metrics"]), name
        assert found["params"] == {"dims": 1024, "candidates": 1000, "narrow": 200}
        assert found["instrument"]["embedding_model"] == "text-embedding-3-large"
        assert found["instrument"]["dataset"] == name
        m = found["metrics"]
        expected = (
            label,
            f"{found['instrument']['questions']:,}",
            f"{found['instrument']['chunks']:,}",
            f"{m['int8_recall_at_10']:.4f}",
            f"{m['codes_1000_recall_at_10']:.4f}",
            f"{m['codes_200_recall_at_10']:.4f}",
        )
        assert expected in rows, expected
