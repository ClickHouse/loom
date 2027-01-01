"""`knowledge.get` with `links.derived`: each derived rule of the item's namespace walked
from the item read, one stored relation per step, through the links read's reach and
authority checks, within the node cap and the frontier and hub bounds; each end a derived
edge with the items its path passed and the linked item's facet values, read where the
item is stored, retaining the proof of each mirrored copy a path rests on. Rules answer
in name order whatever order their reads end in, a walk that fails stops the others of
its wave, a paged read walks them on its first page alone, and no row stored under a
rule's name is read as a link."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Callable
from typing import Any

import pytest

from server.core import naming, request_work
from server.core.errors import ReplyBudgetTooSmallError
from server.core.read_envelope import ReplyBudget, bind_budget
from server.identity.domain import relations
from server.identity.domain.relations import RelationDef
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.api.models_links import Graph
from server.knowledge.app import fresh_reads, item_links_read, links_derived
from server.knowledge.domain.addresses import key
from server.knowledge.domain.derived_rules import DerivedRule, Step, to_json
from server.knowledge.store import document_facets
from server.observability import metrics
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.settings import settings
from tests.fixtures.links.link_world import ORG, LinkWorld, next_call

SEED = "docs/change.md"
ISSUE_1, ISSUE_2 = "docs/issue-1.md", "docs/issue-2.md"
TEAM = "teams/core.md"
FIXES, MEMBER_OF = Step("fixes", "out"), Step("member_of", "out")


def rule(name: str, *path: Step, project: str = "", status: str = "accepted") -> RelationDef:
    return RelationDef(name, status=status, derived=to_json(DerivedRule(name, path, project)))


class Derived:
    """A links read with `derived` over a LinkWorld, the namespace's registry holding
    `defs`, recording each links read a rule makes and each facet read."""

    def __init__(self, world: LinkWorld, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world, self.monkeypatch = world, monkeypatch
        self.defs: list[RelationDef] = []
        self.calls: list[tuple[list[str], list[tuple[str, str]], int]] = []
        self.in_flight = self.most = 0
        # the seconds the nth links read waits before it answers, the reads that then fail,
        # and the order the others answer in
        self.delay: Callable[[int], float] = lambda _n: 0
        self.failing: set[int] = set()
        self.finished: list[int] = []
        self.values: dict[tuple[str, str], list[str]] = {}
        self.value_reads: list[tuple[list[tuple[str, str]], str, int]] = []
        self.graph: Graph | None = None  # the last answer's graph, before it is serialised
        monkeypatch.setattr(item_links_read, "load_relations", self._relations)
        monkeypatch.setattr(links_derived, "node_links", self._node_links)
        monkeypatch.setattr(document_facets, "items_facets", self._items_facets)

    async def _relations(self, org: str, namespace: str) -> relations.RelationIndex:
        return relations.index(self.defs)

    async def _node_links(
        self, scope: Any, seeds: Any, pairs: Any, terms: Any, want: int, **kw: Any
    ) -> Any:
        n = len(self.calls)
        self.calls.append(([s.address for s in seeds], list(pairs), want))
        self.in_flight += 1
        self.most = max(self.most, self.in_flight)
        try:
            await asyncio.sleep(self.delay(n))
            if n in self.failing:
                raise ConnectionError("the links read failed")
            found = await item_links_read.node_links(scope, seeds, pairs, terms, want, **kw)
        finally:
            self.in_flight -= 1
        self.finished.append(n)
        return found

    async def _items_facets(
        self, org: str, items: list[tuple[str, str]], *, limit: int, field: str
    ) -> dict[tuple[str, str], dict[str, list[str]]]:
        assert org == ORG
        self.value_reads.append((list(items), field, limit))
        return {s: {field: self.values[s]} for s in items if s in self.values}

    async def get(self, uri: str = SEED, **links: Any) -> dict[str, Any]:
        inp = KnowledgeGetInput(
            org=ORG, namespace="pub", source_uri=uri, links={"derived": True, **links}
        )
        walk = await item_links_read.read_links(inp, self.world.seed_row(uri), call={})
        with self.monkeypatch.context() as patch:
            # A step reads only the links it follows, never a walk's served order of each item's.
            patch.setattr(item_links_read, "_neighbours", _never)
            walk = await links_derived.add(inp, walk)
        self.graph = item_links_read.answer_graph(walk, None)
        return self.graph.model_dump(mode="json")


async def _never(*_: Any, **__: Any) -> Any:
    raise AssertionError("a derived rule walked through a links read's walk")


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    """A change that fixes two issues, the first of them a member of a team."""
    w = LinkWorld()
    for uri in (SEED, ISSUE_1, ISSUE_2, TEAM):
        w.doc(uri)
    w.link(SEED, SEED, ISSUE_1, relation="fixes")
    w.link(SEED, SEED, ISSUE_2, relation="fixes")
    w.link(ISSUE_1, ISSUE_1, TEAM, relation="member_of")
    w.install(monkeypatch)
    return w


@pytest.fixture
def derived(world: LinkWorld, monkeypatch: pytest.MonkeyPatch) -> Derived:
    return Derived(world, monkeypatch)


def edges(graph: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    """The derived edges by (rule, linked item)."""
    return {(e["relation"], e["to"]): e for e in graph["edges"] if e.get("derived")}


async def test_a_two_step_rule_links_the_item_to_each_end_of_its_path(derived: Derived) -> None:
    derived.defs = [rule("owned_by", FIXES, MEMBER_OF, project="lead")]
    derived.values[("pub", TEAM)] = ["ada"]

    graph = await derived.get()

    assert edges(graph) == {
        ("owned_by", TEAM): {
            "from": SEED, "to": TEAM, "relation": "owned_by", "direction": "out",
            "authority": "strong", "basis": "inferred", "asserters": [], "attributes": {},
            "validity": graph["edges"][-1]["validity"], "hop": 2, "derived": True,
            "via": [ISSUE_1], "projected": {"lead": ["ada"]},
        }
    }  # fmt: skip
    hops = {n["address"]: n["hop"] for n in graph["nodes"]}
    assert hops == {SEED: 0, ISSUE_1: 1, ISSUE_2: 1, TEAM: 2}
    assert len([e for e in graph["edges"] if not e.get("derived")]) == 2
    assert graph["derived_warnings"] == [] and graph["truncated"] is False
    assert derived.value_reads == [([("pub", TEAM)], "lead", links_derived.VALUES_PER_END)]
    # One links read per step, each under the one relation and direction the step names:
    # the first up to the node budget the links read left, the next up to the hub degree.
    first, second = derived.calls
    left = settings.knowledge_links_traverse_max_nodes - 3
    assert first == ([SEED], [("fixes", "out")], left)
    assert sorted(second[0]) == [ISSUE_1, ISSUE_2]
    assert second[1:] == ([("member_of", "out")], settings.knowledge_links_hub_degree)


async def test_an_optional_last_step_also_ends_the_path_before_it(derived: Derived) -> None:
    derived.defs = [rule("touches", FIXES, Step("member_of", "out", optional=True))]

    found = edges(await derived.get())

    assert {k: (e["hop"], e["via"]) for k, e in found.items()} == {
        ("touches", ISSUE_1): (1, []),
        ("touches", ISSUE_2): (1, []),
        ("touches", TEAM): (2, [ISSUE_1]),
    }
    assert "projected" not in found[("touches", TEAM)]


async def test_an_in_step_follows_the_relation_against_its_direction(
    world: LinkWorld, derived: Derived
) -> None:
    derived.defs = [rule("teammates", MEMBER_OF, Step("member_of", "in"))]
    world.doc("docs/issue-3.md")
    world.link("docs/issue-3.md", "docs/issue-3.md", TEAM, relation="member_of")

    found = edges(await derived.get(ISSUE_1))

    # The path never comes back to the item read.
    assert {k: e["via"] for k, e in found.items()} == {("teammates", "docs/issue-3.md"): [TEAM]}


async def test_an_item_the_reader_may_not_read_is_never_passed_or_named(
    world: LinkWorld, derived: Derived
) -> None:
    derived.defs = [rule("owned_by", FIXES, MEMBER_OF)]
    world.withheld.add(("pub", ISSUE_1))

    graph = await derived.get()

    assert edges(graph) == {} and ISSUE_1 not in repr(graph)
    assert graph["derived_warnings"] == []


async def test_a_labelled_end_is_noted_on_the_run_s_record_with_its_label_set(
    world: LinkWorld, derived: Derived
) -> None:
    """A derived path may end at, or pass, a labelled document no stored link of the graph
    reaches. Fails when the answer notes only the rows its stored links draw on: a write
    drawn from it carries no label of that document. A document of a set the reader lacks
    ends no path and is noted nowhere."""
    shadow = naming.shadow_of("pub")
    labelled, hidden = "teams/labelled.md", "teams/hidden.md"
    world.shadows[shadow] = (7,)
    world.doc(labelled, ns=shadow, label_set_id=7)
    world.doc(hidden, ns=shadow, label_set_id=8)
    world.link(ISSUE_2, ISSUE_2, labelled, relation="member_of")
    world.link(ISSUE_2, ISSUE_2, hidden, relation="member_of")
    derived.defs = [rule("owned_by", FIXES, MEMBER_OF)]

    with request_work.collect_served() as served:
        graph = await derived.get()

    assert set(edges(graph)) == {("owned_by", TEAM), ("owned_by", labelled)}
    assert served.label_sets == {(shadow, 7)}


async def test_a_lead_is_followed_with_authority_all_and_a_strong_path_preferred(
    world: LinkWorld, derived: Derived
) -> None:
    derived.defs = [rule("owned_by", FIXES, MEMBER_OF)]
    world.doc("docs/lead.md")
    world.link(SEED, SEED, "docs/lead.md", relation="fixes", authority="lead")
    world.link("docs/lead.md", "docs/lead.md", TEAM, relation="member_of")
    world.doc("teams/other.md")
    world.link("docs/lead.md", "docs/lead.md", "teams/other.md", relation="member_of")

    assert set(edges(await derived.get())) == {("owned_by", TEAM)}

    found = edges(await derived.get(authority="all"))

    assert {k: (e["authority"], e["via"]) for k, e in found.items()} == {
        ("owned_by", TEAM): ("strong", [ISSUE_1]),
        ("owned_by", "teams/other.md"): ("lead", ["docs/lead.md"]),
    }


async def test_an_item_reached_at_two_lengths_keeps_the_shorter_path(
    world: LinkWorld, derived: Derived
) -> None:
    derived.defs = [rule("near", FIXES, Step("references", "out", optional=True))]
    world.link(ISSUE_1, ISSUE_1, ISSUE_2, relation="references")

    found = edges(await derived.get())

    assert (found[("near", ISSUE_2)]["hop"], found[("near", ISSUE_2)]["via"]) == (1, [])


async def test_a_hub_past_the_first_step_is_not_walked_through(
    world: LinkWorld, derived: Derived, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 3)
    outcomes: list[str] = []
    monkeypatch.setattr(metrics, "record_derived_evaluation", outcomes.append)
    derived.defs = [rule("owned_by", FIXES, MEMBER_OF)]
    for i in range(3):
        world.doc(f"teams/t{i}.md")
        world.link(ISSUE_1, ISSUE_1, f"teams/t{i}.md", relation="member_of")
    world.link(ISSUE_2, ISSUE_2, TEAM, relation="member_of")

    graph = await derived.get()

    assert {k: e["via"] for k, e in edges(graph).items()} == {("owned_by", TEAM): [ISSUE_2]}
    assert graph["derived_warnings"] == [{"rule": "owned_by", "reason": "hub", "relation": ""}]
    # A hub alone cuts nothing: the walk counts as ok.
    assert graph["truncated"] is False and outcomes == ["ok"]


async def test_the_links_that_make_an_item_a_hub_are_noted(
    world: LinkWorld, derived: Derived, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the `hub` warning, which tells that an item on the way holds more links
    than a step reads, notes no row of those links on the run's record of the reader's
    reads: a labelled document asserts one, no path continues through the hub, and a
    write drawn from the answer would carry no label of that document."""
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 2)
    shadow = naming.shadow_of("pub")
    world.shadows[shadow] = (7,)
    world.doc("docs/labelled.md", ns=shadow, label_set_id=7)
    for i in range(3):
        world.doc(f"teams/t{i}.md")
    world.link(ISSUE_1, ISSUE_1, "teams/t0.md", relation="member_of")
    world.link(ISSUE_1, ISSUE_1, "teams/t1.md", relation="member_of")
    world.link("docs/labelled.md", ISSUE_1, "teams/t2.md", ns=shadow, relation="member_of")
    derived.defs = [rule("owned_by", FIXES, MEMBER_OF)]

    with request_work.collect_served() as served:
        graph = await derived.get(relations=["owned_by"])

    assert edges(graph) == {}
    assert graph["derived_warnings"] == [{"rule": "owned_by", "reason": "hub", "relation": ""}]
    assert served.label_sets == {(shadow, 7)}


async def test_the_item_read_is_never_a_hub_and_a_bounded_middle_is(
    world: LinkWorld, derived: Derived, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 1)
    derived.defs = [rule("touches", FIXES), rule("owned_by", FIXES, MEMBER_OF)]
    world.link(ISSUE_2, ISSUE_2, TEAM, relation="member_of")
    world.doc("teams/t2.md")
    world.link(ISSUE_2, ISSUE_2, "teams/t2.md", relation="member_of")

    graph = await derived.get()

    found = edges(graph)
    assert {k for k in found if k[0] == "touches"} == {("touches", ISSUE_1), ("touches", ISSUE_2)}
    assert found[("owned_by", TEAM)]["via"] == [ISSUE_1] and len(found) == 3
    assert graph["derived_warnings"] == [{"rule": "owned_by", "reason": "hub", "relation": ""}]


async def test_an_item_two_steps_reach_is_charged_once(
    world: LinkWorld, derived: Derived, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The links read serves three nodes, which leaves three for the rule: the two issues,
    # one of them reached again at the second step, and the team.
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 6)
    derived.defs = [rule("near", FIXES, Step("references", "out", optional=True))]
    world.link(ISSUE_1, ISSUE_1, ISSUE_2, relation="references")
    world.link(ISSUE_2, ISSUE_2, TEAM, relation="references")

    graph = await derived.get()

    assert set(edges(graph)) == {("near", ISSUE_1), ("near", ISSUE_2), ("near", TEAM)}
    assert graph["derived_warnings"] == [] and graph["truncated"] is False


async def test_the_node_cap_the_links_read_left_bounds_the_rules(
    derived: Derived, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The links read serves three nodes, which leaves one for the rules.
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 4)
    derived.defs = [rule("touches", FIXES, Step("member_of", "out", optional=True))]

    graph = await derived.get()

    assert len(edges(graph)) == 1 and len(graph["nodes"]) == 3
    assert graph["derived_warnings"] == [{"rule": "touches", "reason": "nodes", "relation": ""}]
    assert graph["truncated"] is True
    assert derived.calls[0][2] == 1


async def test_the_budget_stops_the_item_read_only_where_a_link_lies_past_it(
    world: LinkWorld, derived: Derived, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the item read, holding one link more than the budget left, says the
    budget stopped the walk though the item holds no other link: the deleted issue it
    keeps is never walked through, and the live one takes the one place left. A third
    issue past both stops it."""
    world.doc(ISSUE_2, deleted=True)
    derived.defs = [rule("touches", FIXES)]
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 4)

    graph = await derived.get()

    assert derived.calls[0][2] == 1
    assert set(edges(graph)) == {("touches", ISSUE_1)}
    assert graph["derived_warnings"] == [] and graph["truncated"] is False

    # The issue sorts past the two the read keeps.
    issue_3 = "docs/issue-3.md"
    assert key(ORG, issue_3) > max(key(ORG, ISSUE_1), key(ORG, ISSUE_2))
    world.doc(issue_3)
    world.link(SEED, SEED, issue_3, relation="fixes")
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 5)
    derived.calls.clear()

    graph = await derived.get()

    assert derived.calls[0][2] == 1
    assert set(edges(graph)) == {("touches", ISSUE_1)}
    assert graph["derived_warnings"] == [{"rule": "touches", "reason": "nodes", "relation": ""}]
    assert graph["truncated"] is True


async def test_the_link_past_the_item_read_that_spends_the_budget_is_noted(
    world: LinkWorld, derived: Derived, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the `nodes` warning, which tells that the item holds a link past those
    its read kept, notes no row of that link on the run's record of the reader's reads: a
    labelled document asserts it, the links read leaves the rule's relation out, and a
    write drawn from the answer would carry no label of that document."""
    shadow = naming.shadow_of("pub")
    labelled, issue_3 = "docs/labelled.md", "docs/issue-3.md"
    assert key(ORG, issue_3) > max(key(ORG, ISSUE_1), key(ORG, ISSUE_2))
    world.shadows[shadow] = (7,)
    world.doc(labelled, ns=shadow, label_set_id=7)
    world.doc(ISSUE_2, deleted=True)
    world.doc(issue_3)
    world.link(labelled, SEED, issue_3, ns=shadow, relation="fixes")
    derived.defs = [rule("touches", FIXES)]
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 2)

    with request_work.collect_served() as served:
        graph = await derived.get(relations=["touches"])

    assert derived.calls[0][2] == 1
    assert set(edges(graph)) == {("touches", ISSUE_1)}
    assert graph["derived_warnings"] == [{"rule": "touches", "reason": "nodes", "relation": ""}]
    assert served.label_sets == {(shadow, 7)}


async def test_a_form_or_a_hidden_row_past_the_item_read_spends_no_budget(
    world: LinkWorld, derived: Derived, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The item read keeps one link more than the budget left: one to the item's first
    address form, and one to a deleted document no path continues through. Fails when a
    link past them that is a later address form of a kept one, or a row of a set the
    reader lacks, says the budget stopped the walk: neither is a link the answer leaves
    out."""
    shadow = naming.shadow_of("pub")
    first, item, gone, hidden_end = "kb/f0", "docs/f0.md", "docs/f8.md", "docs/f35.md"
    assert key(ORG, first) < key(ORG, gone) < key(ORG, hidden_end) < key(ORG, item)
    world.alias(first, item, reason="lookup_form")
    world.doc(item)
    world.doc(gone, deleted=True)
    for uri in (first, gone, item):
        world.link(SEED, SEED, uri)
    derived.defs = [rule("touches", Step("references", "out"))]
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 2)

    graph = await derived.get(relations=["touches"])

    assert derived.calls[0][2] == 1
    assert set(edges(graph)) == {("touches", item)}
    assert graph["derived_warnings"] == [] and graph["truncated"] is False

    world.shadows[shadow] = (7,)
    world.doc("docs/hidden.md", ns=shadow, label_set_id=8)
    world.doc(hidden_end)
    world.link("docs/hidden.md", SEED, hidden_end, ns=shadow)

    assert await derived.get(relations=["touches"]) == graph


async def test_the_items_a_rule_charges_are_noted_when_a_later_wave_counts_them(
    world: LinkWorld, derived: Derived, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rule of the first wave that charges an item and warns of nothing notes
    no row of it: the second wave's share counts that item, so a labelled document the
    first rule reaches leaves the last rule one node short, and it drops an edge a reader
    without that set is served. A write drawn from the answer would carry no label of
    that document."""
    shadow = naming.shadow_of("pub")
    labelled = "docs/labelled.md"
    world.shadows[shadow] = (7,)
    world.doc(labelled, ns=shadow, label_set_id=7)
    world.link(SEED, SEED, labelled)  # it is a member of nothing: no path ends there
    issues = [f"docs/more-{i}.md" for i in range(6)]
    for uri in issues:
        world.doc(uri)
        world.link(SEED, SEED, uri, relation="fixes")
    # Four rules in the first wave, two nodes each; the last alone in the second.
    first = [rule("a1", Step("references", "out"), MEMBER_OF)]
    first += [rule(f"a{i}", MEMBER_OF) for i in (2, 3, 4)]
    derived.defs = [*first, rule("b5", FIXES)]
    names = ["a1", "a2", "a3", "a4", "b5"]
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 9)

    with request_work.collect_served() as served:
        graph = await derived.get(relations=names)

    assert len(edges(graph)) == 7  # one of the eight issues left out
    assert graph["derived_warnings"] == [{"rule": "b5", "reason": "nodes", "relation": ""}]
    assert served.label_sets == {(shadow, 7)}
    world.shadows[shadow] = ()
    unlabelled = await derived.get(relations=names)
    assert len(edges(unlabelled)) == 8 and unlabelled["derived_warnings"] == []


async def test_every_served_link_the_rules_budget_counts_is_noted_past_a_reply_budget(
    world: LinkWorld, derived: Derived
) -> None:
    """Fails when the rows of a served link the reply budget leaves out are not noted
    though the derived rules' node budget counted its node: at hop 2 a labelled document
    asserts the second issue's link to a note, and the answer's room keeps the first link
    and the derived edge alone, so neither the second issue nor the note is listed. A
    write drawn from the answer would carry no label of that document, whose link left
    the rules one node fewer."""
    shadow = naming.shadow_of("pub")
    labelled, note = "docs/labelled.md", "docs/note.md"
    world.shadows[shadow] = (7,)
    world.doc(labelled, ns=shadow, label_set_id=7)
    world.doc(note)
    world.link(labelled, ISSUE_2, note, ns=shadow)
    derived.defs = [rule("owned_by", FIXES, MEMBER_OF)]
    links = {"derived": True, "depth": 2}
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=SEED, links=links)
    walk = await links_derived.add(
        inp, await item_links_read.read_links(inp, world.seed_row(SEED), call={})
    )
    room = item_links_read.Room(2, lambda graph: len(graph.edges), "reply_budget")

    with request_work.collect_served() as served:
        graph = item_links_read.answer_graph(walk, room).model_dump(mode="json")

    assert [(e["relation"], e["to"]) for e in graph["edges"]] == [
        ("fixes", ISSUE_1),
        ("owned_by", TEAM),
    ]
    assert served.label_sets == {(shadow, 7)}


@pytest.mark.parametrize("walked", ["past_a_cursor", "no_rule", "retired_rule"])
async def test_a_read_whose_rules_spend_no_budget_notes_only_what_it_serves(
    world: LinkWorld, derived: Derived, walked: str
) -> None:
    """Fails when an answer that asks for derived links but runs no rule notes the rows of
    a served link the reply budget leaves out: a page read past a cursor walks no rule,
    nor does a namespace with no rule or whose one rule steps over a retired relation, so
    no budget counted the second issue's link to a note, which a labelled document asserts
    at hop 2. A write drawn from the answer would carry the label of a document it never
    served or counted."""
    shadow = naming.shadow_of("pub")
    labelled, note = "docs/labelled.md", "docs/note.md"
    world.shadows[shadow] = (7,)
    world.doc(labelled, ns=shadow, label_set_id=7)
    world.doc(note)
    world.link(labelled, ISSUE_2, note, ns=shadow)
    derived.defs = [] if walked == "no_rule" else [rule("owned_by", FIXES, MEMBER_OF)]
    if walked == "retired_rule":
        derived.defs.append(RelationDef("member_of", status="tombstoned"))
    links: dict[str, Any] = {"derived": True, "depth": 2}
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=SEED, links=links)
    walk = await item_links_read.read_links(inp, world.seed_row(SEED), call={})
    if walked == "past_a_cursor":
        links = {**links, "cursor": "the-cursor-a-cut-carried"}
    asked = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=SEED, links=links)
    walk = await links_derived.add(asked, walk)
    room = item_links_read.Room(1, lambda graph: len(graph.edges), "reply_budget")

    with request_work.collect_served() as served:
        graph = item_links_read.answer_graph(walk, room).model_dump(mode="json")

    assert [(e["relation"], e["to"]) for e in graph["edges"]] == [("fixes", ISSUE_1)]
    assert served.label_sets == set()


async def test_a_step_past_the_frontier_bound_stops_the_walk(
    derived: Derived, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The bound of the items a links read starts from bounds a step's items too.
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_seeds", 1)
    outcomes: list[str] = []
    monkeypatch.setattr(metrics, "record_derived_evaluation", outcomes.append)
    derived.defs = [rule("owned_by", FIXES, MEMBER_OF)]

    graph = await derived.get()

    assert edges(graph) == {} and len(derived.calls) == 1
    assert graph["derived_warnings"] == [{"rule": "owned_by", "reason": "seeds", "relation": ""}]
    assert graph["truncated"] is True and outcomes == ["cut"]


@pytest.mark.parametrize("member_of", [RelationDef("member_of", status="tombstoned"), None])
async def test_a_rule_over_a_relation_no_longer_stored_reads_nothing(
    derived: Derived, member_of: RelationDef | None
) -> None:
    # Retired, or a derived rule of that name since.
    derived.defs = [
        rule("owned_by", FIXES, MEMBER_OF),
        member_of or rule("member_of", Step("references", "out")),
    ]

    graph = await derived.get(relations=["owned_by"])

    assert edges(graph) == {} and derived.calls == []
    assert graph["derived_warnings"] == [
        {"rule": "owned_by", "reason": "relation_retired", "relation": "member_of"}
    ]
    assert graph["truncated"] is False


async def test_rules_run_four_at_a_time_and_answer_in_name_order(derived: Derived) -> None:
    derived.defs = [rule(f"r{i}", FIXES) for i in (5, 3, 0, 4, 1, 2)]

    graph = await derived.get()

    assert [e["relation"] for e in graph["edges"] if e.get("derived")] == [
        f"r{i}" for i in range(6) for _ in (ISSUE_1, ISSUE_2)
    ]
    assert derived.most == links_derived.RULES_AT_ONCE
    # A node two rules reach is served once.
    assert sorted(n["address"] for n in graph["nodes"]) == sorted([SEED, ISSUE_1, ISSUE_2])


async def test_rules_answer_in_name_order_whatever_order_their_reads_end_in(
    derived: Derived,
) -> None:
    derived.defs = [rule(f"r{i}", FIXES) for i in range(6)]
    # Each read ends before every read started ahead of it.
    derived.delay = lambda n: 0.01 * (10 - n)

    graph = await derived.get()

    assert derived.finished == [3, 2, 1, 0, 5, 4]
    assert [e["relation"] for e in graph["edges"] if e.get("derived")] == [
        f"r{i}" for i in range(6) for _ in (ISSUE_1, ISSUE_2)
    ]


async def test_a_failing_walk_stops_the_others_of_its_wave_before_its_error_escapes(
    derived: Derived,
) -> None:
    derived.defs = [rule(f"r{i}", FIXES) for i in range(6)]
    derived.delay = lambda n: 0 if n == 1 else 60
    derived.failing = {1}

    with pytest.raises(ConnectionError):
        await derived.get()

    # The wave's other walks were stopped, none answered, and the next wave never started.
    assert derived.in_flight == 0 and derived.finished == []
    assert len(derived.calls) == links_derived.RULES_AT_ONCE


async def test_a_mirrored_end_is_shown_bare_and_its_values_read_where_it_is_stored(
    world: LinkWorld, derived: Derived, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
    copy = f"drive/notes#{sid}"
    world.mirror_sources[("acl-1", sid)] = "team"
    world.doc(copy, ns="acl-1", tags=(f"source-id:{sid}",), title="Notes")
    world.admitted.add(("acl-1", copy))
    world.link(copy, "drive/notes", SEED, ns="acl-1")
    derived.defs = [rule("noted_in", Step("references", "in"), project="topic")]
    derived.values[("acl-1", copy)] = ["billing"]
    proved: list[tuple[Any, ...]] = []
    monkeypatch.setattr(item_links_read, "Proofs", lambda _plan, items: proved.append(items))

    graph = await derived.get(relations=["noted_in"])

    assert edges(graph)[("noted_in", "drive/notes")]["projected"] == {"topic": ["billing"]}
    assert derived.value_reads == [([("acl-1", copy)], "topic", links_derived.VALUES_PER_END)]
    (node,) = [n for n in graph["nodes"] if n["address"] == "drive/notes"]
    assert (node["namespace"], node["title"]) == ("team", "Notes")
    assert "acl-1" not in str(graph) and sid not in str(graph)
    # Its field-class masking reads the copy where it is stored, not the bare address shown.
    assert derived.graph is not None
    (shown,) = [n for n in derived.graph.nodes if n.address == "drive/notes"]
    assert shown._stored_at == ("acl-1", copy)
    # Its projected values are masked by the copy they were read from.
    (edge,) = [e for e in derived.graph.edges if e.derived and e.to == "drive/notes"]
    assert edge._projected_from == ("acl-1", copy)
    # The answer retains the copy's admission, so access that ends before it is sent refuses it.
    assert [item.candidate["source_uri"] for item in proved[0]] == [copy]


async def test_a_paged_read_walks_its_rules_on_its_first_page_alone(derived: Derived) -> None:
    derived.defs = [rule("owned_by", FIXES, MEMBER_OF)]

    first = await derived.get(limit=1)
    nxt = next_call(first)
    assert nxt is not None and set(edges(first)) == {("owned_by", TEAM)}
    assert current_budget_shape() == links_derived.DERIVED_SHAPE
    walked = len(derived.calls)
    note_budget_shape("")
    later = await derived.get(**nxt["arguments"]["links"])

    assert edges(later) == {} and later["derived_warnings"] == []
    assert len(derived.calls) == walked
    assert current_budget_shape() == ""  # it walks nothing and keeps the op's budget


async def test_a_derived_walk_keeps_a_costlier_shape_noted_before_it(derived: Derived) -> None:
    """Fails when a walk of the rules replaces a shape priced higher, which a read with
    `fresh` notes before its links: the request is held to the larger budget. A links
    read's shape, priced lower, gives way to the walk's."""
    derived.defs = [rule("owned_by", FIXES, MEMBER_OF)]
    note_budget_shape(fresh_reads.FRESH_SHAPE)
    graph = await derived.get()

    assert set(edges(graph)) == {("owned_by", TEAM)}  # the rules walked
    assert current_budget_shape() == fresh_reads.FRESH_SHAPE
    note_budget_shape(item_links_read.LINKS_SHAPE)
    await derived.get()
    assert current_budget_shape() == links_derived.DERIVED_SHAPE


async def test_rows_stored_under_a_rules_name_are_not_read_as_links(
    world: LinkWorld, derived: Derived
) -> None:
    # A relation tombstoned before its name became a rule keeps the links stored under it.
    world.link(SEED, SEED, TEAM, relation="owned_by")
    derived.defs = [rule("owned_by", FIXES, MEMBER_OF)]

    every = await derived.get()
    named = await derived.get(relations=["owned_by"])

    for graph in (every, named):
        found = [e for e in graph["edges"] if e["relation"] == "owned_by"]
        assert [(e["to"], e.get("derived")) for e in found] == [(TEAM, True)]
    assert [e for e in named["edges"] if not e.get("derived")] == []


async def test_links_relations_names_the_rules_a_read_walks(derived: Derived) -> None:
    derived.defs = [rule("owned_by", FIXES, MEMBER_OF), rule("touches", FIXES)]

    named = edges(await derived.get(relations=["Owned by", "fixes"]))
    stored_only = await derived.get(relations=["fixes"])

    assert set(named) == {("owned_by", TEAM)}
    assert edges(stored_only) == {} and stored_only["derived_warnings"] == []


async def test_an_unlinkable_item_answers_no_warning() -> None:
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=SEED, links={"derived": True})
    note_budget_shape("")
    walk = await links_derived.add(inp, item_links_read.LinkWalk(seeds=[]))
    graph = walk.graph()
    assert graph.derived_warnings == [] and graph.edges == []
    assert current_budget_shape() == ""


async def test_the_derived_links_join_a_graph_the_reply_budget_cuts_whole(
    world: LinkWorld, derived: Derived
) -> None:
    """Fails when a cut graph's room leaves out the derived links: they are served on the
    first page alone, so a cut would drop them for good; the stored links give way."""
    derived.defs = [rule("owned_by", FIXES, MEMBER_OF)]
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=SEED, links={"derived": True})
    walk = await links_derived.add(
        inp, await item_links_read.read_links(inp, world.seed_row(SEED), call={})
    )
    room = item_links_read.Room(2, lambda graph: len(graph.edges), "reply_budget")

    graph = item_links_read.answer_graph(walk, room).model_dump(mode="json")

    assert [(e["relation"], e["to"], e.get("derived")) for e in graph["edges"]] == [
        ("fixes", ISSUE_1, None),
        ("owned_by", TEAM, True),
    ]
    assert graph["cut"]["reason"] == "reply_budget"


async def test_a_graph_its_derived_links_alone_overflow_offers_to_leave_them_out(
    world: LinkWorld, derived: Derived
) -> None:
    """Fails when the refusal offers only fields that leave the derived links whole: a
    client that narrows as told would be refused again."""
    derived.defs = [rule("owned_by", FIXES, MEMBER_OF)]
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=SEED, links={"derived": True})
    walk = await links_derived.add(
        inp, await item_links_read.read_links(inp, world.seed_row(SEED), call={})
    )
    room = item_links_read.Room(0, lambda graph: len(graph.edges), "reply_budget")
    plain = dataclasses.replace(walk, derived=links_derived.DerivedGraph())

    with bind_budget(ReplyBudget(100, "call")):
        with pytest.raises(ReplyBudgetTooSmallError) as refused:
            item_links_read.answer_graph(walk, room)
        with pytest.raises(ReplyBudgetTooSmallError) as plain_refused:
            item_links_read.answer_graph(plain, room, graph_only=True)

    narrow = ["links.limit", "links.depth", "links.relations"]
    assert refused.value.extra["narrow"] == [*narrow, "links.derived"]
    assert plain_refused.value.extra["narrow"] == narrow


def test_the_rules_a_read_walks_and_why_others_are_left_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "knowledge_derived_rule_max_path", 2)
    long = rule("long", FIXES, MEMBER_OF, FIXES)
    defs = [rule(f"r{i:02d}", FIXES) for i in range(17)]
    defs += [rule("pending", FIXES, status="pending"), long]
    defs.append(RelationDef("garbled", derived='{"path":[]}'))
    ix = relations.index(defs)

    with caplog.at_level(logging.WARNING, logger=links_derived.__name__):
        rules, warnings = links_derived.rules_for(ix, None)

    names = sorted(["garbled", "long", *(f"r{i:02d}" for i in range(17))])
    assert [r.name for r in rules] == [n for n in names[:16] if n not in ("garbled", "long")]
    assert [(w.rule, w.reason) for w in warnings] == [
        *((n, "rules_capped") for n in names[16:]),
        ("garbled", "rule_unreadable"),
        ("long", "rule_too_long"),
    ]
    assert "1 derived rules are stored in a form this build cannot read" in caplog.text
    rules, warnings = links_derived.rules_for(ix, {"r16", "pending", "fixes"})
    assert [r.name for r in rules] == ["r16"] and warnings == []
