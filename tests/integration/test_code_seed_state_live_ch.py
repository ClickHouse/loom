"""The seed document (`server/code/app/index/seed_state.py`) under races, on both backends of
the control-state contract: Keeper on the ClickHouse the run points at, Postgres on a database
of its own (`LOOM_PG_DSN`: skipped without one). The document is changed through the code's own
calls, which choose the backend by the storage authority, so the same steps run on each.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.app.index import seed_state
from server.core import election_fence
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@contextlib.asynccontextmanager
async def _keeper() -> AsyncIterator[None]:
    from server.core.ch import get_client

    await get_client().connect()
    yield


@contextlib.asynccontextmanager
async def _postgres(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    from server.core import pg

    async with own_database() as dsn:
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield
        finally:
            await pg.close_pool()


@pytest.fixture(params=["keeper", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    request.getfixturevalue("ch_client")  # the content stays in ClickHouse on either authority
    backend = _keeper() if request.param == "keeper" else _postgres(monkeypatch)
    async with backend:
        yield request.param


def _ns() -> tuple[str, str]:
    return unique_org("seed-doc"), f"code-{os.urandom(4).hex()}"


async def test_eight_writers_of_one_document_lose_no_update(world: str) -> None:
    org, ns = _ns()
    await seed_state.offer(org, ns, ["code-main"])
    await asyncio.gather(*(seed_state.note(org, ns, **{f"k{i}": i}) for i in range(8)))
    doc = await seed_state.read(org, ns)
    assert doc is not None and doc.rev == 9
    assert {f"k{i}": i for i in range(8)}.items() <= doc.body.items()
    await seed_state.forget(org, ns)
    assert await seed_state.read(org, ns) is None


async def test_a_step_racing_a_clear_never_moves_the_document_past_it(world: str) -> None:
    """A seeder in `heal` and a clear (the build was given up, or another build finished the
    namespace) write at once. Whichever lands first, the document ends `done`: a step after the
    clear finds the phase gone and writes nothing, and a step before it is ended by it."""
    stepped = refused = 0
    for _ in range(12):
        org, ns = _ns()
        await seed_state.offer(org, ns, ["code-main"])
        await seed_state.advance(org, ns, seed_state.COPY, expect=(seed_state.CHOOSE,), base="b")
        await seed_state.advance(org, ns, seed_state.HEAL, expect=seed_state.RUNNING)

        async def step(org: str, ns: str) -> bool:
            try:
                await seed_state.advance(
                    org, ns, seed_state.EDGES, expect=seed_state.RUNNING, through="a"
                )
            except seed_state.SeedMoved:
                return False
            return True

        landed, _ = await asyncio.gather(step(org, ns), seed_state.settle(org, ns, full="given up"))
        stepped += landed
        refused += not landed
        doc = await seed_state.body(org, ns)
        assert doc["phase"] == "done" and "through" not in doc, doc
        await seed_state.forget(org, ns)
    assert stepped + refused == 12


async def test_two_offers_of_one_name_leave_one_whole_document(world: str) -> None:
    org, ns = _ns()
    await asyncio.gather(
        seed_state.offer(org, ns, ["code-a"]), seed_state.offer(org, ns, ["code-b"])
    )
    doc = await seed_state.body(org, ns)
    assert doc["phase"] == "choose" and doc["candidates"] in (["code-a"], ["code-b"])
    await seed_state.forget(org, ns)


async def test_the_sweep_takes_only_the_documents_of_namespaces_with_no_head(world: str) -> None:
    from server.code.store.index import CodeRepo
    from server.core.control_state import sweep_dead

    org, built = _ns()
    _, gone = _ns()
    repo = CodeRepo()
    await repo.set_state(org, built, "git_head", "a" * 40)
    old = 0  # written long ago
    for ns in (built, gone):
        await seed_state.note(org, ns, phase="done", chunk_id_seed="code-main", at=old)

    async def _stale(ns: str) -> None:
        doc = await seed_state.read(org, ns)
        assert doc is not None  # `note` stamps `at`: write the old time back for the test
        from server.core.control_state import control_state

        await control_state().cas(doc.key, doc.rev, doc.gen, {**doc.body, "at": old})

    for ns in (built, gone):
        await _stale(ns)
    await sweep_dead(term=election_fence.UNFENCED)
    assert await seed_state.read(org, gone) is None
    assert await seed_state.read(org, built) is not None
    await seed_state.forget(org, built)


async def test_the_conditional_watermark_writes_land_and_refuse_on_clickhouse(
    world: str,
) -> None:
    """A1/A3 on the real store: the watermark CAS lands over a MISSING row (the subquery
    reads NULL, the ifNull wrap reads it as the empty value the finish expects), refuses
    an older unmerged value it never read (a newer head stands, the clear finds no
    match), and the clear lands as the empty value over the head it read. The unit fake
    models one row; the merge tree behind FINAL is what this drives."""
    from server.code.store.index import CodeRepo

    org, ns = _ns()
    repo = CodeRepo()
    h1, h2 = "c" * 40, "d" * 40
    # a missing row reads as the empty value: the finish publishes over a cleared watermark
    assert await repo.set_state_if(org, ns, "git_head", "", h1, detail="seeded")
    assert await repo.get_state(org, ns, "git_head") == h1
    # a newer head the CAS never read stands: an older unmerged value refuses the write
    assert not await repo.set_state_if(org, ns, "git_head", h1 + "x", h2, detail="bootstrap")
    assert await repo.get_state(org, ns, "git_head") == h1, "the refused write lands nothing"
    # a clear of a value the row no longer reads finds no match
    await repo.clear_state_if(org, ns, "git_head", h1 + "x")
    assert await repo.get_state(org, ns, "git_head") == h1, "the stale clear is refused"
    # the clear the finish read lands: the empty value replaces the head it read
    await repo.clear_state_if(org, ns, "git_head", h1)
    assert await repo.get_state(org, ns, "git_head") == "", "the tombstone is the newest row"
    # QA D6 on the real store: a same-value row rewritten since the read is a NEWER
    # version — a version-pinned write refuses it where the value match alone would pass
    assert await repo.set_state_if(org, ns, "git_head", "", h1, detail="seeded")
    value, version = await repo.get_state_row(org, ns, "git_head")
    assert value == h1 and version > 0
    await repo.clear_state_if(org, ns, "git_head", h1)  # same value lands again
    _, newer = await repo.get_state_row(org, ns, "git_head")
    assert newer > version, "the rewrite moved the version"
    assert not await repo.set_state_if(
        org, ns, "git_head", "", h2, detail="stale", expect_version=version
    ), "the stale pass's same-value write is refused by the version pin"
