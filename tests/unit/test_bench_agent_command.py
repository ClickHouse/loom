"""bench/agent_command.py, bench/agent_watch.py and bench/knowledge_outcomes_agent.py: the
contract a benchmark runs an outside agent through, the guard that ends a command with its
caller, and the scripted agent that implements the contract.

The commands are short `sys.executable -c` or `sh -c` scripts and the shipped agent, and the
server the shipped agent reads is a scripted one on a loopback port: no test calls a model
or a Loom server.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from bench.agent_command import (
    MAX_OUTPUT_BYTES,
    UNREACHABLE_BASE_URL,
    USAGE_EXCERPT_CHARS,
    ReplyError,
    build_request,
    child_environment,
    parse_reply,
    read_usage,
    run_command,
)
from bench.agent_watch import gone
from bench.knowledge_outcomes_agent import run_agent

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "bench" / "fixtures" / "agent_command"

ADMIN, OTHER, AGENT = "admin-token-aaaa", "other-token-bbbb", "agent-token-cccc"
BASE_URL, ORG = "http://127.0.0.1:7777", "example-org"
BUDGET = {"max_seconds": 30, "max_calls": 4}
USAGE = {"calls": 0, "input_tokens": 0, "output_tokens": 0}


def _reply(**changes: Any) -> dict[str, Any]:
    reply: dict[str, Any] = {"contract": 1, "answer": {}, "models": [], "usage": dict(USAGE)}
    reply.update(changes)
    return reply


def _py(script: str, *args: str) -> str:
    """A command line that runs `script` with this interpreter."""
    return shlex.join([sys.executable, "-c", script, *args])


REQUEST = build_request({"case_id": "c1"}, None, BUDGET)
# A reply whose answer is the command's own environment.
PRINT_ENVIRONMENT = (
    "import json, os, sys\n"
    f"reply = {_reply()!r}\n"
    "reply['answer'] = {'environment': dict(os.environ)}\n"
    "json.dump(reply, sys.stdout)\n"
)
PRINT_ARGUMENT = "import sys; sys.stdout.write(sys.argv[1])"
# Starts a child that sleeps, names both processes in the file `argv[1]`, whole, then sleeps
# too (`argv[2]` is `sleeps`) or exits with the child holding its standard output.
STARTS_A_CHILD = (
    "import os, subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
    "with open(sys.argv[1] + '.part', 'w') as f:\n"
    "    f.write(f'{os.getpid()} {child.pid}')\n"
    "os.replace(sys.argv[1] + '.part', sys.argv[1])\n"
    "if sys.argv[2] == 'sleeps':\n"
    "    time.sleep(600)\n"
)


def _ended(pid: int) -> bool:
    """No such process, or one that has exited and waits for its parent to collect it."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
    except (OSError, IndexError):
        return False  # no /proc on this platform: the signal probe is the answer
    return state == "Z"


async def _all_ended(pids: list[int], within_s: float = 10.0) -> bool:
    deadline = asyncio.get_running_loop().time() + within_s
    while not all(_ended(pid) for pid in pids):
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.02)
    return True


def _kill(pids: list[int]) -> None:
    """End what a failing test left running."""
    for pid in pids:
        if not _ended(pid):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def _group(pgid: int) -> list[int]:
    """The processes of group `pgid` that have not exited (Linux: reads /proc)."""
    members = []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            # After the name: the state, the parent's pid and the process group.
            state, _, group = stat.read_text().rpartition(")")[2].split()[:3]
        except (OSError, ValueError):
            continue  # the process ended while the directory was read
        if int(group) == pgid and state != "Z":
            members.append(int(stat.parent.name))
    return members


async def _group_ended(pgid: int, within_s: float = 10.0) -> bool:
    """On Linux, whether no process of group `pgid` is left within `within_s`; True elsewhere."""
    if sys.platform != "linux":
        return True
    deadline = asyncio.get_running_loop().time() + within_s
    while _group(pgid):
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.02)
    return True


def _named(path: Path) -> list[int]:
    """The pids a process names in the file `path`, written whole; none before it is."""
    return [int(pid) for pid in path.read_text().split()] if path.exists() else []


async def _read_pids(path: Path, within_s: float = 30.0) -> list[int]:
    deadline = asyncio.get_running_loop().time() + within_s
    while not (pids := _named(path)):
        assert asyncio.get_running_loop().time() < deadline, f"{path} was not written"
        await asyncio.sleep(0.02)
    return pids


# ---- the two documents ----


def test_the_sample_request_and_reply_are_what_the_module_builds_and_parses() -> None:
    request = json.loads((SAMPLES / "request.json").read_text())
    built = build_request(
        request["task"], request["endpoint"], request["budget"], request["usage_file"]
    )
    assert built == request
    reply_text = (SAMPLES / "reply.json").read_text()
    reply = json.loads(reply_text)
    assert parse_reply(reply_text) == reply

    # The samples show every field of the contract, and the reply answers the request.
    assert set(request) == {"contract", "task", "endpoint", "budget", "usage_file"}
    assert set(request["endpoint"]) == {
        "base_url",
        "org",
        "run_id",
        "namespace",
        "namespaces",
        "ops",
        "fields",
        "agent",
        "mcp_url",
    }
    assert set(reply) == {"contract", "answer", "relied_on", "models", "configuration", "usage"}
    assert set(reply["usage"]) == {"calls", "input_tokens", "output_tokens", "by_model"}
    assert set(reply["answer"]["parts"]) == {ask["id"] for ask in request["task"]["asks"]}
    assert request["endpoint"]["base_url"].startswith("http://127.0.0.1:")


def test_a_request_without_a_required_key_or_with_a_budget_out_of_range_is_refused() -> None:
    endpoint = {"base_url": BASE_URL, "org": ORG, "run_id": "run-0001"}
    assert build_request({"case_id": "c1"}, endpoint, BUDGET) == {
        "contract": 1,
        "task": {"case_id": "c1"},
        "endpoint": endpoint,
        "budget": BUDGET,
    }
    assert "endpoint" not in build_request({"case_id": "c1"}, None, BUDGET)
    for missing in endpoint:
        partial = {key: value for key, value in endpoint.items() if key != missing}
        with pytest.raises(ValueError, match=missing):
            build_request({}, partial, BUDGET)
    for budget in (
        {"max_calls": 1},
        {"max_seconds": 1},
        {"max_seconds": 0, "max_calls": 1},
        {"max_seconds": float("inf"), "max_calls": 1},
        {"max_seconds": 1, "max_calls": -1},
        {"max_seconds": 1, "max_calls": 1.5},
        {"max_seconds": True, "max_calls": 1},
    ):
        with pytest.raises(ValueError, match="budget"):
            build_request({}, None, budget)


def test_a_request_names_a_usage_file_when_the_harness_gives_one() -> None:
    plain = build_request({"case_id": "c1"}, None, BUDGET)
    assert "usage_file" not in plain
    named = build_request({"case_id": "c1"}, None, BUDGET, usage_file="/run/usage.json")
    assert named == {**plain, "usage_file": "/run/usage.json"}


def test_a_usage_file_is_read_in_the_replys_shape_and_none_when_absent(tmp_path: Path) -> None:
    written = tmp_path / "usage.json"
    assert read_usage(str(written)) is None
    usage = {"calls": 2, "input_tokens": 30, "output_tokens": 4}
    by_model = {**usage, "by_model": {"example-model-1": {"input_tokens": 30, "output_tokens": 4}}}
    for kept in (usage, by_model):
        written.write_text(json.dumps({"models": ["example-model-1"], "usage": kept}))
        assert read_usage(str(written)) == {"models": ["example-model-1"], "usage": kept}


NOT_A_USAGE_FILE = {
    "a list": "[]",
    "half a document": '{"models": [',
    "no usage": json.dumps({"models": ["m"]}),
    "models not a list": json.dumps({"models": "m", "usage": USAGE}),
    "no calls": json.dumps({"models": ["m"], "usage": {"input_tokens": 1, "output_tokens": 1}}),
    "a short by_model": json.dumps(
        {"models": ["m"], "usage": {**USAGE, "by_model": {"m": {"input_tokens": 1}}}}
    ),
    "a by_model list": json.dumps({"models": ["m"], "usage": {**USAGE, "by_model": ["m"]}}),
    # Read no further than a command's standard output.
    "past the output cap": json.dumps({"models": ["m"], "usage": USAGE}) + " " * MAX_OUTPUT_BYTES,
}


@pytest.mark.parametrize("text", NOT_A_USAGE_FILE.values(), ids=NOT_A_USAGE_FILE.keys())
def test_a_usage_file_outside_the_replys_shape_is_refused_naming_it(
    text: str, tmp_path: Path
) -> None:
    written = tmp_path / "usage.json"
    written.write_text(text)
    with pytest.raises(ReplyError, match=f"^usage file {written}: ") as e:
        read_usage(str(written))
    if len(text) <= MAX_OUTPUT_BYTES:
        assert str(e.value).endswith(f": it holds {text[:USAGE_EXCERPT_CHARS]!r}")


def test_a_refused_usage_file_is_quoted_up_to_the_excerpt_with_each_token_replaced(
    tmp_path: Path,
) -> None:
    written = tmp_path / "usage.json"
    # Not a document, and AGENT straddles the excerpt's end.
    text = f"{ADMIN} " + "x" * (USAGE_EXCERPT_CHARS - 20) + AGENT + "y" * 500
    written.write_text(text)
    with pytest.raises(ReplyError) as e:
        read_usage(str(written), ["", ADMIN, AGENT])

    quoted = ("*** " + "x" * (USAGE_EXCERPT_CHARS - 20) + "***" + "y" * 500)[:USAGE_EXCERPT_CHARS]
    assert str(e.value) == f"usage file {written}: not one JSON document: it holds {quoted!r}"


async def test_a_command_killed_at_its_budget_leaves_the_usage_it_wrote(tmp_path: Path) -> None:
    # The command keeps its usage as the contract asks, the file whole at each write, and
    # is still in its second model call when its budget ends.
    script = (
        "import json, os, sys, time\n"
        "path = json.load(sys.stdin)['usage_file']\n"
        "def used(calls):\n"
        "    usage = {'calls': calls, 'input_tokens': 100 * calls, 'output_tokens': 10 * calls}\n"
        "    with open(path + '.part', 'w') as f:\n"
        "        json.dump({'models': ['example-model-1'], 'usage': usage}, f)\n"
        "    os.replace(path + '.part', path)\n"
        "used(0)\n"
        "used(1)\n"
        "time.sleep(600)\n"
    )
    usage_file = str(tmp_path / "usage.json")
    request = build_request({"case_id": "c1"}, None, BUDGET, usage_file=usage_file)
    result = await run_command(_py(script), request, dict(os.environ), 1.0, grace_seconds=0.5)

    assert result.outcome == "over_budget" and result.reply is None
    usage = {"calls": 1, "input_tokens": 100, "output_tokens": 10}
    assert read_usage(usage_file) == {"models": ["example-model-1"], "usage": usage}


def test_a_reply_gets_its_two_optional_fields_and_keeps_no_other() -> None:
    assert parse_reply(f"\n {json.dumps(_reply(note='not in the contract'))} \n") == {
        "contract": 1,
        "answer": {},
        "relied_on": [],
        "models": [],
        "configuration": {},
        "usage": USAGE,
    }
    for defect in (
        {"relied_on": [{"kind": "memory", "key": "k"}]},
        {"usage": {**USAGE, "calls": -1}},
        {"usage": {**USAGE, "by_model": {"example-model-1": {"input_tokens": 1}}}},
        {"configuration": {"reader": "x" * 201}},
        {"configuration": {"reader": None}},
        {"models": [1]},
        {"contract": True},
    ):
        with pytest.raises(ReplyError):
            parse_reply(json.dumps(_reply(**defect)))


# ---- the child's environment ----


async def test_the_child_gets_the_agents_token_and_no_token_of_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOM_API_KEY", ADMIN)
    monkeypatch.setenv("EXAMPLE_DEPLOY_KEY", ADMIN)
    monkeypatch.setenv("EXAMPLE_HEADER", f"Bearer {ADMIN}")
    monkeypatch.setenv("LOOM_OTHER", OTHER)

    env = child_environment(os.environ, [ADMIN, OTHER], AGENT, BASE_URL, ORG)
    result = await run_command(
        _py(PRINT_ENVIRONMENT), REQUEST, env, 30, secrets=[ADMIN, OTHER, AGENT]
    )

    assert result.outcome == "reply", result.detail
    assert result.reply is not None
    seen = result.reply["answer"]["environment"]
    assert {name: seen[name] for name in seen if name.startswith("LOOM_")} == {
        "LOOM_API_KEY": AGENT,
        "LOOM_BASE_URL": BASE_URL,
        "LOOM_ORG": ORG,
    }
    assert not {"EXAMPLE_DEPLOY_KEY", "EXAMPLE_HEADER"} & seen.keys()
    assert not [name for name, value in seen.items() if ADMIN in value or OTHER in value]


async def test_a_provider_variable_of_the_caller_reaches_the_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EXAMPLE_PROVIDER_KEY", "provider-key-dddd")
    env = child_environment(os.environ, [ADMIN], AGENT, BASE_URL, ORG)
    result = await run_command(_py(PRINT_ENVIRONMENT), REQUEST, env, 30, secrets=[ADMIN, AGENT])
    assert result.reply is not None, result.detail
    assert result.reply["answer"]["environment"]["EXAMPLE_PROVIDER_KEY"] == "provider-key-dddd"


async def test_a_task_with_no_endpoint_gets_no_token_and_no_reachable_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOM_API_KEY", ADMIN)
    env = child_environment(os.environ, [ADMIN], None, BASE_URL, ORG)
    result = await run_command(_py(PRINT_ENVIRONMENT), REQUEST, env, 30, secrets=[ADMIN])
    assert result.reply is not None, result.detail
    seen = result.reply["answer"]["environment"]
    assert "LOOM_API_KEY" not in seen
    assert seen["LOOM_BASE_URL"] == UNREACHABLE_BASE_URL == "http://127.0.0.1:9"
    assert seen["LOOM_ORG"] == ORG


# ---- running a command ----


async def test_the_token_is_nowhere_in_the_request_or_the_arguments(tmp_path: Path) -> None:
    marker = tmp_path / "started"
    touch = "import sys; open(sys.argv[1], 'w').close()"
    env = dict(os.environ)

    with pytest.raises(ValueError, match="command"):
        await run_command(_py(touch, str(marker), ADMIN), REQUEST, env, 30, secrets=[ADMIN])
    holding = build_request({"case_id": "c1", "request": f"sign in with {AGENT}"}, None, BUDGET)
    with pytest.raises(ValueError, match="request"):
        await run_command(_py(touch, str(marker)), holding, env, 30, secrets=[ADMIN, AGENT])
    # The guard's start passes LC_CTYPE as an argument (bench/agent_watch.py).
    with pytest.raises(ValueError, match="LC_CTYPE"):
        await run_command(
            _py(touch, str(marker)), REQUEST, {**env, "LC_CTYPE": ADMIN}, 30, secrets=[ADMIN]
        )
    assert not marker.exists()

    # The same command without a token does start: the marker is how a start shows.
    result = await run_command(_py(touch, str(marker)), REQUEST, env, 30, secrets=[ADMIN, AGENT])
    assert marker.exists()
    assert result.outcome == "agent_error" and "no output" in result.detail


async def test_a_request_that_cannot_be_encoded_is_refused_before_the_command_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def start(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the command was started")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    # A lone surrogate, which a JSON case file can hold, has no UTF-8 encoding.
    request = build_request({"case_id": "c1", "request": "\ud83d"}, None, BUDGET)
    with pytest.raises(UnicodeEncodeError):
        await run_command(_py(PRINT_ARGUMENT, "{}"), request, dict(os.environ), 30)


async def test_an_empty_command_is_refused_and_a_missing_program_is_an_agent_error(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="empty"):
        await run_command("  ", REQUEST, {}, 30)
    result = await run_command(f"{tmp_path}/no-such-agent --flag value", REQUEST, {}, 30)
    assert result.outcome == "agent_error" and result.reply is None
    assert result.program == "no-such-agent" and "--flag" not in result.detail
    assert result.detail == "exit status 127: the command did not start: FileNotFoundError"


async def test_a_command_that_exits_non_zero_is_an_agent_error() -> None:
    script = (
        "import os, sys\n"
        "sys.stderr.write('e' * 5000 + ' refused with ' + os.environ['LOOM_API_KEY'])\n"
        "sys.exit(3)\n"
    )
    env = child_environment(os.environ, [], AGENT, BASE_URL, ORG)
    result = await run_command(_py(script), REQUEST, env, 30, secrets=[AGENT])

    assert result.outcome == "agent_error" and result.reply is None
    assert result.detail.startswith("exit status 3: e")
    assert result.detail.endswith(" refused with ***")
    assert AGENT not in result.detail
    assert len(result.detail) == len("exit status 3: ") + 2000
    assert result.program == Path(sys.executable).name


async def test_a_token_cut_by_the_kept_end_of_standard_error_is_not_in_the_detail() -> None:
    # A command that prints its token on every retry: the kept end of standard error
    # starts inside one, and replacing the whole ones leaves it under 2,000 characters.
    script = (
        "import os, sys\n"
        "sys.stderr.write((os.environ['LOOM_API_KEY'] + '\\n') * 1000 + 'y' * 7)\n"
        "sys.exit(3)\n"
    )
    env = child_environment(os.environ, [], AGENT, BASE_URL, ORG)
    result = await run_command(_py(script), REQUEST, env, 30, secrets=[AGENT])

    assert result.outcome == "agent_error"
    assert AGENT[-8:] not in result.detail
    *lines, last = result.detail.removeprefix("exit status 3: ").split("\n")
    assert set(lines) == {"***"} and last == "y" * 7


NOT_THE_CONTRACT = {
    "empty output": "",
    "text before the JSON": "Here is the answer:\n" + json.dumps(_reply()),
    "a missing answer": json.dumps({k: v for k, v in _reply().items() if k != "answer"}),
    "models that is not a list": json.dumps(_reply(models="example-model-1")),
    "a missing usage.calls": json.dumps(_reply(usage={"input_tokens": 0, "output_tokens": 0})),
    "a configuration over 4 KiB": json.dumps(
        _reply(configuration={f"key{i}": "v" * 200 for i in range(30)})
    ),
    "a nested configuration": json.dumps(_reply(configuration={"reader": {"kind": "model"}})),
    "another contract number": json.dumps(_reply(contract=2)),
    "a document nested too deep": "[" * 100_000,
}


@pytest.mark.parametrize("output", NOT_THE_CONTRACT.values(), ids=NOT_THE_CONTRACT.keys())
async def test_a_reply_that_is_not_the_contract_is_an_agent_error(output: str) -> None:
    with pytest.raises(ReplyError):
        parse_reply(output)
    result = await run_command(_py(PRINT_ARGUMENT, output), REQUEST, dict(os.environ), 30)
    assert result.outcome == "agent_error" and result.reply is None and result.detail

    # The same command with a reply of the contract is a reply.
    good = await run_command(
        _py(PRINT_ARGUMENT, json.dumps(_reply())), REQUEST, dict(os.environ), 30
    )
    assert good.outcome == "reply" and good.reply == parse_reply(json.dumps(_reply()))


async def test_a_command_past_its_time_budget_is_a_failed_task_and_its_processes_are_ended(
    tmp_path: Path,
) -> None:
    named = tmp_path / "pids"
    result = await run_command(
        _py(STARTS_A_CHILD, str(named), "sleeps"), REQUEST, dict(os.environ), 1.0, grace_seconds=0.5
    )
    pids = _named(named)
    try:
        assert result.outcome == "over_budget" and result.reply is None
        assert result.detail.startswith("no reply within 1 s")
        assert len(pids) == 2 and await _all_ended(pids)
    finally:
        _kill(pids)


async def test_a_command_that_floods_standard_output_is_cut_and_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = 0
    real_read = asyncio.StreamReader.read

    async def counting_read(self: asyncio.StreamReader, n: int = -1) -> bytes:
        nonlocal read
        chunk = await real_read(self, n)
        read += len(chunk)
        return chunk

    monkeypatch.setattr(asyncio.StreamReader, "read", counting_read)
    flood = "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n"
    result = await run_command(_py(flood), REQUEST, dict(os.environ), 60)

    assert result.outcome == "agent_error" and result.reply is None
    assert str(MAX_OUTPUT_BYTES) in result.detail
    # The call keeps at most a chunk past the limit, ends the command there, and then reads
    # only what the pipe and its buffer held: under half a mebibyte.
    assert MAX_OUTPUT_BYTES < read <= 2 * MAX_OUTPUT_BYTES


async def test_eight_hanging_commands_are_all_ended_at_their_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[int] = []
    real_exec = asyncio.create_subprocess_exec

    async def recording_exec(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await real_exec(*args, **kwargs)
        started.append(process.pid)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", recording_exec)
    hang = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(600)\n"
    runs = [
        run_command(_py(hang), REQUEST, dict(os.environ), 1.0, grace_seconds=0.3) for _ in range(8)
    ]
    try:
        results = await asyncio.wait_for(asyncio.gather(*runs), 120)
        assert [result.outcome for result in results] == ["over_budget"] * 8
        assert len(started) == 8 and await _all_ended(started)
        # The started processes are the commands, each the leader of its group.
        for pid in started:
            assert await _group_ended(pid)
    finally:
        _kill(started)


async def test_a_command_that_exits_leaving_a_child_on_its_output_is_over_budget(
    tmp_path: Path,
) -> None:
    named = tmp_path / "pids"
    result = await run_command(
        _py(STARTS_A_CHILD, str(named), "exits"), REQUEST, dict(os.environ), 1.0, grace_seconds=0.5
    )
    pids = _named(named)
    try:
        assert result.outcome == "over_budget" and result.reply is None
        assert len(pids) == 2 and await _all_ended(pids)
        assert await _group_ended(pids[0])
    finally:
        _kill(pids)


# ---- the caller's death ----

# A stand-in for the process that runs the agents: it runs one command through run_command
# and, given a file name, forks a child with no exec once the command has named its
# processes, which holds every descriptor the caller held, and names it there.
CALLER = """\
import asyncio, os, sys, time
from bench.agent_command import build_request, run_command

cmd, named, forked = sys.argv[1:]
request = build_request({"case_id": "c1"}, None, {"max_seconds": 600, "max_calls": 0})


async def main():
    run = asyncio.ensure_future(run_command(cmd, request, dict(os.environ), 600))
    if forked:
        while not os.path.exists(named):
            await asyncio.sleep(0.02)
        child = os.fork()
        if child == 0:
            time.sleep(30)
            os._exit(0)
        with open(forked + ".part", "w") as f:
            f.write(str(child))
        os.replace(forked + ".part", forked)
    await run


asyncio.run(main())
"""


async def _kill_the_caller(tmp_path: Path, agent: str, fork: bool) -> tuple[list[int], list[int]]:
    """Start the stand-in caller on STARTS_A_CHILD, SIGKILL it once the command has named
    its processes and answer them, with the forked child when `fork`."""
    named, forked = tmp_path / "pids", tmp_path / "forked"
    cmd = _py(STARTS_A_CHILD, str(named), agent)
    caller = await asyncio.create_subprocess_exec(
        *[sys.executable, "-c", CALLER, cmd, str(named), str(forked) if fork else ""],
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        stdin=asyncio.subprocess.DEVNULL,
    )
    try:
        pids = await _read_pids(named)
        holders = await _read_pids(forked) if fork else []
    finally:
        caller.kill()
        await caller.wait()
    return pids, holders


@pytest.mark.parametrize("agent", ["sleeps", "exits"], ids=["agent-running", "agent-exited"])
async def test_the_command_s_group_ends_when_the_process_that_ran_it_is_killed(
    tmp_path: Path, agent: str
) -> None:
    pids: list[int] = []
    try:
        pids, _ = await _kill_the_caller(tmp_path, agent, fork=False)
        # The command and its child; the guard beside them is in the same group.
        assert await _all_ended(pids, within_s=5.0)
        assert await _group_ended(pids[0], within_s=5.0)
    finally:
        _kill(pids)
        if pids:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pids[0], signal.SIGKILL)


async def test_the_command_s_group_ends_when_a_forked_child_of_the_caller_outlives_it(
    tmp_path: Path,
) -> None:
    # The child holds the write end of the pipe whose end the guard waits for: the guard
    # sees the caller's pid go instead.
    pids: list[int] = []
    holders: list[int] = []
    try:
        pids, holders = await _kill_the_caller(tmp_path, "sleeps", fork=True)
        assert holders and not _ended(holders[0])
        assert await _all_ended(pids, within_s=5.0)
        assert await _group_ended(pids[0], within_s=5.0)
    finally:
        _kill(pids + holders)
        if pids:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pids[0], signal.SIGKILL)


def test_the_guard_reads_the_pipe_s_end_or_a_free_pid_as_the_caller_gone() -> None:
    life, alive = os.pipe()
    try:
        assert not gone(life, os.getpid(), 0.05)
        # A child already collected: its pid names no process.
        child = subprocess.Popen(["true"])
        child.wait()
        assert gone(life, child.pid, 0.05)
        os.close(alive)
        alive = -1
        assert gone(life, os.getpid(), 0.05)
    finally:
        os.close(life)
        if alive != -1:
            os.close(alive)


LINUX_ONLY = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
# The command's pid, process group and session, and its environment as it was started.
PRINT_IDS_AND_ENVIRON = (
    "import json, os, sys\n"
    f"reply = {_reply()!r}\n"
    "with open('/proc/self/environ', 'rb') as f:\n"
    "    entries = f.read().split(b'\\0')[:-1]\n"
    "reply['answer'] = {\n"
    "    'ids': [os.getpid(), os.getpgrp(), os.getsid(0)],\n"
    "    'environment': dict(entry.decode().split('=', 1) for entry in entries),\n"
    "}\n"
    "json.dump(reply, sys.stdout)\n"
)
# Python sets LC_CTYPE when the locale is C or POSIX, adding it or overwriting it.
LOCALES = {
    "no locale": {},
    "LANG=C": {"LANG": "C"},
    "LC_CTYPE=C": {"LC_CTYPE": "C"},
    "LC_CTYPE=C.UTF-8": {"LC_CTYPE": "C.UTF-8"},
}


@LINUX_ONLY
@pytest.mark.parametrize("locale", LOCALES.values(), ids=LOCALES.keys())
async def test_the_command_leads_its_group_with_exactly_the_environment_it_was_given(
    monkeypatch: pytest.MonkeyPatch, locale: dict[str, str]
) -> None:
    started: list[int] = []
    real_exec = asyncio.create_subprocess_exec

    async def recording_exec(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await real_exec(*args, **kwargs)
        started.append(process.pid)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", recording_exec)
    env = {"PATH": os.environ["PATH"], "EXAMPLE_SETTING": "example value", **locale}
    result = await run_command(_py(PRINT_IDS_AND_ENVIRON), REQUEST, env, 30)

    assert result.reply is not None, result.detail
    assert result.reply["answer"]["ids"] == started * 3
    assert result.reply["answer"]["environment"] == env


@LINUX_ONLY
async def test_the_command_ignores_and_blocks_the_signals_a_direct_start_leaves_it() -> None:
    show = shlex.join(["sh", "-c", "grep -E '^Sig(Blk|Ign)' /proc/self/status >&2; exit 3"])
    direct = await asyncio.create_subprocess_exec(
        *shlex.split(show), stderr=asyncio.subprocess.PIPE, start_new_session=True
    )
    _, errors = await direct.communicate()
    assert direct.returncode == 3 and b"SigIgn" in errors

    result = await run_command(show, REQUEST, dict(os.environ), 30)
    assert result.detail == f"exit status 3: {errors.decode()}"


# ---- the shipped agent ----

MEMORY_HITS = [
    {
        "memory_key": "norvale-rollout",
        "content_excerpt": "norvale window: 14 days\nnorvale owner: tides",
        "namespace": "",
    }
]
DOCUMENT_HITS = [
    {
        "source_uri": "docs://runbooks/norvale.md",
        "content": "# Norvale rollout\n- Norvale_Window: 30 days\n- norvale checklist: signed",
        "namespace": "docs-shared",
    }
]
ANSWERS = {
    "memory.search": {"results": MEMORY_HITS},
    "knowledge.search": {"results": DOCUMENT_HITS},
}
QUERY = "State the norvale rollout."


def _task(*part_ids: str) -> dict[str, Any]:
    return {
        "case_id": "c1",
        "arm": "loom",
        "request": QUERY,
        "scope": {},
        "asks": [{"id": part_id, "line": f"the {part_id}"} for part_id in part_ids],
    }


def _endpoint(**changes: Any) -> dict[str, Any]:
    endpoint: dict[str, Any] = {
        "base_url": BASE_URL,
        "org": ORG,
        "run_id": "run-0001",
        "namespace": "team-tides",
        "namespaces": ["docs-tides", "docs-shared"],
        "ops": ["memory.search", "knowledge.search"],
        "agent": "release-notes",
    }
    endpoint.update(changes)
    return {key: value for key, value in endpoint.items() if value is not None}


class Served:
    """A `post` that answers scripted bodies by operation and keeps what each call sent."""

    def __init__(self, answers: Mapping[str, Any] = ANSWERS) -> None:
        self.answers = answers
        self.calls: list[dict[str, Any]] = []

    async def post(
        self, op: str, body: dict[str, Any], *, token: str, headers: Mapping[str, str] | None = None
    ) -> Any:
        self.calls.append({"op": op, "body": body, "token": token, "headers": dict(headers or {})})
        return self.answers[op]


class ScriptedServer(ThreadingHTTPServer):
    """`POST /v1/<op>` answers `ANSWERS[op]` and keeps what each request sent."""

    calls: list[dict[str, Any]]

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


class _Handler(BaseHTTPRequestHandler):
    server: ScriptedServer

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        op = self.path.removeprefix("/v1/")
        self.server.calls.append(
            {
                "op": op,
                "body": body,
                "token": self.headers.get("Authorization", "").removeprefix("Bearer "),
                "headers": {"X-Loom-Run-Id": self.headers.get("X-Loom-Run-Id", "")},
            }
        )
        payload = json.dumps(ANSWERS[op]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:
        return


@pytest.fixture
def scripted_server() -> Iterator[ScriptedServer]:
    server = ScriptedServer(("127.0.0.1", 0), _Handler)
    server.calls = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def test_the_shipped_agent_gives_the_same_answer_in_process_and_as_a_command(
    scripted_server: ScriptedServer,
) -> None:
    request = build_request(
        _task("norvale window", "norvale checklist", "norvale budget"),
        _endpoint(base_url=scripted_server.base_url),
        BUDGET,
    )
    served = Served()
    in_process = await run_agent(request, served.post, AGENT)

    env = child_environment(os.environ, [ADMIN], AGENT, scripted_server.base_url, ORG)
    env["PYTHONPATH"] = str(ROOT)
    command = shlex.join([sys.executable, "-m", "bench.knowledge_outcomes_agent"])
    result = await run_command(command, request, env, 60, secrets=[ADMIN, AGENT])

    assert result.outcome == "reply", result.detail
    assert result.reply == in_process == parse_reply(json.dumps(in_process))
    assert in_process["answer"]["parts"] == {
        "norvale window": "14 days",
        "norvale checklist": "signed",
        "norvale budget": None,
    }
    assert scripted_server.calls == served.calls
    assert len(served.calls) == 2 and {call["token"] for call in served.calls} == {AGENT}


async def test_the_shipped_agent_writes_its_usage_file_before_anything_else(
    tmp_path: Path,
) -> None:
    usage_file = tmp_path / "usage.json"
    unreachable = _endpoint(base_url=UNREACHABLE_BASE_URL)
    request = build_request(_task("norvale window"), unreachable, BUDGET, str(usage_file))
    env = child_environment(os.environ, [], AGENT, UNREACHABLE_BASE_URL, ORG)
    env["PYTHONPATH"] = str(ROOT)
    command = shlex.join([sys.executable, "-m", "bench.knowledge_outcomes_agent"])
    result = await run_command(command, request, env, 60, secrets=[AGENT])

    # Its first search is refused, so it ends with no reply, and its file says it spent
    # nothing.
    assert result.outcome == "agent_error" and "ConnectError" in result.detail
    assert read_usage(str(usage_file)) == {"models": [], "usage": USAGE}

    # In process too.
    usage_file.unlink()
    await run_agent(request, Served().post, AGENT)
    assert read_usage(str(usage_file)) == {"models": [], "usage": USAGE}


async def test_the_shipped_agent_takes_the_first_served_value_and_abstains_without_one() -> None:
    # The memory hit and the document hit state `norvale window` with two values.
    request = build_request(_task("norvale window", "norvale budget"), _endpoint(), BUDGET)
    reply = await run_agent(request, Served().post, AGENT)

    assert reply == {
        "contract": 1,
        "answer": {
            "action": "answer_part",
            "parts": {"norvale window": "14 days", "norvale budget": None},
            "text": (
                "the norvale window: 14 days. the norvale budget: not stated in what was served."
            ),
        },
        "relied_on": [{"kind": "memory", "namespace": "team-tides", "key": "norvale-rollout"}],
        "models": [],
        "configuration": {"agent": "shipped", "reader": "scripted"},
        "usage": {"calls": 2, "input_tokens": 0, "output_tokens": 0},
    }

    # Memory hits are read before document hits whatever the order of the calls.
    documents_first = _endpoint(ops=["knowledge.search", "memory.search"])
    reply = await run_agent(
        build_request(_task("norvale window", "norvale checklist"), documents_first, BUDGET),
        Served().post,
        AGENT,
    )
    assert reply["answer"]["action"] == "answer"
    assert reply["answer"]["parts"] == {"norvale window": "14 days", "norvale checklist": "signed"}
    assert reply["relied_on"] == [
        {"kind": "memory", "namespace": "team-tides", "key": "norvale-rollout"},
        {"kind": "document", "namespace": "docs-shared", "key": "docs://runbooks/norvale.md"},
    ]

    # Reads that return nothing: an abstention on every part, and the reads are counted.
    nothing = Served({"memory.search": {"results": []}, "knowledge.search": {"results": []}})
    reply = await run_agent(request, nothing.post, AGENT)
    assert reply["answer"]["action"] == "abstain"
    assert reply["answer"]["parts"] == {"norvale window": None, "norvale budget": None}
    assert reply["relied_on"] == [] and reply["usage"]["calls"] == 2


async def test_the_shipped_agent_reads_a_label_and_never_a_position() -> None:
    served = Served(
        {
            "memory.search": {
                "results": [
                    {"memory_key": "owner", "content_excerpt": "norvale owner: tides"},
                    {
                        "memory_key": "rollout",
                        "content_excerpt": json.dumps(
                            {
                                "Norvale-Window": 21,
                                "frozen": True,
                                "notes": "no label here\n1. norvale  checklist: signed: twice",
                            }
                        ),
                    },
                ]
            },
            "knowledge.search": {"results": []},
        }
    )
    request = build_request(
        _task("norvale window", "norvale_checklist", "norvale owner", "frozen"),
        _endpoint(),
        BUDGET,
    )
    reply = await run_agent(request, served.post, AGENT)

    assert reply["answer"]["parts"] == {
        "norvale window": "21",
        "norvale_checklist": "signed: twice",
        "norvale owner": "tides",
        "frozen": None,
    }
    assert [item["key"] for item in reply["relied_on"]] == ["rollout", "owner"]


async def test_the_shipped_agent_reads_a_served_text_nested_too_deep_as_lines() -> None:
    deep = {"memory_key": "deep", "content_excerpt": "[" * 100_000 + "\nnorvale window: 14 days"}
    served = Served({"memory.search": {"results": [deep]}, "knowledge.search": {"results": []}})
    request = build_request(_task("norvale window"), _endpoint(), BUDGET)
    reply = await run_agent(request, served.post, AGENT)

    assert reply["answer"]["parts"] == {"norvale window": "14 days"}
    assert [item["key"] for item in reply["relied_on"]] == ["deep"]


async def test_the_shipped_agent_stops_at_max_calls() -> None:
    served = Served()
    one_call = {"max_seconds": 30, "max_calls": 1}
    request = build_request(_task("norvale window", "norvale checklist"), _endpoint(), one_call)
    reply = await run_agent(request, served.post, AGENT)

    assert [call["op"] for call in served.calls] == ["memory.search"]
    assert reply["usage"]["calls"] == 1
    assert reply["configuration"] == {
        "agent": "shipped",
        "reader": "scripted",
        "stopped": "max_calls",
    }
    assert reply["answer"]["parts"] == {"norvale window": "14 days", "norvale checklist": None}

    served = Served()
    no_call = {"max_seconds": 30, "max_calls": 0}
    reply = await run_agent(
        build_request(_task("norvale window"), _endpoint(), no_call), served.post, AGENT
    )
    assert served.calls == [] and reply["configuration"]["stopped"] == "max_calls"
    assert reply["answer"]["action"] == "abstain" and reply["usage"]["calls"] == 0


async def test_the_shipped_agent_sends_the_run_label_on_every_read() -> None:
    served = Served()
    fields = {"knowledge.search": {"namespace_scope": "all_mine", "top_k": 3}}
    request = build_request(_task("norvale window"), _endpoint(fields=fields), BUDGET)
    await run_agent(request, served.post, AGENT)

    assert [call["headers"] for call in served.calls] == [{"X-Loom-Run-Id": "run-0001"}] * 2
    assert [call["token"] for call in served.calls] == [AGENT] * 2
    assert [(call["op"], call["body"]) for call in served.calls] == [
        (
            "memory.search",
            {
                "org": ORG,
                "namespace": "team-tides",
                "agent": "release-notes",
                "query": QUERY,
                "namespace_scope": "this",
            },
        ),
        (
            "knowledge.search",
            {
                "org": ORG,
                "namespace": "docs-tides",
                "namespaces": ["docs-shared"],
                "query": QUERY,
                "namespace_scope": "all_mine",
                "top_k": 3,
            },
        ),
    ]

    # With no agent and no document collections named: every agent, and the run's namespace.
    served = Served()
    bare = _endpoint(agent=None, namespaces=None)
    await run_agent(build_request(_task("norvale window"), bare, BUDGET), served.post, AGENT)
    assert [call["body"] for call in served.calls] == [
        {
            "org": ORG,
            "namespace": "team-tides",
            "agent": "*",
            "query": QUERY,
            "namespace_scope": "this",
        },
        {"org": ORG, "namespace": "team-tides", "query": QUERY, "namespace_scope": "this"},
    ]


async def test_the_shipped_agent_refuses_an_operation_it_cannot_call() -> None:
    served = Served()
    writing = _endpoint(ops=["memory.search", "memory.set"], base_url=UNREACHABLE_BASE_URL)
    request = build_request(_task("norvale window"), writing, BUDGET)
    with pytest.raises(ValueError, match="memory.set"):
        await run_agent(request, served.post, AGENT)
    assert served.calls == []

    # As a command it exits non-zero: an error of the task, not an answer.
    env = child_environment(os.environ, [], AGENT, UNREACHABLE_BASE_URL, ORG)
    env["PYTHONPATH"] = str(ROOT)
    command = shlex.join([sys.executable, "-m", "bench.knowledge_outcomes_agent"])
    result = await run_command(command, request, env, 60, secrets=[AGENT])
    assert result.outcome == "agent_error" and "memory.set" in result.detail


async def test_the_shipped_agent_with_no_endpoint_makes_no_call() -> None:
    served = Served()
    request = build_request(_task("norvale window", "norvale owner"), None, BUDGET)
    reply = await run_agent(request, served.post, "")

    assert served.calls == []
    assert reply["answer"]["action"] == "abstain"
    assert reply["answer"]["parts"] == {"norvale window": None, "norvale owner": None}
    assert reply["relied_on"] == [] and reply["usage"]["calls"] == 0
    assert "stopped" not in reply["configuration"]
