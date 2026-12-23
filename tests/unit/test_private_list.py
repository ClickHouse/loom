"""The caller's private notes beside the first page of a team's list (`memory.list`)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.api.models_crud import MemoryListInput, MemoryListOutput, _MemoryListEntry
from server.memory.app import private_notes, query
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS

TEAM, HOME = "payments", "personal-ada"


def _entry(key: str, *tags: str) -> _MemoryListEntry:
    at = datetime(2026, 1, 1, tzinfo=UTC)
    return _MemoryListEntry(
        memory_key=key,
        memory_type="semantic",
        confidence=1.0,
        version=1,
        created_at=at,
        tags=list(tags),
    )


NOTE, RULE = _entry("note", f"private-to:{TEAM}"), _entry("rule")


class _Lists:
    """What each namespace's list answers, and the lists asked for."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked: list[MemoryListInput] = []
        self.home: MemoryListOutput | None = None
        monkeypatch.setattr(query, "_listed", self._listed)
        monkeypatch.setattr(private_notes, "held", self._held)
        degradations.begin()
        note_budget_shape("")

    async def _held(self, org: str, team: str) -> private_notes.PrivateReach:
        return private_notes.PrivateReach(HOME, team, "ada@example.com", org)

    async def _listed(self, input: MemoryListInput) -> MemoryListOutput:
        self.asked.append(input)
        if input.namespace == TEAM:
            return MemoryListOutput(entries=[RULE], total=7, truncated=True)
        return self.home or await asyncio.Event().wait()  # type: ignore[func-returns-value]

    async def read(self, **more: Any) -> MemoryListOutput:
        asked = MemoryListInput(org="acme", namespace=TEAM, agent="helper", limit=1, **more)
        return await asyncio.wait_for(query.handle_memory_list_op(asked), 10)


async def test_a_stalled_home_gives_the_page_inside_its_budget_with_its_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await _Lists(monkeypatch).read()
    assert (
        out.model_dump() == MemoryListOutput(entries=[RULE], total=7, truncated=True).model_dump()
    )
    assert degradations.current() == ["memory.list: private_notes_unread (TimeoutError)"]
    assert current_budget_shape() == "private"
    budget_ms = OP_SHAPE_BUDGETS_P99_MS["memory.list"]["private"]
    assert private_notes.READ_S * 1000 < budget_ms


async def test_the_notes_of_every_agent_stand_apart_from_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lists = _Lists(monkeypatch)
    lists.home = MemoryListOutput(entries=[NOTE], total=61, truncated=True)
    out = await lists.read(known_version="5", tags=["topic"])
    assert (out.entries, out.total, out.truncated) == ([RULE], 7, True)
    assert (out.private_entries, out.private_total) == ([NOTE], 61)
    assert out.private_namespace == HOME
    team = private_notes.team_part(out)
    assert not {"private_entries", "private_total", "private_namespace"} & team.model_dump().keys()
    (asked,) = [i for i in lists.asked if i.namespace == HOME]
    assert (asked.private_to, asked.agent, asked.limit) == (TEAM, "*", query.PRIVATE_ENTRIES)
    assert (asked.known_version, asked.tags) == (None, ["topic"])


@pytest.mark.parametrize("more", [{"offset": 50}, {"private_to": TEAM}, {"as_of": "2026-01-01"}])
async def test_only_the_first_page_of_todays_list_reads_them(
    monkeypatch: pytest.MonkeyPatch, more: dict[str, Any]
) -> None:
    lists = _Lists(monkeypatch)
    out = await lists.read(**more)
    assert len(lists.asked) == 1 and "private_total" not in out.model_dump()
