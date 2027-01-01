"""The counts of a source assigned to a worker subject that its sync turns did not record
follow the caller's labels too. A copy of such a source with namespace access is stored
with its upload's label, which can carry a removal entry: once the entry's rule lapses, a
reader of the namespace who does not hold it is not served the copy. So the counts kept
once for every copy (the mining worker's counts in the sync block and the mining view, with
the day's spend and the discovery state, and the catalogue card's copy counts and spend) go
only to a caller whose scope of the namespace keeps every row, a namespace admin included;
a scope that cannot be read withholds them, noted. A mirrored source's mining counts, an
assignment's or a shared one's, like its turn counts, go to no reader: its copies are each
read by the readers its list admits.

Each case runs two worlds that differ only in a copy the caller cannot read: the stored
counts differ between them, and the answers do not. A defect these fail on: a count, a
spend, a discovery state or a date that tells the world with the hidden copy from the one
without it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import types
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.knowledge.api.models_catalog import CostView, KnowledgeCatalogInput
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import catalog, catalog_fetch, decision_mining, mining_view, served_counts
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import mining
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store import decision_mining as mining_store
from server.observability import degradations
from tests.unit import test_catalog_cards as cards
from tests.unit import test_knowledge_sources as native
from tests.unit.principals import acting_as, principal
from tests.unit.test_assigned_source import HOME, ORG, _assign, _Registry
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_sources import governed as governed  # the fixture
from tests.unit.test_source_mining_switch import _stored_native
from tests.unit.test_source_turn_counts_labels import (
    ADMIN,
    ENTRY,
    EVERY,
    UNHELD,
    VIEWER,
    _shown,
    _Worlds,
)
from tests.unit.test_source_turn_counts_labels import worlds as worlds  # the fixture

MINED_AT = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
# The sync block's mining counts and the mining view's, as a caller shown none reads them.
NO_SYNC_COUNTS = (0, 0, 0, 0, "", "")
NO_VIEW_COUNTS = (True, 0, 0, 0.0, False)


@dataclasses.dataclass
class _Mining:
    """What the mining worker kept of the source and what the day's reads find: its
    counts, its spend today and whether the scan still finds its documents."""

    counts: mining_store.Counts
    spent: float
    discovering: bool


def _mined(hidden: bool) -> _Mining:
    """The mining worker's figures in a world with the hidden copy (`hidden`), which it
    counted, mined and spent on, and found last, or in one without it."""
    return _Mining(
        counts=mining_store.Counts(
            pending=3 + hidden,
            mined=5 + hidden,
            failed=1,
            queued=1,
            reason="budget",
            last_mined_at=MINED_AT.replace(hour=12 + hidden),
        ),
        spent=0.5 + 0.25 * hidden,
        discovering=hidden,
    )


def _mining_on(monkeypatch: pytest.MonkeyPatch, source_id: str, held: _Mining) -> None:
    """Mining switched on for every source of the page, read once every live process runs
    the mining worker, with `held` as what the worker kept of `source_id`."""
    real = source_ops.instances.fleet_at_cached

    async def fleet(migration: int) -> bool:
        if migration == mining.DECISION_MINING_MIGRATION:
            return True
        return await real(migration)

    async def options(org: str, ns: str, found: Any, views: Any, *, op: str) -> dict[str, str]:
        return {s.name: json.dumps({"mine_decisions": True}) for s in found}

    async def kept(org: str, srcs: Any) -> dict[str, mining_store.Counts]:
        return {s.source_id: held.counts for s in srcs if s.source_id == source_id}

    async def spend(org: str, sources: Any, day: Any, **_: Any) -> dict[str, float]:
        return {sid: held.spent for _ns, sid in sources if sid == source_id}

    async def backfilling(org: str, ids: Any) -> set[str]:
        return {source_id} & set(ids) if held.discovering else set()

    monkeypatch.setattr(source_ops.instances, "fleet_at_cached", fleet)
    monkeypatch.setattr(source_ops, "_mining_options", options)
    monkeypatch.setattr(decision_mining, "kept_counts", kept)
    monkeypatch.setattr(mining_view.mining_spend, "for_day", spend)
    monkeypatch.setattr(decision_mining, "backfilling", backfilling)


def _mining_shown(entry: Any) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    """The sync block's mining counts and the mining view's of a list entry or an
    inspect answer."""
    sync, view = entry.sync, entry.mining
    return (
        (
            sync.pending_extract,
            sync.mining_queued,
            sync.extracted,
            sync.unextracted,
            sync.last_extracted_at,
            sync.extract_error,
        ),
        (view.mine_decisions, view.queued, view.pending, view.spent_today_usd, view.discovering),
    )


@pytest.mark.parametrize("caller", [VIEWER, ADMIN], ids=["reader", "namespace_admin"])
@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
def test_the_mining_counts_go_only_to_a_reader_every_copy_is_served(
    registry: _Registry,
    worlds: _Worlds,
    monkeypatch: pytest.MonkeyPatch,
    hidden: bool,
    caller: Any,
) -> None:
    """Fails when list or inspect answers a reader whose labels may hide a copy, a
    namespace admin included, the documents the mining worker counted, mined or queued,
    when it last mined, why one waits, the day's spend or whether the scan still finds the
    documents: the worker kept each once, over every copy."""
    source_id = _assign().source_id
    _mining_on(monkeypatch, source_id, _mined(False))
    worlds.enter(hidden)
    for entry in _shown(registry, caller):
        counts, view = _mining_shown(entry)
        if hidden:
            assert (counts, view) == (NO_SYNC_COUNTS, NO_VIEW_COUNTS)
        else:
            assert counts == (3, 1, 5, 1, MINED_AT.isoformat(), "budget")
            assert view == (True, 1, 2, 0.5, False)
        assert entry.mining.counts_withheld is hidden
        assert ("counts_withheld" in entry.mining.model_dump(mode="json")) is hidden
        # What the admin set is every reader's in both worlds.
        assert (entry.mine_decisions, entry.mining.daily_budget_usd) == (True, 25.0)


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_under_one_scope_a_hidden_copy_changes_no_mining_answer(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """The property itself: under a scope that may hide a copy, the worker's figures of a
    world with that copy (one more pending and mined, more spent, still discovering) and of
    one without it answer the same."""
    source_id = _assign().source_id
    _mining_on(monkeypatch, source_id, _mined(copy == "hidden"))
    worlds.scope = UNHELD
    entries = [entry for caller in (VIEWER, ADMIN) for entry in _shown(registry, caller)]
    assert [_mining_shown(entry) for entry in entries] == [(NO_SYNC_COUNTS, NO_VIEW_COUNTS)] * 4
    assert all(entry.mining.counts_withheld for entry in entries)


def test_a_mirrored_assignments_mining_counts_go_to_no_reader(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when list or inspect answers a reader, or a namespace admin, a mirrored
    assignment's mining counts: its copies are each read by the readers its list admits,
    so its turn counts go to no reader, and neither do these."""
    source_id = _assign().source_id
    row = registry.rows["notes"]
    registry.rows["notes"] = dataclasses.replace(row, access=domain.MIRRORED_ACCESS)
    _mining_on(monkeypatch, source_id, _mined(False))
    worlds.scope = EVERY
    for caller in (VIEWER, ADMIN):
        for entry in _shown(registry, caller):
            assert _mining_shown(entry) == (NO_SYNC_COUNTS, NO_VIEW_COUNTS)
            assert entry.mining.counts_withheld is True


@pytest.mark.usefixtures("governed")
@pytest.mark.parametrize("access", [domain.MIRRORED_ACCESS, domain.OBSERVED_ACCESS])
def test_a_mirrored_shared_sources_mining_counts_go_to_no_reader(
    fake: native._Store, monkeypatch: pytest.MonkeyPatch, access: str
) -> None:
    """Fails when list or inspect answers a reader, or a namespace admin, the mining
    counts of a source holding a shared credential whose copies are in the mirror,
    mirrored or observed: every reader is shown its sync block and none its turn counts,
    since its copies are each read by the readers its list admits, and the worker kept
    these once, over every copy."""
    src = dataclasses.replace(_stored_native(), access=access)
    fake.rows[(native.ORG, native.NS, src.name)] = src
    _mining_on(monkeypatch, src.source_id, _mined(False))
    callers = [
        principal("viewer", org=native.ORG, subject="sa:reader", namespaces=(native.NS,)),
        principal("admin", org=native.ORG, subject="user:ns-admin", namespaces=(native.NS,)),
    ]

    async def read() -> list[Any]:
        out: list[Any] = []
        for caller in callers:
            with acting_as(caller):
                listed = await source_ops.handle_knowledge_source_list(
                    KnowledgeSourceListInput(org=native.ORG, namespace=native.NS)
                )
                out += [e for e in listed.sources if e.name == src.name]
                out.append(
                    await source_ops.handle_knowledge_source_inspect(
                        KnowledgeSourceInspectInput(
                            org=native.ORG, namespace=native.NS, name=src.name
                        )
                    )
                )
        return out

    entries = asyncio.run(read())
    assert len(entries) == 4
    for entry in entries:
        assert entry.sync is not None and entry.mining is not None
        assert _mining_shown(entry) == (NO_SYNC_COUNTS, NO_VIEW_COUNTS)
        assert entry.mining.counts_withheld is True


def _scope_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    """The counts decision's label scope fails to load; the reads' own scopes still
    answer."""

    async def unread(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the label state did not answer")

    monkeypatch.setattr(
        served_counts,
        "label_scope",
        types.SimpleNamespace(scope=unread, keeps_every_row=label_scope.keeps_every_row),
    )


def _unread_notes(notes: list[str]) -> list[str]:
    """The ops `degraded` names `label_scope_unread` for, sorted."""
    return sorted(n.split(":")[0] for n in notes if "label_scope_unread" in n)


@pytest.mark.parametrize("caller", [VIEWER, ADMIN], ids=["reader", "namespace_admin"])
def test_an_unread_label_scope_withholds_the_mining_counts_and_is_noted(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, caller: Any
) -> None:
    """Fails when list or inspect fails, or answers the mining worker's counts, spend or
    discovery state, where the caller's label scope cannot be read: the counts decision
    withholds them, marks the view `counts_withheld` and notes `label_scope_unread`."""
    source_id = _assign().source_id
    _mining_on(monkeypatch, source_id, _mined(True))
    worlds.scope = EVERY
    _scope_unread(monkeypatch)

    async def noted() -> tuple[list[Any], list[str]]:
        degradations.begin()
        with acting_as(caller):
            listed = await source_ops.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=HOME)
            )
            inspected = await source_ops.handle_knowledge_source_inspect(
                KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="notes")
            )
        return [listed.sources[0], inspected], degradations.current()

    entries, notes = asyncio.run(noted())
    for entry in entries:
        assert _mining_shown(entry) == (NO_SYNC_COUNTS, NO_VIEW_COUNTS)
        assert entry.mining.counts_withheld is True
    assert _unread_notes(notes) == ["knowledge.source.inspect", "knowledge.source.list"]


def _assigned(namespace: str, name: str) -> KnowledgeSource:
    config = AssignedSourceConfig(
        version=1,
        reader="sitemap",
        ref=f"{name}-1",
        generation=1,
        profile_digest="ab" * 32,
        selection="listed",
        changed_since=False,
        max_documents=100,
        paused=False,
    )
    return encode_assigned_source(
        org=cards.ORG,
        namespace=namespace,
        name=name,
        source_id="44444444-2222-4333-8444-555555555555",
        worker_subject="sa:worker",
        registrant="sa:control",
        access=NAMESPACE_ACCESS,
        config=config,
        items=(AssignedItem(id="site"),),
    )


def _scoped(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> list[tuple[str, ...] | None]:
    """A label scope loader that answers `scope` over the targets asked; the targets of
    each load."""
    loads: list[tuple[str, ...] | None] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        loads.append(targets)
        unheld = {t: e for t, e in scope.unheld.items() if t in (targets or ())}
        return dataclasses.replace(scope, targets=targets, unheld=unheld)

    monkeypatch.setattr(label_scope, "_loader", load)
    return loads


# The catalogue's two scopes: one that may hide a copy of the namespace, one that hides none.
HIDES = LabelScope(targets=(cards.NS,), unheld={cards.NS: (ENTRY,)})
HIDES_NONE = LabelScope(targets=(cards.NS,))


def _catalogue(monkeypatch: pytest.MonkeyPatch, documents: int) -> cards._World:
    """The catalogue's world with a source assigned with namespace access beside the chat
    source, whose last count found `documents` copies, each counted on its card alone."""
    worker = _assigned(cards.NS, "docs")
    stats = [
        *cards._stats(),
        cards._row(worker, "item", cards.NS, item_key="item:site", item_name="Site"),
        cards._count(worker, cards.NS, "", documents),
        cards._clocks(worker, cards.NS),
    ]
    return cards._World({cards.NS: [cards.SHARED, worker]}, stats).install(monkeypatch)


@pytest.mark.parametrize("copy", ["absent", "hidden"])
def test_a_catalogue_card_counts_no_copy_where_one_may_be_hidden(
    monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """Fails when the catalogue card of an assigned source answers a reader whose labels
    may hide one of its copies the count its last refresh kept of every copy, 1 in one
    world and 2 in the other, rather than none, said withheld, on the wire and in the card
    a `catalog://` read renders. A reader whose scope hides none is answered the count, and
    a source whose copies carry no label is counted for either."""
    stored = 2 if copy == "hidden" else 1
    _catalogue(monkeypatch, stored)
    _scoped(monkeypatch, HIDES)
    out = cards._ask()
    card = cards._card(out, "docs")
    assert (card.documents, [i.documents for i in card.items]) == (None, [None])
    assert card.documents_withheld is True
    assert "- Documents: withheld" in catalog_fetch.render_card(card).splitlines()
    chat = cards._card(out, "chat")
    assert (chat.documents, chat.documents_withheld) == (12, False)
    assert "- Documents: 12" in catalog_fetch.render_card(chat).splitlines()
    # The marker is on the wire only where it is set.
    assert "documents_withheld" in card.model_dump(mode="json")
    assert "documents_withheld" not in chat.model_dump(mode="json")
    _scoped(monkeypatch, HIDES_NONE)
    card = cards._card(cards._ask(), "docs")
    assert (card.documents, card.documents_withheld) == (stored, False)
    assert "documents_withheld" not in card.model_dump(mode="json")
    assert f"- Documents: {stored}" in catalog_fetch.render_card(card).splitlines()


@pytest.mark.parametrize("copy", ["absent", "hidden"])
@pytest.mark.parametrize("fields", [["cost_30d"], ["items", "cost_30d"]], ids=["spend", "both"])
def test_a_catalogue_card_shows_no_spend_where_a_copy_may_be_hidden(
    monkeypatch: pytest.MonkeyPatch, copy: str, fields: list[str]
) -> None:
    """Fails when a namespace admin's catalogue card of an assigned source, whose ledger
    rows cover every copy, answers an admin whose labels may hide one of its copies the
    30-day spend, 0.3 in one world and 0.4 in the other, rather than null with
    `documents_withheld`, asked alone or with the items. An admin whose scope hides none
    is answered the spend, and a source whose copies carry no label is for either."""
    world = _catalogue(monkeypatch, 1)
    world.admin = {cards.NS}
    docs = _assigned(cards.NS, "docs").source_id
    world.costs = {
        docs: (0.3 + 0.1 * (copy == "hidden"), 0.05),
        cards.SHARED.source_id: (0.2, 0.0),
    }
    _scoped(monkeypatch, HIDES)
    out = cards._ask(fields=fields)
    card = cards._card(out, "docs")
    assert (card.cost_30d, card.documents_withheld) == (None, True)
    assert cards._card(out, "chat").cost_30d == CostView(
        embedding_usd=0.2, extraction_usd=0.0, includes_mirrors=True
    )
    _scoped(monkeypatch, HIDES_NONE)
    card = cards._card(cards._ask(fields=fields), "docs")
    assert card.cost_30d == CostView(
        embedding_usd=0.3 + 0.1 * (copy == "hidden"), extraction_usd=0.05, includes_mirrors=True
    )
    assert card.documents_withheld is False


def test_an_unread_label_scope_withholds_the_catalogue_cards_counts_and_is_noted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the catalogue fails, or answers an assigned source's count or an admin
    its spend, where the caller's label scope cannot be read: the card says them withheld
    and the answer notes `label_scope_unread`; the chat source's card is counted."""
    world = _catalogue(monkeypatch, 1)
    world.admin = {cards.NS}
    world.costs = {_assigned(cards.NS, "docs").source_id: (0.3, 0.05)}
    _scope_unread(monkeypatch)

    async def noted() -> tuple[Any, list[str]]:
        degradations.begin()
        out = await catalog.handle_catalog(
            KnowledgeCatalogInput(org=cards.ORG, namespace=cards.NS, fields=["items", "cost_30d"])
        )
        return out, degradations.current()

    out, notes = asyncio.run(noted())
    card = cards._card(out, "docs")
    assert (card.documents, card.cost_30d, card.documents_withheld) == (None, None, True)
    assert cards._card(out, "chat").documents == 12
    assert _unread_notes(notes) == ["knowledge.catalog"]


def test_a_catalogue_that_counts_no_copy_reads_no_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a catalogue request whose `fields` leave the items and the spend out, so
    that it counts no copy, reads the caller's label scope for an assigned source's card:
    it has no count to withhold. Nor does a reader's request for the spend, which only a
    namespace admin is shown."""
    _catalogue(monkeypatch, 1)
    loads = _scoped(monkeypatch, HIDES)
    card = cards._card(cards._ask(fields=["mode"]), "docs")
    assert (card.documents, card.documents_withheld, loads) == (None, False, [])
    card = cards._card(cards._ask(fields=["cost_30d"]), "docs")
    assert (card.cost_30d, card.documents_withheld, loads) == (None, False, [])


def test_a_catalogue_without_an_assigned_source_reads_no_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cards._World({cards.NS: [cards.SHARED]}, cards._stats()).install(monkeypatch)
    loads = _scoped(monkeypatch, HIDES)
    card = cards._card(cards._ask(), "chat")
    assert (card.documents, card.documents_withheld, loads) == (12, False, [])


def test_overlaps_never_name_an_assigned_source() -> None:
    """An overlap is counted after a turn of a source of a kind that reports a tenant,
    against the tenant's central registrations, each a source holding its own shared
    credential. An assigned source is of no such kind and holds a worker subject's
    credential, so it is counted on neither side."""
    from server.knowledge.app import source_covering

    src = _assigned(cards.NS, "docs")
    assert not source_covering.central(src)
    assert src.kind not in source_covering.TENANT_KINDS
