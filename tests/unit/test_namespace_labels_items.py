"""Which label sets that carry items a request reads (`namespace_labels._with_shadows`,
`item_sets`, `items_admitted`): a set whose entries the request holds is read when its
item set loads whole and every item's list admits the request, a set of items alone with
no gate asked; the check runs once per distinct item per request, also by tasks that build
scopes at once, a read with no request memo keeps none past itself, and the check never
runs for a set the entries refuse, a set a purge retired or under a `none` ceiling, whose
scope the request keeps apart from that of a read that counts; a set whose lists admit the
request and an item of which a collection limit refuses it is read on the reader's own
rows alone, bound to the request's writer, and a read that takes such a scope counts the
items the limit refuses and names it; a read that serves its own rows alone checks only
the sets that hold one to serve them, or every set when it cannot tell which do, under a
scope that marks no mirror read, as an earlier client's read that serves items and its own
rows alone checks them, and a copy such a read then serves still marks it; a read that
serves no item and counts checks every set's items for its count apart, letting none in
and checking none of a shadow whose namespace the audience cut, and names no count when
its label sets cannot be read, a shadow is capped or a set that carries items is refused
for a grant the gate could not verify, except in a shadow whose namespace the audience
cut; an unverified answer (marked the server's), a failed check, no check, an unread item
set and a set past the request's item bound admit nothing: the first four leave the scope
`items_unchecked`, a set past the bound, which is not loaded, `items_past_bound`, and a
list's refusal and a retired item neither. The bound counts the item rows a request
loaded, once a load succeeds, a count's loads within a bound of their own, and a set that
does not fit refuses itself alone; a memo apart has a bound of its own; a write's citation
leaves out the cited heads a lapsed removal hides, judges those under removals past the
bound by the cited sets, built again until the heads it admits hold so that a hidden
head's set lends no namespace to another, checks the sets the other cited rows carry
alone, apart from the request's loads, reads by id and judges as loaded ones those the
shadow's loaded copy lacks, and refuses a scope that may leave one out; a hidden cited
row, by an item's list or by its removals, leaves no statement, audit row, served set,
audience cut or answer of the request that a missing one does not, a delegated token's
creator grants included, and a read inside the block takes its scope with no statement; a
shadow lets in at most `SHADOW_IDS_BOUND_MAX` sets that carry items, the item sets load in
parts that each fit a form field, or as bigints from Postgres, and the statement that
finds the caller's own sets sends its ids in such parts too, and asks once per request and
writer of a set, also from scopes built at once. The scope names each shadow's sets whose
every item was checked, read or refused (`items_judged`)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import aliases, authz, context, fail_closed, namespace_labels, reach
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import (
    LabelSetsPastBound,
    LabelStateUnavailable,
    NamespaceLabelFacts,
    ShadowSet,
    ShadowSets,
    _OrgState,
)
from server.core import (
    audit_label,
    ch,
    ch_params,
    label_scope,
    naming,
    per_item_scope,
    pg,
    request_work,
    set_ids,
)
from server.core.label_scope import (
    RETIRED_ITEM,
    ItemRef,
    ItemsChecked,
    LabelScope,
    Primitives,
    Removal,
)
from server.core.per_item_scope import BULK_LIMIT, RECALL_LIMIT, Items, PerItemScope, Rows
from server.identity.app import per_item_limits
from server.identity.store import namespaces as namespaces_repo
from server.knowledge.app import item_check
from server.knowledge.store import mirrors as mirrors_repo
from server.operations.base import Role

ORG = "acme"
SHADOW = "c~derived"
M = "acl-" + "a" * 24
A, B, C, D = (ItemRef(M, f"https://docs.example.com/{n}") for n in "abcd")
E, F, G, H = (ItemRef(M, f"https://docs.example.com/{n}") for n in "efgh")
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
        # The collection of each item a platform grant admits the caller on.
        self.platform: dict[ItemRef, str] = {}
        self.asked: list[list[ItemRef]] = []
        self.lets_in: list[bool] = []
        # Whether each check ran for a count that serves no item (`label_scope.counts_items`).
        self.counting: list[bool] = []
        self.fail = False
        # Whether a check reads its items' collections, once per request, as
        # `item_check.check` does.
        self.collections = False

    async def __call__(self, org: str, items: Sequence[ItemRef]) -> ItemsChecked | None:
        self.asked.append(list(items))
        if self.collections:
            await item_check.collections_of(org, {i.mirror for i in items})
        self.lets_in.append(label_scope.lets_in_per_item())
        self.counting.append(label_scope.counts_items())
        await asyncio.sleep(0)  # a read: another task of the request runs meanwhile
        request_work.note_ch_summary({"read_rows": len(items), "read_bytes": 10, "elapsed_ns": 1})
        if self.fail:
            raise RuntimeError("source unreachable")
        if self.admits is None:
            return None
        listed = frozenset(self.admits) & frozenset(items)
        clamped = dict.fromkeys(listed & self.clamps, RECALL_LIMIT)
        platform = {i: c for i, c in self.platform.items() if i in items}
        # A reach check that admits the caller on a collection keeps it for the handler.
        for collection in sorted(set(platform.values())):
            request_work.note_handler_check(org, collection, "VIEWER", 1)
        return ItemsChecked(listed - self.clamps, clamped, platform)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    check = _Check()
    w = SimpleNamespace(
        check=check, items=dict(ITEMS), loads=[], counted=[], capped=[], unverified=0
    )
    # The principal the request is bound to, which its item memo belongs to.
    principal = SimpleNamespace(subject="")

    def note_answered_unverified() -> None:
        w.unverified += 1

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        if w.copy_fail:
            raise ConnectionError("replica down")
        return {s: w.copy if s == SHADOW else ShadowSets() for s in shadows}

    async def live_sets_by_id(org: str, shadow: str, ids: Any) -> tuple[ShadowSet, ...]:
        w.by_id_asked.append(sorted(ids))
        if w.by_id_fail:
            raise ConnectionError("replica down")
        return tuple(w.by_id[i] for i in sorted(ids) if shadow == SHADOW and i in w.by_id)

    async def read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        w.loads.append(list(ids))
        await asyncio.sleep(0)
        request_work.note_ch_summary({"read_rows": len(ids), "read_bytes": 10, "elapsed_ns": 1})
        return [(i, item.mirror, item.source_uri) for i in ids for item in w.items.get(i, ())]

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        return name == "r1"

    async def state(org: str) -> _OrgState:
        return _OrgState(settings={}, labelled=frozenset())

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    async def requested(org: str) -> namespace_labels.Requested:
        """No open publication request names the caller."""
        return namespace_labels.NONE_REQUESTED

    class _Client:
        """The one statement a read that serves its own rows alone sends: which sets hold
        a row its writer wrote (`w.own_sets`)."""

        async def query_all(
            self, sql: str, params: dict[str, Any], settings: Any = None
        ) -> list[dict[str, Any]]:
            w.own_asked.append(params)
            await asyncio.sleep(0)  # a read: another task of the request runs meanwhile
            if w.own_fail:
                raise ConnectionError("replica down")
            return [
                {"namespace": shadow, "label_set_id": i}
                for shadow, i in sorted(w.own_sets)
                if shadow in params["shadows"] and i in params["ids"]
            ]

    w.own_sets, w.own_asked, w.own_fail = set(), [], False
    # The shadow's loaded copy, and the sets a read by id finds that it lacks.
    w.copy, w.copy_fail = ShadowSets(SETS), False
    w.by_id, w.by_id_asked, w.by_id_fail = {}, [], False
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(ch, "get_client", _Client)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "live_sets_by_id", live_sets_by_id)
    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    monkeypatch.setattr(namespace_labels, "_state", state)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "requested", requested)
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
    assert scope.items_unchecked is False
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


# A request under `own`, a bulk read's default or a profile render's: it serves no
# document.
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
    # A list's refusal is a check's answer: every item was checked.
    assert scope.items_unchecked is False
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
    assert scope.clamped == {RECALL_LIMIT}
    assert scope.left_out == {per_item_scope.left_out_key(C.mirror, C.source_uri)}
    assert world.counted == [("admitted", 2), ("refused", 1)]


async def test_a_read_that_serves_its_own_rows_reads_every_admitted_set_on_them_alone(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a request that serves its own per-item rows and no per-item document
    (`include_per_item: "own"`) serves none of the rows it wrote, or another writer's: it
    checks its items as a read that serves them, and reads every set its check admits on
    the rows of its writer alone."""
    items: list[tuple[Items, bool]] = []
    check = label_scope._item_check

    async def checked(org: str, refs: Sequence[ItemRef]) -> ItemsChecked | None:
        held = per_item_scope.current()
        items.append((held.items, held.checks_rows))
        return await check(org, refs)

    monkeypatch.setattr(label_scope, "_item_check", checked)
    world.own_sets = {(SHADOW, 21), (SHADOW, 22)}
    with per_item_scope.bound(_own("human:x")):
        scope = await _read()
        assert per_item_scope.current().items is Items.NONE
    # The check serves items and checks rows' items alone, so it marks no mirror read.
    assert items == [(Items.ADMITTED, True)] and world.check.asked == [[A, B, C]]
    assert scope.shadows == {SHADOW: (24,)} and scope.per_item == {}
    assert scope.own_only == {SHADOW: frozenset({21, 22})} and scope.own_actor == "human:x"
    # It leaves out the other writers' rows of those sets, and counts their documents by
    # what that check verified: no other check runs for the count.
    assert world.check.counting == [False] and scope.clamped == frozenset()
    assert scope.left_out == {
        per_item_scope.left_out_key(i.mirror, i.source_uri) for i in (A, B, C)
    }
    # One statement asks which of the shadow's sets that carry items hold a row it wrote.
    assert [(a["actor"], a["shadows"], a["ids"]) for a in world.own_asked] == [
        ("human:x", [SHADOW], [21, 22])
    ]


def _own(own_actor: str) -> PerItemScope:
    """A read's scope that serves its own per-item rows alone, for the writer `own_actor`."""
    facts = per_item_scope.RequestFacts(op="memory.search", transport="http", own_actor=own_actor)
    return per_item_scope.resolve(per_item_scope.CensusClass.READ, "own", facts)


@pytest.mark.parametrize(
    ("held", "served", "counted", "loads"),
    [({21}, [[A, B]], [[C]], [[101], [102]]), (set(), [], [[A, B, C]], [[101, 102]])],
)
async def test_a_read_that_serves_its_own_rows_checks_only_the_sets_that_hold_one(
    world: Any,
    held: set[int],
    served: list[list[ItemRef]],
    counted: list[list[ItemRef]],
    loads: list[list[int]],
) -> None:
    """Fails when a request that serves its own per-item rows alone loads and checks, to
    serve them, the items of a set that holds no row its writer wrote, which it serves no
    row of: that check reads the items' mirrors and lists, and may confirm a permission
    upstream, on every automatic recall at the client's default. The request counts what
    it leaves out, so the items of the other sets are checked after it for the count alone
    (`label_scope.counts_items`), which confirms nothing upstream and lets no set in."""
    world.own_sets = {(SHADOW, i) for i in held}
    with per_item_scope.bound(_own("human:x")):
        scope = await _read()
    checks = list(zip(world.check.asked, world.check.counting, strict=True))
    assert [a for a, count in checks if not count] == served
    assert [a for a, count in checks if count] == counted and world.loads == loads
    assert scope.shadows == {SHADOW: (24,)} and scope.per_item == {}
    assert scope.own_only == ({SHADOW: frozenset(held)} if held else {})


@pytest.mark.parametrize("how", ["postgres", "failed"])
async def test_a_read_that_cannot_tell_its_own_sets_checks_every_set(
    world: Any, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when a request that serves its own rows alone serves none of them because it
    could not tell which sets hold one: under the Postgres authority, whose newest rows
    ClickHouse may not hold yet, and when the statement fails, the check decides every
    set."""
    if how == "postgres":
        monkeypatch.setattr(pg, "enabled", lambda: True)
    world.own_fail = how == "failed"
    with per_item_scope.bound(_own("human:x")):
        scope = await _read()
    assert world.check.asked == [[A, B, C]]
    assert scope.own_only == {SHADOW: frozenset({21, 22})}
    assert len(world.own_asked) == (how == "failed")


async def test_the_own_set_lookup_sends_its_ids_in_parts_that_each_fit_a_form_field(
    world: Any,
) -> None:
    """Fails when the statement that finds the caller's sets binds every id of a scope over
    many shadows in one parameter: past the form field limit every such request fails the
    lookup, and checks and notes every set."""
    kept = {
        f"s{n}~derived": [
            ShadowSet(2**64 - 1 - n * 1_000 - i, ("r1#0",), 101, 2) for i in range(1_000)
        ]
        for n in range(7)
    }
    world.own_sets = {("s0~derived", 2**64 - 1), ("s6~derived", 2**64 - 7_000)}
    with per_item_scope.bound(_own("human:x")):
        held = await namespace_labels._holding_own_rows(ORG, kept)
    asked = world.own_asked
    assert len(asked) > 1 and all(ch_params.fits(a["ids"]) for a in asked)
    assert sorted(i for a in asked for i in a["ids"]) == sorted(
        s.label_set_id for sets in kept.values() for s in sets
    )
    assert {(shadow, s.label_set_id) for shadow, sets in held.items() for s in sets} == (
        world.own_sets
    )


@pytest.mark.parametrize("sent", ["own", False])
async def test_a_count_of_what_a_request_leaves_out_reads_every_admitted_set_unmarked(
    world: Any, monkeypatch: pytest.MonkeyPatch, sent: per_item_scope.Sent
) -> None:
    """Fails when the scope a read that counts binds (a listing's total) reads an admitted
    set on the caller's rows alone, so it counts no other writer's row, or runs a check
    that marks a request serving no document as one that read a mirror, which stops the
    session's automatic writes. It asks no statement for the caller's own sets."""
    marks: list[bool] = []
    check = label_scope._item_check

    async def checked(org: str, refs: Sequence[ItemRef]) -> ItemsChecked | None:
        marks.append(not per_item_scope.current().checks_rows)
        return await check(org, refs)

    monkeypatch.setattr(label_scope, "_item_check", checked)
    facts = per_item_scope.RequestFacts(op="memory.list", transport="http", own_actor="human:x")
    request = per_item_scope.resolve(per_item_scope.CensusClass.BULK, sent, facts)
    with per_item_scope.bound(request), per_item_scope.checking_rows():
        scope = await _read()
    assert marks == [False] and world.check.asked == [[A, B, C]]
    assert scope.shadows == {SHADOW: (21, 22, 24)}
    assert scope.per_item == {SHADOW: frozenset({21, 22})} and scope.own_only == {}
    assert world.own_asked == []


async def test_an_earlier_client_s_read_checks_the_items_of_its_own_rows_unmarked(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an earlier release's read, which serves items as the check admits and only
    its caller's own rows, checks the items of the sets those rows carry as a read of a
    mirror: the mark stops its session's automatic reads and saves though it served rows
    its own writer stored. Each set the check admits is read as before, and the other
    writers' rows of it are left out and counted."""
    marks: list[bool] = []
    check = label_scope._item_check

    async def checked(org: str, refs: Sequence[ItemRef]) -> ItemsChecked | None:
        marks.append(not per_item_scope.current().checks_rows)
        return await check(org, refs)

    monkeypatch.setattr(label_scope, "_item_check", checked)
    facts = per_item_scope.RequestFacts(op="memory.get", transport="http", own_actor="human:x")
    request = per_item_scope.resolve(per_item_scope.CensusClass.READ, None, facts)
    assert (request.items, request.rows) == (Items.ADMITTED, Rows.OWN)
    with per_item_scope.bound(request):
        scope = await _read()
        assert per_item_scope.current() == request
    assert marks == [False] and world.check.asked == [[A, B, C]]
    assert scope.shadows == {SHADOW: (21, 22, 24)}
    assert scope.per_item == {SHADOW: frozenset({21, 22})} and scope.own_only == {}
    assert scope.left_out == {
        per_item_scope.left_out_key(i.mirror, i.source_uri) for i in (A, B, C)
    }


async def test_a_copy_an_earlier_client_s_search_serves_after_its_label_sets_marks_it(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the unmarked check of the items of an earlier search's label sets answers
    the later check of a copy the search serves: the copy goes out unmarked, and the
    session's automatic reads and saves go on after it read a mirror. The check marks the
    request as a read plan that serves copies does (`source_access.prepare`)."""
    check = label_scope._item_check

    async def checked(org: str, refs: Sequence[ItemRef]) -> ItemsChecked | None:
        if not per_item_scope.current().checks_rows:
            request_work.mark_mirrored()
        return await check(org, refs)

    monkeypatch.setattr(label_scope, "_item_check", checked)
    facts = per_item_scope.RequestFacts(op="memory.search", transport="http", own_actor="human:x")
    request = per_item_scope.resolve(per_item_scope.CensusClass.READ, None, facts)
    assert (request.items, request.rows) == (Items.ADMITTED, Rows.OWN)
    with request_work.bind(request_work.RequestWork()), per_item_scope.bound(request):
        await _read()
        assert not request_work.mirror_marked()
        assert await namespace_labels.items_admitted(ORG, [A]) == {A}
        assert request_work.mirror_marked()
    assert world.check.asked == [[A, B, C], [A]]


@pytest.mark.parametrize(("own_read_by", "asked"), [("human:x", 1), ("human:y", 2)])
async def test_a_later_scope_asks_again_of_no_set_its_writer_asked_of(
    world: Any, own_read_by: str, asked: int
) -> None:
    """Fails when a request whose reads build two scopes over one shadow sends the
    statement that finds the caller's sets twice for the same writer, or answers another
    writer from the first answer. The own read notes the sets it reads on the caller's
    rows alone on the run's read record."""
    world.own_sets = {(SHADOW, 21)}
    with per_item_scope.bound(_own(own_read_by)):
        await _read()
    with request_work.collect_served() as served:
        with per_item_scope.bound(_own("human:x")):
            namespace_labels._note_taken(await _read())
    assert len(world.own_asked) == asked
    assert served.admitted == {SHADOW: {21, 24}}


async def test_the_own_set_lookup_asks_only_of_the_sets_the_request_has_not(
    world: Any,
) -> None:
    """Fails when a lookup asks again of a set an earlier lookup of the request answered for
    the same writer, or answers a set no lookup asked of from the memo."""
    world.own_sets = {(SHADOW, 22)}
    with per_item_scope.bound(_own("human:x")):
        first = await namespace_labels._holding_own_rows(ORG, {SHADOW: SETS[:1]})
        second = await namespace_labels._holding_own_rows(ORG, {SHADOW: SETS[:2]})
    assert [a["ids"] for a in world.own_asked] == [[21], [22]]
    assert first == {SHADOW: []} and second == {SHADOW: [SETS[1]]}


async def test_lookups_of_one_request_at_once_ask_of_a_writers_set_once(world: Any) -> None:
    """Fails when two scopes of one request built at once, each lookup yielding to the
    other, both send the statement that finds the caller's sets for the same writer."""
    world.own_sets = {(SHADOW, 22)}
    with per_item_scope.bound(_own("human:x")):
        held = await asyncio.gather(
            *(namespace_labels._holding_own_rows(ORG, {SHADOW: SETS[:2]}) for _ in "ab")
        )
    assert [a["ids"] for a in world.own_asked] == [[21, 22]]
    assert held == [{SHADOW: [SETS[1]]}] * 2


def test_a_read_of_a_set_read_on_the_readers_own_rows_counts_its_refused_items() -> None:
    """Fails when the per-item entry names no count or no limit beside a set whose other
    rows a limit leaves out: each read that takes the scope counts the items the limit
    refuses, each once, and names the limit; a scope without one counts nothing."""
    plain = LabelScope(targets=("c",))
    clamped = LabelScope(
        targets=("c",),
        own_only={SHADOW: frozenset({22})},
        own_actor="process:sa:w",
        left_out=frozenset({per_item_scope.left_out_key(C.mirror, C.source_uri)}),
        clamped=frozenset({RECALL_LIMIT}),
    )
    with per_item_scope.bound(_recall("process:sa:w")):
        per_item_scope.note_left_out()
        namespace_labels._note_taken(plain)
        entry = per_item_scope.applied_entry()
        assert entry is not None and (entry.reason, entry.left_out) == ("left_out", 0)
        namespace_labels._note_taken(clamped)
        namespace_labels._note_taken(clamped)
        entry = per_item_scope.applied_entry()
    assert entry is not None
    assert (entry.reason, entry.setting, entry.left_out) == ("clamped", RECALL_LIMIT, 1)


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
    # No list admits a retired item: the set is refused by its lists, not left unchecked.
    assert scope.items_unchecked is False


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
    assert (scope.items_unchecked, scope.items_past_bound) == (True, False)
    assert world.counted == [("unverified", 3)]
    # The rows it hides are the server's answer, not the reader's refusal.
    assert world.unverified == 1


async def test_past_the_item_bound_the_remaining_sets_are_refused_and_counted(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", 2)
    scope = await _read()
    assert scope.shadows == {SHADOW: (21, 24)} and scope.per_item == {SHADOW: frozenset({21})}
    # Refused by the bound, which the same read meets again, not left unread.
    assert (scope.items_unchecked, scope.items_past_bound) == (False, True)
    assert world.check.asked == [[A, B]] and world.capped == [1]
    # The set past the bound is not loaded either: its count says it does not fit.
    assert world.loads == [[101]] and world.unverified == 0


@pytest.mark.parametrize(
    ("how", "judged"),
    [
        ("admitted", {21, 22}),
        ("refused", {21, 22}),
        ("retired", {21, 22}),
        ("unverified", set()),
        ("loads short", {21, 22}),
        ("load fails", set()),
        ("past the item bound", {21}),
        ("past the id bound", {21}),
    ],
)
async def test_the_scope_names_each_set_whose_every_item_was_checked(
    world: Any, monkeypatch: pytest.MonkeyPatch, how: str, judged: set[int]
) -> None:
    """`items_judged` holds a shadow's sets whose every item the request checked, read or
    refused by a list or the retired marker (a purge, or a load short of an erased item):
    none an unverified check, a failed load or a bound left unchecked, nor 23, whose
    entries the request does not hold. A pin guard reads by it whether a write's own set
    was checked (`conflict_candidates._reads_unseen`), so a bound another set met says
    nothing of it."""
    if how == "refused":
        world.check.admits = {A, C}
    elif how == "retired":
        world.items[102] = (RETIRED_ITEM, B)
    elif how == "unverified":
        world.check.admits = None
    elif how == "loads short":
        world.items[102] = (B,)
    elif how == "load fails":

        async def down(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
            raise ConnectionError("replica down")

        monkeypatch.setattr(namespace_labels, "_read_item_sets", down)
    elif how == "past the item bound":
        monkeypatch.setattr(label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", 2)
    elif how == "past the id bound":
        monkeypatch.setattr(label_scope, "SHADOW_IDS_BOUND_MAX", 1)
    scope = await _read()
    assert scope.items_judged == ({SHADOW: frozenset(judged)} if judged else {})


async def test_a_set_checked_beside_sets_an_unverified_check_left_is_judged_alone(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the scope judges its sets by whether any was left unchecked: the
    request's memo keeps that the check could not verify A, B and C, so 21 and 22 stay
    unchecked, while 25, whose one item E the check admits, is checked whole and judged
    on its own."""
    world.check.admits = None
    await _read()
    world.items[105] = (E,)
    world.check.admits = {A, B, C, D, E}
    sets = (*SETS, ShadowSet(25, ("r1#0",), 105, 1))

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {s: ShadowSets(sets if s == SHADOW else ()) for s in shadows}

    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    scope = await _read()
    assert scope.items_unchecked is True
    assert scope.items_judged == {SHADOW: frozenset({25})}
    assert scope.per_item == {SHADOW: frozenset({25})}


async def test_a_set_an_unverified_check_refused_earlier_stays_unchecked(world: Any) -> None:
    """A repeat of the request's read is answered from its memo, which keeps that the
    check could not verify the items: the set is still unchecked, not refused by a list."""
    world.check.admits = None
    await _read()
    world.check.admits = {A, B, C, D}
    assert (await _read()).items_unchecked is True
    assert world.check.asked == [[A, B, C]]


async def test_a_memo_apart_has_the_whole_item_bound_and_leaves_the_requests(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request's reads spent its item bound: inside `_items_memo_apart` a scope loads
    and checks within a bound of its own, and the request's memo is as it was after."""
    monkeypatch.setattr(label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", 4)
    request = namespace_labels._memo()
    request.loaded = 4
    assert (await _read()).items_past_bound is True
    with namespace_labels._items_memo_apart():
        scope = await _read()
        assert namespace_labels._memo() is not request
    assert scope.per_item == {SHADOW: frozenset({21, 22})}
    assert (scope.items_unchecked, scope.items_past_bound) == (False, False)
    assert namespace_labels._memo() is request and request.loaded == 4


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
    read = await namespace_labels._readable_item_sets(ORG, later, with_items=False)
    assert read == namespace_labels.ItemSetsRead(past_bound=frozenset({104}))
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
    read = await namespace_labels._readable_item_sets(ORG, [first], with_items=False)
    assert read.read == {101}
    world.items[104] = (A, C, D)
    big, small = ShadowSet(25, ("r1#0",), 104, 3), ShadowSet(26, ("r1#0",), 103, 1)
    read = await namespace_labels._readable_item_sets(ORG, [big, first, small], with_items=False)
    assert read.read == frozenset({101, 103})
    assert (read.unchecked, read.past_bound) == (frozenset(), frozenset({104}))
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
    assert (scope.items_unchecked, scope.items_past_bound) == (False, True)
    assert world.capped == [1] and world.loads == [[101]] and world.check.asked == [[A, B]]


@pytest.fixture
def loader(monkeypatch: pytest.MonkeyPatch) -> None:
    """`request_scope` loads the request's scopes, over an org that holds no removal."""
    _removals(monkeypatch, ())
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)


def _head(label_set_id: int, *removed: str) -> dict[str, Any]:
    """The label columns of a head of `c`'s shadow of `label_set_id`, which carries the
    removal entries `removed`."""
    entries = next((s.entries for s in SETS if s.label_set_id == label_set_id), ())
    return {
        "namespace": SHADOW,
        "label_set_id": label_set_id,
        "input_namespaces": list(entries),
        "reach_removed": list(removed),
    }


async def _cited(*heads: int | dict[str, Any]) -> LabelScope:
    """The scope a write that cites `heads` of `c`'s shadow reads them under, a number
    naming a head of that label set that carries no removal."""
    rows = [h if isinstance(h, dict) else _head(h) for h in heads]
    async with namespace_labels.citing(ORG, "c", rows) as scope:
        return scope


def _hiding(monkeypatch: pytest.MonkeyPatch, how: str) -> str:
    """A removal entry the writer does not hold, which hides a row that carries it: a
    lapsed removal of `c` (`unheld`), or any entry while the removals are past
    `label_removals_max`, read as none (`summary_unread`)."""
    lapsed = Removal("c", "s", 0, "default_label")  # `c`'s default label left `s`
    if how == "unheld":
        _removals(monkeypatch, (lapsed,))

        async def primitives(org: str, names: Any) -> Primitives:
            return Primitives(default_label={"c": ()})

        async def gate_reads(auth: Any, org: str, namespace: str) -> bool:
            return False

        monkeypatch.setattr(namespace_labels, "primitives", primitives)
        monkeypatch.setattr(namespace_labels, "_gate_reads", gate_reads)
    else:

        async def past(org: str) -> Any:
            return namespace_labels._Removals(None)

        monkeypatch.setattr(namespace_labels, "_removals", past)
    return lapsed.entry


ADMITTED = PerItemScope(Items.ADMITTED, Rows.ADMITTED)


async def test_a_cited_row_that_a_read_of_own_rows_serves_past_the_bound_is_read(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer's own rows hold set 22, the second of the shadow's sets that carry items.
    Under a bound of one set, a read that serves its own rows alone checks 22, the one set
    holding such a row, and serves it, while a read under the write's own scope checks 21
    and leaves 22 out past the bound. Fails when a write that cites a row of 22 reads it
    under that scope: it would be stored without 22's items. Checking the cited set alone,
    it reads the row as the writer's own read served it."""
    monkeypatch.setattr(label_scope, "SHADOW_IDS_BOUND_MAX", 1)
    world.own_sets = {(SHADOW, 22)}
    with per_item_scope.bound(_own("human:x")):
        own = await _read()
    assert own.own_only == {SHADOW: frozenset({22})}
    with per_item_scope.bound(ADMITTED):
        full = await _read()
        cited = await _cited(22)
    assert (full.per_item, full.items_past_bound) == ({SHADOW: frozenset({21})}, True)
    assert (cited.per_item, cited.items_past_bound) == ({SHADOW: frozenset({22})}, False)
    assert cited.shadows == {SHADOW: (22, 24)}


async def test_a_citation_checks_the_items_of_the_cited_sets_alone(
    world: Any, loader: None
) -> None:
    """Fails when a citation loads or checks the items of a set no cited row carries, or
    reads one: C, which only 22 carries, is never asked about."""
    cited = await _cited(21)
    assert cited.shadows == {SHADOW: (21, 24)} and cited.per_item == {SHADOW: frozenset({21})}
    assert world.loads == [[101]] and world.check.asked == [[A, B]]
    assert await _cited() == replace(cited, shadows={SHADOW: (24,)}, per_item={}, items_judged={})


async def test_a_citation_has_the_whole_item_bound_and_leaves_the_requests_memos(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the item rows the request's other reads loaded, or another citation's,
    decide whether a cited set is read, or when a citation's loads and checks reach the
    request's memo, which its later reads would take without a statement."""
    monkeypatch.setattr(label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", 4)
    request = namespace_labels._memo()
    request.loaded = 4
    first, second = await asyncio.gather(_cited(21, 22), _cited(21, 22))
    assert first.per_item == second.per_item == {SHADOW: frozenset({21, 22})}
    assert not first.items_past_bound
    assert namespace_labels._memo() is request
    assert (request.loaded, request.sets, request.items) == (4, {}, {})


async def test_a_citation_reads_the_collection_limits_apart_from_the_request(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check of a cited set's items reads their collection's limits, as `item_check`
    does under a scope a limit clamps. Fails when that read reaches the request's
    (`per_item_scope.limits_read`): a later plan of the request would take it and run one
    statement fewer, or fail on a read that failed in the citation, for a cited row its
    writer may not read. The request's own plan reads them again."""
    reads: list[tuple[str, ...]] = []

    async def limits(org: str, collections: Sequence[str], **_: Any) -> dict[str, Any]:
        reads.append(tuple(collections))
        return {}

    checked = label_scope._item_check
    assert checked is not None

    async def check(org: str, items: Sequence[ItemRef]) -> ItemsChecked | None:
        await per_item_limits.limits_for(org, ["col"])
        return await checked(org, items)

    monkeypatch.setattr(namespaces_repo, "per_item_limits", limits)
    monkeypatch.setattr(label_scope, "_item_check", check)
    with per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)):
        assert (await _cited(21)).per_item == {SHADOW: frozenset({21})}
        await per_item_limits.limits_for(ORG, ["col"])
        assert per_item_scope.limits_read().keys() == {(ORG, "col")}
    assert reads == [("col",), ("col",)]


async def test_cited_sets_past_the_item_bound_refuse_for_good(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when cited sets whose item rows together pass the bound read as missing a
    cited row of the set left out, or refuse as a read that may pass on a retry: the same
    write meets the bound again. One of them alone is read."""
    monkeypatch.setattr(label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", 3)
    assert (await _cited(22)).per_item == {SHADOW: frozenset({22})}
    with pytest.raises(LabelSetsPastBound):
        await _cited(21, 22)


@pytest.mark.parametrize("how", ["unheld", "past the bound"])
async def test_a_citation_leaves_platform_access_only_for_the_cited_sets_it_reads(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """A platform grant admits the caller on the collections of B and C, and C's list
    leaves the caller out, so a row of 22 (B, C) is hidden from the writer and a row of 21
    (A, B) is read. Fails when citing a row of 22 leaves a `namespace.platform_access` row
    that citing a missing row does not: the trail's readers would learn that the write
    cited a row whose items the writer may not read. Citing 21 leaves B's, also beside 22,
    whose items the check asked about. Fails too when a row of 21 that its removals hide,
    by a lapsed removal the writer does not hold or under removals past the bound, leaves
    B's: its set is one the writer reads, its row is not. Fails too when a citation keeps
    a check a repeat of the call must pass, which would hold one for the hidden row: its
    checks decide which cited rows the write reads, as a label set's do."""
    world.check.admits = {A, B, D}
    world.check.platform = {B: "col-b", C: "col-c"}

    async def left(*heads: int | dict[str, Any]) -> tuple[list[tuple[str, str]], dict[Any, Any]]:
        with request_work.bind(request_work.RequestWork()), request_work.handler_checks_noted():
            await _cited(*heads)
            return request_work.take_platform_access(), request_work.handler_checks()

    assert await left(22) == await left() == ([], {})
    assert world.check.asked == [[B, C]]
    assert await left(21) == await left(21, 22) == ([(ORG, "col-b")], {})
    hidden = _head(21, _hiding(monkeypatch, how))
    assert await left(hidden) == ([], {})
    assert await left(hidden, 21) == ([(ORG, "col-b")], {})


@pytest.mark.parametrize(
    ("scope", "refused"),
    [
        pytest.param(
            LabelScope(targets=("c",), shadows_unread=True),
            LabelStateUnavailable,
            id="label sets unread",
        ),
        pytest.param(
            LabelScope(targets=("c",), items_unchecked=True),
            LabelStateUnavailable,
            id="items unchecked",
        ),
        pytest.param(
            LabelScope(targets=("c",), summary_unread=True, removals_unverified=True),
            LabelStateUnavailable,
            id="removals unread",
        ),
        pytest.param(
            LabelScope(targets=("c",), unheld={"c": ("s#0",)}, removals_unverified=True),
            LabelStateUnavailable,
            id="lapsed removal unverified",
        ),
        pytest.param(
            LabelScope(targets=("c",), items_past_bound=True),
            LabelSetsPastBound,
            id="past the item bound",
        ),
        pytest.param(LabelScope(targets=("c",), summary_unread=True), None, id="removals past"),
    ],
)
async def test_a_citation_refuses_a_scope_that_may_leave_out_a_cited_row(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope, refused: type[Exception] | None
) -> None:
    """Fails when a citation reads under a scope that may leave out a cited row another read
    of the writer serves, which the write would be stored without: one whose label sets,
    grants, item checks, removals or a lapsed removal's gate check went unread, refused as
    a read that a retry may pass; or one that left a cited set out past a bound, refused as
    one the same write meets again. Removals past `label_removals_max` hide their rows
    from every read, so the citation reads under them."""

    async def current(org: str, targets: Any) -> LabelScope:
        return scope

    async def copy(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {s: ShadowSets(SETS) for s in shadows}

    monkeypatch.setattr(label_scope, "scope", current)
    monkeypatch.setattr(namespace_labels, "shadow_sets", copy)
    if refused is None:
        assert await _cited(22) is scope
        return
    with pytest.raises(LabelStateUnavailable) as e:
        await _cited(22)
    assert type(e.value) is refused


@pytest.mark.parametrize("capped", [False, True], ids=["cached before", "capped"])
async def test_a_cited_set_the_loaded_copy_lacks_is_read_by_id_and_judged_as_loaded(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch, capped: bool
) -> None:
    """The shadow's loaded copy holds 21 to 24, or 21 alone of a capped shadow, and lacks the
    cited sets 25 to 28: 25 is a set of no items whose entries the writer holds, 26 one
    whose entries it lacks, 27 one that carries E, whose list admits it, and 28 one no live
    set holds. Fails when a cited set the copy lacks reads as hidden, which would store the
    write without its label, when one the writer lacks refuses the write or stays in the
    scope the block yields, or when a set the copy holds is read again."""
    world.copy = ShadowSets(SETS[:1], capped=True) if capped else ShadowSets(SETS)
    if capped:
        # A capped shadow's scope binds whom the request reads as, which a principal names.
        auth = AuthInfo(
            subject="sa:w", org=ORG, namespaces=("*",), roles=(), is_service_account=True
        )
        monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
        namespace_labels.items_memo.set((auth, namespace_labels.ItemMemo()))
    world.by_id = {
        25: ShadowSet(25, ("r1#0",)),
        26: ShadowSet(26, ("r2#0",)),
        27: ShadowSet(27, ("r1#0",), 104, 1),
    }
    world.items[104] = (E,)
    world.check.admits = {A, B, E}
    cited = await _cited(21, 25, 26, 27, 28)
    assert world.by_id_asked == [[25, 26, 27, 28]]
    assert set(cited.shadows[SHADOW]) == {21, 25, 27} | (set() if capped else {24})
    assert cited.per_item == {SHADOW: frozenset({21, 27})}
    assert {25, 27} <= cited.loaded[SHADOW] and not {26, 28} & cited.loaded[SHADOW]
    # The scope is built again over the sets of the heads it admits, which checks the items
    # of those again, from the loaded item sets.
    assert world.loads == [[101, 104]] and world.check.asked == [[A, B, E]] * 2


async def test_a_first_set_of_a_shadow_whose_copy_holds_none_is_read_by_id(
    world: Any, loader: None
) -> None:
    """Fails when a cited row of a shadow whose loaded copy holds no set yet reads as
    hidden: the copy was cached before the shadow's first set was stored."""
    world.copy = ShadowSets()
    world.by_id = {25: ShadowSet(25, ("r1#0",))}
    cited = await _cited(25)
    assert cited.shadows == {SHADOW: (25,)} and world.by_id_asked == [[25]]


async def test_a_cited_set_the_copy_holds_is_read_from_it_alone(world: Any, loader: None) -> None:
    """Fails when a citation reads by id a set the shadow's loaded copy holds."""
    assert (await _cited(21, 24)).shadows == {SHADOW: (21, 24)}
    assert world.by_id_asked == []


@pytest.mark.parametrize("unread", ["copy", "by id"])
async def test_cited_sets_that_cannot_be_read_refuse_for_a_retry(
    world: Any, loader: None, unread: str
) -> None:
    """Fails when a citation whose shadow's loaded copy, or the read by id of a cited set
    the copy lacks, could not be read answers as if the cited row were hidden, or refuses
    as a write the same refusal meets again."""
    world.copy_fail, world.by_id_fail = unread == "copy", unread == "by id"
    with pytest.raises(LabelStateUnavailable) as e:
        await _cited(21, 25)
    assert type(e.value) is LabelStateUnavailable


@pytest.mark.parametrize("hidden", ["by an item", "unheld", "past the bound"])
async def test_a_hidden_cited_row_leaves_nothing_a_missing_one_does_not(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """The writer holds 22's entries and C's list leaves it out, so a row of 22 is hidden
    from it; a row of 21, whose items the writer reads, B on a platform grant, is hidden
    by its removals: a lapsed removal the writer does not hold, or any entry under
    removals past the bound. The scope of a citation of a row of 22 loads its item set,
    checks its items and reads their collections, statements the hidden row causes, and so
    does that of a row of 21 past the bound, whose entries' holders the sets read decide;
    a row of 21 a lapsed removal hides is left out before any of them. Fails when they
    count in the request's work, when the platform grant leaves a
    `namespace.platform_access` row, or when a later read of the request takes the
    collections the citation read and runs no statement: a citation of a missing row does
    none of that, and the writer would learn the row exists."""
    world.check.admits = {A, B, D}
    world.check.platform = {B: "col-b"}
    world.check.collections = True
    owners: list[list[tuple[str, str]]] = []

    async def owners_of(keys: Sequence[tuple[str, str]], **_: Any) -> dict[tuple[str, str], str]:
        owners.append(list(keys))
        request_work.note_ch_summary({"read_rows": len(keys), "read_bytes": 10, "elapsed_ns": 1})
        return dict.fromkeys(keys, "col")

    monkeypatch.setattr(mirrors_repo, "owners_of", owners_of)
    row = _head(22) if hidden == "by an item" else _head(21, _hiding(monkeypatch, hidden))

    async def left(*heads: dict[str, Any]) -> tuple[Any, ...]:
        bag = request_work.RequestWork()
        with request_work.bind(bag), request_work.handler_checks_noted():
            await _cited(*heads)
            counted = bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes
            noted = request_work.take_platform_access(), request_work.handler_checks()
            await item_check.collections_of(ORG, [M])
            return counted, noted, bag.ch_statements - counted[0]

    assert await left(row) == await left() == ((0, 0, 0), ([], {}), 1)
    checked = {"by an item": ([[B, C]], 3), "unheld": ([], 2), "past the bound": ([[A, B]], 3)}
    assert (world.check.asked, len(owners)) == checked[hidden]


@pytest.mark.parametrize("how", ["unheld", "past the bound"])
async def test_a_cited_head_its_removals_hide_notes_no_set_a_missing_one_does_not(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Set 25, of no items and of entries the writer holds, is one the shadow's loaded copy
    lacks: stored since the copy was cached. A cited head of 25 that its removals hide, by
    a lapsed removal the writer does not hold or under removals past the bound, is hidden
    from the writer. Fails when citing it notes 25 among the sets the request let in
    (`Served.admitted`), in the citation's builds or in a read inside the block, where
    citing no head does not: the run's record would carry 25's entries to the run's later
    writes. A head of 25 the writer reads notes it."""
    world.by_id = {25: ShadowSet(25, ("r1#0",))}
    hidden = _head(25, _hiding(monkeypatch, how))

    async def admitted(*heads: dict[str, Any]) -> dict[str, set[int]]:
        with (
            request_work.bind(request_work.RequestWork()),
            request_work.collect_served() as served,
        ):
            async with namespace_labels.citing(ORG, "c", list(heads)):
                await label_scope.scope(ORG, ["c"])
        return served.admitted

    assert await admitted(hidden) == await admitted() == {SHADOW: {24}}
    assert await admitted(_head(25)) == {SHADOW: {24, 25}}


async def test_a_cited_head_whose_removal_holder_its_unloaded_set_names_is_read(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Set 25, which the shadow's loaded copy lacks, names `r5`, which the writer reads, and
    a cited head of 25 carries a removal entry of `r5`. While the removals are past
    `label_removals_max`, a row is read only where the request holds the namespace of each
    of its entries (`LabelScope.allowed`), which the gate checks of the sets a scope reads
    decide. Fails when the head is judged by a scope that did not read 25: that scope holds
    no `r5`, so the head would read as hidden and the write would be stored without its
    label."""
    _hiding(monkeypatch, "past the bound")
    world.by_id = {25: ShadowSet(25, ("r5#0",))}

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        return name in {"r1", "r5"}

    monkeypatch.setattr(authz, "row_reach", row_reach)
    removed = Removal("c", "r5", 0, "default_label").entry
    head = {**_head(25, removed), "input_namespaces": ["r5#0"]}
    assert 25 in (await _cited(head)).shadows.get(SHADOW, ())


async def test_a_hidden_cited_row_spares_no_later_read_of_whom_the_writer_reads_as(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Set 26, which the loaded copy lacks, names a person the writer is not, so a cited
    head of it is hidden. Its scope's build reads the login handle the writer reads as
    (`_reader_handle`), one statement. Fails when the request keeps that handle, so a
    later read of it runs no statement where it runs one after a missing head's
    citation."""
    auth = AuthInfo(
        subject="ana@example.com", org=ORG, namespaces=["*"], roles=[], is_service_account=False
    )
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
    world.by_id = {26: ShadowSet(26, ("user:ben#0",))}
    asked: list[str] = []

    async def canonical_subject(org: str, address: str) -> str:
        asked.append(address)
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 10, "elapsed_ns": 1})
        return "ana"

    monkeypatch.setattr(aliases, "canonical_subject", canonical_subject)

    async def later(*heads: dict[str, Any]) -> int:
        namespace_labels.items_memo.set((auth, namespace_labels.ItemMemo()))
        namespace_labels.reader_memo.set({})
        bag = request_work.RequestWork()
        with request_work.bind(bag):
            await _cited(*heads)
            cited = bag.ch_statements
            await namespace_labels._reader_handle(ORG, "ana@example.com")
            return bag.ch_statements - cited

    assert await later(_head(26)) == await later() == 1
    assert asked == ["ana@example.com"] * 3


async def test_a_hidden_head_whose_set_names_a_removal_holder_leaves_nothing(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under removals past the bound, a row is read only where the writer holds the
    namespace of each of its removal entries, which the gate checks of the sets a scope
    reads decide. A cited head of 25, which names `r6`, read on a platform grant, carries a
    removal entry of `r5`. No set names `r5` but 26, and a cited head of 26 also names
    `r3`, which the writer does not read, so it is hidden, and the head of 25 is hidden
    under a scope over 25 alone. Fails when citing both leaves a `namespace.platform_access`
    row for `r6` or notes 25 among the sets the request let in (`Served.admitted`), where
    citing the head of 25 alone does neither: the writer would learn the hidden head
    exists."""
    _hiding(monkeypatch, "past the bound")
    world.by_id = {25: ShadowSet(25, ("r6#0",)), 26: ShadowSet(26, ("r5#0", "r3#0"))}

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        if name == "r6":
            request_work.note_platform_access(org, name)
        return name in {"r1", "r5", "r6"}

    monkeypatch.setattr(authz, "row_reach", row_reach)
    removed = Removal("c", "r5", 0, "default_label").entry
    cited = {**_head(25, removed), "input_namespaces": ["r6#0"]}
    hidden = {**_head(26), "input_namespaces": ["r5#0", "r3#0"]}

    async def left(*heads: dict[str, Any]) -> tuple[list[tuple[str, str]], dict[str, set[int]]]:
        bag = request_work.RequestWork()
        with request_work.bind(bag), request_work.collect_served() as served:
            async with namespace_labels.citing(ORG, "c", list(heads)):
                await label_scope.scope(ORG, ["c"])
            return request_work.take_platform_access(), served.admitted

    assert await left(cited, hidden) == await left(cited) == ([], {SHADOW: {24}})


@pytest.mark.parametrize("granted", ["loaded set", "removal holder"])
async def test_a_hidden_cited_head_records_the_grants_a_missing_one_does(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch, granted: str
) -> None:
    """A platform grant admits the writer to `r1`, which the shadow's loaded sets name, or
    to `s`, the holder of a lapsed removal of `c`, whose read the request keeps
    (`_caller_reads`). A cited head of 26, which names `r3`, is hidden. Its citation's first
    build, over no cited set, checks the loaded sets and the removals and records their
    grants for the call; the scope the block yields makes the same checks. Fails when
    citing the hidden head, alone or beside a head the writer reads, records a grant
    citing no head or that head alone does not, or leaves out one it records: the writer
    would learn the hidden head exists."""
    world.by_id = {26: ShadowSet(26, ("r3#0",))}
    if granted == "loaded set":

        async def row_reach(org: str, name: str, role: Any = None) -> bool:
            if name == "r1":
                request_work.note_platform_access(org, name)
            return name == "r1"

        monkeypatch.setattr(authz, "row_reach", row_reach)
    else:
        _removals(monkeypatch, (Removal("c", "s", 0, "default_label"),))

        async def primitives(org: str, names: Any) -> Primitives:
            return Primitives(default_label={"c": ()})

        async def claims_reach(auth: Any, org: str, namespace: str) -> bool:
            request_work.note_platform_access(org, namespace)
            return True

        monkeypatch.setattr(namespace_labels, "primitives", primitives)
        monkeypatch.setattr(authz, "claims_reach", claims_reach)

    async def recorded(*heads: dict[str, Any]) -> list[tuple[str, str]]:
        namespace_labels.reads_memo.set((world.principal, {}))
        with request_work.bind(request_work.RequestWork()):
            scope = await _cited(*heads)
            assert 26 not in scope.shadows.get(SHADOW, ())
            return request_work.take_platform_access()

    expected = [(ORG, "r1" if granted == "loaded set" else "s")]
    assert await recorded(_head(26)) == await recorded() == expected
    # Beside a head of 24, which the writer reads, the scope the block yields is built over
    # 24 and takes the removal holder's read from the memo the first build filled: only the
    # first build records its grant.
    assert await recorded(_head(24), _head(26)) == await recorded(_head(24)) == expected


@pytest.mark.parametrize("memo", ["creator grants", "caller reads", "login handles"])
async def test_a_hidden_cited_row_spares_no_later_read_the_request_keeps(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch, memo: str
) -> None:
    """A request of a delegated token, which `carol` made. A cited head of 26, which the
    loaded copy lacks and which names `r3`, is hidden from the writer, and so is one of 22,
    one of whose items C's list refuses it. Its scope's build asks the gate of `r3`, which
    reads the creator's grant there (`_check_delegated`, `authz.creator_grant`) and whether
    the caller reads `r3` by its own check (the label step, `_caller_reads`), and checks
    22's items, whose plan reads whom the reader reads connected accounts as
    (`reach.login_handle`). The request keeps each answer for its later reads. Fails when
    it keeps one the build read, so a later read of it runs no statement where it runs one
    after citing no head."""
    auth = AuthInfo(
        subject="sa:w",
        org=ORG,
        namespaces=("*",),
        roles=(),
        is_service_account=True,
        creator="carol",
    )
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
    world.by_id = {26: ShadowSet(26, ("r3#0",))}
    world.check.admits = {A, B, D}

    def statement() -> None:
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 10, "elapsed_ns": 1})

    async def grant_role_for(org: str, namespace: str, subject: str) -> Role | None:
        statement()
        return None

    async def claims_reach(auth: Any, org: str, namespace: str) -> bool:
        statement()
        return False

    async def canonical_subject(org: str, address: str) -> str:
        statement()
        return "w"

    reads: dict[str, Callable[[], Awaitable[Any]]] = {
        "creator grants": lambda: authz.creator_grant(ORG, "r3", "carol"),
        "caller reads": lambda: namespace_labels._caller_reads(auth, ORG, "r3"),
        "login handles": lambda: reach.login_handle(ORG, "sa:w"),
    }
    read = reads[memo]

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        if name == "r3":
            await read()
            return False
        return name == "r1"

    async def check(org: str, items: Sequence[ItemRef]) -> ItemsChecked | None:
        await read()
        checked: ItemsChecked | None = await world.check(org, items)
        return checked

    monkeypatch.setattr(authz, "grant_role_for", grant_role_for)
    monkeypatch.setattr(authz, "claims_reach", claims_reach)
    monkeypatch.setattr(aliases, "canonical_subject", canonical_subject)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(label_scope, "_item_check", check)
    hidden = _head(22) if memo == "login handles" else _head(26)

    async def later(*heads: dict[str, Any]) -> int:
        context.set_current_auth(auth)
        bag = request_work.RequestWork()
        with request_work.bind(bag), reach.bound(reach.Reach(org=ORG), metered=False):
            scope = await _cited(*heads)
            assert not {22, 26} & set(scope.shadows.get(SHADOW, ()))
            cited = bag.ch_statements
            await read()
            return bag.ch_statements - cited

    assert await later(hidden) == await later() == 1


async def test_a_hidden_cited_row_leaves_no_audience_cut_a_missing_one_does_not(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Set 26, which the loaded copy lacks, names `r3`, which the request's audience cuts,
    so a cited head of it is hidden. The gate check of `r3` in its scope's build notes
    `r3` as cut, as the gate's audience step does. Fails when that note reaches the
    request, where a missing head's citation leaves none: the request's answer would name
    a namespace only a hidden row names."""
    world.by_id = {26: ShadowSet(26, ("r3#0",))}

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        if name == "r3":
            reach.note_withheld(name)
            return False
        return name == "r1"

    monkeypatch.setattr(authz, "row_reach", row_reach)

    async def cut(*heads: dict[str, Any]) -> frozenset[str]:
        with reach.bound(reach.Reach(org=ORG), metered=False):
            scope = await _cited(*heads)
            assert 26 not in scope.shadows.get(SHADOW, ())
            return reach.withheld_namespaces()

    assert await cut(_head(26)) == await cut() == frozenset()


async def test_a_read_inside_a_citation_takes_its_scope_with_no_statement(
    world: Any, loader: None
) -> None:
    """Fails when a read of the cited rows inside the block builds a scope of its own: it
    would check the cited sets' items under the request's own scope, and count the
    statements of their loads and checks in the request's work."""
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        async with namespace_labels.citing(ORG, "c", [_head(21)]) as cited:
            taken = await label_scope.scope(ORG, ["c"])
    assert taken == cited and taken.per_item == {SHADOW: frozenset({21})}
    assert (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes) == (0, 0, 0)
    assert world.loads == [[101]] and world.check.asked == [[A, B]]


@pytest.mark.parametrize("targets", [["c"], ["c", "d"]], ids=["scope", "check"])
async def test_a_read_inside_a_citation_notes_no_cut_its_build_made_on_the_request(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch, targets: list[str]
) -> None:
    """Set 23 of the loaded copy names `r2`, which the request's group audience cuts: the
    gate check of `r2` in the citation's build notes `r2` as cut, as the gate's audience
    step does, inside the block the build runs apart in. Fails when a read inside the
    citation notes the cut on the request, whether it takes the build's scope
    (`LabelScope.withheld`) or builds one of its own from the build's gate checks
    (`_Verdict.withheld`): a citation notes no audience cut (`citing`), and the write's
    answer would name a namespace only a row it never served names."""
    checked: list[str] = []

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        checked.append(name)
        if name == "r2":
            reach.note_withheld(name)
            return False
        return name == "r1"

    monkeypatch.setattr(authz, "row_reach", row_reach)
    audience = reach.Reach(org=ORG, audience=reach.parse_audience("group:g"))
    with reach.bound(audience, metered=False):
        async with namespace_labels.citing(ORG, "c", [_head(21)]) as cited:
            taken = await label_scope.scope(ORG, targets)
        # The gate checked `r2` once, in the citation's build.
        assert (taken == cited) is (targets == ["c"]) and checked.count("r2") == 1
        assert reach.withheld_namespaces() == frozenset() and not reach.audience_cut()


async def test_a_scope_loaded_for_a_wait_alone_notes_its_checks_cut_and_no_shadow(
    world: Any, loader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request narrowed to a group audience loads its label scope of `c` for a wait
    alone (`label_scope.unnoted_scope`, as `pg_validation.caller_scope` loads it). Set 23
    of the shadow names `r2`, which the audience cuts: the build's gate check of `r2` notes
    that cut on the request, as every gate check of the request does, while the load notes
    no shadow it lets in. Fails when the load notes its shadows, which no read served, or
    when it no longer notes its checks' cut, which the docs say it notes; a read that takes
    the scope after notes the shadows, from the request's memo, with no second check."""
    checked: list[str] = []
    noted: list[dict[str, Any]] = []

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        checked.append(name)
        if name == "r2":
            reach.note_withheld(name)
            return False
        return name == "r1"

    def note_admitted(shadows: Any, capped: Any) -> None:
        noted.append(dict(shadows))

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(request_work, "note_admitted", note_admitted)
    audience = reach.Reach(org=ORG, audience=reach.parse_audience("group:g"))
    with reach.bound(audience, metered=False):
        loaded = await label_scope.unnoted_scope(ORG, ["c"])
        assert reach.withheld_namespaces() == frozenset({"r2"}) and noted == []
        assert await label_scope.scope(ORG, ["c"]) == loaded
        assert noted == [{SHADOW: loaded.shadows[SHADOW]}] and checked.count("r2") == 1


async def test_a_memo_changed_in_place_inside_memos_apart_stays_in_the_block() -> None:
    """A memo whose values a read changes in place, as the audit filter adds the grants
    that admitted a decision's check to a set (`audit_label._ADMITTED_BY`). Fails when a
    block apart from the request (`request_work.memos_apart`) shares those values with
    the request: the request would take what the block added. Inside, the block reads
    what the request held."""
    name, group = audit_label._ADMITTED_BY, (ORG, "col", M)
    with request_work.bind(request_work.RequestWork()):
        request_work.memo(name).setdefault(group, set()).update({(ORG, "col-a")})
        with request_work.memos_apart():
            inside = request_work.memo(name)
            assert inside == {group: {(ORG, "col-a")}}
            inside.setdefault(group, set()).update({(ORG, "col-b")})
            assert request_work.memo(name) is inside
        assert request_work.memo(name) == {group: {(ORG, "col-a")}}


@pytest.mark.parametrize("bound", ["SHADOW_IDS_BOUND_MAX", "LABEL_ITEM_ROWS_LOADED_MAX"])
@pytest.mark.parametrize(("sent", "capped"), [(False, []), ("own", [1])])
async def test_a_counts_check_past_a_bound_reports_no_set_as_refused(
    world: Any, monkeypatch: pytest.MonkeyPatch, bound: str, sent: object, capped: list[int]
) -> None:
    """Fails when the check that only counts what a request leaves out reports a set past
    a bound in the metric of the sets a read refused unchecked, though it refuses nothing
    of it, or under `own` reports again the set the check of the caller's own sets
    reported; or when a count past a bound names a number."""
    monkeypatch.setattr(label_scope, bound, 1 if bound == "SHADOW_IDS_BOUND_MAX" else 2)
    world.own_sets = {(SHADOW, 21), (SHADOW, 22)}
    with per_item_scope.bound(REFUSED if sent is False else _own("human:x")):
        scope = await _read()
        assert per_item_scope.uncounted()
    # Under `own` the count takes what the own check verified of 21's items, and loads
    # 22's, which the own check could not, within an item rows bound of its own.
    own = [False, True] if bound == "LABEL_ITEM_ROWS_LOADED_MAX" else [False]
    assert world.check.counting == ([True] if sent is False else own)
    assert world.capped == capped
    assert scope.per_item == {} and scope.shadows == {SHADOW: (24,)}
    assert scope.own_only == ({} if sent is False else {SHADOW: frozenset({21})})


async def test_a_count_takes_none_of_the_item_rows_a_read_of_own_rows_loads(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the item sets one scope of a request loads only to count what it leaves
    out (a pack section's, a search leg's) use up the item rows the request's reads that
    serve rows may load, so a later scope of the request (another section, another
    namespace's leg) refuses the caller's own rows of a set the check admits; or when a
    count past its own bound names a number, or reports the set it did not load as one a
    read refused."""
    other = naming.shadow_of("o")
    big = ShadowSet(31, ("r1#0",), 201, 4)

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        held = {SHADOW: SETS, other: (big,)}
        return {s: ShadowSets(held.get(s, ())) for s in shadows}

    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", 4)
    world.items[201] = (E, F, G, H)
    world.own_sets = {(SHADOW, 21)}
    with per_item_scope.bound(_own("human:x")):
        counted = await namespace_labels._with_shadows(ORG, LabelScope(targets=("o",)))
        assert not per_item_scope.uncounted()
        scope = await _read()
        assert per_item_scope.uncounted()
    # The first scope's count loads its set whole, and serves none of it.
    assert counted.own_only == {} and counted.shadows == {}
    # The caller's own rows of 21 are served as with no count before them; 22's set,
    # past the count's own bound, is not loaded, and no read refused it.
    assert scope.own_only == {SHADOW: frozenset({21})} and scope.own_actor == "human:x"
    assert world.loads == [[201], [101]] and world.capped == []


async def test_a_scope_with_no_set_that_carries_items_waits_on_no_other_check(
    world: Any,
) -> None:
    """Another task of the request holds the memo's lock across its load and check: a
    scope with nothing to load answers at once."""
    async with namespace_labels._memo().lock:
        plain = [ShadowSet(24, ("r1#0",))]
        read = namespace_labels._readable_item_sets(ORG, plain, with_items=False)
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


# A request that sends `false`: it serves no item and no row that carries one, and counts.
REFUSED = PerItemScope(Items.NONE, Rows.NONE, own_actor="sa:x", counts=True)


@pytest.mark.parametrize("ceiling_first", [True, False], ids=["ceiling first", "ceiling last"])
async def test_a_none_ceiling_and_a_counting_read_of_one_request_build_scopes_apart(
    world: Any, monkeypatch: pytest.MonkeyPatch, ceiling_first: bool
) -> None:
    """Fails when the request's memo answers a read under a `none` ceiling and a read that
    counts with one scope, though both render under `none`: either the count misses the
    documents of the rows its scope leaves out, or the ceiling's read counts documents of
    sets it never checked."""

    async def no_removals(*_: Any) -> tuple[()]:
        return ()

    async def ceiling() -> LabelScope:
        with label_scope.per_item_ceiling(Rows.NONE):
            return await namespace_labels.request_scope(ORG, ("c",))

    monkeypatch.setattr(namespace_labels.grant_cache, "org_value", no_removals)
    namespace_labels.scope_memo.set(None)
    with per_item_scope.bound(REFUSED):
        if ceiling_first:
            capped = await ceiling()
        counted = await namespace_labels.request_scope(ORG, ("c",))
        if not ceiling_first:
            capped = await ceiling()
    assert capped.left_out == frozenset() and capped.per_item == {}
    assert counted.left_out == {
        per_item_scope.left_out_key(i.mirror, i.source_uri) for i in (A, B, C)
    }
    # Under `none` neither serves a row of a set that carries items.
    assert capped.shadows == counted.shadows == {SHADOW: (24,)} and counted.per_item == {}
    assert world.check.asked == [[A, B, C]] and world.check.counting == [True]


@pytest.mark.parametrize(
    ("op", "counts"),
    [
        ("memory.for_file", False),
        ("session.brief_get", False),
        ("memory.backlinks", False),
        ("knowledge.get", False),
        ("memory.search", True),
        ("context.pack", True),
        ("memory.bulk_get", True),
    ],
)
async def test_only_an_op_whose_answer_carries_the_count_checks_items_for_it(
    world: Any, op: str, counts: bool
) -> None:
    """Fails when a request sent `false` to an op whose answer carries no
    `include_per_item` entry loads and checks its label sets' items to count what it
    leaves out: one whose output has no `applied` (a coding plugin's per-hook read), or
    has one and counts nothing (`knowledge.get`). Or when an op whose answer carries the
    count no longer counts. Neither lets a set that carries items in."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    sent = SimpleNamespace(include_per_item=False)
    gates.per_item(OPERATIONS_BY_NAME[op], None, sent, transport="mcp")
    try:
        scope = await _read()
    finally:
        per_item_scope.clear()
    assert scope.shadows == {SHADOW: (24,)} and scope.per_item == {} and scope.own_only == {}
    assert world.check.counting == ([True] if counts else [])
    assert world.loads == ([[101, 102]] if counts else [])
    left_out = {per_item_scope.left_out_key(i.mirror, i.source_uri) for i in (A, B, C)}
    assert scope.left_out == (left_out if counts else frozenset())


async def _entry_of_a_get(sent: object, *, ceiling: Rows | None = None) -> Any:
    """The scope a `memory.get` sent `sent` takes, read as the op reads it, and the
    `include_per_item` entry of its answer."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    op = OPERATIONS_BY_NAME["memory.get"]
    gates.per_item(op, None, SimpleNamespace(include_per_item=sent), transport="mcp")
    try:
        with (
            per_item_scope.counting_rows(),
            per_item_scope.counting(),
            label_scope.per_item_ceiling(ceiling) if ceiling else nullcontext(),
        ):
            scope = await _read()
        return scope, per_item_scope.applied_entry()
    finally:
        per_item_scope.clear()


@pytest.mark.parametrize(
    ("sent", "ceiling", "left_out"),
    [(False, None, None), ("own", None, None), (False, Rows.NONE, 0)],
    ids=["false", "own", "under a none ceiling"],
)
async def test_unread_label_sets_name_no_count(
    world: Any, monkeypatch: pytest.MonkeyPatch, sent: object, ceiling: Rows | None, left_out: Any
) -> None:
    """Fails when a read that counts what it leaves out answers a number though its label
    sets could not be read: they may carry items whose rows it leaves out unchecked, so
    its entry names no count, as for a set past a bound. Under a `none` ceiling, where no
    item is checked, the count stands."""

    async def unread(org: str, shadows: Any) -> dict[str, ShadowSets]:
        raise ConnectionError("replica down")

    monkeypatch.setattr(namespace_labels, "shadow_sets", unread)
    scope, entry = await _entry_of_a_get(sent, ceiling=ceiling)
    assert scope.shadows_unread and scope.shadows == {} and scope.left_out == frozenset()
    assert entry is not None and entry.left_out == left_out
    assert world.loads == [] and world.check.asked == []


@pytest.mark.parametrize("sent", [False, "own"])
async def test_a_set_refused_for_an_unverified_grant_names_no_count(
    world: Any, monkeypatch: pytest.MonkeyPatch, sent: object
) -> None:
    """Fails when a read that counts what it leaves out answers a number though the gate
    could not verify a grant a set that carries items names: the set is refused, and its
    rows are left out with no check of their items, so its entry names no count."""

    async def row_reach(org: str, name: str, role: Any = None) -> bool | None:
        return None if name == "r1" else False

    monkeypatch.setattr(authz, "row_reach", row_reach)
    scope, entry = await _entry_of_a_get(sent)
    assert scope.shadows_unread and scope.shadows == {} and scope.left_out == frozenset()
    assert entry is not None and entry.left_out is None
    assert world.unverified == 1 and world.check.asked == []


@pytest.mark.parametrize("sent", [False, "own"])
async def test_a_count_checks_no_set_in_the_shadow_of_a_namespace_the_audience_cut(
    world: Any, sent: object
) -> None:
    """Fails when a read that counts what it leaves out, under an audience that cut the
    namespace, as a search's count of what the audience withheld reads it, counts the
    documents of a set that carries items in its shadow, or loads and checks its items for
    the count: no `include_per_item` serves those rows."""
    audience = reach.Reach(org=ORG, audience=reach.parse_audience("group:g"))
    with reach.bound(audience, metered=False):
        reach.note_withheld("c")
        scope, entry = await _entry_of_a_get(sent)
    assert scope.shadows == {SHADOW: (24,)} and scope.left_out == frozenset()
    assert entry is not None and entry.left_out == 0
    assert world.check.asked == [] and world.loads == []


@pytest.mark.parametrize("sent", [False, "own"])
@pytest.mark.parametrize("how", ["unverified", "capped", "unread"])
async def test_the_shadow_of_a_namespace_the_audience_cut_takes_no_count_away(
    world: Any, monkeypatch: pytest.MonkeyPatch, sent: object, how: str
) -> None:
    """Fails when a read that counts what it leaves out, under an audience that cut the
    namespace, names no count for a set of its shadow refused for a grant the gate could
    not verify, for a capped shadow, or for label sets it could not read: no
    `include_per_item` serves those rows, so no count holds them."""

    async def row_reach(org: str, name: str, role: Any = None) -> bool | None:
        return None if name == "r1" else False

    async def capped(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {s: ShadowSets(SETS, capped=True) for s in shadows}

    async def unread(org: str, shadows: Any) -> dict[str, ShadowSets]:
        raise ConnectionError("replica down")

    if how == "unverified":
        monkeypatch.setattr(authz, "row_reach", row_reach)
    else:
        monkeypatch.setattr(namespace_labels, "shadow_sets", capped if how == "capped" else unread)
    audience = reach.Reach(org=ORG, audience=reach.parse_audience("group:g"))
    with reach.bound(audience, metered=False):
        reach.note_withheld("c")
        scope, entry = await _entry_of_a_get(sent)
    assert scope.left_out == frozenset()
    assert entry is not None and entry.left_out == 0
    assert world.check.asked == [] and world.loads == []


async def test_an_op_whose_answer_drops_the_count_still_serves_the_callers_own_rows(
    world: Any,
) -> None:
    """Fails when a request sent `own` to an op whose answer carries no count
    (`memory.for_file`) stops serving the caller's own rows of a set the check admits, or
    checks the other sets' items for a count its answer drops."""
    world.own_sets = {(SHADOW, 21)}
    per_item_scope.bind(_own("human:x"), answers=False)
    try:
        scope = await _read()
    finally:
        per_item_scope.clear()
    assert scope.own_only == {SHADOW: frozenset({21})} and scope.own_actor == "human:x"
    assert scope.shadows == {SHADOW: (24,)} and scope.per_item == {}
    assert world.check.asked == [[A, B]] and world.check.counting == [False]
    assert world.loads == [[101]] and scope.left_out == frozenset()


_FACTS = per_item_scope.RequestFacts(op="memory.instructions_plan", transport="http")


def _removals(monkeypatch: pytest.MonkeyPatch, removals: tuple[Removal, ...] | None) -> None:
    """The org's removal entries as the request reads them; None: they could not be read."""

    async def read(org: str) -> Any:
        return namespace_labels._Removals(removals, unread=removals is None)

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
    assert (scope.items_unchecked, scope.items_past_bound) == (True, False)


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


async def test_a_scope_serving_no_item_checks_its_label_sets_items_apart(world: Any) -> None:
    """Fails when a request that serves no item and counts checks no label set's items for
    its count, so it counts none of the rows it leaves out, or lets a set in by that
    check, or when its checks answer the request's other checks of items (a task line's),
    which under such a scope admit none."""
    world.own_sets = {(SHADOW, 21)}
    with per_item_scope.bound(OWN):
        scope = await _read()
        # The caller's own rows of 21 are served, by the check of the sets holding them.
        assert scope.per_item == {} and scope.own_only == {SHADOW: frozenset({21})}
        assert scope.shadows == {SHADOW: (24,)} and scope.own_actor == "process:sa:w"
        # Every other row of 21 and 22 is left out, and counted by its items.
        assert scope.left_out == {
            per_item_scope.left_out_key(i.mirror, i.source_uri) for i in (A, B, C)
        }
        await namespace_labels.items_admitted(ORG, [A])
    # A scope that serves items checks a label set's items as any other check.
    with per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)):
        await _read()
        await namespace_labels.items_admitted(ORG, [A])
    # The count takes what the own check verified of A and B, and checks C alone.
    assert world.check.asked == [[A, B], [C], [A], [A, B, C]]
    assert world.check.counting == [False, True, False, False]


async def test_a_listing_that_counts_its_rows_checks_no_item_for_a_count(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a scope that a listing counting the rows it leaves out themselves loads
    (`memory.list` sent `false`) counts the documents of those rows too, so its entry
    counts each left-out row twice, or when the request's memo answers another read of the
    request, which counts those documents, with that scope."""

    async def no_removals(*_: Any) -> tuple[()]:
        return ()

    monkeypatch.setattr(namespace_labels.grant_cache, "org_value", no_removals)
    namespace_labels.scope_memo.set(None)
    with per_item_scope.bound(REFUSED):
        with per_item_scope.counting_listed_rows():
            listed = await namespace_labels.request_scope(ORG, ("c",))
        counted = await namespace_labels.request_scope(ORG, ("c",))
    assert listed.left_out == frozenset() and listed.shadows == {SHADOW: (24,)}
    assert counted.left_out == {
        per_item_scope.left_out_key(i.mirror, i.source_uri) for i in (A, B, C)
    }
    assert world.check.asked == [[A, B, C]] and world.check.counting == [True]


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "unverified"])
async def test_a_count_of_label_sets_items_takes_what_a_served_check_verified(
    world: Any, verified: bool
) -> None:
    """Fails when a request that serves no item reads a label set's items again for its
    count after a read under `checking_rows` (a pack's profile section) verified their
    lists, or takes an answer that read could not verify, which would count none of the
    rows it leaves out."""
    world.check.admits = {A, B} if verified else None
    with per_item_scope.bound(OWN):
        with per_item_scope.checking_rows():
            await _read()
        world.check.admits = {A, B}
        scope = await _read()
    # C's list refuses the request either way: only 21's rows count, and none is read.
    assert scope.per_item == {} and scope.shadows == {SHADOW: (24,)}
    assert scope.left_out == {per_item_scope.left_out_key(i.mirror, i.source_uri) for i in (A, B)}
    assert world.check.counting == ([False] if verified else [False, True])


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
