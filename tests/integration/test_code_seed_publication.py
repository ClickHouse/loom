"""A branch is being built from its add until its first index is finished (`git_head`), and
is read as any branch after that: the one check, `common.seeding_each`, on the live stores."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app import common
from server.code.app.index import seed_state
from server.code.store.index import CodeRepo
from server.core.ch import get_client
from tests.integration._resources import unique_org


@pytest.mark.asyncio
async def test_a_branch_is_held_from_its_add_until_its_first_index_and_read_after(
    ch_client: Any,
) -> None:
    org, ns = unique_org("seed-publication"), "code-feat"
    await get_client().connect()
    repo = CodeRepo()
    pair = (org, ns)
    await seed_state.offer(org, ns, ["code-main"])
    assert await common.seeding_each([pair]) == [pair], "the add holds the branch"

    await seed_state.advance(
        org, ns, seed_state.COPY, expect=(seed_state.CHOOSE,), base="code-main"
    )
    assert await common.seeding_each([pair]) == [pair]
    await seed_state.advance(org, ns, seed_state.HEAL, expect=seed_state.RUNNING)
    await repo.set_state(org, ns, "git_head", "a" * 40, detail="code.reindex (was b)")
    assert await common.seeding_each([pair]) == [pair], "a manual head is no first index"

    await repo.set_state(org, ns, "git_head", "c" * 40, detail="seeded")
    await seed_state.advance(org, ns, seed_state.FINISH, expect=seed_state.RUNNING)
    assert await common.seeding_each([pair]) == [], "the finish's head is the first index"
    await seed_state.complete(org, ns, built_from="code-main")
    await repo.set_state(org, ns, "git_head", "d" * 40, detail="base abc123def456")
    assert await common.seeding_each([pair]) == [], "after it, a later commit moves nothing"

    await seed_state.forget(org, ns)
    await repo.set_state(org, ns, "git_head", "a" * 40, detail="backfill")
    await seed_state.offer(org, ns, ["code-main"])
    assert await common.seeding_each([pair]) == [], "a head under `choose` is a full build's"
    await seed_state.forget(org, ns)
