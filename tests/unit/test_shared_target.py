"""Shared target holders serialize all models and retain unresolved nested sends."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from server.core import lease_writes, leases
from server.memory.api.models_lifecycle import MemoryDemoteInput
from server.memory.app import promote
from server.memory.store import refusals, shared
from server.memory.store.shared_target import _name, shared_target


async def test_target_name_is_stable_hashed_and_unambiguous() -> None:
    digest = hashlib.sha256(b'["org","ns","key"]').hexdigest()
    assert _name("org", "ns", "key") == "memory_shared_target/" + digest
    assert _name("o/n", "s", "k") != _name("o", "n/s", "k")
    assert _name("o", "n", "s/k") != _name("o", "n/s", "k")
    assert _name("o", "n", "k") != _name("o", "n", "other")


async def test_same_task_reentry_takes_one_lease(memory_insert_keeper) -> None:
    keeper = memory_insert_keeper
    async with shared_target(keeper, "o", "n", "k") as outer:
        holder = keeper.holder(_name("o", "n", "k"))
        async with shared_target(keeper, "o", "n", "k") as inner:
            assert keeper.holder(_name("o", "n", "k")) == holder
            inner(True)
            inner(False)
        assert keeper.holder(_name("o", "n", "k")) == holder
        outer(False)
    assert keeper.keys == {}
    assert keeper.sql.count(leases.LOCK_INSERT) == 1


@pytest.mark.parametrize("failure", [None, TimeoutError, asyncio.CancelledError])
async def test_only_uncertain_sends_retain_the_holder(memory_insert_keeper, failure) -> None:
    keeper = memory_insert_keeper

    async def send() -> None:
        async with shared_target(keeper, "o", "n", "k") as mark:
            mark(True)
            if failure:
                raise failure("send outcome unknown")
            mark(False)

    if failure:
        with pytest.raises(failure):
            await send()
        assert keeper.holder(_name("o", "n", "k")) is not None
        with pytest.raises(lease_writes.FenceUnavailableError):
            async with shared_target(keeper, "o", "n", "k"):
                pytest.fail("an unresolved send must prevent a new writer")
        keeper.advance(lease_writes.lease_ttl_s(lease_writes.rmt_carry.send_bound_s()) + 1)
        async with shared_target(keeper, "o", "n", "k"):
            pass
    else:
        await send()
    assert keeper.keys == {}


async def test_read_failure_releases_the_holder(memory_insert_keeper) -> None:
    with pytest.raises(RuntimeError, match="read failed"):
        async with shared_target(memory_insert_keeper, "o", "n", "k"):
            raise RuntimeError("read failed before send")
    assert memory_insert_keeper.keys == {}


@pytest.mark.parametrize("nested_raises", [False, True])
async def test_outer_clear_cannot_clear_an_unresolved_nested_send(
    memory_insert_keeper, nested_raises
) -> None:
    keeper = memory_insert_keeper
    async with shared_target(keeper, "o", "n", "k") as outer:
        outer(True)
        try:
            async with shared_target(keeper, "o", "n", "k") as inner:
                inner(True)
                if nested_raises:
                    raise TimeoutError("nested send unresolved")
        except TimeoutError:
            pass
        outer(False)
    assert keeper.holder(_name("o", "n", "k")) is not None


async def test_nested_clear_cannot_clear_an_unresolved_outer_send(memory_insert_keeper) -> None:
    keeper = memory_insert_keeper
    async with shared_target(keeper, "o", "n", "k") as outer:
        outer(True)
        async with shared_target(keeper, "o", "n", "k") as inner:
            inner(True)
            inner(False)
    assert keeper.holder(_name("o", "n", "k")) is not None


async def test_resolved_nested_sends_release_the_holder(memory_insert_keeper) -> None:
    keeper = memory_insert_keeper
    async with shared_target(keeper, "o", "n", "k") as outer:
        outer(True)
        async with shared_target(keeper, "o", "n", "k") as inner:
            inner(True)
            inner(False)
        outer(False)
    assert keeper.keys == {}


async def test_child_inheriting_the_context_must_reacquire(
    memory_insert_keeper, monkeypatch
) -> None:
    keeper = memory_insert_keeper
    take = AsyncMock(wraps=leases.take)
    monkeypatch.setattr(leases, "take", take)

    async def child() -> None:
        with pytest.raises(lease_writes.FenceUnavailableError):
            async with shared_target(keeper, "o", "n", "k"):
                pytest.fail("a child cannot borrow its parent's target holder")

    async with shared_target(keeper, "o", "n", "k"):
        await asyncio.create_task(child())
    assert keeper.keys == {}
    assert take.await_count == 2


async def test_child_with_a_stale_inherited_context_acquires_a_new_holder(
    memory_insert_keeper,
) -> None:
    keeper = memory_insert_keeper
    start = asyncio.Event()
    holders = []

    async def child() -> None:
        await start.wait()
        async with shared_target(keeper, "o", "n", "k"):
            holders.append(keeper.holder(_name("o", "n", "k")))

    async with shared_target(keeper, "o", "n", "k"):
        holders.append(keeper.holder(_name("o", "n", "k")))
        task = asyncio.create_task(child())
    try:
        start.set()
        await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert holders[0] != holders[1]
    assert keeper.sql.count(leases.LOCK_INSERT) == 2
    assert keeper.keys == {}


async def test_different_targets_do_not_block_each_other(memory_insert_keeper) -> None:
    keeper = memory_insert_keeper

    async def other() -> None:
        async with shared_target(keeper, "o", "n", "other"):
            assert len(keeper.keys) == 2

    async with shared_target(keeper, "o", "n", "k"):
        await asyncio.create_task(other())
        async with shared_target(keeper, "o", "other-ns", "k"):
            async with shared_target(keeper, "o", "n", "k"):
                assert len(keeper.keys) == 2
    assert keeper.keys == {}


async def test_waiting_writer_enters_only_after_the_previous_holder_exits(
    memory_insert_keeper, monkeypatch
) -> None:
    keeper = memory_insert_keeper
    blocked, entered = asyncio.Event(), asyncio.Event()
    take = leases.take
    monkeypatch.setattr(refusals, "_admission_wait_s", lambda: 2.0)

    async def observe(name, **kwargs):
        result = await take(name, **kwargs)
        if result is None:
            blocked.set()
        return result

    monkeypatch.setattr(leases, "take", observe)

    async def writer() -> None:
        async with shared_target(keeper, "o", "n", "k"):
            entered.set()

    task = None
    try:
        async with shared_target(keeper, "o", "n", "k"):
            task = asyncio.create_task(writer())
            async with asyncio.timeout(3):
                await blocked.wait()
            assert not entered.is_set()
        async with asyncio.timeout(3):
            await task
        assert entered.is_set()
        assert keeper.keys == {}
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
def lifecycle(monkeypatch, memory_insert_keeper):
    keeper = memory_insert_keeper
    now = datetime(2026, 10, 1)
    row = {
        "org": "o",
        "namespace": "n",
        "memory_key": "k",
        "value": json.dumps({"keep": 1}),
        "memory_type": "semantic",
        "confidence": 1.0,
        "promoted_from": ["o/n/a/-/-/k"],
        "promotion_event": "e",
        "promoted_from_candidate_id": None,
        "promoted_by": "explicit",
        "rationale": "",
        "promoted_at": now,
        "reversible_until": None,
        "tombstoned_at": None,
        "version": promote.next_version() + 10**12,
    }
    state = {"row": row, "vector_version": row["version"] + 100, "steps": []}

    def held():
        assert keeper.holder(_name("o", "n", "k")) is not None

    async def head(org, namespace, key, *, strong=False):
        held()
        assert strong
        state["steps"].append("head")
        return state["row"]

    async def vector_version(org, namespace, key):
        held()
        state["steps"].append("vector-head")
        return state["vector_version"]

    async def insert(written):
        held()
        # The parent's shared_retirement nests the same target context.
        async with shared_target(keeper, "o", "n", "k") as mark:
            mark(True)
            state["row"] = written
            state["steps"].append("row")
            mark(False)

    async def retire(*args, version, strong):
        held()
        assert strong
        state["vector_version"] = version
        state["steps"].append("retire")

    monkeypatch.setattr(shared, "fetch_shared", head)
    monkeypatch.setattr(shared, "newest_shared_vector_version", vector_version)
    monkeypatch.setattr(shared, "insert_shared_row", insert)
    monkeypatch.setattr(shared, "tombstone_shared_embedding", retire)
    monkeypatch.setattr(promote, "get_client", lambda: keeper)
    monkeypatch.setattr(promote, "naive_utc_now", lambda: now)
    return state


async def test_ordinary_promotion_versions_above_every_shared_model(
    lifecycle, memory_insert_keeper, monkeypatch
) -> None:
    state, keeper = lifecycle, memory_insert_keeper
    previous = state["vector_version"]
    vector = AsyncMock()
    monkeypatch.setattr(shared, "insert_shared_embedding", vector)
    # The row and vector versions come from the same target-protected read.
    async with shared_target(keeper, "o", "n", "k") as mark:
        await promote._write_shared(state["row"], {"embedding_model": "new"}, mark)
    assert state["row"]["version"] == previous + 2
    assert vector.await_args.args[0]["version"] == previous + 2
    assert state["steps"] == ["head", "vector-head", "row"]
    assert keeper.keys == {}


async def test_demote_holds_target_from_read_through_canonical_retirement(
    lifecycle, memory_insert_keeper
) -> None:
    state = lifecycle
    previous = state["vector_version"]
    result = await promote.handle_memory_demote(
        MemoryDemoteInput(org="o", namespace="n", memory_key="k")
    )
    assert result.demoted
    assert state["row"]["version"] == state["vector_version"] == previous + 2
    assert state["row"]["tombstoned_at"] is not None
    assert state["steps"] == ["head", "vector-head", "retire", "row"]
    assert memory_insert_keeper.keys == {}


@pytest.mark.parametrize("send", ["vector", "row"])
@pytest.mark.parametrize("failure", [TimeoutError, asyncio.CancelledError])
async def test_demote_unknown_send_retains_target(
    lifecycle, memory_insert_keeper, monkeypatch, send, failure
) -> None:
    function = "tombstone_shared_embedding" if send == "vector" else "insert_shared_row"
    monkeypatch.setattr(shared, function, AsyncMock(side_effect=failure("unknown send")))
    with pytest.raises(failure):
        await promote.handle_memory_demote(
            MemoryDemoteInput(org="o", namespace="n", memory_key="k")
        )
    assert memory_insert_keeper.holder(_name("o", "n", "k")) is not None


@pytest.mark.parametrize("definition", [False, True])
async def test_target_admission_precedes_source_and_follows_definition_claim(
    memory_insert_keeper, monkeypatch, definition
) -> None:
    from types import SimpleNamespace

    keeper = memory_insert_keeper
    steps = []
    source_marks = []

    @asynccontextmanager
    async def claim(org, namespace):
        assert not keeper.keys
        steps.append("claim")
        yield
        assert not keeper.keys
        steps.append("claim-exit")

    @asynccontextmanager
    async def source_admission(ch, source, target_key):
        assert keeper.holder(_name("o", "n", "k")) is not None
        steps.append("source")
        async with shared_target(ch, source.org, source.namespace, target_key) as mark:

            def both(value):
                source_marks.append(value)
                mark(value)

            yield both
        assert keeper.holder(_name("o", "n", "k")) is not None
        steps.append("source-exit")

    monkeypatch.setattr(promote, "get_client", lambda: keeper)
    monkeypatch.setattr(promote, "_definition_claim", claim)
    monkeypatch.setattr(refusals, "source_publication", source_admission)
    async with promote._promotion_admission(
        SimpleNamespace(org="o", namespace="n"), "k", definition=definition
    ) as mark:
        mark(True)
        mark(False)
    assert steps == (
        ["claim", "source", "source-exit", "claim-exit"]
        if definition
        else ["source", "source-exit"]
    )
    assert source_marks == [True, False]
    assert keeper.keys == {}


@pytest.mark.parametrize("send", ["row", "vector"])
async def test_unknown_promotion_send_retains_outer_target(
    lifecycle, memory_insert_keeper, monkeypatch, send
) -> None:
    from types import SimpleNamespace

    keeper = memory_insert_keeper

    @asynccontextmanager
    async def source_admission(*args):
        yield lambda value: None

    monkeypatch.setattr(refusals, "source_publication", source_admission)
    function = "insert_shared_row" if send == "row" else "insert_shared_embedding"
    monkeypatch.setattr(shared, function, AsyncMock(side_effect=TimeoutError("unknown")))
    with pytest.raises(TimeoutError):
        async with promote._promotion_admission(
            SimpleNamespace(org="o", namespace="n"), "k", definition=False
        ) as mark:
            await promote._write_shared(lifecycle["row"], {"embedding_model": "new"}, mark)
    assert keeper.holder(_name("o", "n", "k")) is not None


@pytest.mark.parametrize("head", [None, {"tombstoned_at": datetime(2026, 10, 1)}])
async def test_idempotent_demote_releases_target_without_sending(
    memory_insert_keeper, monkeypatch, head
) -> None:
    keeper = memory_insert_keeper

    async def fetch(*args, strong):
        assert strong
        assert keeper.holder(_name("o", "n", "k")) is not None
        return head

    vector, row = AsyncMock(), AsyncMock()
    monkeypatch.setattr(shared, "fetch_shared", fetch)
    monkeypatch.setattr(shared, "tombstone_shared_embedding", vector)
    monkeypatch.setattr(shared, "insert_shared_row", row)
    monkeypatch.setattr(promote, "get_client", lambda: keeper)
    result = await promote.handle_memory_demote(
        MemoryDemoteInput(org="o", namespace="n", memory_key="k")
    )
    assert not result.demoted
    vector.assert_not_awaited()
    row.assert_not_awaited()
    assert keeper.keys == {}


async def test_demote_blocks_cross_model_publication_until_canonical_retirement(
    lifecycle, memory_insert_keeper, monkeypatch
) -> None:
    keeper = memory_insert_keeper
    retired, finish_retire, blocked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    published = []
    retire, take = shared.tombstone_shared_embedding, leases.take
    monkeypatch.setattr(refusals, "_admission_wait_s", lambda: 2.0)

    async def delayed_retire(*args, **kwargs):
        await retire(*args, **kwargs)
        retired.set()
        await finish_retire.wait()

    async def observe_take(name, **kwargs):
        result = await take(name, **kwargs)
        if result is None:
            blocked.set()
        return result

    async def other_model():
        async with shared_target(keeper, "o", "n", "k") as mark:
            # A repair's final shared read must observe the demote, even for a
            # model whose sorting key was absent from the retirement enumeration.
            head = await shared.fetch_shared("o", "n", "k", strong=True)
            if head["tombstoned_at"] is None:
                mark(True)
                published.append("other-model")
                mark(False)

    monkeypatch.setattr(shared, "tombstone_shared_embedding", delayed_retire)
    monkeypatch.setattr(leases, "take", observe_take)
    demotion = asyncio.create_task(
        promote.handle_memory_demote(MemoryDemoteInput(org="o", namespace="n", memory_key="k"))
    )
    writer = None
    try:
        async with asyncio.timeout(3):
            await retired.wait()
            writer = asyncio.create_task(other_model())
            await blocked.wait()
            assert published == []
            assert lifecycle["row"]["tombstoned_at"] is None
            finish_retire.set()
            assert (await demotion).demoted
            await writer
        assert published == []
        assert lifecycle["row"]["tombstoned_at"] is not None
        assert keeper.keys == {}
    finally:
        finish_retire.set()
        tasks = [demotion] if writer is None else [demotion, writer]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.copy_head_check
async def test_worker_final_strong_read_holds_demote_until_cross_model_publish(
    memory_insert_keeper, monkeypatch
) -> None:
    from tests.unit.test_shared_embedding_repair import World, run_world_worker

    keeper = memory_insert_keeper
    world = World(monkeypatch, {"keep": 1, "empty": {}}, {"keep": 1})
    world.canonical.update(
        memory_type="semantic",
        confidence=1.0,
        promoted_from_candidate_id=None,
        promoted_by="explicit",
        rationale="",
        promoted_at=world.stub["created_at"].replace(tzinfo=None),
        reversible_until=None,
    )
    heads = world.track_embedding_heads(monkeypatch)
    final_read, resume, blocked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls, enumerated = [], []
    fetch, take = shared.fetch_shared, leases.take
    live_rows = shared.tombstone_shared_embedding
    target = _name("o", "n", "target/key")

    async def pause_final_read(*args, **kwargs):
        head = await fetch(*args, **kwargs)
        if calls and not final_read.is_set():
            assert kwargs["strong"]
            assert keeper.holder(target) is not None
            assert head["tombstoned_at"] is None
            final_read.set()
            await resume.wait()
        return head

    async def observe_take(name, **kwargs):
        result = await take(name, **kwargs)
        if name == target and result is None:
            blocked.set()
        return result

    async def observe_retirement(*args, **kwargs):
        assert keeper.holder(target) is not None
        assert kwargs["strong"]
        enumerated.extend(heads)
        await live_rows(*args, **kwargs)

    async def stubs(**_kwargs):
        return [
            dict(row)
            for row in heads.values()
            if row["embedding_dim"] == 0 and row["tombstoned_at"] is None
        ]

    class Provider:
        model_name, dim = "new-model", 3

        async def embed_many(self, texts):
            calls.extend(texts)
            assert "new-model" not in heads
            return [[1.0, 2.0, 3.0] for _ in texts]

    monkeypatch.setattr(shared, "fetch_shared", pause_final_read)
    monkeypatch.setattr(shared, "tombstone_shared_embedding", observe_retirement)
    monkeypatch.setattr(promote, "get_client", lambda: world.ch)
    monkeypatch.setattr(leases, "take", observe_take)
    monkeypatch.setattr(refusals, "_admission_wait_s", lambda: 2.0)
    worker = asyncio.create_task(run_world_worker(monkeypatch, world, Provider(), find_stubs=stubs))
    demotion = None
    try:
        async with asyncio.timeout(3):
            await final_read.wait()
            demotion = asyncio.create_task(
                promote.handle_memory_demote(
                    MemoryDemoteInput(org="o", namespace="n", memory_key="target/key")
                )
            )
            await blocked.wait()
            assert not demotion.done()
            assert world.ch.inserted("memory_embeddings") == []
            assert enumerated == []
            assert world.canonical["tombstoned_at"] is None
            resume.set()
            result = await worker
            assert result.embedded_count == 1
            assert result.failed_count == result.poisoned_count == 0
            assert (await demotion).demoted
        assert calls == [world.stub["content_excerpt"]]
        assert "new-model" in enumerated
        published = world.ch.inserted("memory_embeddings")
        assert len(published) == 1
        assert published[0]["embedding_model"] == "new-model"
        assert published[0]["embedding_dim"] == 3 and published[0]["version"] == 101
        assert world.canonical["tombstoned_at"] is not None
        assert world.canonical["version"] > published[0]["version"]
        assert heads == {}
        assert keeper.keys == {}
        idle = await run_world_worker(monkeypatch, world, Provider(), find_stubs=stubs)
        assert idle.embedded_count == 0
        assert calls == [world.stub["content_excerpt"]]
        assert len(world.ch.inserted("memory_embeddings")) == 1
    finally:
        resume.set()
        tasks = [worker] if demotion is None else [worker, demotion]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_cancelled_child_admission_does_not_retain_parent_holder(
    memory_insert_keeper, monkeypatch
) -> None:
    keeper = memory_insert_keeper
    blocked = asyncio.Event()
    take = leases.take
    monkeypatch.setattr(refusals, "_admission_wait_s", lambda: 2.0)

    async def observe(name, **kwargs):
        result = await take(name, **kwargs)
        if result is None:
            blocked.set()
        return result

    monkeypatch.setattr(leases, "take", observe)

    async def child():
        async with shared_target(keeper, "o", "n", "k"):
            pytest.fail("cancelled admission cannot write")

    task = None
    try:
        async with shared_target(keeper, "o", "n", "k"):
            task = asyncio.create_task(child())
            async with asyncio.timeout(3):
                await blocked.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert keeper.holder(_name("o", "n", "k")) is not None
        assert keeper.keys == {}
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
