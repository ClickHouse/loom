"""An unpin compares what the member reads from its own rows with what its member rows name.

The chunk ids are no part of it: a branch the upgrade backfill joined keeps ids of its own
seed while its member rows name the store's. Lines, kind and commit are: dropping own rows
that read otherwise than the member rows would change what the member reads.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.app.index.store_control.keeper import pin as store_pin
from server.code.domain.index import repos, stores
from server.code.store.index import content_store
from server.core.errors import ValidationError
from server.settings import settings
from tests.integration import _store_fleet_fakes as fleet_fakes
from tests.integration import _store_world as sw
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def world(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[sw.World]:
    async def eligible(_org: str, _ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_repos_json", "")
    monkeypatch.setattr(settings, "code_store_intent_grace_seconds", 0)
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    try:
        yield await sw.build(unique_org("store-seam"), 2)
    finally:
        sw.reset()
        repos.reset_for_tests()


async def test_an_unpin_compares_what_the_member_reads_not_its_chunk_ids(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A branch the upgrade backfill joined keeps ids of its own seed while its member
    rows name the store's: the same content at the same lines under other ids. It reads
    the same after the unpin, so the unpin goes through."""
    w = world
    member = w.members[0]
    before = await sw.reads(w, member, monkeypatch)
    await store_pin.pin(w.org, member, repo=w.repo)
    named = await sw.named_ids(w, member)
    await w.ch.execute(
        "INSERT INTO loom.code_chunks SELECT * REPLACE (generateUUIDv4() AS chunk_id, "
        "toUInt64(version) + 1 AS version) FROM loom.code_chunks FINAL "
        "WHERE org = {o:String} AND namespace = {n:String} AND tombstoned_at IS NULL",
        {"o": w.org, "n": member},
    )
    await w.ch.execute(
        "DELETE FROM loom.code_chunks WHERE org = {o:String} AND namespace = {n:String} "
        "AND chunk_id IN {ids:Array(UUID)}",
        {"o": w.org, "n": member, "ids": sorted(named)},
    )
    own = await sw.own_ids(w, member)
    assert own and own.isdisjoint(named)

    assert await store_pin.unpin(w.org, member, repo=w.repo) == "unpinned"
    assert await sw.own_ids(w, member) == set()
    assert await sw.reads(w, member, monkeypatch) == before


async def test_an_unpin_refuses_a_member_whose_own_rows_read_other_lines_than_it_names(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ids match and the lines do not (a commit shifted them in the member rows only):
    dropping the own rows would change what the member reads."""
    w = world
    member = w.members[0]
    await store_pin.pin(w.org, member, repo=w.repo)
    await w.ch.execute(
        "INSERT INTO loom.code_chunk_members SELECT * REPLACE (start_line + 1 AS start_line, "
        "toUInt64(version) + 1 AS version) FROM loom.code_chunk_members FINAL "
        "WHERE org = {o:String} AND namespace = {n:String} AND path = {p:String}",
        {"o": w.org, "n": member, "p": sw.SHARED_PATH},
    )
    assert await sw.own_ids(w, member) == await sw.named_ids(w, member)

    with pytest.raises(ValidationError) as refused:
        await store_pin.unpin(w.org, member, repo=w.repo)
    assert refused.value.to_detail()["code"] == "MEMBER_ROWS_STALE"
    assert stores.is_pinned(w.org, member) and await sw.own_ids(w, member)


async def test_an_unpin_refuses_a_member_whose_own_rows_hold_doc_lines_it_does_not_name(
    world: sw.World,
) -> None:
    """The member rows predate the doc lines (an empty list) while its own rows hold the
    parsed ones: the store would answer the empty list, so the own rows stay."""
    from server.code.app.index.ingest import ingest_file

    w = world
    member = w.members[0]
    path = "src/documented.py"
    body = b'def documented():\n    """Return the nugget."""\n    return 1\n'
    await ingest_file(
        w.repo,
        w.org,
        member,
        path=path,
        source=body,
        commit_sha=sw.COMMIT,
        embedding_model=w.embedder.model_name,
        embedder=w.embedder,
    )
    await store_pin.pin(w.org, member, repo=w.repo)
    assert await w.repo.own_rows_in_step(w.org, member)
    await w.ch.execute(
        "INSERT INTO loom.code_chunk_members SELECT * REPLACE ([] AS doc_lines, "
        "toUInt64(version) + 1 AS version) FROM loom.code_chunk_members FINAL "
        "WHERE org = {o:String} AND namespace = {n:String} AND path = {p:String}",
        {"o": w.org, "n": member, "p": path},
    )
    assert await sw.own_ids(w, member) == await sw.named_ids(w, member)

    with pytest.raises(ValidationError) as refused:
        await store_pin.unpin(w.org, member, repo=w.repo)
    assert refused.value.to_detail()["code"] == "MEMBER_ROWS_STALE"
    assert stores.is_pinned(w.org, member) and await sw.own_ids(w, member)
