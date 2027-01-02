"""Recall a stored answer by a symptom that only its applicability cues mention."""

from __future__ import annotations

import os
import uuid

import pytest

from tests.integration._resources import connected, unique_org


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True])
async def test_cues_rank_the_answer_and_clear_on_same_value(bulk: bool) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await connected(lambda: _check_cues(bulk))


async def _check_cues(bulk: bool) -> None:
    from server.memory.api.models_bulk import MemoryBulkSetInput
    from server.memory.api.models_context import ContextPackInput
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.bulk_set import handle_memory_bulk_set
    from server.memory.app.context_pack import handle_context_pack
    from server.memory.app.search.handler import handle_memory_search
    from server.memory.app.write import handle_memory_set

    identity = dict(org=unique_org("cues"), namespace=uuid.uuid4().hex, agent="coder")
    cue = "quasar detector misalignment"
    key = "lesson"

    async def write(value: str, **fields) -> None:
        entry = dict(memory_key=key, value=value, **fields)
        if bulk:
            await handle_memory_bulk_set(MemoryBulkSetInput(**identity, entries=[entry]))
        else:
            await handle_memory_set(MemorySetInput(**identity, **entry, wait_for_verdict=True))

    query = MemorySearchInput(**identity, query=cue, search_mode="lexical", top_k=1)
    await write("Run the parity check.", applies_when=[cue])
    first = await handle_memory_search(query)
    assert first.results[0].memory_key == key
    assert cue not in first.results[0].content_excerpt

    answer = "Rebuild all the indexes."
    await write(answer)
    await handle_memory_set(
        MemorySetInput(
            **identity, memory_key="other", value="Detector vendor.", wait_for_verdict=True
        )
    )
    found = await handle_memory_search(query)
    assert found.results[0].memory_key == key
    assert answer in found.results[0].content_excerpt
    default = await handle_memory_search(MemorySearchInput(**identity, query=cue, top_k=1))
    assert default.results[0].memory_key == key
    pack = await handle_context_pack(ContextPackInput(**identity, mode="task", query=cue, top_k=1))
    assert answer in pack.rendered

    await write(answer, applies_when=[])
    assert (await handle_memory_search(query)).results[0].memory_key == "other"
