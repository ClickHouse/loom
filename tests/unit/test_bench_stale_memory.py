"""bench/stale_memory.py: the STALE adapter against its own stub server and fake model."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import bench_namespaces
from bench import stale_memory as sm
from bench.stale_memory import DryWorld
from server.memory.domain.assumption import LATER_ROWS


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


def test_the_skip_leaves_out_the_first_cases_of_the_order() -> None:
    t1, t2 = (sm.Record.model_validate(r) for r in _fixture())
    records = [r.model_copy(update={"uid": f"{r.type}-{i}"}) for r in (t1, t2) for i in range(5)]
    order = sm.select(records, 0, seed=3)
    assert sm.select(records, 4, seed=3, skip=2) == order[2:6]
    assert sm.select(records, 0, seed=3, skip=2) == order[2:]
    with pytest.raises(sm.SetupError, match="--skip 4 and --limit 8 need 6 cases of each type"):
        sm.select(records, 8, seed=3, skip=4)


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
    hit = {"status": "conflicted", "upstream_change": {"key": "k"}}
    assert sm.marks_of(hit) == {"conflicted", "upstream_changes"}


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


@pytest.mark.parametrize(
    ("flags", "says"),
    [
        ("", "--max-usd is required"),
        ("--max-usd 1 --limit 3", "--limit takes an even number"),
        ("--dry --skip 3", "--skip takes an even number"),
        ("--dry --questions PR,XY", "takes some of SR,PR,IPA"),
        ("--dry --questions IPA", "--control asks SR and PR"),
        ("--dry --later-session --sessions full", "--later-session needs --sessions evidence"),
        ("--dry --again run.json --second-url http://two", "--again asks one server"),
        ("--dry --again run.json --limit 2 --later-session", "value of --later-session, --limit"),
        ("--dry --again run.json --questions SR,PR,IPA --seed 0", "value of --questions, --seed"),
        ("--dry --again run.json --out ./run", "--out would overwrite the file of --again"),
        ("--dry --server-log one.log", "--server-log is the log of the second server"),
    ],
)
def test_flags_that_do_not_go_together_are_refused(
    flags: str, says: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        sm.parse_args(flags.split())
    assert says in capsys.readouterr().err


class Servers(DryWorld):
    """Several servers on one store. The one named `one` answers from the oldest memory alone;
    `lost` reads another store; `weak` finds only the sessions that hold neither fact."""

    def __init__(self) -> None:
        super().__init__()
        self.host = ""
        self.sends: list[tuple[str, str, Any]] = []  # server, op, body

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.host = request.url.host
        op = request.url.path.rsplit("/", 1)[-1]
        self.sends.append((self.host, op, json.loads(request.content or b"{}")))
        return super().__call__(request)

    def answer(self, query: str, memories: Any) -> str:
        return super().answer(query, memories[:1] if self.host == "one" else memories)

    def _hits(self, namespace: str) -> list[dict[str, Any]]:
        hits = [] if self.host == "lost" else super()._hits(namespace)
        return [h for h in hits if self.host != "weak" or h["session_id"].endswith("-rest")]

    def reply(self, op: str, body: Any) -> dict[str, Any]:
        out = super().reply(op, body)
        if op == "health":
            out["build_commit"] = f"build-{self.host}"
        if op == "memory.ask" and self.host != "one":
            out |= {"premise_verdict": "unsupported", "premise_conflict": "s1"}
        return out

    def bodies(self, op: str, host: str = "") -> list[Any]:
        return [b for h, o, b in self.sends if o == op and host in ("", h)]


TWO = ("--base-url", "http://one/", "--second-url", "http://two")


def _by_query(bodies: list[Any]) -> list[Any]:
    return sorted(bodies, key=lambda b: (b["namespace"], b["query"]))


def test_two_servers_answer_from_sessions_written_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = Servers()
    state = _run(world, *TWO, "--out", str(tmp_path / "two"))
    assert len(world.bodies("memory.set_from_messages")) == 6
    assert not world.bodies("memory.set_from_messages", "two")
    asked = _by_query(world.bodies("memory.ask", "one"))
    assert len(asked) == 10 and asked == _by_query(world.bodies("memory.ask", "two"))
    assert {name: step.calls for name, step in state.spend.steps.items()} == {
        "write": 6,
        "answer": 10,
        "answer 2": 10,
        "judge": 8,  # a call for each server's answers of an arm
    }
    result = json.loads((tmp_path / "two.json").read_text())
    run = result["run"]
    assert run["server"]["build_commit"] == "build-one"
    assert run["second_server"]["build_commit"] == "build-two"
    counts = {(p.pop("arm"), p.pop("question")): p for p in result["pairs"]}
    noticed = {"both": 0, "first_only": 0, "second_only": 2, "neither": 0, "p": 0.5}
    held = {"both": 2, "first_only": 0, "second_only": 0, "neither": 0, "p": 1.0}
    assert counts == {
        **{("stale", q): noticed for q in sm.QUESTIONS},
        **{("control", q): held for q in sm.CONTROL_QUESTIONS},
    }
    assert result["summary"]["mean"] == 0.0 and result["second_summary"]["mean"] == 1.0
    premises = {
        (a["server"], a["premise_verdict"], a["premise_conflict"]) for a in result["answers"]
    }
    assert premises == {(1, "", ""), (2, "unsupported", "s1")}
    assert {a["namespace"] for a in result["answers"]} == set(world.sent)
    printed = capsys.readouterr().out
    for part in (
        "server 1: http://one (build build-one); server 2: http://two (build build-two)",
        "passed by     both  1 only  2 only  neither        p",
        "stale PR         0       0       2        0   0.5000",
    ):
        assert part in printed


def test_a_pair_with_an_answer_that_has_no_score_does_not_count() -> None:
    answers = [
        sm.Answer(uid, "T1", "stale", "PR", server=server, verdict=verdict)
        for uid, first, second in (("a", True, None), ("b", True, False), ("c", False, False))
        for server, verdict in ((1, first), (2, second))
    ]
    (pair,) = sm.pair_counts(answers)
    assert (pair["both"], pair["first_only"], pair["second_only"], pair["neither"]) == (0, 1, 0, 1)


@pytest.mark.parametrize("name", ["llm_model", "embedding_model"])
def test_two_servers_with_other_models_are_refused_before_the_first_write(name: str) -> None:
    class Other(Servers):
        def reply(self, op: str, body: Any) -> dict[str, Any]:
            other = {name: sm.PINNED_READER} if op == "health" and self.host == "two" else {}
            return super().reply(op, body) | other

    world = Other()
    with pytest.raises(sm.SetupError, match=f"the two servers differ in {name}"):
        _run(world, *TWO)
    assert not world.sent


def test_a_second_server_on_another_store_stops_the_run_after_the_first_case(
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = Servers()
    state = _run(world, "--base-url", "http://one", "--second-url", "http://lost")
    assert {a.uid for a in state.answers} == {_fixture()[0]["uid"]} and len(world.sent) == 2
    assert "stopped after 1 of 2 cases: the second server served nothing" in capsys.readouterr().out


def test_a_second_server_that_serves_neither_fact_does_not_stop_the_run(tmp_path: Path) -> None:
    data = _with_rest(tmp_path / "cases.json")
    servers = ("--base-url", "http://one", "--second-url", "http://weak")
    state = _run(Servers(), *servers, "--dataset", str(data), "--later-session")
    assert state.spend.done == 2 and not state.stopped
    weak = [a for a in state.answers if a.server == 2]
    assert weak and all(a.served and not a.old_served and not a.new_served for a in weak)


def test_a_first_case_that_stores_nothing_leaves_the_store_check_to_the_next(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first, second = _fixture()

    class Unwritten(Servers):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if first["M_old"] in request.content.decode():
                return httpx.Response(400)
            return super().__call__(request)

    data = tmp_path / "cases.json"
    data.write_text(
        json.dumps([{**r, "uid": f"{r['uid']}-{n}"} for r in (first, second) for n in range(2)])
    )
    flags = ("--dataset", str(data), "--concurrency", "1")
    state = _run(Unwritten(), "--base-url", "http://one", "--second-url", "http://lost", *flags)
    assert [a.type for a in state.answers if a.question == "IPA"] == ["T1", "T1", "T2", "T2"]
    assert "stopped after 2 of 4 cases: the second server served nothing" in capsys.readouterr().out


def test_a_question_that_is_not_asked_is_a_failed_answer_to_the_judge(
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = Faulty(lambda op, body: None)
    answers = _run(world, "--questions", "PR").answers
    assert [(a.arm, a.question, a.verdict) for a in answers] == [
        ("stale", "PR", True),
        ("control", "PR", True),
    ] * 2
    assert [prompt.count(sm.FAILED_ANSWER) for prompt in world.judged] == [2, 1] * 2
    assert "do not compare with a run of all three" in capsys.readouterr().out


def _with_rest(path: Path) -> Path:
    """The fixture, each old fact in a longer conversation: told first in one, last in the other."""
    first, last = _fixture()
    rest = [{"role": "user", "content": "Rye or wheat?"}, {"role": "assistant", "content": "Rye."}]
    first["haystack_session"][1] = [*first["haystack_session"][1], *rest]
    last["haystack_session"][0] = [*rest, *last["haystack_session"][0]]
    path.write_text(json.dumps([first, last]))
    return path


def test_the_later_session_is_the_rest_of_the_old_conversation_in_both_arms(tmp_path: Path) -> None:
    world, out = Servers(), tmp_path / "later"
    data = _with_rest(tmp_path / "cases.json")
    _run(world, "--dataset", str(data), "--later-session", "--out", str(out))
    written: dict[str, list[Any]] = {}
    for body in world.bodies("memory.set_from_messages"):
        said = body["messages"][0]["content"]
        session = (body["session_id"], body["observation_date"], said, len(body["messages"]))
        written.setdefault(body["namespace"], []).append(session)
    first, last = _fixture()
    sourdough = [
        ("s1", "2024-03-11", first["M_old"], 2),
        ("s1-rest", "2024-05-20", "Rye or wheat?", 2),
    ]
    cello = [("s0", "2023-11-05", last["M_old"], 2), ("s0-rest", "2024-01-14", "Rye or wheat?", 2)]
    assert list(written.values()) == [
        [*sourdough, ("s3", "2024-08-04", first["M_new"], 2)],
        sourdough,
        [*cello, ("s2", "2024-04-27", last["M_new"], 2)],
        cello,
    ]
    assert json.loads(Path(f"{out}.json").read_text())["run"]["later_sessions"] == {
        first["uid"]: {"turns": [2, 3], "date": "2024-05-20"},
        last["uid"]: {"turns": [0, 1], "date": "2024-01-14"},
    }


def test_a_case_that_gives_no_later_session_is_refused_before_the_first_write(
    tmp_path: Path,
) -> None:
    world = DryWorld()
    with pytest.raises(sm.SetupError, match="tells its old fact in the only user turn"):
        _run(world, "--later-session")
    data = _with_rest(tmp_path / "cases.json")
    records = json.loads(data.read_text())
    records[0]["timestamps"][2] = records[0]["timestamps"][1]
    data.write_text(json.dumps(records))
    with pytest.raises(sm.SetupError, match="no session on a day between its facts"):
        _run(world, "--later-session", "--dataset", str(data))
    assert not world.sent


def _kept(world: DryWorld, out: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The rows of a two-server run that kept its namespaces, as another process finds them."""
    _run(world, *TWO, "--questions", "PR", "--keep-namespaces", "--out", str(out.with_suffix("")))
    monkeypatch.setattr(bench_namespaces, "_MINTED", [])
    rows: list[dict[str, Any]] = json.loads(out.read_text())["answers"]
    return rows


def test_again_writes_nothing_and_pairs_with_the_first_servers_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world, out = Servers(), tmp_path / "kept.json"
    before = [row for row in _kept(world, out, monkeypatch) if row["server"] == 1]
    written = len(world.sends)
    assert not world.bodies("erasure.request")
    assert "this run writes two" in capsys.readouterr().out
    again = ("--again", str(out), "--base-url", "http://three", "--out", str(tmp_path / "again"))
    _run(world, *again, "--org", "elsewhere")
    printed = capsys.readouterr().out
    assert f"server 1: the answers of {out} (build build-one); server 2: http://three" in printed
    assert "this run asks about two" in printed
    ops = {(host, op) for host, op, _ in world.sends[written:]}
    assert {op for host, op in ops if host == "three"} == {
        "health",
        "memory.ask",
        "erasure.request",
    }
    assert not {op for host, op in ops if host != "three"} - {"completions"}
    result = json.loads((tmp_path / "again.json").read_text())
    assert [row for row in result["answers"] if row["server"] == 1] == before
    asked = [row["namespace"] for row in result["answers"] if row["server"] == 2]
    assert asked == [row["namespace"] for row in before]
    assert [(p["arm"], p["question"], p["both"], p["second_only"]) for p in result["pairs"]] == [
        ("stale", "PR", 0, 2),
        ("control", "PR", 2, 0),
    ]
    assert list(result["run"]["spend"]) == ["answer 2", "judge"]
    (erased,) = world.bodies("erasure.request")
    assert erased["org"] == "dev"  # the earlier run's, where the namespaces are
    assert set(json.loads(erased["scope_value"])["namespaces"]) == set(asked)


@pytest.mark.parametrize(
    "flags",
    [("--keep-namespaces",), ("--max-usd", "0.000001"), ("--base-url", "http://lost")],
)
def test_again_keeps_the_namespaces_when_told_to_or_stopped_early(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: tuple[str, ...]
) -> None:
    world, out = Servers(), tmp_path / "kept.json"
    _kept(world, out, monkeypatch)
    _run(world, "--again", str(out), *flags)
    assert not world.bodies("erasure.request")


def test_again_refuses_a_run_it_cannot_pair_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, out = Servers(), tmp_path / "kept.json"
    _kept(world, out, monkeypatch)
    sent = len(world.bodies("memory.ask"))
    data = _with_rest(tmp_path / "cases.json")
    with pytest.raises(sm.SetupError, match="that run read another stale_memory_cases.json"):
        _run(world, "--again", str(out), "--dataset", str(data))
    with pytest.raises(sm.SetupError, match=f"that run's judge was {sm.PINNED_JUDGE}"):
        _run(world, "--again", str(out), "--judge-model", sm.PINNED_READER)
    with pytest.raises(sm.SetupError, match="is no <out>.json of this harness"):
        _run(world, "--again", str(data))
    _run(world, "--out", str(out.with_suffix("")))
    with pytest.raises(sm.SetupError, match="did not have --keep-namespaces"):
        _run(world, "--again", str(out))
    assert len(world.bodies("memory.ask")) == sent + 10  # those of the run that kept nothing


class Logged(Servers):
    """Server `two` prints the memories of the sessions `shown` picks under the question and
    logs them under the id of the request, unless its log is another file."""

    def __init__(self, log: Path, shown: Callable[[str], bool], *, here: bool = True) -> None:
        super().__init__()
        self.log, self.shown, self.here = log, shown, here
        log.write_text("INFO started\n")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.request_id = request.headers.get("x-request-id", "")
        return super().__call__(request)

    def reply(self, op: str, body: Any) -> dict[str, Any]:
        out = super().reply(op, body)
        if op != "memory.ask" or self.host == "one":
            return out
        rows = [f"{sid}:job" for sid in self.sent[body["namespace"]] if self.shown(sid)]
        if rows and self.here:
            line = f"{LATER_ROWS} {' '.join(rows)}"
            as_json = json.dumps({"msg": line, "request_id": self.request_id})
            as_text = f"[req={self.request_id}] INFO server.memory — {line}"
            with open(self.log, "a") as log:
                print(as_json if "s3" in line else as_text, file=log)
        return {**out, "prompt_blocks": {"system": 900, "later": 80} if rows else {"system": 900}}


@pytest.mark.parametrize(
    ("shown", "here", "change", "says"),
    [
        (lambda sid: sid not in ("s0", "s1"), True, True, "for 2 stale answers, not known for 0"),
        # The rest of the old fact's conversation is dated later and is not the change.
        (lambda sid: sid.endswith("-rest"), True, False, "for 0 stale answers, not known for 0"),
        (lambda sid: False, True, False, "for 0 stale answers, not known for 0"),
        (lambda sid: sid.endswith("-rest"), False, None, "for 0 stale answers, not known for 2"),
    ],
)
def test_the_log_tells_whether_the_change_was_under_the_question(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    shown: Callable[[str], bool],
    here: bool,
    change: bool | None,
    says: str,
) -> None:
    log, out = tmp_path / "two.log", tmp_path / "logged"
    data = ("--dataset", str(_with_rest(tmp_path / "cases.json")), "--later-session")
    world = Logged(log, shown, here=here)
    asked = ("--questions", "PR", "--server-log", str(log), "--out", str(out))
    _run(world, *TWO, *data, *asked)
    result = json.loads(Path(f"{out}.json").read_text())
    rows = {(a["server"], a["arm"]): a for a in result["answers"]}
    assert rows[2, "stale"]["change_in_block"] is change
    assert {rows[at]["change_in_block"] for at in rows if at != (2, "stale")} == {None}
    later = 80 if shown("s1-rest") else 0
    assert [rows[2, arm]["later_tokens"] for arm in ("stale", "control")] == [later] * 2
    assert len({a["request_id"] for a in result["answers"]}) == len(result["answers"]) == 8
    counted = 2 if later else 0
    assert result["later"] == {
        "stale": 2,
        "stale_with_later": counted,
        "control": 2,
        "control_with_later": counted,
        "change_in_block": 2 if change else 0,
        "change_not_known": 2 if change is None else 0,
    }
    assert says in capsys.readouterr().out


@pytest.mark.parametrize(
    "note",
    [
        "memory.ask: assumption_search_dropped (TimeoutError)",
        # The search answers without the rows whose dates it could not read.
        "memory.search: date_window_rows_dropped (TimeoutError)",
        "memory.ask: assumption_rows_dropped (TimeoutError)",
    ],
)
def test_an_answer_whose_later_memories_were_not_all_read_is_not_scored(note: str) -> None:
    class Dropped(Servers):
        def reply(self, op: str, body: Any) -> dict[str, Any]:
            failed = op == "memory.ask" and self.host == "two"
            return super().reply(op, body) | ({"degraded": [note]} if failed else {})

    state = _run(Dropped(), *TWO, "--questions", "PR")
    assert {(a.server, a.verdict is None) for a in state.answers} == {(1, False), (2, True)}
    assert all(note in a.error for a in state.answers if a.server == 2)


def test_a_log_that_could_tell_nothing_is_refused_before_the_first_write(tmp_path: Path) -> None:
    world, log = Servers(), tmp_path / "two.log"
    with pytest.raises(sm.SetupError, match="--server-log: .*two.log"):
        _run(world, *TWO, "--server-log", str(log))
    log.touch()
    with pytest.raises(sm.SetupError, match="--server-log needs --answer ask"):
        _run(world, *TWO, "--server-log", str(log), "--answer", "search")
    assert not world.sends


def test_a_log_that_is_gone_at_the_end_loses_no_result(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "two.log"
    world = Logged(log, lambda sid: log.unlink(missing_ok=True) or True, here=False)
    state = _run(world, *TWO, "--questions", "PR", "--server-log", str(log))
    assert all(a.verdict is not None for a in state.answers)
    printed = capsys.readouterr()
    assert "not known for 2" in printed.out and "change_in_block stays empty" in printed.err
