"""`knowledge.get` with `links` past depth 1: a walk hop by hop from one item or many,
each node listed once and each link once, with hubs listed and not walked through, the
node cap, `as_of`, the reply budget and cursors that replay the walk past where a page
stopped."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import audience_label
from server.code.domain import units
from server.core import cursor_envelope, cursors
from server.core.errors import (
    CursorFiltersChangedError,
    LimitExceededError,
    ReplyBudgetTooSmallError,
    ValidationError,
)
from server.core.read_envelope import PAGE_MARGIN_CHARS, ReplyBudget, bind_budget
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
from server.knowledge.api.ops_knowledge import knowledge_get
from server.knowledge.app import (
    document_reads,
    item_links_read,
    links_read,
    source_access,
)
from server.knowledge.domain import hidden_text
from server.knowledge.domain.addresses import key
from server.knowledge.domain.item_links import (
    CHECKS,
    CURSOR_CHARS_MAX,
    WALK_START,
    WalkCursor,
    node_name,
    walk_digest,
)
from server.knowledge.domain.mark_notes import ServedReplacer
from server.knowledge.store import documents
from server.observability import metrics
from server.operations.read_projection import FETCH_ALWAYS
from server.settings import settings
from server.transport.reply_budget import Measure, fit_reply
from tests.fixtures.links.link_world import AT, ORG, LinkWorld, next_call

ISSUE = "issues/101.md"
FIX = "changes/7.md"
BACKPORTS = ("changes/8.md", "changes/9.md")


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    w = LinkWorld()
    w.install(monkeypatch)
    return w


def chain(world: LinkWorld) -> None:
    """An issue its fix references, and the fix's two backports, each referencing it."""
    for uri in (ISSUE, FIX, *BACKPORTS):
        world.doc(uri)
    world.link(FIX, FIX, ISSUE, relation="fixes")
    for b in BACKPORTS:
        world.link(b, b, FIX, relation="backports")


def nodes(graph: dict[str, Any]) -> dict[str, int]:
    return {n["address"]: n["hop"] for n in graph["nodes"]}


def edges(graph: dict[str, Any]) -> list[tuple[str, str, int]]:
    return [(e["from"], e["to"], e["hop"]) for e in graph["edges"]]


def node(graph: dict[str, Any], address: str) -> dict[str, Any]:
    return next(n for n in graph["nodes"] if n["address"] == address)


# --- depth --------------------------------------------------------------------------------


async def test_depth_two_reaches_the_fix_then_its_backports_each_edge_once(
    world: LinkWorld,
) -> None:
    chain(world)

    graph = await world.get(ISSUE, depth=2)

    assert nodes(graph) == {ISSUE: 0, FIX: 1, BACKPORTS[0]: 2, BACKPORTS[1]: 2}
    assert sorted(edges(graph)) == sorted(
        [(FIX, ISSUE, 1), (BACKPORTS[0], FIX, 2), (BACKPORTS[1], FIX, 2)]
    )
    # Each edge reads as the node it was served at reads it: the fix's link is to the issue.
    assert [e["direction"] for e in graph["edges"]] == ["in", "in", "in"]
    assert "cut" not in graph and graph["truncated"] is False
    # A node the walk read before its last hop carries its degree; the last hop's do not.
    assert node(graph, FIX)["degree"] == 3 and "degree" not in node(graph, BACKPORTS[0])


async def test_depth_is_clamped_to_the_hops_setting(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain(world)
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_hops", 1)

    graph = await world.get(ISSUE, depth=2)

    assert nodes(graph) == {ISSUE: 0, FIX: 1}
    assert graph["_applied"] == [
        {
            "field": "links.depth",
            "requested": 2,
            "served": 1,
            "setting": "knowledge_links_traverse_max_hops",
        }
    ]


async def test_a_cycle_lists_each_node_and_edge_once(world: LinkWorld) -> None:
    world.doc("a.md")
    world.doc("b.md")
    world.link("a.md", "a.md", "b.md")
    world.link("b.md", "b.md", "a.md")

    graph = await world.get("a.md", depth=3)

    assert nodes(graph) == {"a.md": 0, "b.md": 1}
    assert sorted(edges(graph)) == [("a.md", "b.md", 1), ("b.md", "a.md", 1)]


# --- hubs ---------------------------------------------------------------------------------


def hub_world(world: LinkWorld, *, links: int = 300) -> list[str]:
    """A seed that references a hub, the hub referencing `links` documents."""
    world.doc("seed.md")
    world.doc("hub.md")
    world.link("seed.md", "seed.md", "hub.md")
    return world.hub("hub.md", links)


async def test_a_hub_reached_is_listed_and_not_walked_through(world: LinkWorld) -> None:
    hub_world(world, links=1000)

    graph = await world.get("seed.md", depth=2)

    assert nodes(graph) == {"seed.md": 0, "hub.md": 1}
    hub = node(graph, "hub.md")
    assert (hub["hub"], hub["truncated"], hub["degree"], hub["degree_bounded"]) == (
        True,
        True,
        201,
        True,
    )
    assert hub["cut"]["reason"] == "hub" and "remaining" not in hub["cut"]
    nxt = hub["cut"]["next"]
    assert nxt["arguments"] == {
        "namespace": "pub",
        "source_uri": "hub.md",
        "links": {},  # depth 1, the hops left
        "fields": ["source_uri"],
    }
    # The next call reads the hub as an item, which is always walked.
    again = await world.call(nxt["arguments"])
    assert len(again["edges"]) == 1001 and "hub" not in again["nodes"][0]


async def test_a_hub_as_an_item_read_is_walked_strong_then_newest(world: LinkWorld) -> None:
    world.doc("hub.md")
    targets = world.hub("hub.md", 300, strong_every=3)

    graph = await world.get("hub.md", depth=2, authority="all")

    served = [e["to"] for e in graph["edges"] if e["hop"] == 1]
    strong = [t for i, t in enumerate(targets) if i % 3 == 0][::-1]
    lead = [t for i, t in enumerate(targets) if i % 3][::-1]
    assert served == strong + lead


async def test_a_hub_is_decided_on_the_links_the_reader_may_read(world: LinkWorld) -> None:
    world.doc("seed.md")
    world.doc("hub.md")
    world.link("seed.md", "seed.md", "hub.md")
    world.hub("hub.md", 149)
    for i in range(200):  # asserted in a namespace the reader does not read
        world.doc(f"r/{i}.md", ns="restricted")
        world.link(f"r/{i}.md", f"r/{i}.md", "hub.md", ns="restricted")

    graph = await world.get("seed.md", depth=2)

    hub = node(graph, "hub.md")
    assert hub["degree"] == 150 and "hub" not in hub and "cut" not in hub
    assert len(graph["nodes"]) == 151
    assert not [n for n in graph["nodes"] if n["address"].startswith("r/")]


async def test_a_node_s_long_link_is_served_once_with_every_asserter(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 10)
    world.doc("seed.md")
    world.doc("mid.md")
    world.doc("long.md")
    world.link("seed.md", "seed.md", "mid.md")
    for i in range(40):
        world.doc(f"o/{i:02d}.md")
        world.link(f"o/{i:02d}.md", "mid.md", "long.md", asserter=f"person:p{i}")
    for i in range(5):
        world.doc(f"s/{i}.md")
        world.link("mid.md", "mid.md", f"s/{i}.md")

    graph = await world.get("seed.md", depth=2)

    long = [e for e in graph["edges"] if e["to"] == "long.md"]
    assert len(long) == 1 and len(long[0]["asserters"]) == 40
    assert set(nodes(graph)) == {"seed.md", "mid.md", "long.md", *(f"s/{i}.md" for i in range(5))}


# --- the node cap -------------------------------------------------------------------------


def wide_world(world: LinkWorld) -> None:
    """A seed with 15 neighbours, each with 20 of its own: 316 nodes."""
    world.doc("seed.md")
    for i in range(15):
        mid = f"m/{i:02d}.md"
        world.doc(mid)
        world.link("seed.md", "seed.md", mid, at=AT + timedelta(minutes=i))
        for j in range(20):
            leaf = f"l/{i:02d}-{j:02d}.md"
            world.doc(leaf)
            world.link(mid, mid, leaf)


async def test_the_node_cap_cuts_and_the_replay_serves_every_node_once(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    wide_world(world)
    whole = await world.get("seed.md", depth=2)
    assert len(whole["nodes"]) == 316 and "cut" not in whole

    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 100)
    pages = await world.follow("seed.md", depth=2)

    assert len(pages) == 4
    assert all(len(p["nodes"]) <= 100 for p in pages)
    first = pages[0]
    assert first["truncated"] is True and first["cut"]["reason"] == "nodes"
    assert first["cut"]["next"]["arguments"]["fields"] == ["source_uri"]
    reached = [n["address"] for p in pages for n in p["nodes"] if n["hop"]]
    assert len(reached) == len(set(reached)) == 315
    assert {n["address"]: n["hop"] for p in pages for n in p["nodes"]} == nodes(whole)
    served = [(e["from"], e["to"], e["hop"]) for p in pages for e in p["edges"]]
    assert sorted(served) == sorted(edges(whole))


async def test_a_continuation_reads_at_its_first_page_s_time(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    wide_world(world)
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 100)
    first = await world.get("seed.md", depth=2)
    world.doc("late.md")
    world.link("m/14.md", "m/14.md", "late.md", at=datetime.now(UTC).replace(tzinfo=None))

    rest = []
    page = first
    while (nxt := next_call(page)) is not None:
        page = await world.call(nxt["arguments"])
        rest.append(page)

    assert "late.md" not in {n["address"] for p in rest for n in p["nodes"]}
    assert len({p.at for p in world.pages}) == 1


async def test_the_first_page_reads_at_the_time_its_cursors_pin(world: LinkWorld) -> None:
    world.doc("seed.md")
    world.doc("now.md")
    world.doc("ahead.md")
    world.link("seed.md", "seed.md", "now.md")
    # Asserted by a writer whose clock runs an hour ahead: absent from every page alike.
    ahead = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
    world.link("seed.md", "seed.md", "ahead.md", at=ahead)

    graph = await world.get("seed.md")

    assert set(nodes(graph)) == {"seed.md", "now.md"}
    assert world.pages and all(
        p.at is not None and p.at.microsecond % 1000 == 0 for p in world.pages
    )


# --- readable paths -----------------------------------------------------------------------


async def test_nothing_is_reached_through_a_node_the_reader_cannot_read(
    world: LinkWorld,
) -> None:
    world.doc("seed.md")
    world.doc("open.md")
    world.doc("closed.md", ns="restricted")
    world.doc("z.md")
    world.link("seed.md", "seed.md", "open.md")
    world.link("seed.md", "seed.md", "closed.md")
    world.link("closed.md", "closed.md", "z.md", ns="restricted")

    graph = await world.get("seed.md", depth=3)

    assert nodes(graph) == {"seed.md": 0, "open.md": 1}
    assert edges(graph) == [("seed.md", "open.md", 1)]


async def test_a_deleted_node_is_listed_and_not_walked_through(world: LinkWorld) -> None:
    world.doc("seed.md")
    world.doc("gone.md", deleted=True)
    world.doc("z.md")
    world.link("seed.md", "seed.md", "gone.md")
    # The deleted item's own link, its retraction still to come.
    world.link("gone.md", "gone.md", "z.md")

    graph = await world.get("seed.md", depth=3)

    assert nodes(graph) == {"seed.md": 0, "gone.md": 1}
    assert node(graph, "gone.md")["state"] == "gone"
    assert edges(graph) == [("seed.md", "gone.md", 1)]


async def test_a_withheld_node_is_not_walked_through(world: LinkWorld) -> None:
    world.doc("seed.md")
    world.doc("held.md")
    world.doc("z.md")
    world.link("seed.md", "seed.md", "held.md")
    world.link("held.md", "held.md", "z.md")
    world.withheld.add(("pub", "held.md"))

    graph = await world.get("seed.md", depth=2)

    assert nodes(graph) == {"seed.md": 0}


async def test_a_page_past_a_mirrored_node_keeps_its_proof_with_its_links(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page that replays the walk past the hop that reached a mirrored copy
    serves the links walked from it without the copy's proof: access to the copy that
    ends before that page is sent would still send the links it asserts."""
    sid = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
    world.mirror_sources[("acl-1", sid)] = "team"
    mid = f"drive/mid#{sid}"
    for uri in (mid, *(f"drive/t{i}#{sid}" for i in range(4))):
        world.doc(uri, ns="acl-1", tags=(f"source-id:{sid}",))
        world.admitted.add(("acl-1", uri))
    world.doc("seed.md")
    world.link(mid, "drive/mid", "seed.md", ns="acl-1")
    for i in range(4):
        world.link(mid, "drive/mid", f"drive/t{i}", ns="acl-1")
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 3)
    proved: list[set[str]] = []

    def proofs(_plan: Any, items: Any) -> None:
        proved.append({item.candidate["source_uri"] for item in items})

    monkeypatch.setattr(item_links_read, "Proofs", proofs)

    pages = await world.follow("seed.md", depth=2)

    assert [[e["hop"] for e in p["edges"]] for p in pages] == [[1, 2], [2, 2], [2]]
    assert len(proved) == 3 and all(mid in p for p in proved)


async def test_a_walk_goes_on_only_through_a_copy_search_and_listing_show(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mirrored copy a walk reaches is a node, and a hop goes on through it, only where
    search and listing show it to the reader: a copy they leave out at hop 2 is no node
    and the node that links to it does not count the link, and with the hop 1 copy left
    out the graph is the seed alone, which retains no proof."""
    sid = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
    world.mirror_sources[("acl-1", sid)] = "team"
    mid = f"drive/mid#{sid}"
    leaves = [f"drive/t{i}#{sid}" for i in range(4)]
    for uri in (mid, *leaves):
        world.doc(uri, ns="acl-1", tags=(f"source-id:{sid}",))
        world.admitted.add(("acl-1", uri))
    world.doc("seed.md")
    world.link(mid, "drive/mid", "seed.md", ns="acl-1")
    for i in range(4):
        world.link(mid, "drive/mid", f"drive/t{i}", ns="acl-1")
    proved: list[set[str]] = []

    def proofs(_plan: Any, items: Any) -> None:
        proved.append({item.candidate["source_uri"] for item in items})

    monkeypatch.setattr(item_links_read, "Proofs", proofs)

    world.unlisted = {("acl-1", leaves[0])}
    graph = await world.get("seed.md", depth=2)

    assert nodes(graph) == {"seed.md": 0, "drive/mid": 1} | {f"drive/t{i}": 2 for i in (1, 2, 3)}
    assert node(graph, "drive/mid")["degree"] == 3 and "drive/t0" not in str(graph)
    assert proved == [{mid, *leaves[1:]}]
    world.unlisted = {("acl-1", mid)}
    alone = await world.get("seed.md", depth=2)
    assert nodes(alone) == {"seed.md": 0} and alone["edges"] == []
    assert node(alone, "seed.md")["degree"] == 0 and "drive/" not in str(alone)
    assert proved[1:] == [set()]


# --- many items ---------------------------------------------------------------------------


async def test_many_items_seed_one_graph_each_edge_once(world: LinkWorld) -> None:
    seeds = [f"s/{i:02d}.md" for i in range(30)]
    world.doc("shared.md")
    for s in seeds:
        world.doc(s)
        world.link(s, s, "shared.md")
    world.link(seeds[0], seeds[0], seeds[1], relation="mentions")

    graph = await world.get_many(seeds, depth=2)

    assert {n["address"] for n in graph["nodes"] if n["hop"] == 0} == set(seeds)
    assert node(graph, "shared.md")["hop"] == 1
    assert len(graph["edges"]) == 31
    between = [e for e in graph["edges"] if e["relation"] == "mentions"]
    assert [(e["from"], e["to"], e["hop"]) for e in between] == [(seeds[0], seeds[1], 1)]


async def test_items_whose_addresses_name_one_node_seed_it_once(world: LinkWorld) -> None:
    """Addresses that differ by a web fragment or by the case of the host have one
    address key: their items are one node, the first named, walked once."""
    first, *others = (
        "https://example.com/page#a",
        "https://example.com/page#b",
        "https://EXAMPLE.com/page",
    )
    world.doc("other.md")
    for uri in (first, *others):
        world.doc(uri)
    world.link(first, first, "other.md")

    graph = await world.get_many([first, *others], depth=2)

    assert nodes(graph) == {first: 0, "other.md": 1}
    assert edges(graph) == [(first, "other.md", 1)]


async def test_items_reached_at_one_address_key_are_walked_as_one_node(
    world: LinkWorld,
) -> None:
    """Fails when two items one hop reaches, at addresses that differ by a web fragment
    and the case of the host, are both walked: they share an address key, so the links
    read there are one node's. The first reached is walked; the other is listed and not
    walked through, as an item read past the first at one key is not."""
    plain, spelled = "https://example.com/doc", "https://EXAMPLE.com/doc#a"
    for uri in ("seed.md", plain, spelled, "far.md"):
        world.doc(uri)
    world.link("seed.md", "seed.md", plain, at=AT + timedelta(minutes=1))  # served first
    world.link("seed.md", "seed.md", "old.md")
    world.alias("old.md", spelled, reason="lookup_form")  # names the other spelling's item
    world.link(plain, plain, "far.md")

    graph = await world.get("seed.md", depth=3)

    assert nodes(graph) == {"seed.md": 0, plain: 1, spelled: 1, "far.md": 2}
    assert sorted(edges(graph)) == [
        (plain, "far.md", 2),
        ("seed.md", spelled, 1),
        ("seed.md", plain, 1),
    ]
    assert node(graph, plain)["degree"] == 2 and "degree" not in node(graph, spelled)


async def test_one_address_in_two_namespaces_seeds_the_first_item_named(
    world: LinkWorld,
) -> None:
    """Items at one address in two namespaces the reader reads are one node: the first
    named, whose namespace its node shows and its `next` reads."""
    world.reach.add("team")
    for ns in ("team", "pub"):
        world.doc("a.md", ns=ns)
    for target in ("b.md", "c.md"):
        world.doc(target)
        world.link("a.md", "a.md", target)

    graph = await world.get_many([("team", "a.md"), "a.md"], limit=1)

    seed = node(graph, "a.md")
    assert [n["address"] for n in graph["nodes"] if n["hop"] == 0] == ["a.md"]
    assert seed["namespace"] == "team"
    assert seed["cut"]["next"]["arguments"]["namespace"] == "team"


async def test_the_read_s_time_is_taken_when_the_walk_ends(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A links read records the time of its walk, taken when the walk ends: fitting its
    graph to the reply budget afterwards adds nothing to it. The clock moves half a second
    at each reading and a second at each measure of the fit."""
    chain(world)
    for i in range(30):
        world.doc(f"x/{i:02d}.md")
        world.link(FIX, FIX, f"x/{i:02d}.md", relation="mentions")
    now = [0.0]

    def perf_counter() -> float:
        now[0] += 0.5
        return now[0]

    def measure(graph: Any) -> int:
        return item_links_read.graph_chars(graph, "", ReplyBudget())

    def slow_measure(graph: Any) -> int:
        now[0] += 1.0
        return measure(graph)

    monkeypatch.setattr(item_links_read, "time", SimpleNamespace(perf_counter=perf_counter))
    recorded: list[float] = []
    monkeypatch.setattr(metrics, "record_link_read", lambda seconds, **_: recorded.append(seconds))
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=ISSUE, links={"depth": 2})
    walk = await item_links_read.read_links(inp, world.seed_row(ISSUE), call={})
    room = item_links_read.Room(measure(walk.graph()) // 2, slow_measure, "reply_budget")
    fitting = now[0]

    graph = item_links_read.answer_graph(walk, room)

    assert graph.cut is not None and graph.cut.reason == "reply_budget"
    assert now[0] - fitting > 1  # the fit measured the graph more than once
    assert recorded == [0.5]


async def test_an_unreadable_or_missing_item_is_absent_from_the_graph(world: LinkWorld) -> None:
    world.doc("a.md")
    world.doc("b.md", ns="restricted")
    world.link("b.md", "b.md", "a.md", ns="restricted")

    graph = await world.get_many(["a.md", ("restricted", "b.md"), "missing.md"])

    assert nodes(graph) == {"a.md": 0}
    assert graph["edges"] == []


async def test_more_items_than_the_seeds_setting_are_refused_before_any_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_seeds", 50)
    inp = KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        items=[{"source_uri": f"d/{i}.md"} for i in range(51)],
        links={"depth": 2},
    )

    with pytest.raises(LimitExceededError) as caught:
        await document_reads.handle_knowledge_get(inp)

    assert caught.value.extra["setting"] == "knowledge_links_traverse_max_seeds"
    assert world.pages == []


async def test_a_cursor_from_another_set_of_items_is_refused(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    wide_world(world)
    world.doc("other.md")
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 100)
    first = await world.get_many(["seed.md"], depth=2)
    nxt = next_call(first)
    assert nxt is not None and "items" in nxt["arguments"]
    cursor = nxt["arguments"]["links"]["cursor"]

    with pytest.raises(CursorFiltersChangedError):
        await world.get_many(["seed.md", "other.md"], depth=2, cursor=cursor)
    world.install(monkeypatch, subject="bob")
    with pytest.raises(ValidationError):
        await world.get_many(["seed.md"], depth=2, cursor=cursor)


async def test_a_cursor_is_bound_to_the_as_of_it_reads_at(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    wide_world(world)
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 100)
    then = AT + timedelta(days=1)
    first = await world.get("seed.md", depth=2, as_of=at(then))
    nxt = next_call(first)
    assert nxt is not None
    cursor = nxt["arguments"]["links"]["cursor"]

    with pytest.raises(CursorFiltersChangedError):
        await world.get("seed.md", depth=2, as_of=at(then + timedelta(hours=1)), cursor=cursor)
    with pytest.raises(CursorFiltersChangedError):
        await world.get("seed.md", depth=2, cursor=cursor)
    assert (await world.call(nxt["arguments"]))["nodes"]


# --- as_of --------------------------------------------------------------------------------

T = AT + timedelta(days=1)


def at(t: datetime) -> str:
    return t.replace(tzinfo=UTC).isoformat()


async def test_as_of_reads_the_links_asserted_and_not_retracted_by_then(
    world: LinkWorld,
) -> None:
    for uri in ("seed.md", "later.md", "retracted.md", "ended.md", "open.md"):
        world.doc(uri)
    world.link("seed.md", "seed.md", "later.md", at=T + timedelta(hours=1))
    world.link("seed.md", "seed.md", "retracted.md", at=AT)
    world.link("seed.md", "seed.md", "retracted.md", at=T + timedelta(hours=1), removed=True)
    world.link("seed.md", "seed.md", "ended.md", at=AT, valid_to=T - timedelta(hours=1))
    world.link("seed.md", "seed.md", "open.md", at=AT, valid_from=AT)

    then = await world.get("seed.md", as_of=at(T))
    now = await world.get("seed.md")

    assert set(nodes(then)) == {"seed.md", "retracted.md", "open.md"}
    assert set(nodes(now)) == {"seed.md", "later.md", "ended.md", "open.md"}


async def test_as_of_reads_the_newest_version(world: LinkWorld) -> None:
    for uri in ("seed.md", "again.md", "changed.md"):
        world.doc(uri)
    # Live at T, retracted after it and asserted again: read from its new assertion.
    world.link("seed.md", "seed.md", "again.md", at=AT)
    world.link("seed.md", "seed.md", "again.md", at=T + timedelta(hours=1), removed=True)
    world.link("seed.md", "seed.md", "again.md", at=T + timedelta(hours=2))
    # Its attributes changed after T: served at their new values.
    world.link("seed.md", "seed.md", "changed.md", at=AT, attributes={"note": "old"})
    world.link("seed.md", "seed.md", "changed.md", at=AT, attributes={"note": "new"})

    graph = await world.get("seed.md", as_of=at(T))

    assert set(nodes(graph)) == {"seed.md", "changed.md"}
    assert graph["edges"][0]["attributes"] == {"note": "new"}


# --- the reply budget ---------------------------------------------------------------------


async def test_a_graph_past_the_reply_budget_is_cut_and_next_serves_the_rest(
    world: LinkWorld,
) -> None:
    chain(world)
    for i in range(30):
        world.doc(f"x/{i:02d}.md")
        world.link(FIX, FIX, f"x/{i:02d}.md", relation="mentions")
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=ISSUE, links={"depth": 2})
    whole = (await item_links_read.read_links(inp, world.seed_row(ISSUE), call={})).graph()
    out = KnowledgeGetOutput(found=True, source_uri=ISSUE, content="text")
    out._projection = None
    room = len(out.model_dump_json()) + len(whole.model_dump_json()) // 2

    with bind_budget(ReplyBudget(room, "call")):
        await document_reads._links(inp, world.seed_row(ISSUE), out)

    first = out.model_dump(mode="json")["graph"]
    assert first["truncated"] is True and first["cut"]["reason"] == "reply_budget"
    nxt = first["cut"]["next"]
    assert nxt["arguments"]["fields"] == ["source_uri"]
    rest = await world.call(nxt["arguments"])
    assert "cut" not in rest
    served = edges(first) + edges(rest)
    assert sorted(served) == sorted((e.from_, e.to, e.hop) for e in whole.edges)
    reached = [n["address"] for g in (first, rest) for n in g["nodes"] if n["hop"]]
    assert sorted(reached) == sorted(n.address for n in whole.nodes if n.hop)


async def test_a_page_of_a_long_document_leaves_its_graph_room_and_keeps_both_cuts(
    world: LinkWorld,
) -> None:
    """The graph is fitted first, leaving the text at least its smallest page, and the
    page in what the graph leaves, so the transport cuts nothing: the page's `cut.next`
    and the graph's `reply_budget` cut both reach the caller."""
    chain(world)
    for i in range(30):
        world.doc(f"x/{i:02d}.md")
        world.link(FIX, FIX, f"x/{i:02d}.md", relation="mentions")
    text = "".join(f"Line {n} of the release notes.\n" for n in range(2000))
    budget = 8000
    inp = KnowledgeGetInput(
        org=ORG, namespace="pub", source_uri=ISSUE, links={"depth": 2}, reply_chars=budget
    )
    out = KnowledgeGetOutput(
        found=True, source_uri=ISSUE, doc_id="d-1", body_total=len(text), line_count=2000
    )
    out._served = hidden_text.Served(text, 0, (), False)

    with bind_budget(ReplyBudget(budget, "call")):
        await document_reads._fit_answer(inp, world.seed_row(ISSUE), out)
    payload = out.model_dump(mode="json")
    assert knowledge_get.reply_shape is not None
    fitted = await fit_reply(
        payload,
        ReplyBudget(budget, "call"),
        op="knowledge.get",
        args=inp.model_dump(mode="json", exclude_none=True),
        shape=knowledge_get.reply_shape,
        measure=Measure(whole=units.reply_chars, ascii=True),
    )

    assert units.reply_chars(payload) <= budget and fitted.payload == payload
    assert payload["cut"]["next"]["arguments"]["reply_offset"] == len(payload["content"])
    graph = payload["graph"]
    assert graph["cut"]["reason"] == "reply_budget" and graph["nodes"][0]["address"] == ISSUE


async def test_over_mcp_a_meeting_page_leaves_its_graph_the_room_the_reply_sends(
    world: LinkWorld,
) -> None:
    """Over MCP the graph's room is what the budget leaves once the rest of the answer is
    measured as the reply sends it (`ReplyBudget.as_sent`): a page of a meeting whose 450
    participants each hold an empty `person` and `email`, which MCP leaves out, is served
    with its graph and both cuts under a budget it would not fit measured with every null,
    and fits it as sent."""
    from server.knowledge.api.models_discussion import DiscussionDocument, DiscussionParticipant
    from server.transport.lean_results import answer_as_sent, sent_form
    from server.transport.reply_budget import reply_budget

    chain(world)
    for i in range(30):
        world.doc(f"x/{i:02d}.md")
        world.link(FIX, FIX, f"x/{i:02d}.md", relation="mentions")
    text = "".join(f"Line {n} of the release notes.\n" for n in range(2000))
    chars = 30_000
    inp = KnowledgeGetInput(
        org=ORG, namespace="pub", source_uri=ISSUE, links={"depth": 2}, reply_chars=chars
    )
    people = [DiscussionParticipant(name=f"Participant {n}") for n in range(450)]
    out = KnowledgeGetOutput(
        found=True,
        source_uri=ISSUE,
        doc_id="d-1",
        body_total=len(text),
        line_count=2000,
        discussion=DiscussionDocument(kind="meeting", time_precision="turn", participants=people),
    )
    out._served = hidden_text.Served(text, 0, (), False)
    budget = reply_budget(chars, None, mcp=True, sent_form=sent_form(KnowledgeGetOutput, {}))

    with bind_budget(budget):
        await document_reads._fit_answer(inp, world.seed_row(ISSUE), out)

    payload = out.model_dump(mode="json")
    assert payload["graph"]["nodes"][0]["address"] == ISSUE
    assert payload["cut"]["next"]["arguments"]["reply_offset"] == len(payload["content"])
    sent = units.reply_chars(answer_as_sent(KnowledgeGetOutput, payload))
    assert sent <= chars < units.reply_chars(payload)


async def test_over_mcp_a_graph_s_continuations_are_measured_as_loom_op_names_them(
    world: LinkWorld,
) -> None:
    """Fails when the graph room measures a continuation in the graph as dumped: through
    `loom_op` the reply writes each one 34 characters longer (`render_nexts`), so a graph
    of 30 node cuts whose edges keep their attributes and validity leaves its page less
    than the least page and the read is refused. The page is served with the graph, and
    the answer as sent fits the budget with the room a page keeps."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import mcp_outcome
    from server.transport.lean_results import sent_form
    from server.transport.mcp_op import LOOM_OP_TOOL_NAME
    from server.transport.next_render import Listing
    from server.transport.reply_budget import reply_budget
    from tests.fixtures.links.link_world import AT

    held: dict[str, Any] = {"attributes": {"why": "named in the notes"}, "valid_from": AT}
    world.doc(ISSUE)
    for i in range(30):
        mid = f"m/{i:02d}.md"
        world.doc(mid)
        world.link(ISSUE, ISSUE, mid, **held)
        for j in range(31):
            world.doc(f"t/{i:02d}-{j:02d}.md")
            world.link(mid, mid, f"t/{i:02d}-{j:02d}.md", **held)
    text = "".join(f"Line {n} of the release notes.\n" for n in range(2000))
    chars = 40_000
    links = {"depth": 2, "limit": 30}
    inp = KnowledgeGetInput(
        org=ORG, namespace="pub", source_uri=ISSUE, links=links, reply_chars=chars
    )
    out = KnowledgeGetOutput(
        found=True, source_uri=ISSUE, doc_id="d-1", body_total=len(text), line_count=2000
    )
    out._served = hidden_text.Served(text, 0, (), False)
    listing = Listing("mcp", frozenset({LOOM_OP_TOOL_NAME}), writes=False)
    call = SimpleNamespace(
        op=OPERATIONS_BY_NAME["knowledge.get"],
        arguments={"source_uri": ISSUE, "links": links},
        listing=lambda: listing,
        source=None,
    )
    budget = reply_budget(
        chars,
        None,
        mcp=True,
        sent_form=sent_form(KnowledgeGetOutput, {}),
        sent_adds=mcp_outcome.reply_adds(call),
    )

    with bind_budget(budget):
        await document_reads._fit_answer(inp, world.seed_row(ISSUE), out)

    payload = out.model_dump(mode="json")
    sent = budget.as_sent(payload)
    cuts = [n["cut"] for n in sent["graph"]["nodes"] if "cut" in n]
    assert len(cuts) == 30 and cuts[0]["next"]["tool"] == LOOM_OP_TOOL_NAME
    assert payload["cut"]["next"]["arguments"]["reply_offset"] == len(payload["content"])
    assert units.reply_chars(sent) + PAGE_MARGIN_CHARS <= chars


@pytest.mark.parametrize("mcp", [False, True], ids=["http", "mcp"])
def test_the_graph_of_a_read_without_text_gets_what_the_budget_leaves_beside_the_rest(
    mcp: bool,
) -> None:
    """The graph of a read without text (the graph alone, or `fields` without `content`)
    gets what the budget leaves beside the rest of the answer. Over HTTP that is the rest
    as dumped, every null with it, and no more: HTTP adds no hint. Over MCP the rest is
    measured as the reply sends it, and the room a page leaves is kept besides
    (`read_envelope.PAGE_MARGIN_CHARS`)."""
    from server.knowledge.api.models_links import Graph
    from server.transport.lean_results import answer_as_sent, sent_form
    from server.transport.reply_budget import reply_budget

    out = KnowledgeGetOutput(found=True, source_uri=ISSUE, namespace="pub")
    out._projection = None
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=ISSUE, links={"depth": 2})
    chars = 8000
    if mcp:
        budget = reply_budget(
            chars, None, mcp=True, sent_form=sent_form(KnowledgeGetOutput, {}), sent_adds=dict
        )
    else:
        budget = ReplyBudget(chars, "call")
    with bind_budget(budget):
        room = document_reads.graph_room(out, inp)

    assert room is not None
    empty = Graph(nodes=[], edges=[]).model_dump(mode="json")
    dumped = {**out.model_dump(mode="json"), "graph": empty}
    if mcp:
        sent = answer_as_sent(KnowledgeGetOutput, out.model_dump(mode="json"))
        least = units.reply_chars({**sent, "graph": empty}) - units.reply_chars(empty)
        assert room.chars == chars - least - PAGE_MARGIN_CHARS
    else:  # as a build that measures every answer as dumped leaves it
        assert room.chars == chars - units.reply_chars(dumped) + units.reply_chars(empty)


@pytest.mark.parametrize("links", [{"depth": 2}, None], ids=["with links", "an item's read"])
async def test_a_page_of_the_text_reads_on_without_the_graph(
    world: LinkWorld, links: dict[str, Any] | None
) -> None:
    """The page's `cut.next` sends no `links` and keeps the call's `fields`; an item of a
    read of several, read without `links`, reads on alike."""
    chain(world)
    text = "".join(f"Line {n} of the release notes.\n" for n in range(2000))
    inp = KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        source_uri=ISSUE,
        links=links,
        fields=["content"],
        reply_chars=8000,
    )
    keep = frozenset({"content"}) | FETCH_ALWAYS
    out = KnowledgeGetOutput(
        found=True, source_uri=ISSUE, doc_id="d-1", body_total=len(text), line_count=2000
    )
    out._served = hidden_text.Served(text, 0, (), False)
    out._projection = keep

    with bind_budget(ReplyBudget(8000, "call")):
        await document_reads._fit_answer(inp, world.seed_row(ISSUE), out)

    nxt = out.model_dump(mode="json")["cut"]["next"]["arguments"]
    assert nxt["fields"] == ["content"] and "links" not in nxt


def graph_alone(uri: str, **fields: Any) -> KnowledgeGetInput:
    """A read of `uri` that asks for its graph alone, as a cut graph's `next` does."""
    return KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        source_uri=uri,
        links={"depth": 2},
        fields=["source_uri"],
        **fields,
    )


def whole_reads(monkeypatch: pytest.MonkeyPatch, world: LinkWorld, rows: dict[str, Any]) -> None:
    """The reads of a whole `knowledge.get` beside the links read: the namespace's own
    row of each address of `rows`, none elsewhere, in a namespace no mirror is marked."""

    async def own(org: str, namespace: str, uri: str, **_: Any) -> Any:
        return rows.get(uri)

    async def prepare(org: str, namespaces: list[str], **kw: Any) -> Any:
        plan = await world.prepare(org, namespaces, **kw)
        plan.marked = False
        return plan

    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(documents, "get_one", own)


async def test_a_graph_alone_reads_no_document(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read of one live item that asks for the graph alone walks from the item it finds
    without reading the document: no text, mark, rule, draft or discussion is read only to
    be left out."""
    chain(world)

    async def own(input: KnowledgeGetInput) -> Any:
        raise AssertionError("a graph alone reads no document")

    monkeypatch.setattr(document_reads, "_ordinary_get_row", own)

    out = (await document_reads.handle_knowledge_get(graph_alone(ISSUE))).model_dump(mode="json")

    assert set(out) <= FETCH_ALWAYS | {"source_uri", "graph"}
    assert (out["found"], out["source_uri"], out["namespace"]) == (True, ISSUE, "pub")
    whole = await world.get(ISSUE, depth=2)
    assert nodes(out["graph"]) == nodes(whole) and edges(out["graph"]) == edges(whole)


async def test_a_graph_alone_of_a_mirrored_copy_is_labelled_from_its_mirror(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the answer is labelled as the collection it names, or is not noted as
    served from the copy: a check of an answer for a group then reads it as the group's
    own, or cannot tell that the read admitted it."""
    sid = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
    world.mirror_sources[("acl-1", sid)] = "pub"
    stored = f"drive/plan#{sid}"
    world.doc(stored, ns="acl-1", tags=(f"source-id:{sid}",))
    world.admitted.add(("acl-1", stored))
    world.doc("seed.md")
    world.link(stored, "drive/plan", "seed.md", ns="acl-1")

    async def label(_org: str, namespace: str) -> str:
        return "item_access" if namespace == "acl-1" else "internal"

    monkeypatch.setattr(audience_label, "audience_label", label)
    monkeypatch.setattr(item_links_read, "Proofs", lambda _plan, _items: None)

    with audience_label.watch_admitted_items() as served:
        audience_label.note_admitted_copy(("acl-1", stored))
        out = await document_reads.handle_knowledge_get(graph_alone("drive/plan"))

    assert (out.found, out.namespace, out.audience_label) == (True, "pub", "item_access")
    assert served == {("pub", "drive/plan")}


@pytest.mark.parametrize(
    ("fields", "alone"),
    [(["source_uri"], True), (["body_total"], False), (["source_uri", "range"], False)],
)
async def test_only_fields_naming_the_address_alone_ask_for_the_graph_alone(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, fields: list[str], alone: bool
) -> None:
    """Fails when a read with `links` whose `fields` name another field every answer
    keeps, such as `body_total`, is answered as the graph alone, which leaves that field
    out: only the address alone, as a cut graph's `next` names it, asks for it."""
    chain(world)
    whole_reads(monkeypatch, world, {ISSUE: world.seed_row(ISSUE)})
    inp = KnowledgeGetInput(
        org=ORG, namespace="pub", source_uri=ISSUE, links={"depth": 2}, fields=fields
    )

    out = (await document_reads.handle_knowledge_get(inp)).model_dump(mode="json")

    assert (out.get("body_total") is None) is alone
    assert nodes(out["graph"]) == nodes(await world.get(ISSUE, depth=2))


async def test_a_graph_alone_of_a_renamed_address_keeps_replaced_by(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An address with no live item is read whole, so the answer that asks for the graph
    alone still says which answer it is: `found: false` and the replacer of a renamed
    address, with no graph."""
    chain(world)
    whole_reads(monkeypatch, world, {})

    async def replacers(org: str, docs: Any) -> dict[tuple[str, str], ServedReplacer]:
        return {("pub", "issues/100.md"): ServedReplacer(True, "pub", ISSUE, ISSUE, "Issue")}

    monkeypatch.setattr(links_read, "replacers", replacers)

    out = await document_reads.handle_knowledge_get(graph_alone("issues/100.md"))

    dumped = out.model_dump(mode="json")
    assert dumped["found"] is False and "graph" not in dumped
    assert dumped["replaced_by"]["source_uri"] == ISSUE


async def test_a_graph_alone_before_every_replica_reads_links_is_read_whole(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before every live replica reads the link tables the walk finds no item, so a live
    document asked for its graph alone is read whole: found, with an empty graph. A read
    that asks for a draft is read whole too."""
    chain(world)
    whole_reads(monkeypatch, world, {ISSUE: world.seed_row(ISSUE)})

    async def not_yet(_migration: int) -> bool:
        return False

    monkeypatch.setattr(item_links_read, "fleet_at_cached", not_yet)
    out = await document_reads.handle_knowledge_get(graph_alone(ISSUE))

    assert out.found is True and out.namespace == "pub"
    assert out.graph is not None and out.graph.nodes == [] and world.pages == []


async def test_a_graph_alone_that_asks_for_a_draft_is_read_whole(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that asks for the graph alone and for a draft is read whole, which serves the
    draft: its graph is walked from the row it read."""
    chain(world)
    whole_reads(monkeypatch, world, {ISSUE: world.seed_row(ISSUE)})
    walked_from: list[Any] = []
    read_links = item_links_read.read_links

    async def walk(
        input: KnowledgeGetInput, seed: Any = None, *, call: Any
    ) -> item_links_read.LinkWalk:
        walked_from.append(seed)
        return await read_links(input, seed, call=call)

    monkeypatch.setattr(item_links_read, "read_links", walk)
    out = await document_reads.handle_knowledge_get(graph_alone(ISSUE, draft="mine"))

    assert [row.source_uri for row in walked_from] == [ISSUE]
    assert out.graph is not None
    assert nodes(out.graph.model_dump(mode="json")) == nodes(await world.get(ISSUE, depth=2))


async def test_a_graph_alone_that_fits_no_link_is_refused(world: LinkWorld) -> None:
    chain(world)
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=ISSUE, links={"depth": 2})
    walk = await item_links_read.read_links(inp, world.seed_row(ISSUE), call={})
    out = KnowledgeGetOutput(found=True, source_uri=ISSUE)
    out._projection = frozenset({"source_uri"}) | FETCH_ALWAYS

    with bind_budget(ReplyBudget(400, "call")):
        room = document_reads.graph_room(out, inp)
        with pytest.raises(ReplyBudgetTooSmallError):
            item_links_read.answer_graph(walk, room, graph_only=True)


async def test_the_least_budget_a_graph_refusal_names_serves_the_call_sent_back(
    world: LinkWorld,
) -> None:
    """Fails when a graph's refusal measures the least graph with its continuations as the
    call names them: a call under its connection's budget sends no `reply_chars`, so the
    retry that sends the least budget named, which the graph's cut then names too, is
    refused again. The retry serves the least graph and its cut."""
    world.doc(ISSUE)
    for i in range(30):
        world.doc(f"x/{i:02d}.md")
        world.link(ISSUE, ISSUE, f"x/{i:02d}.md")
    out = KnowledgeGetOutput(found=True, source_uri=ISSUE)
    out._projection = frozenset({"source_uri"}) | FETCH_ALWAYS
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=ISSUE, links={})
    walk = await item_links_read.read_links(inp, world.seed_row(ISSUE), call={})
    with bind_budget(ReplyBudget(400, "connection")):
        room = document_reads.graph_room(out, inp)
        with pytest.raises(ReplyBudgetTooSmallError) as refused:
            item_links_read.answer_graph(walk, room, graph_only=True)
    least = refused.value.extra["min_reply_chars"]

    retry = inp.model_copy(update={"reply_chars": least})
    walk = await item_links_read.read_links(
        retry, world.seed_row(ISSUE), call={"reply_chars": least}
    )
    with bind_budget(ReplyBudget(least, "call")):
        graph = item_links_read.answer_graph(
            walk, document_reads.graph_room(out, retry), graph_only=True
        )

    assert graph.edges and graph.cut is not None
    assert graph.cut.next.arguments["reply_chars"] == least


async def test_a_reply_cursor_at_the_start_replays_the_whole_walk(world: LinkWorld) -> None:
    chain(world)
    whole = await world.get(ISSUE, depth=2)
    digest = walk_digest(
        ["pub\n" + ISSUE], relations=None, authority="strong", direction="both", depth=2, limit=None
    )
    start = WalkCursor("reply", 1, node_name(key(ORG, ISSUE)), WALK_START, T)
    cursor = cursors.encode_bound_key(
        ("knowledge.get", ORG, "pub", "ana"), cursor_envelope.pack(start.fields(), digest)
    )

    again = await world.get(ISSUE, depth=2, cursor=cursor)

    assert edges(again) == edges(whole) and nodes(again) == nodes(whole)


# --- per-node limits ----------------------------------------------------------------------


async def test_a_reached_node_past_its_limit_names_a_next_that_serves_the_rest(
    world: LinkWorld,
) -> None:
    world.doc("seed.md")
    world.doc("mid.md")
    world.link("seed.md", "seed.md", "mid.md")
    targets = world.hub("mid.md", 12)

    graph = await world.get("seed.md", depth=2, limit=5)

    mid = node(graph, "mid.md")
    assert mid["truncated"] is True and mid["degree"] == 13
    assert (mid["cut"]["reason"], mid["cut"]["remaining"]) == ("limit", 8)
    nxt = mid["cut"]["next"]["arguments"]
    assert (nxt["source_uri"], nxt["links"].get("depth", 1)) == ("mid.md", 1)
    rest = []
    page = await world.call(nxt)
    while True:
        rest += [e["to"] if e["direction"] == "out" else e["from"] for e in page["edges"]]
        if (more := next_call(page)) is None:
            break
        page = await world.call(more["arguments"])
    hop2 = [e["to"] for e in graph["edges"] if e["hop"] == 2]
    assert sorted([*hop2, *rest]) == sorted([*targets, "seed.md"])


async def test_an_item_s_own_pages_stopped_by_the_node_cap_serve_each_link_once(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page of an item's own `next` that the node cap stops names a cursor
    that replays the walk: the replay serves the item's first `limit` links alone, so the
    page past them comes back empty and points back to the page before it."""
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 100)
    world.doc("seed.md")
    targets = world.hub("seed.md", 300)

    pages = await world.follow("seed.md", limit=120)

    # The first 120 links in two pages, then the item's own `next` past them in two.
    assert [len(p["edges"]) for p in pages] == [99, 21, 99, 81]
    assert pages[2]["cut"]["reason"] == "nodes"
    assert [e["to"] for p in pages for e in p["edges"]] == targets[::-1]


@pytest.mark.parametrize("depth", [1, 6])
@pytest.mark.parametrize("mode", ["nodes", "reply"])
async def test_a_cursor_of_a_depth_one_build_past_an_item_s_limit_serves_its_rest(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, mode: str, depth: int
) -> None:
    """A build that reads at depth 1 alone cuts a page of an item's own `next` at the node
    cap, or at the reply budget, with a `nodes` or `reply` cursor past the item's first
    `limit` links. Fails when this build replays the walk for it, which serves those
    first links alone: the page would come back empty and the item's `limit` cut would
    serve the links before the cursor again. The page reads the item's links once, and
    names the depth 1 it served, not the depth the hops setting clamps the request to."""
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 100)
    world.doc("seed.md")
    targets = world.hub("seed.md", 300)
    pages = (await world.follow("seed.md", limit=120))[:3]
    scope = ("knowledge.get", ORG, "pub", "ana")
    nxt = pages[-1]["cut"]["next"]["arguments"]
    packed = cursors.decode_bound_key(nxt["links"]["cursor"], scope)
    fields = cursor_envelope.unpack(
        packed, CHECKS, seed_digest(depth=1), CURSOR_CHARS_MAX, position="hop, node, after"
    )
    issued = cursor_envelope.pack({**fields, "mode": mode}, seed_digest(depth=depth))
    cursor = cursors.encode_bound_key(scope, issued)
    sent = {**nxt, "links": {**nxt["links"], "depth": depth, "cursor": cursor}}
    read_before = len(world.pages)

    pages.append(await world.call(sent))
    assert len(world.pages) == read_before + 1
    while (more := next_call(pages[-1])) is not None:
        pages.append(await world.call(more["arguments"]))

    assert [len(p["edges"]) for p in pages] == [99, 21, 99, 81]
    assert [e["to"] for p in pages for e in p["edges"]] == targets[::-1]
    served = [{"field": "links.depth", "requested": depth, "served": 1}] if depth > 1 else []
    assert pages[3]["_applied"] == served


def seed_digest(*, depth: int) -> str:
    """The digest a cursor of a read of `seed.md` with `limit` 120 at `depth` is bound to."""
    return walk_digest(
        ["pub\nseed.md"],
        relations=None,
        authority="strong",
        direction="both",
        depth=depth,
        limit=120,
    )


# --- cursors of a build that reads at depth 1 alone --------------------------------------


@pytest.mark.parametrize(
    ("links", "args", "max_nodes"),
    [
        pytest.param(12, {"limit": 5}, 2_500, id="limit"),
        pytest.param(150, {}, 100, id="nodes"),
    ],
)
async def test_a_cursor_of_a_depth_one_build_continues_at_its_position_and_time(
    world: LinkWorld,
    monkeypatch: pytest.MonkeyPatch,
    links: int,
    args: dict[str, Any],
    max_nodes: int,
) -> None:
    """A build that reads at depth 1 alone binds its cursor to a digest of the item and
    the links fields without `as_of`, as this build does for a read of the present, and
    pins its first page's time to the microsecond. This build continues such a cursor at
    its position, at that time, and the pages serve every link once."""
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", max_nodes)
    world.doc("seed.md")
    world.hub("seed.md", links)
    whole = [e["to"] for p in await world.follow("seed.md", **args) for e in p["edges"]]
    first = await world.get("seed.md", **args)
    nxt = next_call(first)
    assert nxt is not None
    digest = walk_digest(
        ["pub\nseed.md"],
        relations=None,
        authority="strong",
        direction="both",
        depth=1,
        limit=args.get("limit"),
    )
    scope = ("knowledge.get", ORG, "pub", "ana")
    packed = cursors.decode_bound_key(nxt["arguments"]["links"]["cursor"], scope)
    fields = cursor_envelope.unpack(
        packed, CHECKS, digest, CURSOR_CHARS_MAX, position="hop, node, after"
    )
    assert (fields["hop"], fields["node"]) == (1, node_name(key(ORG, "seed.md")))
    then = datetime(2026, 12, 2, 9, 30, 15, 654321, tzinfo=UTC)
    issued = WalkCursor.of({**fields, "as_of": then.isoformat()})
    cursor = cursors.encode_bound_key(scope, cursor_envelope.pack(issued.fields(), digest))
    world.doc("late.md")
    world.link("seed.md", "seed.md", "late.md", at=then.replace(tzinfo=None) + timedelta(seconds=1))
    read_before = len(world.pages)

    pages = [await world.get("seed.md", cursor=cursor, **args)]
    while (more := next_call(pages[-1])) is not None:
        pages.append(await world.call(more["arguments"]))

    rest = [e["to"] for p in pages for e in p["edges"]]
    assert [e["to"] for e in first["edges"]] + rest == whole
    assert {p.at for p in world.pages[read_before:]} == {then}
