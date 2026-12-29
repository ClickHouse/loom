"""A dry run offers a Who reads path only once every live process stores it.

`collection_wide_ack.ready_paths` leaves out an offer whose write waits for a fleet mark
until `machines.fleet_at` holds it: on add, `mirrored` until LIST_ORIGIN_MIGRATION and
`observed` until OBSERVED_MIGRATION; on an assignment's preview, `mirrored` until
ACCESS_LISTS_MIGRATION. Mirror readiness does not stand in for them.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.knowledge.app import collection_wide_ack as cwa
from server.knowledge.domain import sources as domain
from server.knowledge.domain.kinds import PathOffer
from server.knowledge.domain.sources import KnowledgeSource

LIST_ORIGIN = cwa.ADD_PATH_GATES[domain.MIRRORED_ACCESS]
OBSERVED = cwa.ADD_PATH_GATES[domain.OBSERVED_ACCESS]


@dataclass
class _Fleet:
    """The migrations the fleet runs, and each one a read asked for."""

    held: set[int] = field(default_factory=set)
    asked: list[int] = field(default_factory=list)

    def add(self, migration: int) -> None:
        self.held.add(migration)


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Fleet]:
    state = _Fleet()

    async def fleet_at(_ch: Any, migration: int) -> bool:
        state.asked.append(migration)
        return migration in state.held

    async def serving() -> bool:
        return True

    monkeypatch.setattr(cwa.machines, "fleet_at", fleet_at)
    monkeypatch.setattr(cwa.mirror_readiness, "serving", serving)
    monkeypatch.setattr(cwa, "get_client", lambda: object())
    yield state


def _source(kind: str, **fields: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme",
        namespace="docs",
        name="wiki",
        kind=kind,
        source_id="s-1",
        config={},
        items=[{"type": "folder", "id": "f1", "name": "Team"}],
        **{"credential_mode": "shared", **fields},
    )


def _access(offers: list[PathOffer]) -> list[str]:
    return [o.access for o in offers]


async def test_mirrored_waits_for_the_list_origin_gate(fleet: _Fleet) -> None:
    src = _source("gdrive")
    assert _access(await cwa.add_paths(src)) == ["namespace"]
    fleet.add(LIST_ORIGIN)
    assert _access(await cwa.add_paths(src)) == ["namespace", "mirrored"]


@dataclass(frozen=True)
class _Spec:
    capabilities: dict[str, str]

    def permission_paths(self, src: KnowledgeSource, *, mirrors_on: bool) -> tuple[PathOffer, ...]:
        assert mirrors_on
        return (PathOffer("namespace", needs_ack=True), PathOffer("observed", needs_ack=False))


async def test_observed_waits_for_its_gate_and_namespace_stays(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cwa.kinds, "spec", lambda kind: _Spec({"document_permissions": "N"}))
    src = _source("wiki")
    offers = await cwa.add_paths(src)
    assert [(o.access, o.needs_ack) for o in offers] == [("namespace", True)]
    fleet.add(OBSERVED)
    assert _access(await cwa.add_paths(src)) == ["namespace", "observed"]


async def test_a_worker_preview_waits_for_the_access_lists_gate(fleet: _Fleet) -> None:
    row = _source("mcp", credential_mode="worker", worker_subject="sa:acme:reader")
    assert _access(await cwa.assign_paths(row, by_card=False, mirrors_on=True)) == ["namespace"]
    fleet.add(domain.ACCESS_LISTS_MIGRATION)
    assert _access(await cwa.assign_paths(row, by_card=False, mirrors_on=True)) == [
        "namespace",
        "mirrored",
    ]
    assert _access(await cwa.assign_paths(row, by_card=False, mirrors_on=False)) == ["namespace"]


async def test_one_fleet_read_per_gated_migration(fleet: _Fleet) -> None:
    offers = [
        PathOffer("namespace", needs_ack=True),
        PathOffer("mirrored", needs_ack=False),
        PathOffer("mirrored", needs_ack=False, word="document_permissions"),
    ]
    assert _access(await cwa.ready_paths(offers, cwa.ADD_PATH_GATES)) == ["namespace"]
    assert fleet.asked == [LIST_ORIGIN]


async def test_a_worker_declaring_per_item_rights_needs_the_acknowledgement(
    fleet: _Fleet,
) -> None:
    row = _source(
        "mcp",
        credential_mode="worker",
        worker_subject="sa:acme:reader",
        upstream_rights={"value": "per_item"},
    )
    offers = await cwa.assign_paths(row, by_card=False, mirrors_on=False)
    assert [(o.access, o.needs_ack) for o in offers] == [("namespace", True)]
