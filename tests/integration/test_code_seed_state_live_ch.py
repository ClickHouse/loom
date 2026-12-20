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
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.app.index import seed_state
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
    from server.code.app.index import entry_lock, seed

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    feat_sha = await _branch_and_base(repo, entries, work)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    real_batch = seed._heal_batch
    at_loss: list[Any] = []

    async def written() -> Any:
        return (
            await repo.seed_write_mark(seeded.org, seeded.namespace),
            await repo.all_state(seeded.org, seeded.namespace),
            await seed_state.read(seeded.org, seeded.namespace),
        )

    async def lose_then_heal(*args: Any) -> Any:
        (lease,) = entry_lock._held()
        assert lease.name.startswith("code_seed:")
        lease.lost = True
        at_loss.append(await written())
        return await real_batch(*args)

    monkeypatch.setattr(seed, "_heal_batch", lose_then_heal)
    with pytest.raises(entry_lock.EntryLockLost):
        await _step(repo, seeded, feat_sha)
    assert await written() == at_loss[0]

    monkeypatch.setattr(seed, "_heal_batch", real_batch)
    assert (await _resume(repo, seeded, feat_sha))[-1]["stage"] in ("ready", "embedding")
    await _assert_parity(repo, seeded, full)


async def test_a_give_up_that_died_is_ended_by_the_next_pass_and_the_full_build_holds_no_copy(
    env,  # noqa: F811
    world,
    monkeypatch,
) -> None:
    """The base stops qualifying after the copy and one heal batch, and the call dies with
    the discard part-way. The next call ends the give-up, and the full build after it holds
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
    real_heal, batches = seed._heal_batch, 0

    async def one_batch(*args: Any) -> Any:
        nonlocal batches
        if batches:
            raise _Killed
        batches += 1
        return await real_heal(*args)

    monkeypatch.setattr(seed, "_heal_batch", one_batch)
    await _step(repo, seeded, feat_sha)  # one file's batch spends the call's files
    with pytest.raises(_Killed):
        await _step(repo, seeded, feat_sha)

    async def barred(cfg: Any, base_ns: str) -> str:
        return "the base has fewer readers"

    real_tables, whole = seed_copy.seed_tables, {"dies": True}

    def tables() -> Any:
        for i, t in enumerate(real_tables()):
            if whole["dies"] and i == 2:
                raise _Killed
            yield t

    monkeypatch.setattr(seed, "_access_refusal", barred)
    monkeypatch.setattr(seed_copy, "seed_tables", tables)
    with pytest.raises(_Killed):
        await _step(repo, seeded, feat_sha)
    assert (await seed_state.body(org, ns))["phase"] == seed_state.GIVING_UP
    assert await _rows(get_client(), "code_symbols", seeded, "path") != [], "died part-way"

    whole["dies"] = False
    assert await _step(repo, seeded, feat_sha) is None
    doc = await seed_state.body(org, ns)
    assert (doc["phase"], doc["full"]) == ("done", "the base has fewer readers")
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


async def test_a_build_that_died_after_its_head_is_completed_by_the_next_read_of_the_branch(
    env,  # noqa: F811
    world,
    monkeypatch,
) -> None:
    """The branch is published and its document still says `finish`. The next pass reads the
    branch's seed, which completes the document: no row of the branch is written again."""
    from server.code.app.index import id_seed, ingest_pass
    from server.code.app.index import seed as seed_build
    from server.code.app.index.pass_budget import CodeIngestResult

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    org, ns = seeded.org, seeded.namespace
    feat_sha = await _branch_and_base(repo, entries, work)
    await seed_build.offer(org, ns, [base.namespace])

    async def killed(*_a: Any, **_k: Any) -> None:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(seed_state, "complete", killed)
        with pytest.raises(_Killed):
            await _step(repo, seeded, feat_sha)
    assert await repo.get_state(org, ns, "git_head") == feat_sha
    assert (await seed_state.body(org, ns))["phase"] == seed_state.FINISH
    mark = await repo.seed_write_mark(org, ns)

    id_seed.reset()  # another process takes the branch up
    assert await ingest_pass._seed_confirmed(seeded, CodeIngestResult())
    doc = await seed_state.body(org, ns)
    assert (doc["phase"], doc["built_from"]) == ("done", base.namespace)
    assert id_seed.seed_for(org, ns) == base.namespace
    assert await ingest_pass._seeding_head(org, ns) is False, "the next commits are walked"
    assert await repo.seed_write_mark(org, ns) == mark
    await _assert_parity(repo, seeded, full)


@pytest.mark.parametrize("extra", ["", "Cyd@example.com"], ids=["same-readers", "one-more"])
async def test_a_branch_with_a_reader_its_sibling_lacks_is_built_in_full(
    env,  # noqa: F811
    world,
    extra,
) -> None:
    """The grants are read where the authority keeps them, in any spelling of a subject."""
    from server.code.app.index import seed
    from server.core.datetimes import naive_utc_now_seconds
    from server.identity.store import grants

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    org, ns = seeded.org, seeded.namespace
    feat_sha = await _branch_and_base(repo, entries, work)

    async def grant(namespace: str, subject: str) -> None:
        await grants.insert_row(
            {
                "org": org,
                "namespace": namespace,
                "subject": subject,
                "role": "viewer",
                "status": "active",
                "granted_by": "ann@example.com",
                "granted_at": naive_utc_now_seconds(),
                "version": time.time_ns(),
            }
        )

    await grant(base.namespace, "ann@example.com")
    await grant(ns, "Ann@example.com")
    if extra:
        await grant(ns, extra)
    await seed.offer(org, ns, [base.namespace])
    progress = await _step(repo, seeded, feat_sha)
    doc = await seed_state.body(org, ns)
    if extra:
        assert progress is None, "the branch takes the full build"
        assert doc["full"].endswith("the branch has readers it has not")
        assert await _rows(_client(), "code_files", seeded, "path") == []
    else:
        assert progress is not None and progress["stage"] in ("ready", "embedding")
        assert doc["built_from"] == base.namespace


def _client() -> Any:
    from server.core.ch import get_client

    return get_client()
