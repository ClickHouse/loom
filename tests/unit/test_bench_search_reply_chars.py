"""bench/search_reply_chars.py: what it counts and how it sums a call, with no server."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bench import search_reply_chars as src


def test_explanation_characters_are_counted_apart_from_the_hit():
    hits = [
        {"memory_key": "a", "explanation": "dense leg", "score_components": {"rank_score": 0.5}},
        {"memory_key": "b", "content_excerpt": "no ranking terms"},
        "not a hit",
    ]
    assert src.explain_chars(hits) == len('"dense leg"') + len('{"rank_score":0.5}')
    assert src.explain_chars([]) == 0
    assert src.chars({"a": "é"}) == len('{"a":"é"}')


def test_a_call_is_summed_as_its_median_and_p95():
    sizes = [(n * 100, n) for n in range(1, 21)]
    row = src.summary("after", "loom_search", sizes)
    assert row == {
        "build": "after",
        "call": "loom_search",
        "questions": 20,
        "median": 1050,
        "p95": 1900,
        "explain_median": 10,
        "explain_p95": 19,
    }
    assert src.summary("before", "loom_search", [])["median"] == 0


def test_each_question_reads_the_namespace_its_kept_run_wrote(tmp_path: Path):
    kept = tmp_path / "run.csv"
    kept.write_text("question_id,namespace,recall\nq1,lme-a,1\nq2,,0\nq3,lme-c,0\n")
    assert src.kept_namespaces(kept) == {"q1": "lme-a", "q3": "lme-c"}
    dataset = tmp_path / "dataset.json"
    dataset.write_text(json.dumps([{"question_id": "q2", "question": "unkept"}]))
    assert src.main(["--reuse-csv", str(kept), "--build", "x", "--dataset", str(dataset)]) == 2


def test_a_refusal_ends_the_run_with_its_code_and_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """A token minted for another namespace, or a server that refuses the run, ends it
    with the refusal's exit code and reason, not a traceback."""
    from bench.window_classes import Stop

    kept = tmp_path / "run.csv"
    kept.write_text("question_id,namespace\nq1,lme-a\n")
    dataset = tmp_path / "dataset.json"
    dataset.write_text(json.dumps([{"question_id": "q1", "question": "when"}]))

    async def refused(*_: object) -> None:
        raise Stop(3, "the token's home is lme-b, not lme-a")

    monkeypatch.setattr(src, "measure", refused)
    argv = ["--reuse-csv", str(kept), "--build", "x", "--dataset", str(dataset)]
    assert src.main(argv) == 3
    assert "the token's home is lme-b, not lme-a" in capsys.readouterr().err
