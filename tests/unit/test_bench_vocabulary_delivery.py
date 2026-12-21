"""bench/vocabulary_delivery: the fixture's shapes, the arms' order and serving, the dry tier
end to end, each gate failing on its case, the plugin driver over a fake server, and the
erasure of a live run's namespaces."""

from __future__ import annotations

import contextlib
import json
import shutil
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bench.vocabulary_delivery import __main__ as cli
from bench.vocabulary_delivery import arms, scoring
from bench.vocabulary_delivery.arms import Served, load_fixture
from bench.vocabulary_delivery.live import PluginDriver
from bench.vocabulary_delivery.scoring import DriftStep, Event, HookCost, PackPair, Session
from server.core.naming import fits_namespace
from server.identity.domain.vocabulary_render import shown_tokens

FIXTURE = load_fixture()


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
    for p in matched:
        extra = on[_key(p["session"])]
        assert p["budget"] == arms.RECALL_BUDGET + extra
        assert p["max_chars"] == arms.RECALL_MAX_CHARS + 4 * extra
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
    assert "all 9 gates passed" in capsys.readouterr().out


Results = tuple[Served, list[PackPair], HookCost, list[DriftStep]]


def _on_event(served: Served, stratum: str = "description") -> Event:
    return next(
        e
        for e in served.events
        if e.arm == "on" and FIXTURE.by_question[e.question].stratum == stratum
    )


def _add(served: Served, event: Event) -> Served:
    return Served([*served.events, event], served.sessions)


def _long(n: int) -> str:
    return "Team vocabulary\nlead\n" + "\n".join(f"- {'word ' * n}" for _ in range(1))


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


def _fail_drift_lane(r: Results) -> Results:
    served, pairs, cost, steps = r
    flipped = [
        replace(s, state="changed") if s.lane == "sql" and s.expect == "quiet" else s for s in steps
    ]
    return served, pairs, cost, flipped


def _fail_confirm(r: Results) -> Results:
    served, pairs, cost, steps = r
    flipped = [
        replace(s, state="changed") if s.after_confirm and s.expect == "quiet" else s for s in steps
    ]
    return served, pairs, cost, flipped


@pytest.mark.parametrize(
    ("break_it", "gate"),
    [
        (_fail_pack, "zero overhead, pack"),
        (_fail_plugin, "zero overhead, plugin"),
        (_fail_index, "index budget"),
        (_fail_prompt, "prompt budget"),
        (_fail_file_lines, "file budget"),
        (_fail_file_line, "file budget"),
        (_fail_reached, "reached"),
        (_fail_reached_off, "reached"),
        (_fail_oversized, "oversized requests"),
        (_fail_cost, "hook cost"),
        (_fail_drift_lane, "drift"),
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
    steps = [DriftStep(f"c{i}", "go", "changed", "changed") for i in range(9)]
    steps.append(DriftStep("go-confirm#3", "go", "quiet", "changed", after_confirm=True))
    assert scoring.drift_scores(steps)["go"]["precision"] == 0.9
    gate = scoring.gate_drift(steps)
    assert not gate.passed
    assert gate.receipts == ("go-confirm#3: flagged changed after its confirm",)


def test_a_flag_whose_members_are_wrong_is_no_hit() -> None:
    steps = [
        DriftStep("a#4", "python", "changed", "changed", members_ok=False),
        DriftStep("b", "python", "missing", "missing"),
    ]
    scores = scoring.drift_scores(steps)["python"]
    assert scores["precision"] == 0.5
    assert scores["recall"] == {"changed": 0.0, "missing": 1.0}


def test_the_drift_plan_scores_each_step_of_a_confirm_case() -> None:
    case = next(c for c in FIXTURE.drift if c["id"] == "py-confirm")
    steps = arms.planned_steps([case])
    assert [s.case for s in steps] == ["py-confirm#1", "py-confirm#3", "py-confirm#4"]
    assert [s.after_confirm for s in steps] == [False, True, True]
    assert [s.confirm_before for s in steps] == [False, True, False]
    assert steps[-1].members_before == ("pause_billing", "renew")


def test_usage_errors_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    for argv in (["--base-url", "http://10.0.0.5:7777"], ["--repeats", "0", "--dry"], ["--agent"]):
        with pytest.raises(SystemExit) as e:
            cli.main(argv)
        assert e.value.code == 2


def test_the_paid_arm_plans_without_a_server(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--agent", "--dry-run", "--repeats", "3"]) == 0
    plan = json.loads(capsys.readouterr().out)
    with_terms = sum(len(list(arms.question_runs(q))) for q in FIXTURE.questions if q.gold)
    assert plan["answers"] == 2 * 3 * with_terms
    assert plan["calls"] == 2 * plan["answers"]
    assert plan["worst_usd"] > 0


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

    prompt = {
        "prompt": "Why is the customer count off in the weekly report?",
        "outcome": "",
        "budget": 600,
        "max_chars": 1600,
    }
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
    startups = [b for op, b in asked if b.get("mode") == "startup"]
    assert all(b.get("vocabulary_manifest") is True for b in startups)
    assert ON_LINE in on["vocabulary"] and on["requests"] == 0
    assert on["body_fields"] == ["include_vocabulary"]
    assert off == {**off, "vocabulary": "", "requests": 0, "body_fields": []}
    assert read["vocabulary"].endswith(f"- {ON_LINE}")
    assert again["vocabulary"] == ""  # the session was told the term at its prompt
    assert all(op == "context.pack" for op, _ in asked)
