"""code.session_timeline through the Python SDK's `Agent` and `loom call`, which send '-'
in whichever of session_id and run_id the caller leaves out: a session is read by its id
and by its run's, a missing run's answer names no session, and only a body naming
neither or both is refused. `code.agent_sessions` lists a session that used only memory."""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from loom import Agent
from loom.errors import ValidationError

from tests.integration._eventually import eventually
from tests.integration._guide_commands import LoomCall, filled, printed_calls

# The page that prints the `loom call` lines this test runs.
PAGE = "docs/features/code-index/agent-use.md"


async def test_the_sdk_and_loom_call_read_a_session_by_its_id_and_by_its_runs(
    control_plane_url: str,
    mint_test_token: Any,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    org = os.environ.get("LOOM_CODE_ORG") or pytest.skip("LOOM_CODE_ORG unset: no code repo")
    ns = os.environ.get("LOOM_CODE_NAMESPACE") or pytest.skip("LOOM_CODE_NAMESPACE unset")
    tag = uuid.uuid4().hex[:8]
    # A maintainer of the repository sees every session on it, under either auth posture.
    token = mint_test_token(
        org=org, namespaces=[ns], roles=["admin", "writer"], subject=f"sdk-timeline-{tag}"
    )
    session_id, run_id, path = f"sdk-{tag}", f"run-sdk-{tag}", f"src/sdk_{tag}.py"
    now_ms = int(time.time() * 1000)
    event = {
        "event_id": f"{now_ms:012x}{tag}",
        "ts_ms": now_ms,
        "tool": "Read",
        "path": path,
        "decision": "answered",
        "tokens": 400,
        "answer_tokens": 40,
    }
    async with Agent(
        org=org, namespace=ns, agent="sdk-timeline", base_url=control_plane_url, api_key=token
    ) as agent:
        listed = await agent.client.code.repos({"org": org})
        if ns not in {repo["namespace"] for repo in listed["repos"]}:
            pytest.skip(f"the server lists no code namespace {ns!r}")
        posted = await agent.client.code.hook_events(
            {"session_id": session_id, "client": "claude-code", "events": [event]}
        )
        assert posted["recorded"] == 1, posted
        await agent.client.run.begin({"run_id": run_id, "session_id": session_id, "goal": "sdk"})

        async def shown(**target: str) -> dict[str, Any] | None:
            out = await agent.client.code.session_timeline({"since_hours": 1, **target})
            return dict(out) if out["steps"] else None

        by_id = await eventually(
            lambda: shown(session_id=session_id), max_wait=30.0, description="the session"
        )
        assert (by_id["session_id"], [s["path"] for s in by_id["steps"]]) == (session_id, [path])
        by_run = await eventually(
            lambda: shown(run_id=run_id), max_wait=30.0, description="the run's session"
        )
        assert (by_run["session_id"], by_run["steps"]) == (session_id, by_id["steps"])
        # The Agent's own keyword puts the session in the identity it stamps.
        by_keyword = await agent.client.code.session_timeline(
            {"since_hours": 1}, session_id=session_id
        )
        assert by_keyword["steps"] == by_id["steps"]
        missing = await agent.client.code.session_timeline(
            {"run_id": f"run-sdk-{uuid.uuid4().hex}"}
        )
        assert (missing["session_id"], missing["empty_reason"]) == ("", "no_such_session")
        for body in ({}, {"session_id": session_id, "run_id": run_id}):
            with pytest.raises(ValidationError) as refused:
                await agent.client.code.session_timeline(body)
            assert "exactly one of session_id and run_id" in str(refused.value.detail), body

    rows = printed_calls(PAGE, frozenset({"code.session_timeline"}))
    assert len(rows) == 2, rows
    cli = LoomCall(control_plane_url, token, monkeypatch, tmp_path, capsys)
    for row in rows:
        argv = [*filled(row, {"session": session_id, "run": run_id}), "--org", org]
        printed = await cli.run(argv)
        assert (printed["session_id"], printed["steps"]) == (session_id, by_id["steps"]), argv


async def test_a_memory_only_session_is_listed_with_its_count(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """A session that read one memory and no code is in the list of the repository its run
    names, with that one memory counted."""
    org = os.environ.get("LOOM_CODE_ORG") or pytest.skip("LOOM_CODE_ORG unset: no code repo")
    ns = os.environ.get("LOOM_CODE_NAMESPACE") or pytest.skip("LOOM_CODE_NAMESPACE unset")
    tag = uuid.uuid4().hex[:8]
    memory_ns, session_id, key = f"mem-{tag}", f"sdk-mem-{tag}", f"fact/{tag}"
    token = mint_test_token(
        org=org, namespaces=[ns, memory_ns], roles=["admin", "writer"], subject=f"sdk-mem-{tag}"
    )
    async with Agent(
        org=org, namespace=memory_ns, agent="sdk-mem", base_url=control_plane_url, api_key=token
    ) as agent:
        repos = (await agent.client.code.repos({"org": org}))["repos"]
        repo = next((r for r in repos if r["namespace"] == ns), None)
        if repo is None:
            pytest.skip(f"the server lists no code namespace {ns!r}")
        run = {"run_id": f"run-mem-{tag}", "session_id": session_id, "goal": "sdk"}
        await agent.client.run.begin({**run, "repo": repo["repo"], "branch": repo["branch"]})
        await agent.client.memory.set({"memory_key": key, "value": "The retry limit is five"})
        await agent.client.memory.get({"memory_key": key}, session_id=session_id)

        async def listed() -> dict[str, Any] | None:
            out = await agent.client.code.agent_sessions({"namespace": ns})
            return next((s for s in out["sessions"] if s["session_id"] == session_id), None)

        row = await eventually(listed, max_wait=60.0, description="the session in the list")
        assert (row["memories_served"], row["namespaces"], row["mcp_calls"]) == (1, [], 0)
        assert row["own"] is True
