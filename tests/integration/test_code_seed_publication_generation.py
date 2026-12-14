"""The publication generation a read is bound to is the `rev` of the seed document: it moves
with every step of a seed and not with the head an ingest pass writes."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app import common
from server.code.app.index import seed_state
from server.code.store.index import CodeRepo
from server.core.ch import get_client
from tests.integration._resources import unique_org


@pytest.mark.asyncio
async def test_the_generation_moves_with_the_seed_document_and_not_with_the_head(
    ch_client: Any,
) -> None:
    org, ns = unique_org("seed-generation"), "code-feat"
    await get_client().connect()
    repo = CodeRepo()
    pair = (org, ns)
    await repo.set_state(org, ns, "git_head", "a" * 40)
    held, generations = await common._publication([pair])
    assert held == [] and generations == {pair: 0}

    await repo.set_state(org, ns, "git_head", "b" * 40)  # an ingest pass publishing
    assert (await common._publication([pair]))[1] == {pair: 0}

    await repo.set_state(org, ns, "git_head", "")
    await seed_state.offer(org, ns, ["code-main"])
    held, offered = await common._publication([pair])
    assert held == [] and offered[pair] > 0, "an offer holds no copied rows"

    await seed_state.advance(
        org, ns, seed_state.COPY, expect=(seed_state.CHOOSE,), base="code-main"
    )
    held, copying = await common._publication([pair])
    assert held == [pair] and copying[pair] > offered[pair]

    await seed_state.advance(org, ns, seed_state.HEAL, expect=seed_state.RUNNING)
    assert (await common._publication([pair]))[1][pair] > copying[pair]

    await repo.set_state(org, ns, "git_head", "c" * 40)
    await seed_state.complete(org, ns, built_from="code-main")
    held, ended = await common._publication([pair])
    assert held == [] and ended[pair] > copying[pair]
    await seed_state.forget(org, ns)
