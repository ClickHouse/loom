"""The forced merge of a content shard's codes (server/knowledge/app/vector_codes_merge.py),
on fakes: it merges each due codes partition once a call, one at a time on the writer
service; it ends while a partition it merged reads as due with no fewer rows outside its
largest part, its merge maybe in flight, and goes on past one due again with fewer, its
merge landed; it starts none while a training mark is live or a due partition merges, and
none when the replicas' merges cannot be read. tests/integration/test_vector_leg_pg.py runs
it on ClickHouse and Postgres."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

import pytest

from server.core import content_directory
from server.core.content_directory import Entry
from server.core.schema.preflight import CLUSTER_DOESNT_EXIST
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
    # Writers added rows while it was not yet merged: 25 outside its largest part, from 20.
    grown = [_FOUND[0], _partition("9", 1005, 980), _FOUND[2]]
    count, merged, _ = await _merges(monkeypatch, [], [_FOUND, grown])
    assert (count, merged) == (1, ["9"])


async def test_a_partition_due_again_after_its_merge_landed_does_not_hold_back_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 9 merged into one part of 1000 rows, and writers added 15 since: due again, with fewer
    # rows outside its largest part than the 20 before its merge.
    refilled = [_FOUND[0], _partition("9", 1015, 1000), _FOUND[2]]
    both = [*refilled[:2], _partition("12", 500, 500)]
    count, merged, _ = await _merges(monkeypatch, [], [_FOUND, refilled, both])
    assert (count, merged) == (2, ["9", "12"])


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


class _Shard:
    """A writer client with no training mark, whose read of every replica's merges fails
    with server error `code`, and whose read of its own merges finds `_FOUND`."""

    def __init__(self, code: int) -> None:
        self.code = code
        self.sent: list[str] = []

    async def query_all(
        self, sql: str, params: Any = None, settings: Any = None
    ) -> list[dict[str, Any]]:
        self.sent.append(sql)
        if "clusterAllReplicas" in sql:
            raise RuntimeError(f"Code: {self.code}. DB::Exception: no answer. (version 26.12)")
        if "content:codes_partitions" in sql:
            return [asdict(p) for p in _FOUND]
        return []

    async def execute(self, sql: str, params: Any = None) -> int:
        self.sent.append(sql)
        return 0


async def test_no_forced_merge_starts_when_the_replicas_merges_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shard = _Shard(209)  # SOCKET_TIMEOUT: a replica that does not answer

    async def writer_client(shard_id: int) -> _Shard:
        return shard

    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(settings, "content_codes_merge_share", 0.01)
    with pytest.raises(RuntimeError, match="Code: 209"):
        await merge.forced_merge(5, [ENTRY])
    # The marks read, then the replicas' merges read, and no read of its own merges.
    assert len(shard.sent) == 2 and "clusterAllReplicas" in shard.sent[1]


async def test_a_server_with_no_default_cluster_reads_its_own_merges() -> None:
    shard = _Shard(CLUSTER_DOESNT_EXIST)
    client: Any = shard
    assert await store.code_partitions(client) == _FOUND
    assert "FROM system.merges" in shard.sent[-1]
