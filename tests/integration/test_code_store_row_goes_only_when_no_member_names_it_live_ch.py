"""A store row goes away only when no member names it.

Members of one repository share a chunk; erasing one of them never removes a row the
trunk or another branch still reads. Every member holds the same file and a file of its
own. A member is unpinned (it reads the store through its member rows) or pinned (it
reads rows of its own and still names the store rows it published). Each case erases
members through the erasure saga's own steps, in their order (succession, the namespace
purge, the store release, the forget), then asks the survivor, through `code.search`,
`code.grep` and `code.read`, for the shared file and for its own, and counts the store's
rows: they are exactly the ones the survivor names.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.app.index import repo_registry
from server.code.app.index.retire import code_tables_keyed_by_namespace, refresh_code_views
from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.app.index.store_control.keeper import membership
from server.code.app.index.store_control.keeper import pin as store_pin
from server.code.domain.index import stores
from server.code.store.index import content_store
from server.erasure.store import steps_memory
from server.settings import settings
from tests.integration import _store_fleet_fakes as fleet_fakes
from tests.integration import _store_world as sw
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def world(
    request: pytest.FixtureRequest, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[sw.World]:
    async def eligible(_org: str, _ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_store_intent_grace_seconds", 0)
    # A pin waits for a fleet that reads stores: this one does.
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    try:
        yield await sw.build(unique_org("store-erase"), int(request.param))
    finally:
        sw.reset()


async def _erase(w: sw.World, ns: str) -> None:
    """The erasure saga's steps for one namespace, in the saga's order."""
    await membership.succeed_trunk(w.org, ns)
    await steps_memory.purge_code_index_by_namespace(
        w.org,
        ns,
        code_tables=code_tables_keyed_by_namespace,
        refresh_views=refresh_code_views,
    )
    await membership.release_member(w.org, ns)
    await membership.forget_member(w.org, ns)
    await repo_registry.read_stores()


PREFIX_TWIN = "loom.code_chunks_prefix"


async def _fill_prefix_twin(w: sw.World) -> None:
    """A prefix twin row for every live chunk of the store, as the twin's fill writes them
    (the fixture's embedder configures no twin, and a twin that holds nothing proves nothing)."""
    await w.ch.execute(
        f"""
        INSERT INTO {PREFIX_TWIN} (org, namespace, embedding_model, path, chunk_id, scope, kind,
            start_line, end_line, embedding, embedding_dim, indexed_commit, tombstoned_at,
            created_at, version)
        SELECT org, namespace, 'twin-8', path, chunk_id, scope, kind, start_line, end_line,
            CAST(arraySlice(CAST(embedding AS Array(Float32)), 1, 8) AS Array(BFloat16)),
            toUInt16(8), indexed_commit, tombstoned_at, created_at, version
        FROM loom.code_chunks FINAL
        WHERE org = {{o:String}} AND namespace = {{s:String}} AND tombstoned_at IS NULL
        """,
        {"o": w.org, "s": w.store},
    )


# (id, members, pinned members by index, members erased in order, survivor index)
CASES = [
    ("both-unpinned", 2, set(), [0], 1),
    ("erased-unpinned-survivor-pinned", 2, {1}, [0], 1),
    ("erased-pinned-survivor-unpinned", 2, {0}, [0], 1),
    ("three-erase-two-survivor-unpinned", 3, {1}, [0, 1], 2),
    ("three-erase-two-survivor-pinned", 3, {0, 2}, [0, 1], 2),
]


@pytest.mark.parametrize(
    ("world", "pinned", "erased", "survivor"),
    [c[1:] for c in CASES],
    ids=[c[0] for c in CASES],
    indirect=["world"],
)
async def test_erasing_members_leaves_the_survivor_every_row_it_names(
    world: sw.World,
    monkeypatch: pytest.MonkeyPatch,
    pinned: set[int],
    erased: list[int],
    survivor: int,
) -> None:
    w = world
    for i in sorted(pinned):
        await store_pin.pin(w.org, w.members[i], repo=w.repo)
    for i, ns in enumerate(w.members):
        assert stores.is_pinned(w.org, ns) == (i in pinned)
    survivor_ns = w.members[survivor]
    # The shared file is one store row every member names; each member's own file is its own.
    named = [await sw.named_ids(w, ns) for ns in w.members]
    shared = set.intersection(*named)
    assert len(shared) >= 1
    assert await sw.store_ids(w) == set().union(*named)
    await _fill_prefix_twin(w)
    assert await sw.store_ids(w, PREFIX_TWIN) == await sw.store_ids(w)
    before = await sw.reads(w, survivor_ns, monkeypatch)
    sw.assert_serves(before, survivor_ns)

    gone: set[str] = set()
    for i in erased:
        await _erase(w, w.members[i])
        gone.add(w.members[i])
        assert await sw.named_ids(w, w.members[i]) == set()
        assert await sw.own_ids(w, w.members[i]) == set()
        # After each erasure, everyone left still reads what they named.
        for left in w.members:
            if left not in gone:
                sw.assert_serves(await sw.reads(w, left, monkeypatch), left)

    assert await sw.reads(w, survivor_ns, monkeypatch) == before
    # The store's rows are exactly the survivor's, the shared chunk among them.
    survivors = [ns for ns in w.members if ns not in gone]
    kept = set().union(*[await sw.named_ids(w, ns) for ns in survivors])
    assert shared <= kept
    assert await sw.store_ids(w) == kept
    assert await sw.store_ids(w, PREFIX_TWIN) == kept, "the twin keeps what the store keeps"
