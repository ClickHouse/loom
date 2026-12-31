"""bench/retrieval_recall.py by query kind: the per-kind ratios, the kind a question may
name, the CSV's `kind` column, the per-kind recall floor and the hit ranks of both ops,
against a scripted server."""

from __future__ import annotations

import csv
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import retrieval_recall as rr
from bench.retrieval_recall import Row


def _row(kind: str, hit_rank: int | None, error: str = "") -> Row:
    return Row(query="q", gold_keys=["g"], hit_rank=hit_rank, error=error, kind=kind)


def test_kind_metrics_are_per_kind_ratios_over_the_scored_rows() -> None:
    rows = [
        _row("identifier", 1),
        _row("identifier", 2),
        _row("identifier", None),
        _row("identifier", None, error="timeout"),
        _row("paraphrase", 12),
        _row(rr.UNLABELLED, 1),
    ]
    by_kind = rr.kind_metrics(rows, top_k=10)
    assert list(by_kind) == ["identifier", "paraphrase", "unlabelled"]
    ident = by_kind["identifier"]
    assert (ident["n"], ident["errored"]) == (3, 1)
    assert ident["recall"] == pytest.approx(2 / 3)
    assert ident["mrr"] == pytest.approx((1 + 0.5) / 3)
    assert ident["rank_at_1"] == pytest.approx(1 / 3)
    # a gold key past k is no hit at k, though it still counts in MRR
    assert by_kind["paraphrase"]["recall"] == 0.0
    assert by_kind["paraphrase"]["mrr"] == pytest.approx(1 / 12)


def test_a_rate_limited_query_keeps_the_answer_and_trace_of_its_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits: list[float] = []
    monkeypatch.setattr("bench._http.time.sleep", waits.append)
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if len(sent) == 1:
            return httpx.Response(429, headers={"Retry-After": "2", "X-Trace-Id": "limited"})
        return httpx.Response(200, json={"results": []}, headers={"X-Trace-Id": "served"})

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        result = rr.search(client, "https://example.test", "viewer", {"query": "when"})
    assert result == ({"results": []}, "served")
    assert waits == [2.0]
    assert [r.url.path for r in sent] == ["/v1/memory.search"] * 2
    assert all(r.headers["Authorization"] == "Bearer viewer" for r in sent)
    assert all(json.loads(r.content) == {"query": "when"} for r in sent)


def test_memory_search_ranks_its_hits_in_order() -> None:
    memory = {"results": [{"memory_key": "a"}, {"memory_key": "g"}, {"memory_key": "g2"}]}
    row = rr.score_one(memory, ["g"])
    assert (row.returned, row.ranks, row.hit_rank) == (["a", "g", "g2"], [1, 2, 3], 2)
    assert row.keys_within(2) == ["a", "g"]


def test_search_query_ranks_each_section_apart() -> None:
    """A document first in the knowledge section ranks first, whatever the memory section
    served before it; a hit with neither a memory key nor an address is left out."""
    sections = {
        "memory": {"results": [{"memory_key": f"m{i}"} for i in range(1, 11)]},
        "knowledge": {"results": [{"source_uri": "doc://k1"}, {"source_uri": "doc://k2"}]},
        "coverage": {"complete": True},
        "applied": [],
        "live": {"results": [{"id": "x", "url": "https://example.com/x"}]},
    }
    row = rr.score_one(sections, ["doc://k1"], "search.query")
    assert row.returned == [*(f"m{i}" for i in range(1, 11)), "doc://k1", "doc://k2"]
    assert row.ranks == [*range(1, 11), 1, 2]
    assert (row.hit_rank, row.rr, row.found_by(1)) == (1, 1.0, True)
    assert row.keys_within(1) == ["m1", "doc://k1"]
    # gold keys in two sections rank at the better of their ranks
    assert rr.score_one(sections, ["m5", "doc://k2"], "search.query").hit_rank == 2


def _dataset(tmp_path: Path, questions: list[dict[str, Any]]) -> Path:
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps({"org": "acme", "namespace": "ns", "questions": questions}))
    return path


def _server(ranked: Mapping[str, list[str]], seen: list[str]) -> httpx.MockTransport:
    """Answers each query with its scripted keys, as memory.search or search.query does."""

    def handle(request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        seen.append(op)
        keys = ranked[json.loads(request.content)["query"]]
        if op == "memory.search":
            return httpx.Response(200, json={"results": [{"memory_key": k} for k in keys]})
        return httpx.Response(
            200, json={"knowledge": {"results": [{"source_uri": k} for k in keys]}}
        )

    return httpx.MockTransport(handle)


def _run(
    tmp_path: Path, questions: list[dict[str, Any]], ranked: Mapping[str, list[str]], *more: str
) -> tuple[int, list[str]]:
    seen: list[str] = []
    argv = [
        "--dataset",
        str(_dataset(tmp_path, questions)),
        "--token",
        "t",
        "--out",
        str(tmp_path / "out.csv"),
        *more,
    ]
    return rr.main(argv, transport=_server(ranked, seen)), seen


def test_a_kind_outside_the_four_exits_2_before_any_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    questions = [
        {"query": "a", "gold_keys": ["a"], "kind": "identifier"},
        {"query": "b", "gold_keys": ["b"], "kind": "lookup"},
    ]
    code, seen = _run(tmp_path, questions, {})
    assert (code, seen) == (2, [])
    assert (
        'question 2: kind "lookup" is not one of identifier, paraphrase, freshness, multi_hop'
        in capsys.readouterr().err
    )


def test_the_csv_names_each_query_kind(tmp_path: Path) -> None:
    questions = [
        {"query": "a", "gold_keys": ["a"], "kind": "freshness"},
        {"query": "b", "gold_keys": ["b"]},
    ]
    code, seen = _run(tmp_path, questions, {"a": ["a"], "b": ["x", "b"]}, "--op", "search.query")
    assert (code, seen) == (0, ["search.query", "search.query"])
    with (tmp_path / "out.csv").open() as fh:
        rows = list(csv.DictReader(fh))
    assert list(rows[0])[:2] == ["query", "kind"]
    assert [(r["kind"], r["hit_rank"]) for r in rows] == [("freshness", "1"), ("unlabelled", "2")]


def test_a_kind_floor_fails_below_it_and_without_a_scored_query(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    questions = [
        {"query": f"q{i}", "gold_keys": [f"g{i}"], "kind": "identifier"} for i in range(10)
    ]
    ranked = {f"q{i}": [f"g{i}"] for i in range(9)} | {"q9": ["other"]}
    code, _ = _run(tmp_path, questions, ranked, "--min-recall-kind", "identifier=1.0")
    printed = capsys.readouterr().out
    assert code == 1 and "FAIL recall@10 for identifier 0.900 < 1.0" in printed
    table = [line.split() for line in printed.splitlines()]
    assert ["kind", "n", "recall@10", "MRR", "first", "errored"] in table
    assert ["identifier", "10", "0.900", "0.900", "0.900", "0"] in table

    code, _ = _run(tmp_path, questions, ranked, "--min-recall-kind", "identifier=0.9")
    assert code == 0

    paraphrase = [{**q, "kind": "paraphrase"} for q in questions]
    code, _ = _run(tmp_path, paraphrase, ranked, "--min-recall-kind", "identifier=0.5")
    assert code == 1
    assert "FAIL no scored identifier query; a floor needs one" in capsys.readouterr().out


@pytest.mark.parametrize("spec", ["identifier", "lookup=0.5", "identifier=1.5", "identifier=x"])
def test_a_malformed_kind_floor_is_a_usage_error(tmp_path: Path, spec: str) -> None:
    with pytest.raises(SystemExit) as exit_:
        _run(tmp_path, [], {}, "--min-recall-kind", spec)
    assert exit_.value.code == 2
