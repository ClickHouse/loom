"""Which label sets that carry items a request reads (`namespace_labels._with_shadows`,
`item_sets`, `items_admitted`): a set whose entries the request holds is read when its
item set loads whole and every item's list admits the request, a set of items alone with
no gate asked; the check runs once per distinct item per request, also by tasks that
build scopes at once, a read with no request memo keeps none past itself, and the check
never runs for a set the entries refuse, a set a purge retired or under a `none` ceiling;
a set whose lists admit the request and an item of which a collection limit refuses it is
read on the reader's own rows alone, bound to the request's writer, and a read that takes
such a scope names no per-item count; an unverified answer (marked the server's), a failed
check, no check and a set past the request's item bound admit nothing, and a set past the
bound is not loaded. The bound counts the item rows a request loaded, once a load
succeeds, and a set that does not fit refuses itself alone; a shadow lets in at most
`SHADOW_IDS_BOUND_MAX` sets that carry items, and the item sets load in parts that each
fit a form field, or as bigints from Postgres."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, context, fail_closed, namespace_labels
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, ShadowSets, _OrgState
from server.core import ch, ch_params, label_scope, per_item_scope, pg, request_work, set_ids
from server.core.label_scope import (
    RETIRED_ITEM,
    ItemRef,
    ItemsChecked,
    LabelScope,
    Primitives,
    Removal,
)
from server.core.per_item_scope import BULK_LIMIT, Items, PerItemScope, Rows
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
        # Of those, the items a collection limit refuses the request.
        self.clamps: set[ItemRef] = set()
        self.asked: list[list[ItemRef]] = []
        self.lets_in: list[bool] = []
        # Whether each check ran for a count that serves no item (`label_scope.counts_items`).
        self.counting: list[bool] = []
        self.fail = False

    async def __call__(self, org: str, items: Sequence[ItemRef]) -> ItemsChecked | None:
        self.asked.append(list(items))
        self.lets_in.append(label_scope.lets_in_per_item())
        self.counting.append(label_scope.counts_items())
        await asyncio.sleep(0)  # a read: another task of the request runs meanwhile
        if self.fail:
            raise RuntimeError("source unreachable")
        if self.admits is None:
            return None
        listed = frozenset(self.admits) & frozenset(items)
        return ItemsChecked(listed - self.clamps, listed & self.clamps)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    check = _Check()
    w = SimpleNamespace(
        check=check, items=dict(ITEMS), loads=[], counted=[], capped=[], unverified=0
    )
    # The principal the request is bound to, which its item memo belongs to.
    principal = SimpleNamespace()

    def note_answered_unverified() -> None:
        w.unverified += 1

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {s: ShadowSets(SETS if s == SHADOW else ()) for s in shadows}

    async def read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        w.loads.append(list(ids))
        await asyncio.sleep(0)
        return [(i, item.mirror, item.source_uri) for i in ids for item in w.items.get(i, ())]

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        return name == "r1"

    async def state(org: str) -> _OrgState:
        return _OrgState(settings={}, labelled=frozenset())

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    monkeypatch.setattr(namespace_labels, "_state", state)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: principal)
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
    # The request's memo, as binding its principal sets it.
    namespace_labels.items_memo.set((principal, namespace_labels.ItemMemo()))
    w.principal = principal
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
    namespace_labels.items_memo.set((world.principal, namespace_labels.ItemMemo()))
    await _read()
    assert len(world.check.asked) == 2


async def test_a_check_under_another_per_item_scope_is_not_answered_by_the_requests(
    world: Any,
) -> None:
    """A snapshot checks its caller's items under a scope no collection limit clamps, which
    its request does not serve: neither scope's answers stand for the other's, and each
    holds for the rest of the request."""
    unclamped = PerItemScope(Items.ADMITTED, Rows.ADMITTED)
    clamped = PerItemScope(Items.ADMITTED, Rows.ADMITTED, clamp=frozenset({BULK_LIMIT}))
    with per_item_scope.bound(clamped):
        await _read()
    with per_item_scope.bound(unclamped):
        await _read()
        await _read()
    assert world.check.asked == [[A, B, C], [A, B, C]]


async def test_a_read_with_no_request_memo_keeps_nothing_past_itself(world: Any) -> None:
    """A principal bound without `set_current_auth` (a probe that runs as a viewer) has no
    request memo: each read loads and checks again, and leaves no memo behind."""
    namespace_labels.items_memo.set(None)
    await _read()
    await _read()
    assert namespace_labels.items_memo.get() is None
    assert world.loads == [[101, 102], [101, 102]]
    assert world.check.asked == [[A, B, C], [A, B, C]]


async def test_the_tasks_of_one_request_share_its_memo(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Binding the principal sets the memo before a read fans out to tasks: two tasks of
    one request that build scopes at once, each load and check yielding to the other,
    load and check each item once."""
    reader = AuthInfo(
        subject="p", org=ORG, namespaces=("c",), roles=(Role.VIEWER,), is_service_account=False
    )
    monkeypatch.setattr("server.auth.context.current_auth", lambda: reader)
    context.set_current_auth(reader)
    try:
        await asyncio.gather(_read(), _read())
    finally:
        context.set_current_auth(None)
    assert world.check.asked == [[A, B, C]] and world.loads == [[101, 102]]
    assert namespace_labels.items_memo.get() is None


# A profile render's request under `own`: it serves no document.
OWN = PerItemScope(Items.NONE, Rows.OWN, own_actor="process:sa:w", counts=True)


async def test_a_read_that_names_the_sets_its_rows_carry_checks_those_alone(world: Any) -> None:
    """A render that checks the items of the sets its sections carry: 22, which no
    section carries, is neither loaded nor checked nor read, so C is never asked about."""
    with per_item_scope.bound(OWN), per_item_scope.checking_rows(frozenset({(SHADOW, 21)})):
        scope = await _read()
    assert scope.shadows == {SHADOW: (21, 24)} and scope.per_item == {SHADOW: frozenset({21})}
    assert world.check.asked == [[A, B]] and world.loads == [[101]]


def test_a_scope_that_checks_rows_alone_notes_no_set_that_carries_items() -> None:
    """Fails when a scope loaded to check the items of a read's rows notes the sets that
    carry them as ones the request may have served: a row of the reply noted without its
    set would record their items though the read served none of their rows."""
    scope = LabelScope(
        targets=("c",),
        shadows={SHADOW: (21, 24)},
        per_item={SHADOW: frozenset({21})},
        own_only={SHADOW: frozenset({22})},
        own_actor="process:sa:w",
    )
    with request_work.collect_served() as served:
        with per_item_scope.bound(OWN), per_item_scope.checking_rows():
            namespace_labels._note_taken(scope)
    assert served.admitted == {SHADOW: {24}}
    with request_work.collect_served() as served:
        with per_item_scope.bound(OWN):
            namespace_labels._note_taken(scope)
    assert served.admitted == {SHADOW: {21, 22, 24}}


async def test_one_refused_item_refuses_every_set_that_carries_it(world: Any) -> None:
    world.check.admits = {A, C}
    scope = await _read()
    assert scope.shadows == {SHADOW: (24,)} and scope.per_item == {}
    assert world.counted == [("admitted", 2), ("refused", 1)]


def _recall(own_actor: str) -> per_item_scope.PerItemScope:
    """A recall read's scope that asks for per-item content, for the writer `own_actor`."""
    facts = per_item_scope.RequestFacts(op="context.pack", transport="http", own_actor=own_actor)
    return per_item_scope.resolve(per_item_scope.CensusClass.RECALL, True, facts)


async def test_a_set_a_limit_refuses_is_read_on_the_readers_own_rows_alone(world: Any) -> None:
    """C's list admits the request and its collection's limit refuses it: 22, which
    carries B and C, is read only on the rows the request's writer wrote, and is no set
    any row of the shadow is read under. 21 is read as before."""
    world.check.clamps = {C}
    with per_item_scope.bound(_recall("process:sa:w")):
        scope = await _read()
        # The item the limit refuses is refused to any other row.
        assert await namespace_labels.items_admitted(ORG, [B, C]) == frozenset({B})
    assert scope.shadows == {SHADOW: (21, 24)} and scope.per_item == {SHADOW: frozenset({21})}
    assert scope.own_only == {SHADOW: frozenset({22})} and scope.own_actor == "process:sa:w"
    assert world.counted == [("admitted", 2), ("refused", 1)]


def test_a_read_of_a_set_read_on_the_readers_own_rows_names_no_count() -> None:
    """Fails when the per-item entry answers an exact count beside a set whose other rows
    a limit leaves out, which no read counts; a scope without one leaves the count whole."""
    plain = LabelScope(targets=("c",))
    clamped = LabelScope(
        targets=("c",), own_only={SHADOW: frozenset({22})}, own_actor="process:sa:w"
    )
    with per_item_scope.bound(_recall("process:sa:w")):
        per_item_scope.note_left_out()
        namespace_labels._note_taken(plain)
        entry = per_item_scope.applied_entry()
        assert entry is not None and entry.left_out == 0
        namespace_labels._note_taken(clamped)
        entry = per_item_scope.applied_entry()
        assert entry is not None and entry.left_out is None


async def test_a_set_an_item_list_refuses_is_read_on_no_row(world: Any) -> None:
    """A limit exempts the reader's own rows, never a list: 22 carries C, which the
    limit refuses, and B, which the list refuses, so no row of it is read."""
    world.check.admits = {A, C}
    world.check.clamps = {C}
    with per_item_scope.bound(_recall("process:sa:w")):
        scope = await _read()
    assert scope.shadows == {SHADOW: (24,)} and scope.per_item == {}
    assert scope.own_only == {} and scope.own_actor == ""


async def test_a_set_of_items_alone_is_read_by_whom_every_item_admits(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A label of items alone, with no namespace or person entry, is stored in a shadow as
    any other label is: when it is the shadow's only set, its items are checked and the
    gate is asked about no namespace."""
    world.items[105] = (D,)

    async def only_items(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {s: ShadowSets((ShadowSet(25, (), 105, 1),) if s == SHADOW else ()) for s in shadows}

    async def no_gate(*_: Any) -> Any:
        raise AssertionError("no namespace to ask about")

    monkeypatch.setattr(namespace_labels, "shadow_sets", only_items)
    monkeypatch.setattr(namespace_labels, "_admission", no_gate)
    scope = await _read()
    assert scope.shadows == {SHADOW: (25,)} and scope.per_item == {SHADOW: frozenset({25})}
    assert world.check.asked == [[D]] and world.loads == [[105]]
    # The next request, which D's list no longer admits, reads none of it.
    namespace_labels.items_memo.set((world.principal, namespace_labels.ItemMemo()))
    world.check.admits = {A, B, C}
    assert (await _read()).shadows == {}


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
    monkeypatch.setattr(label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", 2)
    scope = await _read()
    assert scope.shadows == {SHADOW: (21, 24)} and scope.per_item == {SHADOW: frozenset({21})}
    assert world.check.asked == [[A, B]] and world.capped == [1]
    # The set past the bound is not loaded either: its count says it does not fit.
    assert world.loads == [[101]] and world.unverified == 0


async def test_a_set_loaded_earlier_in_the_request_costs_nothing_more(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", 4)
    await _read()
    # Four item rows loaded leave no room: both sets, already loaded and checked, fit.
    scope = await _read()
    assert scope.per_item == {SHADOW: frozenset({21, 22})} and world.capped == []
    assert world.loads == [[101, 102]] and world.check.asked == [[A, B, C]]


async def test_the_bound_counts_the_item_rows_a_request_loaded(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two sets of four item rows hold three distinct items: a later set of one item does
    not fit the bound of four, though the request checked only three items."""
    monkeypatch.setattr(label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", 4)
    await _read()
    world.items[104] = (D,)
    later = [ShadowSet(25, ("r1#0",), 104, 1), ShadowSet(26, ("r3#0",), 104, 1)]
    assert await namespace_labels._readable_item_sets(ORG, later) == namespace_labels.ItemSetsRead()
    # Both label sets that carry the refused item set are counted.
    assert world.capped == [2]
    assert world.loads == [[101, 102]] and world.check.asked == [[A, B, C]]


async def test_a_set_that_does_not_fit_refuses_itself_alone(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With two of four item rows loaded, a set of three does not fit and is refused, and
    the sets after it are still read: one the request loaded costs nothing more, and one
    of a single item fits what is left."""
    monkeypatch.setattr(label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", 4)
    first = ShadowSet(21, ("r1#0",), 101, 2)
    assert (await namespace_labels._readable_item_sets(ORG, [first])).read == {101}
    world.items[104] = (A, C, D)
    big, small = ShadowSet(25, ("r1#0",), 104, 3), ShadowSet(26, ("r1#0",), 103, 1)
    read = await namespace_labels._readable_item_sets(ORG, [big, first, small])
    assert read.read == frozenset({101, 103})
    assert world.capped == [1] and world.loads == [[101], [103]]
    assert world.check.asked == [[A, B], [D]]


async def test_a_load_that_fails_charges_nothing_to_the_bound(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed load refuses its sets and leaves the bound as it was, so a later scope of
    the request loads them within it."""
    monkeypatch.setattr(label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", 4)
    read_item_sets = namespace_labels._read_item_sets

    async def down(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        raise ConnectionError("replica down")

    monkeypatch.setattr(namespace_labels, "_read_item_sets", down)
    assert (await _read()).per_item == {}
    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    assert (await _read()).per_item == {SHADOW: frozenset({21, 22})}
    assert world.capped == [] and world.loads == [[101, 102]]


async def test_a_shadow_lets_in_its_first_sets_that_carry_items_up_to_the_id_bound(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shadow's read binds its checked sets beside the subquery past the id bound, so
    past that many sets that carry items the rest are refused unchecked and counted."""
    monkeypatch.setattr(label_scope, "SHADOW_IDS_BOUND_MAX", 1)
    scope = await _read()
    assert scope.shadows == {SHADOW: (21, 24)} and scope.per_item == {SHADOW: frozenset({21})}
    assert world.capped == [1] and world.loads == [[101]] and world.check.asked == [[A, B]]


async def test_a_scope_with_no_set_that_carries_items_waits_on_no_other_check(
    world: Any,
) -> None:
    """Another task of the request holds the memo's lock across its load and check: a
    scope with nothing to load answers at once."""
    async with namespace_labels._memo().lock:
        plain = [ShadowSet(24, ("r1#0",))]
        read = namespace_labels._readable_item_sets(ORG, plain)
        assert await asyncio.wait_for(read, timeout=5) == namespace_labels.ItemSetsRead()
    assert world.loads == [] and world.check.asked == []


async def test_under_a_none_ceiling_no_item_is_loaded_or_checked(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_removals(*_: Any) -> tuple[()]:
        return ()

    monkeypatch.setattr(namespace_labels.grant_cache, "org_value", no_removals)
    namespace_labels.scope_memo.set(None)
    with label_scope.per_item_ceiling(Rows.NONE):
        scope = await namespace_labels.request_scope(ORG, ("c",))
        assert await namespace_labels.request_scope(ORG, ("c",)) is scope
    assert scope.shadows == {SHADOW: (24,)} and scope.per_item == {}
    assert world.loads == [] and world.check.asked == []
    # A read outside the ceiling in the same request builds its own scope, and checks.
    scope = await namespace_labels.request_scope(ORG, ("c",))
    assert scope.per_item == {SHADOW: frozenset({21, 22})}
    assert world.check.asked == [[A, B, C]]


_FACTS = per_item_scope.RequestFacts(op="memory.instructions_plan", transport="http")


def _removals(monkeypatch: pytest.MonkeyPatch, removals: tuple[Removal, ...] | None) -> None:
    """The org's removal entries as the request reads them; None: they could not be read."""

    async def read(org: str) -> tuple[Removal, ...] | None:
        return removals

    monkeypatch.setattr(namespace_labels, "_removals", read)


async def test_scope_with_items_answers_under_a_none_ceiling_and_notes_no_read(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A surface that reads under a `none` ceiling counts, for its caller alone, the rows
    it left out: the sets every item's list admits the caller to, none noted on the read.
    The items' lists are read for the caller although the op serves no per-item content (an
    instructions plan), as a count that serves none reads them; a read that serves rows
    checks the items again, by no count's answer."""
    _removals(monkeypatch, ())
    noted: list[Any] = []
    monkeypatch.setattr(namespace_labels.request_work, "note_admitted", lambda *a: noted.append(a))
    rendered = per_item_scope.resolve(per_item_scope.CensusClass.RENDERED, None, _FACTS)
    with label_scope.per_item_ceiling(Rows.NONE), per_item_scope.bound(rendered):
        found = await namespace_labels.scope_with_items(ORG, ["d", "c", "c~derived"])
        assert per_item_scope.current() is rendered and not label_scope.counts_items()
    assert (found.targets, found.per_item) == (("c", "d"), {SHADOW: frozenset({21, 22})})
    assert (found.unheld, found.summary_unread) == ({}, False)
    assert world.check.asked == [[A, B, C]] and noted == []
    assert world.check.counting == [True]
    assert (await _read()).per_item == {SHADOW: frozenset({21, 22})}
    assert world.check.asked == [[A, B, C]] * 2 and world.check.counting == [True, False]
    # One item a list refuses refuses each set that carries it.
    namespace_labels.items_memo.set((world.principal, namespace_labels.ItemMemo()))
    world.check.admits = {A, C, D}
    with label_scope.per_item_ceiling(Rows.NONE):
        assert (await namespace_labels.scope_with_items(ORG, ["c"])).per_item == {}


async def test_scope_with_items_checks_only_the_sets_a_counts_rows_carry(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A count that read its rows first names the sets they carry: only those sets' items
    are loaded and checked. Fails when the count loads and checks every set the shadow
    holds, whatever its rows carry."""
    _removals(monkeypatch, ())
    with label_scope.per_item_ceiling(Rows.NONE):
        found = await namespace_labels.scope_with_items(ORG, ["c"], sets=frozenset({(SHADOW, 22)}))
    assert found.per_item == {SHADOW: frozenset({22})}
    assert world.loads == [[102]] and world.check.asked == [[B, C]]
    assert per_item_scope.current().checked_sets is None


async def test_sets_with_items_names_each_shadows_sets_that_carry_items(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loaded sets that carry items, whatever the request holds and with no item read;
    none for a request with no caller, and no read for no target."""
    read: list[list[str]] = []

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        read.append(list(shadows))
        return {s: ShadowSets(SETS if s == SHADOW else SETS[3:]) for s in shadows}

    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    found = await namespace_labels.sets_with_items(ORG, ["c", "d", "c~derived"])
    assert found == {SHADOW: frozenset({21, 22, 23})}
    assert read == [[SHADOW, "d~derived"]] and world.check.asked == []
    monkeypatch.setattr("server.auth.context.current_auth", lambda: None)
    assert await namespace_labels.sets_with_items(ORG, ["c"]) == {}
    assert len(read) == 1


async def test_scope_with_items_carries_the_removal_part_of_the_request(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows its sets pick are left out as a read leaves them out: one that carries a
    lapsed removal the caller does not hold, and, while the removals are unread, one that
    carries an entry the caller does not hold. Fails when the scope holds the sets without
    the request's removal part, so a count names rows the caller may not read."""
    lapsed = Removal("c", "s", 0, "default_label")  # `c`'s default label left `s`
    _removals(monkeypatch, (lapsed,))

    async def primitives(org: str, names: Any) -> Primitives:
        return Primitives(default_label={"c": ()})

    async def gate_reads(auth: Any, org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(namespace_labels, "_gate_reads", gate_reads)
    with label_scope.per_item_ceiling(Rows.NONE):
        found = await namespace_labels.scope_with_items(ORG, ["c"])
    assert found.unheld == {"c": (lapsed.entry,)}
    assert found.per_item == {SHADOW: frozenset({21, 22})}
    _removals(monkeypatch, None)
    with label_scope.per_item_ceiling(Rows.NONE):
        found = await namespace_labels.scope_with_items(ORG, ["c"])
    assert (found.summary_unread, found.allowed) == (True, frozenset({"r1#0"}))
    assert found.per_item == {SHADOW: frozenset({21, 22})}


async def test_scope_with_items_lets_in_no_set_with_no_caller_no_set_that_carries_items_or_unread_state(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _removals(monkeypatch, ())
    monkeypatch.setattr("server.auth.context.current_auth", lambda: None)
    assert (await namespace_labels.scope_with_items(ORG, ["c"])).per_item == {}
    monkeypatch.setattr("server.auth.context.current_auth", lambda: world.principal)
    asked: list[str] = []

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        asked.append(name)
        return True

    async def plain(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {s: ShadowSets(SETS[3:]) for s in shadows}

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_labels, "shadow_sets", plain)
    # Sets with no item: none is judged, so no gate is asked.
    assert (await namespace_labels.scope_with_items(ORG, ["c"])).per_item == {}
    assert asked == []

    async def down(*_: Any) -> Any:
        raise ConnectionError("replica down")

    monkeypatch.setattr(namespace_labels, "shadow_sets", down)
    assert (await namespace_labels.scope_with_items(ORG, ["c"])).per_item == {}
    monkeypatch.setattr(namespace_labels, "_removals", down)
    assert (await namespace_labels.scope_with_items(ORG, ["c"])).per_item == {}
    assert world.check.asked == [] and world.loads == []


async def test_an_unread_item_set_serves_no_row_that_carries_items(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        raise ConnectionError("replica down")

    monkeypatch.setattr(namespace_labels, "_read_item_sets", down)
    scope = await _read()
    assert scope.shadows == {SHADOW: (24,)} and world.check.asked == []


async def test_items_admitted_answers_from_the_requests_memo(world: Any) -> None:
    assert await namespace_labels.items_admitted(ORG, [A, B]) == frozenset({A, B})
    world.check.admits = set()
    assert await namespace_labels.items_admitted(ORG, [B, C]) == frozenset({B})
    assert world.check.asked == [[A, B], [C]]


async def test_a_writes_check_of_its_items_counts_as_no_read(world: Any) -> None:
    """Fails when a write's check of the items it draws on counts per-item checks or marks
    the answer unverified, as a read that hides rows does, or keeps an answer it could not
    verify, so a read of the same items later in the request is served from it uncounted."""
    world.check.admits = None
    assert await namespace_labels.items_admitted(ORG, [A], read=False) == frozenset()
    assert (world.counted, world.unverified) == ([], 0)
    world.check.admits = {A, B}
    assert await namespace_labels.items_admitted(ORG, [A, B], read=False) == frozenset({A, B})
    assert world.counted == []
    # A read later in the request takes the write's verified answer.
    assert await namespace_labels.items_admitted(ORG, [A, B]) == frozenset({A, B})
    assert world.check.asked == [[A], [A, B]]


async def test_the_item_sets_load_once_per_request(world: Any) -> None:
    assert await namespace_labels.item_sets(ORG, [102, 101, 0]) == {101: (A, B), 102: (B, C)}
    assert await namespace_labels.item_sets(ORG, [101, 103]) == {101: (A, B), 103: (D,)}
    assert world.loads == [[101, 102], [103]]
    assert await namespace_labels.item_sets(ORG, [999]) == {999: ()}


async def test_the_item_sets_load_in_parts_that_each_fit_a_form_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = [2**64 - 1 - i for i in range(7_000)]
    reads: list[dict[str, Any]] = []

    class _Client:
        async def query_all(
            self, sql: str, params: dict[str, Any], settings: Any = None
        ) -> list[dict[str, Any]]:
            reads.append(params)
            return [{"item_set_id": i, "items": [(A.mirror, A.source_uri)]} for i in params["ids"]]

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(ch, "get_client", _Client)
    namespace_labels.items_memo.set(None)
    loaded = await namespace_labels.item_sets(ORG, ids)
    assert loaded == {i: (A,) for i in ids}
    assert len(reads) > 1 and all(ch_params.fits(r["ids"]) for r in reads)
    assert [i for r in reads for i in r["ids"]] == sorted(ids)


async def test_the_postgres_loader_binds_and_reads_the_ids_as_bigints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority an unsigned id above 2**63 is bound as the bigint of the
    same 64 bits and read back unsigned, for the label sets and the item sets."""
    label, items = 2**63 + 5, 2**64 - 3
    shadow = "pg-items~derived"
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        if "FROM loom.label_item_sets" in sql:
            return [
                {
                    "item_set_id": set_ids.pg_int64(items),
                    "mirror": i.mirror,
                    "source_uri": i.source_uri,
                }
                for i in (B, A)
            ]
        return [
            {
                "namespace": shadow,
                "label_set_id": set_ids.pg_int64(label),
                "input_namespaces": ["r1#0"],
                "item_set_id": set_ids.pg_int64(items),
                "item_count": 2,
            }
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    namespace_labels.items_memo.set(None)
    namespace_labels.drop_shadow_sets(ORG, shadow)
    try:
        sets = await namespace_labels.shadow_sets(ORG, [shadow])
    finally:
        namespace_labels.drop_shadow_sets(ORG, shadow)
    assert sets == {shadow: ShadowSets((ShadowSet(label, ("r1#0",), items, 2),))}
    sql, args = sent[0]
    assert "SELECT namespace, label_set_id, input_namespaces, item_set_id, item_count" in sql
    assert args[:2] == (ORG, [shadow])
    assert await namespace_labels.item_sets(ORG, [items]) == {items: (A, B)}
    sql, args = sent[1]
    assert "item_set_id = ANY($2::bigint[])" in sql
    assert args == (ORG, [set_ids.pg_int64(items)])
