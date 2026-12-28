"""CH-free tests for bench/relied_on_sweep.py's pure core."""

from __future__ import annotations

import json
import sys
from functools import partial
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bench.relied_on_sweep import (
    ArmScores,
    cluster_keys,
    compare,
    compare_kinds,
    document_keys,
    elsewhere_labels,
    ips_recall,
    kinds_of,
    load_runs,
    main,
    per_question,
    questions_digest,
    run_arm,
    search_body,
)
from bench.retrieval_recall import Row, score_one


def _resp(keys: list[str]) -> dict:
    return {"results": [{"memory_key": k, "distance": 0.2, "source": "fact"} for k in keys]}


def _rows(ranked: list[list[str]], gold: list[str]) -> list[Row]:
    return [score_one(_resp(r), gold) for r in ranked]


def test_per_question_reads_rank_of_first_gold_key() -> None:
    rows = _rows([["a", "g"], ["g"], ["x", "y", "z"]], ["g"])
    rr, hit = per_question(rows, k=2)
    assert rr == [0.5, 1.0, 0.0] and hit == [1.0, 1.0, 0.0]


def test_compare_reports_a_paired_bound_that_moves_with_the_arm() -> None:
    gold = ["g"]
    base = ArmScores({}, _rows([["x", "g"]] * 30, gold))  # rr 0.5 everywhere
    better = ArmScores({"w": 1}, _rows([["g", "x"]] * 30, gold))  # rr 1.0 everywhere
    same = ArmScores({"w": 2}, _rows([["x", "g"]] * 30, gold))
    res = compare(base, better, k=1, clusters=None, resamples=500)
    assert res["mrr"].mean == 0.5 and res["mrr"].lb > 0 and res["hit@1"].wins == 30
    res2 = compare(base, same, k=1, clusters=None, resamples=500)
    assert res2["mrr"].mean == 0.0 and res2["mrr"].lb <= 0 <= res2["mrr"].ub


def test_compare_refuses_misaligned_arms() -> None:
    import pytest

    with pytest.raises(ValueError):
        compare(
            ArmScores({}, _rows([["g"]], ["g"])),
            ArmScores({}, _rows([["g"], ["g"]], ["g"])),
            k=1,
            clusters=None,
        )


def test_cluster_keys_prefer_a_cluster_field_then_the_trace_agent() -> None:
    qs = [
        {"cluster": "c1"},
        {"note": "relied-on 1 of 5 returned; agent=ask; ts=2026"},
        {"note": "agent=-"},
    ]
    assert cluster_keys(qs) == ["c1", "ask", "q2"]
    assert cluster_keys([{"note": "no agent here"}]) is None


def test_a_single_cluster_or_the_read_all_agent_is_no_cluster() -> None:
    # every question from agent "*" → None, so the bootstrap resamples questions
    assert cluster_keys([{"note": "agent=*"}] * 5) is None
    # one real cluster covering everything → None (a zero-width interval otherwise)
    assert cluster_keys([{"cluster": "only"}] * 5) is None


def test_ips_recall_weights_a_gold_key_by_the_inverse_of_its_shown_rank_propensity() -> None:
    prop = {"1": 0.6, "14": 0.3}
    gold = ["top", "deep"]
    shown = {"top": 1, "deep": 14}

    # the arm returns only the key the labeller showed at rank 1: weight 1/0.6 of 1/0.6 + 1/0.3
    def ips(keys: list[str]) -> float:
        return ips_recall(score_one(_resp(keys), gold), k=10, shown_ranks=shown, propensity=prop)

    only_top = ips(["top", "x"])
    assert round(only_top, 3) == round((1 / 0.6) / (1 / 0.6 + 1 / 0.3), 3)
    # returning the deep key instead is worth twice as much
    assert ips(["deep", "x"]) > only_top
    # both → 1.0; neither → 0.0; beyond k does not count
    assert ips(["deep", "top"]) == 1.0
    assert ips(["x"] * 10 + ["top"]) == 0.0
    # no propensity curve → plain gold recall
    plain = ips_recall(score_one(_resp(["top", "x"]), gold), k=10, shown_ranks=shown, propensity={})
    assert plain == 0.5


def test_compare_adds_the_ips_metric_only_when_the_dataset_carries_shown_ranks() -> None:
    gold = ["g", "h"]
    base = ArmScores({}, _rows([["g", "x"]] * 10, gold))
    other = ArmScores({"m": 1}, _rows([["h", "x"]] * 10, gold))
    qs = [{"gold_shown_ranks": {"g": 1, "h": 12}}] * 10
    prop = {"1": 0.6, "12": 0.3}
    res = compare(base, other, k=5, clusters=None, resamples=300, questions=qs, propensity=prop)
    assert "ips_recall@5" in res and res["ips_recall@5"].mean > 0  # surfacing the deep key wins
    assert "ips_recall@5" not in compare(base, other, k=5, clusters=None, resamples=300)


# ---------------------------------------------------------------- by query kind


def _kinds(rows: list[Row], kinds: list[str]) -> list[Row]:
    for row, kind in zip(rows, kinds, strict=True):
        row.kind = kind
    return rows


def test_a_kind_below_the_minimum_is_reported_not_compared() -> None:
    kinds = ["identifier"] * 30 + ["freshness"] * 12
    base = ArmScores({}, _kinds(_rows([["x", "g"]] * 42, ["g"]), kinds))
    other = ArmScores({"w": 1}, _kinds(_rows([["g"]] * 42, ["g"]), kinds))
    res = compare_kinds(
        base, other, kinds_of(base.rows), k=10, clusters=None, min_n=30, resamples=300
    )
    assert res["freshness"] == 12
    ident = res["identifier"]
    assert not isinstance(ident, int) and ident["mrr"].n == 30 and ident["mrr"].lb > 0


def _saved(
    path: Path, ranks: list[tuple[str, str, int | None]], gold: str = "g", **report: Any
) -> str:
    """A saved `--out` report whose baseline arm answered (query, kind, gold rank), each
    question with the one gold key `gold`, returned at that rank."""
    rows = [
        {
            "query": q,
            "kind": kind,
            "hit_rank": rank,
            "rr": 0.0,
            "returned": [f"{q}-other"] * (rank - 1) + [gold] if rank else [],
            "ranks": list(range(1, rank + 1)) if rank else [],
            "error": "",
        }
        for q, kind, rank in ranks
    ]
    digest = questions_digest(
        [{"query": q, "gold_keys": [gold], "kind": kind} for q, kind, _ in ranks]
    )
    body = {
        "dataset": "ds.json",
        "questions_sha256": digest,
        "top_k": 10,
        "op": "memory.search",
        "namespace_scope": "this",
        "n": len(rows),
        "arms": [{"arm": {}, "rows": rows}],
    }
    path.write_text(json.dumps(body | report))
    return str(path)


def _questions(kind: str, n: int, rank: int | None) -> list[tuple[str, str, int | None]]:
    return [(f"{kind}-{i}", kind, rank) for i in range(n)]


def test_compare_runs_gates_each_kind_beside_the_overall_bound(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A default that helps paraphrases and hurts identifiers fails on the identifier bound
    while the overall bound clears; a kind under the minimum is reported, not gated."""
    base = _saved(
        tmp_path / "base.json",
        _questions("identifier", 30, 1)
        + _questions("paraphrase", 90, 2)
        + _questions("freshness", 12, 1),
    )
    treat = _saved(
        tmp_path / "treat.json",
        _questions("identifier", 30, 2)
        + _questions("paraphrase", 90, 1)
        + _questions("freshness", 12, 2),
    )
    out = tmp_path / "out.json"
    argv = ["--compare-runs", base, treat, "--min-lb", "0", "--resamples", "500", "--out", str(out)]
    assert main(argv) == 1
    printed = capsys.readouterr().out
    assert "GATE: identifier MRR lower bound -0.500 <= 0.0" in printed
    assert "GATE: last arm" not in printed and "GATE: paraphrase" not in printed
    assert "freshness: n=12 below --min-kind-n; reported, not gated" in printed
    report = json.loads(out.read_text())
    # the saved rows carry their kind and returned keys with their ranks, and each arm its
    # scores by kind
    assert {r["kind"] for r in report["arms"][1]["rows"]} == {
        "identifier",
        "paraphrase",
        "freshness",
    }
    saved_row = report["arms"][1]["rows"][0]
    assert (saved_row["returned"], saved_row["ranks"]) == (["identifier-0-other", "g"], [1, 2])
    treated = report["arms"][1]["kinds"]
    assert treated["identifier"]["vs_baseline"]["mrr"]["lb"] == -0.5
    assert treated["freshness"] == {"n": 12, "mrr": 0.5, "hit@10": 1.0}
    # under a looser minimum the freshness kind is gated too
    assert main([*argv, "--min-kind-n", "10"]) == 1
    assert "GATE: freshness MRR lower bound -0.500 <= 0.0" in capsys.readouterr().out


def test_compare_runs_pairs_runs_by_their_questions_not_the_dataset_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ranks = _questions("identifier", 3, 1)
    base = _saved(tmp_path / "base.json", ranks)
    for name, other in {
        "reordered": _saved(tmp_path / "r.json", ranks[::-1]),
        "other gold keys": _saved(tmp_path / "g.json", ranks, gold="h"),
        "other kinds": _saved(tmp_path / "f.json", [(q, "paraphrase", r) for q, _, r in ranks]),
    }.items():
        assert main(["--compare-runs", base, other]) == 2, name
        assert "runs answered different questions; compare runs of one dataset" in (
            capsys.readouterr().err
        )
    assert main(["--compare-runs", base, _saved(tmp_path / "k.json", ranks, top_k=5)]) == 2
    assert "runs read --top-k 10 and 5; use one" in capsys.readouterr().err
    # search.query ranks each section apart: its ranks do not pair with memory.search's
    assert (
        main(["--compare-runs", base, _saved(tmp_path / "o.json", ranks, op="search.query")]) == 2
    )
    assert "runs read --op memory.search and search.query; use one" in capsys.readouterr().err
    scoped = _saved(tmp_path / "s.json", ranks, namespace_scope="all_mine")
    assert main(["--compare-runs", base, scoped]) == 2
    assert "runs read --namespace-scope this and all_mine; use one" in capsys.readouterr().err
    # the same questions read from another path pair
    moved = _saved(tmp_path / "m.json", ranks, dataset=str(tmp_path / "ds.json"))
    assert main(["--compare-runs", base, moved]) == 0


def test_compare_runs_names_what_a_report_does_not_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ranks = _questions("identifier", 3, 1)
    base = _saved(tmp_path / "base.json", ranks)
    bare = json.loads(Path(base).read_text())
    for key in ("questions_sha256", "op", "namespace_scope"):
        del bare[key]
    old = tmp_path / "old.json"
    old.write_text(json.dumps(bare))
    assert main(["--compare-runs", base, str(old)]) == 2
    assert capsys.readouterr().err == (
        f"--compare-runs: {old} records no questions_sha256, op, namespace_scope: sweep again "
        "with this checkout's --out to save a report that pairs\n"
    )


def test_compare_runs_refuses_a_report_whose_rows_keep_no_ranks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a report whose rows keep no ranks stops the comparison with a bare key
    name instead of the report that cannot pair and how to save one that can."""
    base = _saved(tmp_path / "base.json", _questions("identifier", 2, 1))
    bare = json.loads(Path(base).read_text())
    for row in bare["arms"][0]["rows"]:
        del row["ranks"]
    old = tmp_path / "old.json"
    old.write_text(json.dumps(bare))
    assert main(["--compare-runs", str(old), base]) == 2
    assert f"{old} records no ranks in its rows: sweep again" in capsys.readouterr().err


def test_a_saved_row_reads_back_with_the_rank_of_each_returned_key(tmp_path: Path) -> None:
    """Fails when a row read from a saved report keeps its returned keys without their
    ranks: the keys it returned within a rank could not be read from it."""
    saved = _saved(tmp_path / "base.json", _questions("identifier", 1, 3))
    _, (base, _) = load_runs(saved, saved)
    assert base.rows[0].keys_within(2) == ["identifier-0-other", "identifier-0-other"]


def test_a_live_sweep_saves_the_digest_of_its_questions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    questions = [{"query": "a", "gold_keys": ["a"], "kind": "identifier"}]
    dataset = tmp_path / "ds.json"
    dataset.write_text(json.dumps({"org": "acme", "namespace": "ns", "questions": questions}))
    out = tmp_path / "out.json"
    answer = httpx.MockTransport(
        lambda _: httpx.Response(200, json={"results": [{"memory_key": "a"}]})
    )
    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=answer))
    assert main(["--dataset", str(dataset), "--token", "t", "--out", str(out)]) == 0
    saved = json.loads(out.read_text())
    assert saved["questions_sha256"] == questions_digest(questions)
    assert (saved["op"], saved["namespace_scope"]) == ("memory.search", "this")


def test_a_live_arm_scores_each_question_with_its_kind() -> None:
    import httpx

    dataset = {
        "org": "acme",
        "namespace": "ns",
        "questions": [
            {"query": "a", "gold_keys": ["doc://a"], "kind": "identifier"},
            {"query": "b", "gold_keys": ["b"]},
        ],
    }
    sent: list[tuple[str, dict[str, Any]]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"knowledge": {"results": [{"source_uri": "doc://a"}]}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        scored = run_arm(
            client,
            base_url="http://loom.example.test",
            token="t",
            dataset=dataset,
            arm={},
            top_k=10,
            namespace_scope="this",
            op="search.query",
        )
    assert [(r.kind, r.hit_rank) for r in scored.rows] == [("identifier", 1), ("unlabelled", None)]
    assert {path for path, _ in sent} == {"/v1/search.query"}
    # search.query has no evaluation-read field, so none is sent
    assert all("auto_touch" not in body for _, body in sent)


class _Client:
    """Answers every search with `results` and keeps each request's path and body."""

    def __init__(self, results: list[dict]) -> None:
        self.results, self.posted = results, []

    def post(self, url: str, *, json: dict, headers: dict, timeout: float) -> object:
        self.posted.append((url, json))
        results = self.results

        class _Reply:
            status_code = 200
            headers: dict = {}

            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict:
                return {"results": results}

        return _Reply()


def test_a_document_sweep_searches_documents_and_keys_each_hit_by_its_uri() -> None:
    """Fails when a document arm posts to memory.search, sends memory-only fields, or
    scores a document's second passage as a rank of its own."""
    client = _Client(
        [
            {"source_uri": "runbooks/a.md", "chunk_idx": 0},
            {"source_uri": "runbooks/a.md", "chunk_idx": 1},
            {"source_uri": "runbooks/b.md", "chunk_idx": 0},
        ]
    )
    dataset = {
        "org": "acme",
        "namespace": "docs",
        "questions": [{"query": "q", "gold_keys": ["runbooks/b.md"]}],
    }
    arm = {"citation_prior": 0.5}
    scores = run_arm(
        client,
        base_url="http://loom.example.com/",
        token="",
        dataset=dataset,
        arm=arm,
        top_k=10,
        namespace_scope="this",
        op="knowledge.search",
    )
    [(url, body)] = client.posted
    assert url == "http://loom.example.com/v1/knowledge.search"
    assert body == {
        "org": "acme",
        "namespace": "docs",
        "query": "q",
        "top_k": 10,
        "namespace_scope": "this",
        "citation_prior": 0.5,
    }
    [row] = scores.rows
    assert (row.returned, row.hit_rank) == (["runbooks/a.md", "runbooks/b.md"], 2)


def test_the_gold_credited_elsewhere_is_scored_alone_on_its_questions() -> None:
    """Fails when a question with no gold credited elsewhere enters the comparison, a hit
    on gold only the asking run credited counts there, or a search.query hit is placed by
    its position in the answer instead of its rank in its section, as hit@k ranks it."""
    questions = [
        {"gold_keys": ["a.md", "b.md"], "gold_credited_elsewhere": ["b.md"]},
        {"gold_keys": ["c.md"], "gold_credited_elsewhere": []},
        {"gold_keys": ["d.md"], "gold_credited_elsewhere": ["d.md"]},
        {"gold_keys": ["e.md"], "gold_credited_elsewhere": ["e.md"]},
    ]
    sections = {
        "memory": {"results": [{"memory_key": "m1"}, {"memory_key": "m2"}]},
        "knowledge": {"results": [{"source_uri": "e.md"}]},
    }
    rows = [
        score_one(_resp(["a.md", "x.md"]), ["a.md", "b.md"]),
        score_one(_resp(["c.md"]), ["c.md"]),
        score_one(_resp(["x.md", "d.md"]), ["d.md"]),
        score_one(sections, ["e.md"], "search.query"),
    ]
    labels = elsewhere_labels(ArmScores({}, rows), questions, k=2)
    assert labels == {"0": ["WRONG"], "2": ["CORRECT"], "3": ["CORRECT"]}
    assert elsewhere_labels(ArmScores({}, rows), questions, k=1) == {
        "0": ["WRONG"],
        "2": ["WRONG"],
        "3": ["CORRECT"],
    }


def test_document_keys_keep_each_document_once_at_its_first_hit() -> None:
    resp = {
        "results": [
            {"source_uri": "b"},
            {"source_uri": ""},
            {"source_uri": "a"},
            {"source_uri": "b"},
        ]
    }
    assert [h["memory_key"] for h in document_keys(resp)["results"]] == ["b", "a"]


def test_a_memory_sweep_reads_every_agent_and_lets_the_arm_win() -> None:
    dataset = {"org": "acme", "namespace": "docs"}
    body = search_body(
        "memory.search", dataset, "q", {"top_k": 3}, top_k=10, namespace_scope="all_mine"
    )
    assert (body["agent"], body["top_k"], body["namespace_scope"]) == ("*", 3, "all_mine")
