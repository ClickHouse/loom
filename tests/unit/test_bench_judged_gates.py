"""Every gate a bench harness calls names the judge of its labels, and each judged harness
builds that judge from its own judge model, its compared arms and its dataset's gold."""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bench import beam, locomo_qa, longmemeval, route_replay
from bench._gate import GOLD_PROVENANCE
from bench.judge_configs import PINNED_PATH, fingerprint_of
from bench.vocabulary_delivery import agent as vocabulary_agent
from tests.unit.tracked_files import ROOT, tracked

GATES = frozenset({"paired_gate", "paired_score_gate", "gate_from_args"})
FP = "jf1:" + "a" * 32
OTHER = "jf1:" + "b" * 32


def test_every_gate_call_in_bench_names_its_judge() -> None:
    missing, calls = [], 0
    # Tracked files only, harnesses in packages too: bench/official/ and bench/out/ are
    # gitignored and may hold third-party code.
    for rel in tracked("bench"):
        if not rel.endswith(".py"):
            continue
        for node in ast.walk(ast.parse((ROOT / rel).read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            name = (
                f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            )
            if name not in GATES:
                continue
            calls += 1
            if not any(k.arg == "judge" for k in node.keywords):
                missing.append(f"{rel}:{node.lineno}")
    assert calls > 10  # the walk reaches the harnesses
    assert missing == [], "a gate call without judge= (None for fixed labels): " + ", ".join(
        missing
    )


def test_each_judged_dataset_declares_who_wrote_its_gold() -> None:
    assert locomo_qa.GOLD == vocabulary_agent.GOLD == "person_written"
    assert longmemeval.GOLD == beam.GOLD == "person_verified"
    assert {locomo_qa.GOLD, longmemeval.GOLD, beam.GOLD, vocabulary_agent.GOLD} <= GOLD_PROVENANCE
    # A model writes the replay's questions from sampled memories: no gold provenance.
    assert not hasattr(route_replay, "GOLD")


def test_a_locomo_run_stamps_its_judge_on_each_row() -> None:
    pinned = json.loads(PINNED_PATH.read_text())["judges"]["locomo_qa"]
    assert locomo_qa.run_fingerprint(pinned["models"][0]) == pinned["fingerprint"]
    assert locomo_qa.run_fingerprint("judge-x") == fingerprint_of("locomo_qa", models=("judge-x",))
    assert locomo_qa.run_fingerprint("judge-x") != pinned["fingerprint"]
    assert "judge" in locomo_qa.QuestionResult.__dataclass_fields__


def _locomo_rows(judge: str | None) -> list[dict[str, str]]:
    return [
        {
            "sample_id": "s",
            "question_index": str(i),
            "question": f"q{i}",
            "label": "CORRECT",
            "category_name": "multi_hop",
            "reader_model": "reader-1",
            "judge_model": "judge-1",
            **({} if judge is None else {"judge": judge}),
        }
        for i in range(20)
    ]


@pytest.mark.parametrize(
    ("a", "b", "message"),
    [
        (FP, OTHER, f"a.csv was judged by {FP} and b.csv by {OTHER}; compare results of one"),
        (FP, None, "b.csv: no judge fingerprint; re-judge it with this checkout"),
        (FP, "gpt-4.1", "b.csv: no judge fingerprint"),
    ],
)
def test_locomo_compare_refuses_results_of_two_judges(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    a: str,
    b: str | None,
    message: str,
) -> None:
    rows = {"a.csv": _locomo_rows(a), "b.csv": _locomo_rows(b)}
    monkeypatch.setattr(locomo_qa, "_load_rows", rows.__getitem__)
    assert locomo_qa.compare_command("a.csv", "b.csv", argparse.Namespace(gate=True)) == 2
    out, err = capsys.readouterr()
    assert err.startswith(message) and not out


def test_locomo_compare_of_one_judge_reads_its_trust(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rows = {"a.csv": _locomo_rows(FP), "b.csv": _locomo_rows(FP)}
    rows["b.csv"][0]["reader_model"] = "judge-1"
    monkeypatch.setattr(locomo_qa, "_load_rows", rows.__getitem__)
    assert locomo_qa.compare_command("a.csv", "b.csv", argparse.Namespace()) == 0
    printed = capsys.readouterr().out
    gate = json.loads(printed[printed.index("\n{\n") :])["gate"]
    assert (gate["verdict"], gate["statistical_verdict"], gate["judge"]) == (
        "advisory",
        "unresolved",
        FP,
    )
    # The judge model answered in one of the compared files.
    assert gate["trust"] == "circular judge: b.csv: judge-1"
    # A snapshot that is not readable stops the comparison before it runs.
    args = argparse.Namespace(trust_snapshot=str(tmp_path / "missing.json"))
    assert locomo_qa.compare_command("a.csv", "b.csv", args) == 2
    assert "cannot read the trust snapshot" in capsys.readouterr().err


def test_longmemeval_builds_one_judge_per_compared_arm() -> None:
    arms = [
        {"label": "base"},
        {"label": "same", "reader_model": "judge-1"},
        {"label": "ask", "answerer": "loom-ask", "reader_model": "judge-1"},
    ]
    args = argparse.Namespace()
    judges = longmemeval.arm_judges(
        args, arms, judge_model="judge-1", reader_model="reader-1", answerer="reader"
    )
    assert set(judges) == {"same", "ask"}
    assert judges["same"].circular == ("same: judge-1",)
    # memory.ask answers with the server's model, which the run does not name.
    assert judges["ask"].circular == ()
    expected = fingerprint_of("longmemeval", models=("judge-1",))
    assert {j.fingerprint for j in judges.values()} == {expected}
    assert {j.gold for j in judges.values()} == {"person_verified"}
    # No judge, or no arms to compare: no context.
    assert (
        longmemeval.arm_judges(args, arms, judge_model=None, reader_model="r", answerer="reader")
        == {}
    )
    assert (
        longmemeval.arm_judges(args, [], judge_model="judge-1", reader_model="r", answerer="reader")
        == {}
    )


def test_longmemeval_judged_labels_need_their_judge() -> None:
    rows = [
        longmemeval.ItemResult(
            question_id=f"q{i}",
            question_type="multi",
            question="?",
            gold_answer="x",
            top_k_excerpts=[],
            recalled=False,
            arm=arm,
            judge_label="CORRECT",
        )
        for arm in ("a", "b")
        for i in range(20)
    ]
    with pytest.raises(ValueError, match="judged labels with no judge context"):
        longmemeval.arm_summary(rows, judges={})


def test_route_replay_judges_each_arm_against_strong_and_reads_advisory() -> None:
    models = route_replay.arm_models("strong-1", "cheap-1", "mid-1")
    assert models["cascade_mid"] == ("cheap-1", "mid-1", "strong-1")
    assert route_replay.arm_models("s", "c")["mid"] == ()
    a = argparse.Namespace(judge="cheap-1")
    judges = route_replay.arm_judges(a, ["strong", "cheap", "cascade", "mid"], models)
    assert set(judges) == {"cheap", "cascade", "mid"}
    assert judges["cheap"].circular == ("cheap: cheap-1",)
    assert judges["cascade"].circular == ("cascade: cheap-1",)
    assert judges["mid"].circular == ()
    assert {j.gold for j in judges.values()} == {None}
    assert route_replay.arm_judges(argparse.Namespace(judge=""), ["strong", "cheap"], models) == {}


@pytest.mark.asyncio
async def test_route_replay_refuses_the_gate_flag_before_it_spends(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    ran: list[Any] = []

    async def run(*args: Any) -> list[Any]:
        ran.append(args)
        return []

    monkeypatch.setattr(route_replay, "_run_arm", run)
    monkeypatch.setattr(route_replay, "_load_frozen", lambda path, limit: [object()])
    out = tmp_path / "out.json"
    args = SimpleNamespace(
        frozen="f.jsonl",
        limit=0,
        arms="strong,cheap",
        judge="judge-1",
        strong="s",
        cheap="c",
        gate=True,
        out=str(out),
    )
    assert await route_replay.cmd_replay(args) == 2
    assert not ran and not out.exists()
    assert "--gate is refused" in capsys.readouterr().err
