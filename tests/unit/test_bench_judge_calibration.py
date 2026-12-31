"""bench/judge_calibration.py — probes of known truth, and no calibration file
when nothing was judged."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import judge_calibration as jc
from server.observability.judge_trust import fingerprint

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
LABELS = FIXTURES / "labels.jsonl"
SPEC = FIXTURES / "judge_spec.json"
SCORING = (
    Path(__file__).resolve().parents[2] / "bench" / "rubrics" / "claim_verifier" / "scoring.json"
)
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


def test_the_snapshot_labels_an_answer_by_the_majority_label_the_gate_scores(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The gate's majority label: UNDECIDED wins a tie it is in and outvotes ERROR, so the
    # mixed ans-019 is undecided, as the gate would leave it out, and not WRONG.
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
    # One broken answer of 20 is within the 5% limit; three of the 19 left are undecided,
    # and the two undecided ones people call WRONG are wrong answers the judge did not
    # catch. Of the 19, the 16 CORRECT pairs and the UNDECIDED pair repeat one label.
    assert {k: written[k] for k in ("broken", "labels", "n_pos", "n_neg")} == {
        "broken": 1,
        "labels": 19,
        "n_pos": 16,
        "n_neg": 0,
    }
    assert (written["undecided_rate"], written["wrong_recall"]) == (0.1579, 0.0)
    assert (written["agreement"], written["self_agreement"]) == (1.0, 0.8947)
    assert capsys.readouterr().out.splitlines()[-1] == (
        f"trust snapshot {FP}: FAILING — wrong-answer recall 0 < 0.8; undecided 15.8% > 10% "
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


@pytest.mark.parametrize(
    "page",
    [{"error": "x"}, [], {"items": [{"run_id": "a1"}], "next_cursor": ""}],
    ids=["error-object", "list", "item-without-labels"],
)
def test_a_label_page_of_another_shape_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    page: object,
) -> None:
    real = httpx.Client
    answer = httpx.MockTransport(lambda _: httpx.Response(200, json=page))
    monkeypatch.setattr(jc.httpx, "Client", lambda *a, **k: real(*a, transport=answer, **k))
    monkeypatch.setenv("LOOM_BASE_URL", "http://loom.invalid")
    monkeypatch.setenv("LOOM_ORG", "acme")
    out = tmp_path / "snapshot.json"
    argv = ["--mode", "snapshot", "--labels-from", "loom", "--namespace", "support"]
    argv += ["--out", str(out), "--judgments", str(FIXTURES / "judgments.jsonl")]
    assert jc.main(argv) == 2 and not out.exists()
    assert capsys.readouterr().err.startswith(
        "no trust snapshot: assistant.feedback.list answered a page with no labels to read"
    )


# ------------------------------------------------------------------ abstention thresholds


@pytest.mark.parametrize("n", [1, 5, 12, 30])
def test_the_binomial_cdf_is_the_direct_sum_and_grows_with_k(n: int) -> None:
    for p in (0.05, 0.1, 0.3):
        cdfs = [jc.binom_cdf(k, n, p) for k in range(n + 1)]
        for k, got in enumerate(cdfs):
            direct = sum(math.comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(k + 1))
            assert abs(got - direct) < 1e-12
        assert cdfs == sorted(cdfs) and cdfs[-1] == 1.0
    assert jc.binom_cdf(-1, n, 0.1) == 0.0


def _points(spec: list[tuple[float, int, int]]) -> list[tuple[float, bool]]:
    """(confidence, agreeing points, disagreeing points) as points."""
    return [(c, True) for c, ok, _ in spec for _ in range(ok)] + [
        (c, False) for c, _, bad in spec for _ in range(bad)
    ]


def test_the_threshold_walk_stops_at_the_first_threshold_it_cannot_accept() -> None:
    def choose(points: list[tuple[float, bool]], grid: tuple[float, ...] = jc.DEFAULT_GRID) -> Any:
        return jc.choose_threshold(points, alpha=0.1, delta=0.1, grid=grid, min_kept=30)

    # Disagreement falls as confidence rises: the answers at 0.85 and above keep the risk
    # under 0.1, and taking in the 0.7 ones breaks it, so 0.75 is the last accepted.
    assert choose(_points([(1.0, 40, 0), (0.85, 20, 1), (0.7, 10, 10), (0.55, 5, 15)])) == 0.75
    # Twenty points above 0.9 are too few: the walk stops at 0.9 and never reaches 0.85,
    # where sixty would pass.
    few = _points([(0.95, 20, 0), (0.85, 40, 0)])
    assert choose(few, (0.9, 0.85, 0.8)) is None
    assert choose(few, (0.85, 0.8)) == 0.8
    # A threshold that fails ends the walk, though a lower one would pass again.
    assert choose(_points([(1.0, 40, 0), (0.9, 5, 5), (0.8, 100, 0)])) == 0.95
    # The first threshold already fails.
    assert choose(_points([(1.0, 30, 10), (0.6, 30, 0)])) is None


def _in_holdout(answer_id: str, seed: int = 0, share: float = 0.5) -> bool:
    from bench import claim_verifier as cv

    return cv.Holdout(seed=seed, share=share).holds_out(answer_id)


def test_the_held_out_half_is_the_same_on_every_run_and_near_its_share() -> None:
    ids = [f"answer-{n:05d}" for n in range(10_000)]
    held = [_in_holdout(i) for i in ids]
    assert held == [_in_holdout(i) for i in ids]
    assert 0.48 < sum(held) / len(ids) < 0.52
    assert 0.18 < sum(_in_holdout(i, 3, 0.2) for i in ids) / len(ids) < 0.22
    assert held != [_in_holdout(i, 1) for i in ids]


HOLDOUT = {"seed": 0, "share": 0.5}


def _confidence_judge(
    tmp_path: Path, holdout: dict[str, float] | None = HOLDOUT
) -> tuple[Path, Path, Path]:
    """A spec with a second family, as the fixture's confidence run had, a scoring file
    with `holdout`, and that run's rows judged by them."""
    from bench import claim_verifier as cv

    spec = tmp_path / "spec.json"
    second = {"model": "gpt-4.1", "family": "family-b", "verifier_family": "family-a"}
    spec.write_text(json.dumps({**json.loads(SPEC.read_text()), "second_family": second}))
    scoring = tmp_path / "scoring.json"
    scoring.write_text(json.dumps({**json.loads(SCORING.read_text()), "holdout": holdout}))
    judge = fingerprint(cv.judge_config(cv.load_spec(spec), scoring)[0])
    rows = [json.loads(line) for line in (FIXTURES / "confidences.jsonl").read_text().splitlines()]
    return (
        spec,
        scoring,
        _write_judgments(tmp_path / "confidences.jsonl", [{**r, "judge": judge} for r in rows]),
    )


def _thresholds(
    tmp_path: Path,
    *argv: str,
    judgments: Path | None = None,
    holdout: dict[str, float] | None = HOLDOUT,
) -> tuple[int, Path]:
    spec, scoring, confidences = _confidence_judge(tmp_path, holdout)
    out = tmp_path / "chosen" / "scoring.json"
    code = jc.main(
        [
            "--mode",
            "thresholds",
            "--judgments",
            str(judgments or confidences),
            "--labels",
            str(FIXTURES / "labels.jsonl"),
            "--spec",
            str(spec),
            "--scoring",
            str(scoring),
            "--scoring-out",
            str(out),
            *argv,
        ]
    )
    return code, out


def test_thresholds_mode_writes_the_scoring_with_each_tiers_threshold(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = _thresholds(tmp_path, "--alpha", "0.1")
    assert code == 0
    chosen = json.loads(out.read_text())
    assert chosen["alpha"] == 0.1 and chosen["delta"] == 0.1
    assert chosen["abstain_thresholds"] == {"verifier": 0.7, "second_family": None}
    assert chosen["holdout"] == HOLDOUT
    assert chosen["checker"] == json.loads(SCORING.read_text())["checker"]
    printed = capsys.readouterr().out.splitlines()
    assert printed[0].startswith("verifier: threshold 0.7, ")
    assert printed[1].startswith("second_family: no threshold keeps the risk at most 0.1")
    assert printed[-1].startswith(f"new scoring: {out}; its bytes change the judge fingerprint")
    assert "claim_verifier.py run --held-out" in printed[-1]
    # Only the answers outside the held-out half chose them.
    held = sum(_in_holdout(a) for a in jc.human_majority(jc.read_labels(LABELS)))
    assert f"of {131 - held} answers kept" in printed[0]


def test_thresholds_mode_refuses_what_cannot_choose_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # No tier decides at so low a risk, and no checker would: exit 1.
    code, out = _thresholds(tmp_path, "--alpha", "0.001")
    assert code == 1 and not out.exists()
    assert "no tier decides at risk level 0.001" in capsys.readouterr().err
    # No risk level anywhere.
    code, out = _thresholds(tmp_path)
    assert code == 2 and not out.exists()
    assert "no risk level" in capsys.readouterr().err
    # Rows of a run without --record-confidence.
    code, out = _thresholds(tmp_path, "--alpha", "0.1", judgments=FIXTURES / "judgments.jsonl")
    assert code == 2 and not out.exists()
    # Rows of another judge than the one --spec and --scoring describe: its thresholds would
    # bound a judge that is not run.
    code, out = _thresholds(tmp_path, "--alpha", "0.1", judgments=FIXTURES / "confidences.jsonl")
    assert code == 2 and not out.exists()
    err = capsys.readouterr().err
    assert "the judgments were judged by jf1:5e5e" in err and "--spec and --scoring describe" in err
    # A scoring file with no held-out half: no answers are left to measure trust on.
    code, out = _thresholds(tmp_path, "--alpha", "0.1", holdout=None)
    assert code == 2 and not out.exists()
    assert "has no held-out half; set its holdout" in capsys.readouterr().err


_OPERATIVE = {"repeat": 0, "role": "operative"}
_VERIFIED = {"tier": "verifier", "outcome": "verified", "confidence": 1.0}


@pytest.mark.parametrize(
    "claim",
    [
        "a claim",
        {"role": "operative", "tier_outcomes": [_VERIFIED]},
        {**_OPERATIVE, "tier_outcomes": "verifier"},
        {**_OPERATIVE, "tier_outcomes": [{"outcome": "verified", "confidence": 1.0}]},
        {**_OPERATIVE, "tier_outcomes": [{"tier": "verifier", "outcome": "verified"}]},
        {**_OPERATIVE, "tier_outcomes": [{**_VERIFIED, "confidence": "high"}]},
    ],
)
def test_a_confidence_claim_it_cannot_read_refuses_before_choosing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], claim: object
) -> None:
    _, _, confidences = _confidence_judge(tmp_path)
    rows = [json.loads(line) for line in confidences.read_text().splitlines()]
    rows[3]["claims"] = [claim]
    bad = _write_judgments(tmp_path / "bad.jsonl", rows)
    code, out = _thresholds(tmp_path, "--alpha", "0.1", judgments=bad)
    assert code == 2 and not out.exists()
    assert capsys.readouterr().err.startswith(
        "no thresholds: bad.jsonl:4: a row has a string answer_id, its repeat_labels and its "
        "claims, each with its repeat, role and tier outcomes"
    )


def test_a_confidence_line_that_is_not_json_is_named_by_file_and_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, confidences = _confidence_judge(tmp_path)
    lines = confidences.read_text().splitlines()
    bad = tmp_path / "bad.jsonl"
    bad.write_text("\n".join([lines[0], "{not json", *lines[2:]]) + "\n")
    code, out = _thresholds(tmp_path, "--alpha", "0.1", judgments=bad)
    assert code == 2 and not out.exists()
    assert capsys.readouterr().err.startswith("no thresholds: bad.jsonl:2: ")


def test_an_answer_whose_first_repeat_erred_gives_no_point(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An answer cut at its budget holds only the claims decided before the cut: its one
    decided operative claim would read as the whole answer."""
    _, _, confidences = _confidence_judge(tmp_path)
    rows = [json.loads(line) for line in confidences.read_text().splitlines()]
    majority = jc.human_majority(jc.read_labels(LABELS))
    choosing = [r for r in rows if r["answer_id"] in majority and not _in_holdout(r["answer_id"])]
    choosing[0]["repeat_labels"] = ["ERROR"]
    choosing[0]["errors"] = [{"repeat": 0, "reason": "budget_cut", "detail": "item_budget"}]
    cut = _write_judgments(tmp_path / "cut.jsonl", rows)
    # One broken answer in the answers that choose is above a 1% failure limit.
    code, out = _thresholds(tmp_path, "--alpha", "0.1", "--failure-limit", "0.01", judgments=cut)
    assert code == 2 and not out.exists()
    assert "above the failure limit 1%; fix the judge run before choosing thresholds" in (
        capsys.readouterr().err
    )
    code, out = _thresholds(tmp_path, "--alpha", "0.1", judgments=cut)
    assert code == 0
    printed = capsys.readouterr().out.splitlines()
    assert f"of {len(choosing) - 1} answers kept" in printed[0]
    assert f"over {len(choosing) - 1} answers" in printed[1]


def _cascade_rows(tmp_path: Path, judge: str, *, grounding: bool) -> Path:
    """The fixture judgments as a cascade judge's rows: each answer's operative claims by
    tier, and on a full cascade the checker's agreement with the verifier."""
    rows = []
    for n, line in enumerate((FIXTURES / "judgments.jsonl").read_text().splitlines()):
        row = json.loads(line)
        row["judge"] = judge
        row["tiers"] = {
            "checker": n % 2,
            "verifier": 1,
            "second_family": 0,
            "undecided": int(n % 5 == 0),
        }
        row["checker_supported"] = n % 7 == 0
        row["grounding"] = {"checked": n % 2, "agreed": n % 2 * (n % 3 != 0)} if grounding else None
        rows.append(row)
    return _write_judgments(tmp_path / "cascade.jsonl", rows)


def _cascade_config(tmp_path: Path, *, checker: str = "") -> tuple[Path, Path, str]:
    from bench import claim_verifier as cv

    scoring = tmp_path / "scoring.json"
    scoring.write_text(
        json.dumps(
            {
                **json.loads(SCORING.read_text()),
                "alpha": 0.1,
                "abstain_thresholds": {"verifier": 0.7},
                "holdout": {"seed": 0, "share": 0.5},
            }
        )
    )
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({**json.loads(SPEC.read_text()), "grounding_checker": checker}))
    return spec, scoring, fingerprint(cv.judge_config(cv.load_spec(spec), scoring)[0])


def test_a_cascade_snapshot_reads_only_the_held_out_answers_and_its_coverage(
    tmp_path: Path,
) -> None:
    spec, scoring, judge = _cascade_config(tmp_path)
    judgments = _cascade_rows(tmp_path, judge, grounding=False)
    out = tmp_path / "snapshot.json"
    argv = ["--mode", "snapshot", "--judgments", str(judgments), "--labels", str(LABELS)]
    assert jc.main([*argv, "--out", str(out), "--spec", str(spec), "--scoring", str(scoring)]) == 0
    snapshot = json.loads(out.read_text())
    majority = jc.human_majority(jc.read_labels(LABELS))
    judged = {json.loads(line)["answer_id"] for line in judgments.read_text().splitlines()}
    held = {a for a in majority.keys() & judged if _in_holdout(a)}
    assert snapshot["labels"] + snapshot["broken"] == len(held) < len(majority.keys() & judged)
    assert snapshot["alpha"] == 0.1
    shares = dict(snapshot["coverage_by_tier"])
    assert list(shares) == ["checker", "verifier", "second_family", "undecided"]
    assert sum(shares.values()) == pytest.approx(1.0, abs=1e-3)
    assert snapshot["coverage"] == pytest.approx(1 - shares["undecided"], abs=1e-4)
    assert snapshot["grounding_agreement"] is None
    assert snapshot["grounding_human_agreement"] is None
    # Cascade rows without the configuration that says which answers measure trust.
    assert jc.main([*argv, "--out", str(tmp_path / "no.json")]) == 2
    assert not (tmp_path / "no.json").exists()


def test_a_judge_with_a_checker_is_measured_on_a_full_cascade(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec, scoring, judge = _cascade_config(tmp_path, checker="checker:example@1")
    argv = ["--mode", "snapshot", "--labels", str(LABELS), "--spec", str(spec)]
    argv += ["--scoring", str(scoring)]
    out = tmp_path / "snapshot.json"
    plain = _cascade_rows(tmp_path, judge, grounding=False)
    assert jc.main([*argv, "--judgments", str(plain), "--out", str(out)]) == 2
    assert not out.exists()
    assert "measure the snapshot on a --full-cascade run" in capsys.readouterr().err
    full = _cascade_rows(tmp_path, judge, grounding=True)
    assert jc.main([*argv, "--judgments", str(full), "--out", str(out)]) == 0
    snapshot = json.loads(out.read_text())
    assert 0 < snapshot["grounding_agreement"] < 1
    assert 0 <= snapshot["grounding_human_agreement"] <= 1
    # Rows of another configuration are refused.
    other = _cascade_rows(tmp_path, "jf1:" + "0" * 32, grounding=True)
    assert jc.main([*argv, "--judgments", str(other), "--out", str(tmp_path / "o.json")]) == 2
    assert "--spec and --scoring describe" in capsys.readouterr().err


# ------------------------------------------------------------- online-judge mode

PRICED = "gpt-4o-mini"
_SECRET = "acme-quartz"  # in every text a case carries; never in what the run writes


class _OnlineJudge:
    """The judge model's client: each call books a priced completion and answers every
    criterion of an answer `yes`, but `supported` of one saying WRONG (`no`), of one
    saying MAYBE (`unknown`) and of one saying PARTLY (`answers_question` `no`). The
    first call on an answer saying FLAKY fails."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.failed: set[str] = set()

    async def complete(self, system: str, user: str, **kw: Any) -> Any:
        from server.assistant.app import answer_judge as aj
        from server.observability import cost_accumulator

        self.calls.append((system, user, kw))
        await asyncio.sleep(0)  # a provider call yields to the other cases
        cost_accumulator.report_llm(PRICED, 1000, 20)
        if "FLAKY" in user and user not in self.failed:
            self.failed.add(user)
            raise RuntimeError("the provider did not answer")
        criterion = next(c for c in aj.CRITERIA if system == aj.judge_files().system_for(c))
        verdict = {
            ("supported", "WRONG"): "no",
            ("supported", "MAYBE"): "unknown",
            ("answers_question", "PARTLY"): "no",
        }
        said = next((v for (c, w), v in verdict.items() if c == criterion and w in user), "yes")
        return argparse.Namespace(text=json.dumps({"reason": _SECRET, "verdict": said}))


def _case(answer_id: str, answer: str, cohort: str = "cohort-a") -> dict[str, Any]:
    return {
        "answer_id": answer_id,
        "cohort": cohort,
        "question": f"What does the {_SECRET} runbook say?",
        "answer": f"{answer} per the {_SECRET} runbook.",
        "evidence": [f"The {_SECRET} runbook, section {answer_id}."],
    }


# The most one case can cost at the default budgets and repeats.
_ONE_CASE = jc.case_budget_usd(PRICED, max_input_tokens=32_000, max_output_tokens=400, repeats=2)


def _answers(path: Path, cases: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(c) + "\n" for c in cases))
    return path


@pytest.fixture
def online(monkeypatch: pytest.MonkeyPatch) -> _OnlineJudge:
    """The judge model's client, built only through the no-fallback factory, with its
    provider's key set."""
    judge = _OnlineJudge()
    built: list[str] = []

    def client_for(model: str) -> _OnlineJudge:
        built.append(model)
        return judge

    monkeypatch.setattr(jc, "get_llm_client_without_fallback", client_for)
    monkeypatch.setattr(jc, "provider_key_missing", lambda provider: False)
    return judge


def _online(answers: Path, *argv: str) -> int:
    return jc.main(
        ["--mode", "online-judge", "--answers", str(answers), "--judge-model", PRICED, *argv]
    )


def _judge_fp(max_input_tokens: int = 32_000, max_output_tokens: int = 400) -> str:
    from server.assistant.app import answer_judge as aj
    from server.observability.judge_trust import fingerprint

    return fingerprint(aj.config_for(PRICED, max_input_tokens, max_output_tokens))


def test_online_judge_is_dry_without_paid_and_prints_the_judge_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_client(model: str) -> Any:
        raise AssertionError("a dry run built a model client")

    monkeypatch.setattr(jc, "get_llm_client_without_fallback", no_client)
    answers = _answers(tmp_path / "answers.jsonl", [_case("ans-1", "Yes"), _case("ans-2", "No")])
    out = tmp_path / "judgments.jsonl"
    assert _online(answers, "--out", str(out)) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"judge {_judge_fp()}",
        f"online-judge: dry; 2 answers x 3 criteria x 2 repeats = 12 calls, at most "
        f"${2 * _ONE_CASE:,.2f}; add --paid --max-spend-usd USD to spend",
    ]
    assert not out.exists()
    # The budgets are the judge's: another one is another fingerprint.
    assert _online(answers, "--max-output-tokens", "300") == 0
    assert capsys.readouterr().out.splitlines()[0] == f"judge {_judge_fp(32_000, 300)}"


def test_online_judge_sends_the_servers_calls_and_maps_each_repeats_label(
    tmp_path: Path, online: _OnlineJudge, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.assistant.app import answer_judge as aj

    cases = [
        _case("ans-right", "RIGHT"),
        _case("ans-wrong", "WRONG"),
        _case("ans-partly", "PARTLY"),
        _case("ans-maybe", "MAYBE"),
        _case("ans-flaky", "FLAKY"),
        _case("ans-large", "LARGE " * 60_000),
    ]
    answers = _answers(tmp_path / "answers.jsonl", cases)
    out = tmp_path / "out" / "judgments.jsonl"
    assert _online(answers, "--paid", "--max-spend-usd", "5", "--out", str(out)) == 0
    rows = {r["answer_id"]: r for r in map(json.loads, out.read_text().splitlines())}
    assert {a: r["repeat_labels"] for a, r in rows.items()} == {
        "ans-right": ["CORRECT", "CORRECT"],
        "ans-wrong": ["WRONG", "WRONG"],
        "ans-partly": ["WRONG", "WRONG"],
        "ans-maybe": ["UNDECIDED", "UNDECIDED"],
        "ans-flaky": ["ERROR", "CORRECT"],
    }
    assert {r["judge"] for r in rows.values()} == {_judge_fp()}
    assert all(0 < r["usd"] <= r["budget_usd"] for r in rows.values())
    # Each call is the server worker's: a criterion's system text, the blind message, the
    # judge's output budget and a JSON reply.
    first = cases[0]
    user = aj.user_prompt(first["question"], first["answer"], first["evidence"])
    systems = [aj.judge_files().system_for(c) for c in aj.CRITERIA]
    assert [(s, u) for s, u, _ in online.calls if u == user] == [(s, user) for s in systems] * 2
    assert {json.dumps(kw, sort_keys=True) for _, _, kw in online.calls} == {
        json.dumps({"max_tokens": 400, "response_format": {"type": "json_object"}})
    }
    # The flaky case's first repeat ends at its failed call; the large case calls nothing.
    assert len(online.calls) == 4 * 2 * 3 + 1 + 3
    printed = capsys.readouterr()
    assert printed.out.splitlines()[-1].startswith(
        "online-judge: 5 answers judged, 1 over --max-input-tokens, 0 cut by the spend cap; $"
    )
    for text in (printed.out, printed.err, out.read_text()):
        assert _SECRET not in text


def test_a_run_its_cap_cannot_cover_judges_what_it_reserved(online: _OnlineJudge) -> None:
    from bench.agent_loop import SpendLedger

    ledger = SpendLedger(_ONE_CASE * 1.5)
    cases = [jc.AnswerCase(f"ans-{n}", "cohort-a", "Q", "RIGHT", ()) for n in range(3)]
    rows, too_large, cut = asyncio.run(
        jc.judge_answers(
            cases,
            model=PRICED,
            max_input_tokens=32_000,
            max_output_tokens=400,
            repeats=2,
            concurrency=1,
            ledger=ledger,
        )
    )
    assert ([r.answer_id for r in rows], too_large, cut) == (["ans-0"], 0, 2)
    assert 0 < ledger.spent <= _ONE_CASE and ledger.reserved == {}


@pytest.mark.parametrize(
    ("argv", "key_missing", "refusals"),
    [
        (["--paid"], False, ["--paid needs --max-spend-usd"]),
        (
            ["--paid", "--max-spend-usd", "0.01"],
            True,
            [
                f"the high estimate ${_ONE_CASE:,.2f} is above --max-spend-usd $0.01",
                f"model {PRICED} runs on openai and its API key is not set",
            ],
        ),
    ],
)
def test_online_judge_refuses_every_reason_before_any_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    key_missing: bool,
    refusals: list[str],
) -> None:
    def no_client(model: str) -> Any:
        raise AssertionError("a refused run built a model client")

    monkeypatch.setattr(jc, "get_llm_client_without_fallback", no_client)
    monkeypatch.setattr(jc, "provider_key_missing", lambda provider: key_missing)
    answers = _answers(tmp_path / "answers.jsonl", [_case("ans-1", "Yes")])
    out = tmp_path / "judgments.jsonl"
    assert _online(answers, *argv, "--out", str(out)) == 2
    assert capsys.readouterr().err.splitlines() == refusals
    assert not out.exists()
    # A model the price table lacks cannot be held to a cap, paid or not.
    unpriced = ["--mode", "online-judge", "--answers", str(answers), "--judge-model", "acme-1"]
    assert jc.main(unpriced) == 2
    assert "acme-1 has no price" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ('{"answer_id": "ans-1"}', "answers.jsonl:1: not an object of the keys"),
        (json.dumps({**_case("ans 1", "Yes")}), "answers.jsonl:1: answer_id 'ans 1' is not"),
        (json.dumps({**_case("ans-1", "Yes"), "cohort": " "}), "answers.jsonl:1: cohort is"),
        (json.dumps({**_case("ans-1", "Yes"), "evidence": [""]}), "evidence is not a list"),
        (json.dumps({**_case("ans-1", "Yes"), "evidence": "e"}), "evidence is not a list"),
        (json.dumps({**_case("ans-1", "Yes"), "evidence": ["e"] * 11}), "evidence has 11"),
        (json.dumps({**_case("ans-1", "Yes"), "evidence": ["e" * 601]}), "has 601 characters"),
        (json.dumps(_case("ans-1", "Yes")) + "\n" + json.dumps(_case("ans-1", "No")), ":2:"),
    ],
)
def test_an_answers_file_the_server_judge_could_not_see_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], line: str, message: str
) -> None:
    answers = tmp_path / "answers.jsonl"
    answers.write_text(line + "\n")
    assert _online(answers) == 2
    err = capsys.readouterr().err
    assert message in err and _SECRET not in err


def test_an_online_judgment_run_calibrates_the_server_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, online: _OnlineJudge
) -> None:
    """The bench's rows, turned into a snapshot against people's labels, make the server
    judge of that model and budgets ready."""
    from server.assistant.app import answer_judge as aj
    from server.settings import settings

    cases, labels = [], []
    for n in range(120):
        right = n % 2 == 0
        answer_id = f"ans-{n:03d}"
        cases.append(_case(answer_id, "RIGHT" if right else "WRONG", f"cohort-{'ab'[n % 4 // 2]}"))
        labels += [
            jc.HumanLabel(answer_id, "correct" if right else "wrong", p, "person")
            for p in ("p1", "p2")
        ]
    answers = _answers(tmp_path / "answers.jsonl", cases)
    judgments = tmp_path / "judgments.jsonl"
    argv = ["--repeats", "2", "--paid", "--max-spend-usd", "100", "--out", str(judgments)]
    assert _online(answers, *argv) == 0
    jc.write_labels(tmp_path / "labels.jsonl", labels)
    snapshot = tmp_path / "snapshot.json"
    assert (
        jc.main(
            ["--mode", "snapshot", "--judgments", str(judgments)]
            + ["--labels", str(tmp_path / "labels.jsonl"), "--out", str(snapshot)]
        )
        == 0
    )
    monkeypatch.setattr(settings, "assistant_provider", "fake")
    monkeypatch.setattr(settings, "assistant_model", "")
    monkeypatch.setattr(settings, "llm_max_tokens_overrides", "")
    monkeypatch.setattr(settings, "answer_judge_model", PRICED)
    monkeypatch.setattr(settings, "answer_judge_max_input_tokens", 32_000)
    monkeypatch.setattr(settings, "answer_judge_calibration", snapshot.read_text())
    monkeypatch.setattr(aj, "provider_key_missing", lambda provider: False)
    assert aj.readiness() == (True, "")
    assert json.loads(snapshot.read_text())["labels_by_cohort"] == [
        ["cohort-a", 60],
        ["cohort-b", 60],
    ]
