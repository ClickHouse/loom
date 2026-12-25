"""The Loom side of an AX task: open a run with a time budget, check it between
steps, and close it however the work ends. `step()` stands in for the agent's
own work."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from typing import Literal

from loom import Agent, ValidationError

# A time budget only: a cost budget needs a session whose turns Loom records,
# which a sandboxed agent without the Claude Code or Codex plugin does not have.
BUDGET_SECONDS = 30 * 60


async def step(agent: Agent, n: int) -> bool:
    """One unit of the agent's work; True when the task is done. Inside the run
    scope, the write carries the run's id."""
    await remember(agent, f"ax/fix-flaky-test/step-{n}", f"step {n} ran in the AX sandbox")
    return n >= 3


async def remember(agent: Agent, memory_key: str, value: str) -> None:
    """`memory.set` of a step's note. The run reads nothing in Loom, so a server that
    refuses a bot's write declaring nothing after reading nothing (422
    `derivation_required`, naming no namespace and no setting) is sent it once more
    with `labels: []`, text from outside Loom. A server that never refuses it is never
    sent the field, and `agent.call` sends it from any 1.x SDK."""
    body = {"memory_key": memory_key, "value": value}
    try:
        await agent.call("memory.set", body)
        return
    except ValidationError as error:
        d = error.detail
        if d.get("reason") != "derivation_required" or d.get("namespaces") or d.get("setting"):
            raise
    await agent.call("memory.set", {**body, "labels": []})


async def work(agent: Agent, run_id: str) -> Literal["completed", "cancelled"]:
    """Run steps until the task is done or over budget; return the run's status."""
    n = 0
    while True:
        n += 1
        if await step(agent, n):
            return "completed"
        report = await agent.run.get(run_id)
        over = report.get("over_budget") or []  # absent on a server without budgets
        if over:
            # Loom only reports the budget; stopping is the agent's call.
            print(f"over budget ({', '.join(over)}); stopping")
            return "cancelled"


async def main() -> None:
    org = os.environ["LOOM_ORG"]
    namespace = os.environ["LOOM_NAMESPACE"]
    # AX kills the task 10 s after SIGTERM: one 5 s attempt per Loom call keeps
    # the run's close inside that. It applies to every call, so a transient Loom
    # error during the work fails the task; an agent that needs retries there
    # can close the run from a second Agent with these settings instead.
    retry = {"max_attempts": 1}
    async with Agent(org, namespace, "ax-fix-flaky-test", timeout_s=5.0, retry=retry) as agent:
        # The scope closes the run: as `run.status` on a clean exit, `failed` on
        # an error and `cancelled` on a cancellation, re-raising either.
        async with agent.run_scope(
            goal="Fix the flaky test", environment="ax", budget_seconds=BUDGET_SECONDS
        ) as run:
            # AX stops a task with SIGTERM. Once the run is open, cancelling lets it
            # close as cancelled (README.md says what an earlier SIGTERM leaves).
            loop = asyncio.get_running_loop()
            task = asyncio.current_task()
            assert task is not None
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
            try:
                run.status = await work(agent, run.run_id)
            finally:
                # The close is next however the work ended: a SIGTERM now must
                # not cancel it, and it fits in the 10 s AX allows.
                loop.add_signal_handler(signal.SIGTERM, lambda: None)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except asyncio.CancelledError:  # only SIGTERM cancels main()
        sys.exit(128 + signal.SIGTERM)
