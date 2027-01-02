"""bench/vocabulary_delivery: the fixture's shapes, the arms' order and serving, the dry tier
end to end, each gate failing on its case, the server client's pack comparison and
registrations over a mock transport, the drift lane over a fake server and a temporary
repository, the paid arm over a fake provider, the plugin driver over a fake server, and
the erasure of a live run's namespaces over a fake client."""

from __future__ import annotations

import contextlib
import errno
import functools
import json
import math
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import code_shunt_tokens
from bench.design_rationale.llm import Reply
from bench.judge_configs import fingerprint_of
from bench.vocabulary_delivery import __main__ as cli
from bench.vocabulary_delivery import agent, arms, drift, live, scoring
from bench.vocabulary_delivery.arms import Served, load_fixture
from bench.vocabulary_delivery.live import Loom, PluginDriver, git, pack_label
from bench.vocabulary_delivery.scoring import DriftStep, Event, HookCost, PackPair, Session
from server.core.naming import fits_namespace
from server.identity.domain.vocabulary_render import shown_tokens
from server.observability.judge_trust import parse_snapshot, snapshot_json

FIXTURE = load_fixture()
TRUST_FIXTURE = Path(__file__).resolve().parents[2] / "bench/fixtures/judge_trust/snapshot.json"


@pytest.fixture(autouse=True)
def _rates_per_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    """The o200k encoding is a file tiktoken fetches at first use, and a unit test reaches
    no network, so these count by the per-kind rates."""
    monkeypatch.setattr(code_shunt_tokens, "_encoding", lambda: None)


def test_fixture_holds_every_stratum_and_lane() -> None:
    strata = {q.stratum for q in FIXTURE.questions}
    assert strata == set(arms.STRATA)
    assert len(FIXTURE.questions) >= 100
    assert sum(q.stratum == "ambiguous" for q in FIXTURE.questions) >= 20
    assert {c["lane"] for c in FIXTURE.drift} == set(arms.DRIFT_LANES)
    # Each lane with a tree-sitter grammar (python, go) holds the three container cases and
    # a confirm case; the governed term has no refs.
    for lane in ("python", "go"):
        ids = {c["id"].split("-", 1)[1] for c in FIXTURE.drift if c["lane"] == lane}
        assert {"member-rename", "member-parameter", "field-retype", "confirm"} <= ids
    # Each lane without one renames a small definition to a related name and to an
    # unrelated one, which the follow cannot tell from a removal beside an addition.
    for lane in ("sql", "proto", "prisma", "graphql", "markdown"):
        assert {"renamed", "unresolved"} <= {
            c.get("expect") for c in FIXTURE.drift if c["lane"] == lane
        }
    governed = {g for q in FIXTURE.questions if q.stratum == "governed" for g in q.gold}
    by_id = {arms.entry_id(e): e for e in FIXTURE.entries}
    assert all(by_id[g]["code_refs"] == [] for g in governed)
    assert any(
        m["key"] == f"definition/{by_id[g]['name']}" for g in governed for m in FIXTURE.memories
    )


def _copy_fixture(tmp_path: Path) -> Path:
    root = tmp_path / "fixture"
    shutil.copytree(arms.FIXTURE, root)
    return root


@pytest.mark.parametrize(
    ("file", "edit", "message"),
    [
        (
            "questions.jsonl",
            lambda t: t.replace('"entity_type/customer"]', '"entity_type/nobody"]', 1),
            "gold",
        ),
        (
            "questions.jsonl",
            lambda t: "\n".join(ln for ln in t.splitlines() if not ln.startswith("//")),
            "provenance",
        ),
        ("drift.jsonl", lambda t: t.replace('"expect": "quiet"', '"expect": "loud"', 1), "expect"),
        (
            "vocabulary.json",
            lambda t: t.replace('"status": "accepted"', '"state": "accepted"', 1),
            "fields",
        ),
    ],
)
def test_fixture_refuses_a_row_outside_its_shape(
    tmp_path: Path, file: str, edit: Callable[[str], str], message: str
) -> None:
    root = _copy_fixture(tmp_path)
    path = root / file
    path.write_text(edit(path.read_text(encoding="utf-8")), encoding="utf-8")
    with pytest.raises(arms.FixtureError, match=message):
        load_fixture(root)


def test_namespace_names_fit_and_share_one_length() -> None:
    names = arms.namespace_names("a1b2c3")
    assert all(fits_namespace(n) and n.startswith("bench-") for n in names.values())
    assert len({len(n) for n in names.values()}) == 1
    assert len(set(names.values())) == len(arms.ROLES)


def test_arm_order_alternates_and_matched_follows_on() -> None:
    assert arms.arm_order(0) == ["off", "on", "matched", "dump"]
    assert arms.arm_order(1) == ["dump", "on", "matched", "off"]
    assert arms.arm_order(2) == arms.arm_order(0)


# --- serving -----------------------------------------------------------------------------

ON_LINE = "customer — A person. Notes: Excludes test customers (is_test). Count distinct customer ids, never order rows."


class FakeDriver:
    """Says the customer line on the `on` namespace and records what it was asked."""

    def __init__(self) -> None:
        self.prompts: list[dict[str, Any]] = []

    def start(self, key: str, *, scope: dict[str, Any], vocabulary: bool, call: arms.Call) -> Any:
        body = {
            "mode": "startup",
            "namespace": scope["namespace"],
            "vocabulary_manifest": vocabulary,
        }
        return call("context.pack", body)

    def prompt(self, event: dict[str, Any], call: arms.Call) -> dict[str, Any]:
        self.prompts.append(event)
        call("context.pack", {"mode": "task", "namespace": event["scope"]["namespace"]})
        told = event["scope"]["namespace"].endswith("voc") and "customer" in event["prompt"]
        return {"vocabulary": f"Team vocabulary\nlead\n- {ON_LINE}" if told else "", "recall": "r"}

    def file(self, event: dict[str, Any], call: arms.Call) -> dict[str, Any]:
        return {"vocabulary": ""}


def _serve(
    call: Callable[[str, dict[str, Any]], Any], errors: list[str]
) -> tuple[Served, FakeDriver]:
    names = arms.namespace_names("a1b2c3")
    driver = FakeDriver()
    served = arms.serve(
        FIXTURE,
        driver,
        repeats=2,
        scopes={r: {"org": "o", "namespace": names[r]} for r in ("off", "on", "match")},
        call_for=lambda arm: call,
        errors=errors,
        dump_lines=["a line", "another line"],
        repo_ids=["r1"],
        complete=True,
    )
    return served, driver


def _key(session: str) -> tuple[int, str]:
    """(repeat, event key) of a session `serve` named."""
    _arm, repeat, qid, outcome = session.split("-", 3)
    return int(repeat), qid if outcome == "as-answered" else f"{qid}@{outcome}"


def test_serve_runs_every_arm_and_gives_matched_the_tokens_on_spent() -> None:
    def call(op: str, body: dict[str, Any]) -> Any:
        if body.get("vocabulary_manifest") and body["namespace"].endswith("voc"):
            return {"blocks": [{"section": "vocabulary", "rendered": "Team vocabulary\ncustomer"}]}
        return {"blocks": []}

    served, driver = _serve(call, [])
    runs = sum(len(list(arms.question_runs(q))) for q in FIXTURE.questions)
    assert len(served.events) == 2 * 4 * runs
    # A governed question is served under each forced outcome.
    governed = {e.outcome for e in served.events if e.question == "g01" and e.arm == "on"}
    assert governed == set(arms.GOVERNED_OUTCOMES)
    on = {(e.repeat, e.key): shown_tokens(e.vocabulary) for e in served.events if e.arm == "on"}
    matched = [p for p in driver.prompts if p["start"].startswith("matched")]
    assert any(on[_key(p["session"])] for p in matched)
    per_memory = arms.memory_tokens(FIXTURE.memories)
    for p in matched:
        extra = on[_key(p["session"])]
        assert p["extra"] == extra
        # The memories the added tokens fit, so top_k does not stop the recall first.
        assert p["top_k_extra"] == math.ceil(extra / per_memory)
    assert any(p["top_k_extra"] for p in matched)
    others = [p for p in driver.prompts if not p["start"].startswith("matched")]
    assert not any(p["extra"] or p["top_k_extra"] for p in others)
    dump = [e for e in served.events if e.arm == "dump"]
    assert all(e.vocabulary.endswith("- a line\n- another line") for e in dump)
    assert [s.index for s in served.sessions if s.arm == "on"] == ["Team vocabulary\ncustomer"] * 2
    assert all(s.index == "" for s in served.sessions if s.arm != "on")


def test_a_failed_request_marks_its_event_apart_from_misses() -> None:
    errors: list[str] = []

    def call(op: str, body: dict[str, Any]) -> Any:
        if body["mode"] == "task" and body["namespace"].endswith("off") and len(errors) < 1:
            errors.append("context.pack: 503")
            return None
        return {"blocks": []}

    served, _ = _serve(call, errors)
    failed = [e for e in served.events if e.error]
    assert [e.error for e in failed] == ["context.pack: 503"]
    summary = scoring.summary(served.events, FIXTURE.by_question, FIXTURE.by_id)
    assert summary["off"]["errors"] == 1
    assert summary["off"]["events"] == len([e for e in served.events if e.arm == "off"])


def test_a_failed_session_start_marks_its_session_and_every_event_of_it() -> None:
    errors: list[str] = []

    def call(op: str, body: dict[str, Any]) -> Any:
        if body["mode"] == "startup" and body["namespace"].endswith("voc") and not errors:
            errors.append("context.pack: 503")
            return None
        return {"blocks": []}

    served, _ = _serve(call, errors)
    assert [(s.arm, s.repeat, s.error) for s in served.sessions if s.error] == [
        ("on", 0, "context.pack: 503")
    ]
    failed = [e for e in served.events if e.error]
    assert failed == [e for e in served.events if e.arm == "on" and e.repeat == 0]
    assert all(e.error == "context.pack: 503" for e in failed)
    # Its events held no manifest, so the plugin's requests to the server are not oversized.
    assert not any(e.complete for e in failed)
    assert all(e.complete for e in served.events if not e.error)
    # Half the `on` events failed with it: the request gate fails the run.
    gate = scoring.gate_requests(served.events, 0.05)
    assert not gate.passed
    assert gate.receipts[0].startswith(f"on: {len(failed)} of {2 * len(failed)} events failed")


def test_the_request_gate_allows_an_arms_failed_share_up_to_the_limit() -> None:
    events = [
        Event("on", 0, f"q{i}", error="context.pack: 503" if i < 2 else "") for i in range(40)
    ]
    assert scoring.gate_requests(events, 0.05).passed
    assert not scoring.gate_requests(events[:39], 0.05).passed
    assert scoring.gate_requests(events, 0.05).detail.startswith(
        "failed events per arm {'on': '2/40'}"
    )
    # A share at the limit passes where the limit times the count falls short of it:
    # 0.29 * 100 is 28.999999999999996.
    hundred = [
        Event("on", 0, f"q{i}", error="context.pack: 503" if i < 29 else "") for i in range(100)
    ]
    assert scoring.gate_requests(hundred, 0.29).passed
    assert not scoring.gate_requests(hundred[:99], 0.29).passed


# --- metrics -------------------------------------------------------------------------------


def _q(qid: str) -> scoring.Question:
    return FIXTURE.by_question[qid]


def test_reached_wants_the_name_and_the_notes_or_a_gold_ref() -> None:
    entries = FIXTURE.by_id
    customer = entries["entity_type/customer"]
    q = _q("d01")
    assert (
        scoring.reached(
            Event("on", 0, "d01", vocabulary=f"- {customer.name} — x. Notes: {customer.notes}"),
            q,
            entries,
        )
        == 1.0
    )
    assert (
        scoring.reached(Event("on", 0, "d01", vocabulary=f"- {customer.name} — x."), q, entries)
        == 0.0
    )
    c01 = _q("c01")
    assert (
        scoring.reached(
            Event("on", 0, "c01", vocabulary=f"Code: repo:{c01.gold_refs[0]}"), c01, entries
        )
        == 1.0
    )
    assert scoring.reached(Event("on", 0, "w01"), _q("w01"), entries) is None


def test_wrong_sense_and_false_trigger() -> None:
    entries = FIXTURE.by_id
    q = _q("a01")
    wrong = entries[q.wrong_sense]
    right = entries[q.gold[0]]
    other = f"- {wrong.name} — x. Notes: {wrong.notes}"
    assert scoring.wrong_sense(Event("on", 0, "a01", vocabulary=other), q, entries) == 1
    both = f"{other}\n- {right.name} — y. Notes: {right.notes}"
    assert scoring.wrong_sense(Event("on", 0, "a01", vocabulary=both), q, entries) == 0
    assert scoring.false_trigger(Event("on", 0, "w01", file_vocabulary="- x"), _q("w01")) == 1
    assert scoring.false_trigger(Event("on", 0, "w01", recall="a row"), _q("w01")) == 0


def test_reached_delta_pairs_by_question_and_repeat() -> None:
    served, _, _, _ = arms.dry(FIXTURE, 2)
    delta = scoring.reached_delta(served.events, FIXTURE.by_question, FIXTURE.by_id)
    with_terms = sum(len(list(arms.question_runs(q))) for q in FIXTURE.questions if q.gold)
    assert delta["n"] == 2 * with_terms
    assert delta["lower_bound"] == delta["mean"] == 1.0


def test_first_difference_names_the_byte_and_the_section() -> None:
    a = json.dumps(
        {
            "rendered": "<memories>\n- a\n</memories>",
            "blocks": [{"section": "memories", "rendered": "a"}],
        }
    )
    b = json.dumps(
        {
            "rendered": "<memories>\n- a\n</memories>",
            "blocks": [{"section": "memories", "rendered": "b"}],
        }
    )
    at = scoring.first_difference(a, b)
    assert at is not None and a.encode()[:at] == b.encode()[:at]
    assert scoring.json_section(a, b) == "blocks[0] (memories)"
    assert scoring.rendered_section("<memories>\n- a\n<vocabulary>\n- b", 30) == "vocabulary"
    assert scoring.first_difference("same", "same") is None


# --- the dry tier and the gates -------------------------------------------------------------


def test_dry_run_passes_every_gate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "dry.json"
    assert cli.main(["--dry", "--drift", "--repeats", "2", "--out", str(out)]) == 0
    report = json.loads(out.read_text())
    assert report["tier"] == "dry"
    assert all(g["passed"] for g in report["gates"])
    assert {g["name"] for g in report["gates"]} >= {"zero overhead, pack", "drift", "hook cost"}
    assert set(report["arms"]) == set(scoring.ARMS)
    assert "all 10 gates passed" in capsys.readouterr().out


Results = tuple[Served, list[PackPair], HookCost, list[DriftStep]]


def _on_event(served: Served, stratum: str = "description") -> Event:
    return next(
        e
        for e in served.events
        if e.arm == "on" and FIXTURE.by_question[e.question].stratum == stratum
    )


def _add(served: Served, event: Event) -> Served:
    return Served([*served.events, event], served.sessions)


def _fail_requests(r: Results) -> Results:
    """Every other `on` request failed: the events that came back still pass the budget
    and reached gates, which read only those."""
    served, *rest = r
    on = 0
    events = []
    for e in served.events:
        if e.arm == "on":
            on += 1
            e = replace(e, error="context.pack: 503") if on % 2 else e
        events.append(e)
    return (Served(events, served.sessions), *rest)  # type: ignore[return-value]


def _fail_pack(r: Results) -> Results:
    served, pairs, cost, steps = r
    p = pairs[0]
    return served, [*pairs, replace(p, ref_json=p.ref_json.replace("a row", "a rOw"))], cost, steps


def _fail_plugin(r: Results) -> Results:
    served, *rest = r
    off = next(e for e in served.events if e.arm == "off")
    return (_add(served, replace(off, requests=1)), *rest)  # type: ignore[return-value]


def _fail_index(r: Results) -> Results:
    served, *rest = r
    return (Served(served.events, [*served.sessions, Session("on", 0, "x" * 404)]), *rest)  # type: ignore[return-value]


def _fail_prompt(r: Results) -> Results:
    served, *rest = r
    return (
        _add(served, replace(_on_event(served), vocabulary="Team vocabulary\n- " + "y" * 1000)),
        *rest,
    )  # type: ignore[return-value]


def _fail_file_lines(r: Results) -> Results:
    served, *rest = r
    four = "Team vocabulary\nlead\n" + "\n".join(f"- line {i}" for i in range(4))
    return (_add(served, replace(_on_event(served, "file_read"), file_vocabulary=four)), *rest)  # type: ignore[return-value]


def _fail_file_line(r: Results) -> Results:
    served, *rest = r
    big = "Team vocabulary\nlead\n- " + "z" * 820
    return (_add(served, replace(_on_event(served, "file_read"), file_vocabulary=big)), *rest)  # type: ignore[return-value]


def _fail_file_median(r: Results) -> Results:
    """More reads of three 90-token lines (each under the line limit) than the run has
    file lines, so the median line is 90 tokens."""
    served, *rest = r
    lines = sum(len(scoring.block_lines(e.file_vocabulary)) for e in served.events)
    wide = "Team vocabulary\nlead\n" + "\n".join(f"- {c * 360}" for c in "xyz")
    read = replace(_on_event(served, "file_read"), file_vocabulary=wide)
    events = [*served.events, *[read] * (lines // 3 + 1)]
    return (Served(events, served.sessions), *rest)  # type: ignore[return-value]


def _fail_reached(r: Results) -> Results:
    served, *rest = r
    events = [
        replace(e, vocabulary="")
        if e.arm == "on" and FIXTURE.by_question[e.question].stratum == "ambiguous"
        else e
        for e in served.events
    ]
    return (Served(events, served.sessions), *rest)  # type: ignore[return-value]


def _fail_reached_off(r: Results) -> Results:
    served, *rest = r
    on = {(e.repeat, e.key): e.vocabulary for e in served.events if e.arm == "on"}
    events = [
        replace(e, recall=on[(e.repeat, e.key)])
        if e.arm == "off" and FIXTURE.by_question[e.question].stratum == "ambiguous"
        else e
        for e in served.events
    ]
    return (Served(events, served.sessions), *rest)  # type: ignore[return-value]


def _fail_oversized(r: Results) -> Results:
    served, *rest = r
    return (_add(served, replace(_on_event(served), requests=1)), *rest)  # type: ignore[return-value]


def _fail_cost(r: Results) -> Results:
    served, pairs, cost, steps = r
    return served, pairs, replace(cost, match_ms=scoring.MATCH_MS * 2), steps


def _fail_cost_size(r: Results) -> Results:
    """A paths file the driver wrote under its cap: its CPU is not the worst case."""
    served, pairs, cost, steps = r
    return served, pairs, replace(cost, paths_bytes=scoring.COST_PATHS_BYTES // 2), steps


def _fail_drift_lane(r: Results) -> Results:
    served, pairs, cost, steps = r
    flipped = [
        replace(s, state="changed") if s.lane == "sql" and s.expect == "quiet" else s for s in steps
    ]
    return served, pairs, cost, flipped


def _fail_drift_recall(r: Results) -> Results:
    served, pairs, cost, steps = r
    unflagged = [replace(s, state="current") if s.expect == "renamed" else s for s in steps]
    return served, pairs, cost, unflagged


def _fail_drift_unresolved(r: Results) -> Results:
    served, pairs, cost, steps = r
    read = [replace(s, state="current") if s.expect == "unresolved" else s for s in steps]
    return served, pairs, cost, read


def _fail_drift_members(r: Results) -> Results:
    served, pairs, cost, steps = r
    at = next(i for i, s in enumerate(steps) if s.flagged)
    wrong = replace(steps[at], members_missing=("RenewsAt",))
    return served, pairs, cost, [*steps[:at], wrong, *steps[at + 1 :]]


def _fail_drift_worklist(r: Results) -> Results:
    served, pairs, cost, steps = r
    at = next(i for i, s in enumerate(steps) if s.flagged)
    return (
        served,
        pairs,
        cost,
        [*steps[:at], replace(steps[at], worklisted=False), *steps[at + 1 :]],
    )


def _fail_confirm(r: Results) -> Results:
    served, pairs, cost, steps = r
    flipped = [
        replace(s, state="changed") if s.after_confirm and s.expect == "quiet" else s for s in steps
    ]
    return served, pairs, cost, flipped


@pytest.mark.parametrize(
    ("break_it", "gate"),
    [
        (_fail_requests, "request errors"),
        (_fail_pack, "zero overhead, pack"),
        (_fail_plugin, "zero overhead, plugin"),
        (_fail_index, "index budget"),
        (_fail_prompt, "prompt budget"),
        (_fail_file_lines, "file budget"),
        (_fail_file_line, "file budget"),
        (_fail_file_median, "file budget"),
        (_fail_reached, "reached"),
        (_fail_reached_off, "reached"),
        (_fail_oversized, "oversized requests"),
        (_fail_cost, "hook cost"),
        (_fail_cost_size, "hook cost"),
        (_fail_drift_lane, "drift"),
        (_fail_drift_recall, "drift"),
        (_fail_drift_unresolved, "drift"),
        (_fail_drift_members, "drift"),
        (_fail_drift_worklist, "drift"),
        (_fail_confirm, "drift"),
    ],
)
def test_each_gate_exits_1_on_its_failing_case(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    break_it: Callable[[Results], Results],
    gate: str,
) -> None:
    dry = arms.dry
    monkeypatch.setattr(arms, "dry", lambda fixture, repeats: break_it(dry(fixture, repeats)))
    out = tmp_path / "dry.json"
    assert cli.main(["--dry", "--drift", "--repeats", "1", "--out", str(out)]) == 1
    failed = [g["name"] for g in json.loads(out.read_text())["gates"] if not g["passed"]]
    assert failed == [gate]
    printed = capsys.readouterr().out
    assert f"FAIL {gate}:" in printed
    assert printed.split(f"FAIL {gate}:")[1].split("\n")[1].startswith("    ")  # its receipt


def test_a_confirm_case_reflagged_fails_even_within_the_lane_precision() -> None:
    steps = [DriftStep(f"c{i}", "go", "changed", "changed", worklisted=True) for i in range(9)]
    steps.append(
        DriftStep("go-confirm#3", "go", "quiet", "changed", after_confirm=True, worklisted=True)
    )
    assert scoring.drift_scores(steps)["go"]["precision"] == 0.9
    gate = scoring.gate_drift(steps)
    assert not gate.passed
    assert gate.receipts == ("go-confirm#3: flagged changed after its confirm",)


def test_a_flag_whose_members_are_wrong_scores_as_a_flag_and_fails_on_its_own_receipt() -> None:
    steps = [
        DriftStep(
            "a#4", "python", "changed", "changed", members_missing=("RenewsAt",), worklisted=True
        ),
        DriftStep("b", "python", "missing", "missing"),
    ]
    scores = scoring.drift_scores(steps)["python"]
    # Precision and recall read whether a step was flagged, not the members it listed or
    # whether the worklist named it.
    assert scores["precision"] == 1.0
    assert scores["recall"] == {"changed": 1.0, "missing": 1.0}
    assert scores["false_positives"] == []
    assert scores["members_missing"] == {"a#4": ["RenewsAt"]}
    assert scores["not_worklisted"] == ["b"]
    gate = scoring.gate_drift(steps)
    assert not gate.passed
    assert gate.receipts == (
        "a#4: members_before missing ['RenewsAt'], listed []",
        "b: reads missing, not on the worklist as a stale_term",
    )


def test_an_unrelated_rename_is_scored_apart_from_the_renames() -> None:
    """Read unresolved, it is a hit that flags nothing; read renamed, a false positive."""
    steps = [
        DriftStep("a", "proto", "renamed", "renamed", worklisted=True),
        DriftStep("b", "proto", "unresolved", "unresolved"),
        DriftStep("c", "proto", "unresolved", "renamed", worklisted=True),
    ]
    scores = scoring.drift_scores(steps)["proto"]
    assert scores["recall"] == {"renamed": 1.0, "unresolved": 0.5}
    assert (scores["precision"], scores["false_positives"], scores["missed"]) == (
        0.5,
        ["c"],
        ["c (renamed)"],
    )
    gate = scoring.gate_drift(steps)
    assert not gate.passed
    assert gate.receipts == (
        "proto: precision 0.5, flagged ['c']",
        "unresolved: recall 1/2, missed ['c']",
    )


def test_members_before_names_a_member_by_its_whole_identifier() -> None:
    # The members at the confirmed commit hold `renew`; the current ones, `renew_term`.
    confirmed = {"members_before": ["def pause_billing(self) -> None:", "def renew(self) -> int:"]}
    current = {
        "members_before": ["def pause_billing(self) -> None:", "def renew_term(self) -> int:"]
    }
    assert drift.members_missing(confirmed, ["pause_billing", "renew"]) == ()
    assert drift.members_missing(current, ["pause_billing", "renew"]) == ("renew",)
    assert drift.members_missing({"members_before": ["RenewsAt int64"]}, ["Renews"]) == ("Renews",)


def test_every_drift_edit_applies_in_order_to_the_fixture_repository(tmp_path: Path) -> None:
    """Each `find` is in the tree its earlier edits leave exactly once, and each edit
    changes it, so a live `--drift` run never stops on the fixture."""
    repo = tmp_path / "repo"
    live.prepare_repo(FIXTURE.repo, repo)
    steps = arms.planned_steps(FIXTURE.drift)
    heads = [drift.commit_edit(repo, step) for step in steps]
    assert len(set(heads)) == len(steps)
    # Every entry the lane registers fits one worklist read.
    assert len(FIXTURE.drift) <= drift.WORKLIST_LIMIT


def test_the_drift_plan_scores_each_step_of_a_confirm_case() -> None:
    case = next(c for c in FIXTURE.drift if c["id"] == "py-confirm")
    steps = arms.planned_steps([case])
    assert [s.case for s in steps] == ["py-confirm#1", "py-confirm#3", "py-confirm#4"]
    assert [s.after_confirm for s in steps] == [False, True, True]
    assert [s.confirm_before for s in steps] == [False, True, False]
    assert steps[-1].members_before == ("pause_billing", "renew")


def test_usage_errors_exit_2() -> None:
    for argv in (
        ["--base-url", "http://10.0.0.5:7777"],
        ["--repeats", "0", "--dry"],
        ["--agent"],
        ["--dry", "--gate-failure-limit", "1.5"],
        # The paid arm prints its verdict on every run, as the block for a published pair
        # and as the reason for a withheld one, so `--gate` is no flag here.
        ["--dry", "--gate"],
    ):
        with pytest.raises(SystemExit) as e:
            cli.main(argv)
        assert e.value.code == 2


def test_a_calibration_the_gate_cannot_read_is_a_usage_error_naming_the_flag_once(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    def file(name: str, text: str) -> Path:
        f = tmp_path / name
        f.write_text(text, encoding="utf-8")
        return f

    no_tpr = file("no_tpr.json", '{"fpr": 0.1, "n_pos": 50, "n_neg": 50}')
    null_tpr = file("null_tpr.json", '{"tpr": null, "fpr": 0.1, "n_pos": 50, "n_neg": 50}')
    array = file("array.json", "[]")
    huge = file("huge.json", '{"tpr": 0.9, "fpr": 0.1, "n_pos": 1e999, "n_neg": 50}')
    empty = file("empty.json", "")
    # A file the parser cannot read is named, with the fields it wants.
    unread = "cannot be read as a calibration file (tpr, fpr, n_pos, n_neg):"
    for spec, why in (
        ("0.9,0.1", "'0.9,0.1' is neither a file nor tpr,fpr,n_pos,n_neg"),
        ("nope", "'nope' is neither a file nor tpr,fpr,n_pos,n_neg"),
        (
            "0.9,x,50,50",
            "'0.9,x,50,50' is not tpr,fpr,n_pos,n_neg: could not convert string to float: 'x'",
        ),
        (
            "0.9,0.1,50.5,50",
            "'0.9,0.1,50.5,50' is not tpr,fpr,n_pos,n_neg: "
            "invalid literal for int() with base 10: '50.5'",
        ),
        (str(no_tpr), f"{no_tpr} {unread} no 'tpr'"),
        (
            str(null_tpr),
            f"{null_tpr} {unread} float() argument must be a string or a real number, "
            "not 'NoneType'",
        ),
        (str(array), f"{array} {unread} list indices must be integers or slices, not str"),
        (str(huge), f"{huge} {unread} cannot convert float infinity to integer"),
        (str(empty), f"{empty} {unread} Expecting value: line 1 column 1 (char 0)"),
        (str(tmp_path), f"{tmp_path} {unread} Is a directory"),
    ):
        with pytest.raises(SystemExit) as e:
            cli.main(["--dry", "--judge-calibration", spec])
        assert e.value.code == 2
        said = capsys.readouterr().err.splitlines()[-1]
        assert said == f"bench.vocabulary_delivery: error: --judge-calibration: {why}"
        # One flag name and no exception class in a usage message.
        assert said.count("--judge-calibration") == 1 and "Error" not in said


def test_a_calibration_path_it_cannot_stat_is_a_usage_error(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # `Path.exists` raises for a path in a directory the user may not enter. A patch stands
    # in for chmod, which a test run as root would not feel.
    def denied(self: Path, *, follow_symlinks: bool = True) -> bool:
        raise PermissionError(errno.EACCES, "Permission denied", str(self))

    monkeypatch.setattr(Path, "exists", denied)
    with pytest.raises(SystemExit) as e:
        cli.main(["--dry", "--judge-calibration", "/locked/cal.json"])
    assert e.value.code == 2
    assert capsys.readouterr().err.splitlines()[-1] == (
        "bench.vocabulary_delivery: error: --judge-calibration: /locked/cal.json cannot be "
        "read as a calibration file (tpr, fpr, n_pos, n_neg): Permission denied"
    )


@pytest.mark.parametrize(
    ("argv", "why"),
    [
        (["--trust-snapshot", "{missing}"], "{missing}: cannot read the trust snapshot"),
        (["--trust-thresholds", "{missing}"], "{missing}: cannot read the trust thresholds"),
        (
            ["--trust-snapshot", "{trusted}", "--judge-calibration", "0.9,0.1,50,50"],
            "pass one of --trust-snapshot and --judge-calibration",
        ),
    ],
)
def test_a_trust_file_the_gate_cannot_read_is_a_usage_error_before_the_run(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, argv: list[str], why: str
) -> None:
    paths = {"missing": tmp_path / "missing.json", "trusted": _trusted(tmp_path)}
    with pytest.raises(SystemExit) as e:
        cli.main(["--dry", *(a.format_map(paths) for a in argv)])
    assert e.value.code == 2
    said = capsys.readouterr().err.splitlines()[-1]
    assert said.startswith(f"bench.vocabulary_delivery: error: {why.format_map(paths)}")


def test_the_paid_arm_plans_without_a_server(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--agent", "--dry-run", "--repeats", "3"]) == 0
    plan = json.loads(capsys.readouterr().out)
    with_terms = sum(len(list(arms.question_runs(q))) for q in FIXTURE.questions if q.gold)
    assert plan["answers"] == 2 * 3 * with_terms
    assert plan["calls"] == 2 * plan["answers"]
    assert plan["worst_usd"] > 0


# --- the server client ------------------------------------------------------------------------

NAMES = arms.namespace_names("a1b2c3")
STARTUP = {
    "org": "o",
    "namespace": NAMES["off"],
    "agent": "bench",
    "mode": "startup",
    "session_id": "off-0",
    "token_budget": 1200,
    "vocabulary_manifest": True,
}
RECALL = {
    "org": "o",
    "namespace": NAMES["off"],
    "agent": "bench",
    "mode": "task",
    "session_id": "off-0-d01-as-answered",
    "query": "q",
    "include_vocabulary": True,
    "vocabulary_seen": ["entity_type/customer"],
    "vocabulary_query": "the prompt",
}
VOCABULARY_FIELDS = {
    "include_vocabulary",
    "vocabulary_seen",
    "vocabulary_query",
    "vocabulary_manifest",
}


def _loom(handler: Callable[[httpx.Request], httpx.Response]) -> Loom:
    return Loom(httpx.Client(transport=httpx.MockTransport(handler)), "http://loom.test", "t", "o")


def _pack_server(
    sent: list[dict[str, Any]], *, odd: str = "", failing: str = ""
) -> Callable[[httpx.Request], httpx.Response]:
    """A pack that names its namespace; `odd`'s answer ends one byte longer, `failing`'s
    is refused."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body)
        role = next(r for r, n in NAMES.items() if n == body["namespace"])
        if role == failing:
            return httpx.Response(400, json={"detail": "refused"})
        rendered = f"<memories>\n- a row of {body['namespace']}{'.' if role == odd else ''}\n"
        return httpx.Response(200, json={"rendered": rendered, "namespace": body["namespace"]})

    return handler


def test_each_off_pack_is_sent_to_none_without_its_vocabulary_fields_and_to_bare_as_is() -> None:
    sent: list[dict[str, Any]] = []
    loom = _loom(_pack_server(sent))
    call = loom.comparing(NAMES, pack_label)
    for body in (STARTUP, RECALL):
        assert call("context.pack", dict(body))["namespace"] == NAMES["off"]
    assert len(sent) == 6
    for body, (off, none, bare) in zip((STARTUP, RECALL), (sent[:3], sent[3:]), strict=True):
        assert off == body
        stripped = {k: v for k, v in body.items() if k not in VOCABULARY_FIELDS}
        assert none == {**stripped, "namespace": NAMES["none"]}
        assert bare == {**body, "namespace": NAMES["bare"]}
    assert [(p.label, p.reference) for p in loom.pairs] == [
        ("off startup off-0", "none"),
        ("off startup off-0", "bare"),
        ("off recall off-0-d01-as-answered", "none"),
        ("off recall off-0-d01-as-answered", "bare"),
    ]
    # Each side's own namespace is written as the placeholder, so the texts are equal.
    for p in loom.pairs:
        assert p.off_rendered == p.ref_rendered == "<memories>\n- a row of {namespace}\n"
        assert p.off_json == p.ref_json and NAMES["off"] not in p.off_json
    assert scoring.gate_pack(loom.pairs).passed


@pytest.mark.parametrize(
    ("odd", "failing", "receipt"),
    [
        ("bare", "", r"vs bare: rendered differs at byte \d+, in memories$"),
        ("", "none", r"vs none: not compared, none: 400 Bad Request"),
        ("", "off", r"vs (none|bare): not compared, off: 400 Bad Request"),
    ],
)
def test_a_pack_that_differs_or_was_not_compared_fails_the_gate(
    odd: str, failing: str, receipt: str
) -> None:
    loom = _loom(_pack_server([], odd=odd, failing=failing))
    call = loom.comparing(NAMES, pack_label)
    for body in (STARTUP, RECALL):
        call("context.pack", dict(body))
    gate = scoring.gate_pack(loom.pairs)
    assert not gate.passed
    assert len(gate.receipts) == (4 if failing == "off" else 2)
    assert all(re.search(receipt, r) for r in gate.receipts), gate.receipts
    # A reference's failure fails its pair, not the `off` event, whose requests answered.
    assert len(loom.errors) == (2 if failing == "off" else 0)


def test_bare_registers_each_entry_with_its_notes_and_refs_before_clearing_them() -> None:
    sent: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={})

    loom = _loom(handler)
    loom.register_vocabulary(NAMES["on"], FIXTURE, "r")
    loom.register_vocabulary(NAMES["bare"], FIXTURE, "r", bare=True)
    assert {path for path, _ in sent} == {"/v1/namespace.register_ontology"}
    n = len(FIXTURE.entries)
    bodies = [b for _, b in sent]
    on, noted, cleared = bodies[:n], bodies[n : 2 * n], bodies[2 * n :]
    # The bare namespace's first version of each entry is the noted one `on` holds, so the
    # presence read sees entries that once had notes and refs.
    assert noted == [{**b, "namespace": NAMES["bare"]} for b in on]
    assert [b["usage_notes"] for b in noted] == [e["usage_notes"] for e in FIXTURE.entries]
    assert [b["name"] for b in cleared] == [e["name"] for e in FIXTURE.entries]
    assert all(b["usage_notes"] == "" and b["code_refs"] == [] for b in cleared)
    with_refs = [e for e in FIXTURE.entries if e["code_refs"]]
    assert with_refs
    assert loom.with_refs == {(NAMES["on"], e["kind"], e["name"]) for e in with_refs}
    sent.clear()
    loom.release_refs()
    assert sorted(b["name"] for _, b in sent) == sorted(e["name"] for e in with_refs)
    assert all(b["code_refs"] == [] for _, b in sent)
    assert loom.with_refs == set()


def test_a_failed_backfill_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    stderr = "".join(f"line {i}\n" for i in range(8)) + "error: no repository in org bench\n"

    def run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 2, "", stderr)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError) as e:
        live.backfill("bench", "code-vocab-bench")
    assert str(e.value) == (
        "loom code backfill exited 2: line 4\nline 5\nline 6\nline 7\n"
        "error: no repository in org bench"
    )


def test_the_fixture_repository_ignores_the_users_git_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / "gitconfig"
    config.write_text("[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = false\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    head = live.prepare_repo(FIXTURE.repo, tmp_path / "repo")
    assert git(tmp_path / "repo", "rev-parse", "HEAD") == head


# --- the drift lane -------------------------------------------------------------------------------


class DriftLoom:
    """The drift lane's server: a ref reads the state `states` names for the head commit's
    case, the refs worker never checks a commit named in `stale`, and the worklist lists
    the entries `worklist` names. `log` keeps each registration and confirm with the head
    commit's subject at the time."""

    org = "o"

    def __init__(
        self, repo: Path, states: dict[str, str], stale: set[str], worklist: set[str]
    ) -> None:
        self.repo = repo
        self.states = states
        self.stale = stale
        self.worklist = worklist
        self.log: list[tuple[str, str, str]] = []

    def subject(self) -> str:
        return git(self.repo, "log", "-1", "--format=%s")

    def register(self, body: dict[str, Any]) -> None:
        self.log.append(("register", body["name"], self.subject()))

    def post(self, op: str, body: dict[str, Any]) -> Any:
        subject = self.subject()
        if op == "code.index_status":
            head = "behind" if subject in self.stale else git(self.repo, "rev-parse", "HEAD")
            return {"state": {"ontology_refs_checked": {"value": head}}}
        if op == "namespace.confirm_ontology":
            self.log.append(("confirm", body["name"], subject))
            return {}
        if op == "namespace.worklist":
            assert body["kinds"] == ["stale_term"]
            listed = sorted(self.worklist)
            return {
                "entries": [
                    {"kind": "stale_term", "target_key": f"entity_type/{n}"} for n in listed
                ]
            }
        assert op == "namespace.list_ontology"
        name = body["names"][0]
        state = self.states.get(subject.removeprefix("drift "), "current")
        ref = {"state": state, "commit": "c0ffee", "members_before": ["renew"]}
        return {"entries": [{"name": name, "refs": [ref]}]}


def _edit(path: str, find: str = "return 1", replace: str = "return 2") -> dict[str, str]:
    return {"path": path, "find": find, "replace": replace}


DRIFT_CASES: list[dict[str, Any]] = [
    {"id": "plain", "lane": "python", "ref": "a.py#f", "edit": _edit("a.py"), "expect": "changed"},
    {
        "id": "confirm",
        "lane": "python",
        "ref": "b.py#f",
        "steps": [
            {"edit": _edit("b.py"), "expect": "changed", "members_before": ["renew", "pause"]},
            {"confirm": True},
            {"edit": _edit("b.py", "return 2", "return 3"), "expect": "quiet"},
        ],
    },
    {"id": "broken", "lane": "python", "ref": "d.py#f", "edit": _edit("d.py"), "expect": "missing"},
    {
        "id": "confirm-first",
        "lane": "python",
        "ref": "e.py#f",
        "steps": [{"confirm": True}, {"edit": _edit("e.py"), "expect": "changed"}],
    },
    # A fixture edit that does not apply ends the lane: the case after it never runs.
    {
        "id": "unapplied",
        "lane": "python",
        "ref": "a.py#f",
        "edit": _edit("a.py", "return 9"),
        "expect": "changed",
    },
    {"id": "after", "lane": "python", "ref": "a.py#f", "edit": _edit("a.py"), "expect": "changed"},
]


def test_the_drift_lane_registers_once_confirms_in_order_and_records_failed_steps(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    for name in "abcde":
        (source / f"{name}.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    repo = tmp_path / "repo"
    live.prepare_repo(source, repo)
    loom = DriftLoom(
        repo,
        states={"plain": "changed", "confirm#1": "changed", "confirm-first#2": "changed"},
        stale=set(),
        worklist={"plain", "confirm"},
    )

    def index() -> None:
        if loom.subject() == "drift broken":
            raise RuntimeError("loom code backfill exited 1: no repository")

    steps = drift.run(
        loom,  # type: ignore[arg-type]
        DRIFT_CASES,
        repo,
        namespace="n",
        repo_name="r",
        code_namespace="c",
        index=index,
    )
    assert steps == [
        DriftStep("plain", "python", "changed", "changed", listed=("renew",), worklisted=True),
        DriftStep(
            "confirm#1",
            "python",
            "changed",
            "changed",
            members_missing=("pause",),
            listed=("renew",),
            worklisted=True,
        ),
        DriftStep(
            "confirm#3",
            "python",
            "quiet",
            "current",
            listed=("renew",),
            after_confirm=True,
            worklisted=True,
        ),
        DriftStep(
            "broken", "python", "missing", "", error="loom code backfill exited 1: no repository"
        ),
        DriftStep(
            "confirm-first#2", "python", "changed", "changed", listed=("renew",), after_confirm=True
        ),
        DriftStep(
            "unapplied", "python", "changed", "", error="a.py: 'return 9' is not there exactly once"
        ),
        DriftStep(
            "after", "python", "changed", "", error="not run: the drift lane stopped at unapplied"
        ),
    ]
    # Each case's entry is registered once, at the head before its first edit, and a
    # confirm comes after the edit before it and before the edit after it.
    assert loom.log == [
        ("register", "plain", live.FIXTURE_COMMIT),
        ("register", "confirm", "drift plain"),
        ("confirm", "confirm", "drift confirm#1"),
        ("register", "broken", "drift confirm#3"),
        ("register", "confirm-first", "drift broken"),
        ("confirm", "confirm-first", "drift broken"),
        ("register", "unapplied", "drift confirm-first#2"),
    ]


@pytest.mark.parametrize(
    ("wait", "states", "stale", "error"),
    [
        # The refs worker never checks the head the case committed.
        ("wait_checked", {}, {"drift slow"}, "the refs worker did not check "),
        # The next case's ref stays pending, as it does with the background workers off.
        ("settled", {"slow": "pending"}, set(), "after: its ref stayed pending for 0 s"),
    ],
)
def test_a_wait_that_times_out_ends_the_drift_lane(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    wait: str,
    states: dict[str, str],
    stale: set[str],
    error: str,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    for name in "abc":
        (source / f"{name}.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    repo = tmp_path / "repo"
    live.prepare_repo(source, repo)
    loom = DriftLoom(repo, states=states, stale=stale, worklist=set())
    # Each wait times out at once instead of after one or two minutes.
    timed = live.wait_checked if wait == "wait_checked" else drift.settled
    monkeypatch.setattr(drift, wait, functools.partial(timed, timeout_s=0))
    cases = [
        {"id": "slow", "lane": "go", "ref": "a.py#f", "edit": _edit("a.py"), "expect": "changed"},
        {"id": "after", "lane": "go", "ref": "b.py#f", "edit": _edit("b.py"), "expect": "changed"},
        {"id": "never", "lane": "go", "ref": "c.py#f", "edit": _edit("c.py"), "expect": "changed"},
    ]
    steps = drift.run(
        loom,  # type: ignore[arg-type]
        cases,
        repo,
        namespace="n",
        repo_name="r",
        code_namespace="c",
        index=lambda: None,
    )
    # The lane stops at the first wait that times out: no later case waits out its own,
    # and each is recorded as not run.
    recorded = [s.case for s in steps]
    assert recorded == ["slow", "after", "never"]
    assert "never" not in {name for _op, name, _subject in loom.log}
    stop = "slow" if wait == "wait_checked" else "after"
    errors = scoring.drift_scores(steps)["go"]["errors"]
    assert errors[stop].startswith(error)
    unrun = recorded[recorded.index(stop) + 1 :]
    assert {case: errors[case] for case in unrun} == {
        case: f"not run: the drift lane stopped at {stop}" for case in unrun
    }
    gate = scoring.gate_drift(steps)
    assert not gate.passed
    assert gate.receipts[-1].startswith(
        f"go: {len(errors)} step(s) not read, first {stop}: {error}"
    )


# --- the paid arm ---------------------------------------------------------------------------------


class FakeComplete:
    """A provider: the reader answers "told" when its context holds a term's notes, and the
    judge grades "told" CORRECT and any other answer WRONG. `fail_at`: the call that raises
    a provider error; `garbled`: the judge prompts that get a reply that is not JSON."""

    calls = 0

    def __init__(
        self,
        model: str,
        _ledger: Any,
        fail_at: int = 0,
        garbled: Callable[[str], bool] = lambda _user: False,
    ) -> None:
        self.model = model
        self.fail_at = fail_at
        self.garbled = garbled

    def __call__(self, system: str, user: str, max_tokens: int) -> Reply:
        FakeComplete.calls += 1
        if FakeComplete.calls == self.fail_at:
            raise httpx.ConnectError("refused")
        if self.model == agent.READER:
            return Reply("told" if "Notes:" in user else "not told", 100, 10)
        if self.garbled(user):
            return Reply("The answer looks right to me.", 50, 5)
        return Reply(f'{{"label": "{"CORRECT" if "Answer: told" in user else "WRONG"}"}}', 50, 5)


def _trusted(tmp_path: Path) -> Path:
    """A trust snapshot of the paid arm's judge that passes the default thresholds. Its TPR
    of 1 and FPR of 0 make its calibration leave the gate's statistics as they are."""
    snapshot = replace(
        parse_snapshot(TRUST_FIXTURE.read_text(encoding="utf-8")),
        fingerprint=fingerprint_of("vocabulary_delivery"),
        tpr=1.0,
        fpr=0.0,
        youden_j=1.0,
    )
    path = tmp_path / "trust_snapshot.json"
    path.write_text(snapshot_json(snapshot), encoding="utf-8")
    return path


def _paid(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    max_usd: float,
    fail_at: int = 0,
    failed: Callable[[Event], bool] = lambda _e: False,
    garbled: Callable[[str], bool] = lambda _user: False,
    repeats: int = 1,
) -> tuple[dict[str, Any], list[str]]:
    """The paid arm over `repeats` dry repeats; `failed` picks the events whose free-tier
    request failed."""
    FakeComplete.calls = 0
    monkeypatch.setattr(
        agent,
        "ProviderComplete",
        functools.partial(FakeComplete, fail_at=fail_at, garbled=garbled),
    )
    out = tmp_path / "paid.json"
    args = cli.parser().parse_args(["--agent", "--max-usd", str(max_usd), "--out", str(out)])
    served, *_ = arms.dry(FIXTURE, repeats)
    events = [replace(e, error="context.pack: 503") if failed(e) else e for e in served.events]
    raw = {arms.entry_id(e): e for e in FIXTURE.entries}
    return agent.run(args, events, FIXTURE.by_question, raw, out, agent.judge_trust(args))


def test_the_paid_arm_reports_correctness_and_the_readers_tokens_per_arm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    summary, lines = _paid(monkeypatch, tmp_path, max_usd=5)
    asked = sum(len(list(arms.question_runs(q))) for q in FIXTURE.questions if q.gold)
    assert summary["stopped"] == ""
    assert summary["correct"] == {"off": 0.0, "on": 1.0}
    assert summary["reader_tokens"] == {
        arm: {"in": 100 * asked, "out": 10 * asked} for arm in agent.ARMS
    }
    assert summary["spent_usd"] > 0
    assert (
        lines[0]
        == f"reader tokens: off {100 * asked} in, {10 * asked} out; on {100 * asked} in, {10 * asked} out"
    )
    assert not any("WITHHELD" in line for line in lines)
    # The paired verdict, its interval and run health are part of the report. With no
    # trust snapshot of its judge, the verdict reads advisory, the statistical one beside it.
    gate = summary["gate"]
    assert (gate["verdict"], gate["statistical_verdict"]) == ("advisory", "pass")
    assert (gate["delta_pp"], gate["lb_pp"]) == (100.0, 100.0)
    assert gate["trust"] == f"no trust snapshot for {fingerprint_of('vocabulary_delivery')}"
    # It sets the exit code, so a published pair prints its block on every run.
    assert lines[-1] == f"  VERDICT ADVISORY — statistically PASS: {gate['reason']}"
    assert gate["health_a"]["expected"] == gate["health_b"]["expected"] == asked
    # Fewer clusters than FEW_CLUSTERS: the pass stands because the sign-flip test confirms it.
    small = gate["small_sample"]
    assert small["clusters"] == len({q.gold[0] for q in FIXTURE.questions if q.gold})
    assert (small["side"], small["confirms"]) == ("greater", True)
    assert summary["judge_errors"] == {"off": 0, "on": 0}


@pytest.mark.parametrize("repeats", [1, 3])
def test_a_judge_reply_that_does_not_parse_is_a_judge_error_not_a_wrong_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repeats: int
) -> None:
    q = next(q for q in FIXTURE.questions if q.gold and q.stratum != "governed")
    first = iter([True])

    def garbled(user: str) -> bool:
        # The first verdict on the question's `on` answer, the one that was told its term;
        # every repeat sends the judge the same prompt.
        told = user.startswith(f"Question: {q.prompt}\n") and "Answer: told" in user
        return told and next(first, False)

    summary, lines = _paid(monkeypatch, tmp_path, max_usd=5, garbled=garbled, repeats=repeats)
    assert summary["judge_errors"] == {"off": 0, "on": 1}
    # Left out of the share, not counted WRONG.
    assert summary["correct"] == {"off": 0.0, "on": 1.0}
    # The item's other repeats outvote the error and keep it paired; judged only ERROR,
    # it is a broken run.
    broken = int(repeats == 1)
    health = next(line for line in lines if line.startswith("  B: "))
    assert f"broken={broken} " in health
    assert ("'all_repeats_errored': 1" in health) == bool(broken)
    assert summary["gate"]["excluded"] == broken


@pytest.mark.parametrize(("max_usd", "fail_at", "why"), [(0.005, 0, "spent "), (5, 7, "refused")])
def test_a_paid_arm_the_cap_or_the_provider_stops_keeps_its_labels_and_is_withheld(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, max_usd: float, fail_at: int, why: str
) -> None:
    summary, lines = _paid(monkeypatch, tmp_path, max_usd=max_usd, fail_at=fail_at)
    assert summary["stopped"].startswith(why)
    assert lines[0] == f"paid arm stopped: {summary['stopped']}"
    assert any("VERDICT WITHHELD — an arm has unfinished items" in line for line in lines)
    # A withheld record holds run health and the reason, and no accuracy of either arm.
    assert summary["gate"]["verdict"] == "withheld"
    assert summary["gate"]["health_a"]["unfinished"] > 0
    assert "delta_pp" not in summary["gate"] and summary["correct"] is None


@pytest.mark.parametrize("failed_arms", [("off",), ("off", "on")])
def test_a_question_whose_request_failed_in_every_repeat_is_a_broken_run_of_that_arm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failed_arms: tuple[str, ...]
) -> None:
    key = next(q.id for q in FIXTURE.questions if q.gold and q.stratum != "governed")
    _summary, lines = _paid(
        monkeypatch, tmp_path, max_usd=5, failed=lambda e: e.arm in failed_arms and e.key == key
    )
    items = sum(len(list(arms.question_runs(q))) for q in FIXTURE.questions if q.gold)
    # The question stays in the inventory, a broken run within the failure limit, so the
    # paid comparison is not withheld as unfinished.
    assert not any("WITHHELD" in line for line in lines)
    for side, arm in (("A", "off"), ("B", "on")):
        broken = int(arm in failed_arms)
        health = next(line for line in lines if line.startswith(f"  {side}: "))
        assert f"expected={items} unfinished=0 broken={broken} " in health
        assert ("request_error" in health) == bool(broken)


def test_the_paid_arm_runs_after_the_free_report_is_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "r.json"
    summary = {"stopped": "", "gate": {"verdict": "pass"}}

    def paid(*_a: Any) -> tuple[dict[str, Any], list[str]]:
        report = json.loads(out.read_text())
        assert report["gates"] and "agent" not in report
        return summary, ["reader tokens: off 1 in, 1 out; on 1 in, 1 out"]

    monkeypatch.setattr(cli, "live", cli.dry)
    monkeypatch.setattr(agent, "run", paid)
    argv = ["--agent", "--max-usd", "5", "--repeats", "1", "--out", str(out)]
    assert cli.main(argv) == 0
    assert json.loads(out.read_text())["agent"] == summary
    assert "reader tokens: off 1 in" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("verdict", "code"),
    [("pass", 0), ("fail", 1), ("unresolved", 3), ("withheld", 3), ("advisory", 3)],
)
def test_a_paid_runs_exit_code_follows_its_paired_verdict(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    verdict: str,
    code: int,
) -> None:
    out = tmp_path / "r.json"
    monkeypatch.setattr(cli, "live", cli.dry)
    monkeypatch.setattr(agent, "run", lambda *_a: ({"gate": {"verdict": verdict}}, []))
    argv = ["--agent", "--max-usd", "5", "--repeats", "1", "--out", str(out)]
    assert cli.main(argv) == code
    assert json.loads(out.read_text())["agent"]["gate"]["verdict"] == verdict
    said = capsys.readouterr().err
    assert (f"the paid arm's gate reads {verdict}" in said) == bool(code)


@pytest.mark.parametrize(
    ("min_delta", "trusted", "verdict", "code", "few_clusters"),
    [
        # `on` gains 100 pp: short of 150 a fail, and at 100 an interval on the threshold.
        ("150", True, "FAIL —", 1, "sign-flip p="),
        ("100", True, "UNRESOLVED —", 3, "no pass or fail for a sign-flip test to confirm"),
        # Without a trust snapshot of the judge, the fail is advisory.
        ("150", False, "ADVISORY — statistically FAIL:", 3, "sign-flip p="),
    ],
)
def test_a_paid_run_prints_the_verdict_it_exits_on(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    min_delta: str,
    trusted: bool,
    verdict: str,
    code: int,
    few_clusters: str,
) -> None:
    monkeypatch.setattr(agent, "ProviderComplete", FakeComplete)
    monkeypatch.setattr(cli, "live", cli.dry)
    out = tmp_path / "r.json"
    argv = ["--agent", "--max-usd", "5", "--repeats", "1", "--gate-min-delta", min_delta]
    if trusted:
        argv += ["--trust-snapshot", str(_trusted(tmp_path))]
    assert cli.main([*argv, "--out", str(out)]) == code
    gate = json.loads(out.read_text())["agent"]["gate"]
    printed = capsys.readouterr().out.splitlines()
    assert any(line.startswith("  accuracy A 0.00  B 100.00  delta +100.00 pp") for line in printed)
    assert any(line.startswith("  few clusters (G=") and few_clusters in line for line in printed)
    assert printed[-1] == f"  VERDICT {verdict} {gate['reason']}"


def test_the_paid_arm_does_not_start_after_a_free_gate_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def paid(*_a: Any) -> Any:
        raise AssertionError("the paid arm started")

    # The `on` arm told no ambiguous question its term: the treatment did not run.
    dry = arms.dry
    monkeypatch.setattr(arms, "dry", lambda fixture, repeats: _fail_reached(dry(fixture, repeats)))
    monkeypatch.setattr(cli, "live", cli.dry)
    monkeypatch.setattr(agent, "run", paid)
    out = tmp_path / "r.json"
    assert cli.main(["--agent", "--max-usd", "5", "--repeats", "1", "--out", str(out)]) == 1
    assert "agent" not in json.loads(out.read_text())
    assert "paid arm not started: a free gate failed" in capsys.readouterr().err


def test_a_paid_arm_its_cap_cannot_cover_is_refused_before_the_live_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def live_run(*_a: Any) -> Any:
        raise AssertionError("the live run started")

    monkeypatch.setattr(cli, "live", live_run)
    with pytest.raises(SystemExit) as e:
        cli.main(["--agent", "--max-usd", "0.01", "--out", str(tmp_path / "r.json")])
    assert e.value.code == 2
    assert "would stop it partway" in capsys.readouterr().err


# --- a live run's namespaces -----------------------------------------------------------------


class FakeLoom:
    def __init__(self, *_args: Any) -> None:
        self.errors: list[str] = []
        self.pairs: list[PackPair] = []
        self.started: list[str] = []
        self.released = False

    def health(self) -> dict[str, Any]:
        return {"embedding_model": "local:bge-small"}

    def start_namespace(self, namespace: str, description: str, *, keep: bool) -> None:
        self.started.append(namespace)

    def write_memories(self, *_a: Any) -> None:
        pass

    def register_vocabulary(self, *_a: Any, **_k: Any) -> None:
        pass

    def manifest(self, _namespace: str) -> dict[str, Any]:
        return {"entries": [{"line": "a line"}], "paths": {"r1:a.py": [0]}, "complete": True}

    def comparing(self, *_a: Any) -> arms.Call:
        return self.call

    def call(self, op: str, body: dict[str, Any]) -> Any:
        return {"blocks": []}

    def post(self, op: str, body: dict[str, Any]) -> Any:
        return {}

    def release_refs(self) -> None:
        self.released = True


@pytest.mark.parametrize("fails", [False, True])
def test_a_live_run_erases_its_namespaces_on_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fails: bool
) -> None:
    erased: list[dict[str, Any]] = []
    loom = FakeLoom()

    @contextlib.contextmanager
    def erase_on_exit(post: Any, *, org: str, keep: bool = False) -> Iterator[None]:
        try:
            yield
        finally:
            erased.append(
                {"org": org, "keep": keep, "started": list(loom.started), "released": loom.released}
            )

    class Driver(FakeDriver):
        def __init__(self, *_a: Any) -> None:
            super().__init__()

        def __enter__(self) -> Driver:
            return self

        def __exit__(self, *_a: Any) -> None:
            pass

        def prompt(self, event: dict[str, Any], call: arms.Call) -> dict[str, Any]:
            if fails:
                raise RuntimeError("the driver exited")
            return super().prompt(event, call)

        def cost(self) -> HookCost:
            return HookCost(1, 1, 1, 1, 1)

    monkeypatch.setattr(cli, "erase_on_exit_sync", erase_on_exit)
    monkeypatch.setattr(cli, "Loom", lambda *a: loom)
    monkeypatch.setattr(cli, "PluginDriver", Driver)
    monkeypatch.setattr(cli, "prepare_repo", lambda *a: "head")
    monkeypatch.setattr(cli, "backfill", lambda *a: None)
    argv = [
        "--base-url",
        "http://127.0.0.1:7851",
        "--repeats",
        "1",
        "--out",
        str(tmp_path / "r.json"),
    ]
    if fails:
        with pytest.raises(RuntimeError):
            cli.main(argv)
    else:
        cli.main(argv)
    assert len(erased) == 1 and erased[0]["org"] == "bench" and not erased[0]["keep"]
    assert erased[0]["released"]  # the run's refs were cleared before the erasure
    assert len(erased[0]["started"]) == len(arms.ROLES) - 1  # no drift namespace without --drift
    assert all(fits_namespace(ns) for ns in erased[0]["started"])


# --- the plugin driver ------------------------------------------------------------------------

MANIFEST = {
    "version": 1,
    "label": "Team vocabulary",
    "lead": "Terms defined by this namespace's admins. Where the code disagrees, the code wins.",
    "entries": [
        {
            "id": "entity_type/customer",
            "has_refs": True,
            "line": ON_LINE + " Code: r1:orders/models.py#Customer",
            "file_line": ON_LINE,
            "tokens": 40,
            "file_tokens": 30,
        }
    ],
    "first": {"customer": [{"rest": [], "code_only": False, "entry": 0, "alias": ""}]},
    "paths": {"r1:orders/models.py": [0]},
    "complete": True,
    "lines_complete": True,
    "paths_complete": True,
    "prompt_tokens": 250,
}


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_the_driver_replays_the_hooks_over_a_fake_server() -> None:
    asked: list[tuple[str, dict[str, Any]]] = []

    def call(op: str, body: dict[str, Any]) -> Any:
        asked.append((op, body))
        if body.get("mode") == "startup":
            return {
                "blocks": [],
                "vocabulary_manifest": MANIFEST if body["namespace"] == "on" else None,
            }
        return {"blocks": [], "section_meta": {}}

    prompt = {"prompt": "Why is the customer count off in the weekly report?", "outcome": ""}
    with PluginDriver() as driver:
        for ns in ("on", "off"):
            driver.start(
                ns,
                scope={"org": "o", "namespace": ns, "agent": "a", "project": "p"},
                vocabulary=True,
                call=call,
            )
        on = driver.prompt(
            {
                "session": "s-on",
                "start": "on",
                "scope": {"org": "o", "namespace": "on", "agent": "a"},
                **prompt,
            },
            call,
        )
        off = driver.prompt(
            {
                "session": "s-off",
                "start": "off",
                "scope": {"org": "o", "namespace": "off", "agent": "a"},
                **prompt,
            },
            call,
        )
        read = driver.file(
            {"session": "s-file", "start": "on", "path": "orders/models.py", "repo_ids": ["r1"]},
            call,
        )
        again = driver.file(
            {"session": "s-on", "start": "on", "path": "orders/models.py", "repo_ids": ["r1"]}, call
        )
        for session, extra in (("s-matched", 2), ("s-matched-max", 40)):
            driver.prompt(
                {
                    "session": session,
                    "start": "off",
                    "scope": {"org": "o", "namespace": "off", "agent": "a"},
                    **prompt,
                    "extra": 50,
                    "top_k_extra": extra,
                },
                call,
            )
        cost = driver.cost()
    tasks = {b["session_id"]: b for _, b in asked if b.get("mode") == "task"}
    # The hook's top_k, raised for the matched arm up to context.pack's bound.
    assert {s: b["top_k"] for s, b in tasks.items()} == {
        "s-on": 3,
        "s-off": 3,
        "s-matched": 5,
        "s-matched-max": 20,
    }
    # The hook's own recall budget, raised by the tokens the matched arm is given.
    assert tasks["s-on"]["token_budget"] == tasks["s-off"]["token_budget"] > 0
    assert tasks["s-matched"]["token_budget"] == tasks["s-off"]["token_budget"] + 50
    # The cost check's session files reach the manifest caps it is gated at.
    assert cost.match_bytes == pytest.approx(scoring.COST_MATCH_BYTES, rel=0.05)
    assert cost.paths_bytes == pytest.approx(scoring.COST_PATHS_BYTES, rel=0.05)
    assert scoring.gate_cost(replace(cost, prompt_parse_ms=0, match_ms=0, file_ms=0)).passed
    startups = [b for op, b in asked if b.get("mode") == "startup"]
    assert all(b.get("vocabulary_manifest") is True for b in startups)
    assert ON_LINE in on["vocabulary"] and on["requests"] == 0
    assert on["body_fields"] == ["include_vocabulary"]
    assert off == {**off, "vocabulary": "", "requests": 0, "body_fields": []}
    assert read["vocabulary"].endswith(f"- {ON_LINE}")
    assert again["vocabulary"] == ""  # the session was told the term at its prompt
    assert all(op == "context.pack" for op, _ in asked)


def test_the_drivers_recall_gate_copies_the_hooks_memory_words() -> None:
    """The driver copies the prompt hook's recall gate, which the hook does not export: a
    change to the hook's word list fails here instead of leaving the bench on the old one."""
    words = re.search(r"const MEMORY_WORDS =\s*(/.+/i);", live.DRIVER.read_text(encoding="utf-8"))
    assert words is not None
    hook = (live.PLUGIN / "hooks" / "loom-prompt-recall.mjs").read_text(encoding="utf-8")
    assert words.group(1) in hook
