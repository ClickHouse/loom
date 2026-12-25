"""The per-item check (`server.knowledge.app.item_check.check`): each item's live mirror
maps to the namespace it mirrors, read as a decision with sequential consistency, a
namespace the request cannot reach admits none of its items, one that cannot be verified
makes the whole answer unverified, the gate is asked about every namespace at once, and
the items left are checked by one read plan, in bounded batches, as a fetch of a mirror's
copy by its address checks it."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz
from server.core import ch
from server.core.label_scope import ItemRef
from server.knowledge.app import item_check, source_access
from server.knowledge.store import mirrors as mirrors_repo

ORG = "acme"
ENG, OPS = "acl-" + "e" * 24, "acl-" + "f" * 24
E1, E2 = ItemRef(ENG, "https://docs.example.com/e1"), ItemRef(ENG, "https://docs.example.com/e2")
O1 = ItemRef(OPS, "https://docs.example.com/o1")
GONE = ItemRef("acl-" + "0" * 24, "https://docs.example.com/gone")


class _Plan:
    def __init__(self, admitted: set[ItemRef]) -> None:
        self.admitted, self.batches = admitted, []
        self.failed = self.unread = False
        # Copies search and listing would not show this reader: shared org-wide or by link.
        self.undiscoverable: set[ItemRef] = set()
        self.asked_discoverable: list[Any] = []

    def discoverable(self, item: Any) -> bool:
        self.asked_discoverable.append(item)
        return ItemRef(item.document["namespace"], item.document["source_uri"]) not in (
            self.undiscoverable
        )

    async def check(self, candidates: list[dict[str, Any]], *, chunks: bool = False) -> list[Any]:
        assert chunks is False
        self.batches.append(candidates)
        return [
            SimpleNamespace(document={"namespace": c["namespace"], "source_uri": c["source_uri"]})
            for c in candidates
            if ItemRef(c["namespace"], c["source_uri"]) in self.admitted
        ]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    w = SimpleNamespace(
        reach={"eng": True, "ops": False}, plan=_Plan({E1, E2, O1}), prepared=[], live=[]
    )

    async def owners_of(keys: Any, *, live_only: bool = False) -> dict[tuple[str, str], str]:
        w.live.append(
            (live_only, ch.decision_reads_var.get(), ch.sequential_reads_active(), sorted(keys))
        )
        named = {ENG: "eng", OPS: "ops"}
        return {(o, m): named[m] for o, m in keys if m in named}

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool | None:
        return w.reach[namespace]

    async def prepare(org: str, namespaces: list[str], **_: Any) -> _Plan:
        w.prepared.append(namespaces)
        return w.plan

    monkeypatch.setattr(mirrors_repo, "owners_of", owners_of)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(source_access, "prepare", prepare)
    return w


async def test_only_the_items_of_a_reachable_namespace_are_checked(world: Any) -> None:
    assert await item_check.check(ORG, [O1, E2, E1, GONE, E1]) == frozenset({E1, E2})
    assert world.prepared == [["eng"]]
    # Each mirror once, its live namespace read as a decision, with sequential consistency.
    assert world.live == [(True, True, True, [(ORG, GONE.mirror), (ORG, ENG), (ORG, OPS)])]
    ((batch,),) = [world.plan.batches]
    assert [(c["namespace"], c["source_uri"], c["revision"]) for c in batch] == [
        (ENG, E2.source_uri, 0),
        (ENG, E1.source_uri, 0),
    ]


async def test_an_item_its_list_refuses_is_not_admitted(world: Any) -> None:
    world.plan.admitted = {E1}
    assert await item_check.check(ORG, [E1, E2]) == frozenset({E1})


async def test_an_item_shared_by_link_is_admitted_as_a_fetch_of_its_copy(world: Any) -> None:
    """A copy whose list shares it with the whole org or by link is admitted to every
    reader its entry admits, as a fetch by its address serves it, though search and
    listing would not show it to a reader its list does not name: a row derived from it
    is read by whoever may fetch the copy, its writer among them."""
    world.plan.undiscoverable = {E1}
    assert await item_check.check(ORG, [E1, E2]) == frozenset({E1, E2})
    assert world.plan.asked_discoverable == []


@pytest.mark.parametrize("unverified", ["eng", "ops"])
async def test_a_reach_that_cannot_be_verified_answers_unverified(
    world: Any, unverified: str
) -> None:
    world.reach[unverified] = None
    assert await item_check.check(ORG, [E1, O1]) is None
    assert world.prepared == []


async def test_the_gate_is_asked_about_every_namespace_at_once(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loader holds the request's item lock across the check, so the request's other
    scope builds wait on it: each namespace's reach is asked beside the others."""
    asked: list[str] = []
    both = asyncio.Event()

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool | None:
        asked.append(namespace)
        if len(asked) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), timeout=5)
        return world.reach[namespace]

    monkeypatch.setattr(authz, "row_reach", row_reach)
    assert await item_check.check(ORG, [E1, O1]) == frozenset({E1})
    assert sorted(asked) == ["eng", "ops"]


@pytest.mark.parametrize("state", ["failed", "unread"])
async def test_a_plan_that_failed_answers_unverified(world: Any, state: str) -> None:
    setattr(world.plan, state, True)
    assert await item_check.check(ORG, [E1]) is None


async def test_nothing_reachable_checks_nothing(world: Any) -> None:
    world.reach["eng"] = False
    assert await item_check.check(ORG, [E1, O1, GONE]) == frozenset()
    assert await item_check.check(ORG, []) == frozenset()
    assert world.prepared == []


async def test_the_items_are_checked_in_bounded_batches(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(item_check, "CHECK_BATCH", 2)
    many = [ItemRef(ENG, f"https://docs.example.com/{i}") for i in range(5)]
    world.plan.admitted = set(many)
    assert await item_check.check(ORG, many) == frozenset(many)
    assert [len(b) for b in world.plan.batches] == [2, 2, 1]
    assert world.prepared == [["eng"]]
