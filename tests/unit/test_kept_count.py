"""`kept_count` on context.pack: the live rows kept in the caller's person's own scope that
the caller still reads, counted to 10,000, with how many namespaces hold them and the
dashboard page that lists them; nothing read for a pack that does not send the field, and
nothing of the count's scope recorded as the request's reads. memory.list `kept_only`, the
list that page reads: the person's kept rows of one namespace's shadow, under the request's
own scope checking the items of the person's sets alone, or no list where it would be
short."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from server.auth import authz, fail_closed, namespace_labels, reach
from server.core import ch, grant_cache, label_scope, per_item_scope, pg, request_work
from server.core.errors import PastTimeUnsupportedError
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_context import ContextPackInput, KeptCount
from server.memory.api.models_crud import MemoryListInput
from server.memory.app import context_pack, kept_count, labels, past_time_list, query
from server.memory.app.context_pack import handle_context_pack
from server.memory.app.search import pg_validation
from server.memory.app.served_superseded import ServedFlags
from server.memory.store import reads as memory_reads
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ORG = "acme"
ORIGIN = "https://loom.example.com"
# The Memories page on its Kept status, in no namespace and in `eng`.
KEPT_PAGE = f"{ORIGIN}/memories?status=kept"
KEPT_IN_ENG = f"{ORIGIN}/memories?namespace=eng&status=kept"


class _Reads:
    """The reads one count makes, faked: the label sets holding the person's kept entry,
    the targets the caller reads (or whose grant is `unverified`), the sets the request's
    scope admits, those it reads on the reader's own rows alone (`own_only`) and those
    that hold a kept entry (`kept`), with the shadows it could not read whole and whether
    it left a set's items unchecked or past its bound, and each shadow's live rows under
    the sets it is asked for, which the scope's removal entries leave out none of."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        sets: Mapping[str, frozenset[int]],
        admitted: Mapping[str, tuple[int, ...]] | None = None,
        own_only: Mapping[str, frozenset[int]] | None = None,
        kept: Mapping[str, frozenset[int]] | None = None,
        readable: Iterable[str] | None = None,
        unverified: Iterable[str] = (),
        capped: Iterable[str] = (),
        shadows_unread: bool = False,
        items_unchecked: bool = False,
        items_past_bound: bool = False,
        live: Mapping[str, int] | None = None,
        person: str = "ana",
    ) -> None:
        self.sets = dict(sets)
        self.admitted = dict(admitted if admitted is not None else {})
        self.own_only = dict(own_only or {})
        self.kept = dict(kept or {})
        self.readable = None if readable is None else set(readable)
        self.unverified = set(unverified)
        self.capped = frozenset(capped)
        self.shadows_unread = shadows_unread
        self.items_unchecked = items_unchecked
        self.items_past_bound = items_past_bound
        self.live = dict(live or {})
        self.kept_sets: list[tuple[str, str]] = []
        self.scopes: list[tuple[str, tuple[str, ...]]] = []
        self.bound: list[per_item_scope.PerItemScope] = []
        self.memos: list[namespace_labels.ItemMemo] = []
        self.counted: list[tuple[dict[str, frozenset[int]], int]] = []
        self.labels: list[label_scope.LabelScope] = []
        monkeypatch.setattr(labels, "request_person", lambda: person)
        monkeypatch.setattr(namespace_labels, "kept_sets", self._kept_sets)
        monkeypatch.setattr(authz, "row_reach", self._row_reach)
        monkeypatch.setattr(label_scope, "scope", self._scope)
        monkeypatch.setattr(memory_reads, "set_row_counts", self._set_row_counts)
        monkeypatch.setattr(kept_count, "dashboard_origin", lambda: ORIGIN)

    async def _kept_sets(self, org: str, person: str) -> dict[str, frozenset[int]]:
        self.kept_sets.append((org, person))
        return self.sets

    async def _row_reach(self, org: str, namespace: str, role: Any = None) -> bool | None:
        if namespace in self.unverified:
            return None
        return self.readable is None or namespace in self.readable

    async def _scope(self, org: str, targets: Any) -> label_scope.LabelScope:
        key = tuple(sorted(targets))
        self.scopes.append((org, key))
        self.bound.append(per_item_scope.current())
        self.memos.append(namespace_labels._memo())
        # The installed loader notes what it admits for the run's record of the reads, and
        # a capped shadow's rows as left out uncounted.
        request_work.note_admitted(self.admitted, {})
        if self.capped:
            per_item_scope.note_uncounted()
        return label_scope.LabelScope(
            targets=key,
            shadows=self.admitted,
            own_only=self.own_only,
            kept=self.kept,
            capped=self.capped,
            shadows_unread=self.shadows_unread,
            items_unchecked=self.items_unchecked,
            items_past_bound=self.items_past_bound,
        )

    async def _set_row_counts(
        self, org: str, sets: Mapping[str, Any], *, label: label_scope.LabelScope, cap: int
    ) -> dict[str, int]:
        asked = {shadow: frozenset(ids) for shadow, ids in sets.items() if ids}
        self.counted.append((asked, cap))
        self.labels.append(label)
        out: dict[str, int] = {}
        for shadow in sorted(asked):
            if n := min(self.live.get(shadow, 0), cap - sum(out.values())):
                out[shadow] = n
        return out


async def test_a_person_with_no_kept_rows_counts_zero_and_reads_no_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, sets={})

    assert await kept_count.kept_count(ORG) == KeptCount(link=KEPT_PAGE)
    assert reads.kept_sets == [(ORG, "ana")]
    assert (reads.scopes, reads.counted) == ([], [])


async def test_only_the_sets_the_scope_admits_in_targets_the_caller_reads_are_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(
        monkeypatch,
        sets={
            "eng~derived": frozenset({3, 4}),
            "ops~derived": frozenset({5}),
            "fin~derived": frozenset({6}),
        },
        # an item's list no longer admits ana in set 4, and the scope reads fin not at all
        admitted={"eng~derived": (1, 3), "ops~derived": (5,)},
        readable={"eng", "ops"},
        live={"eng~derived": 2, "ops~derived": 0},
    )

    out = await kept_count.kept_count(ORG)

    assert out == KeptCount(count=2, capped=False, namespaces=1, link=KEPT_IN_ENG)
    assert reads.scopes == [(ORG, ("eng", "ops"))]
    # one count over every shadow, of the sets the scope admits alone, less the rows its
    # removal entries leave out
    assert reads.counted == [
        ({"eng~derived": frozenset({3}), "ops~derived": frozenset({5})}, 10_001)
    ]
    assert [label.targets for label in reads.labels] == [("eng", "ops")]


@pytest.mark.parametrize(
    ("live", "home"),
    [
        ({"eng~derived": 1, "ops~derived": 4}, "ops"),
        ({"eng~derived": 4, "ops~derived": 1}, "eng"),
        # a tie goes to the first by name
        ({"eng~derived": 2, "ops~derived": 2}, "eng"),
    ],
    ids=["ops-most", "eng-most", "tie"],
)
async def test_rows_in_several_namespaces_link_the_one_that_holds_the_most(
    monkeypatch: pytest.MonkeyPatch, live: dict[str, int], home: str
) -> None:
    """The page lists one namespace's kept rows: the link opens the one that holds the
    most of them, and the answer says how many hold any."""
    _Reads(
        monkeypatch,
        sets={"eng~derived": frozenset({3}), "ops~derived": frozenset({5})},
        admitted={"eng~derived": (3,), "ops~derived": (5,)},
        live=live,
    )

    link = f"{ORIGIN}/memories?namespace={home}&status=kept"
    count = sum(live.values())
    assert await kept_count.kept_count(ORG) == KeptCount(count=count, namespaces=2, link=link)


async def test_a_namespace_whose_sets_hold_no_live_row_is_not_one_that_holds_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Reads(
        monkeypatch,
        sets={"eng~derived": frozenset({3}), "ops~derived": frozenset({5})},
        admitted={"eng~derived": (3,), "ops~derived": (5,)},
        live={"eng~derived": 2},
    )

    assert await kept_count.kept_count(ORG) == KeptCount(count=2, namespaces=1, link=KEPT_IN_ENG)


async def test_the_count_stops_at_ten_thousand_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(
        monkeypatch,
        sets={s: frozenset({1}) for s in ("a~derived", "b~derived", "c~derived")},
        admitted={s: (1,) for s in ("a~derived", "b~derived", "c~derived")},
        live={"a~derived": 9_000, "b~derived": 5_000, "c~derived": 7},
    )

    out = await kept_count.kept_count(ORG)

    link = f"{ORIGIN}/memories?namespace=a&status=kept"
    assert out == KeptCount(count=10_000, capped=True, namespaces=3, link=link)
    assert [cap for _, cap in reads.counted] == [10_001]


async def test_exactly_ten_thousand_is_not_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    _Reads(
        monkeypatch,
        sets={s: frozenset({1}) for s in ("a~derived", "b~derived")},
        admitted={s: (1,) for s in ("a~derived", "b~derived")},
        live={"a~derived": 9_000, "b~derived": 1_000},
    )

    link = f"{ORIGIN}/memories?namespace=a&status=kept"
    out = await kept_count.kept_count(ORG)
    assert out == KeptCount(count=10_000, namespaces=2, link=link)


@pytest.mark.parametrize(
    ("live", "namespaces"),
    [({"eng~derived": 12_000, "ops~derived": 3}, 2), ({"eng~derived": 12_000}, 1)],
    ids=["two-namespaces", "one-namespace"],
)
async def test_a_capped_count_names_every_namespace_its_sets_are_in(
    monkeypatch: pytest.MonkeyPatch, live: dict[str, int], namespaces: int
) -> None:
    """A count stopped at its cap in one shadow says that every namespace holding a set it
    admits may hold them, whatever that shadow's rows, and links the one it counted most
    in."""
    shadows = sorted(live)
    reads = _Reads(
        monkeypatch,
        sets={s: frozenset({3}) for s in shadows},
        admitted={s: (3,) for s in shadows},
        live=live,
    )

    out = await kept_count.kept_count(ORG)

    assert (out.count, out.capped, out.namespaces, out.link) == (
        10_000,
        True,
        namespaces,
        KEPT_IN_ENG,
    )
    assert [len(asked) for asked, _ in reads.counted] == [len(shadows)]


async def test_a_shadow_past_the_item_check_in_a_target_not_read_leaves_the_count_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(
        monkeypatch,
        sets={
            "eng~derived": frozenset({3}),
            "fin~derived": frozenset(range(1, label_scope.SHADOW_IDS_BOUND_MAX + 2)),
        },
        admitted={"eng~derived": (3,)},
        readable={"eng"},
        live={"eng~derived": 1},
    )

    assert (await kept_count.kept_count(ORG)).count == 1
    assert reads.scopes == [(ORG, ("eng",))]


async def test_no_readable_target_counts_zero_without_a_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, sets={"eng~derived": frozenset({3})}, readable=())

    assert await kept_count.kept_count(ORG) == KeptCount(link=KEPT_PAGE)
    assert (reads.scopes, reads.counted) == ([], [])


@pytest.mark.parametrize(
    ("short", "past"),
    [
        pytest.param({"unverified": ["ops"]}, False, id="grant-unverified"),
        pytest.param({"shadows_unread": True}, False, id="sets-unread"),
        pytest.param({"capped": ["eng~derived"]}, True, id="shadow-capped"),
        pytest.param(
            {"capped": ["eng~derived"], "items_unchecked": True},
            False,
            id="shadow-capped-and-items-unchecked",
        ),
        pytest.param({"items_unchecked": True}, False, id="items-unchecked"),
        pytest.param({"items_past_bound": True}, True, id="items-past-bound"),
        pytest.param(
            {"items_unchecked": True, "items_past_bound": True},
            False,
            id="items-unchecked-and-past-bound",
        ),
        pytest.param(
            {"sets": {"eng~derived": frozenset(range(1, label_scope.SHADOW_IDS_BOUND_MAX + 2))}},
            True,
            id="past-the-item-check",
        ),
    ],
)
async def test_a_count_that_would_be_short_raises(
    monkeypatch: pytest.MonkeyPatch, short: dict[str, Any], past: bool
) -> None:
    """A grant that could not be verified, label sets the scope could not read, a kept
    set whose items could not be read, more label sets in a shadow of the person's sets
    than one read loads, more item rows than the count loads, and more of the person's
    sets in one shadow than one item check takes: no count. A bound the same read meets
    again, and nothing else, says so (`past`)."""
    world: dict[str, Any] = {
        "sets": {"eng~derived": frozenset({3}), "ops~derived": frozenset({5})},
        "admitted": {"eng~derived": (3,), "ops~derived": (5,)},
        "live": {"eng~derived": 1, "ops~derived": 1},
    }
    reads = _Reads(monkeypatch, **(world | short))

    with pytest.raises(namespace_labels.LabelStateUnavailable) as raised:
        await kept_count.kept_count(ORG)
    assert isinstance(raised.value, namespace_labels.LabelSetsPastBound) is past
    assert reads.counted == []


async def test_a_check_the_count_could_not_verify_refuses_it_and_marks_nothing_of_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An item or grant check the count's scope could not verify, in a read nested in it
    too, refuses the count, and marks neither the request's answer unverified, which would
    record it as the server's fault and leave other reads of the request with no labelled
    row, nor a read around the count."""
    reads = _Reads(
        monkeypatch,
        sets={"eng~derived": frozenset({3})},
        admitted={"eng~derived": (3,)},
        live={"eng~derived": 1},
    )
    loaded = reads._scope

    async def unverified() -> None:
        fail_closed.note_answered_unverified()

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        assert (await fail_closed.noting_unverified(unverified()))[1]
        return await loaded(org, targets)

    monkeypatch.setattr(label_scope, "scope", scope)

    async def count() -> None:
        with pytest.raises(namespace_labels.LabelStateUnavailable):
            await kept_count.kept_count(ORG)

    bag = request_work.RequestWork()
    with request_work.bind(bag):
        _, heard = await fail_closed.noting_unverified(count())

    assert (heard, bag.answered_unverified) == (False, False)
    assert reads.counted == []


async def test_a_capped_shadow_holding_none_of_the_sets_leaves_the_count_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count is answered, and what its scope noted of the capped shadow leaves the
    request's own per-item count whole."""
    _Reads(
        monkeypatch,
        sets={"eng~derived": frozenset({3})},
        admitted={"eng~derived": (3,)},
        capped=["ops~derived"],
        live={"eng~derived": 1},
    )

    with per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED, counts=True)):
        assert (await kept_count.kept_count(ORG)).count == 1
        assert not per_item_scope.uncounted()


@pytest.mark.parametrize("narrowed", [False, True])
async def test_no_person_or_an_audience_counts_none(
    monkeypatch: pytest.MonkeyPatch, narrowed: bool
) -> None:
    reads = _Reads(
        monkeypatch,
        sets={"eng~derived": frozenset({3})},
        admitted={"eng~derived": (3,)},
        live={"eng~derived": 1},
        person="ana" if narrowed else "",
    )
    monkeypatch.setattr(reach, "narrowed", lambda: narrowed)

    assert await kept_count.kept_count(ORG) == KeptCount(link=KEPT_PAGE)
    assert await kept_count.kept_ids(ORG, "eng") == frozenset()
    assert (reads.kept_sets, reads.scopes, reads.counted) == ([], [], [])


@pytest.mark.parametrize(
    "recall",
    [
        # context.pack recalls: with no `include_per_item` sent it serves no item and counts
        PerItemScope(Items.NONE, Rows.NONE, clamp=frozenset({"c"}), counts=True),
        # and with `include_per_item: true` it serves the documents its check admits
        PerItemScope(Items.ADMITTED, Rows.ADMITTED, clamp=frozenset({"c"}), counts=True),
    ],
    ids=["serves-none", "serves-documents"],
)
async def test_the_count_checks_each_kept_set_as_a_read_and_records_none_of_it_as_read(
    monkeypatch: pytest.MonkeyPatch, recall: PerItemScope
) -> None:
    """Whatever the request serves, the count checks its sets as a read that serves none
    of them: its item checks mark no mirrored read (`checks_rows`), which would flag the
    session, and the run's record of the request's reads takes none of its sets."""
    reads = _Reads(
        monkeypatch,
        sets={"eng~derived": frozenset({3, 4})},
        admitted={"eng~derived": (3, 4)},
        live={"eng~derived": 2},
    )

    with per_item_scope.bound(recall), request_work.collect_served() as served:
        out = await kept_count.kept_count(ORG)
        assert per_item_scope.current() is recall

    assert out.count == 2
    assert served.admitted == {}, "a count serves no row: the run's record takes none"
    [scope] = reads.bound
    assert (scope.items, scope.clamp, scope.counts, scope.checks_rows) == (
        Items.ADMITTED,
        frozenset(),
        False,
        True,
    )
    assert scope.checked_sets == frozenset({("eng~derived", 3), ("eng~derived", 4)})


async def test_the_count_checks_items_in_a_memo_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request's other reads have spent every item row it may load: the count's scope
    loads and checks in a memo of its own, and leaves the request's as it was."""
    reads = _Reads(
        monkeypatch,
        sets={"eng~derived": frozenset({3})},
        admitted={"eng~derived": (3,)},
        live={"eng~derived": 1},
    )
    principal = object()
    monkeypatch.setattr("server.auth.context.current_auth", lambda: principal)
    spent = namespace_labels.ItemMemo(loaded=label_scope.LABEL_ITEM_ROWS_LOADED_MAX)
    namespace_labels.items_memo.set((principal, spent))

    assert (await kept_count.kept_count(ORG)).count == 1

    [memo] = reads.memos
    assert memo is not spent and memo.loaded == 0
    assert namespace_labels._memo() is spent


def _pack(**kw: Any) -> ContextPackInput:
    return ContextPackInput(
        org=ORG, namespace="eng", agent="a", query="q", only_sections=["memories"], **kw
    )


async def _no_memories(st: Any) -> None:
    return None


async def test_a_pack_counts_kept_rows_only_when_it_sends_kept_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(
        monkeypatch,
        sets={"eng~derived": frozenset({3})},
        admitted={"eng~derived": (3,)},
        live={"eng~derived": 1},
    )
    monkeypatch.setattr(context_pack, "_pack_memories", _no_memories)

    plain = await handle_context_pack(_pack())
    assert plain.kept is None
    assert (reads.kept_sets, reads.counted) == ([], [])

    out = await handle_context_pack(_pack(kept_count=True))
    assert out.kept == KeptCount(count=1, namespaces=1, link=KEPT_IN_ENG)
    assert "kept" not in out.sections and out.partial is False


async def test_a_count_that_fails_leaves_the_pack_whole_without_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(context_pack, "_pack_memories", _no_memories)

    async def fail(org: str) -> KeptCount:
        raise RuntimeError("the label sets cannot be read")

    monkeypatch.setattr(context_pack, "kept_count", fail)

    out = await handle_context_pack(_pack(kept_count=True))

    assert out.kept is None
    assert (out.partial, out.partial_reason) == (False, "")


async def test_the_pack_waits_for_a_count_the_sections_finish_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pack waits for the count as for a section: one slower than every section is
    still answered."""
    monkeypatch.setattr(context_pack, "_pack_memories", _no_memories)

    async def slower(org: str) -> KeptCount:
        await asyncio.sleep(0.05)
        return KeptCount(count=3, link=f"{ORIGIN}/memories")

    monkeypatch.setattr(context_pack, "kept_count", slower)

    out = await handle_context_pack(_pack(kept_count=True))

    assert out.kept == KeptCount(count=3, link=f"{ORIGIN}/memories")


async def test_a_count_past_its_bound_leaves_no_kept_in_a_pack_with_no_deadline(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A session start sends no deadline: the pack stops waiting for the count at its own
    bound and answers the sections whole, with no `kept`, and ClickHouse stops the count's
    reads. A count that slow is as slow at the person's next session start: it is noted,
    and no warning is logged."""
    monkeypatch.setattr(context_pack, "_pack_memories", _no_memories)
    monkeypatch.setattr(context_pack, "_START_READ_TIMEOUT_S", 0.05)
    stops: list[bool] = []

    async def endless(org: str) -> KeptCount:
        stops.append(ch._stops_when_cut_var.get())
        await asyncio.Event().wait()
        raise AssertionError("never answered")

    monkeypatch.setattr(context_pack, "kept_count", endless)

    with caplog.at_level(logging.DEBUG), degradations.scoped():
        out = await asyncio.wait_for(handle_context_pack(_pack(kept_count=True)), timeout=5)
        notes = degradations.current()

    assert out.kept is None
    assert (out.partial, out.partial_reason) == (False, "")
    assert "context.pack: kept_dropped (ran past 0.05s)" in notes, notes
    assert not [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert stops == [True]


async def test_a_count_past_a_bound_on_the_persons_sets_is_noted_and_not_warned_of(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A count past a bound on the person's label sets refuses again at each of their
    session starts: the pack answers no `kept` and says why, and logs no warning."""
    monkeypatch.setattr(context_pack, "_pack_memories", _no_memories)

    async def past(org: str) -> KeptCount:
        raise namespace_labels.LabelSetsPastBound("More label sets than one read loads.")

    monkeypatch.setattr(context_pack, "kept_count", past)

    with caplog.at_level(logging.DEBUG), degradations.scoped():
        out = await handle_context_pack(_pack(kept_count=True))
        notes = degradations.current()

    assert out.kept is None
    assert (out.partial, out.partial_reason) == (False, "")
    assert [n for n in notes if n.startswith("context.pack: kept_dropped")], notes
    assert not [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


async def test_a_count_the_deadline_cuts_leaves_no_kept_and_no_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A count still running at the pack's deadline answers no `kept` and is named in no
    cut: the sections were answered whole."""
    monkeypatch.setattr(context_pack, "_pack_memories", _no_memories)
    started = asyncio.Event()

    async def slow(org: str) -> KeptCount:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("never answered")

    monkeypatch.setattr(context_pack, "kept_count", slow)

    pack = _pack(kept_count=True, deadline_ms=200)
    out = await asyncio.wait_for(handle_context_pack(pack), timeout=5)

    assert started.is_set()
    assert out.kept is None
    assert (out.partial, out.partial_reason) == (False, "")


async def test_the_kept_sets_are_read_once_per_mark_and_refused_past_one_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person's kept sets are kept until a new label set drops them in this process or
    moves the org's mark; more of them than one read loads is no answer, as a count of
    part of them would be short."""
    found = [{"namespace": "eng~derived", "label_set_id": 3}]
    reads: list[dict[str, Any]] = []

    class _Client:
        async def query_all(
            self, sql: str, params: dict[str, Any], *, settings: Any = None
        ) -> list[dict[str, Any]]:
            # read as a shadow's sets are: a set a write just added is found
            assert ch.sequential_reads_active() and settings == ch.decision_settings()
            reads.append(params)
            return found

    monkeypatch.setattr(ch, "get_client", _Client)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(namespace_labels, "SETS_READ_MAX", 2)

    for _ in range(2):
        assert await namespace_labels.kept_sets(ORG, "ana") == {"eng~derived": frozenset({3})}
    assert [r["cap"] for r in reads] == [3]
    # A write in this process that adds a label set drops them at once.
    namespace_labels.drop_shadow_sets(ORG, "ops~derived")
    found = [
        {"namespace": "eng~derived", "label_set_id": 3},
        {"namespace": "ops~derived", "label_set_id": 4},
    ]
    assert await namespace_labels.kept_sets(ORG, "ana") == {
        "eng~derived": frozenset({3}),
        "ops~derived": frozenset({4}),
    }
    assert len(reads) == 2

    monkeypatch.setattr(grant_cache, "mark", lambda org, kind: 1)
    found = [{"namespace": "eng~derived", "label_set_id": i} for i in (3, 4, 5)]
    with pytest.raises(namespace_labels.LabelSetsPastBound):
        await namespace_labels.kept_sets(ORG, "ana")
    assert len(reads) == 3


async def test_a_drop_of_one_orgs_kept_sets_keeps_what_another_org_reads_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new label set drops this process's kept sets of its own org alone: a read of
    another org that ran across the drop is kept, and the org's own read is not."""
    both, release = asyncio.Event(), asyncio.Event()
    reads: list[str] = []

    class _Client:
        async def query_all(
            self, sql: str, params: dict[str, Any], *, settings: Any = None
        ) -> list[dict[str, Any]]:
            reads.append(params["org"])
            if len(reads) == 2:
                both.set()
            await release.wait()
            return [{"namespace": "eng~derived", "label_set_id": 3}]

    monkeypatch.setattr(ch, "get_client", _Client)
    monkeypatch.setattr(pg, "enabled", lambda: False)

    other = asyncio.create_task(namespace_labels.kept_sets("globex", "ana"))
    own = asyncio.create_task(namespace_labels.kept_sets(ORG, "ana"))
    await both.wait()
    namespace_labels.drop_shadow_sets(ORG, "eng~derived")
    release.set()
    await asyncio.gather(other, own)

    await namespace_labels.kept_sets("globex", "ana")
    await namespace_labels.kept_sets(ORG, "ana")
    assert reads == ["globex", ORG, ORG]


# --- memory.list kept_only ----------------------------------------------------------------


async def test_the_kept_list_reads_the_persons_sets_of_one_shadow_its_own_scope_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The person's sets of the namespace's shadow alone, cut to those the request's own
    scope of the namespace reads, the sets it reads on the reader's own rows alone
    included: the list serves its rows, so its scope is the one its reads take, under the
    request's per-item rules, checking the items of those sets alone."""
    reads = _Reads(
        monkeypatch,
        sets={"eng~derived": frozenset({3, 4, 5}), "ops~derived": frozenset({6})},
        # an item's list no longer admits ana in set 5; a limit leaves set 4 to her own rows
        admitted={"eng~derived": (1, 3)},
        own_only={"eng~derived": frozenset({4})},
    )
    served = PerItemScope(Items.ADMITTED, Rows.ADMITTED)

    with per_item_scope.bound(served):
        ids = await _kept_list_ids()

    assert ids is not None and ids["kept_sets"] == (3, 4)
    assert reads.scopes == [(ORG, ("eng",))]
    mine = frozenset({("eng~derived", 3), ("eng~derived", 4), ("eng~derived", 5)})
    assert reads.bound == [replace(served, checked_sets=mine)]
    assert reads.counted == []


async def test_the_kept_list_and_its_reads_check_the_items_of_the_persons_sets_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shadow's other label sets, other people's kept ones among them, carry more item
    rows than one read checks: the kept list's scope and the scopes of its page and its
    count check the items of the person's sets alone, so the list answers."""
    reads = _Reads(
        monkeypatch,
        sets={"eng~derived": frozenset({3, 4}), "ops~derived": frozenset({6})},
        admitted={"eng~derived": (1, 3, 4)},
    )
    mine = frozenset({("eng~derived", 3), ("eng~derived", 4)})
    loaded = label_scope.scope

    async def bounded(org: str, targets: Any) -> label_scope.LabelScope:
        scope = await loaded(org, targets)
        # a scope that checks every set of the shadow is past the item rows it loads
        return replace(scope, items_past_bound=per_item_scope.current().checked_sets != mine)

    listed: list[tuple[str, tuple[int, ...], Any]] = []

    def store_read(name: str, answer: Any) -> Any:
        async def read(identity: Any, **kw: Any) -> Any:
            listed.append((name, kw["kept_sets"], per_item_scope.current().checked_sets))
            return answer

        return read

    async def version(org: str, namespace: str, **kw: Any) -> int:
        return 7

    watched: list[tuple[tuple[int, ...], Any]] = []

    async def kept_version(org: str, label: Any, *, kept_sets: Any = (), **kw: Any) -> int:
        watched.append((tuple(kept_sets), per_item_scope.current().checked_sets))
        return 7

    async def admit(*args: Any, **kw: Any) -> bool:
        return False

    monkeypatch.setattr(label_scope, "scope", bounded)
    monkeypatch.setattr(memory_repo, "namespace_version", version)
    monkeypatch.setattr(memory_repo, "readable_shadow_version", kept_version)
    monkeypatch.setattr(memory_repo, "list_by_namespace", store_read("page", []))
    monkeypatch.setattr(memory_repo, "count_by_namespace", store_read("count", 0))
    monkeypatch.setattr(pg_validation, "admit", admit)
    query.reset_list_counts_cache()

    with per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)):
        out = await query.handle_memory_list(_kept_list())
        assert per_item_scope.current().checked_sets is None

    assert out.entries == [] and out.namespace_version == "7"
    assert {s.checked_sets for s in reads.bound} == {mine}
    # The watermark is the newest version among the rows of those sets, read before the
    # page and after it.
    assert watched == [((3, 4), mine)] * 2
    assert listed == [("page", (3, 4), mine), ("count", (3, 4), mine), ("count", (3, 4), mine)]


async def test_a_namespace_whose_shadow_holds_none_of_the_persons_sets_lists_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, sets={"ops~derived": frozenset({6})})

    assert await kept_count.kept_ids(ORG, "eng") == frozenset()
    # and memory.list reads no scope and no row: no memory is in the asked state
    assert await _kept_list_ids() is None
    assert reads.scopes == []


@pytest.mark.parametrize(
    "short",
    [
        {"shadows_unread": True},
        {"capped": ["eng~derived"]},
        {"items_unchecked": True},
        {"items_past_bound": True},
        {"sets": {"eng~derived": frozenset(range(1, label_scope.SHADOW_IDS_BOUND_MAX + 2))}},
    ],
    ids=["sets-unread", "shadow-capped", "items-unchecked", "items-past-bound", "past-the-ids"],
)
async def test_a_kept_list_that_would_be_short_raises(
    monkeypatch: pytest.MonkeyPatch, short: dict[str, Any]
) -> None:
    """Label sets the scope could not read or were past the sets one read loads, a kept
    set whose items were not all checked or were past the item rows the scope loads, and
    more of the person's sets in the shadow than one item check takes: no list, as no
    count, rather than a partial one. The three bounds refuse again while the sets stay
    past them."""
    world: dict[str, Any] = {
        "sets": {"eng~derived": frozenset({3})},
        "admitted": {"eng~derived": (3,)},
    }
    _Reads(monkeypatch, **(world | short))

    with pytest.raises(namespace_labels.LabelStateUnavailable) as raised:
        await _kept_list_ids()
    past = not short.keys().isdisjoint({"sets", "capped", "items_past_bound"})
    assert isinstance(raised.value, namespace_labels.LabelSetsPastBound) is past


async def test_a_capped_shadow_of_another_namespace_leaves_the_kept_list_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Reads(
        monkeypatch,
        sets={"eng~derived": frozenset({3})},
        admitted={"eng~derived": (3,)},
        capped=["ops~derived"],
    )

    ids = await _kept_list_ids()
    assert ids is not None and ids["kept_sets"] == (3,)


def test_a_kept_list_at_another_time_is_refused() -> None:
    """The kept rows are those of the label sets the scope reads today."""
    with pytest.raises(PastTimeUnsupportedError, match="kept_only"):
        past_time_list.asked(_kept_list(as_of=datetime(2026, 1, 5, tzinfo=UTC)))


def _kept_list(**kw: Any) -> MemoryListInput:
    return MemoryListInput(
        org=ORG, namespace="eng", agent="*", user_id="*", session_id="*", kept_only=True, **kw
    )


async def _kept_list_ids(**kw: Any) -> query.MemoryIdFilter | None:
    """The id filters of a kept list of `eng`, read as `memory.list` reads them: the
    person's kept sets of its shadow, then its scope checking those alone."""
    kept = await kept_count.kept_ids(ORG, "eng")
    with kept_count.checking_only("eng", kept):
        return await query._memory_id_filter(_kept_list(**kw))


# --- the statements on clickhouse-local ------------------------------------------------


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_kept_sets_of_a_person_are_found_in_every_shadow_of_the_org(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live label set of any shadow whose entries hold the person's kept entry is found,
    its id read as the unsigned id; a removed one, another person's and another org's are
    not."""
    kept = KeptCH(tmp_path, ddl("label_sets"))
    monkeypatch.setattr(ch, "get_client", lambda: kept)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    big = 2**63 + 5
    mine = label_scope.kept_entry("Ana")

    async def put(org: str, ns: str, label: int, entries: list[str], removed: int = 0) -> None:
        row = {"org": org, "namespace": ns, "label_set_id": label, "input_namespaces": entries}
        await kept.insert("loom.label_sets", [row | {"removed": removed, "item_set_id": 7}])

    await put(ORG, "eng~derived", 41, ["eng", mine])
    await put(ORG, "ops~derived", big, [mine])
    await put(ORG, "ops~derived", 43, [mine], removed=1)
    await put(ORG, "ops~derived", 44, [label_scope.kept_entry("bo")])
    await put("globex", "eng~derived", 45, [mine])

    assert await namespace_labels.kept_sets(ORG, "ana") == {
        "eng~derived": frozenset({41}),
        "ops~derived": frozenset({big}),
    }
    assert await namespace_labels.kept_sets(ORG, "cy") == {}


# The scope of a request that reads both targets and holds every removal entry.
_READS_ALL = label_scope.LabelScope(targets=("eng", "ops"))


async def _put_row(
    kept: KeptCH,
    org: str,
    ns: str,
    key: str,
    label: int,
    version: int = 1,
    *,
    gone: bool = False,
    removed: Iterable[str] = (),
    status: str = "active",
    memory_id: str | None = None,
) -> None:
    """A version of `key` in `ns` under label set `label` at `status`, tombstoned when
    `gone`, carrying the removal entries `removed`, with the id `memory_id` when given."""
    row: dict[str, Any] = {
        "org": org,
        "namespace": ns,
        "agent": "a",
        "memory_key": key,
        "value": "v",
        "label_set_id": label,
        "version": version,
        "reach_removed": list(removed),
        "status": status,
    }
    if gone:
        row["tombstoned_at"] = "2026-01-02 00:00:00"
    if memory_id is not None:
        row["memory_id"] = memory_id
    await kept.insert("loom.memory", [row])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_shadows_live_rows_under_the_sets_are_counted_to_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the latest version of a row counts, and only while a read serves it: a
    tombstoned one, a superseded, duplicate or proposed one and a row of another set, shadow
    or org do not. Every shadow is counted in one statement, and the count stops at its cap
    in all."""
    kept = KeptCH(tmp_path, ddl("memory"))
    monkeypatch.setattr(ch, "get_client", lambda: kept)
    monkeypatch.setattr(pg, "enabled", lambda: False)

    await _put_row(kept, ORG, "eng~derived", "k1", 3, 1)
    await _put_row(kept, ORG, "eng~derived", "k1", 3, 2)
    await _put_row(kept, ORG, "eng~derived", "k2", 4, 1)
    await _put_row(kept, ORG, "eng~derived", "k3", 3, 1)
    await _put_row(kept, ORG, "eng~derived", "k3", 3, 2, gone=True)
    await _put_row(kept, ORG, "eng~derived", "k4", 9, 1)
    await _put_row(kept, ORG, "eng~derived", "k7", 3, 1, status="conflicted")
    for key, status in (("k8", "superseded"), ("k9", "duplicate"), ("k10", "proposed")):
        await _put_row(kept, ORG, "eng~derived", key, 3, 1, status=status)
    await _put_row(kept, ORG, "ops~derived", "k5", 3, 1)
    await _put_row(kept, "globex", "eng~derived", "k6", 3, 1)

    async def count(sets: Mapping[str, set[int]], cap: int) -> dict[str, int]:
        return await memory_reads.set_row_counts(ORG, sets, label=_READS_ALL, cap=cap)

    sets = {"eng~derived": {3, 4}, "ops~derived": {3}}
    assert await count(sets, 100) == {"eng~derived": 3, "ops~derived": 1}
    # a set is counted only in its own shadow
    assert await count({"eng~derived": {4}, "ops~derived": {9}}, 100) == {"eng~derived": 1}
    assert sum((await count(sets, 2)).values()) == 2
    assert await count({"eng~derived": set()}, 100) == {}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_kept_row_a_removal_hides_from_the_person_is_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row that carries a removal entry of its target the request does not hold is not
    counted, in that target's shadow alone, as a read would not serve it; while the
    removals are unread, a row that carries any entry the request does not hold is not
    counted either."""
    kept = KeptCH(tmp_path, ddl("memory"))
    monkeypatch.setattr(ch, "get_client", lambda: kept)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    lapsed = "team#0:everyone"
    await _put_row(kept, ORG, "eng~derived", "k1", 3)
    await _put_row(kept, ORG, "eng~derived", "k2", 3, removed=[lapsed])
    await _put_row(kept, ORG, "ops~derived", "k3", 3, removed=[lapsed])
    sets = {"eng~derived": {3}, "ops~derived": {3}}

    async def count(label: label_scope.LabelScope) -> dict[str, int]:
        return await memory_reads.set_row_counts(ORG, sets, label=label, cap=100)

    assert await count(_READS_ALL) == {"eng~derived": 2, "ops~derived": 1}
    unheld = label_scope.LabelScope(targets=("eng", "ops"), unheld={"eng": (lapsed,)})
    assert await count(unheld) == {"eng~derived": 1, "ops~derived": 1}
    unread = label_scope.LabelScope(targets=("eng", "ops"), summary_unread=True)
    assert await count(unread) == {"eng~derived": 1}
    held = replace(unread, allowed=frozenset({"team#0"}))
    assert await count(held) == {"eng~derived": 2, "ops~derived": 1}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_kept_list_holds_the_persons_kept_rows_of_the_shadow_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list, its count and its order by score hold ana's live kept rows of `eng`'s
    shadow, the kept version of a key whose shared version is newer included: not her kept
    rows under a set the scope no longer reads, nor bo's, nor a labelled row she reads that
    is no one's kept row, nor a plain row, nor her kept row of another shadow, nor a deleted
    one."""
    kept = KeptCH(tmp_path, ddl("memory"), ddl("memory_reinforcement"))
    monkeypatch.setattr(ch, "get_client", lambda: kept)
    monkeypatch.setattr(query, "get_client", lambda: kept)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    # ana's kept sets are 3 and 5 in eng's shadow and 3 in ops's; bo's is 4; 6 is a label
    # set she reads; her scope of eng reads 3 and 6, an item's list no longer admits her in 5
    _Reads(
        monkeypatch,
        sets={"eng~derived": frozenset({3, 5}), "ops~derived": frozenset({3})},
        admitted={"eng~derived": (3, 6)},
        kept={"eng~derived": frozenset({3, 4, 5})},
    )
    rows = [
        ("eng~derived", "kept", 3, 1, False),
        ("eng~derived", "both", 3, 1, False),
        ("eng", "both", 0, 2, False),
        ("eng~derived", "gone", 3, 1, True),
        ("eng~derived", "refused", 5, 1, False),
        ("eng~derived", "bos", 4, 1, False),
        ("eng~derived", "labelled", 6, 1, False),
        ("eng", "plain", 0, 1, False),
        ("ops~derived", "elsewhere", 3, 1, False),
    ]
    for ns, key, label, version, gone in rows:
        await _put_row(kept, ORG, ns, key, label, version, gone=gone, memory_id=str(uuid4()))
    every = memory_reads.Identity(org=ORG, namespace="eng", agent="*", user_id="*", session_id="*")

    ids = await _kept_list_ids()
    assert ids is not None and ids["kept_sets"] == (3,)
    listed = await memory_reads.list_by_namespace(every, scope=WHOLE_NAMESPACE, preview=True, **ids)
    mine = [("eng~derived", "both"), ("eng~derived", "kept")]
    assert sorted((r.namespace, r.memory_key) for r in listed) == mine
    assert await memory_reads.count_by_namespace(every, scope=WHOLE_NAMESPACE, **ids) == 2
    scored: list[tuple[str, str]] = []

    async def entries(input: Any, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> list[Any]:
        scored.extend((r["namespace"], r["memory_key"]) for r in rows)
        return []

    async def as_read(input: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return rows

    async def no_refs(*a: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(query, "_counted_page", as_read)
    monkeypatch.setattr(query, "_score_entries", entries)
    monkeypatch.setattr(query, "_instruction_refs", no_refs)
    served: ServedFlags = {
        "include_duplicates": False,
        "include_superseded": False,
        "include_proposed": False,
    }
    out = await query._list_by_score(_kept_list(sort_by="score"), None, served, ids, None)
    assert (sorted(scored), out.total) == (mine, 2)
    # the list of every row serves one version of `both`: the newer, shared one
    plain = await memory_reads.list_by_namespace(every, scope=WHOLE_NAMESPACE, preview=True)
    assert sorted((r.namespace, r.memory_key) for r in plain) == [
        ("eng", "both"),
        ("eng", "plain"),
        ("eng~derived", "kept"),
        ("eng~derived", "labelled"),
    ]
