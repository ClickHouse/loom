"""`deadline_ms` on context.pack: the sections that finished are served inside the bound,
and a section still running then is stopped and named."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.memory.api.models_context import ContextPackInput, ContextPackOutput
from server.memory.app import context_pack
from server.memory.app.context_pack import handle_context_pack

_RECORD = "- [ns/fix_record_serializer by=ana] EnumSerializer writes the member's name"
_STEPS = "- [ns/procedure_release by=ana] release: tag; build; publish"


class _Legs:
    """The memories and procedures sections of one pack: each writes its record when the
    test releases it, and says whether the pack stopped it first."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.release = {"memories": asyncio.Event(), "procedures": asyncio.Event()}
        self.stopped: list[str] = []
        monkeypatch.setattr(context_pack, "_pack_memories", self._section("memories", _RECORD))
        monkeypatch.setattr(context_pack, "_pack_procedures", self._section("procedures", _STEPS))

    def _section(self, name: str, body: str) -> Any:
        async def run(st: Any) -> None:
            try:
                await self.release[name].wait()
            except asyncio.CancelledError:
                self.stopped.append(name)
                raise
            cite = f"{name}:ns/{body.split()[1].split('/')[1]}"
            st.put(name, body, citations=[cite], source_count=1)

        return run


def _request(**kw: Any) -> ContextPackInput:
    return ContextPackInput(
        org="o",
        namespace="ns",
        agent="a",
        query="the serializer writes the wrong value",
        only_sections=["memories", "decisions", "procedures"],
        **kw,
    )


def _sections(out: ContextPackOutput) -> list[str]:
    return [b.section for b in out.blocks]


async def test_a_slow_section_is_left_out_and_the_finished_one_is_served_inside_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legs = _Legs(monkeypatch)
    legs.release["memories"].set()  # procedures never finishes
    # The handler's first call imports what it needs: not part of a request's wait.
    await handle_context_pack(_request(deadline_ms=200))
    legs.stopped.clear()
    loop = asyncio.get_running_loop()
    started = loop.time()

    out = await handle_context_pack(_request(deadline_ms=1000))

    waited_ms = (loop.time() - started) * 1000
    assert waited_ms < 1000, "the answer arrives inside the caller's bound"
    assert _sections(out) == ["memories"]
    assert out.sections["memories"] == _RECORD
    assert out.blocks[0].citations == ["memories:ns/fix_record_serializer"]
    assert out.partial is True
    assert out.partial_reason == "deadline 1000 ms: procedures not finished"
    assert legs.stopped == ["procedures"], "the slow section does not outlive the request"


async def test_the_sections_run_for_three_quarters_of_the_deadline() -> None:
    loop = asyncio.get_running_loop()
    before = loop.time()
    until = context_pack._sections_until(_request(deadline_ms=1000))
    assert until is not None
    assert before + 0.75 <= until <= loop.time() + 0.75
    assert context_pack._sections_until(_request()) is None


async def test_a_stopped_memories_section_names_the_decisions_it_would_have_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legs = _Legs(monkeypatch)
    legs.release["procedures"].set()

    out = await handle_context_pack(_request(deadline_ms=200))

    assert _sections(out) == ["procedures"]
    assert out.partial_reason == "deadline 200 ms: memories, decisions not finished"
    assert legs.stopped == ["memories"]


async def test_sections_that_finish_inside_the_deadline_make_a_whole_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legs = _Legs(monkeypatch)
    for released in legs.release.values():
        released.set()

    out = await handle_context_pack(_request(deadline_ms=3000))

    assert _sections(out) == ["memories", "procedures"]
    assert (out.partial, out.partial_reason) == (False, "")
    assert legs.stopped == []


async def test_without_a_deadline_the_pack_waits_for_every_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legs = _Legs(monkeypatch)
    legs.release["memories"].set()
    loop = asyncio.get_running_loop()
    # Later than any deadline share the other tests use: nothing stops the section first.
    loop.call_later(0.3, legs.release["procedures"].set)

    out = await handle_context_pack(_request())

    assert _sections(out) == ["memories", "procedures"]
    assert (out.partial, out.partial_reason) == (False, "")
    assert legs.stopped == []


def test_a_deadline_under_the_minimum_reads_as_the_minimum() -> None:
    assert context_pack._deadline_ms(_request(deadline_ms=50)) == 200
    assert context_pack._deadline_ms(_request(deadline_ms=0)) == 0
    assert context_pack._deadline_ms(_request()) == 0
