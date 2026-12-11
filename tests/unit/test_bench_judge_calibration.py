"""bench/judge_calibration.py — probes of known truth, and no calibration file
when nothing was judged."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import httpx
import pytest

from bench import judge_calibration as jc

_DATA = [
    {
        "sample_id": "c1",
        "qa": [
            {"question": "Where did she go?", "answer": "Paris", "category": 1},
            {"question": "What did he buy?", "answer": "a red bike", "category": 1},
            {"question": "adversarial", "category": 5},
        ],
    }
]


def test_probes_pair_each_gold_with_a_wrong_answer_from_its_category() -> None:
    probes = jc.build_probes(_DATA, 2, seed=7)
    assert probes == jc.build_probes(_DATA, 2, seed=7)
    assert {p["truth"] for p in probes} == {"CORRECT", "WRONG"}
    for p in probes:
        own = p["gold"] in p["generated"]
        assert own is (p["truth"] == "CORRECT")


def test_a_run_that_judged_nothing_writes_no_calibration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "locomo.json"
    data.write_text(json.dumps(_DATA))
    monkeypatch.setenv("OPENAI_API_KEY", "k")

    async def down(*a: object, **k: object) -> str:
        raise httpx.ConnectError("judge unreachable")

    monkeypatch.setattr(jc, "_chat", down)
    out = tmp_path / "cal.json"
    args = argparse.Namespace(
        dataset=str(data),
        n=2,
        seed=7,
        judge_model="j",
        concurrency=2,
        out=str(out),
        probes_out="",
    )
    assert asyncio.run(jc.run(args)) == 1
    assert not out.exists()


def test_challenge_errors_are_reported_separately(tmp_path, monkeypatch):
    dataset = tmp_path / "items.json"
    dataset.write_text(json.dumps(_DATA))
    monkeypatch.setenv("BENCH_OPENAI_API_KEY", "test")
    prompts = []

    async def reply(client, model, prompt, api_key, **kwargs):
        prompts.append(prompt)
        if "Joanna had mixed feelings" in prompt:
            return "unparseable"
        return '{"label":"CORRECT"}'

    monkeypatch.setattr(jc, "_chat", reply)
    args = argparse.Namespace(
        dataset=dataset,
        n=2,
        seed=7,
        judge_model="test",
        concurrency=1,
        out=tmp_path / "summary.json",
        probes_out=tmp_path / "probes.jsonl",
    )
    assert asyncio.run(jc.run(args)) == 0
    summary = json.loads(args.out.read_text())
    assert (summary["n_pos"], summary["n_neg"]) == (2, 2)
    cases = {
        p["case_type"]: p
        for line in args.probes_out.read_text().splitlines()
        if "case_type" in (p := json.loads(line))
    }
    assert {kind: p["truth"] for kind, p in cases.items()} == {
        "incomplete_list": "WRONG",
        "vague_topical": "WRONG",
        "contradiction": "WRONG",
        "complete_paraphrase": "CORRECT",
        "equivalent_date": "CORRECT",
        "wrong_date": "WRONG",
    }
    for kind, p in cases.items():
        counts = summary["challenge_by_type"][kind]
        assert counts == {
            "total": 1,
            "misclassified": int(p["truth"] == "WRONG" and kind != "vague_topical"),
            "errors": int(kind == "vague_topical"),
        }
        assert summary["judge_rubric"].format(**p) in prompts
