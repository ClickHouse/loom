"""The publication generation a read is bound to is the version of the seed cursor row: it
moves with every cursor write of a seed and not with the head an ingest pass writes."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app import common
from server.code.store.index import CodeRepo
from server.core.ch import get_client
from tests.integration._resources import unique_org


@pytest.mark.asyncio
async def test_the_generation_moves_with_the_seed_cursor_and_not_with_the_head(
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
    await repo.set_state(org, ns, "seed_cursor", "copy")
    held, copying = await common._publication([pair])
    assert held == [pair] and copying[pair] > 0

    await repo.set_state(org, ns, "seed_cursor", "heal")
    assert (await common._publication([pair]))[1][pair] > copying[pair]

    await repo.set_state(org, ns, "git_head", "c" * 40)
    await repo.set_state(org, ns, "seed_cursor", "")
    held, ended = await common._publication([pair])
    assert held == [] and ended[pair] > copying[pair]
