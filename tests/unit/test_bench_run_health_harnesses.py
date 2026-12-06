"""Run-health receipts survive harness conversion and suppress invalid comparisons."""

from __future__ import annotations

import argparse
import json
from types import SimpleNamespace

import pytest

from bench import locomo_qa, longmemeval, membench, relied_on_sweep, route_replay


@pytest.mark.parametrize("failure", [{"error": "ingest failed"}, {"evidence_sessions": 0}])
def test_membench_retains_unusable_items(tmp_path, capsys, failure):
    rows = [{"qid": "q", "correct": False, "evidence_sessions": 1, **failure}]
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    a.write_text(json.dumps({"rows": rows}))
    b.write_text(json.dumps({"rows": [{"qid": "q", "correct": True, "evidence_sessions": 1}]}))
    out = tmp_path / "gate.json"
    membench.compare_command(argparse.Namespace(compare=[str(a), str(b)], out=str(out)))
    result = json.loads(out.read_text())
    assert result["verdict"] == "withheld" and result["excluded"] == 1
    assert result["health_a"]["broken"] == 1
    assert "delta" not in capsys.readouterr().out


def test_locomo_ingest_error_suppresses_outer_delta(monkeypatch, capsys):
    a = [{"sample_id": "s", "question_index": "0", "label": "WRONG", "ingest_errors": "1"}]
    b = [{**a[0], "label": "CORRECT", "ingest_errors": "0"}]
    monkeypatch.setattr(locomo_qa, "_load_rows", lambda path: a if path == "a" else b)
    locomo_qa.compare_command("a", "b", argparse.Namespace(gate=False))
    output = capsys.readouterr().out
    assert "WITHHELD" in output and '"excluded": 1' in output
    assert "delta" not in output and "accuracy_a" not in output


def test_longmemeval_wrong_failure_is_not_a_regression():
    def row(arm, label, rationale=""):
        return longmemeval.ItemResult(
            question_id="q",
            question_type="multi",
            question="?",
            gold_answer="x",
            top_k_excerpts=[],
            recalled=False,
            arm=arm,
            judge_label=label,
            judge_rationale=rationale,
        )

    report = longmemeval.arm_summary([row("a", "CORRECT"), row("b", "WRONG", "item error: ingest")])
    assert report[1]["gate"]["verdict"] == "withheld"
    assert report[1]["delta"] == "withheld"
    assert report[1]["gate"]["health_b"]["reasons"] == {"item_error": 1}


def test_retrieval_request_error_does_not_publish_delta(tmp_path, monkeypatch, capsys):
    from bench.retrieval_recall import Row

    dataset = tmp_path / "dataset.json"
    dataset.write_text(
        json.dumps(
            {"org": "o", "namespace": "n", "questions": [{"query": "q", "gold_keys": ["k"]}]}
        )
    )
    out = tmp_path / "out.json"

    def run_arm(client, **kwargs):
        row = Row(query="q", gold_keys=["k"])
        row.error = "request failed" if kwargs["arm"] else ""
        return relied_on_sweep.ArmScores(kwargs["arm"], [row])

    monkeypatch.setattr(relied_on_sweep, "run_arm", run_arm)
    relied_on_sweep.main(["--dataset", str(dataset), "--arms", '[{}, {"x": 1}]', "--out", str(out)])
    result = json.loads(out.read_text())["arms"][1]
    assert result["gate"]["verdict"] == "withheld"
    assert "vs_baseline" not in result
    assert "WITHHELD" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_capture_error_withholds_even_without_gate_flag(tmp_path, monkeypatch, capsys):
    fz = route_replay.Frozen(
        route_replay.Question(qid="q", query="?", org="o", namespace="n", reference="x"),
        {"results": [], "abstain_code": "capture_error"},
    )
    monkeypatch.setattr(route_replay, "_load_frozen", lambda *args: [fz])
    monkeypatch.setattr(route_replay, "_install_replay_patches", lambda: None)

    async def run(arm, frozen, args):
        return [route_replay.ArmResult(arm=arm, qid="q", verdict="wrong")]

    monkeypatch.setattr(route_replay, "_run_arm", run)
    out = tmp_path / "out.json"
    args = SimpleNamespace(
        frozen="fixture",
        limit=1,
        arms="strong,cheap",
        judge="",
        strong="s",
        cheap="c",
        top_k=1,
        out=str(out),
        gate=False,
    )
    await route_replay.cmd_replay(args)
    result = json.loads(out.read_text())["summary"]
    assert result["cheap_gate"]["verdict"] == "withheld"
    assert "arms" not in result and "cheap_vs_strong" not in result
    assert "WITHHELD" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_rejudge_keeps_capture_failure_withheld(tmp_path, monkeypatch, capsys):
    from dataclasses import asdict

    fz = route_replay.Frozen(
        route_replay.Question(qid="q", query="?", org="o", namespace="n", reference="x"),
        {"results": [], "abstain_code": "capture_error"},
    )
    monkeypatch.setattr(route_replay, "_load_frozen", lambda *args: [fz])

    async def judge(rows, by_qid, args):
        for r in rows:
            r.verdict = "correct"
        return 0.0

    monkeypatch.setattr(route_replay, "_judge", judge)
    path = tmp_path / "results.json"
    path.write_text(
        json.dumps(
            {
                "rows": {
                    arm: [asdict(route_replay.ArmResult(arm=arm, qid="q", verdict="wrong"))]
                    for arm in ("strong", "cheap")
                }
            }
        )
    )
    await route_replay.cmd_rejudge(
        SimpleNamespace(results=str(path), frozen="fixture", judge="fixture", out="")
    )
    result = json.loads(path.read_text())["summary"]
    assert result["cheap_gate"]["verdict"] == "withheld"
    assert "cheap_vs_strong" not in result
    assert "WITHHELD" in capsys.readouterr().out
