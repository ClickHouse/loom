"""bench/pi_llm.py — the generated corpus, its questions and scorer, the paired
gate over one-fact and two-fact questions, and the offline dry run."""

from __future__ import annotations

import asyncio
import inspect
import itertools
import json
import os
import random
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import bench_namespaces, pi_llm, supersession_audit
from bench._gate import DEFAULT_BAND_PP, gate_from_args
from bench.bootstrap import paired_bootstrap
from bench.quality import run_metadata
from server.memory.app.ask.question_shapes import is_chain_question, looks_temporal
from server.memory.app.ask.rendering import evidence_order

ROOT = Path(__file__).resolve().parents[2]
EPISODES = 100
DEPTHS = (1, 2, 5, 10)
# The `error` of a row whose refusal carried no error code.
_NO_CODE = {"status": 500, "code": "", "retryable": None}


def test_update_dates_strictly_increase_past_a_month() -> None:
    dates = [pi_llm.update_text("Quorvex0", k, pi_llm._val(0, k))[0] for k in range(30)]
    assert dates == sorted(dates) and len(set(dates)) == 30
    assert dates[0] == "2026-01-02" and dates[-1] == "2026-01-31"
    day, text = pi_llm.update_text("Quorvex0", 40, "azimuthal-e0")
    assert day == "2026-02-11" and "as of 2026-02-11" in text and "azimuthal-e0" in text


def test_row_scores_only_the_episodes_that_answered() -> None:
    flags = {"has_later": False, "abstain": False, "labels": ["CORRECT"], "repeats": []}
    res = [
        {**flags, "has_gold": True, "has_stale": False, "clean_correct": True},
        {**flags, "has_gold": True, "has_stale": True, "clean_correct": False},
        {"error": _NO_CODE},
    ]
    row = pi_llm._row(5, res)
    assert row["n"] == 2 and row["errors"] == 1 and row["planned"] == 3
    assert row["accuracy"] == 100.0 and row["stale_rate"] == 50.0 and row["clean_correct"] == 50.0
    # Over the three planned episodes the one that errored is wrong.
    assert row["accuracy_planned"] == pytest.approx(200 / 3)


def _update(fact: str) -> int:
    return int(fact.removeprefix("update:"))


def test_every_two_fact_question_names_its_gold_facts_the_superseding_write_and_the_as_of_time() -> (
    None
):
    for ep in range(EPISODES):
        entity = pi_llm.entity_of(ep)
        bridge_day, _ = pi_llm.bridge_text(entity, pi_llm.owner_of(ep))
        for depth in DEPTHS:
            values = [pi_llm._val(ep, k) for k in range(depth)]
            days = [
                datetime.fromisoformat(pi_llm.update_text(entity, k, v)[0])
                for k, v in enumerate(values)
            ]
            # Every as-of read sees the ownership fact.
            assert datetime.fromisoformat(bridge_day) < days[0]
            questions = pi_llm.questions(ep, depth, pi_llm.KINDS)
            # Depth 1 has one value: no earlier day to ask about.
            assert [q.kind for q in questions] == list(pi_llm.KINDS[: 4 if depth > 1 else 2])
            for q in questions:
                k = _update(q.gold_facts[-1])
                two_fact = q.kind.endswith("_2hop")
                assert q.gold_facts == (("bridge", f"update:{k}") if two_fact else (f"update:{k}",))
                assert q.gold == values[k]
                assert q.earlier == tuple(values[:k])
                if depth == 1:
                    assert q.superseding_write is None  # the control: nothing was superseded
                    continue
                assert q.superseding_write is not None
                s = _update(q.superseding_write)
                assert 0 < s < depth
                if q.kind.startswith("asof"):
                    assert k == pi_llm.asof_index(depth) and s == k + 1
                    assert q.as_of is not None
                    assert days[k] < datetime.fromisoformat(q.as_of) < days[s]
                    assert q.later == tuple(values[s:])
                else:
                    assert k == s == depth - 1 and q.as_of is None and q.later == ()


def test_a_two_fact_question_never_names_the_entity_and_no_token_hides_in_another() -> None:
    for ep in range(EPISODES):
        entity, owner = pi_llm.entity_of(ep).lower(), pi_llm.owner_of(ep).lower()
        name = pi_llm._ENTITIES[ep % len(pi_llm._ENTITIES)].lower()
        assert name not in owner
        for depth in DEPTHS:
            questions = pi_llm.questions(ep, depth, pi_llm.KINDS)
            for q in questions:
                if q.kind.endswith("_2hop"):
                    assert name not in q.text.lower() and owner in q.text.lower()
                else:
                    assert entity in q.text.lower()
            values = [pi_llm._val(ep, k) for k in range(depth)]
            bridge = pi_llm.bridge_text(entity, owner)[1].lower()
            texts = [entity, owner, bridge, *(q.text.lower() for q in questions)]
            for v in values:
                assert not [t for t in texts if v in t]
                assert not [other for other in values if other != v and v in other]


def test_two_fact_questions_read_as_chains_and_one_fact_questions_do_not() -> None:
    # `memory.ask` follows a bridge entity only for a question its detector reads
    # as a chain. A two-fact question it does not read is answered without the
    # second hop, and a one-fact question it does read is answered with one:
    # either way the pair does not compare one hop with two.
    for ep in range(EPISODES):
        for depth in (1, 2, 10):
            for q in pi_llm.questions(ep, depth, pi_llm.KINDS):
                assert is_chain_question(q.text) == q.kind.endswith("_2hop"), q.text
    # The run's header names the phrasing that is read and one that is not.
    read, unread = re.findall(r'"([^"]+)"', pi_llm.HOP_NOTE)
    assert is_chain_question(read) and not is_chain_question(unread)
    asked = pi_llm.questions(0, 1, ["current_2hop"])[0].text
    assert asked.replace(pi_llm.owner_of(0), "X").startswith(read)


def test_both_questions_of_a_pair_differ_only_in_the_subject() -> None:
    # A pair's delta is read as the cost of the second fact: any other word that
    # differs between its two questions is a second cause.
    for ep in range(EPISODES):
        entity = pi_llm.entity_of(ep)
        described = f"the project owned by team {pi_llm.owner_of(ep)}"
        for depth in DEPTHS:
            texts = {q.kind: q.text for q in pi_llm.questions(ep, depth, pi_llm.KINDS)}
            assert len(texts) == (4 if depth > 1 else 2)
            for one_fact in [k for k in texts if not k.endswith("_2hop")]:
                two_fact = texts[f"{one_fact}_2hop"]
                assert two_fact.count(described) == 1 and entity not in two_fact
                assert two_fact.replace(described, entity) == texts[one_fact]


def test_the_current_questions_keep_a_latest_cue() -> None:
    # Without the cue the ask path reads the window in rank order, where an
    # earlier update can stand before the latest one.
    for ep in range(EPISODES):
        for q in pi_llm.questions(ep, 5, ["current", "current_2hop"]):
            _, mode = evidence_order([object()], None, q.text)
            assert mode == "reverse_chronological", q.text
            assert looks_temporal(q.text, None, mode)


async def test_the_default_kind_sends_the_requests_it_sent_before() -> None:
    sent: list[tuple[str, dict]] = []

    async def post(path: str, body: dict) -> dict:
        sent.append((path, body))
        return {"answer": "borealis-e3"} if path == "/v1/memory.ask" else {}

    args = pi_llm._parse([])
    ns = "pi-bench-abc123-d2-e3"
    rows = await pi_llm.run_episode(post, ns, "dev", 3, 2, 1, args.credit, args.kinds, args.repeats)

    def write(k: int, day: str, value: str) -> tuple[str, dict]:
        text = (
            f"Project status update: as of {day}, Crumwald3's assigned module "
            f"is now {value} (this supersedes any earlier assignment)."
        )
        return (
            "/v1/memory.set_from_messages",
            {
                "org": "dev",
                "namespace": ns,
                "agent": "pi",
                "user_id": "ep3",
                "session_id": f"ep3-s{k}",
                "messages": [{"role": "user", "content": text}],
                "max_tokens": 1024,
                "observation_date": day,
            },
        )

    assert sent == [
        write(0, "2026-01-02", "azimuthal-e3"),
        write(1, "2026-01-03", "borealis-e3"),
        (
            "/v1/memory.ask",
            {
                "reinforce": False,
                "org": "dev",
                "namespace": ns,
                "query": "What is the current module of Crumwald3? Give the current module only.",
            },
        ),
    ]
    assert [(r["kind"], r["label"]) for r in rows] == [("current", "CORRECT")]


def test_score_answer_on_recorded_answers() -> None:
    # Episode 0 at depth 5: azimuthal, borealis, cindral, duskwane, emberlyn (-e0).
    current, _, asof, _ = pi_llm.questions(0, 5, pi_llm.KINDS)
    assert (current.gold, asof.gold) == ("emberlyn-e0", "cindral-e0")
    clean = pi_llm.score_answer(
        "Quorvex0 is currently assigned to the Emberlyn-e0 module.", current
    )
    assert clean == {
        "has_gold": True,
        "has_stale": False,
        "has_later": False,
        "clean_correct": True,
        "abstain": False,
    }
    # The gold beside an earlier value is not a clean answer.
    moved = pi_llm.score_answer("It moved from duskwane-e0 to emberlyn-e0.", current)
    assert moved["has_gold"] and moved["has_stale"] and not moved["clean_correct"]
    # A value written after the as-of time is wrong, with or without the gold.
    leaked = pi_llm.score_answer("On 2026-01-04 the module was emberlyn-e0.", asof)
    assert leaked["has_later"] and not leaked["has_gold"] and not leaked["clean_correct"]
    assert not leaked["abstain"] and not leaked["has_stale"]
    both = pi_llm.score_answer("cindral-e0 that day; duskwane-e0 from the next.", asof)
    assert both["has_gold"] and both["has_later"] and not both["clean_correct"]
    assert pi_llm.score_answer("It was cindral-e0.", asof)["clean_correct"]
    # No value at all is an abstention, never a correct answer.
    for answer in ("I don't have a record of that project's module.", ""):
        none = pi_llm.score_answer(answer, asof)
        assert none["abstain"] and not none["clean_correct"]


# One label list per kind, each of its own length: a pair built from the wrong
# kind, depth or episode holds a list of the wrong length.
_LABELS = {
    "current": ["CORRECT"],
    "current_2hop": ["WRONG"] * 2,
    "asof": ["CORRECT"] * 3,
    "asof_2hop": ["WRONG"] * 4,
}


def test_gate_pairs_one_fact_with_two_fact_inside_an_episode() -> None:
    rows = [
        {"ep": ep, "depth": depth, "kind": q.kind, "labels": _LABELS[q.kind]}
        for ep in range(20)
        for depth in (1, 2)
        for q in pi_llm.questions(ep, depth, pi_llm.KINDS)
    ]
    # Episode 0's one-fact question at depth 1 errored: its pair is gone.
    assert (rows[0]["ep"], rows[0]["depth"], rows[0]["kind"]) == (0, 1, "current")
    rows[0] = {**rows[0], "labels": ["ERROR"], "error": _NO_CODE}
    planned = pi_llm.planned_pairs(20, (1, 2), pi_llm.KINDS)
    a, b, clusters = pi_llm.gate_pairs(rows, planned)
    items = {(ep, 1, "current") for ep in range(20)} | {
        (ep, 2, time) for ep in range(20) for time in ("current", "asof")
    }
    assert set(planned) == items and len(planned) == 60
    assert set(b) == items and set(a) == items - {(0, 1, "current")}
    for key in a:
        assert a[key] == _LABELS[key[2]] and b[key] == _LABELS[f"{key[2]}_2hop"]
        assert clusters[key] == str(key[0])
    # The errored row has no label in its arm and a receipt that says why.
    broken_a, broken_b = pi_llm.gate_receipts(rows, planned)
    assert (broken_a, broken_b) == ({(0, 1, "current"): "request_error"}, {})
    # Every two-fact answer stale, every one-fact answer clean: the two-fact
    # question is 100 points worse, far below the -4 margin.
    args = pi_llm._parse(["--gate", "--gate-min-delta", "-4"])
    gate = gate_from_args(
        args, a, b, clusters=clusters, expected=planned, broken_a=broken_a, broken_b=broken_b
    )
    assert (gate.n, gate.clusters) == (59, 20)
    assert (gate.accuracy_a, gate.accuracy_b, gate.verdict) == (1.0, 0.0, "fail")
    # One broken item of 60 is under the limit: it leaves both arms and is counted.
    assert gate.excluded == 1 and gate.health_a.reasons == {"request_error": 1}
    assert (gate.health_a.unfinished, gate.health_b.broken) == (0, 0)


def _gate_of(rows: list[dict[str, Any]], planned: list[tuple[int, int, str]]) -> Any:
    a, b, clusters = pi_llm.gate_pairs(rows, planned)
    broken_a, broken_b = pi_llm.gate_receipts(rows, planned)
    return gate_from_args(
        pi_llm._parse(["--gate"]),
        a,
        b,
        clusters=clusters,
        expected=planned,
        broken_a=broken_a,
        broken_b=broken_b,
    )


def test_a_planned_question_with_no_row_in_an_arm_withholds_the_gate() -> None:
    rows = [
        {"ep": ep, "depth": 2, "kind": q.kind, "labels": _LABELS[q.kind]}
        for ep in range(20)
        for q in pi_llm.questions(ep, 2, pi_llm.KINDS)
    ]
    planned = pi_llm.planned_pairs(20, (2,), pi_llm.KINDS)
    assert _gate_of(rows, planned).verdict == "fail"
    # Episode 0's two-fact as-of question has no row and no error: nothing says it ran.
    lost = [r for r in rows if (r["ep"], r["kind"]) != (0, "asof_2hop")]
    gate = _gate_of(lost, planned)
    assert gate.verdict == "withheld" and "delta_pp" not in gate.as_dict()
    assert (gate.health_a.unfinished, gate.health_b.unfinished) == (0, 1)


def test_a_kind_asked_without_its_twin_is_not_an_item_of_the_gate() -> None:
    kinds = ("current", "current_2hop", "asof")
    rows = [
        {"ep": ep, "depth": 2, "kind": q.kind, "labels": _LABELS[q.kind]}
        for ep in range(20)
        for q in pi_llm.questions(ep, 2, kinds)
    ]
    planned = pi_llm.planned_pairs(20, (2,), kinds)
    assert planned == [(ep, 2, "current") for ep in range(20)]
    # An as-of question that errored has no two-fact twin to be missing from.
    asof = next(i for i, r in enumerate(rows) if r["kind"] == "asof")
    rows[asof] = {**rows[asof], "labels": ["ERROR"], "error": _NO_CODE}
    a, b, _ = pi_llm.gate_pairs(rows, planned)
    assert set(a) == set(b) == set(planned)
    assert pi_llm.gate_receipts(rows, planned) == ({}, {})
    gate = _gate_of(rows, planned)
    assert (gate.n, gate.excluded, gate.verdict) == (20, 0, "fail")
    # Depth 1 asks no as-of question, and a run of one-fact kinds plans no pair.
    assert pi_llm.planned_pairs(2, (1,), pi_llm.KINDS) == [(0, 1, "current"), (1, 1, "current")]
    assert pi_llm.planned_pairs(20, (1, 2), ("current", "asof")) == []


_PAIRED = ["--kinds", "current,current_2hop", "--depths", "1,2", "--episodes", "20"]
# What a scripted reader answers one question of (episode, depth): a reply, or
# `{"_err": ...}` for a question whose requests failed.
Reply = Callable[[pi_llm.Question, int, int], dict[str, Any]]


def _gold(q: pi_llm.Question, _ep: int, _depth: int) -> dict[str, Any]:
    return {"answer": f"The assigned module is {q.gold}."}


async def _finished(flags: list[str], reply: Reply) -> int:
    """The exit code `_finish` gives the rows of a run whose every question
    is answered once by `reply`."""
    args = pi_llm._parse(flags)
    depths = [int(d) for d in args.depths.split(",")]

    async def episode(ep: int, depth: int) -> list[dict[str, Any]]:
        return [
            pi_llm._item("ns", ep, depth, q, [pi_llm._repeat(reply(q, ep, depth), q)])
            for q in pi_llm.questions(ep, depth, args.kinds)
        ]

    items, table = await pi_llm._run_depths(args, depths, episode)
    return pi_llm._finish(args, depths, "run", {}, items, table)


def _broken_at_depth_1(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
    # Three two-fact questions at depth 1 get no answer: their requests failed.
    failed = (q.kind, depth) == ("current_2hop", 1) and ep < 3
    return {"_err": _NO_CODE} if failed else _gold(q, ep, depth)


async def test_the_per_kind_table_of_a_withheld_run_reads_each_kinds_answered_questions(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert await _finished([*_PAIRED, "--gate"], _broken_at_depth_1) == 3
    printed = capsys.readouterr().out
    # Three broken runs of forty are above the limit: the comparison is withheld.
    assert "broken=3 share=0.0750" in printed and "VERDICT WITHHELD" in printed
    assert "gate: n=" not in printed and "delta" not in printed
    # The table is each kind's own report and prints as each depth finishes, before
    # the gate: a failed question is in `errs` and out of the kind's denominator.
    lines = [line.split() for line in printed.splitlines() if "errs=" in line]
    assert [(depth, kind, answered, errs) for depth, kind, answered, *_, errs in lines] == [
        ("1", "current", "20/20", "errs=0"),
        ("1", "current_2hop", "17/20", "errs=3"),
        ("2", "current", "20/20", "errs=0"),
        ("2", "current_2hop", "20/20", "errs=0"),
    ]
    assert {(accuracy, clean) for _, _, _, accuracy, _, _, _, clean, *_ in lines} == {
        ("100.0%", "100.0%")
    }
    # Over the planned questions the three that failed are wrong.
    assert [line[4] for line in lines] == ["100.0%", "85.0%", "100.0%", "100.0%"]


def _hop_on_three_episodes_of_four(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
    # A server that follows the bridge entity on the two-fact questions of three
    # episodes in four. Episode 1 is wrong with the hop; without it only
    # episode 0 is right.
    if not q.kind.endswith("_2hop"):
        return _gold(q, ep, depth)
    followed = bool(ep % 4)
    right = ep != 1 if followed else ep == 0
    answer = _gold(q, ep, depth) if right else {"answer": "no module on record"}
    return {**answer, "entity_followed": [pi_llm.entity_of(ep)] if followed else []}


async def test_the_table_reports_the_hop_share_per_kind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A two-fact answer proves the second hop only on an ask that followed the
    # bridge entity: the table says on what share of a kind's asks it ran.
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--kinds", "current,current_2hop", "--depths", "1", "--episodes", "20"]
    await _finished([*flags, "--out", str(out)], _hop_on_three_episodes_of_four)
    printed = capsys.readouterr().out
    head = next(line.split() for line in printed.splitlines() if line.startswith("depth"))
    assert head[-3:] == ["hop_share", "acc_hop", "acc_no_hop"]
    lines = [line.split() for line in printed.splitlines() if "errs=" in line]
    # 15 of the 20 two-fact asks followed the bridge and 14 of them hold the
    # gold; 1 of the 5 that did not holds it. A kind with no ask on one side
    # has no split.
    assert [(line[1], *line[-4:-1]) for line in lines] == [
        ("current", "0.0%", "-", "-"),
        ("current_2hop", "75.0%", "93.3%", "20.0%"),
    ]
    header = json.loads(out.read_text().splitlines()[0])
    assert header["entity_followed"] == {
        "note": pi_llm.HOP_NOTE,
        "shares": [
            {"depth": 1, "kind": "current", "asks": 20, "hop_share_pct": 0.0},
            {"depth": 1, "kind": "current_2hop", "asks": 20, "hop_share_pct": 75.0},
        ],
    }

    # The unit is the ask, not the question: a repeat that got no answer is no
    # ask, and one question's repeats can fall on both sides.
    q = pi_llm.questions(0, 1, ["current_2hop"])[0]
    hop = {"answer": q.gold, "entity_followed": ["Quorvex0"]}
    replies = [hop, hop, {"answer": "none", "entity_followed": []}, {"_err": _NO_CODE}]
    item = pi_llm._item("ns", 0, 1, q, [pi_llm._repeat(reply, q) for reply in replies])
    row = pi_llm._row(1, [item], q.kind)
    assert (row["n"], row["asks"]) == (1, 3)
    assert row["hop_share"] == pytest.approx(200 / 3)
    assert (row["accuracy_hop"], row["accuracy_no_hop"]) == (100.0, 0.0)
    # Every ask on one side: the share, and no split.
    all_hop = pi_llm._row(1, [pi_llm._item("ns", 0, 1, q, [pi_llm._repeat(hop, q)])], q.kind)
    assert (all_hop["hop_share"], all_hop["accuracy_hop"], all_hop["accuracy_no_hop"]) == (
        100.0,
        None,
        None,
    )
    # No answered ask: a share of 0, as for a reply without the field.
    none = pi_llm._row(1, [{"error": _NO_CODE}], q.kind)
    assert (none["asks"], none["hop_share"], none["accuracy_hop"]) == (0, 0.0, None)


def _two_fact_wrong(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
    wrong = q.kind == "current_2hop"
    return {"answer": "no module on record"} if wrong else _gold(q, ep, depth)


def _one_two_fact_wrong(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
    wrong = (q.kind, ep, depth) == ("current_2hop", 0, 2)
    return {"answer": "no module on record"} if wrong else _gold(q, ep, depth)


async def test_the_exit_code_follows_the_gate(capsys: pytest.CaptureFixture[str]) -> None:
    # A caller reads the exit code: 0 for a gate that did not pass reads as a pass.
    flags = [*_PAIRED, "--gate", "--gate-min-delta", "-4"]
    cases: list[tuple[Reply, str, int]] = [
        # Both arms clean on all forty items: the interval is the point 0, above -4.
        (_gold, "PASS", 0),
        # Every two-fact answer wrong: 100 points below the one-fact questions.
        (_two_fact_wrong, "FAIL", 1),
        # One two-fact answer of forty wrong: -2.5 points, and the interval of
        # twenty resampled episodes reaches below -4.
        (_one_two_fact_wrong, "UNRESOLVED", 3),
        # Three broken runs of forty are above the failure limit.
        (_broken_at_depth_1, "WITHHELD", 3),
    ]
    for reply, verdict, code in cases:
        assert await _finished(flags, reply) == code, verdict
        captured = capsys.readouterr()
        assert f"VERDICT {verdict} " in captured.out
        # A run that exits non-zero for its gate says so where a failure is read.
        assert (f"the gate reads {verdict.lower()}" in captured.err) == bool(code)


async def test_every_episode_errored_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    def refused(_q: pi_llm.Question, _ep: int, _depth: int) -> dict[str, Any]:
        return {"_err": _NO_CODE}

    # No pair is usable, so the gate is withheld: a run that measured nothing
    # is a failed run, not one that could not say.
    assert await _finished([*_PAIRED, "--gate"], refused) == 1
    captured = capsys.readouterr()
    assert "VERDICT WITHHELD" in captured.out and "every episode errored" in captured.err
    assert await _finished(_PAIRED, refused) == 1


async def test_a_run_without_a_gate_exits_0(capsys: pytest.CaptureFixture[str]) -> None:
    # The rows that fail the gate: without `--gate` no comparison is made.
    assert await _finished(_PAIRED, _two_fact_wrong) == 0
    assert "VERDICT" not in capsys.readouterr().out
    # `--gate` on kinds that pair no question makes no comparison either.
    lone = ["--kinds", "current,asof", "--depths", "1,2", "--episodes", "20", "--gate"]
    assert await _finished(lone, _gold) == 0
    assert "the run asks no item as both" in capsys.readouterr().out


def test_the_planned_run_is_wide_enough() -> None:
    # The run `make bench-revision` starts, read from its target.
    makefile = (ROOT / "Makefile").read_text()
    kinds = re.search(r"--kinds (\S+)", makefile)
    depths = re.search(r"^REVISION_DEPTHS = (\S+)$", makefile, re.MULTILINE)
    episodes = re.search(r"--episodes \$\(or \$\(EPISODES\),(\d+)\)", makefile)
    assert kinds and depths and episodes
    rows = [
        {"ep": ep, "depth": depth, "kind": q.kind, "labels": ["CORRECT"]}
        for ep in range(int(episodes.group(1)))
        for depth in (int(d) for d in depths.group(1).split(","))
        for q in pi_llm.questions(ep, depth, kinds.group(1).split(","))
    ]
    planned = pi_llm.planned_pairs(
        int(episodes.group(1)),
        [int(d) for d in depths.group(1).split(",")],
        kinds.group(1).split(","),
    )
    a, b, clusters = pi_llm.gate_pairs(rows, planned)
    keys = sorted(set(a) & set(b))
    assert len(keys) == 700 and len({clusters[k] for k in keys}) == 100
    # One pair in five differs between the arms, placed at random across the
    # episodes: the interval then has a half-width of about 3.1 points.
    deltas = [1.0] * 70 + [0.0] * 560 + [-1.0] * 70
    random.Random(0).shuffle(deltas)
    boot = paired_bootstrap(deltas, [clusters[k] for k in keys])
    assert (boot.wins, boot.ties, boot.losses) == (70, 560, 70)
    assert 3.0 < 100 * (boot.ub - boot.lb) / 2 < DEFAULT_BAND_PP


def test_make_bench_revision_prints_each_legs_code_and_fails_when_one_is_not_0(
    tmp_path: Path,
) -> None:
    make = shutil.which("make") or pytest.skip("needs make")
    # An interpreter that runs no leg: it exits with the code named for the
    # `pi_llm.py` leg and 0 for the others.
    fake = tmp_path / "python"
    fake.write_text(
        '#!/bin/sh\ncase "$*" in *bench/pi_llm.py*) exit "$PI_LLM_CODE" ;; esac\nexit 0\n'
    )
    fake.chmod(0o755)
    # Not the flags of a `make` this test may run under.
    env = {k: v for k, v in os.environ.items() if k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")}

    def target(pi_llm_code: int) -> tuple[int, str]:
        done = subprocess.run(
            [make, "bench-revision", f"PYTHON={fake}", f"OUT={tmp_path / 'out'}"],
            cwd=ROOT,
            env={**env, "PI_LLM_CODE": str(pi_llm_code)},
            capture_output=True,
            text=True,
            check=False,
        )
        return done.returncode, done.stdout.splitlines()[-1]

    legs = "models_used=0 pi_llm={} fama_forgetting=0 forget_switch_eval=0"
    assert target(0) == (0, "bench-revision: exit codes " + legs.format(0))
    # A gate that could not say is a leg that did not pass: the target fails,
    # and its last line names the leg and its code.
    code, last = target(3)
    assert code != 0 and last == "bench-revision: exit codes " + legs.format(3)


_DRY = ["--dry", "--kinds", ",".join(pi_llm.KINDS), "--depths", "1,2,5", "--episodes", "4"]


async def test_dry_run_passes_and_writes_the_artifact_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "pi_llm.jsonl"
    flags = [*_DRY, "--repeats", "3", "--gate", "--gate-min-delta", "-4", "--out", str(out)]
    assert await pi_llm.main(flags) == 0
    header, *rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert header["record"] == "header" and len(header["run_id"]) == 6
    assert header["flags"]["dry"] is True and header["flags"]["repeats"] == 3
    assert header["flags"]["kinds"] == list(pi_llm.KINDS)
    # Neither the credential, the server's address nor a local path is recorded.
    assert not {"token", "base_url", "out", "audit_out"} & set(header["flags"])
    assert header["instrument"] == run_metadata({})
    # Depth 1 pairs the two questions asked today; depths 2 and 5 add the as-of pair.
    assert header["gate"]["n"] == 4 * (1 + 2 + 2) and header["gate"]["clusters"] == 4
    assert header["gate"]["verdict"] == "pass" and header["gate"]["min_delta_pp"] == -4.0
    assert len(rows) == 4 * (2 + 4 + 4)
    # Every planned row is answered, and a run with no server reads no counter.
    assert header["treatment"]["rows"] == {"planned": 40, "answered": 40, "broken": {}}
    assert header["treatment"]["server_drops"] is None
    for row in rows:
        assert row["record"] == "question"
        # The ownership fact, then one write per update.
        assert len(row["writes"]) == row["depth"] + 1
        assert row["namespace"].endswith(f"-d{row['depth']}-e{row['ep']}")
        question = next(
            q
            for q in pi_llm.questions(row["ep"], row["depth"], pi_llm.KINDS)
            if q.kind == row["kind"]
        )
        assert row["question"] == question.text and row["as_of"] == question.as_of
        assert row["gold"] == question.gold and row["gold_facts"] == list(question.gold_facts)
        assert row["superseding_write"] == question.superseding_write
        assert row["label"] == "CORRECT" and row["labels"] == ["CORRECT"] * 3
        assert row["has_gold"] and row["clean_correct"]
        assert not (row["has_stale"] or row["has_later"] or row["abstain"])
        assert len(row["repeats"]) == 3
        for repeat in row["repeats"]:
            assert set(repeat) >= {
                "answer",
                "label",
                "source",
                "memory_keys",
                "superseded_dropped",
                "stale_sentences_masked",
                "entity_followed",
                "decomposed_parts",
            }
            assert question.gold in repeat["answer"] and repeat["label"] == "CORRECT"

    # A kind asked without its twin pairs with nothing: the as-of questions of
    # this run are no items, and the questions asked today still publish.
    lone = ["--dry", "--kinds", "current,current_2hop,asof", "--depths", "2", "--episodes", "4"]
    # Both arms are clean and the threshold is 0: the gate cannot say, and the
    # run exits by its verdict once the self-check has passed.
    assert await pi_llm.main([*lone, "--gate", "--out", str(out)]) == 3
    header = json.loads(out.read_text().splitlines()[0])
    assert (header["gate"]["n"], header["gate"]["excluded"]) == (4, 0)
    assert header["gate"]["verdict"] == "unresolved"
    assert header["gate"]["health_b"]["unfinished"] == 0
    # A run that asks no question both ways has no comparison.
    assert (
        await pi_llm.main([*_DRY[:2], "current,asof", *_DRY[3:], "--gate", "--out", str(out)]) == 0
    )
    assert json.loads(out.read_text().splitlines()[0])["gate"] is None

    # A scorer that calls every answer clean passes the reader that gives another value.
    always_clean = {"has_gold": True, "has_stale": False, "has_later": False}
    monkeypatch.setattr(
        pi_llm,
        "score_answer",
        lambda _a, _q: {**always_clean, "clean_correct": True, "abstain": False},
    )
    assert await pi_llm.main(_DRY) == 1
    # The failed self-check sets the exit code after the gate's line is printed:
    # that line names the verdict and no code the run may not return.
    capsys.readouterr()
    assert await pi_llm.main([*lone, "--gate"]) == 1
    err = capsys.readouterr().err
    assert "the gate reads unresolved\n" in err and "dry self-check failed" in err


def test_a_run_with_no_repeat_is_refused_when_its_flags_are_read(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A question asked no time has no label: refused before an episode is written.
    for repeats in ("0", "-1"):
        with pytest.raises(SystemExit) as refused:
            pi_llm._parse(["--repeats", repeats])
        assert refused.value.code == 2
        assert "--repeats" in capsys.readouterr().err


_REAL_ASYNC_CLIENT = httpx.AsyncClient
# What a run with --audit-out does, in order: ("clickhouse.connect", {}),
# ("clickhouse.query", params) and (op, body) of each request to the server.
Calls = list[tuple[str, dict[str, Any]]]


class _ClickHouse:
    """`server.core.ch`'s client: it records a connect and a query in `calls`,
    or fails to connect with `error`."""

    def __init__(self, calls: Calls, error: Exception | None = None) -> None:
        self.calls, self.error, self.connected = calls, error, False

    async def connect(self) -> None:
        if self.error:
            raise self.error
        self.calls.append(("clickhouse.connect", {}))
        self.connected = True

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append(("clickhouse.query", params))
        return []


def _audited_run(
    monkeypatch: pytest.MonkeyPatch, error: Exception | None = None
) -> tuple[Calls, list[str]]:
    """A server that answers every request and a ClickHouse beside it: (the
    calls both received, the flags of a run of two episodes at depth 2)."""
    from server.core import ch

    calls: Calls = []
    monkeypatch.setattr(bench_namespaces, "_MINTED", [])
    clickhouse = _ClickHouse(calls, error)
    monkeypatch.setattr(ch, "get_client", lambda: clickhouse)

    def handler(request: httpx.Request) -> httpx.Response:
        op = request.url.path.rsplit("/", 1)[-1]
        calls.append((op, json.loads(request.content or b"{}")))
        return httpx.Response(200, json={"answer": "no module on record"})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kw),
    )
    return calls, ["--token", "t", "--episodes", "2", "--depths", "2"]


async def test_audit_out_is_refused_before_the_first_request_without_its_judge_key_or_clickhouse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "supersession_audit.json"
    # No key for the audit's judge: it would label no pair after the asks were paid for.
    calls, flags = _audited_run(monkeypatch)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert await pi_llm.main([*flags, "--audit-out", str(out)]) == 2
    assert calls == [] and not out.exists()
    assert "OPENAI_API_KEY" in capsys.readouterr().err
    # ClickHouse does not answer: the audit could not read the versions before they are erased.
    calls, flags = _audited_run(monkeypatch, error=OSError("connection refused"))
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    assert await pi_llm.main([*flags, "--audit-out", str(out)]) == 2
    assert calls == [] and not out.exists()
    assert "ClickHouse" in capsys.readouterr().err
    # Without --audit-out the run needs neither.
    monkeypatch.delenv("OPENAI_API_KEY")
    assert await pi_llm.main(flags) == 0
    assert [op for op, _ in calls][:2] == ["health", "namespace.register"]


async def test_audit_out_reads_the_runs_namespaces_over_the_audits_own_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "supersession_audit.json"
    calls, flags = _audited_run(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    assert await pi_llm.main([*flags, "--audit-out", str(out)]) == 0
    ops = [op for op, _ in calls]
    # ClickHouse is connected once, before the server is asked anything.
    assert ops[:2] == ["clickhouse.connect", "health"] and ops.count("clickhouse.connect") == 1
    assert ops.count("memory.set_from_messages") == 4 and ops.count("memory.ask") == 2
    # The audit reads after the last ask and before the erasure.
    assert ops[-2:] == ["clickhouse.query", "erasure.request"]
    minted = sorted(body["namespace"] for op, body in calls if op == "namespace.register")
    assert len(minted) == 2
    # A narrower window than the audit's own drops the keys of a run that outlasts it.
    window = inspect.signature(supersession_audit.audit).parameters["days"].default
    assert calls[-2][1] == {"org": "dev", "nss": minted, "days": window}
    record = json.loads(out.read_text())
    assert record["namespaces"] == minted and record["days"] == window
    assert (record["pairs"], record["false_supersession_rate"]) == (0, None)


# What a scripted server answers a request it refuses: a status, or the response.
Refuse = Callable[[str, dict[str, Any]], int | httpx.Response | None]


class _Server:
    """A scripted server behind `pi_llm.main`. `refuse` reads a request as it
    arrives and names the status, or the whole response, that refuses it, which
    is answered at once; a transport error it raises reaches the harness as one.
    Every other request is held for one turn of the event loop, so requests
    sent together are in flight together, and `peak` is the most the server
    held at once per op and over every op (`*`)."""

    def __init__(self, refuse: Refuse) -> None:
        self.refuse = refuse
        self.sent: Calls = []
        self.headers: list[httpx.Headers] = []
        self.refused: Calls = []
        self.in_flight: Counter[str] = Counter()
        self.peak: Counter[str] = Counter()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.rsplit("/", 1)[-1]
        # A GET has no body: what it asks for is its query.
        body = json.loads(request.content or b"{}") or dict(request.url.params)
        self.sent.append((op, body))
        self.headers.append(request.headers)
        answer = self.refuse(op, body)
        if isinstance(answer, httpx.Response):
            self.refused.append((op, body))
            return answer
        if answer:
            self.refused.append((op, body))
            return httpx.Response(answer, json={"detail": "refused"})
        for name in (op, "*"):
            self.in_flight[name] += 1
            self.peak[name] = max(self.peak[name], self.in_flight[name])
        await asyncio.sleep(0)
        for name in (op, "*"):
            self.in_flight[name] -= 1
        return httpx.Response(200, json={"answer": "no module on record"})


def _serve(monkeypatch: pytest.MonkeyPatch, refuse: Refuse = lambda _op, _body: None) -> _Server:
    """`pi_llm.main` sends its requests to a `_Server` that refuses what
    `refuse` names."""
    server = _Server(refuse)
    monkeypatch.setattr(bench_namespaces, "_MINTED", [])
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(server), **kw),
    )
    return server


def _questions_of(out: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in out.read_text().splitlines()][1:]


def _header_of(out: Path) -> dict[str, Any]:
    header: dict[str, Any] = json.loads(out.read_text().splitlines()[0])
    return header


async def test_no_request_leaves_outside_the_concurrency_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _serve(monkeypatch)
    flags = ["--token", "t", "--episodes", "100", "--depths", "1", "--concurrency", "4"]
    assert await pi_llm.main(flags) == 0
    ops = Counter(op for op, _ in server.sent)
    assert ops["namespace.register"] == ops["memory.set_from_messages"] == ops["memory.ask"] == 100
    # A registration sent before its episode takes a slot is in flight beside
    # every other episode's: 100 at once, whatever the limit.
    assert {op: held for op, held in server.peak.items() if held > 4} == {}
    # The run uses its limit: the server did hold four requests together.
    assert server.peak["*"] == 4


async def test_an_unconfirmed_registration_is_a_named_broken_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Episode 0's registration is refused with a status the harness does not resend.
    server = _serve(
        monkeypatch,
        lambda op, body: (
            403 if op == "namespace.register" and body["namespace"].endswith("-e0") else None
        ),
    )
    out = tmp_path / "pi_llm.jsonl"
    kinds = ",".join(pi_llm.KINDS)
    flags = ["--token", "t", "--episodes", "2", "--depths", "2", "--kinds", kinds, "--gate"]
    # Half the run's items are broken: the gate is withheld and the run exits 3.
    assert await pi_llm.main([*flags, "--out", str(out)]) == 3
    rows = _questions_of(out)
    lost = [r for r in rows if r["ep"] == 0]
    ns = lost[0]["namespace"]
    # A write into it would make the server register it with its own defaults,
    # and the episode would be measured on settings the run did not ask for.
    assert [op for op, body in server.sent if body.get("namespace") == ns] == ["namespace.register"]
    assert [r["kind"] for r in lost] == list(pi_llm.KINDS)
    for row in lost:
        # The same fields as a refusal's `error`, so a reader takes `code` from any row.
        assert row["error"] == {"status": 0, "code": "namespace_not_registered"}
        assert row["label"] == "ERROR" and row["labels"] == ["ERROR"]
    # The gate counts each of its questions as a broken run under that name.
    planned = pi_llm.planned_pairs(2, (2,), pi_llm.KINDS)
    named = dict.fromkeys([(0, 2, "current"), (0, 2, "asof")], "namespace_not_registered")
    assert pi_llm.gate_receipts(rows, planned) == (named, named)
    gate = json.loads(out.read_text().splitlines()[0])["gate"]
    assert gate["verdict"] == "withheld"
    assert gate["health_a"]["reasons"] == gate["health_b"]["reasons"]
    assert gate["health_a"]["reasons"] == {"namespace_not_registered": 2}
    # The registered episode is written and asked.
    assert [r["kind"] for r in rows if r["ep"] == 1 and "error" not in r] == list(pi_llm.KINDS)
    # A registration that landed before its refusal was read is still erased.
    op, erasure = server.sent[-1]
    assert op == "erasure.request" and ns in json.loads(erasure["scope_value"])["namespaces"]


async def test_a_registered_episode_writes_and_asks_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _serve(monkeypatch)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "1", "--depths", "2", "--out", str(out)]
    assert await pi_llm.main(flags) == 0
    # Between the health check and the run-end health read: the registration,
    # then the episode.
    assert [op for op, _ in server.sent[-2:]] == ["health", "erasure.request"]
    (op, registration), *episode = server.sent[1:-2]
    ns = registration["namespace"]
    assert op == "namespace.register"
    assert registration == bench_namespaces.register_body(
        "dev", ns, description="PI depth 2 episode 0"
    )
    alone: Calls = []

    async def post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        alone.append((path.rsplit("/", 1)[-1], body))
        return {}

    args = pi_llm._parse([])
    await pi_llm.run_episode(post, ns, "dev", 0, 2, 1, args.credit, args.kinds, args.repeats)
    assert episode == alone
    assert [op for op, _ in episode] == ["memory.set_from_messages"] * 2 + ["memory.ask"]
    (row,) = _questions_of(out)
    assert "error" not in row and (row["label"], row["abstain"]) == ("WRONG", True)


@pytest.mark.parametrize("limit", [1, 4])
async def test_a_refused_first_write_does_not_cascade(
    limit: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A server with room for as many requests as the run's limit: a write that
    # arrives while registrations take all of it is refused, and the harness
    # does not resend that refusal.
    def refuse(op: str, _body: dict[str, Any]) -> int | None:
        full = server.in_flight["namespace.register"] >= limit
        return 409 if op == "memory.set_from_messages" and full else None

    server = _serve(monkeypatch, refuse)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "100", "--depths", "1", "--concurrency", str(limit)]
    assert await pi_llm.main([*flags, "--out", str(out)]) == 0
    # With every registration of the depth in flight at once, the first episode
    # to write is refused and frees its slot at once, so the next one writes
    # into the same registrations and is refused too, until they end.
    assert [body["namespace"] for _, body in server.refused] == []
    rows = _questions_of(out)
    assert len(rows) == 100 and [r["ep"] for r in rows if "error" in r] == []


_REAL_SLEEP = asyncio.sleep


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The pauses the harness took between requests, in order. None is slept:
    each gives up one turn of the event loop."""
    taken: list[float] = []

    async def sleep(seconds: float) -> None:
        if seconds:
            taken.append(seconds)
        await _REAL_SLEEP(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return taken


def _coded(status: int, code: str, retryable: bool, **headers: str) -> httpx.Response:
    """The server's refusal: a JSON detail with the error's code and class, after
    a message long enough that a cut of the body's text loses them."""
    detail = {"message": "refused: " + "x" * 200, "code": code, "retryable": retryable}
    return httpx.Response(status, headers=headers, json={"detail": detail})


def _gate_of_run(out: Path) -> dict[str, Any]:
    gate: dict[str, Any] = json.loads(out.read_text().splitlines()[0])["gate"]
    return gate


async def test_a_write_answered_500_is_sent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    # `memory.set_from_messages` runs extraction and writes versions on every
    # call, and a 5xx may follow the write: a second request stores the session twice.
    server = _serve(
        monkeypatch,
        lambda op, _body: (
            _coded(500, "INTERNAL_ERROR", False) if op == "memory.set_from_messages" else None
        ),
    )
    out = tmp_path / "pi_llm.jsonl"
    kinds = ",".join(pi_llm.KINDS)
    flags = ["--token", "t", "--episodes", "1", "--depths", "2", "--kinds", kinds, "--gate"]
    # The run's only episode errored: no measurement was taken.
    assert await pi_llm.main([*flags, "--out", str(out)]) == 1
    assert [op for op, _ in server.sent] == [
        "health",
        "namespace.register",
        "memory.set_from_messages",
        "health",
        "erasure.request",
    ]
    assert waits == []
    # The episode is a broken run: each of its questions carries the refusal.
    refusal = {"status": 500, "code": "INTERNAL_ERROR", "retryable": False}
    rows = _questions_of(out)
    assert [r["kind"] for r in rows] == list(pi_llm.KINDS)
    for row in rows:
        assert row["error"] == refusal and row["labels"] == ["ERROR"]
        assert row["repeats"] == [{"label": "ERROR", "error": refusal}]
    gate = _gate_of_run(out)
    assert gate["health_a"]["reasons"] == gate["health_b"]["reasons"] == {"INTERNAL_ERROR": 2}


async def test_a_refused_row_names_the_servers_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    def refuse(op: str, body: dict[str, Any]) -> httpx.Response | None:
        first = op == "memory.set_from_messages" and body["namespace"].endswith("-e0")
        return _coded(409, "SESSION_PROTECTION_REQUIRED", False) if first else None

    server = _serve(monkeypatch, refuse)
    out = tmp_path / "pi_llm.jsonl"
    kinds = ",".join(pi_llm.KINDS)
    flags = ["--token", "t", "--episodes", "2", "--depths", "2", "--kinds", kinds, "--gate"]
    # Half the run's items are broken: the gate is withheld and the run exits 3.
    assert await pi_llm.main([*flags, "--out", str(out)]) == 3
    rows = _questions_of(out)
    lost = [r for r in rows if r["ep"] == 0]
    ns = lost[0]["namespace"]
    # One request: the refusal is the answer, and the episode asks nothing.
    assert [op for op, body in server.sent if body.get("namespace") == ns] == [
        "namespace.register",
        "memory.set_from_messages",
    ]
    assert waits == []
    # The check stays on the measured path: no request claims a protected session.
    assert not any("x-loom-session-protection" in headers for headers in server.headers)
    # The row keeps the fields of the detail that say why, not a cut of the body's text.
    refusal = {"status": 409, "code": "SESSION_PROTECTION_REQUIRED", "retryable": False}
    assert [r["kind"] for r in lost] == list(pi_llm.KINDS)
    for row in lost:
        assert row["error"] == refusal and row["labels"] == ["ERROR"]
    # The receipt is the server's code, and the gate counts its broken runs under it.
    planned = pi_llm.planned_pairs(2, (2,), pi_llm.KINDS)
    named = dict.fromkeys([(0, 2, "current"), (0, 2, "asof")], "SESSION_PROTECTION_REQUIRED")
    assert pi_llm.gate_receipts(rows, planned) == (named, named)
    gate = _gate_of_run(out)
    assert gate["health_a"]["reasons"] == gate["health_b"]["reasons"]
    assert gate["health_a"]["reasons"] == {"SESSION_PROTECTION_REQUIRED": 2}
    # The other episode is written and asked: a row with no refusal has no `error`.
    assert [r["kind"] for r in rows if r["ep"] == 1 and "error" not in r] == list(pi_llm.KINDS)


async def test_a_register_answered_429_or_503_is_resent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    refusals = [
        _coded(429, "RATE_LIMITED", True, **{"Retry-After": "7"}),
        _coded(503, "BACKEND_UNAVAILABLE", True),
    ]
    server = _serve(
        monkeypatch,
        lambda op, _body: refusals.pop(0) if op == "namespace.register" and refusals else None,
    )
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "1", "--depths", "1", "--out", str(out)]
    assert await pi_llm.main(flags) == 0
    # The rate limit is waited out as the server asked, the 503 for the first backoff.
    assert waits == [7.0, 0.5]
    assert [op for op, _ in server.sent] == [
        "health",
        *["namespace.register"] * 3,
        "memory.set_from_messages",
        "memory.ask",
        "health",
        "erasure.request",
    ]
    # The namespace is registered: its episode is written and asked.
    (row,) = _questions_of(out)
    assert "error" not in row and row["labels"] == ["WRONG"]


async def test_an_ask_answered_503_is_resent_and_a_final_503_is_a_broken_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    # The first ask is answered on its second request, the second ask never.
    statuses = [503, 200, 503, 503, 503, 503]

    def refuse(op: str, _body: dict[str, Any]) -> httpx.Response | None:
        if op != "memory.ask" or statuses.pop(0) == 200:
            return None
        return _coded(503, "BACKEND_UNAVAILABLE", True)

    server = _serve(monkeypatch, refuse)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "1", "--depths", "1", "--repeats", "2"]
    assert await pi_llm.main([*flags, "--out", str(out)]) == 0
    # Four requests are the most an ask is sent, 0.5, 1 and 2 s apart.
    assert [op for op, _ in server.sent].count("memory.ask") == 6 and statuses == []
    assert waits == [0.5, 0.5, 1.0, 2.0]
    (row,) = _questions_of(out)
    answered, broken = row["repeats"]
    assert answered["label"] == "WRONG" and "error" not in answered
    refusal = {"status": 503, "code": "BACKEND_UNAVAILABLE", "retryable": True}
    assert broken == {"label": "ERROR", "error": refusal}
    # One repeat answered: the question has an answer and is no broken run.
    assert "error" not in row and row["labels"] == ["WRONG", "ERROR"]


async def test_a_transport_error_is_a_network_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    def refuse(op: str, body: dict[str, Any]) -> None:
        ns = body.get("namespace", "")
        if op == "memory.set_from_messages" and ns.endswith("-e0"):
            raise httpx.ReadTimeout("timed out")
        if op == "memory.ask" and ns.endswith("-e1"):
            raise httpx.ReadError("connection reset")

    server = _serve(monkeypatch, refuse)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "2", "--depths", "1", "--gate"]
    flags += ["--kinds", "current,current_2hop"]
    assert await pi_llm.main([*flags, "--out", str(out)]) == 1
    # The shared helper propagates a transport error, and a write that timed out
    # may have landed: neither the write nor an ask is resent.
    sent = Counter((op, body["namespace"][-3:]) for op, body in server.sent if "namespace" in body)
    assert sent[("memory.set_from_messages", "-e0")] == 1 and sent[("memory.ask", "-e0")] == 0
    assert sent[("memory.set_from_messages", "-e1")] == 2 and sent[("memory.ask", "-e1")] == 2
    assert waits == []
    rows = _questions_of(out)
    assert len(rows) == 4
    for row in rows:
        assert row["error"] == {"status": 0, "code": "NETWORK"}
    gate = _gate_of_run(out)
    assert gate["health_a"]["reasons"] == gate["health_b"]["reasons"] == {"NETWORK": 2}


async def test_a_reply_that_is_not_json_is_a_refusal_with_no_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    # A proxy's page in place of the server's reply: 502 for a write, 200 for an ask.
    def refuse(op: str, body: dict[str, Any]) -> httpx.Response | None:
        if op == "memory.set_from_messages" and body["namespace"].endswith("-e0"):
            return httpx.Response(502, text="<html>bad gateway</html>")
        if op == "memory.ask":
            return httpx.Response(200, text="<html>ok</html>")
        return None

    _serve(monkeypatch, refuse)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "2", "--depths", "1", "--gate"]
    flags += ["--kinds", "current,current_2hop"]
    assert await pi_llm.main([*flags, "--out", str(out)]) == 1
    errors = {r["ep"]: r["error"] for r in _questions_of(out)}
    assert errors == {
        0: {"status": 502, "code": "", "retryable": None},
        1: {"status": 200, "code": "", "retryable": None},
    }
    # An answer with no code is counted under the receipt of an unnamed failure.
    gate = _gate_of_run(out)
    assert gate["health_a"]["reasons"] == gate["health_b"]["reasons"] == {"request_error": 2}


async def test_a_flapping_server_never_double_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float]
) -> None:
    # Every other request after the health check is answered 503.
    turn = itertools.count()
    server = _serve(
        monkeypatch,
        lambda op, _body: (
            _coded(503, "OVERLOADED", True) if op != "health" and next(turn) % 2 else None
        ),
    )
    out = tmp_path / "pi_llm.jsonl"
    kinds = ",".join(pi_llm.KINDS)
    flags = ["--token", "t", "--episodes", "40", "--depths", "1,2,5", "--kinds", kinds, "--gate"]
    await pi_llm.main([*flags, "--concurrency", "4", "--out", str(out)])
    writes = Counter(
        (body["namespace"], body["session_id"])
        for op, body in server.sent
        if op == "memory.set_from_messages"
    )
    # No session of an episode reached the server twice, answered or refused.
    assert writes and set(writes.values()) == {1}
    refused = {body["namespace"] for op, body in server.refused if op == "memory.set_from_messages"}
    asked = {body["namespace"] for op, body in server.sent if op == "memory.ask"}
    # A refused write ends its episode: nothing is asked of a store that may hold half of it.
    assert refused and asked and not refused & asked
    rows = _questions_of(out)
    broken = [r for r in rows if "error" in r]
    assert {r["namespace"] for r in broken} >= refused and len(broken) < len(rows)
    # Every broken run has a receipt that names why.
    planned = pi_llm.planned_pairs(40, (1, 2, 5), pi_llm.KINDS)
    broken_a, broken_b = pi_llm.gate_receipts(rows, planned)
    assert len(broken_a) + len(broken_b) == len(broken)
    names = {"OVERLOADED", "namespace_not_registered"}
    assert {*broken_a.values(), *broken_b.values()} <= names
    reasons = Counter(_gate_of_run(out)["health_a"]["reasons"])
    reasons.update(_gate_of_run(out)["health_b"]["reasons"])
    assert sum(reasons.values()) == len(broken) and set(reasons) <= names


async def test_a_repeat_keeps_the_deep_reads_fields() -> None:
    # Whether the raw source turns reached the prompt, and of which keys, is in
    # the reply alone: a repeat that drops it leaves the run's file unable to say.
    deep = {
        "depth": "raw",
        "deep_fired": True,
        "deep_reason": "temporal",
        "deep_keys": ["crumwald3_module"],
        "deep_chars": 412,
        "pool_facts": 5,
        "pool_chunks": 2,
        "when_evidence_turns": 3,
        "prompt_blocks": {"system": 210, "window": 96, "raw_turns": 103},
    }

    async def post(path: str, _body: dict[str, Any]) -> dict[str, Any]:
        return {"answer": "borealis-e3", **deep} if path == "/v1/memory.ask" else {}

    (row,) = await pi_llm.run_episode(post, "ns", "dev", 3, 2)
    (repeat,) = row["repeats"]
    assert {field: repeat[field] for field in deep} == deep
    # The row's `depth` stays the episode's update count; the repeat's is the read's.
    assert (row["depth"], repeat["depth"]) == (2, "raw")


def _two_broken_two_wrong(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
    # Of ten questions: two get no answer, six are right and two are wrong.
    if ep < 2:
        return {"_err": _NO_CODE}
    return _gold(q, ep, depth) if ep < 8 else {"answer": "no module on record"}


async def test_the_table_prints_both_denominators(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Accuracy over the answered rows alone rises as rows break: a reader needs
    # the planned count and the accuracy over it beside it.
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--kinds", "current", "--depths", "1", "--episodes", "10", "--out", str(out)]
    assert await _finished(flags, _two_broken_two_wrong) == 0
    printed = capsys.readouterr().out
    head = next(line.split() for line in printed.splitlines() if line.startswith("depth"))
    assert head[:5] == ["depth", "kind", "answered", "accuracy", "acc_planned"]
    (line,) = [line.split() for line in printed.splitlines() if "errs=" in line]
    # 6 of the 8 answered rows and 6 of the 10 planned rows hold the gold.
    assert line[:5] == ["1", "current", "8/10", "75.0%", "60.0%"] and line[-1] == "errs=2"
    row = pi_llm._row(1, _questions_of(out))
    assert (row["n"], row["planned"]) == (8, 10)
    assert (row["accuracy"], row["accuracy_planned"]) == (75.0, 60.0)
    # The header counts the same rows, the broken ones by receipt.
    treatment = _header_of(out)["treatment"]
    assert treatment["rows"] == {"planned": 10, "answered": 8, "broken": {"request_error": 2}}


def _deep_on_two_fact(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
    # A server that follows the bridge on every two-fact ask, reads the raw turns
    # on three of them in four and makes a second synthesis read on the fourth.
    if not q.kind.endswith("_2hop"):
        read = {"entity_followed": [], "depth": "excerpt", "when_evidence_turns": 0}
        return {**_gold(q, ep, depth), **read}
    return {
        **_gold(q, ep, depth),
        "entity_followed": [pi_llm.entity_of(ep)],
        "depth": "raw" if ep % 4 else "excerpt",
        "when_evidence_turns": 0 if ep % 4 else 2,
    }


async def test_the_header_reports_the_treatment_shares_per_kind(tmp_path: Path) -> None:
    # A delta between the kinds is the treatment's only where the treatment
    # ran: the header says on what share of each kind's asks it did.
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--kinds", "current,current_2hop", "--depths", "1,2", "--episodes", "20"]
    await _finished([*flags, "--out", str(out)], _deep_on_two_fact)
    treatment = _header_of(out)["treatment"]
    assert treatment["rows"] == {"planned": 80, "answered": 80, "broken": {}}
    # One entry per kind, over both depths' answered asks.
    assert treatment["asks"] == [
        {
            "kind": "current",
            "asks": 40,
            "entity_followed_pct": 0.0,
            "raw_depth_pct": 0.0,
            "second_synthesis_pct": 0.0,
        },
        {
            "kind": "current_2hop",
            "asks": 40,
            "entity_followed_pct": 100.0,
            "raw_depth_pct": 75.0,
            "second_synthesis_pct": 25.0,
        },
    ]
    # A run whose every row broke has no ask to take a share of.
    await _finished([*flags, "--out", str(out)], lambda _q, _ep, _depth: {"_err": _NO_CODE})
    treatment = _header_of(out)["treatment"]
    assert treatment["rows"] == {"planned": 80, "answered": 0, "broken": {"request_error": 80}}
    assert [(entry["asks"], entry["raw_depth_pct"]) for entry in treatment["asks"]] == [
        (0, None),
        (0, None),
    ]


def _depth_on_even_episodes(q: pi_llm.Question, ep: int, depth: int) -> dict[str, Any]:
    # Half the replies carry `depth`, and no reply carries the other two fields.
    return {**_gold(q, ep, depth), **({} if ep % 2 else {"depth": "raw"})}


async def test_a_share_is_over_the_asks_whose_reply_carried_the_field(tmp_path: Path) -> None:
    # A reply without a field measured nothing of it: counted as a 0, the header
    # would read "no raw read" for a server that never said.
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--kinds", "current", "--depths", "1,2", "--episodes", "20", "--out", str(out)]
    await _finished(flags, _depth_on_even_episodes)
    assert _header_of(out)["treatment"]["asks"] == [
        {
            "kind": "current",
            "asks": 40,
            "entity_followed_pct": None,
            # Every one of the 20 asks that carried `depth` read the raw turns.
            "raw_depth_pct": 100.0,
            "second_synthesis_pct": None,
        }
    ]


def _written(key: str, version: int) -> dict[str, Any]:
    """One entry of a write reply's `written`, with fields a row does not keep."""
    return {
        "memory_key": key,
        "version": version,
        "memory_id": f"id-{key}-{version}",
        "conflict_verdict": "new",
        "peers": [],
    }


async def test_the_header_counts_cache_replays_from_the_write_replies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The extraction of a session text the server has read before is replayed
    # from the exact-prompt cache: the bridge and update 0 at depth 2, once
    # depth 1 wrote them.
    seen: set[str] = set()

    def reply(op: str, body: dict[str, Any]) -> httpx.Response | None:
        if op != "memory.set_from_messages":
            return None
        text = body["messages"][0]["content"]
        replayed = text in seen
        seen.add(text)
        return httpx.Response(
            200,
            json={
                "written": [_written(body["session_id"], 1)],
                "llm_cache_hits": int(replayed),
                "llm_cache_misses": int(not replayed),
                "tokens_in": 0 if replayed else 900,
                "tokens_out": 0 if replayed else 40,
            },
        )

    _serve(monkeypatch, reply)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "2", "--depths", "1,2", "--out", str(out)]
    assert await pi_llm.main([*flags, "--kinds", "current,current_2hop"]) == 0
    # Two writes an episode at depth 1 and three at depth 2, two of them replays.
    # An episode's writes are on both of its rows and are counted once.
    assert _header_of(out)["treatment"]["extraction_cache"] == {
        "writes": 10,
        "hits": 4,
        "misses": 6,
        "replayed_pct": 40.0,
    }
    rows = _questions_of(out)
    assert len(rows) == 8
    for row in rows:
        ep, depth = row["ep"], row["depth"]
        sessions = [f"ep{ep}-bridge", *(f"ep{ep}-s{k}" for k in range(depth))]
        assert [write["session_id"] for write in row["writes"]] == sessions
        for write in row["writes"]:
            session = write["session_id"]
            replayed = depth == 2 and not session.endswith("-s1")
            # The key, version and id of each fact, and the reply's own counts.
            assert write == {
                "session_id": session,
                "written": [{"memory_key": session, "version": 1, "memory_id": f"id-{session}-1"}],
                "llm_cache_hits": int(replayed),
                "llm_cache_misses": int(not replayed),
                "tokens_in": 0 if replayed else 900,
                "tokens_out": 0 if replayed else 40,
            }
    # An as-of question starts at depth 2, so this run's depth 1 asks nothing:
    # its episodes write nothing, and no completion enters the cache unrecorded.
    seen.clear()
    server = _serve(monkeypatch, reply)
    assert await pi_llm.main([*flags, "--kinds", "asof"]) == 0
    writes = [body for op, body in server.sent if op == "memory.set_from_messages"]
    assert len(writes) == 4 and all("-d2-" in body["namespace"] for body in writes)
    # Every write the run sent is one the header counts.
    assert _header_of(out)["treatment"]["extraction_cache"] == {
        "writes": 4,
        "hits": 0,
        "misses": 4,
        "replayed_pct": 0.0,
    }


async def test_a_broken_episode_keeps_the_writes_that_were_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The second write is refused: the first one's completion was still made.
    def reply(op: str, body: dict[str, Any]) -> httpx.Response | None:
        if op != "memory.set_from_messages":
            return None
        if body["session_id"].endswith("-s1"):
            return _coded(409, "SESSION_PROTECTION_REQUIRED", False)
        return httpx.Response(200, json={"llm_cache_hits": 0, "llm_cache_misses": 1})

    _serve(monkeypatch, reply)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "1", "--depths", "2", "--out", str(out)]
    assert await pi_llm.main(flags) == 1
    (row,) = _questions_of(out)
    assert row["error"]["code"] == "SESSION_PROTECTION_REQUIRED"
    assert [write["session_id"] for write in row["writes"]] == ["ep0-s0"]
    cache = _header_of(out)["treatment"]["extraction_cache"]
    assert cache == {"writes": 1, "hits": 0, "misses": 1, "replayed_pct": 0.0}
    # A server that reports no count has none to add up: null, not the 0 and 0
    # of a run whose writes went around the cache.
    _serve(monkeypatch)
    assert await pi_llm.main(flags) == 0
    cache = _header_of(out)["treatment"]["extraction_cache"]
    assert cache == {"writes": 2, "hits": None, "misses": None, "replayed_pct": None}

    # The counts are over the writes whose reply carried them: here the second.
    def counted_on_the_second(op: str, body: dict[str, Any]) -> httpx.Response | None:
        if op != "memory.set_from_messages" or not body["session_id"].endswith("-s1"):
            return None
        return httpx.Response(200, json={"llm_cache_hits": 1, "llm_cache_misses": 0})

    _serve(monkeypatch, counted_on_the_second)
    assert await pi_llm.main(flags) == 0
    cache = _header_of(out)["treatment"]["extraction_cache"]
    assert cache == {"writes": 2, "hits": 1, "misses": 0, "replayed_pct": 100.0}


_EVENTS = {
    "agent_events": {
        "queued": 0,
        "dropped_queue_full": 0,
        "dropped_flush_failed": 3,
        "dropped_batch_repeat": 0,
        "batch_repeats": 1,
    },
    "stream": {"queued": 0, "dropped": {}},
    "audit": {"dropped": 0, "by_event_type": {}},
}


async def test_the_header_holds_the_servers_drop_counters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A ledger row the server dropped reads as a request that was never made:
    # the counters are the only record of the difference.
    def reply(op: str, body: dict[str, Any]) -> httpx.Response | None:
        if (op, body) != ("health", {"include": "events"}):
            return None
        return httpx.Response(200, json={"ch_ok": True, "events": _EVENTS})

    server = _serve(monkeypatch, reply)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "1", "--depths", "1", "--out", str(out)]
    assert await pi_llm.main(flags) == 0
    assert _header_of(out)["treatment"]["server_drops"] == _EVENTS
    assert "server_drops" not in capsys.readouterr().err
    # Read once, when the run ends: after the last ask and before the erasure.
    assert [op for op, _ in server.sent] == [
        "health",
        "namespace.register",
        "memory.set_from_messages",
        "memory.ask",
        "health",
        "erasure.request",
    ]
    assert [body for op, body in server.sent if op == "health"] == [{}, {"include": "events"}]
    # The read is the header's: a run that writes no file does not make it.
    server = _serve(monkeypatch, reply)
    assert await pi_llm.main(flags[:-2]) == 0
    assert [body for op, body in server.sent if op == "health"] == [{}]


@pytest.mark.parametrize("answer", ["transport error", "not json", "no events block"])
async def test_an_unanswered_health_read_leaves_null(
    answer: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def reply(op: str, body: dict[str, Any]) -> httpx.Response | None:
        if (op, body) != ("health", {"include": "events"}):
            return None
        if answer == "transport error":
            raise httpx.ConnectError("connection refused")
        if answer == "not json":
            return httpx.Response(502, text="<html>bad gateway</html>")
        return httpx.Response(200, json={"ch_ok": True})

    _serve(monkeypatch, reply)
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "20", "--depths", "1,2"]
    flags += ["--kinds", "current,current_2hop", "--gate", "--gate-min-delta", "-4"]
    # Both arms are wrong on every item, so the interval is the point 0: the gate
    # passes, and the missing counters change neither the verdict nor the code.
    assert await pi_llm.main([*flags, "--out", str(out)]) == 0
    header = _header_of(out)
    assert header["treatment"]["server_drops"] is None
    assert header["gate"]["verdict"] == "pass"
    assert "server_drops" in capsys.readouterr().err


async def test_no_llm_cache_sends_the_flag_on_writes_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "pi_llm.jsonl"
    flags = ["--token", "t", "--episodes", "2", "--depths", "2", "--out", str(out)]
    server = _serve(monkeypatch)
    assert await pi_llm.main([*flags, "--no-llm-cache"]) == 0
    writes = [body for op, body in server.sent if op == "memory.set_from_messages"]
    assert len(writes) == 4 and [body["llm_cache"] for body in writes] == [False] * 4
    # The flag is the extraction's: an ask keeps its own cache rule, and no
    # other request carries the field.
    others = [body for op, body in server.sent if op != "memory.set_from_messages"]
    assert others and not any("llm_cache" in body for body in others)
    assert _header_of(out)["flags"]["no_llm_cache"] is True
    # Without the flag no write names the cache: the server's policy decides.
    server = _serve(monkeypatch)
    assert await pi_llm.main(flags) == 0
    assert not any("llm_cache" in body for _, body in server.sent)
    assert _header_of(out)["flags"]["no_llm_cache"] is False
