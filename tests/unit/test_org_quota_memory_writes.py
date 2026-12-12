"""memory.set against an org's memories limit: a new live head past it is refused before
anything is embedded or written, a revision or a delete is not, and a delete makes room.
A move without a redirect retires as many live heads as it adds, and a merge at least as
many, so an org over its limit may still make them (the merges are tested in
test_memory_consolidate_handler.py and test_consolidate_apply_handler.py). Under the
Postgres authority the commit checks (test_org_usage_counts.py); memory.set refuses early
only an org this process saw at its limit."""

from __future__ import annotations

import pytest

from server.core import org_quota, pg
from server.core.errors import QuotaExceededError
from server.memory.api.models_crud import MemoryDeleteInput, MemorySetInput
from server.memory.api.models_move import MemoryMoveInput
from server.memory.app import handlers as mem
from server.memory.app import set_commit
from server.memory.app import write as write_mod
from server.memory.app.move import handle_memory_move
from server.memory.store.write_fence import live_heads_added
from server.settings import settings
from tests.unit.memory_store import FixedEmbedder, MemoryStore, wire_memory_store

IDENTITY = {"org": "o", "namespace": "n", "agent": "a"}


class _CountingEmbedder(FixedEmbedder):
    calls = 0

    async def embed(self, text: str) -> list[float]:
        type(self).calls += 1
        return await super().embed(text)

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        type(self).calls += 1
        return await super().embed_many(texts)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    org_quota.reset()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "org_default_max_memories", 2)
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)
    _CountingEmbedder.calls = 0
    for mod in (write_mod, set_commit):
        monkeypatch.setattr(mod, "get_embedder", lambda: _CountingEmbedder())
    yield store
    org_quota.reset()


async def _set(key: str, value: str) -> None:
    await write_mod.handle_memory_set(
        MemorySetInput(**IDENTITY, memory_key=key, value=value, classify=False)
    )


@pytest.mark.asyncio
async def test_a_new_key_past_the_limit_is_refused_before_it_is_embedded(
    store: MemoryStore,
) -> None:
    await _set("q/fact/a", "one")
    await _set("q/fact/b", "two")
    rows, embeds = len(store.versions), _CountingEmbedder.calls
    assert embeds > 0
    with pytest.raises(QuotaExceededError) as e:
        await _set("q/fact/c", "three")
    assert e.value.status_code == 409 and e.value.extra["usage"] == 2
    assert (len(store.versions), _CountingEmbedder.calls) == (rows, embeds)
    # A revision of a live head adds none.
    await _set("q/fact/a", "one, revised")
    head = store.head(memory_key="q/fact/a", agent="a")
    assert head is not None and "revised" in head["value"]


@pytest.mark.asyncio
async def test_under_postgres_a_hinted_org_is_refused_before_it_is_embedded(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []

    async def _read(org: str, unit: str) -> int | None:
        reads.append(org)
        return 2

    monkeypatch.setattr(org_quota, "measure_mode", lambda: False)  # the Postgres checks
    monkeypatch.setattr(org_quota, "counted_usage", _read)
    await _set("q/fact/a", "one")  # no hint: nothing read, the commit checks
    assert reads == [] and _CountingEmbedder.calls > 0
    org_quota.hold("o", org_quota.MEMORIES)  # a commit of this process was refused
    rows, embeds = len(store.versions), _CountingEmbedder.calls
    with pytest.raises(QuotaExceededError) as e:
        await _set("q/fact/c", "three")
    assert e.value.extra["usage"] == 2 and reads == ["o"]
    assert (len(store.versions), _CountingEmbedder.calls) == (rows, embeds)
    await _set("q/fact/a", "one, revised")  # a revision reads nothing
    assert reads == ["o"]


@pytest.mark.asyncio
async def test_a_delete_makes_room(store: MemoryStore) -> None:
    await _set("q/fact/a", "one")
    await _set("q/fact/b", "two")
    out = await mem.handle_memory_delete(MemoryDeleteInput(**IDENTITY, memory_key="q/fact/a"))
    assert out.tombstoned is True
    await _set("q/fact/c", "three")
    assert org_quota.usage("o", org_quota.MEMORIES) == 2


@pytest.mark.asyncio
async def test_an_org_over_its_limit_may_move_a_key_only_without_a_redirect(
    store: MemoryStore,
) -> None:
    # Fails when the move's write is not marked as retiring its source.
    org_quota.set_limit("o", org_quota.MEMORIES, 3)
    for key in ("q/fact/a", "q/fact/b", "q/fact/c"):
        await _set(key, key)
    org_quota.set_limit("o", org_quota.MEMORIES, 2)  # lowered below what the org holds

    def move(keep_redirect: bool) -> MemoryMoveInput:
        return MemoryMoveInput(
            **IDENTITY, from_key="q/fact/a", to_key="q/fact/d", keep_redirect=keep_redirect
        )

    # A redirect keeps the source live: one more head.
    with pytest.raises(QuotaExceededError):
        await handle_memory_move(move(True))
    assert store.head(memory_key="q/fact/d", agent="a") is None
    out = await handle_memory_move(move(False))
    assert out.redirected is False
    source = store.head(memory_key="q/fact/a", agent="a")
    assert source is not None and source["tombstoned_at"] is not None
    assert org_quota.usage("o", org_quota.MEMORIES) == 3


def _row(key: str, version: int, *, tombstoned: bool = False) -> dict:
    return {
        **IDENTITY,
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "version": version,
        "tombstoned_at": "2026-01-01" if tombstoned else None,
    }


class _Head:
    def __init__(self, version: int, tombstoned: bool = False) -> None:
        self.version = version
        self.tombstoned_at = "x" if tombstoned else None


def test_live_heads_added_counts_each_key_once_by_its_newest_row() -> None:
    key = ("o", "n", "a", "-", "-", "k")
    rows = [_row("k", 1), _row("k", 2), _row("new", 1), _row("gone", 3, tombstoned=True)]
    current = {
        key: _Head(1),
        ("o", "n", "a", "-", "-", "gone"): _Head(2),
        ("o", "n", "a", "-", "-", "old"): _Head(9),
    }
    # "k" stays live, "new" adds one, "gone" retires one.
    assert live_heads_added(rows, current) == {"o": 0}
    assert live_heads_added([_row("new", 1)], {}) == {"o": 1}
    assert live_heads_added([_row("k", 1)], {key: _Head(1, tombstoned=True)}) == {"o": 1}
    # A row below its key's head is overtaken: nothing.
    assert live_heads_added([_row("k", 1)], {key: _Head(5, tombstoned=True)}) == {}
