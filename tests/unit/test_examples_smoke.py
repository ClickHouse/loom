"""Every script directly under examples/ runs end to end against a scripted Loom
(the course starter's grader, and the lab functions it calls, run in
test_course_starter.py).

Each example is loaded by path and driven against an httpx MockTransport
that answers the ops it calls, so a renamed SDK method or a changed
signature fails here rather than in a reader's terminal. The scripted
server records every op so each test can check what the example did —
including that it wrote where it said it would.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import sys
import time
import types
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples"


def load(name: str, monkeypatch: pytest.MonkeyPatch | None = None) -> ModuleType:
    """The example as a module; with `monkeypatch`, registered under its name while the
    test runs, which a module that defines a dataclass needs."""
    spec = importlib.util.spec_from_file_location(f"example_{name}", EXAMPLES / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    if monkeypatch is not None:
        monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


Handler = Callable[[str, dict[str, Any]], dict[str, Any] | None]


def serve(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> list[tuple[str, dict[str, Any]]]:
    """Route the SDK's HTTP client to `handler(op, body)`; a None answer is a
    generic `{}`. Returns the (op, body) log."""
    calls: list[tuple[str, dict[str, Any]]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        op = req.url.path.removeprefix("/v1/")
        body = json.loads(req.content or b"{}")
        calls.append((op, body))
        return httpx.Response(200, json=handler(op, body) or {})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    for var in ("LOOM_ORG", "LOOM_NAMESPACE", "LOOM_AGENT", "LOOM_AUTO_RUN", "LOOM_MENTOR_BRIEF"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LOOM_API_KEY", "test-token")
    monkeypatch.setenv("LOOM_BASE_URL", "http://loom.test")
    return calls


def ops(calls: list[tuple[str, dict[str, Any]]]) -> list[str]:
    return [op for op, _ in calls]


# ---- log_conversation --------------------------------------------------------


async def test_log_conversation_appends_every_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = serve(monkeypatch, lambda op, body: {"ok": True})
    example = load("log_conversation")
    await example.main()
    appends = [b for op, b in calls if op == "conversation.append"]
    assert [(b["role"], b["content"]) for b in appends] == list(example.TURNS)
    assert len({b["thread_id"] for b in appends}) == 1
    assert ops(calls)[0] == "conversation.create"
    assert {(b["org"], b["namespace"]) for _, b in calls} == {("dev", "examples")}


# ---- ledger_run -------------------------------------------------------------


async def test_ledger_run_credits_the_fact_it_relied_on(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(op: str, body: dict[str, Any]) -> dict[str, Any] | None:
        if op == "run.begin":
            return {"run_id": "run-1", "status": "running"}
        if op == "memory.search":
            return {"results": []}
        if op == "memory.get":
            return {"found": True, "memory_key": body["memory_key"], "value": "x", "version": 1}
        if op == "run.complete":
            return {"run_id": body["run_id"], "status": body.get("status")}
        return {"memory_key": body.get("memory_key", "")}

    calls = serve(monkeypatch, handler)
    example = load("ledger_run")
    out = await example.run_task(org="dev", namespace="examples")
    assert out["run_id"] == "run-1"
    assert out["memories_used"] == [example.DEPLOY_KEY]
    complete = next(b for op, b in calls if op == "run.complete")
    assert complete["memories_used"] == [example.DEPLOY_KEY]
    assert "run.begin" in ops(calls) and ops(calls)[-1] == "run.complete"


# ---- onboarding_walkthrough -------------------------------------------------


async def test_onboarding_walkthrough_reaches_a_correct_answer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    example = load("onboarding_walkthrough")
    from loom.reference_client import ARCHETYPES

    def handler(op: str, body: dict[str, Any]) -> dict[str, Any] | None:
        if op == "ops.capabilities":
            names = [*ARCHETYPES["memory_app"], "namespace.register"]
            return {"ops": [{"name": n} for n in names], "build_commit": "t"}
        if op == "namespace.register":
            return {"registered": True}
        if op == "memory.ask":
            return {
                "answer": "Tuesday and Thursday.",
                "abstain": False,
                "memory_keys": ["deploy_window"],
            }
        if op == "memory.outcome":
            return {"recorded": True}
        return {"memory_key": body.get("memory_key", "")}

    calls = serve(monkeypatch, handler)
    argv = ["--org", "dev", "--namespace", "examples", "--owner", "you@example.com"]
    assert await example.main(argv) == 0
    assert "correct" in capsys.readouterr().out
    assert ops(calls).count("memory.outcome") == 2


def test_onboarding_walkthrough_help() -> None:
    import asyncio

    example = load("onboarding_walkthrough")
    with pytest.raises(SystemExit) as ei:
        asyncio.run(example.main(["--help"]))
    assert ei.value.code == 0


# ---- claude_agent_loop ------------------------------------------------------


class _FakeMessages:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.requests.append(kwargs)
        return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text="Noted.")])


def _fake_anthropic(monkeypatch: pytest.MonkeyPatch) -> _FakeMessages:
    messages = _FakeMessages()
    module = types.ModuleType("anthropic")
    module.AsyncAnthropic = lambda **_: types.SimpleNamespace(messages=messages)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "anthropic", module)
    return messages


async def test_claude_agent_loop_recalls_reasons_and_writes_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages = _fake_anthropic(monkeypatch)

    def handler(op: str, body: dict[str, Any]) -> dict[str, Any] | None:
        if op == "memory.search":
            return {"results": [], "abstain": True}
        if op == "memory.set_from_messages":
            return {"written": [{"memory_key": "ops:deploy-days"}]}
        return None

    calls = serve(monkeypatch, handler)
    turns = iter(["we deploy Tue/Thu, never Friday"])

    def fake_input(_prompt: str = "") -> str:
        try:
            return next(turns)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr("builtins.input", fake_input)
    example = load("claude_agent_loop")
    await example.main()
    assert len(messages.requests) == 1
    assert messages.requests[0]["model"] == example.MODEL
    wrote = next(b for op, b in calls if op == "memory.set_from_messages")
    assert [m["role"] for m in wrote["messages"]] == ["user", "assistant"]
    assert "memory.search" in ops(calls)
    assert {b.get("namespace") for _, b in calls if "namespace" in b} == {"examples"}


def test_claude_agent_loop_names_its_missing_prerequisite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "anthropic", None)  # import raises ImportError
    with pytest.raises(SystemExit) as ei:
        load("claude_agent_loop")
    assert "pip install anthropic" in str(ei.value.code)


# ---- task_result_receiver ---------------------------------------------------


def loom_time(epoch: float, timespec: str = "seconds") -> str:
    """A time as Loom returns it: UTC with no offset; `updated_at` in whole seconds, an
    event's `ts` in milliseconds."""
    return datetime.fromtimestamp(epoch, UTC).replace(tzinfo=None).isoformat(timespec=timespec)


async def test_task_result_receiver_posts_each_finished_task_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    example = load("task_result_receiver", monkeypatch)
    store = example.Store(tmp_path / "receiver.sqlite")
    after = loom_time(store.started + 1)
    before = loom_time(store.started - 86_400)
    github = "https://github.com/acme/api/issues/812"

    def task(task_id: str, status: str, **fields: Any) -> dict[str, Any]:
        return {
            "task_id": task_id,
            "title": f"Task {task_id}",
            "status": status,
            "disclosure": "public_ok",
            "origin": github,
            "outcome": {"summary": f"{task_id} is fixed."},
            "reason": "",
            "brief": {"objective": "stays in Loom"},
            "updated_at": after,
            **fields,
        }

    tasks = {
        "t-github": task("t-github", "done"),
        "t-linear": task(
            "t-linear",
            "failed",
            origin="https://linear.app/acme/issue/ENG-123/flaky-upload",
            reason="the bucket is gone",
        ),
        "t-confidential": task("t-confidential", "done", disclosure="confidential"),
        "t-free-text": task("t-free-text", "done", origin="the standup on Monday"),
        "t-reopened": task("t-reopened", "in_progress"),
        "t-history": task("t-history", "done", updated_at=before),
        "t-outage": task("t-outage", "done", origin="https://github.com/acme/api/issues/813"),
        "t-elsewhere": task("t-elsewhere", "done", origin="https://github.com/other/api/issues/1"),
    }

    def handler(op: str, body: dict[str, Any]) -> dict[str, Any] | None:
        if op == "task.get":
            found = tasks.get(body["task_id"])
            return {"found": found is not None, "task": found}
        return None

    calls = serve(monkeypatch, handler)
    posts: list[httpx.Request] = []

    def trackers(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        if request.url.path.endswith("/813/comments"):
            return httpx.Response(502)
        if request.url.host == "api.github.com":
            return httpx.Response(201, json={"id": 1})
        query = json.loads(request.content)["query"]
        if "issue(id:" in query:
            return httpx.Response(200, json={"data": {"issue": {"id": "issue-uuid"}}})
        return httpx.Response(200, json={"data": {"commentCreate": {"success": True}}})

    events = [
        {"seq": seq, "task_id": t, "event": s, "from_status": "in_progress", "to_status": s}
        for seq, (t, s) in enumerate(
            [
                ("t-github", "done"),
                ("t-linear", "failed"),
                ("t-confidential", "done"),
                ("t-free-text", "done"),
                ("t-reopened", "done"),
                ("t-history", "done"),
                ("t-unknown", "done"),
                ("t-outage", "done"),
                ("t-elsewhere", "done"),
            ],
            start=1,
        )
    ]
    # Declined in triage: never queued, so never read.
    triaged = {"seq": 10, "task_id": "t-triaged", "from_status": "triage", "to_status": "wont_do"}
    store.queue("ci-bot", [*events, triaged])
    drain = functools.partial(
        example.drain,
        allow=example.Allow(frozenset({"acme/api"}), frozenset({"ENG"})),
        max_disclosure="public_ok",
        env={"GITHUB_TOKEN": "<github token>", "LINEAR_API_KEY": "<linear api key>"},
    )
    async with (
        example.Agent("acme", "my-team", "task-result-receiver") as agent,
        httpx.AsyncClient(transport=httpx.MockTransport(trackers)) as http,
    ):
        assert await drain(agent, http, store) == 2
        # Loom delivers the batch again: nothing is read or posted twice.
        store.queue("ci-bot", events)
        assert await drain(agent, http, store) == 0
    # The refused post is due again after the first wait.
    retry_at = time.time() + example.RETRY_SECONDS + 1
    assert [(r.task_id, r.seq) for r in store.due(now=retry_at)] == [("t-outage", 8)]
    store.close()

    assert sorted(b["task_id"] for op, b in calls if op == "task.get") == sorted(
        [*tasks, "t-unknown"]
    )
    to_github = [r for r in posts if r.url.host == "api.github.com"]
    assert [str(r.url) for r in to_github] == [
        "https://api.github.com/repos/acme/api/issues/812/comments",
        "https://api.github.com/repos/acme/api/issues/813/comments",
    ]
    assert to_github[0].headers["authorization"] == "Bearer <github token>"
    comment = json.loads(to_github[0].content)["body"]
    assert (
        comment
        == 'Loom task "Task t-github" is done.\n\nt-github is fixed.\n\nloom-task: t-github event 1'
    )
    to_linear = [json.loads(r.content) for r in posts if r.url.host == "api.linear.app"]
    assert [r.headers["authorization"] for r in posts if r.url.host == "api.linear.app"] == [
        "<linear api key>"
    ] * 2
    assert to_linear[0]["variables"] == {"id": "ENG-123"}
    created = to_linear[1]["variables"]["input"]
    assert created["issueId"] == "issue-uuid"
    assert created["body"].splitlines()[-1] == "loom-task: t-linear event 2"
    assert "Reason: the bucket is gone" in created["body"]
    assert all("stays in Loom" not in r.content.decode() for r in posts)


async def test_task_result_receiver_polls_from_its_cursor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    example = load("task_result_receiver", monkeypatch)
    store = example.Store(tmp_path / "receiver.sqlite")
    now = loom_time(store.started + 1, "milliseconds")
    old = loom_time(store.started - 86_400, "milliseconds")

    def event(seq: int, task_id: str, to_status: str, ts: str = now) -> dict[str, Any]:
        statuses = {"from_status": "in_progress", "to_status": to_status}
        return {"seq": seq, "task_id": task_id, "event": to_status, **statuses, "ts": ts}

    answers = {
        0: {"events": [event(4, "t-old", "done", old), event(5, "t-1", "in_progress")]},
        5: {"events": [event(6, "t-1", "done"), event(7, "t-2", "failed")]},
    }

    def handler(op: str, body: dict[str, Any]) -> dict[str, Any] | None:
        out = answers[body["since_seq"]]
        return {**out, "next_seq": out["events"][-1]["seq"], "waited_ms": 0}

    calls = serve(monkeypatch, handler)
    async with example.Agent("acme", "my-team", "task-result-receiver") as agent:
        await example.poll(agent, store, "ci-bot")
        assert store.due() == []
        await example.poll(agent, store, "ci-bot")
    assert [(r.seq, r.task_id, r.status) for r in store.due()] == [
        (6, "t-1", "done"),
        (7, "t-2", "failed"),
    ]
    assert store.cursor("ci-bot") == 7
    store.close()
    sent = [(b["inbox"], b["since_seq"], b["limit"], b["wait_seconds"]) for _, b in calls]
    assert ops(calls) == ["task.updates"] * 2
    assert sent == [("ci-bot", 0, example.POLL_LIMIT, 30), ("ci-bot", 5, example.POLL_LIMIT, 30)]
