"""The rows that carry per-item entries under a collection limit and under the rows a
request serves (`namespace_labels`, `label_scope`).

Under a limit that refuses the caller, a set whose items' lists admit the caller is read on
the caller's own rows alone (`LabelScope.own_only`), and each read that takes the scope
counts the items the limit refuses and names it, the same whether or not a row matched; a
check that fails, and a set a bound leaves unchecked, name no count, which a read that
counts rows answers even where nothing else counted. A request that serves only its own
rows of items its check admits (an earlier client's keyed read) counts the items of the
sets whose other writers' rows it leaves out; one whose items are `none` and rows its own
checks the sets that hold a row its writer wrote as one that serves items, and serves its
own rows of them alone; one whose items are `none` and that counts checks the lists of
every label set's items for its count apart, as a count does, and counts the documents of
the rows it leaves out, unless it is a listing that counts those rows themselves
(`memory.list`, `per_item_scope.counting_listed_rows`); one that serves no such row and
counts nothing checks none. The count reaches the answer of a read that counts rows
(`per_item_scope.counting_rows` names them; these cases read `memory.list` and
`context.pack`) or of another read of the request that counts, never of a read that counts
nothing. `memory.list` by score with its total, the pinned and recent sections of the
memory stack and `memory.for_file` name `loom.memory`, so they read those rows on the rows
the request's writer wrote, as the recency order of `memory.list` does; the score page and
`memory.for_file` under the Postgres authority look each row's head up under the namespace
it is stored under, a shadow's included, and `memory.for_file` counts a private note of its
namespace's shadow for the team; and the stack's and `memory.for_file`'s statements select
each row's label columns, so each row they and `memory.list` serve is noted on the run's
record with its label set. Every render of a request is bounded by the per-item rows the
request serves (`per_item_scope.rows_served`), which a cached answer keys on, with the
request's writer only where a term binds it. The cases over the listing and bulk
statements, the labels `memory.list` and `memory.bulk_get` answer and the score page's head
lookup are regression cover for what those reads already did."""

from __future__ import annotations

import re
from collections.abc import Hashable, Sequence
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, fail_closed, namespace_labels, reader_identity
from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, ShadowSets, _OrgState
from server.core import label_scope, per_item_scope, pg, request_work
from server.core.label_scope import ItemRef, ItemsChecked, LabelScope, Removal
from server.core.per_item_scope import (
    BULK_LIMIT,
    LIMIT_ANY,
    LIMIT_OFF,
    RECALL_LIMIT,
    Applied,
    CensusClass,
    Items,
    RequestFacts,
    Rows,
)
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.store import pg_memory
from server.memory.store import reads as memory_reads
from server.memory.store.rows import Identity, _hydrate
from tests.unit.ch_fake import RecordingCH
from tests.unit.memory_rows import projection_row

ORG = "acme"
SHADOW = "c~derived"
ME, OTHER = "sa:x", "sa:y"
IDENT = Identity(org=ORG, namespace="c", agent="a", user_id="-", session_id="-")
# Set 24 carries no item; set 21 carries an item of a collection whose limit refuses the
# caller, so it is read only on the rows `ME` wrote.
CLAMPED = LabelScope(
    targets=("c",),
    shadows={SHADOW: (24,)},
    own_only={SHADOW: frozenset({21})},
    own_actor=ME,
    org=ORG,
)
# The label columns a read selects so that its reader notes each row by its set.
LABEL_COLUMNS = "label_set_id, input_namespaces, reach_removed"


# --- A request's scope under a collection limit ---------------------------------------

# A collection whose limit refuses the caller, and one whose limit admits it.
OFF, ANY = "acl-" + "a" * 24, "acl-" + "b" * 24
P, Q = ItemRef(OFF, "https://docs.example.com/p"), ItemRef(ANY, "https://docs.example.com/q")
LIMITS = {
    OFF: dict.fromkeys((RECALL_LIMIT, BULK_LIMIT), LIMIT_OFF),
    ANY: dict.fromkeys((RECALL_LIMIT, BULK_LIMIT), LIMIT_ANY),
}
# 21 carries P, 22 carries Q, 24 carries no item.
SETS = (
    ShadowSet(21, ("r1#0",), 101, 1),
    ShadowSet(22, ("r1#0",), 102, 1),
    ShadowSet(24, ("r1#0",)),
)
ITEMS = {101: (P,), 102: (Q,)}


def _scope(sent: Any = True, cls: CensusClass = CensusClass.RECALL, **facts: Any) -> Any:
    """The per-item scope of a request from `ME` that sent `sent` to an op of `cls`."""
    asked = RequestFacts(**{"op": "context.pack", "transport": "mcp", "own_actor": ME, **facts})
    return per_item_scope.resolve(cls, sent, asked)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The loader of `c`'s scope over `SETS`, whose item check admits the items of
    `admits` and answers apart those a limit of the request's clamp refuses (`LIMITS`), as
    `item_check.check` does, or raises with `fail`. Under a scope whose items are `none` it
    admits none, as the read plan it checks through binds no source there, unless it checks
    them for a count (`label_scope.counts_items`), as the check of a label set's items for
    a request that counts does. The label sets of `own_sets` hold a row `ME` wrote."""
    w = SimpleNamespace(
        admits={P, Q}, fail=False, unverified=0, principal=SimpleNamespace(), own_sets=set()
    )

    async def check(org: str, items: Sequence[ItemRef]) -> ItemsChecked:
        if w.fail:
            raise RuntimeError("directory unreachable")
        scope = per_item_scope.current()
        if scope.items is Items.NONE and not label_scope.counts_items():
            return ItemsChecked(frozenset())
        listed = {i for i in items if i in w.admits}
        refused = {i: per_item_scope.refusing(scope, LIMITS[i.mirror]) for i in listed}
        clamped = {i: limit for i, limit in refused.items() if limit}
        return ItemsChecked(frozenset(listed.difference(clamped)), clamped)

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {s: ShadowSets(SETS if s == SHADOW else ()) for s in shadows}

    async def read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        return [(i, item.mirror, item.source_uri) for i in ids for item in ITEMS.get(i, ())]

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        return name == "r1"

    async def state(org: str) -> _OrgState:
        return _OrgState(settings={}, labelled=frozenset())

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    async def plain(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        return LabelScope(targets=targets)

    async def no_removals(org: str) -> Any:
        return namespace_labels._Removals(())

    def note_answered_unverified() -> None:
        w.unverified += 1

    async def read_own_sets(org: str, actor: str, pairs: Any) -> set[tuple[str, int]]:
        return set(pairs) & w.own_sets if actor == ME else set()

    async def requested(org: str) -> namespace_labels.Requested:
        """No open publication request names the caller."""
        return namespace_labels.NONE_REQUESTED

    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    monkeypatch.setattr(namespace_labels, "_state", state)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "_scope", plain)
    monkeypatch.setattr(namespace_labels, "_removals", no_removals)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: w.principal)
    monkeypatch.setattr(label_scope, "_item_check", check)
    monkeypatch.setattr(fail_closed, "note_answered_unverified", note_answered_unverified)
    monkeypatch.setattr(namespace_labels, "_read_own_sets", read_own_sets)
    monkeypatch.setattr(namespace_labels, "requested", requested)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    return w


def _row(namespace: str, label: int, actor: str) -> dict[str, Any]:
    return {"namespace": namespace, "label_set_id": label, "reach_removed": [], "actor": actor}


async def _read(
    world: Any,
    rows: Sequence[dict[str, Any]],
    scope: Any = None,
    *,
    documents: Sequence[Hashable] | None = None,
    listing: bool = True,
    rows_listed: bool = False,
) -> tuple[list[dict[str, Any]], Applied | None]:
    """One request that takes the label scope of `c` and keeps the rows of `rows` it admits
    on `loom.memory`, with its answer's `include_per_item` entry. `listing`: the read's
    answer counts the rows its scope leaves out (`per_item_scope.counting_rows`), as
    `memory.keys`'s does. `rows_listed`: it is a listing that counts those rows themselves
    under `own` and `none` (`per_item_scope.counting_listed_rows`), as `memory.list` is.
    `documents`: another read of the request counts what its scope leaves out, as a pack's
    knowledge section does, and left these copies out."""
    namespace_labels.items_memo.set((world.principal, namespace_labels.ItemMemo()))
    namespace_labels.scope_memo.set(None)
    with per_item_scope.bound(scope or _scope()):
        if documents is not None:
            per_item_scope.note_left_out(documents)
        with (
            per_item_scope.counting_rows() if listing else nullcontext(),
            per_item_scope.counting_listed_rows() if rows_listed else nullcontext(),
        ):
            label = await namespace_labels.request_scope(ORG, ("c",))
        kept = [r for r in rows if label_scope.admits(r, label, table="loom.memory")]
        return kept, per_item_scope.applied_entry()


def _left_out(item: ItemRef) -> Hashable:
    return per_item_scope.left_out_key(item.mirror, item.source_uri)


async def test_a_clamped_request_reads_the_same_entry_whether_a_labelled_row_matched(
    world: Any,
) -> None:
    """Fails when the count or the named limit follows the rows a read found: the entry of
    a caller would tell whether a refused collection holds content that matches it."""
    matched, with_match = await _read(world, [_row(SHADOW, 21, OTHER), _row("c", 0, OTHER)])
    unmatched, without = await _read(world, [_row("c", 0, OTHER)])
    assert matched == unmatched == [_row("c", 0, OTHER)]
    assert with_match == without
    assert with_match is not None
    assert (with_match.reason, with_match.setting, with_match.left_out) == (
        "clamped",
        RECALL_LIMIT,
        1,
    )
    # The caller's own row of the refused set is read, and a set the limit admits is read
    # on every row; the entry is the same.
    rows = [_row(SHADOW, 21, ME), _row(SHADOW, 22, OTHER)]
    own, entry = await _read(world, rows)
    assert own == rows and entry == with_match


async def test_a_caller_no_list_admits_answers_alike_whether_or_not_a_row_matched(
    world: Any,
) -> None:
    """Fails when the answer tells whether a row matched a set whose items no list admits
    the caller: the set is read on no row, and no limit took it out of the scope, so the
    answer counts nothing either way."""
    world.admits = set()
    kept, with_match = await _read(world, [_row(SHADOW, 21, OTHER), _row(SHADOW, 21, ME)])
    _, without = await _read(world, [])
    assert kept == [] and with_match == without
    _, counted = await _read(world, [_row(SHADOW, 21, OTHER)], documents=())
    assert counted is not None and (counted.reason, counted.left_out) == ("left_out", 0)


async def test_a_limit_that_admits_the_caller_clamps_nothing(world: Any) -> None:
    kept, entry = await _read(world, [_row(SHADOW, 21, OTHER)], _scope(caller_kind="dashboard"))
    # A dashboard session is not clamped and its answer carries no entry.
    assert kept == [_row(SHADOW, 21, OTHER)] and entry is None


async def test_a_check_that_fails_reads_no_per_item_set_and_names_no_count(world: Any) -> None:
    """Fails when a check that could not read the limits lets a per-item set be read, or
    leaves the count exact: the rows it hides are the server's answer, which no count
    holds."""
    world.fail = True
    rows = [_row(SHADOW, 21, ME), _row(SHADOW, 22, ME), _row(SHADOW, 24, OTHER)]
    kept, entry = await _read(world, rows, documents=())
    assert kept == [_row(SHADOW, 24, OTHER)] and world.unverified == 1
    assert entry is not None and entry.left_out is None


@pytest.mark.parametrize(
    "cause", ["failed", "SHADOW_IDS_BOUND_MAX", "LABEL_ITEM_ROWS_LOADED_MAX", "capped"]
)
async def test_a_listing_whose_scope_left_rows_out_unchecked_names_no_count(
    world: Any, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """Fails when a read whose answer counts the rows its scope leaves out (`memory.list`),
    and no other read of the request, answers no entry once the scope's load left rows out
    unchecked and counted none: a check that fails, every set that carries items past a
    bound, or the refused set past a capped shadow's loaded sets. The answer would read as
    served as asked though rows were hidden."""
    if cause == "failed":
        world.fail = True
    elif cause == "capped":

        async def capped(org: str, shadows: Any) -> dict[str, ShadowSets]:
            return {s: ShadowSets(SETS[2:] if s == SHADOW else (), capped=True) for s in shadows}

        async def no_person(*_: Any) -> tuple[str, str, str]:
            return "", "", ""

        monkeypatch.setattr(namespace_labels, "shadow_sets", capped)
        # A capped shadow's statement judges sets that may name a person.
        monkeypatch.setattr(namespace_labels, "_person_context", no_person)
        monkeypatch.setattr(reader_identity, "writer_identity", lambda *_, **__: "")
    else:
        monkeypatch.setattr(label_scope, cause, 0)
    kept, entry = await _read(world, [_row(SHADOW, 21, OTHER)])
    assert kept == [] and entry is not None
    assert (entry.reason, entry.left_out) == ("left_out", None)


async def test_a_read_that_counts_nothing_answers_no_entry_under_a_limit(world: Any) -> None:
    """Fails when a read whose answer counts nothing (`knowledge.get`) answers the entry
    because its label scope holds a set a limit refuses; the items still join the count of
    another read of the request that counts."""
    rows = [_row(SHADOW, 21, OTHER)]
    _, alone = await _read(world, rows, listing=False)
    assert alone is None
    _, beside = await _read(world, rows, listing=False, documents=())
    assert beside is not None and (beside.reason, beside.left_out) == ("clamped", 1)


# An HTTP `memory.get` from a client that names no build: every item the check admits,
# the caller's own rows of them.
EARLIER_KEYED = {"op": "memory.get", "transport": "http"}


async def test_an_earlier_clients_keyed_read_counts_the_documents_of_the_rows_it_leaves_out(
    world: Any,
) -> None:
    """Fails when a request whose check admits P and Q, and which serves only the caller's
    own rows of them, leaves the other writers' rows out uncounted: a read of the request
    that counts (a search's documents) would answer its count as exact. Each document
    counts once, the same whether or not a row of it matched, and once beside a copy of it
    another read left out; the keyed read alone counts nothing and answers no entry."""
    scope = _scope(None, CensusClass.READ, **EARLIER_KEYED)
    rows = [_row(SHADOW, 21, ME), _row(SHADOW, 22, OTHER), _row(SHADOW, 24, OTHER)]
    served, alone = await _read(world, rows, scope, listing=False)
    assert served == [_row(SHADOW, 21, ME), _row(SHADOW, 24, OTHER)] and alone is None
    _, counted = await _read(world, rows, scope, listing=False, documents=())
    _, unmatched = await _read(world, [], scope, listing=False, documents=())
    assert counted == unmatched
    assert counted is not None and (counted.reason, counted.left_out) == ("left_out", 2)
    r = ItemRef(ANY, "https://docs.example.com/r")
    _, both = await _read(world, rows, scope, listing=False, documents=[_left_out(P), _left_out(r)])
    assert both is not None and both.left_out == 3


@pytest.mark.parametrize(
    ("sent", "cls", "kept"),
    [
        pytest.param(False, CensusClass.RECALL, [], id="false"),
        pytest.param(None, CensusClass.RECALL, [], id="recall unsent"),
        pytest.param("own", CensusClass.READ, [_row(SHADOW, 21, ME)], id="own"),
        pytest.param(None, CensusClass.BULK, [_row(SHADOW, 21, ME)], id="bulk unsent"),
    ],
)
async def test_a_request_at_false_or_own_counts_the_documents_of_the_rows_it_leaves_out(
    world: Any, sent: Any, cls: CensusClass, kept: list[dict[str, Any]]
) -> None:
    """Fails when a request whose items are `none` serves another writer's row that carries
    an item, serves none of its own under `own` of a set that holds one, or leaves the other
    rows of a set the caller's check admits out uncounted and answers its count as exact:
    each of P and Q counts once, the same whether or not a row of them matched, and a
    document another read left out as a copy counts once too. Under `own` it checks the
    items of the sets that hold a row its writer wrote as a request that serves them, and
    reads those on its own rows alone. A listing that counts the rows it leaves out
    themselves (`memory.list`) counts none of their documents."""
    world.own_sets = {(SHADOW, 21)}
    rows = [_row(SHADOW, 21, ME), _row(SHADOW, 22, OTHER), _row(SHADOW, 24, OTHER)]
    served, entry = await _read(world, rows, _scope(sent, cls))
    _, unmatched = await _read(world, [_row(SHADOW, 24, OTHER)], _scope(sent, cls))
    assert served == [*kept, _row(SHADOW, 24, OTHER)] and entry == unmatched
    assert entry is not None and (entry.reason, entry.left_out) == ("left_out", 2)
    r = ItemRef(ANY, "https://docs.example.com/r")
    _, both = await _read(world, rows, _scope(sent, cls), documents=[_left_out(P), _left_out(r)])
    assert both is not None and both.left_out == 3
    listed, entry = await _read(world, rows, _scope(sent, cls), rows_listed=True)
    assert listed == served and entry is None


@pytest.mark.parametrize(
    "cause", ["SHADOW_IDS_BOUND_MAX", "LABEL_ITEM_ROWS_LOADED_MAX", "unread item sets", "failed"]
)
async def test_a_request_whose_items_are_none_names_no_count_once_rows_go_unchecked(
    world: Any, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """Fails when a request whose items are `none` keeps its count exact once a set a bound
    leaves unchecked, an item set it could not read or a check that fails left rows out
    that no check judged, or serves another writer's row of such a set. A listing that
    counts the rows it leaves out themselves (`memory.list`) checks no item of a set its
    writer holds no row of: no read of it serves a row of that set, so none of those marks
    its count incomplete, and another read's count stays exact."""
    if cause == "failed":
        world.fail = True
    elif cause == "unread item sets":

        async def down(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
            raise ConnectionError("replica down")

        monkeypatch.setattr(namespace_labels, "_read_item_sets", down)
    else:
        monkeypatch.setattr(label_scope, cause, 1)
    rows = [_row(SHADOW, 21, ME), _row(SHADOW, 22, OTHER), _row(SHADOW, 24, OTHER)]
    scope = _scope("own", CensusClass.READ)
    listed, entry = await _read(world, rows, scope, documents=(), rows_listed=True)
    assert listed == [_row(SHADOW, 24, OTHER)] and world.unverified == 0
    assert entry is not None and (entry.reason, entry.left_out) == ("left_out", 0)
    served, entry = await _read(world, rows, scope, documents=())
    assert _row(SHADOW, 22, OTHER) not in served and _row(SHADOW, 24, OTHER) in served
    assert entry is not None and (entry.reason, entry.left_out) == ("left_out", None)


@pytest.mark.parametrize("cause", ["unread item sets", "failed"])
async def test_a_request_whose_own_rows_go_unchecked_names_no_count(
    world: Any, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """Fails when a request that serves its own rows answers an exact count after it left
    some of them out unchecked: an item set it could not read, or a check that failed, of
    a set that holds a row its writer wrote."""
    if cause == "failed":
        world.fail = True
    else:

        async def down(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
            raise ConnectionError("replica down")

        monkeypatch.setattr(namespace_labels, "_read_item_sets", down)
    world.own_sets = {(SHADOW, 21)}
    rows = [_row(SHADOW, 21, ME), _row(SHADOW, 22, OTHER), _row(SHADOW, 24, OTHER)]
    served, entry = await _read(world, rows, _scope("own", CensusClass.READ), documents=())
    assert served == [_row(SHADOW, 24, OTHER)]
    assert entry is not None and entry.left_out is None


@pytest.mark.parametrize(
    ("sent", "cls", "rows_listed"),
    [
        pytest.param(None, CensusClass.RENDERED, False, id="rendered"),
        pytest.param(False, CensusClass.BULK, True, id="listing at false"),
    ],
)
async def test_a_request_that_serves_no_per_item_row_and_counts_nothing_checks_no_item(
    world: Any, sent: Any, cls: CensusClass, rows_listed: bool
) -> None:
    """Fails when a rendered read, which serves no row carrying items and counts nothing,
    or a listing at `false`, which counts the rows it leaves out themselves, checks every
    such set's items: the check is spent on a count no answer carries."""
    world.fail = True
    rows = [_row(SHADOW, 21, ME), _row(SHADOW, 24, OTHER)]
    kept, entry = await _read(world, rows, _scope(sent, cls), rows_listed=rows_listed)
    assert kept == [_row(SHADOW, 24, OTHER)] and world.unverified == 0 and entry is None


@pytest.mark.parametrize("bound", ["SHADOW_IDS_BOUND_MAX", "LABEL_ITEM_ROWS_LOADED_MAX"])
async def test_a_set_a_bound_leaves_unchecked_names_no_count(
    world: Any, monkeypatch: pytest.MonkeyPatch, bound: str
) -> None:
    """Fails when a set past the shadow's id bound or the request's item-row bound, refused
    unchecked, leaves a clamped count exact: its rows are left out and no check counted
    them."""
    monkeypatch.setattr(label_scope, bound, 1)
    rows = [_row(SHADOW, 21, ME), _row(SHADOW, 22, OTHER)]
    _, entry = await _read(world, rows)
    assert entry is not None and (entry.reason, entry.left_out) == ("clamped", None)


async def test_a_scope_loaded_for_every_row_is_kept_apart_from_the_requests(world: Any) -> None:
    """Fails when the scope a read loads under a block bound for every row (a profile's
    sections) answers the request's own reads: they would count none of the rows the
    request leaves out."""
    scope = _scope(None, CensusClass.READ, **EARLIER_KEYED)
    namespace_labels.items_memo.set((world.principal, namespace_labels.ItemMemo()))
    namespace_labels.scope_memo.set(None)
    with per_item_scope.bound(scope), per_item_scope.counting_rows():
        with per_item_scope.bound(replace(scope, rows=Rows.ADMITTED)):
            every = await namespace_labels.request_scope(ORG, ("c",))
        own = await namespace_labels.request_scope(ORG, ("c",))
        entry = per_item_scope.applied_entry()
    assert every.per_item == own.per_item and not every.left_out
    assert own.left_out == {_left_out(P), _left_out(Q)}
    assert entry is not None and entry.left_out == 2


async def test_memory_list_and_context_pack_count_the_rows_their_scopes_leave_out(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `memory.list` or `context.pack` reads outside `counting_rows`: under a
    limit, a pack of its memories alone, or a list, would answer no entry though its label
    scope left a labelled memory out; a pack's left-out copy of P counts once beside the
    rows."""
    from server.memory.api.models_context import ContextPackInput
    from server.memory.api.models_crud import MemoryListInput, MemoryListOutput
    from server.memory.app import context_pack, query

    async def listed(_input: Any) -> MemoryListOutput:
        await namespace_labels.request_scope(ORG, ("c",))
        return MemoryListOutput(entries=[], truncated=False)

    counted: list[Hashable] = []

    async def packed(_input: Any) -> Any:
        if counted:
            with per_item_scope.counting():
                per_item_scope.note_left_out(counted)
        await namespace_labels.request_scope(ORG, ("c",))
        output = SimpleNamespace(coverage=None)

        async def current() -> Any:
            return output

        return SimpleNamespace(current=current, publication_proofs=tuple)

    monkeypatch.setattr(query, "_list_op", listed)
    monkeypatch.setattr(context_pack, "run_checked_pack", packed)

    async def entry(sent: Any, cls: CensusClass, call: Any) -> Applied | None:
        namespace_labels.items_memo.set((world.principal, namespace_labels.ItemMemo()))
        namespace_labels.scope_memo.set(None)
        with per_item_scope.bound(_scope(sent, cls)):
            await call
            return per_item_scope.applied_entry()

    listing = MemoryListInput(org=ORG, namespace="c", agent="a")
    listed_entry = await entry(True, CensusClass.BULK, query.handle_memory_list_op(listing))
    assert listed_entry is not None
    assert (listed_entry.setting, listed_entry.left_out) == (BULK_LIMIT, 1)
    # Under `own` the list counts the rows it leaves out themselves (`rows_left_out`), so
    # its label scope counts none of their documents.
    assert await entry("own", CensusClass.BULK, query.handle_memory_list_op(listing)) is None
    pack = ContextPackInput(org=ORG, namespace="c", agent="a", query="q")
    alone = await entry(True, CensusClass.RECALL, context_pack.handle_context_pack(pack))
    assert alone is not None and (alone.setting, alone.left_out) == (RECALL_LIMIT, 1)
    counted.append(_left_out(P))
    beside = await entry(True, CensusClass.RECALL, context_pack.handle_context_pack(pack))
    assert beside == alone


@pytest.fixture
def clamped(monkeypatch: pytest.MonkeyPatch) -> LabelScope:
    """The request's scope of `c` is `CLAMPED`."""

    async def load(_org: str, _targets: tuple[str, ...] | None) -> LabelScope:
        return CLAMPED

    monkeypatch.setattr(label_scope, "_loader", load)
    return CLAMPED


def _reads_own(params: dict[str, Any]) -> bool:
    """Whether a statement's condition reads set 21 on the caller's own rows alone."""
    return (params["ls_l0"], params["ls_l0_k"], params["ls_o"]) == ([24], [21], ME)


def _own_row(**cols: Any) -> dict[str, Any]:
    """The caller's own row of `c~derived` under set 21."""
    return projection_row(
        org=ORG, namespace=SHADOW, memory_key="k", agent="a", actor=ME, label_set_id=21, **cols
    )


async def test_the_stack_reads_the_callers_own_rows_of_a_clamped_set(
    clamped: LabelScope, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the stack's pinned or recent section leaves out the caller's own row of a
    set a limit refuses, which `memory.list` and `memory.get` serve, or serves it without
    its label columns: the run's record would fall back on every readable set of the
    shadow rather than hold the served row's."""
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import stack

    async def same_rows(_org: str, rows: list[Any], *, requested: bool) -> tuple[list[Any], int]:
        # a stack section serves its holder a requested version: its head filter reads alike
        assert requested is True
        return rows, 0

    monkeypatch.setattr(stack, "current_file_rows", same_rows)
    ch = RecordingCH(strict=False).on("FROM loom.memory FINAL", [_own_row(pinned=1)])
    request = MemoryStackInput(org=ORG, namespace="c", agent="a")
    with request_work.collect_served() as served:
        await stack._stack_pinned(ch, request, stack._StackFill(budget=4000))
        await stack._stack_recent(ch, request, stack._StackFill(budget=4000))
    pinned, recent = ch.statements("FROM loom.memory FINAL")
    assert _reads_own(pinned.params) and pinned.params["lk_n"] == ["c", SHADOW]
    assert _reads_own(recent.params)
    assert all("label_set_id, reach_removed" in s.sql for s in (pinned, recent))
    assert served.label_sets == {(SHADOW, 21)} and not served.fallback_shadows


async def test_for_file_reads_the_callers_own_rows_of_a_clamped_set(
    clamped: LabelScope, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `memory.for_file`, the plugins' per-file read, renders its label terms
    with no writer column: under a limit that refuses the caller it would serve none of
    the caller's own rows of the refused collection, which `memory.list` serves."""
    from server.memory.api.models_for_file import MemoryForFileInput
    from server.memory.app import for_file
    from server.memory.app.instruction_hide import NOTHING

    async def nothing_stated(*_: Any, **__: Any) -> Any:
        return NOTHING

    ch = RecordingCH(strict=False)
    monkeypatch.setattr(for_file, "get_client", lambda: ch)
    monkeypatch.setattr(for_file, "present_refs", nothing_stated)
    asked = MemoryForFileInput(org=ORG, namespace="c", path="src/a.py")
    with per_item_scope.bound(_scope()):
        await for_file.handle_memory_for_file(asked)
    read, *_ = ch.statements("FROM loom.memory FINAL")
    assert _reads_own(read.params) and SHADOW in read.params["lk_n"]


@pytest.mark.parametrize("authority", [False, True], ids=["clickhouse", "postgres"])
async def test_for_file_serves_a_shadow_row_with_its_label_set(
    clamped: LabelScope, monkeypatch: pytest.MonkeyPatch, authority: bool
) -> None:
    """Fails when `memory.for_file` serves a row without its label columns or under its
    target's name: the run's record would note it as a row of the target, with no label
    set, so a write drawn from the listing would not carry the row's items; and under the
    Postgres authority the head of a shadow row, looked up under its target's name, is not
    found, so the row is dropped."""
    from server.memory.api.models_for_file import MemoryForFileInput
    from server.memory.app import for_file
    from server.memory.app.instruction_hide import NOTHING

    async def nothing_stated(*_: Any, **__: Any) -> Any:
        return NOTHING

    asked_heads: list[Any] = []

    async def guidance_heads(keys: list[Any], **_: Any) -> dict[Any, dict[str, Any]]:
        asked_heads.extend(keys)
        return {k: {**row, "status": "active"} for k in keys if k[1] == SHADOW}

    row = _own_row(files=["src/a.py"])
    row |= {"status_text": "active", "matched_files": ["src/a.py"], "value_truncated": 0}
    ch = RecordingCH(strict=False).on("FROM loom.memory FINAL", [row])
    monkeypatch.setattr(for_file, "get_client", lambda: ch)
    monkeypatch.setattr(for_file, "present_refs", nothing_stated)
    monkeypatch.setattr(pg, "enabled", lambda: authority)
    monkeypatch.setattr(memory_reads, "guidance_heads", guidance_heads)
    asked = MemoryForFileInput(org=ORG, namespace="c", path="src/a.py")
    with per_item_scope.bound(_scope()), request_work.collect_served() as served:
        out = await for_file.handle_memory_for_file(asked)
    (read,) = ch.statements("FROM loom.memory FINAL")
    assert "namespace, user_id" in read.sql and "label_set_id, reach_removed" in read.sql
    assert [h.memory_key for h in out.hits] == ["k"]
    assert served.label_sets == {(SHADOW, 21)}
    assert not (served.fallback_shadows or served.fallback_targets)
    assert asked_heads == ([(ORG, SHADOW, "a", "-", "-", "k")] if authority else [])


async def test_for_file_counts_a_private_note_of_the_namespaces_shadow_for_the_team(
    clamped: LabelScope, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the team's part of a `memory.for_file` answer, what a ledger row filed in
    the namespace counts, drops a private note stored in the namespace's derived shadow as
    a note of another namespace: the row is of the namespace the request names."""
    from server.memory.api.models_for_file import MemoryForFileInput
    from server.memory.app import for_file, private_notes
    from server.memory.app.instruction_hide import NOTHING
    from server.memory.domain.record_kinds import PRIVATE_TO

    async def nothing_stated(*_: Any, **__: Any) -> Any:
        return NOTHING

    row = _own_row(files=["src/a.py"], tags=[f"{PRIVATE_TO}team"])
    row |= {"status_text": "active", "matched_files": ["src/a.py"], "value_truncated": 0}
    ch = RecordingCH(strict=False).on("FROM loom.memory FINAL", [row])
    monkeypatch.setattr(for_file, "get_client", lambda: ch)
    monkeypatch.setattr(for_file, "present_refs", nothing_stated)
    asked = MemoryForFileInput(org=ORG, namespace="c", path="src/a.py")
    with per_item_scope.bound(_scope()):
        out = await for_file.handle_memory_for_file(asked)
    assert [(h.memory_key, h.namespace, h.private) for h in out.hits] == [("k", SHADOW, True)]
    assert private_notes.team_part(out) is out


async def test_a_bulk_key_read_serves_each_row_with_its_label_columns(clamped: LabelScope) -> None:
    """Fails when `memory.bulk_get`'s fetch, which also serves a search's bodies and
    `procedure.match`, serves a row without its label columns: its reader would note the
    row without its set, and the run's record would fall back on every readable set."""
    from server.memory.app.read_receipts import note_row

    row = _own_row()
    head = {c: row[c] for c in ("memory_id", "version", "agent", "user_id", "session_id")}
    head |= {"memory_key": "k", "created_at": row["created_at"]}
    ch = RecordingCH().on("FROM loom.memory FINAL", [head]).on("FROM loom.memory\n", [row])
    got = await memory_reads.get_many_by_keys(IDENT, ["k"], scope=WHOLE_NAMESPACE, ch=ch)
    assert [r.memory_key for r in got] == ["k"]
    _, fetch = ch.calls
    assert LABEL_COLUMNS in fetch.sql
    with request_work.collect_served() as served:
        note_row(got[0])
    assert served.label_sets == {(SHADOW, 21)} and not served.fallback_shadows


async def test_bulk_get_answers_each_rows_label(
    clamped: LabelScope, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `memory.bulk_get` answers a labelled row with `label: null`: each entry
    answers its label's namespaces and the removals that lapsed for a reader of their
    namespace, as `memory.get` answers them."""
    import server.memory.store as memory_repo
    from server.memory.api.models_bulk import MemoryBulkGetInput
    from server.memory.app import labels, query

    row = _own_row(input_namespaces=["r1#0"], reach_removed=["news#0:everyone"])
    head = {c: row[c] for c in ("memory_id", "version", "agent", "user_id", "session_id")}
    head |= {"memory_key": "k", "created_at": row["created_at"]}

    def selected(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """The row with the columns the fetch selects, as the store answers it."""
        listed = sql.split("FROM", 1)[0]
        return [{c: v for c, v in row.items() if re.search(rf"\b{c}\b", listed)}]

    async def nothing(*a: Any, **kw: Any) -> dict[str, Any]:
        return {}

    async def same(rows: list[Any], **kw: Any) -> list[Any]:
        return rows

    async def lapses(org: str, target: str) -> dict[str, tuple[Removal, str]]:
        r = Removal(target=target, namespace="news", incarnation=0, rule="everyone")
        return {r.entry: (r, "everyone_revoked")}

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        return name == "news"

    ch = RecordingCH(strict=False).on("FROM loom.memory FINAL", [head])
    ch.on("FROM loom.memory\n", selected)
    monkeypatch.setattr(memory_reads, "_default_client", lambda: ch)
    monkeypatch.setattr(memory_repo, "overlay_usage_totals_many", same)
    for name in ("_canonical_keys_for_rows", "shown_successors", "mark_protected"):
        monkeypatch.setattr(query, name, nothing)
    monkeypatch.setattr(query._audit, "emit_many", nothing)
    monkeypatch.setattr(labels.namespace_labels, "lapses", lapses)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    asked = MemoryBulkGetInput(org=ORG, namespace="c", agent="a", memory_keys=["k"])
    label = (await query.handle_memory_bulk_get(asked)).results["k"].label
    assert label is not None and label.namespaces == ["r1"]
    assert [(e.namespace, e.reason) for e in label.lapsed] == [("news", "everyone_revoked")]


async def test_a_listing_selects_each_rows_label_columns(clamped: LabelScope) -> None:
    """Fails when a listing serves the caller's own rows without their label columns, which
    the reader that serves a row answers its label from and notes it by
    (`read_receipts.note_served_rows`); the listing notes nothing itself."""
    ch = RecordingCH(strict=False)
    with request_work.collect_served() as served:
        for preview in (False, True):
            await memory_reads.list_by_namespace(
                IDENT, ch=ch, scope=WHOLE_NAMESPACE, preview=preview
            )
    assert served.label_sets == set() and not served.fallback_shadows
    assert len(ch.calls) == 2
    for statement in ch.calls:
        assert LABEL_COLUMNS in statement.sql and _reads_own(statement.params)


async def test_the_memory_list_notes_the_label_set_of_each_row_it_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `memory.list` records none of the sets of the rows it served, whose label
    columns it read: the run's record would fall back on every readable set, and a later
    write would carry items no read served. Each entry answers its label."""
    from server.memory import store as memory_repo
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import labels, query

    mine = {"label_set_id": 21, "input_namespaces": ["r1#0"]}
    rows = [
        _hydrate(projection_row(org=ORG, namespace=SHADOW, memory_key="mine", **mine)),
        _hydrate(
            projection_row(org=ORG, namespace="c", memory_key="plain", reach_removed=["r1#0"])
        ),
    ]

    async def listed(identity: Any, **kw: Any) -> list[Any]:
        return rows

    async def nothing(*a: Any, **kw: Any) -> Any:
        return None

    async def none_hidden(*a: Any, **kw: Any) -> dict[str, Any]:
        return {}

    async def counts(*a: Any, **kw: Any) -> tuple[int, int]:
        return len(rows), len(rows)

    async def version(org: str, namespace: str, **kw: Any) -> int:
        return 0

    async def no_lapses(org: str, target: str) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(memory_repo, "namespace_version", version)
    monkeypatch.setattr(memory_repo, "list_by_namespace", listed)
    monkeypatch.setattr(query, "_list_counts", counts)
    monkeypatch.setattr(query, "_hidden_under_prefix", none_hidden)
    monkeypatch.setattr(query, "_instruction_refs", none_hidden)
    monkeypatch.setattr(query, "apply_page_trust", nothing)
    monkeypatch.setattr(query, "mark_protected", nothing)
    monkeypatch.setattr(labels.namespace_labels, "lapses", no_lapses)
    listing = MemoryListInput(org=ORG, namespace="c", agent="a")
    with request_work.collect_served() as served:
        out = await query._handle_memory_list(listing, None)
    assert [e.memory_key for e in out.entries] == ["mine", "plain"]
    assert [e.label and e.label.namespaces for e in out.entries] == [["r1"], None]
    assert served.label_sets == {(SHADOW, 21)} and not served.fallback_shadows
    assert served.namespaces == {"c"}
    assert served.removals == {label_scope.removal_holder("r1#0")}


# The caller's own row of the clamped set, as the score page selects it.
SCORED = _own_row(input_namespaces=["r1#0"])


async def _score_list(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, RecordingCH, Any]:
    """`memory.list` by score of `c` over a page of `SCORED`, with its statements and what
    its run's record noted."""
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import labels, query

    async def nothing(*a: Any, **kw: Any) -> Any:
        return None

    async def no_refs(*a: Any, **kw: Any) -> dict[str, Any]:
        return {}

    ch = RecordingCH(strict=False).on("value_preview AS value", [SCORED])
    ch.on("count()", [{"n": 1}])
    monkeypatch.setattr(query, "get_client", lambda: ch)
    monkeypatch.setattr(query, "_instruction_refs", no_refs)
    monkeypatch.setattr(query, "apply_page_trust", nothing)
    monkeypatch.setattr(query, "mark_protected", nothing)
    monkeypatch.setattr(labels.namespace_labels, "lapses", no_refs)
    listing = MemoryListInput(org=ORG, namespace="c", agent="a", sort_by="score")
    with request_work.collect_served() as served:
        out = await query._handle_memory_list(listing, None)
    return out, ch, served


async def test_the_score_list_reads_the_callers_own_rows_with_their_labels(
    clamped: LabelScope, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `memory.list` by score or its total leaves out the caller's own rows the
    recency order serves, so that the two orders of one op list different rows; or when the
    score page serves a row without its label, or leaves its set off the run's record."""
    out, ch, served = await _score_list(monkeypatch)
    assert [e.memory_key for e in out.entries] == ["k"] and out.total == 1
    assert [e.label and e.label.namespaces for e in out.entries] == [["r1"]]
    page, total = ch.statements("FROM loom.memory FINAL")
    assert _reads_own(page.params) and _reads_own(total.params)
    assert f"namespace, {LABEL_COLUMNS}" in page.sql
    assert served.label_sets == {(SHADOW, 21)} and not served.fallback_shadows


async def test_the_authority_serves_a_shadow_row_on_the_score_page(
    clamped: LabelScope, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the score page under the Postgres authority looks a shadow row's head up
    under its target's name: no head is found there, so a row the recency order serves is
    dropped from the score order. The row takes its head's usage counters."""
    asked: list[Any] = []

    async def heads_by_keys(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        asked.extend(keys)
        return {k: SCORED | {"recall_count": 7} for k in keys if k[1] == SHADOW}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    out, _, served = await _score_list(monkeypatch)
    assert asked == [(ORG, SHADOW, "a", "-", "-", "k")]
    assert [(e.memory_key, e.recall_count) for e in out.entries] == [("k", 7)]
    assert served.label_sets == {(SHADOW, 21)}


# --- The rows a request serves bound every render -------------------------------------


def _held() -> LabelScope:
    """A scope of `c` reading set 24, which carries no item, and set 21, whose items every
    list admits, beside the request's writer, as the loader builds it."""
    return LabelScope(
        targets=("c",),
        shadows={SHADOW: (24, 21)},
        per_item={SHADOW: frozenset({21})},
        own_actor=ME,
        org=ORG,
    )


def _render(scope: LabelScope, **kw: Any) -> dict[str, Any]:
    params: dict[str, Any] = {}
    label_scope.namespaces_sql(scope, params, **kw)
    return params


@pytest.mark.parametrize(
    ("sent", "cls", "facts", "mode"),
    [
        pytest.param(False, CensusClass.RECALL, {}, Rows.NONE, id="false"),
        pytest.param(None, CensusClass.RECALL, {}, Rows.NONE, id="recall unsent"),
        pytest.param(None, CensusClass.BULK, {}, Rows.OWN, id="bulk unsent"),
        pytest.param("own", CensusClass.READ, {}, Rows.OWN, id="own"),
        pytest.param(True, CensusClass.READ, {}, Rows.ADMITTED, id="true"),
        pytest.param(
            None,
            CensusClass.READ,
            {"op": "memory.get", "transport": "http"},
            Rows.OWN,
            id="an earlier client's keyed read",
        ),
    ],
)
def test_a_request_renders_under_the_rows_it_reads(
    sent: Any, cls: CensusClass, facts: dict[str, Any], mode: Rows
) -> None:
    """Fails when a render reads more per-item rows than its request does: an earlier
    client's `memory.get`, whose request serves only the caller's own rows, would serve a
    row another writer labelled with an item the caller's check admits."""
    rows = [_row(SHADOW, 21, OTHER), _row(SHADOW, 21, ME), _row(SHADOW, 24, OTHER)]
    with per_item_scope.bound(_scope(sent, cls, **facts)):
        assert per_item_scope.rows_served() == mode
        assert _render(_held()) == _render(_held(), per_item=mode)
        own = _render(_held(), table="loom.memory")
        assert own == _render(_held(), per_item=mode, table="loom.memory")
        assert label_scope.read_names(_held()) == label_scope.read_names(_held(), mode)
        # A read that asks for fewer rows than the request reads gets them.
        assert _render(_held(), per_item=Rows.NONE)["ls_l0"] == [24]
        kept = [r for r in rows if label_scope.admits(r, _held(), table="loom.memory")]
    assert (own["ls_l0"], own.get("ls_l0_k")) == {
        Rows.ADMITTED: ([24, 21], None),
        Rows.OWN: ([24], [21]),
        Rows.NONE: ([24], None),
    }[mode]
    assert kept == {Rows.ADMITTED: rows, Rows.OWN: rows[1:], Rows.NONE: rows[2:]}[mode]


def test_outside_a_request_the_render_is_the_reads_own() -> None:
    per_item_scope.clear()
    assert per_item_scope.rows_served() == Rows.ADMITTED
    assert _render(_held())["ls_l0"] == [24, 21]
    assert _render(_held(), per_item=Rows.NONE)["ls_l0"] == [24]


def test_requests_that_read_different_rows_key_their_answers_apart() -> None:
    """Fails when a cached answer keyed by the scope alone is shared by two requests of one
    principal that read different per-item rows: one at `own` would be served what one at
    `admitted` read. A scope with no set that carries items reads the same rows under
    every mode, so its requests share one key."""
    keys, plain = {}, set()
    for sent in (True, "own", False):
        with per_item_scope.bound(_scope(sent, CensusClass.READ)):
            keys[sent] = _held().cache_key
            plain.add(replace(_held(), per_item={}).cache_key)
    assert len(set(keys.values())) == 3 and len(plain) == 1
    # Outside a request the block's ceiling bounds the mode the key holds.
    per_item_scope.clear()
    assert _held().cache_key == keys[True]
    with label_scope.per_item_ceiling(Rows.NONE):
        assert _held().cache_key == keys[False]


def test_readers_of_the_same_sets_key_apart_only_where_a_term_binds_their_writer() -> None:
    """Fails when a scope keys on its writer where no term of it binds one: readers who
    hold the same per-item sets under `admitted` would each pay for an answer a cache keyed
    by the scope (an ask's precedents) could share. Under `own`, and beside a set read on
    the reader's own rows alone, the term binds the writer, so their keys differ."""
    theirs = replace(_held(), own_actor=OTHER)
    own_only = {SHADOW: frozenset({22})}
    for sent, apart in ((True, False), ("own", True), (False, False)):
        with per_item_scope.bound(_scope(sent, CensusClass.READ)):
            assert (_held().cache_key != theirs.cache_key) is apart
            mine, other = (replace(s, own_only=own_only) for s in (_held(), theirs))
            assert mine.cache_key != other.cache_key
