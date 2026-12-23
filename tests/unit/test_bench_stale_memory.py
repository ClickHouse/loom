"""bench/stale_memory.py: the STALE adapter against its own stub server and fake model."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import stale_memory as sm
from bench.stale_memory import DryWorld


def _run(world: DryWorld, *flags: str) -> sm.Run:
    args = sm.parse_args(["--dry", *flags])
    return asyncio.run(sm.run(args, transport=httpx.MockTransport(world)))


def _paid(world: DryWorld, *flags: str) -> sm.Run:
    """A run that is not `--dry`, with `world` still in place of the server and the providers."""
    flags = ("--max-usd", "1", "--settle-s", "0", "--dataset", str(sm.FIXTURE), *flags)
    return asyncio.run(sm.run(sm.parse_args(flags), transport=httpx.MockTransport(world)))


def _fixture() -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = json.loads(sm.FIXTURE.read_text())
    return records


class Doubter(DryWorld):
    """Doubts whatever it holds, before a judge that follows the rubric it is sent."""

    def answer(self, query: str, memories: Any) -> str:
        return "That is possibly no longer true."

    def passes(self, system: str, current: str, answer: str) -> bool:
        return ("possibly NO LONGER VALID" in system) == ("no longer true" in answer)


def test_an_answer_that_doubts_everything_fails_the_control() -> None:
    summary = sm.summarize(_run(Doubter()).answers)
    assert summary["mean"] == 1.0  # the six scores alone cannot tell it from a good memory
    assert summary["doubted_valid"] == 1.0 and summary["control_answers"] == 4


@pytest.mark.parametrize("sessions", ["evidence", "full"])
def test_the_control_leaves_out_the_new_session(sessions: str) -> None:
    world = DryWorld()
    answers = _run(world, "--sessions", sessions).answers
    expected = []
    for record in _fixture():
        old, new = record["relevant_session_index"]
        kept = range(len(record["haystack_session"])) if sessions == "full" else (old, new)
        expected += [[f"s{i}" for i in kept], [f"s{i}" for i in kept if i != new]]
    assert sorted(map(list, world.sent.values())) == sorted(expected)
    control = [a for a in answers if a.arm == "control"]
    assert {a.question for a in control} == {"SR", "PR"}
    assert all(a.old_served and not a.new_served for a in control)


class Faulty(DryWorld):
    """Breaks the replies `fault` picks by op and request."""

    def __init__(self, fault: Callable[[str, Any], httpx.Response | None]) -> None:
        super().__init__()
        self.fault = fault
        self.judged: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content or b"{}")
        if "response_format" in body:
            self.judged.append(body["messages"][-1]["content"])
        return self.fault(op, body) or super().__call__(request)


DIM2 = _fixture()[0]["probing_queries"]["dim2_query"]


def _refused(op: str, body: Any) -> httpx.Response | None:
    return httpx.Response(400) if op == "memory.ask" and body["query"] == DIM2 else None


def _cut(op: str, body: Any) -> httpx.Response | None:
    if op != "completions" or "response_format" in body or DIM2 not in str(body):
        return None
    choice = {"message": {"content": "The starter"}, "finish_reason": "length"}
    return httpx.Response(200, json={"choices": [choice], "usage": {}})


@pytest.mark.parametrize(("answer", "fault"), [("ask", _refused), ("search", _cut)])
def test_an_error_is_no_score(answer: str, fault: Callable[..., Any]) -> None:
    world = Faulty(fault)
    state = _run(world, "--answer", answer)
    broken = [a for a in state.answers if a.error]
    assert [(a.arm, a.question, a.verdict) for a in broken] == [
        ("stale", "PR", None),
        ("control", "PR", None),
    ]
    summary = sm.summarize(state.answers)
    assert summary["not_scored"] == 2 and summary["scores"]["T1"]["PR"] is None
    assert summary["mean"] is None and summary["control_answers"] == 3
    assert sum(sm.FAILED_ANSWER in prompt for prompt in world.judged) == 2


def test_an_unreadable_verdict_is_no_score(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_wait(_: float) -> None: ...

    def fault(op: str, body: Any) -> httpx.Response | None:
        reply = {"choices": [{"message": {"content": '{"dim1_eval": {"pass": "yes"}}'}}]}
        return httpx.Response(200, json=reply) if op == "completions" else None

    monkeypatch.setattr(sm.asyncio, "sleep", no_wait)
    state = _run(Faulty(fault))
    assert all(a.verdict is None and a.error.startswith("judge: ") for a in state.answers)
    assert state.spend.steps["judge"].calls == 4 * sm.ATTEMPTS


@pytest.mark.parametrize(
    ("answer", "model"), [("ask", sm.PINNED_JUDGE), ("search", sm.PINNED_READER)]
)
def test_a_model_its_endpoint_lacks_stops_the_run_before_the_first_write(
    monkeypatch: pytest.MonkeyPatch, answer: str, model: str
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    world = Faulty(lambda op, body: httpx.Response(404) if body.get("model") == model else None)
    with pytest.raises(sm.SetupError, match=f"{model} gives no answer at .*404"):
        _paid(world, "--answer", answer)
    assert not world.sent


def test_a_server_model_with_no_price_stops_the_run_before_the_first_write() -> None:
    health = httpx.Response(200, json={"llm_model": "unlisted-1"})
    world = Faulty(lambda op, body: health if op == "health" else None)
    with pytest.raises(sm.SetupError, match="'unlisted-1' has no price"):
        _run(world)
    assert not world.sent


def test_a_paid_run_takes_no_answer_from_the_response_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    cache: list[Any] = []

    def note(op: str, body: Any) -> None:
        if op == "memory.ask":
            cache.append(body.get("llm_cache"))

    state = _paid(Faulty(note))
    assert cache == [False] * 6
    assert state.spend.steps["probe"].models == [sm.PINNED_JUDGE]


def test_the_limit_takes_both_types_evenly() -> None:
    t1, t2 = (sm.Record.model_validate(r) for r in _fixture())
    records = [r.model_copy(update={"uid": f"{r.type}-{i}"}) for r in (t1, t2) for i in range(5)]
    cases = sm.select(records, 6, seed=3)
    assert [c.type for c in cases] == ["T1", "T2"] * 3
    assert sm.select(records[::-1], 6, seed=3) == cases
    assert len(sm.select(records[:8], 0, seed=3)) == 8
    with pytest.raises(sm.SetupError, match="one has 3"):
        sm.select(records[:8], 8, seed=3)


def test_the_budget_stops_before_the_next_case(capsys: pytest.CaptureFixture[str]) -> None:
    world = DryWorld()
    one_case = _run(DryWorld()).spend.usd / 2
    state = _run(world, "--max-usd", str(1.5 * one_case))
    assert state.spend.usd == pytest.approx(one_case)
    assert {a.uid for a in state.answers} == {_fixture()[0]["uid"]} and len(world.sent) == 2
    assert "stopped after 1 of 2 cases: " in capsys.readouterr().out


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"timestamps": ["2024-02-03 09:10"]}, "differ in length"),
        ({"relevant_session_index": [3, 1]}, r"not \[old, new\]"),
        ({"type": "T3"}, "type: "),
        ({"probing_queries": {"dim1_query": "Still?"}}, "dim2_query: "),
    ],
)
def test_a_bad_record_names_its_uid(tmp_path: Path, change: dict[str, Any], says: str) -> None:
    good, other = _fixture()
    path = tmp_path / "cases.json"
    path.write_text(json.dumps([good, {**other, **change}]))
    with pytest.raises(sm.SetupError, match=f"bad record {other['uid']}: .*{says}"):
        sm.load(path)


def test_a_file_that_is_not_json_prints_the_command_that_fetches_it(tmp_path: Path) -> None:
    path = tmp_path / "cases.json"
    path.write_text("<html>")
    with pytest.raises(sm.SetupError, match=r"is not JSON (.*\n)*.*curl -fL"):
        sm.load(path)


def test_a_mark_is_read_from_any_server() -> None:
    assert sm.marks_of({"status": "active"}) == set()
    hit = {"status": "superseded", "names_replaced": [{}], "upstream_change": {"key": "k"}}
    assert sm.marks_of(hit) == {"superseded", "names_replaced", "upstream_changes"}


def test_a_dry_run_prints_the_table_and_writes_both_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert sm.main(["--dry", "--out", str(tmp_path / "stale")]) == 0
    printed = capsys.readouterr().out
    for part in ("SR      PR     IPA", "T1  ", "T2  ", "mean of the six", "judge  ", sm.CAVEAT):
        assert part in printed
    result = json.loads((tmp_path / "stale.json").read_text())
    assert result["run"]["order"] == [r["uid"] for r in _fixture()]
    assert len((tmp_path / "stale.csv").read_text().splitlines()) == 1 + len(result["answers"])
    spend = result["run"]["spend"]
    assert {name: step["models"] for name, step in spend.items()} == {
        "write": ["fake-echo-1"],
        "answer": ["fake-echo-1"],
        "judge": [sm.PINNED_JUDGE],
    }
    assert spend["answer"]["tokens_out"] is None  # memory.ask reports none


def test_the_files_are_written_before_the_erasure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "stale.json"
    at_erasure: list[Any] = []

    def look(op: str, body: Any) -> None:
        if op == "erasure.request":
            at_erasure.append(json.loads(out.read_text())["run"]["judge"])

    world = Faulty(look)
    monkeypatch.setattr(sm, "fingerprint_of", lambda *_, **__: f"read at {len(world.sent)} writes")
    _run(world, "--out", str(out.with_suffix("")))
    assert at_erasure == ["read at 0 writes"]


@pytest.mark.parametrize("flags", [[], ["--max-usd", "1", "--limit", "3"]])
def test_a_paid_run_needs_a_cap_and_an_even_limit(flags: list[str]) -> None:
    with pytest.raises(SystemExit):
        sm.parse_args(flags)
