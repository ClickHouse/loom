"""The SDK's run live state: `RunClient.begin` and `RunClient.progress` send only the
fields given, and a run scope opens its turn once on entry, in the async and the blocking
form, without a failed, cancelled or slow report ever failing the block, and without an
interrupted one leaving the scope bound as the active run."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from loom import Agent, SyncAgent
from loom.run import current_run


class _Transport:
    session_protection = None

    def __init__(
        self, *, progress_error: BaseException | None = None, progress_stall_s: float = 0.0
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.progress_error = progress_error
        self.progress_stall_s = progress_stall_s

    async def post(
        self, op_path: str, payload: dict[str, Any], idempotency_key: Any = None, **_: Any
    ) -> dict[str, Any]:
        self.calls.append((op_path, payload))
        if op_path == "/v1/run.progress" and self.progress_error is not None:
            raise self.progress_error
        if op_path == "/v1/run.progress":
            await asyncio.sleep(self.progress_stall_s)
        if op_path == "/v1/run.begin":
            return {"run_id": "run-1"}
        return {"run_id": payload.get("run_id", "")}

    async def close(self) -> None:
        pass

    def bodies(self, op_path: str) -> list[dict[str, Any]]:
        return [p for o, p in self.calls if o == op_path]


def _agent(transport: _Transport) -> Agent:
    agent = Agent(org="o", namespace="n", agent="ag", api_key="x")
    agent.transport = transport  # type: ignore[assignment]
    return agent


async def test_begin_sends_the_live_state_fields_only_when_set() -> None:
    t = _Transport()
    agent = _agent(t)
    await agent.run.begin(goal="g")
    await agent.run.begin(
        goal="g", repo="github.com/acme/api", branch="main", task_id="T-1", presence="off"
    )
    bare, full = t.bodies("/v1/run.begin")
    assert not {"repo", "branch", "head_sha", "base_commit", "task_id", "presence"} & set(bare)
    assert {k: full[k] for k in ("repo", "branch", "task_id", "presence")} == {
        "repo": "github.com/acme/api",
        "branch": "main",
        "task_id": "T-1",
        "presence": "off",
    }
    assert "head_sha" not in full


async def test_progress_sends_only_the_fields_given() -> None:
    t = _Transport()
    await _agent(t).run.progress("r1", turn_open=False, waiting="", last_action="ran pytest")
    (body,) = t.bodies("/v1/run.progress")
    assert body == {
        "org": "o",
        "namespace": "n",
        "run_id": "r1",
        "turn_open": False,
        "waiting": "",
        "last_action": "ran pytest",
    }


async def test_an_async_scope_opens_its_turn_once_with_a_signal() -> None:
    t = _Transport()
    agent = _agent(t)
    async with agent.run_scope(goal="g") as run:
        assert run.run_id == "run-1"
        await run.progress(last_action="ran pytest")
        await run.progress(waiting="permission")
    opened, action, waited = t.bodies("/v1/run.progress")
    assert (opened["run_id"], opened["turn_open"]) == ("run-1", True)
    assert "signal_seq" not in action, "only turn and wait reports carry a signal"
    assert waited["signal_seq"] > opened["signal_seq"]
    assert [o for o, _ in t.calls] == [
        "/v1/run.begin",
        "/v1/run.progress",
        "/v1/run.progress",
        "/v1/run.progress",
        "/v1/run.complete",
    ]


async def test_a_scopes_signals_keep_growing_within_one_millisecond(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import loom.run

    monkeypatch.setattr(loom.run.time, "time_ns", lambda: 5_000_000_000)
    t = _Transport()
    async with _agent(t).run_scope(goal="g") as run:
        await run.progress(turn_open=False)
    seqs = [b["signal_seq"] for b in t.bodies("/v1/run.progress")]
    assert seqs == [5_000, 5_001]


async def test_a_failed_report_never_fails_the_block() -> None:
    t = _Transport(progress_error=RuntimeError("ledger down"))
    async with _agent(t).run_scope(goal="g") as run:
        assert await run.progress(doing="x") is None
    assert t.bodies("/v1/run.complete")[0]["status"] == "completed"


async def test_a_misspelled_field_is_a_programming_error_not_a_failed_report() -> None:
    t = _Transport()
    async with _agent(t).run_scope(goal="g") as run:
        with pytest.raises(TypeError):
            await run.progress(doign="x")  # type: ignore[call-arg]


def test_a_blocking_scope_opens_its_turn_once() -> None:
    t = _Transport()
    with SyncAgent("o", "n", "ag", base_url="http://x", api_key="k") as sa:
        sa._agent.transport = t  # type: ignore[assignment]
        with sa.run_scope(goal="g") as run:
            assert run.run_id == "run-1"
    (opened,) = t.bodies("/v1/run.progress")
    assert (opened["run_id"], opened["turn_open"]) == ("run-1", True)
    assert [o for o, _ in t.calls] == ["/v1/run.begin", "/v1/run.progress", "/v1/run.complete"]


async def test_an_interrupted_turn_report_leaves_no_active_run() -> None:
    """The scope is bound before its turn report, so the report carries the run's label;
    a report that does not return fails the entry, which no exit follows, and the entry
    unbinds the scope itself."""
    t = _Transport(progress_error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        async with _agent(t).run_scope(goal="g"):
            pass
    assert current_run() is None


def _blocking_block(t: _Transport, **agent: Any) -> list[str]:
    """The block of a blocking scope runs bound to its run and completes it; the ops sent."""
    with SyncAgent("o", "n", "ag", base_url="http://x", api_key="k", **agent) as sa:
        sa._agent.transport = t  # type: ignore[assignment]
        with sa.run_scope(goal="g") as run:
            assert current_run() is run
        assert current_run() is None
    return [o for o, _ in t.calls]


def test_a_cancelled_blocking_turn_report_never_fails_the_block() -> None:
    t = _Transport(progress_error=asyncio.CancelledError())
    assert _blocking_block(t)[-1] == "/v1/run.complete"
    assert t.bodies("/v1/run.complete")[0]["status"] == "completed"


def test_a_blocking_turn_report_past_the_call_timeout_never_fails_the_block() -> None:
    t = _Transport(progress_stall_s=0.5)
    ops = _blocking_block(t, call_timeout_s=0.05)
    assert ops == ["/v1/run.begin", "/v1/run.progress", "/v1/run.complete"]
    assert t.bodies("/v1/run.complete")[0]["status"] == "completed"


def test_an_interrupted_blocking_turn_report_leaves_no_active_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t = _Transport()
    with SyncAgent("o", "n", "ag", base_url="http://x", api_key="k") as sa:
        sa._agent.transport = t  # type: ignore[assignment]
        run_on_loop = sa._run

        def interrupted(coro: Any) -> Any:
            if coro.__qualname__ != "RunScope.progress":
                return run_on_loop(coro)
            coro.close()
            raise KeyboardInterrupt

        monkeypatch.setattr(sa, "_run", interrupted)
        with pytest.raises(KeyboardInterrupt), sa.run_scope(goal="g"):
            pass
        assert current_run() is None
