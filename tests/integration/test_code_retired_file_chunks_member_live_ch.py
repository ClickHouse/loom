"""`has_retired_file_chunks` sees a retirement a store member made (real ClickHouse).

`code.branch.diff` is unstable while a writer has retired a file's chunks and not yet its
file row. A namespace with content of its own tombstones its chunk rows; a member of a
repository's store tombstones its member rows (the store's rows are immutable under their
id), so the question is asked of the rows the namespace's commit wrote.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.app.index import store_write
from server.code.app.index.ingest import ingest_file
from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.store.index import CodeRepo, content_store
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
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    try:
        yield await sw.build(unique_org("store-retired"), 2)
    finally:
        sw.reset()


async def _retire_chunks(w: sw.World, ns: str, path: str) -> None:
    """The chunk half of a deletion: every live chunk of `path` tombstoned for `ns`, the
    file row left live (a writer paused between the two)."""
    model = w.embedder.model_name
    chunks = await w.repo.live_chunks_for_path(w.org, ns, path, model, with_embedding=True)
    assert chunks, "the fixture indexed the file"
    await store_write.write_chunk_rows(
        w.repo,
        w.org,
        ns,
        path=path,
        model=model,
        tombstones=[CodeRepo.tombstone_of("code_chunks", r) for r in chunks],
    )


async def test_a_store_members_retired_chunks_are_seen_and_its_sibling_stays_settled(
    world: sw.World,
) -> None:
    w = world
    retired, sibling = w.members
    model = w.embedder.model_name
    path = sw.SHARED_PATH
    for ns in w.members:
        assert not await w.repo.has_retired_file_chunks(w.org, ns, (path,), model)
    await _retire_chunks(w, retired, path)
    assert await w.repo.has_retired_file_chunks(w.org, retired, (path,), model)
    assert not await w.repo.has_retired_file_chunks(w.org, sibling, (path,), model)


async def test_a_namespace_with_chunks_of_its_own_sees_its_retired_chunks(
    world: sw.World,
) -> None:
    """The same read on a namespace no store holds: the case the member's must match."""
    w = world
    own = f"code-{os.urandom(3).hex()}-own"
    model = w.embedder.model_name
    path, body = sw.own_file(own)
    await ingest_file(
        w.repo,
        w.org,
        own,
        path=path,
        source=body,
        commit_sha=sw.COMMIT,
        embedding_model=model,
        embedder=w.embedder,
    )
    assert not await w.repo.has_retired_file_chunks(w.org, own, (path,), model)
    await _retire_chunks(w, own, path)
    assert await w.repo.has_retired_file_chunks(w.org, own, (path,), model)
