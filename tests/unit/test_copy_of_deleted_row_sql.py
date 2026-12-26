"""A new version that carries a row's columns forward (a conflict mark, a touch, an unpin),
and a delete that lands between its read and its insert, on the real loom.memory table under
clickhouse-local: the row stays deleted."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import pytest

from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryDeleteInput, MemoryTouchInput, MemoryUnpinInput
from server.memory.app import conflicts
from server.memory.app import handlers as hm
from server.memory.store import lifecycle
from server.memory.store.pg_memory import SourceDeletedError
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH
from tests.unit.test_delete_version_sql import _ID, _row, ch  # noqa: F401 — fixture reuse

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    pytest.mark.asyncio,
    pytest.mark.usefixtures("no_blacklisted_values"),
]

_IDS = {
    key: f"00000000-0000-0000-0000-0000000000{i:02d}"
    for i, key in enumerate(("new", "gone", "stays"), 1)
}


async def _store_rows(db: KeptCH, **over: Any) -> None:
    drawn = time.time_ns() - 10_000_000_000
    rows = [
        _row(key, drawn) | {"memory_id": mid, "memory_key": key} | over for key, mid in _IDS.items()
    ]
    await db.insert("loom.memory", rows)


async def _heads(db: KeptCH) -> dict[str, Any]:
    """Each key's newest version, a deleted one too."""
    keys = [("o", "n", _ID["agent"], "-", "-", key) for key in _IDS]
    heads = await memory_repo.memory_rows_by_identity_keys(
        keys, ch=db, sequential=True, include_tombstoned=True
    )
    return {k[-1]: head for k, head in heads.items()}


@pytest.fixture
def deleted_meanwhile(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """`memory.delete` of `gone` right before the first insert of a copy of it. The keys of
    each insert tried."""
    insert = lifecycle._insert_clickhouse_copies
    tried: list[list[str]] = []

    async def paused(rows: Sequence[Any], *args: Any, **kw: Any) -> int:
        live = [str(r["memory_key"]) for r in rows if r["tombstoned_at"] is None]
        first = "gone" in live and not any("gone" in keys for keys in tried)
        if live:
            tried.append(live)
        if first:
            out = await hm.handle_memory_delete(MemoryDeleteInput(**_ID, memory_key="gone"))
            assert out.tombstoned
        return await insert(rows, *args, **kw)

    monkeypatch.setattr(lifecycle, "_insert_clickhouse_copies", paused)
    return tried


async def test_a_conflict_mark_leaves_a_peer_deleted_before_it_landed(
    ch: KeptCH,  # noqa: F811
    deleted_meanwhile: list[list[str]],
) -> None:
    """Fails when the mark stores the deleted peer live again, or leaves the other peer
    unmarked."""
    await _store_rows(ch)
    marked = await conflicts.mark_peers_conflicted(
        org="o", namespace="n", new_memory_id=_IDS["new"], peer_ids=[_IDS["gone"], _IDS["stays"]]
    )
    assert marked == "conflict"
    assert deleted_meanwhile == [["new"], ["gone", "stays"], ["stays"]]
    heads = await _heads(ch)
    assert heads["gone"].tombstoned_at is not None
    assert (heads["stays"].status, heads["stays"].conflict_with) == ("conflicted", [_IDS["new"]])


async def test_a_touch_of_many_keys_leaves_the_one_deleted_before_it_landed(
    ch: KeptCH,  # noqa: F811
    deleted_meanwhile: list[list[str]],
) -> None:
    await _store_rows(ch)
    out = await hm.handle_memory_touch(
        MemoryTouchInput(**_ID, memory_keys=["gone", "stays"], ttl_seconds=3600)
    )
    assert {r.memory_key: r.touched for r in out.results} == {"gone": False, "stays": True}
    assert out.skipped_protected == [] and len(deleted_meanwhile) == 2
    heads = await _heads(ch)
    assert heads["gone"].tombstoned_at is not None and heads["stays"].expires_at is not None


async def _touch() -> None:
    await hm.handle_memory_touch(MemoryTouchInput(**_ID, memory_key="gone", ttl_seconds=3600))


async def _unpin() -> None:
    await hm.handle_memory_unpin(MemoryUnpinInput(**_ID, memory_key="gone"))


@pytest.mark.parametrize("copy", [_touch, _unpin])
async def test_a_copy_of_one_row_deleted_before_it_landed_answers_503(
    ch: KeptCH,  # noqa: F811
    deleted_meanwhile: list[list[str]],
    copy: Callable[[], Awaitable[None]],
) -> None:
    await _store_rows(ch, pinned=copy is _unpin)
    with pytest.raises(SourceDeletedError) as refused:
        await copy()
    assert refused.value.status_code == 503 and refused.value.code == "ADMISSION_CONTENDED"
    assert deleted_meanwhile == [["gone"]]
    assert (await _heads(ch))["gone"].tombstoned_at is not None
