"""What `knowledge.source.list` and `knowledge.source.inspect` count of a source's stored
documents and records at the request follows the caller's labels, for every source.

A document of any source in the namespace can carry a removal entry: a labelled write over
its address stores the entry, and the sync's later writes keep the row's label
(`documents.STICKY_COLUMNS`). Once the entry's rule lapses, a reader who does not hold it is
not served the document. The counts these reads make over the namespace's rows (the held
values in `held_now`, the documents a legal hold keeps and the deletions waiting on one,
the retirement records, and the decisions mined from the documents) take every one, so
they go only to a caller whose scope of the namespace leaves none of its rows out, decided
from the scope before any count is read, and failing closed while the removals cannot be
read. Which holds name the source is still answered.

Each case runs two worlds that differ only in a document carrying a removal entry the
caller does not hold. A defect these fail on: a count that tells the world with the hidden
document from the one without it.
"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import authz
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.knowledge.api.models_inspect import CascadeCounts
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    SourceDecisions,
)
from server.knowledge.app import legal_holds
from server.knowledge.app import sources as app
from server.knowledge.domain import sources as domain
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.store import documents as documents_store
from server.knowledge.store.document_removals import ListingRecord, RetirementTally
from server.memory.app import decision_lineage
from server.operations.base import Role
from tests.unit.test_assigned_source import _assign, _Registry
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_source_turn_counts_labels import _shown, _Worlds
from tests.unit.test_source_turn_counts_labels import worlds as worlds  # the fixture

NAME = "design-decks"
SHOWN, HIDDEN = "https://x/1", "https://x/2"
ENTRY = "ops#1:everyone"
AT = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
# The scope of a reader who does not hold ENTRY, which HIDDEN carries; of one where no
# document carries a removal; and of one whose removals could not be read.
UNHELD = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)})
EVERY = LabelScope(targets=(NS,))
UNREAD = LabelScope(targets=(NS,), summary_unread=True)


@dataclasses.dataclass
class _Native:
    """A native source's world: whether HIDDEN is stored, the scope the loader answers,
    and each count read, in order."""

    hidden: bool = False
    scope: LabelScope = EVERY
    made: list[str] = dataclasses.field(default_factory=list)

    @property
    def n(self) -> int:
        """What a count over every stored document answers: HIDDEN counts once."""
        return 1 + self.hidden


@pytest.fixture
def native(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> _Native:
    """A native Drive source whose stored documents are SHOWN and, in the world with it,
    HIDDEN, which the caller's label condition hides where its scope does not hold ENTRY.
    The caller administers the namespace, and a hold names the source. Every count over the
    namespace's rows (held values, held documents, waiting deletions, retirement records,
    lineage) takes each stored document, as its statement does."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    world = _Native()
    tag = domain.source_tag(NAME)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return dataclasses.replace(world.scope, targets=targets)

    async def source_documents(org: str, ns: str, tag_: str) -> list[dict[str, Any]]:
        stored = [SHOWN, *([HIDDEN] if world.hidden else [])]
        return [{"source_uri": u, "title": u, "tags": [tag_]} for u in stored]

    async def label_hidden(org: str, ns: str, uris: list[str], **_: Any) -> set[str]:
        hides = world.scope.leaves_out(ns)
        return {u for u in uris if u == HIDDEN and hides}

    async def admin(org: str, ns: str, role: Role = Role.VIEWER, **_: Any) -> bool:
        return True

    async def held_sets(org: str, namespaces: Any) -> dict[str, HeldSet]:
        return {ns: HeldSet(sources={NAME: (1,)}, docs={}) for ns in namespaces}

    async def held_counts(org: str, ns: str, names: Any, **_: Any) -> dict[str, int]:
        world.made.append("held_counts")
        return {NAME: world.n}

    async def on_hold(org: str, held: Any) -> dict[tuple[str, str], int]:
        world.made.append("documents_on_hold")
        return {(NS, tag): world.n}

    async def deferred(org: str, ns: str) -> dict[str, dict[str, int]]:
        world.made.append("deferred_by_source")
        return {NAME: {"source_removed": world.n}}

    async def summary(org: str, ns: str, **_: Any) -> list[RetirementTally]:
        world.made.append("retirement_summary")
        return [RetirementTally("listing", "store_retired", world.n, AT)]

    async def last(org: str, ns: str, **_: Any) -> ListingRecord:
        world.made.append("last_listing")
        return ListingRecord(AT, "p_1", world.n, "ab" * 32, "", world.n)

    async def cascades(org: str, ns: str, names: list[str]) -> dict[str, Any]:
        world.made.append("cascade_by_sources")
        return {name: decision_lineage.CascadeTally(retired=world.n) for name in names}

    async def cascade(org: str, ns: str, name: str) -> Any:
        world.made.append("cascade_by_source")
        return decision_lineage.CascadeTally(retired=world.n)

    async def live(org: str, ns: str, name: str) -> Any:
        world.made.append("source_decisions")
        return decision_lineage.SourceTally(unfrozen=world.n)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(fake, "source_documents", source_documents)
    monkeypatch.setattr(documents_store, "label_hidden", label_hidden)
    monkeypatch.setattr(authz, "row_reach", admin)
    monkeypatch.setattr(authz, "row_in_scope", admin)
    monkeypatch.setattr(legal_holds, "admin_held_sets", held_sets)
    monkeypatch.setattr(legal_holds, "documents_on_hold", on_hold)
    monkeypatch.setattr(legal_holds, "deferred_by_source", deferred)
    monkeypatch.setattr(app.held_store, "held_counts", held_counts)
    monkeypatch.setattr(app.removals_store, "retirement_summary", summary)
    monkeypatch.setattr(app.removals_store, "last_listing", last)
    monkeypatch.setattr(decision_lineage, "cascade_by_sources", cascades)
    monkeypatch.setattr(decision_lineage, "cascade_by_source", cascade)
    monkeypatch.setattr(decision_lineage, "source_decisions", live)
    return world


def _read() -> tuple[Any, Any]:
    """The source's entry in `knowledge.source.list` and its `knowledge.source.inspect`."""

    async def read() -> tuple[Any, Any]:
        listed = await app.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=ORG, namespace=NS)
        )
        inspected = await app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=NAME)
        )
        return listed.sources[0], inspected

    return asyncio.run(read())


def _counts(listed: Any, inspected: Any) -> tuple[Any, ...]:
    """Every count list and inspect make over the source's stored rows."""
    retirements = inspected.retirements
    return (
        listed.sync.held_now,
        listed.documents_on_hold,
        listed.deferred_deletions,
        listed.cascade,
        inspected.documents_on_hold,
        inspected.deferred_deletions,
        None if retirements is None else [c.count for c in retirements.counts],
        None if retirements is None else retirements.last_listing,
        inspected.cascade,
        inspected.decisions,
    )


WITHHELD = (None, None, None, None, None, None, None, None, CascadeCounts(), SourceDecisions())


@pytest.mark.parametrize("document", ["absent", "hidden"])
def test_under_one_scope_a_hidden_document_changes_no_count_of_a_native_source(
    native: _Native, document: str
) -> None:
    """Fails when a caller whose labels hide a document of the namespace, a namespace admin
    here, is answered a count list or inspect makes over a native source's stored rows, or
    when either reads one for it: each takes the hidden document in its world. The hold
    that names the source, and the documents the caller reads, are still answered."""
    native.hidden = document == "hidden"
    native.scope = UNHELD
    listed, inspected = _read()
    assert _counts(listed, inspected) == WITHHELD
    assert native.made == []
    for entry in (listed, inspected):
        assert (entry.on_hold, entry.hold_ids) == (True, ["H-1"])
    assert [d.source_uri for d in inspected.documents] == [SHOWN]


def test_a_native_source_s_counts_go_to_no_caller_while_the_removals_are_unread(
    native: _Native,
) -> None:
    native.scope = UNREAD
    assert _counts(*_read()) == WITHHELD
    assert native.made == []


def test_a_native_source_s_counts_go_to_a_caller_served_every_row(native: _Native) -> None:
    native.hidden = True
    native.scope = EVERY
    listed, inspected = _read()
    assert (listed.sync.held_now, listed.documents_on_hold) == (2, 2)
    assert listed.deferred_deletions == {"source_removed": 2}
    assert listed.cascade == CascadeCounts(retired=2)
    assert (inspected.documents_on_hold, inspected.deferred_deletions) == (
        2,
        {"source_removed": 2},
    )
    assert inspected.retirements is not None
    assert [c.count for c in inspected.retirements.counts] == [2]
    assert (inspected.cascade.retired, inspected.decisions.unfrozen) == (2, 2)
    assert sorted(set(native.made)) == [
        "cascade_by_source",
        "cascade_by_sources",
        "deferred_by_source",
        "documents_on_hold",
        "held_counts",
        "last_listing",
        "retirement_summary",
        "source_decisions",
    ]


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_under_one_scope_a_hidden_copy_changes_no_held_count_of_an_assignment(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """A source assigned to a worker subject with namespace access stores each copy under
    its upload's label. Fails when a reader whose labels hide a copy is answered `held_now`
    counted over every copy's held values, or when the list reads it for them."""
    from tests.unit.test_source_turn_counts_labels import UNHELD as HIDES_A_COPY

    _assign()
    worlds.scope = HIDES_A_COPY
    made: list[str] = []

    async def held_counts(org: str, ns: str, names: Any, **_: Any) -> dict[str, int]:
        made.append("held_counts")
        return {"notes": 2 if copy == "hidden" else 1}

    monkeypatch.setattr(app.held_store, "held_counts", held_counts)
    listed, _inspected = _shown(registry)
    assert listed.sync.held_now is None and made == []
