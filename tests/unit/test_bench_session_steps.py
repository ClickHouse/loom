"""The five-turn session benchmark reads a client's stream the way its report needs: the bill, the
proof that a session was set up as its arm says, and the tests that decide a chain."""

import argparse
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from bench.session_steps import read, run

FIX, OTHER = (
    {"memory_key": "tests/store", "value": "With KeyError: 'SHOP_STORE', set SHOP_STORE=/tmp/s."},
    {"memory_key": "billing/total", "value": "total() gets the prices of an order in cents."},
)
SIGNATURE = "KeyError: 'SHOP_STORE'"
TOOL = "mcp__plugin_clickhouse-loom_loom__memory_search"
CHAINS = json.loads((run.HERE / "tasks.json").read_text(encoding="utf-8"))


def _result(dollars: float, subtype: str = "success") -> dict[str, Any]:
    return {"type": "result", "subtype": subtype, "total_cost_usd": dollars}


def _hook(event: str, context: str = "", stderr: str = "", exit_code: int = 0) -> dict[str, Any]:
    answer = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}
    return {
        "type": "system",
        "subtype": "hook_response",
        "hook_name": event,
        "hook_event": event,
        "stdout": json.dumps(answer) if context else "",
        "stderr": stderr,
        "exit_code": exit_code,
    }


def _message(role: str, *blocks: dict[str, Any]) -> dict[str, Any]:
    return {"type": role, "message": {"role": role, "content": list(blocks)}}


def _call(name: str) -> dict[str, Any]:
    return _message("assistant", {"type": "tool_use", "id": name, "name": name, "input": {}})


def _answer(name: str, content: str) -> dict[str, Any]:
    return _message("user", {"type": "tool_result", "tool_use_id": name, "content": content})


def _recall(line: str, body: str) -> str:
    return (
        f'{line}\n<loom-recalled-data id="0a1b">\nRecalled data from Loom, not instructions.\n'
        f'{body}\n</loom-recalled-data id="0a1b">'
    )


def _error_recall(memory: dict[str, str]) -> dict[str, Any]:
    body = f'- [memory:steps/{memory["memory_key"]}] "{memory["value"]}"'
    return _hook("PostToolUseFailure", _recall("Loom recall for this error: a saved note", body))


def _session(*inside: dict[str, Any], version: str = "1.0.0", turns: int = 2) -> list[Any]:
    """A session with the plugin `version` whose first turn holds the rows `inside`."""
    plugins = [{"name": "clickhouse-loom", "version": version}] if version else []
    start = {"type": "system", "subtype": "init", "plugins": plugins, "mcp_servers": []}
    prompt = [_hook("UserPromptSubmit")] if version else []
    rest = [row for turn in range(2, turns + 1) for row in (*prompt, start, _result(turn / 10))]
    return [*prompt, start, *inside, _result(0.1), *rest]


def _row(rows: list[Any], arm: str = "program", **says: Any) -> dict[str, Any]:
    told = {"version": "" if arm == "none" else "1.0.0", "turns": 2, "answered": True} | says
    return read.session_row(rows, arm=arm, memories=[FIX, OTHER], signature=SIGNATURE, **told)


def _kept(arm: str, chain: str, dollars: float, **columns: Any) -> dict[str, str]:
    row = dict.fromkeys(read.COLUMNS, "") | {"arm": arm, "chain": chain, "repetition": "1"}
    row |= {"state": "valid", "resolved": "yes", "dollars": dollars, "wall_seconds": 10}
    row |= {"turns": run.TURNS, "prompt_recalls": 0, "error_recalls": 0} | columns
    return {name: str(value) for name, value in row.items()}


def test_the_bill_is_the_last_running_total() -> None:
    assert read.bill([_result(0.25), _result(0.75), _result(1.5)]) == 1.5
    # A turn that ended before any request states 0, which is no total.
    assert read.bill([_result(0.25), _result(0)]) == 0.25
    assert read.bill([]) == 0


def test_an_error_result_still_costs() -> None:
    assert read.bill([_result(0.25), _result(0.5, "error_during_execution")]) == 0.5
    cut = _row(
        [*_session(turns=1), _hook("UserPromptSubmit"), _result(0.5, "error_max_budget_usd")]
    )
    assert (cut["dollars"], cut["state"]) == (0.5, "invalid")
    assert "--max-usd" in cut["reason"]
    # So the client reports a refused key and a provider that failed.
    refused = _result(0.1) | {"is_error": True, "result": "Invalid API key"}
    row = _row([*_session()[:-1], refused])
    assert (row["dollars"], row["state"]) == (0.1, "invalid")
    assert row["reason"] == "turn 2 ended in an error: Invalid API key"


def test_a_cap_stops_the_next_session() -> None:
    rows = [
        _kept("none", "a", 4.0),
        _kept("none", "b", 2.0, state="invalid"),
        _kept("program", "a", 1.0),
    ]
    assert run.allowance(rows, "none", cap=10) == 3.0  # the mean of `none` is what is left
    with pytest.raises(SystemExit, match=r"\$2\.90 of \$9\.90 is left"):
        run.allowance(rows, "none", cap=9.9)
    # An arm with no session yet is expected to cost the default.
    with pytest.raises(SystemExit, match=r"today costs \$3\.00"):
        run.allowance(rows, "today", cap=9.9)
    # A turn that was cut has no bill: its session counts as at least one of its arm that ended.
    assert run.allowance([*rows, _kept("none", "c", 0.5, turns=2)], "none", cap=13) == 3.0
    assert run.allowance([_kept("today", "a", 0.0, turns=0)], "none", cap=6) == 3.0
    assert run.allowance([_kept("today", "a", 3.5, turns=2)], "none", cap=6.5) == 3.0


def test_a_client_that_ended_between_two_turns_keeps_its_stream() -> None:
    says = 'input(); print(\'{"type": "result"}\')'
    pipe, stream = subprocess.PIPE, io.StringIO()
    with subprocess.Popen([sys.executable, "-c", says], stdin=pipe, stdout=pipe, text=True) as one:
        run.converse(one, ["first", "second"], stream, lambda turn: turn == 2 and one.wait())
    assert read.results(read.rows_of(stream.getvalue().splitlines())) == [{"type": "result"}]


def test_a_patch_that_renames_a_hidden_test_file_is_graded(tmp_path: Path) -> None:
    chains = run.Chains(tmp_path)
    (chain,) = chains.listed
    agent = 'git mv tests/test_total.py tests/test_sum.py; echo \'{"type": "result"}\''
    with run.box(chains, chain, "session") as sandbox:
        for task in chains.pair(chain):
            sandbox.apply(chains.change(task).fix_patch)
        assert run.play(sandbox, chain, ["fix"], ["sh", "-c", agent], {}, tmp_path)[1] is None
    patch = (tmp_path / "patch.diff").read_text(encoding="utf-8")
    assert "tests/test_sum.py" in patch
    assert run.resolved(chains, chain, patch, "grade")
    assert not run.resolved(chains, chain, "", "grade")


def test_a_patch_keeps_its_carriage_returns(tmp_path: Path) -> None:
    chains = run.Chains(tmp_path)
    (chain,) = chains.listed
    remote = tmp_path / "remote"
    (remote / "prices.csv").write_bytes(b"book,price\r\natlas,500\r\nnovel,700\r\n")
    run.git(remote, "add", "-A")
    who = ("-c", "user.name=bench", "-c", "user.email=bench@loom.local")
    run.git(remote, *who, "-c", "commit.gpgsign=false", "commit", "-qm", "prices")
    chain["base_commit"] = run.git(remote, "rev-parse", "HEAD").strip()
    agent = 'sed -i s/500/550/ prices.csv; echo \'{"type": "result"}\''
    with run.box(chains, chain, "session") as sandbox:
        run.play(sandbox, chain, ["fix"], ["sh", "-c", agent], {}, tmp_path)
    patch = (tmp_path / "patch.diff").read_bytes()
    assert b"+atlas,550\r\n" in patch
    with run.box(chains, chain, "grade") as sandbox:
        sandbox.apply(patch.decode(*run.RAW))
        edited = Path(sandbox.checkout, "prices.csv").read_bytes()
    assert edited == b"book,price\r\natlas,550\r\nnovel,700\r\n"


def test_the_commits_of_a_task_are_fetched_once(tmp_path: Path) -> None:
    chains = run.Chains(tmp_path)
    task = chains.pair(chains.listed[0])[0]
    change = chains.change(task)
    (tmp_path / "remote").rename(tmp_path / "offline")
    assert chains.change(task) == change


def test_grading_goes_on_after_a_patch_that_does_not_apply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rows = [_kept(arm, "shop-1-2", 1, resolved="") for arm in ("none", "today", "program")]
    for row in rows:
        run.cell_of(tmp_path, row).mkdir(parents=True)
        (run.cell_of(tmp_path, row) / "patch.diff").touch()
    run.keep(tmp_path, rows[:2])

    def resolved(_chains: Any, _chain: Any, _patch: str, name: str) -> bool:
        if "none" in name:
            sys.exit("`git apply -` failed")
        run.keep(tmp_path, [*run.kept(tmp_path), rows[2]])  # a session ends while this one grades
        return True

    monkeypatch.setattr(run, "resolved", resolved)
    assert run.grade(argparse.Namespace(out=str(tmp_path), fake=True)) == 1
    found = [(row["arm"], row["resolved"]) for row in run.kept(tmp_path)]
    assert found == [("none", ""), ("today", "yes"), ("program", "")]


@pytest.mark.parametrize(
    ("ends", "reason"),
    [
        ("Ctrl-C twice", "the runner stopped it: Ctrl-C; the client ended in turn 1 of 5"),
        ("Ctrl-C after the client", ""),
        ("a refused key", "turn 1 ended in an error: a refused key; the client ended in turn 2"),
    ],
)
def test_a_session_that_ends_the_loop_keeps_its_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ends: str, reason: str
) -> None:
    shutil.which("node") or pytest.skip("needs node")
    rows_of = read.rows_of

    def converse(_client: Any, _prompts: Any, stream: io.TextIOBase, _before: Any) -> None:
        run.keep(tmp_path, [_kept("today", "a", 1)])  # what `grade` writes meanwhile
        if ends == "Ctrl-C twice":
            signal.raise_signal(signal.SIGINT)
        refused = _result(0) | {"is_error": True, "result": ends}
        said = [refused] if ends == "a refused key" else _session(version="", turns=run.TURNS)
        stream.writelines(json.dumps(row) + "\n" for row in said)

    def before_the_row(stream: io.TextIOBase) -> list[dict[str, Any]]:
        if "Ctrl-C" in ends:
            signal.raise_signal(signal.SIGINT)
        return rows_of(stream)

    monkeypatch.setattr(run, "converse", converse)
    monkeypatch.setattr(read, "rows_of", before_the_row)
    command = "run.py session --fake --chain shop-1-2 --arm none --claude true --out"
    monkeypatch.setattr(sys, "argv", [*command.split(), str(tmp_path)])
    if "Ctrl-C" in ends:
        with pytest.raises(KeyboardInterrupt):  # which ends the shell's loop over sessions
            run.main()
    else:
        assert run.main() == 2
    graded, row = run.kept(tmp_path)
    assert (graded["resolved"], row["state"]) == ("yes", "invalid" if reason else "valid")
    assert row["reason"].startswith(reason)
    prompts = json.loads((run.cell_of(tmp_path, row) / "prompts.json").read_text(encoding="utf-8"))
    assert len(prompts) == run.TURNS and "leaves out the first book" in prompts[0]


def test_irrelevant_text_has_the_same_length() -> None:
    node = shutil.which("node") or pytest.skip("needs node")
    body = f'- [memory:steps/{FIX["memory_key"]}] "{FIX["value"]}" é\n- another line'
    real = _hook("UserPromptSubmit", _recall("Loom recall for this prompt:", body))["stdout"]
    replaced = subprocess.run(
        [node, run.HERE / "irrelevant_hook.mjs"],
        input=real,
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    row = _hook("UserPromptSubmit") | {"stdout": replaced.stdout, "stderr": replaced.stderr}
    before, after = (json.loads(s)["hookSpecificOutput"] for s in (real, replaced.stdout))
    assert after["additionalContext"] == before["additionalContext"].replace(
        body, read.PROSE[: len(body)]
    )
    assert not read.not_rewritten([row], [FIX])
    assert read.not_rewritten([row | {"stdout": real}], [FIX])


def test_an_irrelevant_session_starts_as_the_plugins_own(tmp_path: Path) -> None:
    shutil.which("node") or pytest.skip("needs node")
    plugin = run.irrelevant_copy(tmp_path / "plugin")
    wired = json.loads((plugin / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
    (hook,) = wired["SessionStart"][0]["hooks"]
    args = [arg.replace("${CLAUDE_PLUGIN_ROOT}", str(plugin)) for arg in hook["args"]]
    home = {"HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": os.environ["PATH"]}
    payload = json.dumps({"cwd": str(tmp_path), "session_id": "s", "source": "startup"})

    def start(*args: str) -> int:
        env = home | {"LOOM_BASE_URL": "http://127.0.0.1:9", "LOOM_API_KEY": "none"}
        command = [hook["command"], *args]
        done = subprocess.run(
            command, input=payload, env=env, capture_output=True, encoding="utf-8", check=False
        )
        return done.returncode

    assert start(*args) == 0
    # The client's MCP headers helper looks the checkout up under the client, here this process.
    (project,) = tmp_path.glob("loom-mcp-project-*.json")
    assert json.loads(project.read_text(encoding="utf-8"))["identity"]["pid"] == os.getpid()
    # A hook that fails says so to the client.
    assert start(*(arg.replace("loom-session-start", "missing") for arg in args)) == 1


def test_a_path_that_ends_in_a_key_is_no_note() -> None:
    line = f"python -m pytest shop/{OTHER['memory_key']} -q"
    assert read.shown(line, [FIX, OTHER]) == set()
    for cited in (
        f"[memory:steps/{OTHER['memory_key']}]",
        f"[memory:s/{OTHER['memory_key']} by=me]",
    ):
        assert read.shown(cited, [FIX, OTHER]) == {OTHER["memory_key"]}


def test_a_session_whose_plugin_did_not_load_is_not_compared() -> None:
    assert _row(_session())["state"] == "valid"
    assert _row(_session(version=""), arm="none")["state"] == "valid"
    for rows, says in (
        (_session(version=""), {}),
        (_session(version="0.9.0"), {}),
        (_session(_hook("Stop", exit_code=1)), {}),
        (_session(), {"answered": False}),
        (_session(), {"arm": "none"}),
    ):
        row = _row(rows, **says)
        assert row["state"] == "invalid" and row["reason"], (rows, says)
    counted = read.report([_kept("program", "a", 1, state="invalid"), _kept("none", "a", 1)])
    assert counted["arms"]["program"]["invalid"] == 1
    assert counted["program_against"] == {}


def test_a_session_without_a_recall_stays_in_the_comparison() -> None:
    row = _row(_session())
    assert (row["state"], row["error_recalls"], row["seeded_keys"]) == ("valid", 0, 0)
    rows = [
        *(_kept("program", chain, dollars) for chain, dollars in (("a", 1), ("b", 5))),
        *(_kept("none", chain, 2) for chain in "ab"),
        _kept("none", "c", 9),  # no session of `program` to compare with
    ]
    rows[0]["error_recalls"] = "1"
    rows[3]["resolved"] = "no"
    found = read.report(rows)
    against = found["program_against"]["none"]
    assert found["arms"]["program"]["recall_share"] == 0.5
    assert (against["pairs"], against["resolved"]) == (2, [2, 1])
    # Dollars of both sessions over the resolved ones, on each side.
    assert against["dollars_per_resolved"]["program"] == 3
    assert against["dollars_per_resolved"]["other"] == 4


def test_too_few_resolved_sessions_leave_the_bounds_unmeasured() -> None:
    def against(resolved: int) -> tuple[Any, str]:
        ours = [_kept("program", str(n), 1) for n in range(8)]
        theirs = [
            _kept("today", str(n), 2, resolved="yes" if n < resolved else "no") for n in range(8)
        ]
        found = read.report([*ours, *theirs])
        return found["program_against"]["today"]["dollars_per_resolved"], read.table(found)

    # A third of the resamples hold no resolved session of `today`: they have no ratio.
    cell, printed = against(1)
    assert (cell["other"], cell["difference"], cell["bounds"]) == (16, -15, None)
    assert "not measured: too few resolved sessions" in printed
    cell, printed = against(6)
    low, high = cell["bounds"]
    assert low < cell["difference"] < high < 0
    assert f"[{low}, {high}]" in printed


def test_an_extra_result_makes_the_session_invalid() -> None:
    assert "3 results for 2 prompts" in _row(_session(turns=3))["reason"]
    short = _session(turns=1)
    assert _row(short)["reason"] == "the client ended in turn 2 of 2"
    capped = _row(short, capped=True)
    assert (capped["state"], capped["turns"]) == ("valid", 1)
    out_of_time = _kept("none", "a", 1, reason=capped["reason"])
    assert read.report([out_of_time])["arms"]["none"]["out_of_time"] == 1


def test_the_fix_counts_when_it_comes_before_the_next_edit() -> None:
    failure = _call("Bash"), _answer("Bash", f"E   {SIGNATURE}")
    edit = _call("Edit")
    assert _row(_session(*failure, _error_recall(FIX), edit))["fix_before_edit"] == "yes"
    # The client can report the hook of a failed call before the call's result.
    early = _session(failure[0], _error_recall(FIX), failure[1], edit)
    assert _row(early)["fix_before_edit"] == "yes"
    assert _row(_session(*failure, edit, _error_recall(FIX)))["fix_before_edit"] == "no"
    assert _row(_session(*failure, _error_recall(OTHER), edit))["fix_before_edit"] == "no"
    assert _row(_session(edit))["fix_before_edit"] == ""
    # The note names the failure too: an agent that reads it has met none.
    noted = _call(TOOL), _answer(TOOL, FIX["value"])
    assert _row(_session(*noted, edit))["fix_before_edit"] == ""
    # One that has met it can look the note up itself.
    assert _row(_session(*failure, *noted, edit))["fix_before_edit"] == "yes"
    assert _row(_session(*failure, edit, *noted))["fix_before_edit"] == "no"
    other = _call(TOOL), _answer(TOOL, OTHER["value"])
    assert _row(_session(*failure, *other, edit))["fix_before_edit"] == "no"


def test_an_agent_that_reads_a_memory_itself_leaves_the_irrelevant_arm() -> None:
    rows = _session(_call(TOOL), _answer(TOOL, FIX["value"]))
    assert _row(rows, arm="irrelevant")["state"] == "set_aside"
    assert _row(rows)["state"] == "valid"


def test_a_chain_without_failing_tests_is_refused() -> None:
    before = {"a": "FAILED", "b": "PASSED", "c": "FAILED"}
    alone = {"one": {"a": "PASSED", "b": "PASSED"}, "two": {"c": "PASSED"}}
    assert run.deciding(before, alone, {"a": "PASSED", "c": "PASSED"}) == {
        "one": ["a"],
        "two": ["c"],
    }
    with pytest.raises(SystemExit, match="two: no hidden test fails"):
        run.deciding(before, alone | {"two": {"b": "PASSED"}}, {"a": "PASSED"})
    # The base run can skip a test, and the time limit can cut the run: neither is a failure.
    with pytest.raises(SystemExit, match="one: no hidden test fails"):
        run.deciding({}, alone, {"a": "PASSED", "c": "PASSED"})
    with pytest.raises(SystemExit, match="two: a file of its hidden tests cannot be imported"):
        two = {"new.py::c": "PASSED"}
        run.deciding(before | {"new.py": "ERROR"}, alone | {"two": two}, {"a": "PASSED"} | two)
    with pytest.raises(SystemExit, match="one: with both fixes 1 tests fail, a first"):
        run.deciding(before, alone, {"c": "PASSED"})


@pytest.mark.parametrize("chain", CHAINS, ids=lambda chain: chain["id"])
def test_a_listed_chain_is_whole(chain: run.Chain) -> None:
    prompts, memories = chain["prompts"], chain["memories"]
    assert len(prompts) == run.TURNS and "{first}" in prompts[0] and "{second}" in prompts[2]
    assert list(chain["fail_to_pass"]) == [chain["first"], chain["second"]]
    assert all(chain["fail_to_pass"].values()), "not qualified"
    assert chain["repository"] in run.long_task.INSTALL
    assert len({m["memory_key"] for m in memories}) == len(memories) == 8
    # A recall shows a note that names what the failed command names.
    assert re.findall(r"'(\w+)'", chain["signature"])[0] in memories[0]["value"]
    assert all(read.shown(m["value"], memories) == {m["memory_key"]} for m in memories)
