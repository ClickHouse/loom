"""How `memory.clean_up` keeps its groups (`server.memory.app.clean_up`): each on its own,
one read at a time, so a group that is slow or fails holds back none of the others."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.memory.app import clean_up
from server.memory.domain.clean_up import GROUPS, Group, ReportRow
from server.settings import settings
from tests.unit.clock_fake import ManualClock


def _row(group: Group) -> ReportRow:
    return ReportRow(
        memory_key=group,
        memory_id="6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11",
        agent="bot",
        user_id="-",
        session_id="-",
        sha="",
        written_on="2026-01-01",
    )


class _Store:
    """The statements: the groups read in order, and what each does instead of answering."""

    def __init__(self) -> None:
        self.read: list[Group] = []
        self.fails: set[Group] = set()
        self.held: dict[Group, asyncio.Event] = {}

    async def group_rows(self, org: str, namespace: str, group: Group, **_: Any) -> Any:
        self.read.append(group)
        if group in self.held:
            await self.held[group].wait()
        if group in self.fails:
            raise TimeoutError("the statement stopped at its limit")
        return [_row(group)], 1

    async def kept_since(self, org: str, **_: Any) -> Any:
        return naive_utc_now() - timedelta(days=120)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    made = _Store()
    monkeypatch.setattr(clean_up.store, "group_rows", made.group_rows)
    monkeypatch.setattr(clean_up.store, "kept_since", made.kept_since)
    clean_up._kept.clear()
    return made


@pytest.mark.asyncio
async def test_a_group_that_failed_is_named_and_read_again_before_the_others(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock(1000.0)
    monkeypatch.setattr("server.core.ttl_cache.time.monotonic", clock.monotonic)
    store.fails = {"unused"}

    first = await clean_up.report("o", "n", GROUPS)
    assert first.unread == ("unused",)
    assert first.totals == {"misleading": 1, "unused": 0, "not_served": 1}

    store.fails.clear()
    clock.advance(clean_up.KEEP_FAILED_S - 1)
    assert (await clean_up.report("o", "n", GROUPS)).unread == ("unused",)
    clock.advance(2)
    assert (await clean_up.report("o", "n", GROUPS)).unread == ()
    assert store.read == ["misleading", "unused", "not_served", "unused"]

    clock.advance(clean_up.KEEP_S)
    await clean_up.report("o", "n", ("misleading",))
    assert store.read[4:] == ["misleading"]


@pytest.mark.asyncio
async def test_a_slow_group_is_read_once_and_holds_back_no_other(store: _Store) -> None:
    store.held["not_served"] = asyncio.Event()
    slow = [asyncio.create_task(clean_up.report("o", "n", ("not_served",))) for _ in range(3)]
    async with asyncio.timeout(5):
        others = await clean_up.report("o", "n", ("misleading", "unused"))
    assert (others.totals, others.unread) == ({"misleading": 1, "unused": 1}, ())

    store.held["not_served"].set()
    assert [r.totals for r in await asyncio.gather(*slow)] == [{"not_served": 1}] * 3
    assert store.read.count("not_served") == 1


@pytest.mark.asyncio
async def test_no_receipts_judge_no_read(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "read_receipts_enabled", False)
    found = await clean_up.report("o", "n", GROUPS)
    assert found.receipts_since == ""
    assert store.read == ["misleading"]


def test_a_rows_source_ref_is_content() -> None:
    """A row's `source_ref` is the `source_trace` its writer sent, so `memory.clean_up` is
    a content read: it takes the audience and `include_per_item`, echoes the audience,
    and serves that text alone as content. Fails when the field is classed by its name as
    an id: the writer's text is then served to an audience that may not read it."""
    from server.core.per_item_scope import FIELD
    from server.memory.api.models_clean_up import MemoryCleanUpInput, MemoryCleanUpOutput
    from server.operations.content import census_class, content_fields
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["memory.clean_up"]
    assert op.returns_content and census_class(op) is not None
    assert content_fields(MemoryCleanUpOutput) == ["rows[].source_ref"]
    assert {"audience", FIELD} <= set(MemoryCleanUpInput.model_fields)
    assert "audience" in MemoryCleanUpOutput.model_fields
