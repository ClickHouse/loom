"""Listing and fetch fuzzed: Hypothesis drives the model upstream through creates,
edits, deletes and reorders, with its clock up to two minutes ahead of the readers' or
behind it, and runs sync turns of each reference reader against a Loom held in memory, a
transient fault set for one turn's listing, fetches or removal lookups. After every
turn:

- no copy is retired whose document the upstream held when the turn began;
- each cursor a commit stores ends a page the reader listed, and stands after only
  documents the turn stored, or whose fetch failed;
- an absence check runs only after a listing that named every document the upstream
  holds.

Once the upstream is quiet, its clock the readers' and no fault set, a few full turns
and a changed-since turn hold exactly the upstream's documents, each at the revision its
reader reads."""

from __future__ import annotations

import asyncio
import string
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, ClassVar, get_args

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, precondition, rule
from loom_source_worker.conformance.fake_loom import MemoryLoom
from loom_source_worker.conformance.fake_upstream import (
    FAULT_KINDS,
    NO_FAULTS,
    CallClass,
    Fault,
    FaultKind,
    Faults,
)
from model_upstream import ADAPTERS, Adapter, ModelBackend, ModelUpstream, Stepped, turn

TURN_S = 600
# The full turns a quiet upstream gets to run its absence check in: one that resumes a
# listing a fault cut short, one that lists from the start, and one to spare.
SETTLE_TURNS = 3
_TEXT = st.text(string.ascii_letters + string.digits + " ", max_size=40).map("note {}".format)


@dataclass
class _Watched(MemoryLoom):
    """A memory Loom that checks each cursor a commit stores against what the bound
    reader listed: it ends a page listed, and every document on a page up to it is held
    or its fetch failed. A cursor that ends no page, and each document that is neither,
    is kept in `breaches`."""

    reader: Callable[[], Stepped | None] = lambda: None
    breaches: list[str] = field(default_factory=list)

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        reader, checkpoint = self.reader(), arguments["checkpoint"]
        if reader is not None and checkpoint != self.checkpoint:
            ends = [at for at, page in enumerate(reader.pages) if page.checkpoint == checkpoint]
            if not ends:
                self.breaches.append(f"cursor {checkpoint!r} ends no page listed")
            passed = reader.pages[: ends[-1] + 1] if ends else []
            self.breaches += [
                item.id
                for page in passed
                for item in page.items
                if item.id not in self.held and item.id not in reader.unfetched
            ]
        return await super().commit(arguments)


class ListingAndFetch(RuleBasedStateMachine):
    adapter: ClassVar[Adapter]

    def __init__(self) -> None:
        super().__init__()
        self._scratch = tempfile.TemporaryDirectory(prefix="fuzzed-reader-")
        self.model = ModelUpstream()
        self.model.create("note first")
        self.backend = ModelBackend(self.model, self.adapter, Path(self._scratch.name))
        self.loom = _Watched(turn_ends_in_s=TURN_S, reader=lambda: self.backend.reader)
        self.loop = asyncio.new_event_loop()

    def teardown(self) -> None:
        try:
            self._settle()
        finally:
            self.loop.close()
            self._scratch.cleanup()

    def _id(self, model_id: str) -> str:
        return self.adapter.prefix + model_id

    @rule(text=_TEXT)
    def create(self, text: str) -> None:
        self.model.create(text)

    @rule(at=st.integers(0, 99), text=_TEXT)
    def edit(self, at: int, text: str) -> None:
        self.model.edit(self.model.order[at % len(self.model.order)], text)

    @precondition(lambda self: len(self.model.order) > 1)
    @rule(at=st.integers(0, 99))
    def delete(self, at: int) -> None:
        self.model.delete(self.model.order[at % len(self.model.order)])

    @rule()
    def reorder(self) -> None:
        self.model.reorder()

    @rule(seconds=st.integers(-120, 120))
    def skew(self, seconds: int) -> None:
        self.model.skew = timedelta(seconds=seconds)

    @rule(
        kind=st.sampled_from(FAULT_KINDS),
        on=st.sampled_from(get_args(CallClass)),
        nth=st.integers(-1, 3),
    )
    def fault(self, kind: FaultKind, on: CallClass, nth: int) -> None:
        self.backend.faults = Faults((Fault(kind, on, nth),))

    @rule(full=st.booleans())
    def sync_turn(self, full: bool) -> None:
        live = {self._id(one) for one in self.model.order}
        retired, commits = len(self.loom.retired), len(self.loom.commits)
        self._turn(full=full)
        self.backend.faults = NO_FAULTS
        assert self.loom.breaches == []
        assert not live & set(self.loom.retired[retired:])
        if any(commit.absence_checked for commit in self.loom.commits[commits:]):
            reader = self.backend.reader
            assert reader is not None
            assert live <= {item.id for page in reader.pages for item in page.items}

    def _turn(self, *, full: bool) -> None:
        self.loom.full = full
        self.loop.run_until_complete(turn(self.loom, self.backend))

    def _settle(self) -> None:
        self.backend.faults, self.model.skew = NO_FAULTS, timedelta(0)
        for _ in range(SETTLE_TURNS):
            commits = len(self.loom.commits)
            self._turn(full=True)
            if any(commit.absence_checked for commit in self.loom.commits[commits:]):
                break
        self._turn(full=False)
        assert self.loom.breaches == []
        revisions = {
            self._id(one): self.adapter.revision(self.model, one) for one in self.model.order
        }
        assert self.loom.held == revisions


_SETTINGS = settings(
    max_examples=60,
    stateful_step_count=30,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


def _case(name: str) -> Any:
    machine = type(f"ListingAndFetch_{name}", (ListingAndFetch,), {"adapter": ADAPTERS[name]})
    case = machine.TestCase
    case.settings = _SETTINGS
    return case


TestMappedReader = _case("mapped")
TestSitemapReader = _case("sitemap")
TestTableReader = _case("table")
