"""Which mirrored copies a search's facet counts hold (`facet_reads.count_set`): the
access-list groups of the plan's mirrors that the reader's plan admits, checked as they
are read, the first `knowledge_facet_count_access_lists_max` of them in the statement's
order; the bound falls after the check, so a group whose list does not admit the reader
takes no place in it and sets no reason. A defect these fail on: a group of two lists
that share a hash counted under one of them, more admitted groups kept than the setting
allows or the groups left out unsaid, a group the plan refuses counted, given a place in
the bound or a reason, a plan that failed while it judged still admitting groups, a
group counted under a list its committed head no longer carries, the hits' failed or
unread mirror checks not carried into the counts, a copy read for an unmarked request,
every list judged in one plan check that holds the ranked legs' copy checks back, lists
judged once the search nears its cut or the lists read its timeout, a read that was cut
answered with another reason, a lists statement sent outside private work or with a
bound on its groups, a count set built from a part of a failed lists read, and a lists
read left open."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.reader_identity import ReaderIdentity
from server.core import ch, cut_deadline, pg
from server.core.diagnostics import public_diagnostics
from server.core.errors import OverloadedError
from server.knowledge.app import facet_reads
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.store import document_facets
from server.knowledge.store import documents as documents_store
from server.knowledge.store.document_facets import MirrorGroup
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

MIRROR = "m-0001"


@dataclass
class _Plan:
    """The parts of a `ReadPlan` the counts read: its marks, its sources, the coarse keys
    of its reader (`discovery_keys`, the plan's own) and `admits`."""

    admitted: set[str] = field(default_factory=set)
    marked: bool = True
    unread: bool = False
    failed: bool = False
    fail_on_admits: bool = False
    # The checks answered before `fail_on_admits` fails one.
    answered_first: int = 0
    asked: list[list[tuple[str, str, str]]] = field(default_factory=list)
    discovery_reader: Any = None
    discovery_sources: dict[tuple[str, str], str] = field(
        default_factory=lambda: {(MIRROR, "s1"): "eng", (MIRROR, "s2"): "eng", ("m-9", "s3"): "x"}
    )
    mappings: dict[str, Any] = field(default_factory=dict)
    admission: Any = None  # no group audience

    def discovery_keys(self) -> list[str]:
        return ReadPlan.discovery_keys(self)  # type: ignore[arg-type]

    def discovery_tags(self) -> list[str]:
        return []

    async def admits(self, sets: list[tuple[str, str, str]]) -> frozenset[tuple[str, str, str]]:
        self.asked.append(list(sets))
        if self.fail_on_admits and len(self.asked) > self.answered_first:
            self.failed = True
            return frozenset()
        return frozenset(s for s in sets if s[2] in self.admitted)


def _group(sid: str, n: int, *, lists: int = 1, items: int = 1) -> MirrorGroup:
    return MirrorGroup(MIRROR, sid, n, f"doc-{n}#{sid}", items, lists, f'{{"emails":["{n}"]}}')


@dataclass
class _Mirror:
    """The groups the mirror statement answers, in its order, each read's keyword
    arguments, how many groups were pulled off it and whether the task that read it
    closed it."""

    groups: list[MirrorGroup] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    # (n, error): the read raises `error` once `n` groups were pulled.
    fails_after: tuple[int, Exception] | None = None
    pulled: int = 0
    # False for a read its reader dropped open: the event loop closes that one later, in
    # a task of its own, outside the block that marks the read.
    closed: bool = False


@pytest.fixture
def mirror(monkeypatch: pytest.MonkeyPatch) -> _Mirror:
    """The mirror statement answered from `_Mirror.groups`, every other read empty."""
    RecordingCH(strict=False).install(monkeypatch)
    out = _Mirror()

    async def mirror_groups(
        where: Any, params: Any, **kw: Any
    ) -> AsyncGenerator[MirrorGroup, None]:
        out.calls.append({**kw, "params": params})
        reader = asyncio.current_task()
        try:
            for group in out.groups:
                if out.fails_after is not None and out.pulled == out.fails_after[0]:
                    raise out.fails_after[1]
                out.pulled += 1
                yield group
        finally:
            out.closed = asyncio.current_task() is reader

    monkeypatch.setattr(document_facets, "mirror_groups", mirror_groups)
    return out


@pytest.fixture
def committed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    """The Postgres authority, each committed-lists read recorded and answered with no
    head."""
    asked: list[tuple[str, list[str]]] = []

    async def committed_lists(org: str, namespace: str, uris: list[str]) -> dict[str, str]:
        asked.append((namespace, uris))
        return {}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(documents_store, "committed_lists", committed_lists)
    return asked


def _query(org: str = "acme", namespace: str = "eng") -> HybridSearchQuery:
    return HybridSearchQuery(
        org=org, namespaces=(namespace,), embedding_model="fake", query_vec=[], top_k=1
    )


async def test_an_admitted_group_is_counted_under_its_home(mirror: _Mirror) -> None:
    mirror.groups += [_group("s1", 1, items=5), _group("s2", 2)]
    plan = _Plan(admitted={'{"emails":["1"]}'})
    got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    assert got.mirrors == (MIRROR,) and got.partial is None
    assert got.params["admitted"] == [(MIRROR, "s1", 1)]
    assert got.params["nss"] == ["eng", MIRROR]
    # Only the sources registered in the namespaces searched are read, and no ranking
    # input is bound.
    (call,) = mirror.calls
    assert call["source_tags"] == ["source-id:s1", "source-id:s2"]
    assert call["params"]["nss"] == [MIRROR]
    assert "q" not in call["params"] and "top_k" not in call["params"]
    # Outside the Postgres authority the stored access keys narrow the copies read.
    assert call["coarse"] == ["anyone"]
    assert got.params["home_from"] == [f"{MIRROR}#s1", f"{MIRROR}#s2"]
    assert got.params["home_to"] == ["eng", "eng"]
    assert any("{admitted:Array(Tuple(String, String, UInt64))}" in t for t in got.where)


async def test_a_group_of_two_lists_is_left_out_and_said(mirror: _Mirror) -> None:
    mirror.groups += [_group("s1", 1, lists=2), _group("s2", 2)]
    plan = _Plan(admitted={'{"emails":["1"]}', '{"emails":["2"]}'})
    got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    assert plan.asked == [[(MIRROR, "s2", '{"emails":["2"]}')]]
    assert got.params["admitted"] == [(MIRROR, "s2", 2)]
    assert got.partial == "access_lists"


async def test_admitted_groups_past_the_setting_are_left_out_and_said(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_facet_count_access_lists_max", 64)
    mirror.groups += [_group("s1", n) for n in range(70)]
    plan = _Plan(admitted={g.access_json for g in mirror.groups})
    got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    (asked,) = plan.asked
    assert len(asked) == 70
    assert got.params["admitted"] == [(MIRROR, "s1", n) for n in range(64)]
    assert got.partial == "access_lists"


def _real_plan(monkeypatch: pytest.MonkeyPatch) -> ReadPlan:
    """A plan of the reader `u1` over the source `s1` of `MIRROR`, registered in the
    namespace `a` and listed now, its scope kept as built."""

    async def refreshed(self: ReadPlan) -> None:
        return None

    monkeypatch.setattr(ReadPlan, "_refresh_scope", refreshed)
    return ReadPlan(
        "org-a",
        sources={(MIRROR, "s1"): "a"},
        listing_starts={(MIRROR, "s1"): datetime.now(UTC)},
        reader=ReaderIdentity("u1", frozenset({"u1@example.com"}), frozenset({"example.com"})),
        marked=True,
        _bindings=((MIRROR, "s1", "a"),),
    )


def _listed(n: int, access: AccessList, *, items: int = 1, at: str = "") -> MirrorGroup:
    """The group of the copies of `s1` under `access`, its hash `n`, its first copy at
    the address `at`."""
    return MirrorGroup(MIRROR, "s1", n, f"{at or f'doc-{n}'}#s1", items, 1, to_json(access))


async def test_one_count_set_for_every_kind_of_copy_the_reader_is_not_shown(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count set of a reader whose one list admits it, beside 63 lists that name
    other readers, is the same whether the copy at one more address is stored under a
    list that does not admit the reader, stored under a list that admits the reader and
    that search and listing do not show it, absent, or deleted."""
    monkeypatch.setattr(settings, "knowledge_facet_count_access_lists_max", 64)
    others = [
        _listed(n, AccessList(emails=(f"u2+{n}@example.com",)), items=5) for n in range(1, 64)
    ]
    own = _listed(200, AccessList(emails=("u1@example.com",)))
    one = "doc://made-up/one"
    # The statement's order: the largest groups first, then by hash.
    worlds = {
        "not readable": [_listed(100, AccessList(emails=("u2@example.com",)), at=one)],
        "readable and not shown": [_listed(100, AccessList(domains=("example.com",)), at=one)],
        "absent": [],
        "deleted": [],  # the statement answers no group for a deleted copy
    }
    got = {}
    for kind, stored in worlds.items():
        mirror.groups = [*others, *stored, own]
        got[kind] = await facet_reads.count_set(_query("org-a", "a"), _real_plan(monkeypatch))
    for kind, count_set in got.items():
        assert count_set == got["absent"], kind
    expected = got["absent"]
    assert expected.mirrors == (MIRROR,) and expected.partial is None
    assert expected.params["admitted"] == [(MIRROR, "s1", 200)]


async def test_the_lists_the_reader_is_shown_pass_the_bound(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_facet_count_access_lists_max", 64)
    mirror.groups += [_group("s1", n) for n in range(100)]
    shown = [g for g in mirror.groups if g.list_hash % 5 in (0, 2)]  # 40 over the whole order
    plan = _Plan(admitted={g.access_json for g in shown})
    got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    assert got.params["admitted"] == [(MIRROR, "s1", g.list_hash) for g in shown]
    assert len(shown) == 40 and got.partial is None


async def test_the_bound_counts_the_admitted_groups(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_facet_count_access_lists_max", 64)
    monkeypatch.setattr(facet_reads, "ADMIT_BATCH", 16)
    mirror.groups += [_group("s1", n) for n in range(200)]
    plan = _Plan(admitted={g.access_json for g in mirror.groups if g.list_hash % 2 == 0})
    got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    # The first 64 admitted, in the statement's order.
    assert got.params["admitted"] == [(MIRROR, "s1", n) for n in range(0, 128, 2)]
    assert got.partial == "access_lists"
    # The read is closed in the batch whose admitted groups pass the bound.
    assert mirror.pulled == 144 and mirror.closed


async def test_a_list_that_does_not_admit_the_reader_sets_no_reason(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_facet_count_access_lists_max", 64)
    mirror.groups += [_group("s1", n) for n in range(70)]
    got = await facet_reads.count_set(_query(), _Plan())  # type: ignore[arg-type]
    assert (got.mirrors, got.partial) == ((), None)
    assert mirror.pulled == 70


async def test_a_refused_group_leaves_nothing_readable_out(mirror: _Mirror) -> None:
    mirror.groups += [_group("s1", 1)]
    got = await facet_reads.count_set(_query(), _Plan())  # type: ignore[arg-type]
    assert (got.mirrors, got.partial) == ((), None)
    assert "admitted" not in got.params


async def test_a_plan_that_fails_while_judging_admits_none(mirror: _Mirror) -> None:
    mirror.groups += [_group("s1", 1)]
    plan = _Plan(admitted={'{"emails":["1"]}'}, fail_on_admits=True)
    got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    assert (got.mirrors, got.partial) == ((), "sources_unread")


async def test_a_plan_that_fails_in_a_later_batch_is_shown_nothing(
    mirror: _Mirror, committed: list[tuple[str, list[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A guard: the groups admitted before the plan failed are not kept, no group is
    read after the failed check, and no committed list is read for them."""
    monkeypatch.setattr(facet_reads, "ADMIT_BATCH", 1)
    mirror.groups += [_group("s1", n) for n in range(3)]
    plan = _Plan(
        admitted={g.access_json for g in mirror.groups}, fail_on_admits=True, answered_first=1
    )
    got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    assert (got.mirrors, got.partial) == ((), "sources_unread")
    assert "admitted" not in got.params
    assert len(plan.asked) == 2 and mirror.pulled == 2 and mirror.closed
    assert committed == []


async def test_under_the_postgres_authority_a_moved_list_is_left_out_and_said(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    ann = '{"unread": false, "emails": ["ann@example.com"]}'
    bob = '{"unread": false, "emails": ["bob@example.com"]}'
    mirror.groups += [
        MirrorGroup(MIRROR, "s1", 1, "doc-1#s1", 1, 1, ann),
        MirrorGroup(MIRROR, "s2", 2, "doc-2#s2", 1, 1, bob),
    ]
    # The first group's committed head still carries its list, keys in another order; the
    # second's moved to a list ClickHouse has not published yet.
    heads = {
        "doc-1#s1": '{"emails": ["ann@example.com"], "unread": false}',
        "doc-2#s2": '{"unread": false, "emails": ["eve@example.com"]}',
    }
    asked: list[tuple[str, list[str]]] = []

    async def committed_lists(org: str, namespace: str, uris: list[str]) -> dict[str, str]:
        asked.append((namespace, uris))
        return {u: heads[u] for u in uris}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(documents_store, "committed_lists", committed_lists)
    plan = _Plan(admitted={ann, bob})
    got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    assert asked == [(MIRROR, ["doc-1#s1", "doc-2#s2"])]
    assert got.params["admitted"] == [(MIRROR, "s1", 1)]
    assert got.partial == "access_lists"
    # The Postgres authority filters by the committed lists, not by stored access keys.
    (call,) = mirror.calls
    assert call["coarse"] is None


@pytest.mark.parametrize(
    ("plan", "partial"),
    [
        (_Plan(failed=True), "sources_unread"),
        (_Plan(unread=True), "sources_unread"),
        (_Plan(marked=False), None),
    ],
)
async def test_no_mirror_is_read_for_an_unread_failed_or_unmarked_plan(
    mirror: _Mirror, plan: _Plan, partial: str | None
) -> None:
    mirror.groups += [_group("s1", 1)]
    got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    assert mirror.calls == [] and plan.asked == []
    assert (got.mirrors, got.partial) == ((), partial)


async def test_lists_are_judged_a_batch_at_a_time(mirror: _Mirror) -> None:
    mirror.groups += [_group("s1", n) for n in range(300)]
    plan = _Plan(admitted={g.access_json for g in mirror.groups})
    got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    assert [len(asked) for asked in plan.asked] == [facet_reads.ADMIT_BATCH, 44]
    assert len(got.params["admitted"]) == 300 and got.partial is None


async def test_a_copy_check_of_the_ranked_legs_runs_between_two_batches(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(facet_reads, "ADMIT_BATCH", 1)
    mirror.groups += [_group("s1", n) for n in range(3)]
    order: list[str] = []
    judging, slow = asyncio.Event(), asyncio.Event()

    async def refreshed(self: ReadPlan) -> None:
        return None

    async def admitted_sets(self: ReadPlan, sets: Any, *, shown: bool) -> frozenset[Any]:
        order.append("lists")
        judging.set()
        await slow.wait()  # the first batch holds the plan until the ranked check waits
        return frozenset(sets)

    async def copies(self: ReadPlan, candidates: Any, *, chunks: bool) -> list[Any]:
        order.append("copies")
        return []

    monkeypatch.setattr(ReadPlan, "_refresh_scope", refreshed)
    monkeypatch.setattr(ReadPlan, "_admitted_sets", admitted_sets)
    monkeypatch.setattr(ReadPlan, "_check", copies)
    plan = ReadPlan(
        "acme", sources={(MIRROR, "s1"): "eng"}, marked=True, _bindings=((MIRROR, "s1", "eng"),)
    )
    counting = asyncio.create_task(facet_reads.count_set(_query(), plan))
    await asyncio.wait_for(judging.wait(), 5)
    ranked = asyncio.create_task(plan.check([{"namespace": MIRROR, "source_uri": "doc-0#s1"}]))
    await asyncio.sleep(0)  # the ranked check now waits for the plan
    slow.set()
    await asyncio.wait_for(ranked, 5)
    got = await asyncio.wait_for(counting, 5)
    assert order == ["lists", "copies", "lists", "lists"]
    assert len(got.params["admitted"]) == 3 and got.partial is None


@pytest.mark.parametrize(("lists", "admitted"), [(1, [(MIRROR, "s1", 0)]), (2, [])])
async def test_lists_left_as_the_search_nears_its_cut_are_not_judged_and_said(
    mirror: _Mirror,
    monkeypatch: pytest.MonkeyPatch,
    lists: int,
    admitted: list[tuple[str, str, int]],
) -> None:
    """The groups after the first batch are left out and the answer says `deadline`. A
    first group of two lists is left out as well, and of the two reasons that apply the
    answer says `deadline`."""
    monkeypatch.setattr(facet_reads, "ADMIT_BATCH", 1)
    mirror.groups += [_group("s1", 0, lists=lists), _group("s1", 1), _group("s1", 2)]
    plan = _Plan(admitted={g.access_json for g in mirror.groups})
    # The search reaches the reserve before its cut once the first batch is judged.
    with cut_deadline.cut_by(lambda: facet_reads.CUT_RESERVE_S if plan.asked else 5.0):
        got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    assert len(plan.asked) == 1
    assert got.params.get("admitted", []) == admitted
    assert got.partial == "deadline"


@pytest.mark.parametrize(
    ("timeout_s", "groups", "batches", "partial"),
    [(30.0, 3, 1, "deadline"), (30.0, 1, 1, "deadline"), (0.0, 3, 3, None)],
)
async def test_lists_left_as_their_read_nears_its_timeout_are_not_read_and_said(
    mirror: _Mirror,
    monkeypatch: pytest.MonkeyPatch,
    timeout_s: float,
    groups: int,
    batches: int,
    partial: str | None,
) -> None:
    """With no cut declared, the read of the lists ends a reserve before the read
    timeout it was sent with, keeping the groups admitted until then: no group is asked
    of a statement whose time may have ended, so the answer says `deadline` whether or
    not a group was left to read. A timeout of 0 is none, and every batch is judged."""
    monkeypatch.setattr(facet_reads, "ADMIT_BATCH", 1)
    mirror.groups += [_group("s1", n) for n in range(groups)]
    plan = _Plan(admitted={g.access_json for g in mirror.groups})
    monkeypatch.setattr(facet_reads, "class_timeout_s", lambda cls: timeout_s)
    # The clock reaches the reserve before the timeout once the first batch is judged.
    monkeypatch.setattr(
        facet_reads, "_clock", lambda: 30.0 - facet_reads.CUT_RESERVE_S if plan.asked else 0.0
    )
    got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    (call,) = mirror.calls
    assert call["timeout_s"] == timeout_s
    assert len(plan.asked) == batches and mirror.pulled == batches and mirror.closed
    assert got.params["admitted"] == [(MIRROR, "s1", n) for n in range(batches)]
    assert got.partial == partial


async def test_a_batch_read_as_the_lists_read_nears_its_timeout_is_not_judged(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror.groups += [_group("s1", n) for n in range(3)]
    plan = _Plan(admitted={g.access_json for g in mirror.groups})
    monkeypatch.setattr(facet_reads, "class_timeout_s", lambda cls: 30.0)
    # The clock reaches the reserve before the timeout while the first batch is read.
    monkeypatch.setattr(
        facet_reads, "_clock", lambda: 30.0 - facet_reads.CUT_RESERVE_S if mirror.pulled else 0.0
    )
    got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    assert plan.asked == [] and mirror.closed
    assert (got.mirrors, got.partial) == ((), "deadline")


def _marks() -> tuple[bool, bool, str]:
    """Whether diagnostics are public, whether reads are sequential, and the query tag."""
    return (public_diagnostics(), ch.sequential_reads_active(), ch.current_query_tag())


@dataclass
class _SeenCH(RecordingCH):
    """A client that records the marks each streamed read is opened under and, as each
    stream is left, whether the task that opened it left it."""

    seen: list[tuple[bool, bool, str]] = field(default_factory=list)
    left: list[bool] = field(default_factory=list)

    @asynccontextmanager
    async def raw_stream(
        self, sql: str, params: dict[str, Any] | None = None, **kw: Any
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        self.seen.append(_marks())
        opener = asyncio.current_task()
        try:
            async with super().raw_stream(sql, params, **kw) as body:
                yield body
        finally:
            self.left.append(asyncio.current_task() is opener)


def _row(n: int) -> dict[str, Any]:
    """The row of the lists statement for the group of `s1` under the hash `n`."""
    return {
        "namespace": MIRROR,
        "sid": "s1",
        "list_hash": n,
        "representative": f"doc-{n}#s1",
        "items": 1,
        "lists": 1,
        "list_json": f'{{"emails":["{n}"]}}',
    }


async def test_the_lists_statement_is_sent_as_private_sequential_tagged_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A guard: the stream of the lists is opened and read inside the block that marks
    the read private, sequential and tagged, and its statement carries no bound on the
    groups."""
    client = _SeenCH(strict=False)
    client.on("uniqExact(access_json)", [_row(1)]).install(monkeypatch)
    plan = _Plan(admitted={'{"emails":["1"]}'})
    got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    assert got.params["admitted"] == [(MIRROR, "s1", 1)]
    assert client.seen == [(False, True, "knowledge.facets.mirror_lists")]
    assert _marks() == (True, False, "")
    (sent,) = client.statements("uniqExact(access_json)")
    assert " LIMIT " not in sent.sql and "groups" not in sent.params


@pytest.mark.parametrize(("rows", "cancelled"), [(2, True), (65, False)])
async def test_a_lists_read_left_before_its_stream_ends_closes_the_stream(
    monkeypatch: pytest.MonkeyPatch, rows: int, cancelled: bool
) -> None:
    """A guard, over the real `mirror_groups`: the task that opened the stream of the
    lists has left it when the count set ends, for a count cancelled while its first
    batch is judged and for a read that ends at the first admitted group past the
    bound."""
    monkeypatch.setattr(settings, "knowledge_facet_count_access_lists_max", 64)
    monkeypatch.setattr(facet_reads, "ADMIT_BATCH", 1)
    client = _SeenCH(strict=False)
    client.on("uniqExact(access_json)", [_row(n) for n in range(rows)]).install(monkeypatch)
    plan = _Plan(admitted={_row(n)["list_json"] for n in range(rows)})
    judging, never = asyncio.Event(), asyncio.Event()

    async def admits(sets: list[tuple[str, str, str]]) -> frozenset[tuple[str, str, str]]:
        judging.set()
        await never.wait()
        return frozenset(sets)

    if cancelled:
        monkeypatch.setattr(plan, "admits", admits)
    counting = asyncio.create_task(facet_reads.count_set(_query(), plan))  # type: ignore[arg-type]
    if cancelled:
        await asyncio.wait_for(judging.wait(), 5)
        assert client.left == []
        counting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(counting, 5)
    else:
        got = await asyncio.wait_for(counting, 5)
        assert got.params["admitted"] == [(MIRROR, "s1", n) for n in range(64)]
        assert got.partial == "access_lists"
    assert client.left == [True]


async def test_a_lists_read_that_fails_serves_no_count_from_a_part(
    mirror: _Mirror, committed: list[tuple[str, list[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A guard: a lists read that ends in an error fails the count set, whatever was
    admitted before it."""
    monkeypatch.setattr(facet_reads, "ADMIT_BATCH", 1)
    mirror.groups += [_group("s1", n) for n in range(3)]
    mirror.fails_after = (1, OverloadedError("every streaming read of this process is busy"))
    plan = _Plan(admitted={g.access_json for g in mirror.groups})
    with pytest.raises(OverloadedError):
        await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    assert len(plan.asked) == 1 and mirror.pulled == 1
    assert committed == []


async def test_a_cancelled_count_closes_its_lists_read(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A guard: a count cancelled while a batch is judged closes its lists read."""
    monkeypatch.setattr(facet_reads, "ADMIT_BATCH", 1)
    mirror.groups += [_group("s1", n) for n in range(3)]
    plan = _Plan(admitted={g.access_json for g in mirror.groups})
    judging, never = asyncio.Event(), asyncio.Event()

    async def admits(sets: list[tuple[str, str, str]]) -> frozenset[tuple[str, str, str]]:
        judging.set()
        await never.wait()
        return frozenset(sets)

    monkeypatch.setattr(plan, "admits", admits)
    counting = asyncio.create_task(facet_reads.count_set(_query(), plan))  # type: ignore[arg-type]
    await asyncio.wait_for(judging.wait(), 5)
    assert mirror.pulled == 1 and not mirror.closed
    counting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(counting, 5)
    assert mirror.closed
