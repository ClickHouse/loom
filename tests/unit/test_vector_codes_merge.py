"""The forced merge of a content shard's codes (server/knowledge/app/vector_codes_merge.py),
on fakes: it merges each due codes partition once a call, one at a time on the writer
service; it ends while the partition it merged still reads as due, its merge in flight; and
it starts none while a training mark is live or a due partition merges.
tests/integration/test_vector_leg_pg.py runs it on ClickHouse and Postgres."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import content_directory
from server.core.content_directory import Entry
from server.knowledge.app import vector_codes_merge as merge
from server.knowledge.store import vector_codes as store
from server.settings import settings
from tests.unit.test_vector_training import ENTRY, _mark


def _partition(pid: str, rows: int, largest: int, *, merging: bool = False) -> store.Partition:
    return store.Partition(pid, rows, largest, merging)


async def _merges(
    monkeypatch: pytest.MonkeyPatch,
    marks: list[tuple[int, int]],
    pages: list[list[store.Partition]],
    *,
    live: bool = False,
) -> tuple[int, list[str], list[int]]:
    """Run the forced merge over `pages`, the partitions each read finds in turn (the last
    one again after them): what it returns, the partitions it merged and the shards whose
    writer it connected to."""
    merged: list[str] = []
    writers: list[int] = []

    async def writer_client(shard_id: int) -> str:
        writers.append(shard_id)
        return "writer"

    async def training_marks(client: Any) -> list[tuple[int, int]]:
        assert client == "writer"
        return marks

    async def live_training(_c: Any, entry: Entry, shard_id: int) -> store.Mark | None:
        return _mark(store.TRAINING) if live else None

    async def code_partitions(client: Any) -> list[store.Partition]:
        return pages.pop(0) if len(pages) > 1 else pages[0]

    async def merge_partition(client: Any, partition_id: str) -> None:
        merged.append(partition_id)

    monkeypatch.setattr(settings, "content_codes_merge_share", 0.01)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(store, "training_marks", training_marks)
    monkeypatch.setattr(merge, "live_training", live_training)
    monkeypatch.setattr(store, "code_partitions", code_partitions)
    monkeypatch.setattr(store, "merge_partition", merge_partition)
    count = await merge.forced_merge(5, [ENTRY])
    return count, merged, writers


# 9 is due (2% outside its largest part), 3 within its share, 12 due.
_FOUND = [_partition("3", 1000, 995), _partition("9", 1000, 980), _partition("12", 500, 400)]
_NINE_MERGED = [_FOUND[0], _partition("9", 1000, 1000), _FOUND[2]]
_BOTH_MERGED = [*_NINE_MERGED[:2], _partition("12", 500, 500)]


async def test_a_merge_that_lands_at_once_goes_on_to_the_next_due_partition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages = [_FOUND, _NINE_MERGED, _BOTH_MERGED]
    count, merged, writers = await _merges(monkeypatch, [], pages)
    assert (count, merged, writers) == (2, ["9", "12"], [5])


async def test_a_partition_still_due_after_its_merge_ends_the_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On ClickHouse Cloud `OPTIMIZE` returns before its merge lands, and the merge may not
    # be listed yet: 12 waits for the next call.
    count, merged, _ = await _merges(monkeypatch, [], [_FOUND])
    assert (count, merged) == (1, ["9"])


async def test_no_forced_merge_starts_while_a_due_partition_merges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On any replica: 12 is due too.
    merging = [_partition("9", 1000, 980, merging=True), _FOUND[2]]
    assert await _merges(monkeypatch, [], [merging]) == (0, [], [5])
    # A partition within its share may merge beside it.
    beside = [_partition("3", 1000, 995, merging=True), *_FOUND[1:]]
    count, merged, _ = await _merges(monkeypatch, [], [beside, _NINE_MERGED, _BOTH_MERGED])
    assert (count, merged) == (2, ["9", "12"])


async def test_no_forced_merge_starts_while_a_training_mark_is_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    due = [[_partition("9", 1000, 900)]]
    key = (ENTRY.org_id, ENTRY.ns_id)
    assert await _merges(monkeypatch, [key], due, live=True) == (0, [], [5])
    # A mark of a namespace the directory does not list on the shard counts as live.
    assert await _merges(monkeypatch, [(ENTRY.org_id, 404)], due) == (0, [], [5])
    # A stopped training's mark keeps none back.
    count, merged, _ = await _merges(monkeypatch, [key], [_FOUND, _NINE_MERGED, _BOTH_MERGED])
    assert (count, merged) == (2, ["9", "12"])
