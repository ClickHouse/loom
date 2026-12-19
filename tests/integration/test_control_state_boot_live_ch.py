"""The first boot under the Postgres authority copies the KeeperMap `loom.control_state` into
the Postgres table of the same name, and a branch built from its sibling before that boot keeps
the ids of its chunks after it. On the live ClickHouse and a Postgres database of the test's own
(`LOOM_PG_DSN`: skipped without one)."""

from __future__ import annotations

import contextlib
import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server import boot
from server.code.app.index import seed_state
from server.core import control_state_boot, mode_steps, pg
from server.core.control_state import KeeperControlState
from server.core.pg_control_state import PgControlState
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.integration.test_code_build_from_base import (
    _branch_and_base,
    _build_from_base,
    _commit,
    _ingest_at,
    _rows,
    env,  # noqa: F401 — the drill's fixture
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def ch(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The client of a deployment under the ClickHouse authority."""
    from server.core.ch import get_client

    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    await get_client().connect()
    return get_client()


@contextlib.asynccontextmanager
async def _moved(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """The deployment under the Postgres authority, on a database no step ran on."""
    await pg.close_pool()  # a run of the Postgres authority may hold one on its own database
    async with own_database() as dsn:
        with monkeypatch.context() as m:
            m.setattr(mode_steps, "_passed", set())
            m.setattr(settings, "pg_dsn", dsn)
            m.setattr(settings, "storage_authority", "postgres")
            try:
                yield
            finally:
                await pg.close_pool()


async def _step(ch: Any) -> int:
    return await mode_steps.run_once(
        control_state_boot.STEP, boot.MODE_STEPS[control_state_boot.STEP](ch, None)
    )


async def test_the_documents_are_copied_once_and_one_postgres_holds_is_kept(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("boot")
    keeper = KeeperControlState(ch)
    moved, held = (f"seed/{org}:{os.urandom(4).hex()}" for _ in range(2))
    for key in (moved, held):
        assert await keeper.create(key, {"phase": "copy"}) == 1
    first = await keeper.read(moved)
    assert first is not None and await keeper.cas(moved, 1, first.gen, {"phase": "done", "n": 1.5})
    try:
        async with _moved(monkeypatch):
            store = PgControlState()
            assert await store.create(held, {"phase": "written in Postgres"}) == 1
            assert await _step(ch) >= 2
            assert await store.read(moved) == await keeper.read(moved)
            kept = await store.read(held)
            assert kept is not None and kept.body == {"phase": "written in Postgres"}
            assert await _step(ch) == 0, "a later boot copies nothing"
        assert (await keeper.read(moved)).rev == 2, "the KeeperMap rows stay"
    finally:
        for key in (moved, held):
            doc = await keeper.read(key)
            assert doc is not None and await keeper.delete_if(key, doc.rev, doc.gen)


async def test_a_branch_built_before_the_move_keeps_its_chunk_ids_after_it(
    ch: Any,
    env: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import id_seed

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    feat_sha = await _branch_and_base(repo, entries, work)
    await _build_from_base(repo, seeded, base, feat_sha)
    cols, where = "scope, toString(chunk_id)", "AND path = 'src/lib.py'"
    before = set(await _rows(ch, "code_chunks", seeded, cols, where))
    assert before & set(await _rows(ch, "code_chunks", base, cols, where)), "the base's ids"

    async with _moved(monkeypatch):
        await _step(ch)
        id_seed.reset()  # the process that boots
        await id_seed.confirm(seeded.org, seeded.namespace)
        source = (work / "src/lib.py").read_bytes() + b"\n\ndef late():\n    return 5\n"
        sha = _commit(work, {"src/lib.py": source})
        await _ingest_at(repo, seeded, sha, "src/lib.py")
        after = set(await _rows(ch, "code_chunks", seeded, cols, where))
        assert before < after, "the unchanged chunks keep their ids beside the new one"
    await seed_state.forget(seeded.org, seeded.namespace)
