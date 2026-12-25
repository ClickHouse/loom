"""bench/judge_calibration.py — probes of known truth, and no calibration file
when nothing was judged."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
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

    async def down(*a: object, **k: object) -> tuple[str, str]:
        raise httpx.ConnectError("judge unreachable")

    monkeypatch.setattr(jc, "judge_label", down)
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


def _lme(qid: str, qtype: str, answer: str) -> dict[str, object]:
    return {"question_id": qid, "question_type": qtype, "question": f"q {qid}?", "answer": answer}


_LME = [
    _lme("a1", "multi-session", "Paris"),
    _lme("a2", "multi-session", "a red bike"),
    _lme("a3", "multi-session", "three cats"),
    _lme("a4_abs", "multi-session", "You did not mention a dog."),
    _lme("b1", "knowledge-update", "Lisbon"),
    _lme("b2", "knowledge-update", "Berlin"),
    _lme("p1", "single-session-preference", "The user would prefer quiet places."),
]


def test_longmemeval_probes_wrong_from_same_type() -> None:
    probes = jc.build_lme_probes(_LME, 10, seed=7)
    assert probes == jc.build_lme_probes(_LME, 10, seed=7)
    by_id = {str(d["question_id"]): d for d in _LME}
    for p in probes:
        if p["truth"] == "WRONG":
            other = by_id[p["swapped_from"]]
            assert (
                other["question_type"] == p["category"] and other["question_id"] != p["question_id"]
            )
            assert p["generated"] == jc.POSITIVE_SHAPE.format(gold=other["answer"])


def test_longmemeval_abstention_probe_uses_template() -> None:
    probes = [p for p in jc.build_lme_probes(_LME, 10, seed=7) if p["question_id"] == "a4_abs"]
    right = next(p for p in probes if p["truth"] == "CORRECT")
    assert right["generated"] == jc.ABSTENTION_ANSWER and right["abstention"] is True


def test_longmemeval_abs_wrong_probe_is_not_an_abstention() -> None:
    wrong = [p for p in jc.build_lme_probes(_LME, 10, seed=7) if p["truth"] == "WRONG"]
    assert wrong and all(not p["swapped_from"].endswith("_abs") for p in wrong)


def test_longmemeval_probes_skip_preference() -> None:
    probes = jc.build_lme_probes(_LME, 10, seed=7)
    assert "single-session-preference" not in {p["category"] for p in probes}


def test_longmemeval_probes_stratified_by_type() -> None:
    data = [_lme(f"m{i}", "multi-session", f"answer m{i}") for i in range(30)]
    data += [_lme(f"k{i}", "knowledge-update", f"answer k{i}") for i in range(10)]
    probes = [p for p in jc.build_lme_probes(data, 8, seed=7) if p["truth"] == "CORRECT"]
    assert sorted(p["category"] for p in probes) == ["knowledge-update"] * 2 + ["multi-session"] * 6


def test_longmemeval_output_parses_as_calibration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bench import _gate

    data = tmp_path / "lme.json"
    data.write_text(json.dumps(_LME))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")

    async def judge(client, question, gold, answer, model, key, qtype, abstention, sink):  # type: ignore[no-untyped-def]
        sink["tin"] = sink.get("tin", 0) + 10
        sink["calls"] = sink.get("calls", 0) + 1
        right = answer == jc.ABSTENTION_ANSWER or gold in answer
        return ("CORRECT" if right else "WRONG"), "yes" if right else "no"

    from bench import longmemeval

    monkeypatch.setattr(longmemeval, "_llm_judge", judge)
    out = tmp_path / "cal.json"
    args = argparse.Namespace(
        harness="longmemeval",
        dataset=str(data),
        n=10,
        seed=7,
        judge_model="claude-sonnet-5-5",
        concurrency=2,
        out=str(out),
        probes_out="",
    )
    assert asyncio.run(jc.run(args)) == 0
    summary = json.loads(out.read_text())
    assert summary["harness"] == "longmemeval" and summary["tpr"] == 1.0 and summary["fpr"] == 0.0
    cal = _gate.parse_calibration(str(out))
    assert cal.youden == 1.0 and cal.n_pos == summary["n_pos"]


# ------------------------------------------------------------------ snapshot mode

FIXTURES = Path(__file__).resolve().parents[2] / "bench" / "fixtures" / "judge_trust"
FP = "jf1:9f5df3169a2302961b02c3cfb12d89b6"


def _snapshot(tmp_path: Path, *argv: str, labels: Path | None = None) -> tuple[int, Path]:
    out = tmp_path / "out" / "snapshot.json"
    code = jc.main(
        [
            "--mode",
            "snapshot",
            "--judgments",
            str(FIXTURES / "judgments.jsonl"),
            "--labels",
            str(labels or FIXTURES / "labels.jsonl"),
            "--out",
            str(out),
            *argv,
        ]
    )
    return code, out


def test_snapshot_mode_measures_the_judge_against_peoples_labels(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _snapshot(tmp_path, "--trust-thresholds", str(FIXTURES / "thresholds.json"))
    assert code == 0
    written = json.loads(out.read_text())
    golden = json.loads((FIXTURES / "snapshot.json").read_text())
    assert written["created_at"].endswith("Z")
    assert {**written, "created_at": ""} == {**golden, "created_at": ""}
    printed = capsys.readouterr().out
    assert printed.splitlines() == [
        "1 labelled answer has no judgment; it is not in the snapshot",
        f"trust snapshot {FP}: PASSING -> {out}",
    ]
    # No labeler reaches the snapshot or the output.
    labelers = {json.loads(line)["labeler"] for line in (FIXTURES / "labels.jsonl").open()}
    for text in (out.read_text(), printed):
        assert not any(labeler in text for labeler in labelers)
    # Thresholds the snapshot misses are named; the snapshot is still written.
    strict = tmp_path / "strict.json"
    strict.write_text('{"min_labels": 500, "cohorts": ["cohort-a", "cohort-c"]}')
    code, out = _snapshot(tmp_path, "--trust-thresholds", str(strict))
    assert code == 0 and out.exists()
    assert capsys.readouterr().out.splitlines()[-1] == (
        f"trust snapshot {FP}: FAILING — labels 129 < 500; cohort cohort-c: labels 0 < 20 -> {out}"
    )
    # --cohorts names the main cohorts the check reads, each name stripped.
    code, out = _snapshot(tmp_path, "--cohorts", "cohort-a, cohort-c,")
    assert capsys.readouterr().out.splitlines()[-1] == (
        f"trust snapshot {FP}: FAILING — cohort cohort-c: labels 0 < 20 -> {out}"
    )


def _label(answer: str, label: str, labeler: str, kind: str = "person") -> jc.HumanLabel:
    return jc.HumanLabel(answer, label, labeler, kind)


def test_the_people_majority_counts_each_persons_last_label_once() -> None:
    labels = [
        _label("a1", "correct", "p1"),
        _label("a1", "correct", "p2"),
        _label("a1", "wrong", "p3"),
        # partly correct votes WRONG; a judge's or an automation's label counts for nothing
        _label("a2", "partly_correct", "p1"),
        _label("a2", "wrong", "p2"),
        _label("a2", "correct", "judge-1", "judge"),
        _label("a2", "correct", "bot-1", "automation"),
        _label("a2", "correct", "bot-2", "automation"),
        # a tie has no majority
        _label("a3", "correct", "p1"),
        _label("a3", "wrong", "p2"),
        # the last label of a person stands; unsure withdraws the person's vote
        _label("a4", "wrong", "p1"),
        _label("a4", "correct", "p1"),
        _label("a5", "correct", "p1"),
        _label("a5", "wrong", "p2"),
        _label("a5", "unsure", "p2"),
        _label("a6", "unsure", "p1"),
        _label("a7", "correct", "judge-1", "judge"),
    ]
    assert jc.human_majority(labels) == {
        "a1": "CORRECT",
        "a2": "WRONG",
        "a4": "CORRECT",
        "a5": "CORRECT",
    }


def _write_judgments(path: Path, rows: list[dict[str, object]]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def _row(answer: str, *labels: str, judge: str = FP) -> dict[str, object]:
    return {
        "answer_id": answer,
        "item_id": "item-1",
        "cohort": "cohort-a",
        "judge": judge,
        "repeat_labels": list(labels),
        "usd": 0.001,
        "budget_usd": 0.002,
    }


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        (
            [
                _row("ans-001", "CORRECT", "CORRECT"),
                _row("ans-002", "WRONG", "WRONG", judge="jf1:" + "0" * 32),
            ],
            "judgments: rows name 2 judges",
        ),
        (
            [_row("ans-001", "CORRECT", "CORRECT"), _row("ans-001", "WRONG", "WRONG")],
            "answer ans-001 has 2 judgments rows; one per answer",
        ),
        (
            [_row("ans-001", "CORRECT")],
            "answer ans-001 has 1 judge run; self-agreement needs --repeats 2 or more",
        ),
        (
            [_row(f"ans-{n:03d}", "ERROR", "ERROR") for n in range(1, 3)]
            + [_row(f"ans-{n:03d}", "CORRECT", "CORRECT") for n in range(3, 20)],
            "broken 10.5% of labelled answers is above the failure limit 5%",
        ),
        ([_row("ans 001", "CORRECT", "CORRECT")], "judgments.jsonl:1: answer_id 'ans 001' is not"),
        ([_row("ans-001", "RIGHT", "RIGHT")], "judgments.jsonl:1: repeat_labels are not each one"),
        ([{**_row("ans-001", "CORRECT", "CORRECT"), "usd": -1}], "usd and budget_usd are not"),
        ([{**_row("ans-001", "CORRECT", "CORRECT"), "usd": math.inf}], "not finite amounts"),
        ([{**_row("ans-001", "CORRECT", "CORRECT"), "budget_usd": math.inf}], "not finite"),
        ([{**_row("ans-001", "CORRECT", "CORRECT"), "cohort": ""}], "cohort '' is not a cohort"),
        ([{**_row("ans-001", "CORRECT", "CORRECT"), "cohort": None}], "cohort None is not"),
        ([{"answer_id": "ans-001"}], "judgments.jsonl:1: 'repeat_labels'"),
        # Long cohort names push the snapshot past the size a gate reads.
        (
            [
                {**_row(f"ans-{n:03d}", "CORRECT", "CORRECT"), "cohort": f"{n:03d}" + "c" * 1000}
                for n in range(1, 20)
            ],
            "trust snapshot is 20,015 characters; at most 16,384",
        ),
    ],
)
def test_judgments_that_cannot_measure_the_judge_write_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], rows: list[dict[str, object]], message: str
) -> None:
    judgments = _write_judgments(tmp_path / "judgments.jsonl", rows)
    labels = tmp_path / "labels.jsonl"
    jc.write_labels(
        labels, [_label(f"ans-{n:03d}", "correct", p) for n in range(1, 20) for p in ("p1", "p2")]
    )
    out = tmp_path / "out" / "snapshot.json"
    argv = ["--mode", "snapshot", "--judgments", str(judgments), "--labels", str(labels)]
    assert jc.main([*argv, "--out", str(out)]) == 2
    assert not out.parent.exists()
    err = capsys.readouterr().err
    assert err.startswith("no trust snapshot: ") and message in err


def test_an_answer_whose_repeats_never_decided_is_undecided_not_broken(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Repeats that decided outvote the rest; with none, UNDECIDED outranks ERROR.
    assert jc.answer_label(("UNDECIDED", "WRONG")) == "WRONG"
    assert jc.answer_label(("CORRECT", "CORRECT", "UNDECIDED")) == "CORRECT"
    assert jc.answer_label(("UNDECIDED", "UNDECIDED")) == "UNDECIDED"
    assert jc.answer_label(("UNDECIDED", "ERROR")) == "UNDECIDED"
    assert jc.answer_label(("ERROR", "ERROR")) == "ERROR"
    rows = [_row(f"ans-{n:03d}", "CORRECT", "CORRECT") for n in range(1, 17)] + [
        _row("ans-017", "UNDECIDED", "UNDECIDED"),
        _row("ans-018", "UNDECIDED", "ERROR"),
        _row("ans-019", "UNDECIDED", "WRONG"),
        _row("ans-020", "ERROR", "ERROR"),
    ]
    judgments = _write_judgments(tmp_path / "judgments.jsonl", rows)
    labels = tmp_path / "labels.jsonl"
    jc.write_labels(
        labels,
        [
            _label(f"ans-{n:03d}", "correct" if n <= 17 else "wrong", p)
            for n in range(1, 21)
            for p in ("p1", "p2")
        ],
    )
    thresholds = tmp_path / "thresholds.json"
    thresholds.write_text('{"min_labels": 1, "min_per_cohort": 1, "self_agreement": 0.8}')
    out = tmp_path / "snapshot.json"
    argv = ["--mode", "snapshot", "--judgments", str(judgments), "--labels", str(labels)]
    assert jc.main([*argv, "--trust-thresholds", str(thresholds), "--out", str(out)]) == 0
    written = json.loads(out.read_text())
    # One broken answer of 20 is within the 5% limit; two of the 19 left are undecided,
    # and the undecided one people call WRONG is a wrong answer the judge did not catch.
    # Of the 19, the 16 CORRECT pairs and the UNDECIDED pair repeat one label.
    assert {k: written[k] for k in ("broken", "labels", "n_pos", "n_neg")} == {
        "broken": 1,
        "labels": 19,
        "n_pos": 16,
        "n_neg": 1,
    }
    assert (written["undecided_rate"], written["wrong_recall"]) == (0.1053, 0.5)
    assert (written["agreement"], written["self_agreement"]) == (1.0, 0.8947)
    assert capsys.readouterr().out.splitlines()[-1] == (
        f"trust snapshot {FP}: FAILING — wrong-answer recall 0.5 < 0.8; undecided 10.5% > 10% "
        f"-> {out}"
    )


def test_unreadable_labels_or_thresholds_write_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _snapshot(tmp_path, labels=tmp_path / "missing.jsonl")
    assert code == 2 and not out.exists()
    assert "no trust snapshot: " in capsys.readouterr().err
    bad = tmp_path / "thresholds.json"
    bad.write_text('{"min_lables": 1}')
    code, out = _snapshot(tmp_path, "--trust-thresholds", str(bad))
    assert code == 2 and not out.exists()
    assert "trust thresholds have an unknown key min_lables" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["--mode", "snapshot", "--labels", "l.jsonl", "--out", "o.json"],
        ["--mode", "snapshot", "--judgments", "j.jsonl", "--labels", "l.jsonl"],
        ["--mode", "snapshot", "--judgments", "j.jsonl", "--out", "o.json"],
        ["--mode", "snapshot", "--judgments", "j.jsonl", "--out", "o.json", "--labels", "l.jsonl"]
        + ["--labels-from", "loom"],
    ],
)
def test_snapshot_mode_needs_judgments_an_out_and_one_source_of_labels(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        jc.main(argv)
    assert stopped.value.code == 2


def test_snapshot_mode_reads_peoples_labels_from_loom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    labels = jc.read_labels(FIXTURES / "labels.jsonl")
    by_answer: dict[str, list[jc.HumanLabel]] = {}
    for label in labels:
        by_answer.setdefault(label.answer_id, []).append(label)

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/assistant.feedback.list"
        assert json.loads(request.content)["labeler_kind"] == "person"
        items = [
            {
                "run_id": answer_id,
                "labels": [
                    {"label": x.label, "labeler": x.labeler, "labeler_kind": x.labeler_kind}
                    for x in group
                ],
            }
            for answer_id, group in by_answer.items()
        ]
        return httpx.Response(200, json={"items": items, "next_cursor": ""})

    real = httpx.Client
    monkeypatch.setattr(
        jc.httpx, "Client", lambda *a, **k: real(*a, transport=httpx.MockTransport(answer), **k)
    )
    # The stored keys are pseudonymised once more on the way in; the majority is the same.
    monkeypatch.setenv("LOOM_BASE_URL", "http://loom.invalid")
    monkeypatch.setenv("LOOM_ORG", "acme")
    out = tmp_path / "snapshot.json"
    argv = ["--mode", "snapshot", "--judgments", str(FIXTURES / "judgments.jsonl")]
    argv += ["--labels-from", "loom", "--namespace", "support", "--out", str(out)]
    assert jc.main(argv) == 0
    golden = json.loads((FIXTURES / "snapshot.json").read_text())
    assert {**json.loads(out.read_text()), "created_at": ""} == {**golden, "created_at": ""}
    monkeypatch.delenv("LOOM_ORG")
    assert jc.main(argv) == 2
    assert "--labels-from loom needs LOOM_BASE_URL, LOOM_ORG and --namespace" in (
        capsys.readouterr().err
    )


def test_a_label_source_failure_is_refused_after_the_judgments_are_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[str] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(401, json={"error": "unauthorized"})

    real = httpx.Client
    monkeypatch.setattr(
        jc.httpx, "Client", lambda *a, **k: real(*a, transport=httpx.MockTransport(refuse), **k)
    )
    monkeypatch.setenv("LOOM_BASE_URL", "http://loom.invalid")
    monkeypatch.setenv("LOOM_ORG", "acme")
    out = tmp_path / "snapshot.json"
    argv = ["--mode", "snapshot", "--labels-from", "loom", "--namespace", "support"]
    argv += ["--out", str(out), "--judgments"]
    # A judgments file that cannot be read is refused before the server is called.
    assert jc.main([*argv, str(tmp_path / "missing.jsonl")]) == 2
    assert calls == [] and "missing.jsonl" in capsys.readouterr().err
    # A server that refuses the read is a refusal line, not a traceback.
    assert jc.main([*argv, str(FIXTURES / "judgments.jsonl")]) == 2
    assert calls == ["/v1/assistant.feedback.list"] and not out.exists()
    assert capsys.readouterr().err.startswith("no trust snapshot: 401 Unauthorized")
