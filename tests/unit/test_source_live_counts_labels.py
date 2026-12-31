"""What `knowledge.source.list` and `knowledge.source.inspect` count of a namespace's stored
documents and records at the request follows the caller's labels, for every source.

A document of any source in the namespace can carry a removal entry: a labelled write over
its address stores the entry, and the sync's later writes keep the row's label
(`documents.STICKY_COLUMNS`). Once the entry's rule lapses, a reader who does not hold it is
not served the document. The counts these reads make over every row of the namespace (the
held values in `held_now`, the deletions waiting on a legal hold, the retirement records, a
revocation purge's counts and the holds that defer it) go only to a caller whose scope
keeps every row of the namespace and of its shadow
(`source_passes.counts_served`), decided from the scope before any count is read, and
failing closed where the removals are not read, a standing state past
`label_removals_max`, or where the scope cannot be read. Such a caller is told the counts
were not made (`counts_withheld`). The decision counts (`cascade`, `decisions`) count only
the decisions whose row the caller is served (`decision_lineage`), and which holds name the
source and how many of the documents the caller reads they keep are still answered.

Each two-worlds case runs two worlds that differ only in a document carrying a removal
entry the caller does not hold. A defect these fail on: a count that tells the world with
the hidden document from the one without it.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import authz, namespace_labels
from server.core import label_scope, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.knowledge.api.models_inspect import CascadeCounts
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    SourceDecisions,
)
from server.knowledge.app import legal_holds, source_access
from server.knowledge.app import sources as app
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain import sources as domain
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.store import documents as documents_store
from server.knowledge.store.document_removals import ListingRecord, RetirementTally
from server.knowledge.store.revocation_queue import Revocation
from server.memory.app import decision_lineage
from server.memory.store import decision_sources
from server.observability import degradations
from server.operations.base import Role
from tests.unit.principals import acting_as
from tests.unit.test_assigned_source import HOME, _assign, _Registry
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_source_turn_counts_labels import (
    ADMIN,
    SOURCE_ID,
    _revocation,
    _revocations,
    _shown,
    _with_turn,
    _Worlds,
)
from tests.unit.test_source_turn_counts_labels import UNHELD as HIDES_A_COPY
from tests.unit.test_source_turn_counts_labels import worlds as worlds  # the fixture

NAME = "design-decks"
SHOWN, HIDDEN = "https://x/1", "https://x/2"
ENTRY = "ops#1:everyone"
AT = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
# The scope of a reader who does not hold ENTRY, which HIDDEN carries; of one where no
# document carries a removal; of one whose removals are not read; and of one who reads
# every row and a label set of the namespace's shadow.
UNHELD = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)})
EVERY = LabelScope(targets=(NS,))
UNREAD = LabelScope(targets=(NS,), summary_unread=True)
SHADOW = shadow_of(NS)
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (7,)}, loaded={SHADOW: frozenset({7})})
# A native source the list no longer holds, whose revocation purge is pending.
GONE = "old-drive"


async def _scope_down(org: str, targets: tuple[str, ...] | None) -> LabelScope:
    raise RuntimeError("label state unavailable")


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

    def served(self, scope: LabelScope, ns: str) -> int:
        """What a count of the documents, or of the decisions mined from them, that `scope`
        serves answers: HIDDEN counts only for a scope that leaves no row out."""
        return 1 + (self.hidden and not scope.leaves_out(ns))

    def purge(self, name: str, source_id: str) -> Revocation:
        """The pending revocation purge of the native source `name`, which counted each
        stored document once: every one removed, and the one hold 1 keeps deferred."""
        return Revocation(
            org=ORG,
            namespace=NS,
            name=name,
            source_id=source_id,
            kind="gdrive",
            homes=(NS,),
            tag=domain.source_tag(name),
            prefix="",
            cause="credential_revoked",
            learned_at=AT,
            due_by=AT,
            removal_cause="credential_revoked",
            removed=self.n,
            purged=self.n - 1,
            deferred=1,
            hold_ids=(1,),
        )


@pytest.fixture
def native(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> _Native:
    """A native Drive source whose stored documents are SHOWN and, in the world with it,
    HIDDEN, which the caller's label condition hides where its scope does not hold ENTRY.
    The caller administers the namespace, and a hold names the source. A revocation purge is
    queued for it and for GONE, a native source the list no longer holds. Every count over
    the namespace's rows (held values, waiting deletions, retirement records, the purges'
    counts) takes each stored document, as its statement does; the held documents and the
    decisions' edges are counted under the caller's scope, the edges by the statements
    `decision_lineage` sends (`decision_sources`), so its scope load runs. The loader notes
    what each scope lets in on the running read, as the real one does
    (`namespace_labels._note_taken`)."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    world = _Native()
    tag = domain.source_tag(NAME)
    source_id = fake.rows[(ORG, NS, NAME)].source_id

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        taken = dataclasses.replace(world.scope, targets=targets)
        namespace_labels._note_taken(taken)
        return taken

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

    async def on_hold(org: str, ns: str, held: Any, scope: LabelScope) -> dict[str, int]:
        world.made.append("documents_on_hold")
        return {tag: world.served(scope, ns)}

    async def deferred(org: str, ns: str) -> dict[str, dict[str, int]]:
        world.made.append("deferred_by_source")
        return {NAME: {"source_removed": world.n}}

    async def summary(org: str, ns: str, **_: Any) -> list[RetirementTally]:
        world.made.append("retirement_summary")
        return [RetirementTally("listing", "store_retired", world.n, AT)]

    async def last(org: str, ns: str, **_: Any) -> ListingRecord:
        world.made.append("last_listing")
        return ListingRecord(AT, "p_1", world.n, "ab" * 32, "", world.n)

    async def cascades(
        org: str, ns: str, names: list[str], *, scope: LabelScope, **_: Any
    ) -> dict[str, dict[str, int]]:
        world.made.append("cascade_by_sources")
        return {name: {"retired": world.served(scope, ns)} for name in names}

    async def cascade(org: str, ns: str, *, scope: LabelScope, **_: Any) -> dict[str, int]:
        world.made.append("cascade_counts")
        return {"retired": world.served(scope, ns)}

    async def live(org: str, ns: str, name: str, *, scope: LabelScope, **_: Any) -> Any:
        world.made.append("source_decisions")
        return world.served(scope, ns), 0

    async def queued(org: str, ns: str, ids: list[str]) -> dict[str, Revocation]:
        return {i: world.purge(NAME, i) for i in ids if i == source_id}

    async def unlisted(org: str, ns: str, *, listed: list[str]) -> list[Revocation]:
        return [world.purge(GONE, "s-stopped")]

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
    monkeypatch.setattr(decision_sources, "cascade_by_sources", cascades)
    monkeypatch.setattr(decision_sources, "cascade_counts", cascade)
    monkeypatch.setattr(decision_sources, "source_decisions", live)
    monkeypatch.setattr(app.revocation_queue, "of_sources", queued)
    monkeypatch.setattr(app.revocation_queue, "pending_in", unlisted)
    return world


def _read() -> tuple[Any, Any]:
    """The namespace's `knowledge.source.list` and the source's `knowledge.source.inspect`."""

    async def read() -> tuple[Any, Any]:
        listed = await app.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=ORG, namespace=NS)
        )
        inspected = await app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=NAME)
        )
        return listed, inspected

    return asyncio.run(read())


def _purged(revocation: Any) -> tuple[Any, ...]:
    """What a revocation purge's block answers of what it counted and of the holds."""
    return (revocation.removed, revocation.purged, revocation.deferred, revocation.hold_ids)


def _counts(listed: Any, inspected: Any) -> tuple[Any, ...]:
    """Every count list and inspect make over the source's stored rows, and the flag that
    says which were not made."""
    entry, retirements = listed.sources[0], inspected.retirements
    [gone] = listed.revoked_sources
    return (
        entry.sync.held_now,
        entry.documents_on_hold,
        entry.deferred_deletions,
        entry.cascade,
        _purged(entry.sync.revocation),
        _purged(gone.revocation),
        inspected.documents_on_hold,
        inspected.deferred_deletions,
        None if retirements is None else [c.count for c in retirements.counts],
        None if retirements is None else retirements.last_listing,
        inspected.cascade,
        inspected.decisions,
        _purged(inspected.sync.revocation),
        (entry.counts_withheld, inspected.counts_withheld),
    )


# What a caller whose scope may hide a row is answered: the held documents and the
# decisions they are served, no other count, and the flag that says so.
WITHHELD = (
    None,
    1,
    None,
    CascadeCounts(retired=1),
    (0, 0, 0, None),
    (0, 0, 0, None),
    1,
    None,
    None,
    None,
    CascadeCounts(retired=1),
    SourceDecisions(unfrozen=1),
    (0, 0, 0, None),
    (True, True),
)
# The reads such a caller's list and inspect make: those counted under its scope.
SCOPED_READS = {"documents_on_hold", "cascade_by_sources", "cascade_counts", "source_decisions"}


@pytest.mark.parametrize("document", ["absent", "hidden"])
def test_under_one_scope_a_hidden_document_changes_no_count_of_a_native_source(
    native: _Native, document: str
) -> None:
    """Fails when a caller whose labels hide a document of the namespace, a namespace admin
    here, is answered a count list or inspect makes over every one of a native source's
    stored rows, or when either reads one for it: each takes the hidden document in its
    world, as does a revocation purge's counts and the holds that defer it, of a listed
    source and of one the list no longer holds. Fails too when the answer does not say
    those counts were not made (`counts_withheld`). The hold that names the source, the held
    documents and decisions the caller is served, and the documents the caller reads are
    still answered."""
    native.hidden = document == "hidden"
    native.scope = UNHELD
    listed, inspected = _read()
    assert _counts(listed, inspected) == WITHHELD
    assert set(native.made) == SCOPED_READS
    for entry in (listed.sources[0], inspected):
        assert (entry.on_hold, entry.hold_ids) == (True, ["H-1"])
    assert [d.source_uri for d in inspected.documents] == [SHOWN]


def test_a_native_source_s_counts_go_to_no_caller_whose_removals_are_not_read(
    native: _Native,
) -> None:
    """Fails when a caller whose scope did not read the namespace's removals (a failed
    read, or more removals than `label_removals_max`, which stands) is answered a count
    over every row of the namespace: any row may carry an entry the caller does not
    hold."""
    native.scope = UNREAD
    assert _counts(*_read()) == WITHHELD
    assert set(native.made) == SCOPED_READS


def test_a_native_source_s_counts_go_to_no_admin_whose_scope_cannot_be_read(
    native: _Native, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a scope read that fails answers a count over the namespace's rows, or
    fails the list of an admin a hold answers instead of withholding them: the counts are
    not made, the answer says so, and `degraded` names the unread scope. The hold that
    names the source is still answered; the held documents it keeps, counted under the
    scope, are not. (Inspect serves the source's documents under the scope, so that read
    still needs it.)"""
    monkeypatch.setattr(label_scope, "_loader", _scope_down)

    async def read() -> tuple[Any, list[str]]:
        degradations.begin()
        listed = await app.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=ORG, namespace=NS)
        )
        return listed, list(degradations.current())

    listed, noted = asyncio.run(read())
    entry, [gone] = listed.sources[0], listed.revoked_sources
    assert (entry.sync.held_now, entry.counts_withheld) == (None, True)
    assert (entry.on_hold, entry.hold_ids) == (True, ["H-1"])
    assert (entry.documents_on_hold, entry.deferred_deletions) == (None, None)
    assert _purged(entry.sync.revocation) == _purged(gone.revocation) == (0, 0, 0, None)
    assert not {"held_counts", "deferred_by_source"} & set(native.made)
    assert any("label_scope_unread" in n for n in noted)


@pytest.mark.parametrize("scope", [UNHELD, EVERY], ids=["labels_may_hide_a_row", "every_row"])
def test_a_reader_shown_a_native_source_s_sync_block_is_told_its_purge_counts_where_served(
    native: _Native, monkeypatch: pytest.MonkeyPatch, scope: LabelScope
) -> None:
    """A reader who is no admin is shown a shared native source's sync block, and, since
    its copies are in no mirror, the purge's counts, but never the holds. Fails when such a
    reader whose labels may hide a row of the namespace is told the counts, which take the
    hidden document, or when one whose scope keeps every row is not."""

    async def no_admin(org: str, ns: str, role: Role = Role.VIEWER, **_: Any) -> bool:
        return role != Role.ADMIN

    monkeypatch.setattr(authz, "row_in_scope", no_admin)
    native.hidden = True
    native.scope = scope
    listed, inspected = _read()
    entry = listed.sources[0]
    served = scope is EVERY
    for revocation in (entry.sync.revocation, inspected.sync.revocation):
        assert _purged(revocation) == ((2, 1, 1, None) if served else (0, 0, 0, None))
    assert (entry.counts_withheld, inspected.counts_withheld) == (
        (None, None) if served else (True, True)
    )
    assert listed.revoked_sources == []


def test_a_native_source_s_counts_go_to_a_caller_served_every_row(native: _Native) -> None:
    """Fails when a caller whose scope keeps every row of the namespace, the hidden
    document's included, is not answered every count, or is told they were not made."""
    native.hidden = True
    native.scope = EVERY
    out, inspected = _read()
    listed, [gone] = out.sources[0], out.revoked_sources
    assert (listed.sync.held_now, listed.documents_on_hold) == (2, 2)
    assert listed.deferred_deletions == {"source_removed": 2}
    assert listed.cascade == CascadeCounts(retired=2)
    for revocation in (listed.sync.revocation, gone.revocation, inspected.sync.revocation):
        assert _purged(revocation) == (2, 1, 1, ["H-1"])
    assert (inspected.documents_on_hold, inspected.deferred_deletions) == (
        2,
        {"source_removed": 2},
    )
    assert inspected.retirements is not None
    assert [c.count for c in inspected.retirements.counts] == [2]
    assert (inspected.cascade.retired, inspected.decisions.unfrozen) == (2, 2)
    assert (listed.counts_withheld, inspected.counts_withheld) == (None, None)
    assert "counts_withheld" not in listed.model_dump()
    assert "counts_withheld" not in inspected.model_dump()
    assert set(native.made) == SCOPED_READS | {
        "deferred_by_source",
        "held_counts",
        "last_listing",
        "retirement_summary",
    }


def test_a_list_with_no_source_reads_no_hold_count(native: _Native, fake: _Store) -> None:
    """Fails when a list that holds no source reads the namespace's deletions waiting on a
    legal hold, or its held documents, for an admin a hold answers whose labels hide a
    document of the namespace: no entry takes them, and the list decides nothing on its
    counts."""
    del fake.rows[(ORG, NS, NAME)]
    native.hidden = True
    native.scope = UNHELD
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert listed.sources == []
    assert not {"deferred_by_source", "documents_on_hold"} & set(native.made)


def test_a_source_list_records_no_set_its_counts_let_in(native: _Native) -> None:
    """Fails when the list's decision on its counts, or a count it makes, notes what the
    caller's scope lets in on the running content read: the decision counts
    (`decision_lineage._counted_scope`), the hold counts and the decision itself serve no
    row of the shadow, so a run that lists the sources would label its later writes with
    the sets the scope admits there (`request_work.uncollected`)."""
    native.scope = READS_A_SET

    async def listed() -> request_work.Served:
        with request_work.collect_served() as served:
            await app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
        return served

    served = asyncio.run(listed())
    assert served.admitted == {}
    assert {"held_counts", "cascade_by_sources", "documents_on_hold"} <= set(native.made)


def _held(read: Callable[[], Awaitable[Any]]) -> bool:
    """Whether one request running `read` holds its store figures back."""
    work = request_work.RequestWork()
    with request_work.bind(work):
        asyncio.run(read())
    return work.store_parts_withheld


def _figures_held_by_the_decision_alone(monkeypatch: pytest.MonkeyPatch, labelled: bool) -> None:
    """An org that may hold a labelled row where `labelled`, no hold, and the decision
    counts stubbed out: those and the hold counts hold the store figures back on their own,
    so what holds them in a source read is its decision on its counts."""

    async def possible(org: str) -> bool:
        return labelled

    async def no_hold(org: str, namespaces: Any) -> dict[str, HeldSet]:
        return {}

    async def cascades(org: str, ns: str, names: list[str]) -> dict[str, Any]:
        return {}

    async def tally(org: str, ns: str, name: str) -> Any:
        return decision_lineage.CascadeTally()

    async def live(org: str, ns: str, name: str) -> Any:
        return decision_lineage.SourceTally()

    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    monkeypatch.setattr(legal_holds, "admin_held_sets", no_hold)
    monkeypatch.setattr(decision_lineage, "cascade_by_sources", cascades)
    monkeypatch.setattr(decision_lineage, "cascade_by_source", tally)
    monkeypatch.setattr(decision_lineage, "source_decisions", live)


@pytest.mark.parametrize("labelled", [True, False], ids=["labelled_org", "unlabelled_org"])
def test_a_source_read_served_every_row_holds_its_store_figures_where_labels_may_be(
    native: _Native, monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """The counts list and inspect make over the namespace read it under its plain filter,
    whose merged granules can hold a labelled shadow's rows. Fails when a caller whose
    scope keeps every row, an admin no hold answers here, has the list's store figures kept
    in an org that may hold a labelled row, or held back in one that holds none. The
    inspect is checked alongside: it also serves the source's documents under the scope
    (`_served_documents`), which hold its figures in such an org on their own."""
    _figures_held_by_the_decision_alone(monkeypatch, labelled)
    listed = _held(
        lambda: app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    inspected = _held(
        lambda: app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=NAME)
        )
    )
    assert (listed, inspected) == (labelled, labelled)
    assert "held_counts" in native.made


@pytest.mark.parametrize("labelled", [True, False], ids=["labelled_org", "unlabelled_org"])
def test_an_assignment_s_inspect_served_every_row_holds_its_store_figures_where_labels_may_be(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """An assignment's inspect serves none of its copies, so the read's decision on its
    counts over the namespace is what holds their figures back. Fails when a namespace
    admin whose scope keeps every row has the figures kept in an org that may hold a
    labelled row, or held back in one that holds none. The namespace mirrors no copy, so
    the read is not private work, which would hide the figures whole."""

    async def unmirrored(org: str, namespaces: list[str]) -> ReadPlan:
        return ReadPlan(org)

    _with_turn(registry)
    worlds.scope = EVERY
    _figures_held_by_the_decision_alone(monkeypatch, labelled)
    monkeypatch.setattr(source_access, "prepare", unmirrored)

    async def inspect() -> Any:
        with acting_as(ADMIN):
            return await app.handle_knowledge_source_inspect(
                KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="notes")
            )

    assert _held(inspect) is labelled


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_under_one_scope_a_hidden_copy_changes_no_held_count_of_an_assignment(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """A source assigned to a worker subject with namespace access stores each copy under
    its upload's label. Fails when a reader whose labels hide a copy is answered `held_now`
    counted over every copy's held values, or when the list reads it for them."""
    _assign()
    worlds.scope = HIDES_A_COPY
    made: list[str] = []

    async def held_counts(org: str, ns: str, names: Any, **_: Any) -> dict[str, int]:
        made.append("held_counts")
        return {"notes": 2 if copy == "hidden" else 1}

    monkeypatch.setattr(app.held_store, "held_counts", held_counts)
    listed, _inspected = _shown(registry)
    assert listed.sync.held_now is None and made == []
    assert listed.counts_withheld is True


def test_an_assignment_s_counts_go_to_no_admin_whose_scope_cannot_be_read(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a scope read that fails fails the list or inspect of a namespace admin
    whom a hold answers, of a source whose copies carry their uploads' labels, instead of
    withholding what the scope decides: the turn's counts and progress, a revocation's
    counts and holds, for the listed source and for one the list no longer shows, and the
    held copies' count. `degraded` names the unread scope."""
    source_id = _with_turn(registry)
    _revocations(
        monkeypatch, _revocation(source_id), _revocation(SOURCE_ID, name="gone", removed=5)
    )

    async def held_sets(org: str, namespaces: Any) -> dict[str, HeldSet]:
        return {ns: HeldSet(sources={"notes": (1,)}, docs={}) for ns in namespaces}

    monkeypatch.setattr(legal_holds, "admin_held_sets", held_sets)
    monkeypatch.setattr(label_scope, "_loader", _scope_down)

    async def read() -> tuple[Any, Any, list[str]]:
        degradations.begin()
        with acting_as(ADMIN):
            listed = await app.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=HOME)
            )
            inspected = await app.handle_knowledge_source_inspect(
                KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="notes")
            )
        return listed, inspected, list(degradations.current())

    listed, inspected, noted = asyncio.run(read())
    entry = listed.sources[0]
    assert (entry.counts_withheld, inspected.counts_withheld) == (True, True)
    assert (entry.on_hold, entry.documents_on_hold, entry.deferred_deletions) == (
        True,
        None,
        None,
    )
    for shown in (entry, inspected):
        sync = shown.sync
        assert (sync.documents_seen, sync.copies, sync.checks_held_total) == (0, 0, 0)
        assert shown.progress.documents_done is None
        revocation = sync.revocation
        assert (revocation.removed, revocation.purged, revocation.hold_ids) == (0, 0, None)
    [unlisted] = listed.revoked_sources
    assert (unlisted.revocation.removed, unlisted.revocation.hold_ids) == (0, None)
    assert any("label_scope_unread" in n for n in noted)
