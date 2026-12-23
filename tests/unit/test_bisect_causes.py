"""An issue's causes as code.bisect_candidates reads them: its `caused_by` links through
the paged end read a fetch makes, with every authority and, when that read was cut
short, once more for the strong links alone, their other ends kept as stored, each
number kept only once the tracker answers it as a pull request of the link's
repository, and the tracker's `caused_by` edges as leads. A defect these fail on: a link
whose owner the caller cannot read naming a cause, a downgraded extractor link counted
strong, a pull request that is no stored document dropped, a number the tracker does
not answer, or answers for another repository, used or crowding out one it answers,
leads at the issue cutting a strong link out, a second read when the first held every
link, a busy link read past its pages or counted twice, a read started with too little
of the deadline left, or a failed or slow read taking the tracker's edges with it."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from datetime import timedelta
from typing import Any

import pytest

from server.code.app import bisect_causes
from server.code.app.bisect_facts import _CUT, _DEADLINE
from server.knowledge.app import item_links_read
from server.knowledge.domain.addresses import canonical, key
from server.knowledge.domain.item_links import AuthorityTerms, EndRow, RowPosition
from server.observability import degradations
from server.settings import settings
from server.tracker.domain.errors import TrackerUnavailable
from tests.fixtures.links.link_world import AT, ORG, LinkWorld

TRACKER = "tracker-app"
APP, DOCS = "acme/app", "acme/docs"
ISSUE = "https://code.example.com/acme/app/issues/100"
TICKET = "tickets/100.md"
BLOCK = "block:notes/cause@1"


def pr(n: int) -> str:
    return f"https://code.example.com/acme/app/pull/{n}"


def _key(n: int) -> int:
    """The key of pull request `n`'s address: the order a read cut short keeps."""
    return key(ORG, canonical(pr(n)))


# The authority term with every row at its stored authority: `LinkWorld` serves that one.
_STORED = AuthorityTerms("", "if(0, 'lead', toString(authority))")


class Downgrading(LinkWorld):
    """A world whose end read, when the authority term downgrades every extractor, serves
    an `extractor:` row as a lead, or leaves it out of a strong read, as the statement's
    terms do."""

    async def end_rows(self, org: str, keys: Any, owners: Any, **kw: Any) -> list[EndRow]:
        terms: AuthorityTerms = kw.pop("terms")
        rows = await super().end_rows(
            org, keys, owners, terms=dataclasses.replace(_STORED, where=terms.where), **kw
        )
        if "startsWith(asserter, 'extractor:')" not in terms.served:
            return rows
        down = [r for r in rows if r.asserter.startswith("extractor:")]
        if terms.where:
            return [r for r in rows if r not in down]
        return [r._replace(authority="lead") if r in down else r for r in rows]


class Tracker:
    """The tracker under `TRACKER`, of repositories `acme/app` and `acme/docs`: pull
    requests `prs` and issues `issues` of `repo`; `down` refuses every read. `reads`
    keeps the numbers each read asked."""

    def __init__(
        self, *prs: int, issues: tuple[int, ...] = (), down: bool = False, repo: str = APP
    ) -> None:
        self.rows = {
            n: {"repo": repo, "number": n, "is_pr": 1, "title": f"Change {n}"} for n in prs
        }
        self.rows |= {
            n: {"repo": repo, "number": n, "is_pr": 0, "title": "An issue"} for n in issues
        }
        self.down = down
        self.reads: list[list[int]] = []

    def repos(self) -> list[str]:
        return [APP, DOCS]

    async def items_by_number(self, org: str, ns: str, nums: list[int]) -> dict[int, Any]:
        assert (org, ns) == (ORG, TRACKER)
        self.reads.append(list(nums))
        if self.down:
            raise TrackerUnavailable("breaker OPEN")
        return {n: self.rows[n] for n in nums if n in self.rows}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Downgrading:
    w = Downgrading()
    w.doc(TICKET)
    w.install(monkeypatch)

    async def every_replica(_migration: int) -> bool:
        return True

    monkeypatch.setattr(bisect_causes, "fleet_at_cached", every_replica)
    return w


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The arguments and answer of each `node_links` call."""
    seen: list[dict[str, Any]] = []
    real = item_links_read.node_links

    async def spy(scope: Any, seeds: Any, pairs: Any, terms: Any, want: int, **kw: Any) -> Any:
        got = await real(scope, seeds, pairs, terms, want, **kw)
        seen.append({"scope": scope, "pairs": pairs, "terms": terms, "want": want, **kw})
        seen[-1]["links"] = [link for nl in got.values() for link in nl.links]
        return got

    monkeypatch.setattr(item_links_read, "node_links", spy)
    return seen


async def causes(tracker: Tracker, *edge_leads: int, url: str = ISSUE) -> Any:
    return await bisect_causes.issue_causes(tracker, ORG, TRACKER, {"url": url}, list(edge_leads))


async def test_links_name_strong_and_lead_causes_the_tracker_answers_as_pull_requests(
    world: Downgrading, reads: list[dict[str, Any]]
) -> None:
    world.link(TICKET, ISSUE, pr(77), relation="caused_by", asserter=BLOCK)
    world.link(TICKET, ISSUE, pr(78), relation="caused_by", asserter=BLOCK, authority="lead")
    world.link(TICKET, ISSUE, pr(79), relation="caused_by", asserter=BLOCK)  # no row
    world.link(TICKET, ISSUE, pr(80), relation="caused_by", authority="lead")  # an issue
    world.link(TICKET, ISSUE, pr(82), relation="references", asserter=BLOCK)  # not a cause
    tracker = Tracker(77, 78, 81, 82, issues=(80,))

    got = await causes(tracker, 81, 77)

    # No stored document holds a pull request's address: each still reaches the tracker.
    # The tracker's own edge leads the leads.
    assert (got.strong, got.leads) == ([77], [81, 78])
    assert sorted(got.rows) == [77, 78, 81] and got.rows[78]["title"] == "Change 78"
    (asked,) = tracker.reads
    assert sorted(asked) == [77, 78, 79, 80, 81] and set(asked[:2]) == {77, 79}
    # The read with every authority held each link: no second read for the strong ones
    (read,) = reads
    assert read["pairs"] == (("caused_by", "out"),) and read["ends"] == "stored"
    assert read["terms"] == item_links_read.authority_terms(read["scope"], "all")
    assert read["want"] == bisect_causes.CAUSES_READ
    assert TRACKER in read["scope"].namespaces
    strong = {link.other_address for link in read["links"] if link.authority == "strong"}
    assert strong == {pr(77), pr(79)}


async def test_a_link_names_the_pull_request_of_its_own_repository(world: Downgrading) -> None:
    """The row read keys by number alone: a link to `acme/app` pull request 77 names
    nothing when the tracker answers 77 with `acme/docs`' pull request, which only the
    tracker's own edge to 77 makes a lead."""
    world.link(TICKET, ISSUE, pr(77), relation="caused_by", asserter=BLOCK)
    other = Tracker(77, repo=DOCS)

    assert await causes(other) == bisect_causes.IssueCauses()
    got = await causes(other, 77)
    assert (got.strong, got.leads) == ([], [77]) and got.rows[77]["repo"] == DOCS
    got = await causes(Tracker(77, repo="Acme/App"))  # the repository without case
    assert (got.strong, got.leads) == ([77], [])


async def test_a_downgraded_extractor_link_is_a_lead_as_a_fetch_shows_it(
    world: Downgrading, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = item_links_read.scope_for

    async def downgraded(*args: Any, **kw: Any) -> item_links_read.LinkScope:
        scope = await real(*args, **kw)
        return dataclasses.replace(scope, downgraded=item_links_read.EVERY_EXTRACTOR)

    monkeypatch.setattr(item_links_read, "scope_for", downgraded)
    world.link(TICKET, ISSUE, pr(77), relation="caused_by", asserter="extractor:refs@1")

    got = await causes(Tracker(77))

    assert (got.strong, got.leads) == ([], [77])
    world.doc(ISSUE)
    world.doc(pr(77))
    graph = await world.get(ISSUE, authority="all")
    assert [(e["to"], e["authority"]) for e in graph["edges"]] == [(pr(77), "lead")]


async def test_a_link_whose_owner_the_caller_cannot_read_names_nothing(
    world: Downgrading,
) -> None:
    world.doc("tickets/hidden.md", ns="restricted")
    world.link("tickets/hidden.md", ISSUE, pr(77), ns="restricted", relation="caused_by")
    world.doc("tickets/withheld.md")
    world.withheld.add(("pub", "tickets/withheld.md"))
    world.link("tickets/withheld.md", ISSUE, pr(78), relation="caused_by")
    # The scope is addressed to the tracker's namespace; its items still need the reach.
    world.doc("tickets/tracked.md", ns=TRACKER)
    world.link("tickets/tracked.md", ISSUE, pr(79), ns=TRACKER, relation="caused_by")
    tracker = Tracker(77, 78, 79)

    got = await causes(tracker)

    assert got == bisect_causes.IssueCauses() and tracker.reads == []


async def test_a_busy_cause_reads_whole_in_pages_each_past_the_last(
    world: Downgrading, reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 10)
    for i in range(100):
        world.doc(f"o/{i:03d}.md")
        world.link(f"o/{i:03d}.md", ISSUE, pr(50), relation="caused_by", asserter=f"person:p{i}")
    world.link(TICKET, ISSUE, pr(77), relation="caused_by", authority="lead")

    got = await causes(Tracker(50, 77))

    assert (got.strong, got.leads) == ([50], [77])
    (read,) = reads
    busy = [link for link in read["links"] if link.other_address == pr(50)]
    assert len(busy) == 1 and len(busy[0].asserters) == 100
    per_end = max(bisect_causes.CAUSES_READ, 10) + 1
    assert len(world.pages) <= -(-101 // per_end) + 1
    assert all(p.per_end == per_end for p in world.pages)
    assert all(isinstance(a, RowPosition) for p in world.pages for a in p.after.values())


async def test_leads_at_the_issue_however_many_cut_no_strong_link_out(
    world: Downgrading, reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read cut short keeps its first links in key order: the strong read holds every
    strong link however many leads the issue carries, a strong one keyed past them all
    included."""
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 10)
    strong = max(range(1, 1000), key=_key)
    below = (n for n in range(1000, 3000) if _key(n) < _key(strong))
    leads = [next(below) for _ in range(2 * (bisect_causes.CAUSES_READ + 1) + 10)]
    for n in leads:
        world.link(TICKET, ISSUE, pr(n), relation="caused_by", authority="lead")
    world.link(TICKET, ISSUE, pr(strong), relation="caused_by", asserter=BLOCK)

    got = await causes(Tracker(strong, *leads))

    assert got.strong == [strong] and len(got.leads) == bisect_causes.CAUSES_MAX
    every, alone = reads
    assert pr(strong) not in {link.other_address for link in every["links"]}  # cut there
    assert alone["terms"] == item_links_read.authority_terms(alone["scope"], "strong")


async def test_an_unanswered_tracker_drops_every_cause(world: Downgrading) -> None:
    world.link(TICKET, ISSUE, pr(77), relation="caused_by")

    assert await causes(Tracker(77, 81, down=True), 81) == bisect_causes.IssueCauses()


async def test_each_authority_keeps_its_first_eight(world: Downgrading) -> None:
    for n in range(1, 11):
        world.link(TICKET, ISSUE, pr(n), relation="caused_by")
    tracker = Tracker(*range(1, 21))

    got = await causes(tracker, *range(11, 21))

    assert len(got.strong) == len(got.leads) == bisect_causes.CAUSES_MAX
    assert got.leads == list(range(11, 19)) and len(tracker.reads[0]) == 20


async def test_numbers_the_tracker_answers_with_no_pull_request_crowd_out_none(
    world: Downgrading,
) -> None:
    """Eight lead links to issues come before a ninth to a pull request in served order:
    the row read drops them before the cut, and the tracker's edge comes first."""
    for n in range(31, 40):
        at = AT - timedelta(minutes=n)  # newest first: 31 to 39
        world.link(TICKET, ISSUE, pr(n), relation="caused_by", authority="lead", at=at)

    got = await causes(Tracker(39, 40, issues=tuple(range(31, 39))), 40)

    assert (got.strong, got.leads) == ([], [40, 39])


async def test_one_row_read_asks_strong_numbers_then_edges_then_links(
    world: Downgrading,
) -> None:
    for n in range(200, 270):
        world.link(TICKET, ISSUE, pr(n), relation="caused_by", authority="lead")
    for n in (1, 2, 3):
        world.link(TICKET, ISSUE, pr(n), relation="caused_by", asserter=BLOCK)
    tracker = Tracker(1, 2, 3, 100, *range(200, 270))

    got = await causes(tracker, 100)

    (asked,) = tracker.reads
    assert len(asked) == bisect_causes.ROWS_READ
    assert set(asked[:3]) == {1, 2, 3} and asked[3] == 100
    assert sorted(got.strong) == [1, 2, 3] and got.leads[0] == 100


async def test_a_failed_link_read_leaves_the_trackers_edges(
    world: Downgrading, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.link(TICKET, ISSUE, pr(77), relation="caused_by", asserter=BLOCK)

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("link store down")

    monkeypatch.setattr(item_links_read, "node_links", broken)
    with degradations.scoped():
        got = await causes(Tracker(77, 81), 81)
        notes = degradations.current()

    assert (got.strong, got.leads) == ([], [81])
    assert any("knowledge: cause_links_dropped" in n for n in notes), notes


async def test_a_slow_link_read_leaves_the_trackers_edges_within_the_budget(
    world: Downgrading, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.link(TICKET, ISSUE, pr(77), relation="caused_by", asserter=BLOCK)

    async def slow(*_: Any, **__: Any) -> Any:
        await asyncio.sleep(5)

    monkeypatch.setattr(item_links_read, "node_links", slow)
    monkeypatch.setattr(settings, "tracker_live_bisect_budget_ms", 20)
    with degradations.scoped():
        got = await causes(Tracker(77, 81), 81)
        notes = degradations.current()
    assert (got.strong, got.leads) == ([], [81])
    assert any("knowledge: cause_links_timed_out" in n for n in notes), notes

    # The call's deadline, nearer than the budget, cuts the read and names it
    monkeypatch.setattr(settings, "tracker_live_bisect_budget_ms", 6000)
    monkeypatch.setattr(bisect_causes, "STAGE_MIN_S", 0.01)
    deadline, cut = _DEADLINE.set(time.monotonic() + 0.05), _CUT.set([])
    try:
        got = await causes(Tracker(77, 81), 81)
        assert got.leads == [81] and _CUT.get() == ["causes"]
    finally:
        _DEADLINE.reset(deadline)
        _CUT.reset(cut)


async def test_too_little_of_the_deadline_left_starts_no_link_read(
    world: Downgrading, reads: list[dict[str, Any]]
) -> None:
    world.link(TICKET, ISSUE, pr(77), relation="caused_by", asserter=BLOCK)
    left = bisect_causes.STAGE_MIN_S / 2
    deadline, cut = _DEADLINE.set(time.monotonic() + left), _CUT.set([])
    try:
        got = await causes(Tracker(77, 81), 81)
        assert (got.strong, got.leads) == ([], [81]) and _CUT.get() == ["causes"]
    finally:
        _DEADLINE.reset(deadline)
        _CUT.reset(cut)
    assert reads == [] and world.pages == []


async def test_no_link_is_read_before_the_tables_or_for_an_address_no_link_names(
    world: Downgrading, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.link(TICKET, ISSUE, pr(77), relation="caused_by")
    for url in ("", "https://code.example.com/acme/app/issues/1\x00"):
        assert await causes(Tracker(77), url=url) == bisect_causes.IssueCauses()

    async def behind(_migration: int) -> bool:
        return False

    monkeypatch.setattr(bisect_causes, "fleet_at_cached", behind)
    got = await causes(Tracker(77, 81), 81)

    assert (got.strong, got.leads) == ([], [81]) and world.pages == []
