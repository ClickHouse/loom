"""memory.stack against a live ClickHouse: a stack with a seed query serves the procedure
that matches it after the memories it lists, and one without a seed query matches none.

Handlers run in-process; skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import os

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("stackprocs")
SITUATION = "Ship a release of the widgets service"


@pytest.fixture
async def stacked(ch_client) -> dict[str, str]:
    """A namespace holding one memory and one procedure."""
    from server.core.ch import get_client
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_procedure import ProcedureAddInput
    from server.memory.app import after_write
    from server.memory.app.procedure import handle_procedure_add
    from server.memory.app.write import handle_memory_set

    await get_client().connect()
    namespace = f"stack-procs-{os.urandom(3).hex()}"
    who = {"org": ORG, "namespace": namespace, "agent": "claude-code"}
    await handle_memory_set(
        MemorySetInput(
            **who, memory_key="release-owner", value="The platform team owns widget releases."
        )
    )
    added = await handle_procedure_add(
        ProcedureAddInput(
            **who,
            name="release",
            situation=SITUATION,
            steps=["Tag the commit.", "Push the tag."],
        )
    )
    # A new key's vectors are written after its answer: the match reads them.
    await after_write.drain()
    return {"namespace": namespace, "procedure": added.memory_key}


async def test_a_stack_serves_its_matched_procedure_after_its_listing(stacked) -> None:
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app.stack import handle_memory_stack

    stack = await handle_memory_stack(
        MemoryStackInput(
            org=ORG,
            namespace=stacked["namespace"],
            agent="claude-code",
            seed_query=SITUATION,
        )
    )
    entries = [(e.section, e.memory_key) for e in stack.entries]
    assert ("recent_recall", "release-owner") in entries
    assert entries[-1] == ("procedure", stacked["procedure"])


async def test_a_stack_without_a_seed_query_matches_no_procedure(stacked) -> None:
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app.stack import handle_memory_stack

    stack = await handle_memory_stack(
        MemoryStackInput(org=ORG, namespace=stacked["namespace"], agent="claude-code")
    )
    assert stack.section_counts["procedure"] == 0
    assert ("recent_recall", "release-owner") in [(e.section, e.memory_key) for e in stack.entries]
