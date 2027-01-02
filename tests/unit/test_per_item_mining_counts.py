"""The mining counts of a per-item source go to no caller, as its turn counts do. A source
whose copies are in its namespace's mirror, an assignment with mirrored access or a source
holding a shared credential, mirrored or observed, has each copy read by the people its own
list admits, and the mining worker counts its documents once, over every copy: the sync
block's mining counts and the mining view's documents waiting and queued, the day's spend
and the discovery state are answered 0, '' and false to every caller, a namespace admin
included, and the request reads none of them. A source whose counts every reader may see
still shows them to a caller whose labels hide no document.

Each case runs two worlds that differ only in an item the caller is not admitted to: the
worker's figures differ between them, and the answers do not. A defect these fail on: a
count, a spend, a discovery state or a date that tells the world with the hidden item from
the one without it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import decision_mining, mining_view
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import mining
from server.knowledge.domain import sources as domain
from server.knowledge.store import decision_mining as mining_store
from tests.unit import test_knowledge_sources as native
from tests.unit.principals import acting_as, principal
from tests.unit.test_assigned_source import _assign, _Registry
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_sources import governed as governed  # the fixture
from tests.unit.test_source_mining_switch import _stored_native
from tests.unit.test_source_turn_counts_labels import ADMIN, EVERY, VIEWER, _shown, _Worlds
from tests.unit.test_source_turn_counts_labels import worlds as worlds  # the fixture

MINED_AT = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
# The sync block's mining counts and the mining view's, as a caller shown none reads them.
NO_SYNC_COUNTS = (0, 0, 0, 0, "", "")
NO_VIEW_COUNTS = (True, 0, 0, 0.0, False)
# The same, as a caller shown the worker's figures of the world without the hidden item.
SYNC_COUNTS = (3, 1, 5, 1, MINED_AT.isoformat(), "budget")
VIEW_COUNTS = (True, 1, 2, 0.5, False)


@dataclasses.dataclass
class _Mining:
    """What the mining worker kept of the source and what the day's reads find: its
    counts, its spend today and whether the scan still finds its documents."""

    counts: mining_store.Counts
    spent: float
    discovering: bool


def _mined(hidden: bool) -> _Mining:
    """The mining worker's figures in a world with an item the caller is not admitted to
    (`hidden`), whose document it counted, mined and spent on, and found last, or in one
    without it."""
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


def _mining_on(monkeypatch: pytest.MonkeyPatch, source_id: str, held: _Mining) -> list[str]:
    """Mining switched on for every source of the page, read once every live process runs
    the mining worker, with `held` as what the worker kept of `source_id`; the reads of
    its figures, each named."""
    real = source_ops.instances.fleet_at_cached
    reads: list[str] = []

    async def fleet(migration: int) -> bool:
        if migration == mining.DECISION_MINING_MIGRATION:
            return True
        return await real(migration)

    async def options(org: str, ns: str, found: Any, views: Any, *, op: str) -> dict[str, str]:
        return {s.name: json.dumps({"mine_decisions": True}) for s in found}

    async def kept(org: str, srcs: Any) -> dict[str, mining_store.Counts]:
        reads.extend("counts" for s in srcs if s.source_id == source_id)
        return {s.source_id: held.counts for s in srcs if s.source_id == source_id}

    async def spend(org: str, sources: Any, day: Any, **_: Any) -> dict[str, float]:
        reads.extend("spend" for _ns, sid in sources if sid == source_id)
        return {sid: held.spent for _ns, sid in sources if sid == source_id}

    async def backfilling(org: str, ids: Any) -> set[str]:
        reads.extend("discovery" for sid in ids if sid == source_id)
        return {source_id} & set(ids) if held.discovering else set()

    monkeypatch.setattr(source_ops.instances, "fleet_at_cached", fleet)
    monkeypatch.setattr(source_ops, "_mining_options", options)
    monkeypatch.setattr(decision_mining, "kept_counts", kept)
    monkeypatch.setattr(mining_view.mining_spend, "for_day", spend)
    monkeypatch.setattr(decision_mining, "backfilling", backfilling)
    return reads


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


@pytest.mark.parametrize("hidden", [False, True], ids=["no_hidden_item", "hidden_item"])
def test_a_mirrored_assignments_mining_counts_go_to_no_caller(
    registry: _Registry, worlds: _Worlds, monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """Fails when list or inspect answers a reader, or a namespace admin, a mirrored
    assignment's mining counts, spend or discovery state, or reads them: its copies are
    each read by the readers its list admits, so its turn counts go to no caller, and
    neither do these. No label hides anything here, so the entry carries no
    `counts_withheld`."""
    source_id = _assign().source_id
    row = registry.rows["notes"]
    registry.rows["notes"] = dataclasses.replace(row, access=domain.MIRRORED_ACCESS)
    reads = _mining_on(monkeypatch, source_id, _mined(hidden))
    worlds.scope = EVERY
    for caller in (VIEWER, ADMIN):
        for entry in _shown(registry, caller):
            assert _mining_shown(entry) == (NO_SYNC_COUNTS, NO_VIEW_COUNTS)
            assert entry.counts_withheld is None
    assert reads == []


def _native_entries(src: Any) -> list[Any]:
    """The source's list entry and inspect answer, as a reader and a namespace admin of
    the native store's namespace read them."""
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

    return asyncio.run(read())


@pytest.mark.usefixtures("governed")
@pytest.mark.parametrize("hidden", [False, True], ids=["no_hidden_item", "hidden_item"])
@pytest.mark.parametrize("access", [domain.MIRRORED_ACCESS, domain.OBSERVED_ACCESS])
def test_a_per_item_sources_mining_counts_go_to_no_caller(
    fake: native._Store, monkeypatch: pytest.MonkeyPatch, access: str, hidden: bool
) -> None:
    """Fails when list or inspect answers a reader, or a namespace admin, the mining
    counts, spend or discovery state of a source holding a shared credential whose copies
    are in the mirror, mirrored or observed, or reads them: every reader is shown its sync
    block and none its turn counts, since its copies are each read by the readers its list
    admits, and the worker kept these once, over every copy."""
    src = dataclasses.replace(_stored_native(), access=access)
    fake.rows[(native.ORG, native.NS, src.name)] = src
    reads = _mining_on(monkeypatch, src.source_id, _mined(hidden))
    entries = _native_entries(src)
    assert len(entries) == 4
    for entry in entries:
        assert entry.sync is not None and entry.mining is not None
        assert _mining_shown(entry) == (NO_SYNC_COUNTS, NO_VIEW_COUNTS)
        assert entry.counts_withheld is None
    assert reads == []


@pytest.mark.usefixtures("governed")
def test_a_namespace_sources_mining_counts_still_go_to_a_caller_shown_its_turn_counts(
    fake: native._Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the per-item rule withholds the mining counts of a source shown to every
    reader of its namespace from a caller whose labels hide no document there: they go
    where its turn counts go."""
    src = _stored_native()
    assert src.access == domain.NAMESPACE_ACCESS
    fake.rows[(native.ORG, native.NS, src.name)] = src
    _mining_on(monkeypatch, src.source_id, _mined(False))
    for entry in _native_entries(src):
        assert _mining_shown(entry) == (SYNC_COUNTS, VIEW_COUNTS)
        assert entry.counts_withheld is None
