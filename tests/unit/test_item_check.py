"""The per-item check (`server.knowledge.app.item_check.check`): each item's live mirror
maps to the namespace it mirrors, read as a decision with sequential consistency, a
namespace the request cannot reach admits none of its items, one that cannot be verified
makes the whole answer unverified, the gate is asked about every namespace at once, and
the items left are checked by one read plan, in bounded batches, as a fetch of a mirror's
copy by its address checks it; for a count, by a plan that serves no copy and admits no
copy past its source's recheck age. The plan takes no collection limit: under a clamped
scope, the admitted items of a collection whose limit refuses the caller are answered
apart, as clamped, and a failed read of the limits fails the check. What a disclosure
reads of the items (`sources_of`) reads their documents in statements that each fit one
form field."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz
from server.core import ch, ch_params, label_scope, per_item_scope
from server.core.label_scope import ItemRef, ItemsChecked
from server.knowledge.app import item_check, source_access
from server.knowledge.store import mirrors as mirrors_repo

ORG = "acme"
ENG, OPS = "acl-" + "e" * 24, "acl-" + "f" * 24
E1, E2 = ItemRef(ENG, "https://docs.example.com/e1"), ItemRef(ENG, "https://docs.example.com/e2")
O1 = ItemRef(OPS, "https://docs.example.com/o1")
GONE = ItemRef("acl-" + "0" * 24, "https://docs.example.com/gone")


def admitted(*items: ItemRef) -> ItemsChecked:
    return ItemsChecked(frozenset(items))


class _Plan:
    def __init__(self, admitted: set[ItemRef]) -> None:
        self.admitted, self.batches = admitted, []
        self.failed = self.unread = False
        # Copies search and listing would not show this reader: shared org-wide or by link.
        self.undiscoverable: set[ItemRef] = set()
        self.asked_discoverable: list[Any] = []
        # The items were checked as a count's (`check_left_out`).
        self.left_out = False
        # Copies past their source's recheck age, which only a live recheck serves.
        self.aged: set[ItemRef] = set()

    def discoverable(self, item: Any) -> bool:
        self.asked_discoverable.append(item)
        return ItemRef(item.document["namespace"], item.document["source_uri"]) not in (
            self.undiscoverable
        )

    def past_age(self, item: Any) -> bool:
        return ItemRef(item.document["namespace"], item.document["source_uri"]) in self.aged

    async def check(self, candidates: list[dict[str, Any]], *, chunks: bool = False) -> list[Any]:
        assert chunks is False
        self.batches.append(candidates)
        return [
            SimpleNamespace(document={"namespace": c["namespace"], "source_uri": c["source_uri"]})
            for c in candidates
            if ItemRef(c["namespace"], c["source_uri"]) in self.admitted
        ]

    async def check_left_out(
        self, candidates: list[dict[str, Any]], *, chunks: bool = False
    ) -> list[Any]:
        """`check` of the sources a plan that serves no copy binds (`left_out_sources`)."""
        self.left_out = True
        return await self.check(candidates, chunks=chunks)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    w = SimpleNamespace(
        reach={"eng": True, "ops": False},
        plan=_Plan({E1, E2, O1}),
        prepared=[],
        live=[],
        # How each plan was prepared: its keywords and the per-item scope bound meanwhile.
        modes=[],
        uncounted=False,
    )

    async def owners_of(keys: Any, *, live_only: bool = False) -> dict[tuple[str, str], str]:
        w.live.append(
            (live_only, ch.decision_reads_var.get(), ch.sequential_reads_active(), sorted(keys))
        )
        named = {ENG: "eng", OPS: "ops"}
        return {(o, m): named[m] for o, m in keys if m in named}

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool | None:
        return w.reach[namespace]

    async def prepare(org: str, namespaces: list[str], *, clamps: bool = True, **kw: Any) -> _Plan:
        w.prepared.append(namespaces)
        assert clamps is False  # the check applies the limits itself
        # The check reads under the plan as soon as it is prepared.
        assert kw.pop("read_at_once") is True
        w.modes.append((kw, per_item_scope.current()))
        if w.uncounted:  # a plan for a count that could not be read
            per_item_scope.note_uncounted()
        return w.plan

    monkeypatch.setattr(mirrors_repo, "owners_of", owners_of)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(source_access, "prepare", prepare)
    return w


async def test_only_the_items_of_a_reachable_namespace_are_checked(world: Any) -> None:
    assert await item_check.check(ORG, [O1, E2, E1, GONE, E1]) == admitted(E1, E2)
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
    assert await item_check.check(ORG, [E1, E2]) == admitted(E1)


async def test_an_item_shared_by_link_is_admitted_as_a_fetch_of_its_copy(world: Any) -> None:
    """A copy whose list shares it with the whole org or by link is admitted to every
    reader its entry admits, as a fetch by its address serves it, though search and
    listing would not show it to a reader its list does not name: a row derived from it
    is read by whoever may fetch the copy, its writer among them."""
    world.plan.undiscoverable = {E1}
    assert await item_check.check(ORG, [E1, E2]) == admitted(E1, E2)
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
    assert await item_check.check(ORG, [E1, O1]) == admitted(E1)
    assert sorted(asked) == ["eng", "ops"]


@pytest.mark.parametrize("state", ["failed", "unread"])
async def test_a_plan_that_failed_answers_unverified(world: Any, state: str) -> None:
    setattr(world.plan, state, True)
    assert await item_check.check(ORG, [E1]) is None


async def test_nothing_reachable_checks_nothing(world: Any) -> None:
    world.reach["eng"] = False
    assert await item_check.check(ORG, [E1, O1, GONE]) == admitted()
    assert await item_check.check(ORG, []) == admitted()
    assert world.prepared == []


async def test_the_items_are_checked_in_bounded_batches(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(item_check, "CHECK_BATCH", 2)
    many = [ItemRef(ENG, f"https://docs.example.com/{i}") for i in range(5)]
    world.plan.admitted = set(many)
    assert await item_check.check(ORG, many) == admitted(*many)
    assert [len(b) for b in world.plan.batches] == [2, 2, 1]
    assert world.prepared == [["eng"]]


def _recall(caller_kind: per_item_scope.CallerKind = "other") -> per_item_scope.PerItemScope:
    """A recall read's scope that asks for per-item content: the recall limit clamps it."""
    facts = per_item_scope.RequestFacts(
        op="context.pack", transport="http", caller_kind=caller_kind
    )
    return per_item_scope.resolve(per_item_scope.CensusClass.RECALL, True, facts)


def _limits(monkeypatch: pytest.MonkeyPatch, read: Any) -> None:
    monkeypatch.setattr(source_access.per_item_limits, "limits_for", read)


async def test_an_item_a_limit_refuses_is_answered_apart_as_clamped(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The items of a collection whose limit refuses the caller are admitted by their
    lists all the same, each with the limit's name, so a row the caller wrote that carries
    them is still read and the answer names the limit; an item the list refuses is refused
    whatever the limit."""
    world.reach["ops"] = True
    world.plan.admitted = {E1, O1}
    asked: list[list[str]] = []

    async def limits_for(org: str, collections: Any) -> dict[str, dict[str, str]]:
        asked.append(list(collections))
        refused = {"recall_per_item": "off", "bulk_per_item": "any"}
        return {
            ns: refused if ns == "eng" else {**refused, "recall_per_item": "any"}
            for ns in collections
        }

    _limits(monkeypatch, limits_for)
    with per_item_scope.bound(_recall()):
        got = await item_check.check(ORG, [E1, E2, O1])
    assert got == ItemsChecked(frozenset({O1}), {E1: per_item_scope.RECALL_LIMIT})
    # The limits of the collections whose items the lists admit, read once.
    assert asked == [["eng", "ops"]]


async def test_a_scope_no_limit_clamps_reads_no_limit(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dashboard session takes no clamp: its items are admitted by their lists alone,
    and no limit is read."""

    async def limits_for(org: str, collections: Any) -> Any:
        raise AssertionError("a scope no limit clamps reads no limit")

    _limits(monkeypatch, limits_for)
    with per_item_scope.bound(_recall("dashboard")):
        assert await item_check.check(ORG, [E1, E2]) == admitted(E1, E2)


async def test_a_failed_read_of_the_limits_fails_the_check(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check that could not read the limits raises: `items_admitted` admits none of its
    items and marks the answer the server's."""

    async def limits_for(org: str, collections: Any) -> Any:
        raise RuntimeError("directory unreachable")

    _limits(monkeypatch, limits_for)
    with per_item_scope.bound(_recall()), pytest.raises(RuntimeError):
        await item_check.check(ORG, [E1])


async def test_a_wide_read_of_the_items_documents_is_cut_to_fit_a_field(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when what a disclosure reads of a row's items binds every document address in
    one parameter: past one form field ClickHouse refuses the read, so a row with that
    many items could be neither disclosed nor listed by source. The documents are read in
    statements whose addresses each fit one field, and every item is answered."""
    sid = "5" * 8 + "-0000-4000-8000-" + "0" * 12
    items = [
        ItemRef(ENG, f"https://docs.example.com/{'p' * 80}/{n:05d}#{sid}") for n in range(1_500)
    ]
    sent: list[list[tuple[str, str]]] = []

    class Documents:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append(params["pairs"])
            return [
                {
                    "org": ORG,
                    "namespace": mirror,
                    "source_uri": uri,
                    "tags": [f"source-id:{sid}"],
                    "title": "Page",
                    "superseded_at": None,
                }
                for mirror, uri in params["pairs"]
            ]

    async def active_sources(org: str, namespaces: Any) -> list[dict[str, Any]]:
        return [{"namespace": "eng", "source_id": sid, "name": "wiki"}]

    async def no_controls(org: str, keys: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(item_check.pg, "enabled", lambda: False)
    monkeypatch.setattr(item_check.store, "_default_client", Documents)
    monkeypatch.setattr(item_check.store, "active_sources", active_sources)
    monkeypatch.setattr(item_check.controls_store, "read_controls_across", no_controls)
    found = await item_check.sources_of(ORG, items)
    assert set(found) == set(items)
    assert all(s.source == "wiki" and s.discloses for s in found.values())
    assert len(sent) > 1 and all(ch_params.fits(part) for part in sent)
    assert sorted(p for part in sent for p in part) == sorted(
        (i.mirror, i.source_uri) for i in items
    )


async def test_a_check_for_a_count_serves_no_copy_and_marks_no_read(world: Any) -> None:
    """Under `label_scope.counting_items` (a rendered plan's names), the plan is prepared
    under a scope that serves no item and counts, so it binds the sources it would serve
    without marking the request as one that read a mirror, and the items are checked as
    a count checks them. Fails when a count's check serves the plan, which flags the
    answer and the session of a caller who read nothing."""
    outer = per_item_scope.current()
    with label_scope.counting_items():
        assert await item_check.check(ORG, [E1, E2]) == admitted(E1, E2)
    ((kw, scope),) = world.modes
    assert kw == {"counts_left_out": True} and world.plan.left_out
    assert (scope.items, scope.counts) == (per_item_scope.Items.NONE, True)
    assert per_item_scope.current() is outer
    world.plan.left_out = False
    assert await item_check.check(ORG, [E1]) == admitted(E1)
    assert world.modes[1] == ({}, outer) and not world.plan.left_out


async def test_a_plan_for_a_count_that_could_not_be_read_answers_unverified(world: Any) -> None:
    world.uncounted = True
    with label_scope.counting_items():
        assert await item_check.check(ORG, [E1]) is None
    assert world.plan.batches == []


async def test_a_check_for_a_count_admits_no_copy_past_its_recheck_age(world: Any) -> None:
    """A count asks no source live, so a copy past its source's recheck age, which only a
    live recheck serves, is not admitted; a serving check leaves it to the plan's live
    recheck. Fails when a count admits an item every serving read of it would refuse."""
    world.plan.aged = {E2}
    with label_scope.counting_items():
        assert await item_check.check(ORG, [E1, E2]) == admitted(E1)
    assert await item_check.check(ORG, [E1, E2]) == admitted(E1, E2)
