"""Which mirrored copies a search's facet counts hold (`facet_reads.count_set`): the
access-list groups of the plan's mirrors that the reader's plan admits. A defect these
fail on: a group of two lists that share a hash counted under one of them, more groups
judged than the setting allows or the cut left unsaid, a group the plan refuses counted,
a plan that failed while it judged still admitting groups, a group counted under a list
its committed head no longer carries, the hits' failed or unread mirror checks not
carried into the counts, a copy read for an unmarked request, every list judged in one
plan check that holds the ranked legs' copy checks back, and lists judged once the
search nears its cut."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.core import cut_deadline, pg
from server.knowledge.app import facet_reads
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.app.source_access import ReadPlan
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
    asked: list[list[tuple[str, str, str]]] = field(default_factory=list)
    discovery_reader: Any = None
    discovery_sources: dict[tuple[str, str], str] = field(
        default_factory=lambda: {(MIRROR, "s1"): "eng", (MIRROR, "s2"): "eng", ("m-9", "s3"): "x"}
    )
    mappings: dict[str, Any] = field(default_factory=dict)

    def discovery_keys(self) -> list[str]:
        return ReadPlan.discovery_keys(self)  # type: ignore[arg-type]

    async def admits(self, sets: list[tuple[str, str, str]]) -> frozenset[tuple[str, str, str]]:
        self.asked.append(list(sets))
        if self.fail_on_admits:
            self.failed = True
            return frozenset()
        return frozenset(s for s in sets if s[2] in self.admitted)


def _group(sid: str, n: int, *, lists: int = 1, items: int = 1) -> MirrorGroup:
    return MirrorGroup(MIRROR, sid, n, f"doc-{n}#{sid}", items, lists, f'{{"emails":["{n}"]}}')


@dataclass
class _Mirror:
    """The groups the mirror statement answers, and each call's keyword arguments."""

    groups: list[MirrorGroup] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
def mirror(monkeypatch: pytest.MonkeyPatch) -> _Mirror:
    """The mirror statement answered from `_Mirror.groups`, every other read empty."""
    RecordingCH(strict=False).install(monkeypatch)
    out = _Mirror()

    async def mirror_groups(where: Any, params: Any, **kw: Any) -> list[MirrorGroup]:
        out.calls.append({**kw, "params": params})
        return out.groups[: kw["groups"]]

    monkeypatch.setattr(document_facets, "mirror_groups", mirror_groups)
    return out


def _query() -> HybridSearchQuery:
    return HybridSearchQuery(
        org="acme", namespaces=("eng",), embedding_model="fake", query_vec=[], top_k=1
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


async def test_groups_past_the_setting_are_cut_and_said(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_facet_count_access_lists_max", 64)
    mirror.groups += [_group("s1", n) for n in range(70)]
    plan = _Plan(admitted={g.access_json for g in mirror.groups})
    got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    (call,) = mirror.calls
    assert call["groups"] == 65
    (asked,) = plan.asked
    assert len(asked) == 64
    assert len(got.params["admitted"]) == 64
    assert got.partial == "access_lists"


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


async def test_lists_left_as_the_search_nears_its_cut_are_not_judged_and_said(
    mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(facet_reads, "ADMIT_BATCH", 1)
    mirror.groups += [_group("s1", n) for n in range(3)]
    plan = _Plan(admitted={g.access_json for g in mirror.groups})
    # The search reaches the reserve before its cut once the first batch is judged.
    with cut_deadline.cut_by(lambda: facet_reads.CUT_RESERVE_S if plan.asked else 5.0):
        got = await facet_reads.count_set(_query(), plan)  # type: ignore[arg-type]
    assert len(plan.asked) == 1
    assert got.params["admitted"] == [(MIRROR, "s1", 0)]
    assert got.partial == "deadline"
