"""The erasure of a member leaves none of the publication state the member kept.

A pinned member's publication keeps three state rows under its namespace: the mark of the
last whole publication, the published marker and the cursor of a publication a pass cut.
A namespace erased and added again under the same name must start from nothing: a cursor
or a marker that survived the erasure would resume a publication of rows that are gone,
or call the new index published at a head it never reached. The erasure's own steps run
in the saga's order, as in `test_code_store_row_goes_only_when_no_member_names_it_live_ch`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.app.index import repo_registry, store_publish
from server.code.app.index.retire import code_tables_keyed_by_namespace, refresh_code_views
from server.code.app.index.store_control.keeper import membership
from server.code.domain.index import stores
from server.code.store.index import content_store
from server.erasure.store import steps_memory
from server.settings import settings
from tests.integration import _store_world as sw
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

_KEYS = (store_publish.MARK_KEY, store_publish.MARKER_KEY, store_publish.CURSOR_KEY)


@pytest.fixture
async def world(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[sw.World]:
    async def eligible(_org: str, _ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_store_intent_grace_seconds", 0)
    try:
        yield await sw.build(unique_org("store-erase-state"), 2)
    finally:
        sw.reset()


async def _publication_state(w: sw.World, ns: str) -> dict[str, str]:
    """The publication keys `ns` holds now (a key never written, or erased, is absent)."""
    rows = await w.ch.query_all(
        "SELECT state_key, state_value FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND state_key IN {keys:Array(String)}",
        {"org": w.org, "ns": ns, "keys": list(_KEYS)},
    )
    return {str(r["state_key"]): str(r["state_value"]) for r in rows}


async def _state_of_store(w: sw.World) -> list[str]:
    rows = await w.ch.query_all(
        "SELECT state_key FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY state_key",
        {"org": w.org, "ns": w.store},
    )
    return [str(r["state_key"]) for r in rows]


async def _erase(w: sw.World, ns: str) -> None:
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


async def _publication_began(w: sw.World, ns: str) -> None:
    """What a pass that published the member and was cut leaves under its namespace."""
    await w.repo.set_state(w.org, ns, store_publish.MARK_KEY, "123")
    await w.repo.set_state(w.org, ns, store_publish.MARKER_KEY, '{"commit": "a", "top": 7}')
    await w.repo.set_state(w.org, ns, store_publish.CURSOR_KEY, '{"after": "src/z.py"}')
    assert set(await _publication_state(w, ns)) == set(_KEYS)


async def test_an_erased_members_publication_state_goes_with_it(world: sw.World) -> None:
    w = world
    gone, kept = w.members
    await _publication_began(w, gone)
    await _publication_began(w, kept)
    await _erase(w, gone)
    assert await _publication_state(w, gone) == {}
    assert set(await _publication_state(w, kept)) == set(_KEYS)


async def test_the_last_members_erasure_leaves_the_store_no_publication_state(
    world: sw.World,
) -> None:
    w = world
    for ns in w.members:
        await _publication_began(w, ns)
    for ns in w.members:
        await _erase(w, ns)
        assert await _publication_state(w, ns) == {}
    assert not stores.members_of(w.org, w.store)
    assert not set(await _state_of_store(w)) & set(_KEYS)
