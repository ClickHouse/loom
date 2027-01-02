"""The contract a benchmark runs an outside agent through.

The agent under test is a command. It reads one JSON document, the request, on
standard input and writes one JSON document, the reply, on standard output:

    request  {"contract": 1, "task": {...}, "endpoint": {...}, "budget": {...},
              "usage_file": "..."}
    reply    {"contract": 1, "answer": {...}, "relied_on": [...], "models": [...],
              "configuration": {...}, "usage": {...}}

A request that names a `usage_file` asks the command to write its usage there first, before
anything else, and again after each model call, `{"models": [...], "usage": {...}}` in the
reply's shape, so a run that ends with no reply can still be priced.

`task` and `answer` belong to the caller: the contract passes them through and
names no agent product and no provider. `docs/benchmarks/running.md` ("Run an
agent as a command") describes every field; `bench/fixtures/agent_command/`
holds one sample of each document, which any implementation tests against.

    build_request(task, endpoint, budget,    the request document
        usage_file=None)
    child_environment(parent, held_tokens,   the command's environment: the agent's
        agent_token, base_url, org)          token and no token of the caller
    run_command(cmd, request, env,           runs the command once: a reply, an
        max_seconds, secrets=...)            `agent_error` or `over_budget`
    parse_reply(text)                        validates a reply
    read_usage(path, secrets=...)            reads the usage file a command kept

A token never reaches an argument or a document: `run_command` refuses a
command line or a request that holds one before the command starts. The module
reads no environment variable by name; the caller passes the tokens it holds.

A command runs as the leader of a process group of its own, with a guard in the group
(`bench/agent_watch.py`) that kills the group once the calling process is gone, so a caller
killed or out of memory leaves no command running. Process groups and signals are POSIX: the
module runs on Linux and macOS.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import shlex
import signal
import sys
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONTRACT = 1
# Standard output kept from a command; one that writes more is ended.
MAX_OUTPUT_BYTES = 1 << 20
# The end of standard error kept in a result's detail.
STDERR_TAIL_CHARS = 2000
# The start of a usage file outside the contract, quoted in the error that refuses it.
USAGE_EXCERPT_CHARS = 200
# Between the termination signal and the kill signal of a command past its budget.
KILL_GRACE_S = 2.0
# `LOOM_BASE_URL` of a task with no endpoint: an address that refuses connections.
UNREACHABLE_BASE_URL = "http://127.0.0.1:9"
CONFIGURATION_MAX_BYTES = 4096
CONFIGURATION_VALUE_MAX_CHARS = 200
# A descendant that left the process group can hold a pipe open: the wait for the
# pipes to end after the group is killed stops here.
PIPE_DRAIN_S = 5.0
# Starts the command with the guard beside it. It imports the standard library alone, and
# runs by path under `-I -S`: no PYTHON* variable, site package or package path reaches it.
WATCH = str(Path(__file__).resolve().with_name("agent_watch.py"))
_READ_CHUNK = 65536
_ENDPOINT_REQUIRED = ("base_url", "org", "run_id")
_REDACTED = "***"


class ReplyError(ValueError):
    """A command's output is not a reply of the contract; the message names the defect."""


@dataclass(frozen=True)
class CommandResult:
    """One run of a command.

    `outcome` is `reply` (`reply` holds the parsed document), `agent_error` (the
    command crashed or answered outside the contract: a broken run) or
    `over_budget` (it spent its time budget: a failed task); `detail` says why
    for the last two. `program` is the base name of the first argument, so a
    report names the program and never its arguments.
    """

    outcome: str
    program: str
    seconds: float
    reply: dict[str, Any] | None = None
    detail: str = ""


def _is_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def build_request(
    task: Mapping[str, Any],
    endpoint: Mapping[str, Any] | None,
    budget: Mapping[str, Any],
    usage_file: str | None = None,
) -> dict[str, Any]:
    """The request document; `endpoint` None is a task with no access, and `usage_file`
    the path the command keeps its usage in as it spends (`read_usage`), when given.

    Raises `ValueError` for a missing required key or a budget out of range.
    """
    request: dict[str, Any] = {"contract": CONTRACT, "task": dict(task)}
    if endpoint is not None:
        for key in _ENDPOINT_REQUIRED:
            if not isinstance(endpoint.get(key), str) or not endpoint[key]:
                raise ValueError(f"endpoint.{key} is required: a non-empty string")
        request["endpoint"] = dict(endpoint)
    max_seconds, max_calls = budget.get("max_seconds"), budget.get("max_calls")
    if type(max_seconds) not in (int, float) or not (0 < max_seconds < math.inf):
        raise ValueError("budget.max_seconds is required: a number above 0")
    if not _is_count(max_calls):
        raise ValueError("budget.max_calls is required: an integer, 0 or more")
    request["budget"] = {"max_seconds": max_seconds, "max_calls": max_calls}
    if usage_file is not None:
        request["usage_file"] = usage_file
    return request


def _relied_on(value: Any) -> list[dict[str, str]]:
    keys = ("kind", "namespace", "key")
    if not isinstance(value, list) or not all(
        isinstance(item, dict) and all(isinstance(item.get(key), str) for key in keys)
        for item in value
    ):
        raise ReplyError("relied_on is not a list of {kind, namespace, key} strings")
    return [{key: item[key] for key in keys} for item in value]


def _configuration(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ReplyError("configuration is not an object")
    for name, item in value.items():
        short = isinstance(item, str) and len(item) <= CONFIGURATION_VALUE_MAX_CHARS
        if not (short or type(item) in (bool, int, float)):
            raise ReplyError(
                f"configuration.{name[:40]} is not a number, a boolean or a string of at most "
                f"{CONFIGURATION_VALUE_MAX_CHARS} characters"
            )
    if len(json.dumps(value).encode()) > CONFIGURATION_MAX_BYTES:
        raise ReplyError(f"configuration is over {CONFIGURATION_MAX_BYTES} bytes as JSON")
    return value


def _tokens(value: Any, where: str) -> dict[str, int]:
    keys = ("input_tokens", "output_tokens")
    if not isinstance(value, dict) or not all(_is_count(value.get(key)) for key in keys):
        raise ReplyError(f"{where} lacks input_tokens or output_tokens: integers, 0 or more")
    return {key: value[key] for key in keys}


def _usage(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or not _is_count(value.get("calls")):
        raise ReplyError("usage.calls is missing or not an integer, 0 or more")
    usage: dict[str, Any] = {"calls": value["calls"], **_tokens(value, "usage")}
    if "by_model" in value:
        if not isinstance(value["by_model"], dict):
            raise ReplyError("usage.by_model is not an object")
        usage["by_model"] = {
            model: _tokens(tokens, "a usage.by_model entry")
            for model, tokens in value["by_model"].items()
        }
    return usage


def _models(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(model, str) for model in value):
        raise ReplyError("models is missing or not a list of model names")
    return value


def parse_reply(text: str) -> dict[str, Any]:
    """The reply in `text`, with `relied_on` and `configuration` filled in when absent.

    The whole text must be the one document, surrounding whitespace aside. A key
    the contract does not name is not kept. Raises `ReplyError` naming the defect.
    """
    if not text.strip():
        raise ReplyError("no output")
    try:
        document = json.loads(text)
    except (ValueError, RecursionError):  # RecursionError: a document nested too deep
        raise ReplyError("the output is not one JSON document") from None
    if not isinstance(document, dict):
        raise ReplyError("the output is not a JSON object")
    if type(document.get("contract")) is not int or document["contract"] != CONTRACT:
        raise ReplyError(f"contract is not {CONTRACT}")
    if not isinstance(document.get("answer"), dict):
        raise ReplyError("answer is missing or not an object")
    models = _models(document.get("models"))
    return {
        "contract": CONTRACT,
        "answer": document["answer"],
        "relied_on": _relied_on(document.get("relied_on", [])),
        "models": models,
        "configuration": _configuration(document.get("configuration", {})),
        "usage": _usage(document.get("usage")),
    }


def _usage_document(data: bytes) -> dict[str, Any]:
    try:
        # A UnicodeDecodeError is a ValueError, and a document nested too deep raises
        # RecursionError.
        document = json.loads(data.decode())
    except (ValueError, RecursionError):
        raise ReplyError("not one JSON document") from None
    if not isinstance(document, dict):
        raise ReplyError("not a JSON object")
    return {"models": _models(document.get("models")), "usage": _usage(document.get("usage"))}


def read_usage(path: str, secrets: Iterable[str] = ()) -> dict[str, Any] | None:
    """The usage a command kept in the usage file its request named, `{"models", "usage"}`
    read as a reply's are, and no more of it than of standard output; None when the command
    wrote none. Raises `ReplyError` naming the file for one that holds anything else, and
    quoting the start of one outside the reply's shape with each of `secrets` replaced."""
    where = f"usage file {path}"
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_OUTPUT_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ReplyError(f"{where}: {type(e).__name__}") from None
    if len(data) > MAX_OUTPUT_BYTES:
        raise ReplyError(f"{where}: more than {MAX_OUTPUT_BYTES} bytes")
    try:
        return _usage_document(data)
    except ReplyError as e:
        # Replaced before the cut, so no part of a token is left at its end.
        text = _redacted(data.decode("utf-8", "replace"), [s for s in secrets if s])
        raise ReplyError(f"{where}: {e}: it holds {text[:USAGE_EXCERPT_CHARS]!r}") from None


def child_environment(
    parent: Mapping[str, str],
    held_tokens: Iterable[str],
    agent_token: str | None,
    base_url: str,
    org: str,
) -> dict[str, str]:
    """The command's environment: `parent` without Loom's variables and the caller's tokens.

    A variable whose name starts `LOOM_`, or whose value is or holds a token of
    `held_tokens`, is left out; every other one (a provider key of the agent)
    is kept. Then `LOOM_API_KEY` is the agent's own token, with `LOOM_BASE_URL`
    and `LOOM_ORG`. `agent_token` None is a task with no endpoint: no
    `LOOM_API_KEY`, and a `LOOM_BASE_URL` that refuses connections.
    """
    held = [token for token in held_tokens if token]
    env = {
        name: value
        for name, value in parent.items()
        if not name.startswith("LOOM_") and not any(token in value for token in held)
    }
    env["LOOM_BASE_URL"] = UNREACHABLE_BASE_URL if agent_token is None else base_url
    env["LOOM_ORG"] = org
    if agent_token is not None:
        env["LOOM_API_KEY"] = agent_token
    return env


def _signal_group(pgid: int, sig: signal.Signals) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        # The group is gone already (macOS answers EPERM for one of exited processes).
        pass


async def _feed(stdin: asyncio.StreamWriter, payload: bytes) -> None:
    """Write the request, then close standard input."""
    try:
        stdin.write(payload)
        await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass  # the command ended without reading: its exit status and output say what it did
    finally:
        stdin.close()


async def _read_capped(stream: asyncio.StreamReader, kept: bytearray, limit: int) -> None:
    """Read `stream` into `kept` to its end, or until `kept` holds more than `limit` bytes."""
    while len(kept) <= limit and (chunk := await stream.read(_READ_CHUNK)):
        kept += chunk


async def _discard_rest(reading: asyncio.Future[None], stream: asyncio.StreamReader) -> None:
    """Once `reading` has stopped, read `stream` to its end and keep nothing."""
    await asyncio.wait({reading})
    while await stream.read(_READ_CHUNK):
        pass


async def _read_tail(stream: asyncio.StreamReader, kept: bytearray, limit: int) -> None:
    """Drain `stream`, keeping its last `limit` bytes in `kept`."""
    while chunk := await stream.read(_READ_CHUNK):
        kept += chunk
        del kept[:-limit]


def _redacted(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, _REDACTED)
    return text


async def run_command(
    cmd: str,
    request: Mapping[str, Any],
    env: Mapping[str, str],
    max_seconds: float,
    *,
    secrets: Iterable[str] = (),
    grace_seconds: float = KILL_GRACE_S,
) -> CommandResult:
    """Run `cmd` once on `request` and answer its reply, an `agent_error` or `over_budget`.

    `cmd` is split without a shell and runs as the leader of a process group of its own,
    with `env` as its whole environment, and a guard in the group kills the group once this
    process is gone. `secrets` are the caller's tokens and the agent's: a command line, a
    request or an `LC_CTYPE` of `env` that holds one raises `ValueError` before anything
    runs, and each is replaced in the kept end of standard error. A request with no UTF-8
    encoding raises `ValueError` before anything runs too. At `max_seconds` the group gets
    the termination signal and, `grace_seconds` later, the kill signal. Whatever the
    outcome, the group is killed before the function returns.
    """
    argv = shlex.split(cmd)
    if not argv:
        raise ValueError("the agent command is empty")
    held = [secret for secret in secrets if secret]
    payload = json.dumps(request, ensure_ascii=False)
    # The start passes LC_CTYPE as an argument (bench/agent_watch.py).
    ctype = f"={env['LC_CTYPE']}" if "LC_CTYPE" in env else "-"
    for secret in held:
        if secret in cmd or any(secret in argument for argument in argv):
            raise ValueError("the agent command holds a token: a token is never an argument")
        if secret in payload:
            raise ValueError("the request holds a token: a token is never in a document")
        if secret in ctype:
            raise ValueError("LC_CTYPE holds a token: the command's start passes it as an argument")
    stdin_bytes = payload.encode()  # raises here, before the command starts

    program = os.path.basename(argv[0])
    started = time.monotonic()
    # The guard reads the end of this pipe, whose write end only this process holds, as this
    # process's death.
    life_r, life_w = os.pipe()
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-S",
            WATCH,
            str(life_r),
            str(os.getpid()),
            ctype,
            "--",
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=dict(env),
            start_new_session=True,
            pass_fds=(life_r,),
        )
    except OSError as e:
        os.close(life_w)
        detail = f"the command did not start: {type(e).__name__}"
        return CommandResult("agent_error", program, time.monotonic() - started, detail=detail)
    except BaseException:
        # Anything else, an argument refused before any fork or a cancel included: closing
        # the write end lets a guard that started end what did.
        os.close(life_w)
        raise
    finally:
        os.close(life_r)
    assert process.stdin and process.stdout and process.stderr

    output, errors = bytearray(), bytearray()
    # The window's start can cut a token, which is then not replaced: the window is wider
    # than the kept characters by the longest token, and that margin is dropped after the
    # whole tokens are replaced.
    longest = max((len(secret) for secret in held), default=0)
    tail_bytes = 4 * (STDERR_TAIL_CHARS + longest)
    # `wait()` answers once the command has exited and its three pipes have ended.
    ended = asyncio.ensure_future(process.wait())
    reading = asyncio.ensure_future(_read_capped(process.stdout, output, MAX_OUTPUT_BYTES))
    tasks = [
        ended,
        reading,
        asyncio.ensure_future(_feed(process.stdin, stdin_bytes)),
        asyncio.ensure_future(_read_tail(process.stderr, errors, tail_bytes)),
    ]
    over_budget = False
    try:
        watched = {ended, reading}
        while not ended.done() and len(output) <= MAX_OUTPUT_BYTES:
            remaining = started + max_seconds - time.monotonic()
            if remaining <= 0:
                over_budget = True
                break
            _, watched = await asyncio.wait(
                watched, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
        if over_budget:
            _signal_group(process.pid, signal.SIGTERM)
            await asyncio.wait({ended}, timeout=grace_seconds)
    finally:
        # The leader cannot leave its group, so the kill signal always ends it, and the
        # guard with it. The pipes end once every process that holds them has: what is left
        # of standard output is read and dropped, and the wait is bounded.
        _signal_group(process.pid, signal.SIGKILL)
        os.close(life_w)
        tasks.append(asyncio.ensure_future(_discard_rest(reading, process.stdout)))
        await asyncio.wait(tasks, timeout=PIPE_DRAIN_S)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    seconds = time.monotonic() - started
    flooded = len(output) > MAX_OUTPUT_BYTES
    stderr_text = _redacted(errors.decode("utf-8", "replace"), held)
    if len(errors) == tail_bytes:  # a full window: its start may be the end of a token
        stderr_text = stderr_text[longest:]
    stderr_end = stderr_text[-STDERR_TAIL_CHARS:]

    def failed(outcome: str, why: str) -> CommandResult:
        detail = f"{why}: {stderr_end}" if stderr_end else why
        return CommandResult(outcome, program, seconds, detail=detail)

    if over_budget:
        return failed("over_budget", f"no reply within {max_seconds:g} s")
    if flooded:
        return failed("agent_error", f"more than {MAX_OUTPUT_BYTES} bytes of standard output")
    if process.returncode != 0:
        return failed("agent_error", f"exit status {process.returncode}")
    try:
        reply = parse_reply(output.decode("utf-8"))
    except UnicodeDecodeError:
        return failed("agent_error", "the output is not UTF-8")
    except ReplyError as e:
        return failed("agent_error", str(e))
    return CommandResult("reply", program, seconds, reply=reply)
