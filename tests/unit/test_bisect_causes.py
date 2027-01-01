"""An issue's causes as code.bisect_candidates reads them: its `caused_by` links through
the paged end read a fetch makes, with every authority and, when that read was cut
short, once more for the strong links alone, their other ends kept as stored, each
pull request kept only once the tracker answers its `repo#number` as one, and the
tracker's `caused_by` edges as leads. A defect these fail on: a link whose owner the
caller cannot read naming a cause, a downgraded extractor link counted strong, a pull
request that is no stored document dropped, a ref the tracker does not answer used or
crowding out one it answers, another repository's row of the same number taken for a
cause's or dropping it, leads at the issue cutting a strong link out, a second read when
the first held every link, a busy link read past its pages or counted twice, a read
started with too little of the deadline left, a failed or slow read taking the
tracker's edges with it, a row stored under a derived rule's name read as a cause, or
the aliases of an item at the issue's address the reader may not read keying the read."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from datetime import timedelta
from typing import Any

import pytest

from server.code.app import bisect_causes
from server.code.app.bisect_facts import _CUT, _DEADLINE
from server.core import naming, request_work
from server.identity.domain import relations
from server.identity.domain.relations import RelationDef
from server.knowledge.app import item_links_read
from server.knowledge.domain.addresses import canonical, key
from server.knowledge.domain.item_links import RowPosition
from server.observability import degradations
from server.observability.event_args import request_work_columns
from server.settings import settings
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.namespaces import REFS_READ
from server.transport.http import server_timing_header
from tests.fixtures.links.link_world import AT, ORG, LinkWorld

TRACKER = "tracker-app"
APP, DOCS = "acme/app", "acme/docs"
ISSUE = "https://code.example.com/acme/app/issues/100"
TICKET = "tickets/100.md"
BLOCK = "block:notes/cause@1"


def pr(n: int) -> str:
    return f"https://code.example.com/acme/app/pull/{n}"


def ref(n: int, repo: str = APP) -> str:
    return f"{repo}#{n}"


def _key(n: int) -> int:
    """The key of pull request `n`'s address: the order a read cut short keeps."""
    return key(ORG, canonical(pr(n)))


class Tracker:
    """The tracker under `TRACKER`, of repositories `acme/app` and `acme/docs`: pull
    requests `prs` and issues `issues` of `repo`, and those `add` gives another
    repository; `down` refuses every read. `reads` keeps the refs each read asked."""

    def __init__(
        self, *prs: int, issues: tuple[int, ...] = (), down: bool = False, repo: str = APP
    ) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.add(repo, prs, issues)
        self.down = down
        self.reads: list[list[str]] = []

    def add(self, repo: str, prs: tuple[int, ...] = (), issues: tuple[int, ...] = ()) -> Tracker:
        for n, is_pr in [*((n, 1) for n in prs), *((n, 0) for n in issues)]:
            title = f"Change {n}" if is_pr else "An issue"
            self.rows[ref(n, repo)] = {"repo": repo, "number": n, "is_pr": is_pr, "title": title}
        return self

    async def repos(self) -> list[str]:
        return [APP, DOCS]

    async def items_by_ref(self, org: str, ns: str, refs: list[str]) -> dict[str, Any]:
        assert (org, ns) == (ORG, TRACKER)
        self.reads.append(list(refs))
        if self.down:
            raise TrackerUnavailable("breaker OPEN")
        return {r: self.rows[r] for r in refs if r in self.rows}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    w = LinkWorld()
    w.doc(TICKET)
    w.install_cause_read(monkeypatch)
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


def _noted(read: Any) -> Any:
    """`read`, each call one statement of the request whose rows and bytes grow with what
    it answers (`request_work.note_ch_summary`)."""

    async def call(*args: Any, **kw: Any) -> Any:
        got = await read(*args, **kw)
        request_work.note_ch_summary(
            {"read_rows": len(got), "read_bytes": 4096 * len(got), "elapsed_ns": 10**6}
        )
        return got

    return call


async def causes(tracker: Tracker, *edge_leads: int, url: str = ISSUE, repo: str = APP) -> Any:
    """The causes of the issue at `url`, with `caused_by` edges to `repo`'s `edge_leads`."""
    edges = [(repo, n) for n in edge_leads]
    return await bisect_causes.issue_causes(tracker, ORG, TRACKER, {"url": url}, edges)


async def test_links_name_strong_and_lead_causes_the_tracker_answers_as_pull_requests(
    world: LinkWorld, reads: list[dict[str, Any]]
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
    assert sorted(asked) == [ref(n) for n in (77, 78, 79, 80, 81)]
    assert set(asked[:2]) == {ref(77), ref(79)}
    # The read with every authority held each link: no second read for the strong ones
    (read,) = reads
    assert read["pairs"] == (("caused_by", "out"),) and read["ends"] == "stored"
    assert read["terms"] == item_links_read.authority_terms(read["scope"], "all")
    assert read["want"] == bisect_causes.CAUSES_READ
    assert TRACKER in read["scope"].namespaces
    strong = {link.other_address for link in read["links"] if link.authority == "strong"}
    assert strong == {pr(77), pr(79)}


async def test_rows_under_a_derived_rules_name_name_no_cause(
    world: LinkWorld, reads: list[dict[str, Any]]
) -> None:
    # `caused_by` retired in the tracker's namespace and registered again as a rule: the
    # rows stored before are no links, so only the tracker's own edge leads.
    world.link(TICKET, ISSUE, pr(77), relation="caused_by", asserter=BLOCK)
    world.registries[TRACKER] = relations.index(
        [RelationDef("caused_by", derived='{"path":[],"project":""}')]
    )

    got = await causes(Tracker(77, 81), 81)

    assert (got.strong, got.leads) == ([], [81])
    assert [r["skip"] for r in reads] == [("caused_by",)] and reads[0]["links"] == []


async def test_each_cause_reads_the_row_of_its_own_repository(world: LinkWorld) -> None:
    """acme/app holds pull request 77 and acme/docs issue 77: a strong link to the pull
    request names it, and a tracker edge to the issue names nothing. A strong link to
    acme/app's 78, which only acme/docs holds as a pull request, names nothing either:
    only an edge to acme/docs' 78 makes that a lead."""
    upper = "https://code.example.com/Acme/App/pull/77"  # the repository in another case
    world.link(TICKET, ISSUE, upper, relation="caused_by", asserter=BLOCK)
    world.link(TICKET, ISSUE, pr(78), relation="caused_by", asserter=BLOCK)
    tracker = Tracker(77).add(DOCS, prs=(78,), issues=(77,))

    got = await causes(tracker)
    assert (got.strong, got.leads) == ([77], []) and got.rows[77]["repo"] == APP
    got = await causes(tracker, 77, 78, repo=DOCS)
    assert (got.strong, got.leads) == ([77], [78]) and got.rows[78]["repo"] == DOCS
    assert set(tracker.reads[-1]) == {ref(77), ref(78), ref(77, DOCS), ref(78, DOCS)}
    # Two pull requests 77: the answer keys by number, so the strong one holds it
    got = await causes(Tracker(77).add(DOCS, prs=(77,)), 77, repo=DOCS)
    assert (got.strong, got.leads) == ([77], []) and got.rows[77]["repo"] == APP


async def test_a_downgraded_extractor_link_is_a_lead_as_a_fetch_shows_it(
    world: LinkWorld,
) -> None:
    world.downgraded = item_links_read.EVERY_EXTRACTOR
    world.link(TICKET, ISSUE, pr(77), relation="caused_by", asserter="extractor:refs@1")

    got = await causes(Tracker(77))

    assert (got.strong, got.leads) == ([], [77])
    world.doc(ISSUE)
    world.doc(pr(77))
    graph = await world.get(ISSUE, authority="all")
    assert [(e["to"], e["authority"]) for e in graph["edges"]] == [(pr(77), "lead")]


async def test_a_link_whose_owner_the_caller_cannot_read_names_nothing(
    world: LinkWorld,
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


def _count_reads(world: LinkWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """Note each head read of `world`, and each alias read of an item, as one statement
    of the request: the store sends none for no item."""
    noted = _noted(world.owned_alias_addresses)

    async def aliases(org: str, owners: Any, **kw: Any) -> Any:
        return await (noted if owners else world.owned_alias_addresses)(org, owners, **kw)

    monkeypatch.setattr(item_links_read.store, "owned_alias_addresses", aliases)
    monkeypatch.setattr(item_links_read.documents, "head_columns", _noted(world.head_columns))


async def _figures(tracker: Tracker) -> tuple[Any, str, dict[str, str]]:
    """The issue's causes, with the request's `Server-Timing` and ledger row figures."""
    with request_work.http_owner({}):
        bag = request_work.begin()
        got = await causes(tracker)
        header = server_timing_header(9, 8, narrowed=False)
    return got, header, request_work_columns(bag)


async def test_the_alias_read_at_an_issue_runs_for_a_readable_item_alone_and_counts(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The head read and check of the item stored at the issue's address count in no
    request: no check admitted that item, so their rows and bytes would tell one the reader
    may not read from an address that holds none. Fails when the alias read sends a
    statement for such an item, or counts in no request for an item the reader may read,
    whose aliases are its caller's work as a served item's are."""
    _count_reads(world, monkeypatch)
    missing = await _figures(Tracker(77))
    world.doc(ISSUE, ns=TRACKER)  # in a namespace the reader does not read
    world.alias(f"{ISSUE}-moved", ISSUE, ns=TRACKER, reason="moved")
    hidden = await _figures(Tracker(77))
    assert hidden == missing
    assert missing[1] == "app;dur=9, handler;dur=8"
    world.reach.add(TRACKER)
    readable = await _figures(Tracker(77))
    assert readable[2]["out_ch_statements"] == "1"


@pytest.mark.parametrize("hidden", ["withheld", "removal", "unreached", "deleted"])
async def test_an_item_at_the_issue_s_address_the_reader_may_not_read_adds_no_alias(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """Fails when the issue's keys take the aliases of an item stored at its address that
    the reader may not read live (withheld from reads of the tracker's namespace, carrying
    a removal entry the caller does not hold, in a namespace it does not reach, or
    deleted): its self-alias adds a key to the read, so a readable `caused_by` link toward
    that alias names pull request 77 a cause only while that item asserts it. The answer,
    its `Server-Timing` and the ledger row's figures are those of a world with no item
    there. The same item, readable, names the cause by its alias."""
    moved, removal = f"{ISSUE}-moved", "hr#1"

    async def scope(org: str, targets: Any) -> Any:
        # The caller does not hold `removal`, an entry the tracker's rows may carry.
        return dataclasses.replace(world.label_scope(targets), unheld={TRACKER: (removal,)})

    monkeypatch.setattr(item_links_read.label_scope, "scope", scope)
    if hidden != "unreached":
        world.reach.add(TRACKER)
    world.link(TICKET, moved, pr(77), relation="caused_by", asserter=BLOCK)
    _count_reads(world, monkeypatch)
    tracker = Tracker(77)
    missing = await _figures(tracker)
    item = world.doc(ISSUE, ns=TRACKER, deleted=hidden == "deleted")
    if hidden == "withheld":
        world.withheld.add((TRACKER, ISSUE))
    if hidden == "removal":
        item.reach_removed = (removal,)
    world.alias(moved, ISSUE, ns=TRACKER, reason="moved")

    got = await _figures(tracker)

    assert missing[0] == bisect_causes.IssueCauses()
    assert got == missing
    world.withheld.clear()
    world.reach.add(TRACKER)
    item.deleted, item.reach_removed = False, ()
    assert (await causes(tracker)).strong == [77]


async def test_a_cause_a_labelled_document_names_notes_its_row_on_the_run_s_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a cause served from a labelled document's link notes no row on the run's
    record of the caller's reads: the bisect names pull request 77 the culprit on that
    document's word, and a write drawn from the answer carries no label. A labelled link
    whose pull request the tracker does not answer serves nothing and is noted nowhere."""
    shadow = naming.shadow_of("pub")
    names, unanswered = 7, 8  # the label sets of two documents, both readable
    w = LinkWorld(shadows={shadow: (names, unanswered)})
    for doc, label, n in (("docs/x.md", names, 77), ("docs/y.md", unanswered, 79)):
        w.doc(doc, ns=shadow, label_set_id=label)
        w.link(doc, ISSUE, pr(n), ns=shadow, relation="caused_by", asserter=BLOCK)
    w.install_cause_read(monkeypatch)

    with request_work.collect_served() as served:
        got = await causes(Tracker(77))

    assert (got.strong, got.leads) == ([77], [])
    assert served.label_sets == {(shadow, names)}


async def test_a_busy_cause_reads_whole_in_pages_each_past_the_last(
    world: LinkWorld, reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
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
    world: LinkWorld, reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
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


async def test_an_unanswered_tracker_drops_every_cause(world: LinkWorld) -> None:
    world.link(TICKET, ISSUE, pr(77), relation="caused_by")

    assert await causes(Tracker(77, 81, down=True), 81) == bisect_causes.IssueCauses()


async def test_each_authority_keeps_its_first_eight(world: LinkWorld) -> None:
    for n in range(1, 11):
        world.link(TICKET, ISSUE, pr(n), relation="caused_by")
    tracker = Tracker(*range(1, 21))

    got = await causes(tracker, *range(11, 21))

    assert len(got.strong) == len(got.leads) == bisect_causes.CAUSES_MAX
    assert got.leads == list(range(11, 19)) and len(tracker.reads[0]) == 20


async def test_numbers_the_tracker_answers_with_no_pull_request_crowd_out_none(
    world: LinkWorld,
) -> None:
    """Eight lead links to issues come before a ninth to a pull request in served order:
    the row read drops them before the cut, and the tracker's edge comes first."""
    for n in range(31, 40):
        at = AT - timedelta(minutes=n)  # newest first: 31 to 39
        world.link(TICKET, ISSUE, pr(n), relation="caused_by", authority="lead", at=at)

    got = await causes(Tracker(39, 40, issues=tuple(range(31, 39))), 40)

    assert (got.strong, got.leads) == ([], [40, 39])


async def test_one_row_read_asks_strong_numbers_then_edges_then_links(
    world: LinkWorld,
) -> None:
    for n in range(200, 270):
        world.link(TICKET, ISSUE, pr(n), relation="caused_by", authority="lead")
    for n in (1, 2, 3):
        world.link(TICKET, ISSUE, pr(n), relation="caused_by", asserter=BLOCK)
    tracker = Tracker(1, 2, 3, 100, *range(200, 270))

    got = await causes(tracker, 100)

    (asked,) = tracker.reads
    assert len(asked) == REFS_READ
    assert set(asked[:3]) == {ref(1), ref(2), ref(3)} and asked[3] == ref(100)
    assert sorted(got.strong) == [1, 2, 3] and got.leads[0] == 100


async def test_a_failed_link_read_leaves_the_trackers_edges(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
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
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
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
        assert got.leads == [81] and _CUT.get() == ["cause_links"]
    finally:
        _DEADLINE.reset(deadline)
        _CUT.reset(cut)


async def test_too_little_of_the_deadline_left_starts_no_link_read(
    world: LinkWorld, reads: list[dict[str, Any]]
) -> None:
    world.link(TICKET, ISSUE, pr(77), relation="caused_by", asserter=BLOCK)
    left = bisect_causes.STAGE_MIN_S / 2
    deadline, cut = _DEADLINE.set(time.monotonic() + left), _CUT.set([])
    try:
        got = await causes(Tracker(77, 81), 81)
        assert (got.strong, got.leads) == ([], [81]) and _CUT.get() == ["cause_links"]
    finally:
        _DEADLINE.reset(deadline)
        _CUT.reset(cut)
    assert reads == [] and world.pages == []


async def test_no_link_is_read_before_the_tables_or_for_an_address_no_link_names(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.link(TICKET, ISSUE, pr(77), relation="caused_by")
    for url in ("", "https://code.example.com/acme/app/issues/1\x00"):
        assert await causes(Tracker(77), url=url) == bisect_causes.IssueCauses()

    async def behind(_migration: int) -> bool:
        return False

    monkeypatch.setattr(bisect_causes, "fleet_at_cached", behind)
    got = await causes(Tracker(77, 81), 81)

    assert (got.strong, got.leads) == ([], [81]) and world.pages == []
