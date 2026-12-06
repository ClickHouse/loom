"""Run-health receipts survive harness conversion and suppress invalid comparisons."""

from __future__ import annotations

import argparse
import json
import re
from types import SimpleNamespace

import pytest

from bench import locomo_qa, longmemeval, membench, relied_on_sweep, route_replay


def _membench_compare(tmp_path, rows_a, rows_b) -> dict:
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    a.write_text(json.dumps({"rows": rows_a}))
    b.write_text(json.dumps({"rows": rows_b}))
    out = tmp_path / "gate.json"
    membench.compare_command(argparse.Namespace(compare=[str(a), str(b)], out=str(out)))
    return json.loads(out.read_text())


def test_membench_retains_unusable_items(tmp_path, capsys):
    rows = [{"qid": "q", "correct": False, "evidence_sessions": 1, "error": "ingest failed"}]
    result = _membench_compare(
        tmp_path, rows, [{"qid": "q", "correct": True, "evidence_sessions": 1}]
    )
    assert result["verdict"] == "withheld" and result["excluded"] == 1
    assert result["health_a"]["broken"] == 1
    assert result["health_a"]["reasons"] == {"execution_error": 1}
    assert "delta" not in capsys.readouterr().out


def test_membench_item_with_no_annotated_evidence_is_a_usable_item(tmp_path):
    # `evidence_sessions` counts the evidence steps the dataset annotates for
    # the item: 0 is the same in both arms and says nothing of the run.
    rows = [
        {"qid": f"q{i}", "correct": i != 2, "evidence_sessions": 0 if i < 2 else 1}
        for i in range(20)
    ]
    result = _membench_compare(tmp_path, rows, rows)
    assert (result["verdict"], result["n"], result["excluded"]) == ("unresolved", 20, 0)
    assert result["health_a"]["reasons"] == result["health_b"]["reasons"] == {}


def test_locomo_ingest_error_suppresses_outer_delta(monkeypatch, capsys):
    a = [{"sample_id": "s", "question_index": "0", "label": "WRONG", "ingest_errors": "1"}]
    b = [{**a[0], "label": "CORRECT", "ingest_errors": "0"}]
    monkeypatch.setattr(locomo_qa, "_load_rows", lambda path: a if path == "a" else b)
    locomo_qa.compare_command("a", "b", argparse.Namespace(gate=False))
    output = capsys.readouterr().out
    assert "WITHHELD" in output and '"excluded": 1' in output
    assert "delta" not in output and "accuracy_a" not in output


def _locomo_rows(labels: list[str], ingest_errors: tuple[int, ...] = ()) -> list[dict[str, str]]:
    return [
        {
            "sample_id": "s",
            "question_index": str(i),
            "question": f"q{i}",
            "label": label,
            "category_name": "multi_hop",
            "ingest_errors": "1" if i in ingest_errors else "0",
        }
        for i, label in enumerate(labels)
    ]


def _locomo_compare(monkeypatch, capsys, a, b) -> tuple[dict, str]:
    monkeypatch.setattr(locomo_qa, "_load_rows", lambda path: a if path == "a" else b)
    locomo_qa.compare_command("a", "b", argparse.Namespace(gate=False))
    output = capsys.readouterr().out
    return json.loads(output[output.index("\n{\n") :]), output


def test_locomo_compare_within_the_failure_limit_keeps_its_report(monkeypatch, capsys):
    a = _locomo_rows(["CORRECT"] * 20)
    # Question 0 was answered from a conversation whose ingest failed, and is wrong.
    b = _locomo_rows(["WRONG"] * 5 + ["CORRECT"] * 15, ingest_errors=(0,))
    report, output = _locomo_compare(monkeypatch, capsys, a, b)
    gate = report["gate"]
    # One failed ingest in twenty is at the limit: published, and counted.
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("fail", 19, 1)
    assert "excluded=1" in output
    # The report reads the rows the gate paired.
    assert report["paired_questions"] == gate["n"]
    assert (report["accuracy_a"], report["accuracy_b"]) == (gate["accuracy_a"], gate["accuracy_b"])
    assert report["delta_pp"] == gate["delta_pp"] and report["down"] == gate["losses"] == 4
    assert report["a_right_b_wrong"] == [["s", str(i)] for i in range(1, 5)]
    assert report["by_category"]["multi_hop"]["n"] == 19

    # A failed judge call is an errored label: it leaves the report as it leaves the gate.
    b = _locomo_rows(["ERROR"] + ["CORRECT"] * 19)
    report, _ = _locomo_compare(monkeypatch, capsys, a, b)
    gate = report["gate"]
    assert (gate["n"], gate["excluded"]) == (19, 1)
    assert gate["health_b"]["reasons"] == {"all_repeats_errored": 1}
    assert (report["paired_questions"], report["delta_pp"], report["down"]) == (19, 0.0, 0)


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
    # The table shows no accuracy of either arm of the withheld pair.
    assert [r["judge"] for r in report] == ["withheld", "withheld"]
    assert "%" not in "\n".join(longmemeval.arm_table(report))


def _lme_row(arm, qid, label, rationale="", repeat_labels=""):
    return longmemeval.ItemResult(
        question_id=qid,
        question_type="multi",
        question="?",
        gold_answer="x",
        top_k_excerpts=[],
        recalled=False,
        arm=arm,
        judge_label=label,
        judge_rationale=rationale,
        repeat_labels=repeat_labels,
    )


def _lme_arm(arm, labels, failed=(), rationale="item error: ingest"):
    return [
        _lme_row(arm, f"q{i}", label, rationale if i in failed else "")
        for i, label in enumerate(labels)
    ]


def test_longmemeval_withheld_pair_leaves_a_healthy_pair_as_it_is():
    a = _lme_arm("a", ["CORRECT"] * 20)
    b = _lme_arm("b", ["WRONG"] * 2 + ["CORRECT"] * 18, failed=(0, 1))
    c = _lme_arm("c", ["WRONG"] * 4 + ["CORRECT"] * 16)
    healthy = longmemeval.arm_summary(a + c)
    assert [r["judge"] for r in healthy] == ["20/20 (100.0%)", "16/20 (80.0%)"]
    assert healthy[1]["delta"].startswith("-20.0pp [lb ") and "W0/T16/L4" in healthy[1]["delta"]
    report = longmemeval.arm_summary(a + b + c)
    assert report[1]["gate"]["verdict"] == "withheld"
    assert (report[1]["judge"], report[1]["delta"]) == ("withheld", "withheld")
    # The healthy pair and the baseline read as they do without the withheld arm.
    assert report[0] == healthy[0] and report[2] == healthy[1]


def test_longmemeval_published_pair_reads_the_items_the_gate_paired():
    a = _lme_arm("a", ["CORRECT"] * 20)
    b = _lme_arm("b", ["WRONG"] * 3 + ["CORRECT"] * 17, failed=(0,))
    report = longmemeval.arm_summary(a + b)
    gate = report[1]["gate"]
    # One errored item in twenty is at the limit: published, and counted.
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("fail", 19, 1)
    assert report[1]["judge"] == "17/19 (89.5%)"
    assert report[1]["delta"].startswith("-10.5pp [lb ") and "W0/T17/L2" in report[1]["delta"]
    assert "excluded=1" in "\n".join(longmemeval.arm_table(report))
    # The baseline reads its own usable items: none of its items errored.
    assert report[0]["judge"] == "20/20 (100.0%)"
    # An item that raised is one error row in every arm, and leaves every cell.
    a = _lme_arm("a", ["WRONG"] + ["CORRECT"] * 19, failed=(0,))
    report = longmemeval.arm_summary(a + b)
    assert [r["judge"] for r in report] == ["19/19 (100.0%)", "17/19 (89.5%)"]


def test_longmemeval_failed_judge_call_is_a_broken_run_of_its_arm():
    a = _lme_arm("a", ["CORRECT"] * 20)
    # Four answers the judge call failed on are labelled WRONG and say why.
    b = _lme_arm("b", ["WRONG"] * 4 + ["CORRECT"] * 16, (0, 1, 2, 3), "judge error: 503")
    allowed = longmemeval.arm_summary(a + b, gate_args=argparse.Namespace(gate_failure_limit=0.2))
    gate = allowed[1]["gate"]
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("unresolved", 16, 4)
    assert gate["delta_pp"] == 0.0 and gate["health_b"]["reasons"] == {"judge_error": 4}
    assert allowed[1]["judge"] == "16/16 (100.0%)"
    default = longmemeval.arm_summary(a + b)
    assert default[1]["gate"]["verdict"] == "withheld" and default[1]["delta"] == "withheld"
    # A repeated item is read by its labels: its first run's rationale is no receipt.
    b[0] = _lme_row("b", "q0", "CORRECT", "judge error: 503", repeat_labels="WRONG|CORRECT|CORRECT")
    repeated = longmemeval.arm_summary(a + b, gate_args=argparse.Namespace(gate_failure_limit=0.2))
    assert (repeated[1]["gate"]["n"], repeated[1]["gate"]["excluded"]) == (17, 3)


def test_longmemeval_unjudged_arms_have_no_gate():
    # Judging is off: no row has a label, an item that raised included.
    a = _lme_arm("a", [None] * 20, failed=(0,))
    b = _lme_arm("b", [None] * 20, failed=(0,))
    report = longmemeval.arm_summary(a + b)
    assert "gate" not in report[1] and "gate_lines" not in report[1]
    assert [(r["judge"], r["delta"]) for r in report] == [("—", ""), ("—", "")]
    assert report[1]["not_judged"] == 20
    table = "\n".join(longmemeval.arm_table(report))
    assert "withheld" not in table.lower() and "VERDICT" not in table
    assert "not judged: 20 item(s)" in table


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


def _sweep(tmp_path, monkeypatch, capsys, arms, *flags):
    """A sweep whose arm i gets `arms[i][j]` for question j: hit, miss or error.
    Returns (exit code, the written report, the printed output)."""
    from bench.retrieval_recall import Row

    questions = [{"query": f"q{j}", "gold_keys": ["k"]} for j in range(len(arms[0]))]
    dataset = tmp_path / "dataset.json"
    dataset.write_text(json.dumps({"org": "o", "namespace": "n", "questions": questions}))
    out = tmp_path / "out.json"

    def run_arm(client, **kwargs):
        rows = []
        for j, outcome in enumerate(arms[kwargs["arm"]["i"]]):
            row = Row(query=f"q{j}", gold_keys=["k"], hit_rank=1 if outcome == "hit" else None)
            row.error = "request failed" if outcome == "error" else ""
            rows.append(row)
        return relied_on_sweep.ArmScores(kwargs["arm"], rows)

    monkeypatch.setattr(relied_on_sweep, "run_arm", run_arm)
    spec = json.dumps([{"i": i} for i in range(len(arms))])
    code = relied_on_sweep.main(
        ["--dataset", str(dataset), "--arms", spec, "--out", str(out), *flags]
    )
    return code, json.loads(out.read_text()), capsys.readouterr().out


def test_sweep_withheld_pair_shows_no_score_of_either_arm(tmp_path, monkeypatch, capsys):
    # Two failed requests in twenty are above the limit.
    arms = [["hit"] * 20, ["error"] * 2 + ["hit"] * 18]
    code, report, printed = _sweep(tmp_path, monkeypatch, capsys, arms, "--min-lb", "-1")
    assert report["arms"][1]["gate"]["verdict"] == "withheld"
    for entry in report["arms"]:
        assert not {"mrr", "hit@10", "vs_baseline"} & set(entry)
        assert len(entry["rows"]) == 20
    assert not re.search(r"(MRR|hit@10) \d", printed)
    assert "errors 2" in printed and "scores withheld" in printed
    # The exit code of --min-lb stays, and the line says why there is no bound.
    assert code == 1 and "None" not in printed
    assert "GATE: the last arm's comparison was withheld" in printed


def test_sweep_scores_no_errored_request_as_a_miss(tmp_path, monkeypatch, capsys):
    # One failed request in twenty is at the limit: published, and counted.
    arms = [["error"] + ["hit"] * 19, ["hit"] * 15 + ["miss"] * 4 + ["error"]]
    code, report, printed = _sweep(tmp_path, monkeypatch, capsys, arms, "--min-lb", "-1")
    baseline, arm = report["arms"]
    gate = arm["gate"]
    assert (gate["n"], gate["excluded"], gate["losses"]) == (18, 2, 4)
    # The arm's scores read the 18 questions the gate paired: 14 hits.
    assert arm["mrr"] == arm["hit@10"] == round(14 / 18, 4)
    assert arm["vs_baseline"]["hit@10"]["losses"] == 4
    assert arm["vs_baseline"]["mrr"]["mean"] == pytest.approx(-4 / 18)
    # The baseline's scores read the 19 requests it answered.
    assert baseline["mrr"] == baseline["hit@10"] == 1.0
    assert f"MRR {14 / 18:.3f}" in printed and "MRR 1.000" in printed
    assert "excluded=2" in printed
    assert code == 0 and "GATE" not in printed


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

    async def judge(rows, by_qid, args):
        return 0.0

    monkeypatch.setattr(route_replay, "_judge", judge)
    out = tmp_path / "out.json"
    args = SimpleNamespace(
        frozen="fixture",
        limit=1,
        arms="strong,cheap",
        judge="fixture",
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
    # The same replay with judging off is not a judged comparison: its cost and
    # latency report is printed and written, and no gate runs.
    args.judge = ""
    await route_replay.cmd_replay(args)
    result = json.loads(out.read_text())["summary"]
    assert set(result) == {"arms", "config"} and result["arms"]["cheap"]["n"] == 1
    printed = capsys.readouterr().out
    assert "route_replay summary" in printed and "WITHHELD" not in printed
    assert "not judged: 1 of 1 question(s) (judging is off)" in printed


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


def _replay_rows(arm: str, verdicts: dict[str, str], cost: float) -> list[route_replay.ArmResult]:
    return [
        route_replay.ArmResult(arm=arm, qid=qid, verdict=verdict, cost_usd=cost, latency_ms=100)
        for qid, verdict in verdicts.items()
    ]


def _replay_frozen(
    qids: list[str], *, no_reference: tuple[str, ...] = (), capture_error: tuple[str, ...] = ()
) -> list[route_replay.Frozen]:
    return [
        route_replay.Frozen(
            route_replay.Question(
                qid=qid,
                query="?",
                org="o",
                namespace="n",
                reference="" if qid in no_reference else "x",
            ),
            {"results": [], "abstain_code": "capture_error" if qid in capture_error else ""},
        )
        for qid in qids
    ]


_QIDS = [f"q{i:02d}" for i in range(20)]


def test_unjudged_replay_keeps_its_report_and_has_no_gate(capsys):
    results = {
        "strong": _replay_rows("strong", dict.fromkeys(_QIDS, ""), 0.04),
        "cheap": _replay_rows("cheap", dict.fromkeys(_QIDS, ""), 0.01),
    }
    summary = route_replay.validated_summary(
        results, _replay_frozen(_QIDS), argparse.Namespace(judge="")
    )
    assert summary == route_replay.summarize(results)
    assert not [key for key in summary if key.endswith("_gate")]
    assert summary["arms"]["cheap"]["cost_usd"] == 0.2
    assert summary["arms"]["cheap"]["latency_p50_ms"] == 100
    assert summary["cheap_vs_strong"]["cost_saved_pct"] == 75.0
    assert summary["cheap_vs_strong"]["accuracy_delta_pp"] is None
    printed = capsys.readouterr().out
    assert "WITHHELD" not in printed and "gate" not in printed
    assert "not judged: 20 of 20 question(s) (judging is off)" in printed


def test_a_question_with_no_reference_is_no_item_of_the_replay_gate(capsys):
    verdicts = {**dict.fromkeys(_QIDS[:10], "correct"), "q07": ""}
    results = {
        "strong": _replay_rows("strong", verdicts, 0.04),
        "cheap": _replay_rows("cheap", verdicts, 0.01),
    }
    summary = route_replay.validated_summary(
        results,
        _replay_frozen(_QIDS[:10], no_reference=("q07",)),
        argparse.Namespace(judge="fixture"),
    )
    gate = summary["cheap_gate"]
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("unresolved", 9, 0)
    assert gate["health_a"]["expected"] == gate["health_b"]["expected"] == 9
    # The unjudged ask keeps its cost and latency in the table.
    assert summary["arms"]["cheap"]["n"] == 10 and summary["arms"]["cheap"]["graded"] == 9
    assert "excluded_qids" not in summary
    printed = capsys.readouterr().out
    assert "not judged: 1 of 10 question(s) (no reference): q07" in printed
    assert "WITHHELD" not in printed


def test_replay_within_the_failure_limit_keeps_its_report_over_the_rows_left(capsys):
    strong = {**dict.fromkeys(_QIDS, "correct"), "q00": "abstained"}
    cheap = {**strong, **dict.fromkeys(_QIDS[1:5], "wrong")}
    results = {
        "strong": _replay_rows("strong", strong, 0.04),
        "cheap": _replay_rows("cheap", cheap, 0.01),
    }
    frozen = _replay_frozen(_QIDS, capture_error=("q00",))
    summary = route_replay.validated_summary(results, frozen, argparse.Namespace(judge="fixture"))
    gate = summary["cheap_gate"]
    # One capture error in twenty is at the limit: published, and counted.
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("fail", 19, 1)
    assert gate["health_b"]["reasons"] == {"capture_error": 1}
    assert summary["excluded_qids"] == ["q00"]
    # The report reads the rows the gate paired.
    assert summary["arms"]["strong"]["n"] == summary["arms"]["cheap"]["n"] == gate["n"]
    assert summary["arms"]["cheap"]["abstained"] == 0
    assert summary["arms"]["cheap"]["accuracy"] == round(gate["accuracy_b"], 3)
    versus = summary["cheap_vs_strong"]
    assert sum(versus["accuracy_wtl"]) == gate["n"] and versus["accuracy_wtl"][2] == gate["losses"]
    assert versus["cost_saved_pct"] == 75.0
    printed = capsys.readouterr().out
    assert "excluded=1" in printed
    assert "excluded from every table: 1 question(s) a comparison left out: q00" in printed

    # A question one pair left out leaves every arm's table.
    results["cascade"] = _replay_rows("cascade", {**strong, "q05": "error"}, 0.02)
    summary = route_replay.validated_summary(
        results, frozen, argparse.Namespace(judge="fixture", gate_failure_limit=0.1)
    )
    assert (summary["cheap_gate"]["n"], summary["cascade_gate"]["n"]) == (19, 18)
    assert summary["excluded_qids"] == ["q00", "q05"]
    assert {arm: v["n"] for arm, v in summary["arms"].items()} == dict.fromkeys(results, 18)
    # At the default limit the cascade pair is withheld, and no report is published.
    summary = route_replay.validated_summary(results, frozen, argparse.Namespace(judge="fixture"))
    assert set(summary) == {"cheap_gate", "cascade_gate"}
    assert summary["cascade_gate"]["verdict"] == "withheld"
