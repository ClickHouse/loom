"""The seed document (`server/code/app/index/seed_state.py`) under races, on both backends of
the control-state contract: Keeper on the ClickHouse the run points at, Postgres on a database
of its own (`LOOM_PG_DSN`: skipped without one). The document is changed through the code's own
calls, which choose the backend by the storage authority, so the same steps run on each. The
build's `code_seed` lease is held to its promises on both: one pass builds, a pass that lost it
writes nothing more, and what a stopped call left is ended by the next.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.app.index import seed_state
from server.core import control_state as cs
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.integration.test_code_build_from_base import (
    _assert_parity,
    _branch_and_base,
    _Killed,
    _resume,
    _rows,
    env,  # noqa: F401 — the drill's fixture
)

pytestmark = pytest.mark.asyncio


@contextlib.asynccontextmanager
async def _keeper() -> AsyncIterator[None]:
    from server.core.ch import get_client

    await get_client().connect()
    yield


@contextlib.asynccontextmanager
async def _postgres(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    from server.core import pg
    from server.core.ch import get_client

    # the content, and the KeeperMap the erasure reads, stay in ClickHouse
    await get_client().connect()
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

    async def write(i: int) -> None:
        async def decide(cur: cs.Versioned | None) -> cs.Change[None]:
            return cs.write({**(cur.body if cur else {}), f"k{i}": i}, None)

        await cs.mutate(cs.control_state(), seed_state.key_for(org, ns), decide)

    await asyncio.gather(*(write(i) for i in range(8)))
    doc = await seed_state.read(org, ns)
    assert doc is not None and doc.rev == 9
    assert {f"k{i}": i for i in range(8)}.items() <= doc.body.items()
    await seed_state.forget(org, ns)
    assert await seed_state.read(org, ns) is None


async def test_a_step_racing_a_clear_never_moves_the_document_past_it(world: str) -> None:
    """A seeder in `copy` and a clear (the build was given up) write at once. Whichever lands first, the document ends `done`: a step after the
    clear finds the phase gone and writes nothing, and a step before it is ended by it."""
    stepped = refused = 0
    for _ in range(12):
        org, ns = _ns()
        await seed_state.offer(org, ns, ["code-main"])
        await seed_state.advance(org, ns, seed_state.COPY, expect=(seed_state.CHOOSE,), base="b")

        async def step(org: str, ns: str) -> bool:
            try:
                await seed_state.advance(org, ns, seed_state.REPAIR, expect=seed_state.RUNNING)
            except seed_state.SeedMoved:
                return False
            return True

        landed, _ = await asyncio.gather(step(org, ns), seed_state.settle(org, ns, full="given up"))
        stepped += landed
        refused += not landed
        doc = await seed_state.body(org, ns)
        assert doc["phase"] == "done" and "chunk_id_seed" not in doc, doc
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


async def _step(repo: Any, cfg: Any, head: str) -> dict[str, Any] | None:
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source

    with git_text_source(cfg.git_dir, head):
        return await seed.build_step(cfg, repo, head, result=CodeIngestResult())


async def test_of_two_passes_on_one_branch_one_builds_it_and_the_other_leaves_it(
    env,  # noqa: F811
    world,
    monkeypatch,
) -> None:
    from server.code.app.index import seed

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    feat_sha = await _branch_and_base(repo, entries, work)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    copying, second_left = asyncio.Event(), asyncio.Event()
    real_copy = seed.copy

    async def copy(*args: Any) -> str:
        copying.set()
        await second_left.wait()
        return await real_copy(*args)

    monkeypatch.setattr(seed, "copy", copy)
    builder = asyncio.create_task(_step(repo, seeded, feat_sha))
    await asyncio.wait_for(copying.wait(), 60)
    before = await repo.all_state(seeded.org, seeded.namespace)
    assert await _step(repo, seeded, feat_sha) == {"done": 0, "total": 0, "stage": "indexing"}
    assert await repo.all_state(seeded.org, seeded.namespace) == before
    second_left.set()
    built = await builder
    assert built is not None and built["stage"] in ("ready", "embedding")
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == feat_sha
    await _assert_parity(repo, seeded, full)
    assert await _step(repo, seeded, feat_sha) is None, "the build ended"


async def test_a_pass_that_loses_its_lease_writes_nothing_more_and_the_next_one_finishes(
    env,  # noqa: F811
    world,
    monkeypatch,
) -> None:
    from server.code.app.index import entry_lock, ingest_pass, seed

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    feat_sha = await _branch_and_base(repo, entries, work)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    real_pass = ingest_pass._maybe_reconcile
    at_loss: list[Any] = []

    async def written() -> Any:
        return (
            await repo.seed_write_mark(seeded.org, seeded.namespace),
            await repo.all_state(seeded.org, seeded.namespace),
            await seed_state.read(seeded.org, seeded.namespace),
        )

    async def lose_then_repair(*args: Any, **kwargs: Any) -> Any:
        (lease,) = entry_lock._held()
        assert lease.name.startswith("code_seed:")
        lease.lost = True
        at_loss.append(await written())
        return await real_pass(*args, **kwargs)

    monkeypatch.setattr(ingest_pass, "_maybe_reconcile", lose_then_repair)
    with pytest.raises(entry_lock.EntryLockLost):
        await _step(repo, seeded, feat_sha)
    assert await written() == at_loss[0]

    monkeypatch.setattr(ingest_pass, "_maybe_reconcile", real_pass)
    assert (await _resume(repo, seeded, feat_sha))[-1]["stage"] in ("ready", "embedding")
    await _assert_parity(repo, seeded, full)


async def test_a_give_up_that_died_is_ended_by_the_next_pass_and_the_full_build_holds_no_copy(
    env,  # noqa: F811
    world,
    monkeypatch,
) -> None:
    """The clone loses the head after the copy and one pass of the repair, and the call dies
    with the discard part-way. The next call ends the give-up, and the full build after it holds
    neither the base's file the head lacks nor a chunk under the base's ids."""
    from server.code.app.index import seed
    from server.code.app.index.bootstrap import index_slice
    from server.code.app.index.pass_budget import git_text_source
    from server.code.store.index import seed_copy
    from server.core.ch import get_client
    from server.settings import settings

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    org, ns = seeded.org, seeded.namespace
    feat_sha = await _branch_and_base(repo, entries, work)
    await seed.offer(org, ns, [base.namespace])
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 1)
    step = await _step(repo, seeded, feat_sha)  # one file spends the call's files
    assert step is not None and step["stage"] == "indexing"

    async def lost(git_dir: str, sha: str) -> bool:
        return False

    real_tables, whole = seed_copy.seed_tables, {"dies": True}

    def tables() -> Any:
        for i, t in enumerate(real_tables()):
            if whole["dies"] and i == 2:
                raise _Killed
            yield t

    monkeypatch.setattr("server.code.app.index.gitrepo.has_commit", lost)
    monkeypatch.setattr(seed_copy, "seed_tables", tables)
    with pytest.raises(_Killed):
        await _step(repo, seeded, feat_sha)
    assert (await seed_state.body(org, ns))["phase"] == seed_state.GIVING_UP
    assert await _rows(get_client(), "code_symbols", seeded, "path") != [], "died part-way"

    whole["dies"] = False
    assert await _step(repo, seeded, feat_sha) is None
    doc = await seed_state.body(org, ns)
    assert doc["phase"] == "done" and "no longer in the clone" in doc["full"]
    for t in real_tables():
        table = t.table.removeprefix("loom.")
        assert await _rows(get_client(), table, seeded, "namespace") == [], table

    with git_text_source(seeded.git_dir, feat_sha):
        done = await index_slice(seeded, repo, feat_sha, max_files=1000)
    assert done["stage"] in ("ready", "embedding")
    ch = get_client()
    held = {p for (p,) in await _rows(ch, "code_files", seeded, "path")}
    assert held == {p for (p,) in await _rows(ch, "code_files", entries["full"], "path")}
    ids = {i for (i,) in await _rows(ch, "code_chunks", seeded, "toString(chunk_id)")}
    assert ids.isdisjoint(i for (i,) in await _rows(ch, "code_chunks", base, "toString(chunk_id)"))


def _client() -> Any:
    from server.core.ch import get_client

    return get_client()
