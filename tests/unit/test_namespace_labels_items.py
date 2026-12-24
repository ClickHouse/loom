"""Which label sets that carry items a request reads (`namespace_labels._with_shadows`,
`item_sets`, `items_admitted`): a set whose entries the request holds is read when its
item set loads whole and every item's list admits the request; the check runs once per
distinct item per request, also by tasks that build scopes at once, and never for a set
the entries refuse, a set a purge retired or under a `none` ceiling; an unverified answer
(marked the server's), a failed check, no check and a set past the request's item bound
admit nothing, and a set past the bound is not loaded."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, context, fail_closed, namespace_labels, reach
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, _OrgState
from server.core import label_scope
from server.core.label_scope import RETIRED_ITEM, ItemRef, LabelScope
from server.operations.base import Role

ORG = "acme"
SHADOW = "c~derived"
M = "acl-" + "a" * 24
A, B, C, D = (ItemRef(M, f"https://docs.example.com/{n}") for n in "abcd")
# 21 and 22 carry items and share B, 23 carries items its entries refuse, 24 none.
SETS = (
    ShadowSet(21, ("r1#0",), 101, 2),
    ShadowSet(22, ("r1#0",), 102, 2),
    ShadowSet(23, ("r2#0",), 103, 1),
    ShadowSet(24, ("r1#0",)),
)
ITEMS = {101: (A, B), 102: (B, C), 103: (D,)}


class _Check:
    def __init__(self) -> None:
        self.admits: set[ItemRef] | None = {A, B, C, D}
        self.asked: list[list[ItemRef]] = []
        self.lets_in: list[bool] = []
        self.fail = False

    async def __call__(self, org: str, items: Sequence[ItemRef]) -> frozenset[ItemRef] | None:
        self.asked.append(list(items))
        self.lets_in.append(label_scope.lets_in_per_item())
        await asyncio.sleep(0)  # a read: another task of the request runs meanwhile
        if self.fail:
            raise RuntimeError("source unreachable")
        return None if self.admits is None else frozenset(self.admits) & frozenset(items)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    check = _Check()
    w = SimpleNamespace(
        check=check, items=dict(ITEMS), loads=[], counted=[], capped=[], bound=None, unverified=0
    )

    def note_answered_unverified() -> None:
        w.unverified += 1

    async def shadow_sets(org: str, shadows: Any) -> dict[str, Any]:
        return {s: SETS if s == SHADOW else () for s in shadows}

    async def read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        w.loads.append(list(ids))
        await asyncio.sleep(0)
        return [(i, item.mirror, item.source_uri) for i in ids for item in w.items.get(i, ())]

    async def claims_reach(auth: Any, org: str, name: str, role: Any = None) -> bool:
        return name == "r1"

    async def state(org: str) -> _OrgState:
        return _OrgState(
            facts={}, labelled=frozenset(), incarnations={}, default_labels={}, working=frozenset()
        )

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    async def audience_allows(org: str, names: Any, audience: Any) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    monkeypatch.setattr(namespace_labels, "_state", state)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(authz, "claims_reach", claims_reach)
    monkeypatch.setattr(reach, "current", lambda: w.bound)
    monkeypatch.setattr(reach, "audience_allows", audience_allows)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: SimpleNamespace())
    monkeypatch.setattr(label_scope, "_item_check", check)
    monkeypatch.setattr(fail_closed, "note_answered_unverified", note_answered_unverified)
    monkeypatch.setattr(
        namespace_labels.metrics,
        "count_label_per_item_checks",
        lambda result, n: w.counted.append((result, n)),
    )
    monkeypatch.setattr(
        namespace_labels.metrics, "count_label_per_item_check_capped", w.capped.append
    )
    namespace_labels.items_memo.set(None)
    return w


async def _read() -> LabelScope:
    return await namespace_labels._with_shadows(ORG, LabelScope(targets=("c",)))


async def test_a_set_whose_every_item_is_admitted_is_read(world: Any) -> None:
    scope = await _read()
    assert scope.shadows == {SHADOW: (21, 22, 24)}
    assert scope.per_item == {SHADOW: frozenset({21, 22})}
    # One check for the distinct items of the sets the entries admit: B once, D never.
    assert world.check.asked == [[A, B, C]]
    # The check's own reads let in no row that carries items, so they never load items.
    assert world.check.lets_in == [False]
    assert world.loads == [[101, 102]]
    assert world.counted == [("admitted", 3), ("refused", 0)]


async def test_a_request_checks_and_loads_an_item_once(world: Any) -> None:
    await _read()
    scope = await _read()
    assert scope.shadows == {SHADOW: (21, 22, 24)}
    assert world.check.asked == [[A, B, C]] and world.loads == [[101, 102]]
    # A new request checks again.
    namespace_labels.items_memo.set(None)
    await _read()
    assert len(world.check.asked) == 2


async def test_the_tasks_of_one_request_share_its_memo(world: Any) -> None:
    """Binding the principal sets the memo before a read fans out to tasks: two tasks of
    one request that build scopes at once, each load and check yielding to the other,
    load and check each item once."""
    reader = AuthInfo(
        subject="p", org=ORG, namespaces=("c",), roles=(Role.VIEWER,), is_service_account=False
    )
    context.set_current_auth(reader)
    try:
        await asyncio.gather(_read(), _read())
    finally:
        context.set_current_auth(None)
    assert world.check.asked == [[A, B, C]] and world.loads == [[101, 102]]
    assert namespace_labels.items_memo.get() is None


async def test_one_refused_item_refuses_every_set_that_carries_it(world: Any) -> None:
    world.check.admits = {A, C}
    scope = await _read()
    assert scope.shadows == {SHADOW: (24,)} and scope.per_item == {}
    assert world.counted == [("admitted", 2), ("refused", 1)]


async def test_a_set_that_loads_short_is_refused_unchecked(world: Any) -> None:
    world.items[102] = (B,)  # an erasure took C
    scope = await _read()
    assert scope.shadows == {SHADOW: (21, 24)} and scope.per_item == {SHADOW: frozenset({21})}
    assert world.check.asked == [[A, B]]


async def test_a_set_a_purge_retired_is_refused_unchecked(world: Any) -> None:
    """A whole purge of C retired 102: it loads as many rows as it counts, the marker in
    place of C, and is never read again, whatever is written at C's address since."""
    world.items[102] = (RETIRED_ITEM, B)
    scope = await _read()
    assert scope.shadows == {SHADOW: (21, 24)} and scope.per_item == {SHADOW: frozenset({21})}
    assert world.check.asked == [[A, B]]


@pytest.mark.parametrize("how", ["unverified", "failed", "none installed"])
async def test_an_answer_no_check_verified_admits_no_item(
    world: Any, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    if how == "unverified":
        world.check.admits = None
    elif how == "failed":
        world.check.fail = True
    else:
        monkeypatch.setattr(label_scope, "_item_check", None)
    scope = await _read()
    assert scope.shadows == {SHADOW: (24,)} and scope.per_item == {}
    assert world.counted == [("unverified", 3)]
    # The rows it hides are the server's answer, not the reader's refusal.
    assert world.unverified == 1


async def test_past_the_item_bound_the_remaining_sets_are_refused_and_counted(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(label_scope, "LABEL_ITEMS_CHECKED_MAX", 2)
    scope = await _read()
    assert scope.shadows == {SHADOW: (21, 24)} and scope.per_item == {SHADOW: frozenset({21})}
    assert world.check.asked == [[A, B]] and world.capped == [1]
    # The set past the bound is not loaded either: its count says it does not fit.
    assert world.loads == [[101]] and world.unverified == 0


async def test_a_set_loaded_earlier_in_the_request_counts_only_its_unchecked_items(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(label_scope, "LABEL_ITEMS_CHECKED_MAX", 4)
    await _read()
    # Three items checked leave room for one: both sets, already loaded and checked, fit.
    scope = await _read()
    assert scope.per_item == {SHADOW: frozenset({21, 22})} and world.capped == []
    assert world.loads == [[101, 102]] and world.check.asked == [[A, B, C]]


async def test_under_a_none_ceiling_no_item_is_loaded_or_checked(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_removals(*_: Any) -> tuple[()]:
        return ()

    monkeypatch.setattr(namespace_labels.grant_cache, "org_value", no_removals)
    namespace_labels.scope_memo.set(None)
    with label_scope.per_item_ceiling("none"):
        scope = await namespace_labels.request_scope(ORG, ("c",))
        assert await namespace_labels.request_scope(ORG, ("c",)) is scope
    assert scope.shadows == {SHADOW: (24,)} and scope.per_item == {}
    assert world.loads == [] and world.check.asked == []
    # A read outside the ceiling in the same request builds its own scope, and checks.
    scope = await namespace_labels.request_scope(ORG, ("c",))
    assert scope.per_item == {SHADOW: frozenset({21, 22})}
    assert world.check.asked == [[A, B, C]]


async def test_an_unread_item_set_serves_no_row_that_carries_items(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        raise ConnectionError("replica down")

    monkeypatch.setattr(namespace_labels, "_read_item_sets", down)
    scope = await _read()
    assert scope.shadows == {SHADOW: (24,)} and world.check.asked == []


async def test_a_set_that_carries_items_is_never_withheld(world: Any) -> None:
    world.bound = SimpleNamespace(narrowed=True, audience=SimpleNamespace(kind="group"))
    scope = await _read()
    # The audience reads none of the entries: the caller's plain set is withheld, and no
    # set that carries items is, whatever the caller reads.
    assert scope.shadows == {} and scope.withhold == {SHADOW: (24,)}
    assert world.check.asked == []


async def test_items_admitted_answers_from_the_requests_memo(world: Any) -> None:
    assert await namespace_labels.items_admitted(ORG, [A, B]) == frozenset({A, B})
    world.check.admits = set()
    assert await namespace_labels.items_admitted(ORG, [B, C]) == frozenset({B})
    assert world.check.asked == [[A, B], [C]]


async def test_the_item_sets_load_once_per_request(world: Any) -> None:
    assert await namespace_labels.item_sets(ORG, [102, 101, 0]) == {101: (A, B), 102: (B, C)}
    assert await namespace_labels.item_sets(ORG, [101, 103]) == {101: (A, B), 103: (D,)}
    assert world.loads == [[101, 102], [103]]
    assert await namespace_labels.item_sets(ORG, [999]) == {999: ()}
