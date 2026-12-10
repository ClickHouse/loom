"""The repair walk over loom.memory: one org at a time, one slice of its sort key a step,
under the worker's own cursor (`server/memory/workers/repair_walk.py`).

The table is a sorted list of keys; the walk's two reads answer from it as ClickHouse
would, and each step's slice is read back from it, so a test sees exactly which keys a
walk reached.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import pytest

from server.core import org_registry
from server.memory import store as memory_repo
from server.memory.domain.repair_walk import KeySlice, Position, cursor_text, parse_cursor
from server.memory.store import key_slices
from server.memory.workers import repair_walk
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import pass_context
from tests.unit.supervisor_fake import Passes

Row = tuple[str, str, str, str, str, str]


class _Table:
    def __init__(self, rows: list[Row]) -> None:
        self.rows = sorted(rows)
        self.ends = 0

    async def next_memory_org(self, after: str, **_: Any) -> str | None:
        return next((r[0] for r in self.rows if r[0] > after), None)

    async def slice_end(self, org: str, after: Any, *, rows: int, **_: Any) -> Any:
        self.ends += 1
        keys = [r[1:] for r in self.rows if r[0] == org and (after is None or r[1:] > after)]
        return keys[rows - 1] if len(keys) >= rows else None

    def keys_in(self, s: KeySlice) -> list[Row]:
        return [
            r
            for r in self.rows
            if r[0] == s.org
            and (s.after is None or r[1:] > s.after)
            and (s.upto is None or r[1:] <= s.upto)
        ]


def _rows(org: str, n: int, *, agent: str = "a", key: str = "k") -> list[Row]:
    return [(org, "n", agent, "-", "-", f"{key}{i:03}") for i in range(n)]


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> _Table:
    t = _Table(_rows("o1", 10) + _rows("o2", 7, agent="b") + _rows("o3", 15))
    monkeypatch.setattr(memory_repo, "next_memory_org", t.next_memory_org)
    monkeypatch.setattr(memory_repo, "slice_end", t.slice_end)
    monkeypatch.setattr(settings, "repair_slice_rows", 7)
    return t


async def _step(walk: repair_walk.Walk, table: _Table, seen: list[Row]) -> bool:
    """One step of a worker: read the slice, then move past it. False when the walk ended."""
    step = await walk.next_slice()
    if step is None:
        return False
    seen += table.keys_in(step.key_slice)
    walk.finish(step)
    return True


async def _walk_to_end(
    walk: repair_walk.Walk, table: _Table, passes: Passes, seen: list[Row]
) -> int:
    steps = 0
    while await passes.run(lambda: _step(walk, table, seen)):
        steps += 1
        assert steps < 100, "the walk does not end"
    return steps


@pytest.mark.asyncio
async def test_a_walk_reads_every_key_once_then_the_next_starts_over(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repair_walk, "_now", lambda: 1000.0)
    walk, passes, seen = repair_walk.Walk("w"), Passes("w"), []
    steps = await _walk_to_end(walk, table, passes, seen)
    assert seen == table.rows  # every key exactly once, in order
    assert steps == 7  # o1: 7 + 3, o2: 7 then its empty rest, o3: 7 + 7 + 1
    assert passes.cursor == "[1000]"  # the walk that began at 1000 ended
    # The next starts once the interval from the last one's start has run, so a small
    # table is not read again at once.
    monkeypatch.setattr(repair_walk, "_now", lambda: 2799.0)
    seen.clear()
    assert not await passes.run(lambda: _step(walk, table, seen))
    assert seen == [] and table.ends == steps
    monkeypatch.setattr(repair_walk, "_now", lambda: 2800.0)
    assert await passes.run(lambda: _step(walk, table, seen))
    assert seen == table.rows[:7]
    assert json.loads(passes.cursor)[:2] == [2800, "o1"]  # a new walk with a new start


@pytest.mark.asyncio
async def test_after_a_lease_move_the_walk_resumes_at_the_stored_agent(
    table: _Table,
) -> None:
    passes, seen = Passes("w"), []
    walk = repair_walk.Walk("w")
    for _ in range(3):  # o1 whole, then o2's first slice
        await passes.run(lambda: _step(walk, table, seen))
    assert json.loads(passes.cursor)[1:] == ["o2", "n", "b"]
    # Another process (no module state) resumes from the stored cursor: the start of
    # the agent, read again, and nothing before it.
    again: list[Row] = []
    await _walk_to_end(repair_walk.Walk("w"), table, passes, again)
    assert again == [r for r in table.rows if r[0] >= "o2"]


def _after(row: Row, p: Position) -> bool:
    """Whether the walk still owes `row` after position `p`."""
    if p.org is None:
        return False  # the walk ended
    if p.key is None:
        return row[0] > p.org
    return (row[0], row[1:]) > (p.org, p.key)


@pytest.mark.asyncio
async def test_a_cursor_too_long_to_store_is_never_cut_and_never_skips_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_org = "o" * 2048
    t = _Table(
        _rows("a", 3)
        + _rows(long_org, 9)
        + _rows("b", 9, agent="x" * 1024, key="y" * 1024)
        + _rows("c", 2)
    )
    monkeypatch.setattr(memory_repo, "next_memory_org", t.next_memory_org)
    monkeypatch.setattr(memory_repo, "slice_end", t.slice_end)
    monkeypatch.setattr(settings, "repair_slice_rows", 4)
    calls: list[str] = []
    set_cursor = pass_context.set_cursor
    monkeypatch.setattr(
        pass_context, "set_cursor", lambda text: (calls.append(text), set_cursor(text))
    )
    passes, seen = Passes("w"), []
    await _walk_to_end(repair_walk.Walk("w"), t, passes, seen)
    assert calls and max(len(c) for c in calls) <= pass_context.MAX_CURSOR
    assert seen == t.rows  # the same process goes on from the exact key
    # A process that resumes from each stored cursor in turn reaches every key.
    for stored in passes.stored:
        again: list[Row] = []
        await _walk_to_end(repair_walk.Walk("w"), t, Passes("w", cursor=stored), again)
        p = parse_cursor(stored)
        owed = [r for r in t.rows if p is None or _after(r, p)]
        assert set(again) >= set(owed), stored


@pytest.mark.asyncio
async def test_a_cursor_cut_short_starts_a_new_walk_with_a_warning(
    table: _Table, caplog: pytest.LogCaptureFixture
) -> None:
    passes, seen = Passes("w", cursor='[1000,"o2","n"'), []
    with caplog.at_level(logging.WARNING, logger=repair_walk.__name__):
        await passes.run(lambda: _step(repair_walk.Walk("w"), table, seen))
    assert seen == table.rows[:7]  # the first org's first slice
    assert "not readable; a new walk starts" in caplog.text


@pytest.mark.asyncio
async def test_on_a_cell_an_org_the_registry_does_not_admit_is_passed(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """o1 is suspended and o3 has no row where the registry requires one: the walk
    passes both and moves its cursor past them."""
    monkeypatch.setattr(settings, "cell", "c1")
    monkeypatch.setattr(org_registry, "_loaded", True)
    monkeypatch.setattr(org_registry, "_required", True)
    monkeypatch.setattr(org_registry, "_orgs", {"o1": "suspended", "o2": "active"})
    passes, seen = Passes("w"), []
    await _walk_to_end(repair_walk.Walk("w"), table, passes, seen)
    assert seen == [r for r in table.rows if r[0] == "o2"]
    assert json.loads(passes.stored[0])[1] == "o2"  # past the suspended org
    assert len(json.loads(passes.stored[-1])) == 1  # the walk ended


@pytest.mark.asyncio
async def test_an_org_suspended_inside_its_walk_is_passed(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    walk, passes, seen = repair_walk.Walk("w"), Passes("w"), []
    await passes.run(lambda: _step(walk, table, seen))  # o1's first slice
    monkeypatch.setattr(settings, "cell", "c1")
    monkeypatch.setattr(org_registry, "_loaded", True)
    monkeypatch.setattr(org_registry, "_orgs", {"o1": "suspended"})
    await passes.run(lambda: _step(walk, table, seen))
    assert seen[7:] == table.rows[10:17]  # o1's rest passed, o2 read


@pytest.mark.asyncio
async def test_off_a_cell_every_org_with_rows_is_walked(table: _Table) -> None:
    assert not settings.cell
    seen: list[Row] = []
    await _walk_to_end(repair_walk.Walk("w"), table, Passes("w"), seen)
    assert seen == table.rows


@pytest.mark.asyncio
async def test_an_org_passed_over_by_the_caller_is_passed(table: _Table) -> None:
    walk, passes, seen = repair_walk.Walk("w"), Passes("w"), []

    async def step() -> bool:
        s = await walk.next_slice(passed_over=frozenset({"o2"}))
        if s is None:
            return False
        seen.extend(table.keys_in(s.key_slice))
        walk.finish(s)
        return True

    while await passes.run(step):
        pass
    assert {r[0] for r in seen} == {"o1", "o3"} and len(seen) == 25


@pytest.mark.asyncio
async def test_a_slice_finished_early_moves_only_past_the_key_it_stopped_at(
    table: _Table,
) -> None:
    walk, passes = repair_walk.Walk("w"), Passes("w")

    async def stop_at_third() -> KeySlice:
        s = await walk.next_slice()
        assert s is not None
        walk.finish(s, stopped_at=table.rows[2][1:])
        return s.key_slice

    await passes.run(stop_at_third)
    second = await passes.run(stop_at_third)
    assert second.after == table.rows[2][1:]


@pytest.mark.asyncio
async def test_the_walk_age_gauge_reports_now_less_the_walk_start(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = time.time() - 100
    monkeypatch.setattr(repair_walk, "_now", lambda: started)
    await Passes("embedding_worker").run(repair_walk.Walk("embedding_worker").next_slice)
    (obs,) = metrics_gauges._repair_walk_ages(None)
    assert obs.attributes == {"worker": "embedding_worker"}
    assert 100 <= obs.value < 110


def test_the_cursor_names_the_org_and_agent_and_never_the_user_or_key() -> None:
    position = Position(5, "o", ("n", "a", "user", "session", "secret-key"))
    assert cursor_text(position) == '[5,"o","n","a"]'
    assert parse_cursor('[5,"o","n","a"]') == Position(5, "o", ("n", "a", "", "", ""))
    assert parse_cursor('[5,"o"]') == Position(5, "o")
    assert parse_cursor("[5]") == Position(5, None)  # the walk ended
    assert cursor_text(Position(5, None)) == "[5]"
    assert parse_cursor("[]") is None and parse_cursor("") is None
    for bad in ('[5,"o"', '["5","o"]', '[5,"o","n"]', '{"past": []}'):
        with pytest.raises(ValueError):
            parse_cursor(bad)


class _Recording:
    def __init__(self, answers: list[Any] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answers = list(answers or [])

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append((sql, dict(params or {})))
        return self.answers.pop(0) if self.answers else None

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.calls.append((sql, dict(params or {})))
        return []


@pytest.mark.asyncio
async def test_every_slice_statement_names_its_org_and_a_column_by_column_range() -> None:
    """The org leads both tables' sort keys, so a statement that names it prunes to the
    org; ClickHouse does not prune by a tuple comparison, so the range is written out."""
    ch = _Recording()
    key_slice = KeySlice("o", ("n", "a", "-", "-", "k1"), ("n", "a", "-", "-", "k9"))
    await memory_repo.slice_end("o", key_slice.after, rows=50_000, ch=ch)
    await memory_repo.find_orphans_in_slice(batch_size=10, key_slice=key_slice, ch=ch)
    await memory_repo.find_unentitied_keys(
        batch_size=10, key_slice=key_slice, ch=ch, exclude_orgs=frozenset()
    )
    assert len(ch.calls) == 3
    for sql, params in ch.calls:
        assert "org = {slice_org:String}" in sql and params["slice_org"] == "o"
        assert "(namespace, agent" not in sql and "(m.namespace, m.agent" not in sql
    end_sql, end_params = ch.calls[0]
    assert "LIMIT 1 OFFSET {skip:UInt64}" in end_sql and end_params["skip"] == 49_999
    assert "FINAL" not in end_sql
    orphans = ch.calls[1][0]
    assert orphans.count("org = {slice_org:String}") == 2  # both sides of the join
    next_sql = _Recording()
    await key_slices.next_memory_org("o", ch=next_sql)  # the module's: conftest fakes the export
    assert "WHERE org > {after:String} ORDER BY org LIMIT 1" in next_sql.calls[0][0]


@pytest.mark.asyncio
async def test_a_pass_sends_at_most_one_bound_and_one_slice_read(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The embedding worker's passes over the whole walk: each pass reads one slice end
    and one slice, and the pass after the last org reads neither."""
    from server.memory.workers import embedding as w

    reads: list[str] = []

    async def window(**_: Any) -> list[Any]:
        return []

    async def orphans(**kw: Any) -> memory_repo.SliceOrphans:
        reads.append("slice")
        return memory_repo.SliceOrphans([], None)

    async def end(org: str, after: Any, **kw: Any) -> Any:
        reads.append("end")
        return await table.slice_end(org, after, **kw)

    class _Embedder:
        model_name = "fake"
        dim = 3

    monkeypatch.setattr(memory_repo, "find_memories_without_embedding_rows", window)
    monkeypatch.setattr(memory_repo, "find_orphans_in_slice", orphans)
    monkeypatch.setattr(memory_repo, "slice_end", end)
    monkeypatch.setattr(memory_repo, "find_embedding_stubs", window)
    monkeypatch.setattr(w, "get_embedder", lambda: _Embedder())
    passes = Passes("embedding_worker")
    per_pass = []
    for _ in range(8):
        reads.clear()
        await passes.run(w.run_pass)
        per_pass.append(list(reads))
    assert per_pass == [["end", "slice"]] * 7 + [[]]
