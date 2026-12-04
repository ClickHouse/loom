"""What a pass of the source sync tells the worker supervisor about its sources' failures.

A source whose turn failed has its failure in its own sync state (`status`, `error`),
which its namespace's readers see; the pass notes no failure for it. The pass notes one
failure, naming how many, only when most of the sources it ran failed: an outage, or a
deployment with a single source. A leg every source relies on (the store) notes as
before."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import pytest

from server.knowledge.app import source_sync
from server.knowledge.domain.sources import KnowledgeSource
from server.workers import pass_context
from tests.unit.test_knowledge_source_sync import NS, ORG, _detail, _source, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_knowledge_source_sync_mirror import _mirrored


def _sources(world: _World, *names: str) -> None:
    world.sources = [_source(name) for name in names]


def _turns(monkeypatch: pytest.MonkeyPatch, failing: set[str], *, how: str = "status") -> None:
    """Each source's turn: those in `failing` end `credential_invalid` (`status`), or their
    state write raises (`raises`); the others end ok."""

    async def turn(src: KnowledgeSource, state: Any, run: Any) -> source_sync.TurnResult:
        out = source_sync.TurnResult()
        if src.name in failing and how == "status":
            out.fail("credential_invalid", "the stored credential no longer opens; rotate it")
        return out

    monkeypatch.setattr(source_sync, "_turn_of", lambda src: turn)
    if how != "raises":
        return
    write_state = source_sync._write_state

    async def state(src: KnowledgeSource, read: Any, turn: Any) -> None:
        if src.name in failing:
            raise ConnectionError("state store down")
        await write_state(src, read, turn)

    monkeypatch.setattr(source_sync, "_write_state", state)


async def _supervised() -> tuple[source_sync.PassResult, pass_context.PassContext]:
    """One pass under a pass context, as the supervisor binds it."""
    ctx = pass_context.begin(source_sync.WORKER)
    try:
        return await source_sync.run_sync(), ctx
    finally:
        pass_context.clear()


@pytest.mark.parametrize("how", ["status", "raises"])
def test_one_failing_source_of_three_notes_no_pass_failure(
    world: _World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    _sources(world, "a", "b", "c")
    _turns(monkeypatch, {"b"}, how=how)

    result, ctx = asyncio.run(_supervised())

    assert (ctx.count, ctx.failures) == (0, [])
    assert result.failed == 1 and len(result.errors) == 1
    assert result.errors[0].startswith(f"{ORG}/{NS}/b: ")
    if how == "status":
        # The failure is the source's own, in the sync state its readers see.
        assert _detail(world, "b")["status"] == "credential_invalid"
        assert _detail(world, "a")["status"] == "ok"


@pytest.mark.parametrize("how", ["status", "raises"])
def test_two_failing_sources_of_three_note_one_pass_failure(
    world: _World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    _sources(world, "a", "b", "c")
    _turns(monkeypatch, {"a", "c"}, how=how)

    result, ctx = asyncio.run(_supervised())

    assert ctx.count == 1
    assert ctx.failures == [(source_sync.WORKER, "SourcesFailed", "2 of 3 sources failed")]
    assert result.failed == 2 and len(result.errors) == 2


def test_the_only_source_failing_notes_one_pass_failure(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployment with one source still builds the worker's streak."""
    _sources(world, "a")
    _turns(monkeypatch, {"a"})

    _, ctx = asyncio.run(_supervised())

    assert ctx.failures == [(source_sync.WORKER, "SourcesFailed", "1 of 1 sources failed")]


def test_half_the_sources_failing_is_not_most_of_them(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sources(world, "a", "b")
    _turns(monkeypatch, {"a"})

    result, ctx = asyncio.run(_supervised())

    assert ctx.count == 0 and result.failed == 1


def test_a_source_another_copy_holds_is_not_counted(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the sources whose turn ran count: one another copy syncs is neither."""
    from server.core import leases

    _sources(world, "a", "b", "c")
    _turns(monkeypatch, {"a"})
    held = leases.cluster_lease

    @contextlib.asynccontextmanager
    async def busy(name: str, **kw: Any) -> Any:
        if not name.endswith("/a"):
            raise leases.LeaseBusy(name)
        async with held(name, **kw) as lease:
            yield lease

    monkeypatch.setattr(leases, "cluster_lease", busy)

    _, ctx = asyncio.run(_supervised())

    assert ctx.failures == [(source_sync.WORKER, "SourcesFailed", "1 of 1 sources failed")]


def test_mirrored_failures_count_toward_the_pass_with_their_one_code(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sources = [_mirrored(name="m1"), _mirrored(name="m2"), _source("plain")]
    _turns(monkeypatch, {"m1", "m2"})

    result, ctx = asyncio.run(_supervised())

    assert result.private_work and ctx.private_work
    assert result.errors == [f"{ORG}/{NS}/m1: SYNC_FAILED", f"{ORG}/{NS}/m2: SYNC_FAILED"]
    assert result.failed == 0  # a mirrored turn contributes its code, never a figure
    assert ctx.failures == [(source_sync.WORKER, "SourcesFailed", "2 of 3 sources failed")]


def test_one_mirrored_failure_of_three_notes_no_pass_failure(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sources = [_mirrored(name="m1"), _source("a"), _source("b")]
    _turns(monkeypatch, {"m1"})

    result, ctx = asyncio.run(_supervised())

    assert result.errors == [f"{ORG}/{NS}/m1: SYNC_FAILED"]
    assert ctx.count == 0


def test_a_failed_store_read_every_source_shares_still_notes(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extraction leg's read of each source's documents is the store's: every
    source's failed read is noted, as before, though every turn was ok."""
    _sources(world, "a", "b", "c")
    _turns(monkeypatch, set())

    async def down(*args: Any, **kw: Any) -> Any:
        raise ConnectionError("store down")

    monkeypatch.setattr(source_sync.store, "source_revisions", down)

    result, ctx = asyncio.run(_supervised())

    assert ctx.count == 3
    assert [what for what, _, _ in ctx.failures] == [f"{ORG}/{NS}/{n}" for n in "abc"]
    assert result.errors == [f"{ORG}/{NS}/{n}: extraction ConnectionError" for n in "abc"]
