"""A search's link filters: `linked_to` keeps the documents a visible link reaches from
the item or board it names, of the attributes it names, `not_linked` leaves out each
candidate that holds a visible link of its relations, and each refuses past a bound with
the narrowing to send rather than filter part of what it names."""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable, Collection, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

from server.auth import authz
from server.auth.fanout import Split
from server.auth.jwt import AuthInfo
from server.core import diagnostics, label_scope, request_work
from server.core.errors import ValidationError
from server.core.field_classes import EVERY, MASKED, Declaration
from server.core.label_scope import ItemRef
from server.core.tag_sql import TagFilter
from server.identity.domain import relations
from server.identity.domain.relations import AttributeDef, RelationDef
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.api.models_links import LinkedTo, NotLinked
from server.knowledge.app import (
    copy_freshness,
    coverage_tally,
    field_masking,
    findings,
    item_links_read,
    knowledge_search,
    link_filters,
    link_targets,
)
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.app.item_links_read import EVERY_EXTRACTOR, StrongOnly
from server.knowledge.app.knowledge_search import SearchRequest, SearchScope
from server.knowledge.app.link_filters import (
    NARROW,
    WITNESS_CANDIDATES,
    WITNESS_PAGES_MAX,
    LinkFilterTerms,
    compile_link_filters,
)
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.app.source_filter import SourceSelection
from server.knowledge.domain.addresses import decision_address, key
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.item_links import LINEAGE_ASSERTER, RowPosition, board_asserter
from server.knowledge.domain.kinds.github_boards import BoardId, board_address
from server.knowledge.store import documents as document_store
from server.knowledge.store import field_classes as classes_store
from server.knowledge.store import item_links as link_store
from server.knowledge.store.item_links import CandidateFilter
from server.memory.app import decision_ends, records
from server.memory.app.decision_ends import DecisionEnd
from server.memory.app.decision_ends import resolve as RESOLVE_DECISIONS
from server.observability import degradations
from server.observability.event_args import request_work_columns
from server.operations.base import Role
from server.settings import settings
from server.transport.http import server_timing_header
from tests.fixtures.links.link_world import ORG, LinkWorld
from tests.unit._field_class_world import classed_world
from tests.unit.principals import acting_as
from tests.unit.test_findings_read import Records

ROOT = Path(__file__).resolve().parents[2]
ISSUE = "issues/1.md"
FIX = "changes/7.md"
SID = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
NO_FIX = {"relations": ["fixes"], "direction": "in"}


def _tags_pass(f: TagFilter, tags: Sequence[str]) -> bool:
    held = set(tags)
    kept = not f.tags or (
        held.issuperset(f.tags) if f.match == "exact_all" else bool(held & set(f.tags))
    )
    return kept and not held & set(f.exclude)


@dataclass
class FilterWorld(LinkWorld):
    """A LinkWorld whose documents also answer the candidate read of a `not_linked`
    filter, each page recorded, and whose reach answers a check of a named namespace.
    `beyond` holds the namespaces of the reach a search's fan-out leaves out, which a
    call may still name. Its plan answers the stored keys and the observed sources' tags a
    mirror read takes, which the read applies to each copy's `stored_keys`, and a case
    may hand the reader a plan that is unread or failed, one whose check fails, or one
    whose asks have waited `asked_s`."""

    candidate_reads: list[tuple[CandidateFilter, tuple[str, str], int]] = field(
        default_factory=list
    )
    upgraded: bool = True
    beyond: set[str] = field(default_factory=set)
    # What `copy_freshness.withheld` answers the request.
    held: Withheld = field(default_factory=Withheld)
    # "unread" or "failed": the state `prepare` hands the plan over in.
    plan_state: str = ""
    # The check, counted from 1 over the world's plans, that fails its plan; 0 = none.
    failing_check: int = 0
    checks: int = 0
    # How long the asks of each plan `prepare` hands over have waited.
    asked_s: float = 0.0
    # The copies whose check fails its plan, as a check whose statement cannot read them.
    failing_copies: set[tuple[str, str]] = field(default_factory=set)
    # The copies past their source's recheck age that no source answers: the plan's
    # confirmation withholds each and counts it `recheck_unavailable`, as
    # `ReadPlan.confirm` does.
    unanswered: set[tuple[str, str]] = field(default_factory=set)
    # The keys each copy's list stores; one not named stores `anyone`.
    stored_keys: dict[tuple[str, str], tuple[str, ...]] = field(default_factory=dict)
    # The tags of the observed sources the reader presents to (`ReadPlan.discovery_tags`).
    observed_tags: list[str] = field(default_factory=list)

    async def namespaces_to_search(self, org: str, namespace: str, scope: str, **_: Any) -> Split:
        return Split(sorted(self.reach - self.beyond), list(self.skipped))

    async def prepare(self, org: str, namespaces: list[str], **kw: Any) -> Any:
        plan = await super().prepare(org, namespaces, **kw)
        admits, confirms = plan.check, plan.confirm
        plan.failed, plan.unread = self.plan_state == "failed", self.plan_state == "unread"
        plan._asked_s = self.asked_s
        plan.discovery_keys = lambda: ["anyone"]
        plan.discovery_tags = lambda: list(self.observed_tags)

        async def check(candidates: list[dict[str, Any]], *, live: bool = True) -> list[Any]:
            """As `ReadPlan.check`: a plan that failed or is unread admits nothing, and a
            check that fails admits nothing and fails its plan."""
            if plan.failed or plan.unread:
                return []
            self.checks += 1
            failing = {(c["namespace"], c["source_uri"]) for c in candidates} & self.failing_copies
            if self.checks == self.failing_check or failing:
                plan.failed = True
                return []
            return list(await admits(candidates, live=live))

        async def confirm(items: list[Any]) -> list[Any]:
            """As `ReadPlan.confirm`: a copy no source answers for is withheld, counted."""
            got = await confirms(items)
            held = [a for i in got if (a := _stored(i)) in self.unanswered]
            coverage_tally.add_withheld("recheck_unavailable", held)
            return [i for i in got if _stored(i) not in self.unanswered]

        plan.check, plan.confirm = check, confirm
        return plan

    async def witness_candidates(
        self,
        org: str,
        f: CandidateFilter,
        *,
        after: tuple[str, str],
        n: int,
        exclude: Any = None,
        ch: Any = None,
    ) -> list[dict[str, Any]]:
        assert org == ORG
        left_out: Withheld = exclude.__self__  # the read applies its `sql`
        self.candidate_reads.append((f, after, n))
        rows = []
        # under the reader's label scope over the namespaces read, as `label_scope.where`
        scope = self.label_scope(f.namespaces)
        for (ns, uri), head in sorted(self.heads.items()):
            if head.deleted or (ns, uri) <= after or not label_scope.admits(head.row(), scope):
                continue
            if left_out.hides_address(ns, uri, tags=head.tags):
                continue
            if f.source_homes and not {(ns, tag) for tag in head.tags} & set(f.source_homes):
                continue
            if f.source_tags and not set(head.tags) & set(f.source_tags):
                continue
            if f.access_keys is not None and not (
                set(self.stored_keys.get((ns, uri), ("anyone",))) & set(f.access_keys)
                or set(head.tags) & set(f.observed_tags)
            ):
                continue
            if f.tags is not None and not _tags_pass(f.tags, head.tags):
                continue
            if f.uri_prefixes and not uri.startswith(tuple(f.uri_prefixes)):
                continue
            rows.append(
                {
                    "namespace": ns,
                    "source_uri": uri,
                    "tags": list(head.tags),
                    "input_namespaces": list(head.input_namespaces),
                    "label_set_id": head.label_set_id,
                    "reach_removed": list(head.reach_removed),
                }
            )
        return rows[:n]

    async def readable_named(
        self, org: str, namespace: str, names: list[str]
    ) -> tuple[list[str], int]:
        read = [n for n in names if n in self.reach]
        return read, len(names) - len(read)

    def install(self, monkeypatch: pytest.MonkeyPatch, *, subject: str = "ana") -> None:
        super().install(monkeypatch, subject=subject)

        async def fleet(_migration: int) -> bool:
            return self.upgraded

        async def withheld(org: str, namespaces: Sequence[str]) -> Withheld:
            return self.held

        monkeypatch.setattr(link_filters.copy_freshness, "withheld", withheld)
        monkeypatch.setattr(link_filters, "fleet_at_cached", fleet)
        monkeypatch.setattr(link_filters, "load_relations", self.load_relations)
        monkeypatch.setattr(link_filters, "readable_named", self.readable_named)
        monkeypatch.setattr(link_filters.store, "witness_candidates", self.witness_candidates)


def _stored(item: Any) -> tuple[str, str]:
    """Where an admitted copy is stored: its mirror and its address."""
    return (item.candidate["namespace"], item.candidate["source_uri"])


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> FilterWorld:
    w = FilterWorld()
    w.install(monkeypatch)
    return w


async def search(
    *,
    namespaces: Sequence[str] = ("pub",),
    selection: SourceSelection | None = None,
    **kw: Any,
) -> LinkFilterTerms:
    inp = KnowledgeSearchInput(org=ORG, namespace="pub", query="release notes", **kw)
    return await compile_link_filters(inp, list(namespaces), selection)


async def linked(**linked_to: Any) -> tuple[tuple[str, str], ...] | None:
    return (await search(linked_to=linked_to)).linked


async def unlinked(**kw: Any) -> tuple[tuple[str, str], ...]:
    return (await search(**{"not_linked": NO_FIX, **kw})).unlinked


# --- linked_to --------------------------------------------------------------------------


async def test_linked_to_reads_relations_from_the_address_side(world: FilterWorld) -> None:
    for uri in (ISSUE, FIX, "docs/note.md"):
        world.doc(uri)
    world.link(FIX, FIX, ISSUE, relation="fixes")
    world.link("docs/note.md", "docs/note.md", ISSUE, relation="mentions")

    assert await linked(address=ISSUE, relations=["fixes"], direction="in") == (("pub", FIX),)
    # an inverse spelling reads its relation the other way
    assert await linked(address=ISSUE, relations=["fixed_by"], direction="out") == (("pub", FIX),)
    assert await linked(address=ISSUE, relations=["fixes"], direction="out") == ()
    assert await linked(address=FIX, relations=["fixes"], direction="out") == (("pub", ISSUE),)
    assert await linked(address=ISSUE) == (("pub", FIX), ("pub", "docs/note.md"))


async def test_rows_under_a_derived_rules_name_match_no_filter(world: FilterWorld) -> None:
    """Fails when a filter reads the rows a relation stored before its name became a
    rule, which the links read never serves: a rule's links are computed at read."""
    for uri in (ISSUE, FIX, "docs/note.md"):
        world.doc(uri)
    world.link(FIX, FIX, ISSUE, relation="fix_lines")
    world.link("docs/note.md", "docs/note.md", ISSUE, relation="mentions")
    rule = RelationDef("fix_lines", derived='{"path":[],"project":""}')
    world.registries["pub"] = relations.index([rule])

    assert await linked(address=ISSUE) == (("pub", "docs/note.md"),)
    assert await linked(address=ISSUE, relations=["fix_lines"]) == ()
    assert await unlinked(not_linked={"relations": ["fix_lines"], "direction": "in"}) == ()
    assert await unlinked(not_linked={"relations": ["mentions"], "direction": "in"}) == (
        ("pub", ISSUE),
    )


async def test_a_lead_counts_only_with_authority_all(world: FilterWorld) -> None:
    world.doc(ISSUE)
    world.doc(FIX)
    world.link(FIX, FIX, ISSUE, relation="fixes", authority="lead")

    assert await linked(address=ISSUE) == ()
    assert await linked(address=ISSUE, authority="all") == (("pub", FIX),)
    assert await unlinked() == ()
    assert await unlinked(not_linked={**NO_FIX, "authority": "all"}) == (("pub", ISSUE),)


async def test_linked_to_reads_the_item_in_the_namespace_it_names(world: FilterWorld) -> None:
    world.reach.add("team")
    world.doc(ISSUE, ns="team")
    world.doc(FIX, ns="team")
    world.link(FIX, FIX, ISSUE, ns="team", relation="fixes")

    assert await linked(address=ISSUE, namespace="team") == (("team", FIX),)
    assert await linked(address=ISSUE) == ()  # the addressed namespace holds no such item
    world.reach.discard("team")
    world.pages.clear()
    assert await linked(address=ISSUE, namespace="team") == ()
    assert world.pages == []  # an unreadable namespace is not read


async def test_linked_to_keeps_live_documents_and_no_entity(world: FilterWorld) -> None:
    for uri in (ISSUE, FIX, "docs/old.md"):
        world.doc(uri)
    world.heads[("pub", "docs/old.md")].deleted = True
    for target in (FIX, "docs/old.md", "entity:person/ana"):
        world.link(ISSUE, ISSUE, target, relation="mentions")

    assert await linked(address=ISSUE) == (("pub", FIX),)
    assert await linked(address="docs/none.md") == ()


# A relation whose links carry a status and a rank.
TRACKS = RelationDef(
    "tracks", attributes=(AttributeDef("status", "keyword"), AttributeDef("rank", "keyword"))
)


async def test_linked_to_keeps_the_links_whose_attributes_hold_the_values_named(
    world: FilterWorld,
) -> None:
    """Fails when `linked_to.attributes` keeps a link whose attribute differs or is
    absent, or leaves out one whose attribute is one value of a list."""
    world.registries["pub"] = relations.index([TRACKS])
    world.doc(ISSUE)
    held = {"docs/a.md": {"status": "open"}, "docs/b.md": {"status": "closed", "rank": "1"}}
    for uri, attributes in {**held, "docs/c.md": {}}.items():
        world.doc(uri)
        world.link(ISSUE, ISSUE, uri, relation="tracks", attributes=attributes)

    async def kept(**attributes: Any) -> tuple[tuple[str, str], ...] | None:
        return await linked(address=ISSUE, relations=["tracks"], attributes=attributes)

    assert await kept(status="open") == (("pub", "docs/a.md"),)
    assert await kept(status="triage") == ()
    assert await kept(status=["open", "closed"]) == (("pub", "docs/a.md"), ("pub", "docs/b.md"))
    assert await kept(rank="1") == (("pub", "docs/b.md"),)
    assert await kept(status="closed", rank="2") == ()  # every name must hold
    assert await kept(status="Open") == ()  # exact text


BOARD = board_address(BoardId("acme", 7))
ON_BOARD = {"address": BOARD, "relations": ["member_of"]}


def _member(world: FilterWorld, uri: str, attributes: dict[str, str], ns: str = "pub") -> None:
    """`uri` in `ns`, a member of BOARD by a link whose attributes are `attributes`,
    asserted as a board listing asserts it."""
    world.doc(uri, ns=ns)
    asserter = board_asserter("issues/acme/7")
    world.link(
        uri, uri, BOARD, ns=ns, relation="member_of", asserter=asserter, attributes=attributes
    )


async def test_linked_to_reads_the_links_of_a_board_no_item_stands_for(
    world: FilterWorld,
) -> None:
    """Fails when `linked_to` at a board's address, where no document is stored, keeps
    nothing, keeps a member whose status differs, or counts a member link whose asserting
    item the reader cannot read."""
    for ns, uri, status in (
        ("pub", "issues/1.md", "Blockers"),
        ("pub", "issues/2.md", "Done"),
        ("restricted", "issues/3.md", "Blockers"),
    ):
        _member(world, uri, {"status": status, "field.PVTF_points": "3"}, ns=ns)
    board = ON_BOARD

    assert await linked(**board) == (("pub", "issues/1.md"), ("pub", "issues/2.md"))
    assert await linked(**board, attributes={"status": "Blockers"}) == (("pub", "issues/1.md"),)
    assert await linked(**board, direction="out") == ()
    world.reach.add("restricted")
    assert await linked(**board, attributes={"status": "Blockers"}) == (
        ("pub", "issues/1.md"),
        ("restricted", "issues/3.md"),
    )


async def test_a_board_is_the_seed_at_its_address_where_a_document_is_stored(
    world: FilterWorld,
) -> None:
    """Fails when `linked_to` at a board's address reads the document stored there in
    the board's place: it would read the address the document is also known by, and a
    link to that alias would keep its item."""
    world.doc(BOARD)
    world.alias("boards/release", BOARD, reason="lookup_form")
    _member(world, "issues/1.md", {"status": "Blockers"})
    world.doc("issues/2.md")
    world.link("issues/2.md", "issues/2.md", "boards/release", relation="member_of")

    assert await linked(**ON_BOARD) == (("pub", "issues/1.md"),)
    assert await linked(**ON_BOARD, attributes={"status": "Blockers"}) == (("pub", "issues/1.md"),)


async def test_attributes_match_as_masked_where_a_field_class_is_hidden_from_the_reader(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `linked_to.attributes` keeps a link by a value its edge serves the
    reader only as `masked`: an attribute under a field name whose class the reader
    lacks, or one that spells a value the asserting item holds under such a field. A
    reader with the classes keeps it, and a masking that cannot be read refuses."""
    declared = [
        Declaration("pub", "status", "security_posture", "facet:tracker/status"),
        Declaration("pub", "customer", "customer_id", "facet:tracker/customer"),
    ]
    classes = classed_world(monkeypatch, declared)
    classes.value("issues/1.md", "Acme", ns="pub")
    for uri, customer in (("issues/1.md", "Acme"), ("issues/2.md", "Globex")):
        _member(world, uri, {"status": "Blockers", "field.PVTF_customer": customer})

    async def kept(**attributes: Any) -> tuple[tuple[str, str], ...] | None:
        return await linked(**ON_BOARD, attributes=attributes)

    both = (("pub", "issues/1.md"), ("pub", "issues/2.md"))
    assert await kept(status="Blockers") == ()
    assert await kept(status=MASKED) == both
    assert await kept(**{"field.PVTF_customer": ["Acme", "Globex"]}) == (("pub", "issues/2.md"),)
    assert await kept(**{"field.PVTF_customer": MASKED}) == (("pub", "issues/1.md"),)
    classes.held["pub"] = EVERY
    assert await kept(status="Blockers", **{"field.PVTF_customer": "Acme"}) == both[:1]

    async def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("down")

    monkeypatch.setattr(classes_store, "item_values", down)
    classes.held.clear()
    with pytest.raises(field_masking.FieldClassesUnavailable):
        await kept(status="Blockers")


async def test_attributes_match_as_masked_under_the_item_an_asserting_namespace_stores_at_the_address_named(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`pub` and `team` each hold an item at the address `linked_to` names, read in
    `pub`, and `team`'s holds a value under the class `team` hides. An item of `team`
    asserts a link toward the address whose attribute is that value: a filter that names
    the value keeps nothing, and one that names `masked` keeps the link's end, as the
    link's edge serves the attribute. Fails when the attributes are matched under fewer
    items than the edge is masked under: without the item an asserting namespace stores
    at the address named."""
    world.reach.add("team")
    world.registries["pub"] = relations.index([TRACKS])
    for ns in ("pub", "team"):
        world.doc(ISSUE, ns=ns)
    world.doc(FIX, ns="team")
    declared = [Declaration("team", "customer", "customer_id", "facet:tracker/customer")]
    classed_world(monkeypatch, declared).value(ISSUE, "Acme", ns="team")
    world.link(FIX, FIX, ISSUE, ns="team", relation="tracks", attributes={"status": "Acme"})

    async def kept(status: str) -> tuple[tuple[str, str], ...] | None:
        named = {"address": ISSUE, "relations": ["tracks"], "attributes": {"status": status}}
        return (await search(namespaces=("pub", "team"), linked_to=named)).linked

    assert await kept("Acme") == ()
    assert await kept(MASKED) == (("team", FIX),)


async def test_a_mirrored_end_is_kept_as_the_one_copy_it_resolves_to(world: FilterWorld) -> None:
    copy = f"drive/notes#{SID}"
    world.mirror_sources[("acl-1", SID)] = "pub"
    world.doc(copy, ns="acl-1", tags=(f"source-id:{SID}",))
    world.doc("drive/notes")  # a document of its own at the same address
    world.doc(ISSUE)
    world.link(copy, "drive/notes", ISSUE, ns="acl-1", relation="fixes")

    world.admitted.add(("acl-1", copy))
    assert await linked(address=ISSUE) == (("acl-1", copy),)
    assert await unlinked() == (("pub", ISSUE),)
    assert _reads(world) == [("pub",), ("acl-1",)]

    world.admitted.clear()  # the copy's access list no longer admits the reader
    assert await linked(address=ISSUE) == ()
    assert await unlinked() == ()


async def test_an_item_with_more_links_than_the_node_cap_refuses(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 100)
    world.doc(ISSUE)
    hidden = world.hub(ISSUE, 150)

    with pytest.raises(ValidationError) as refused:
        await linked(address=ISSUE)
    assert refused.value.extra == {
        "reason": "limit_exceeded",
        "field": "linked_to",
        "setting": "knowledge_links_traverse_max_nodes",
        "limit": 100,
    }
    assert "relations or a direction" in str(refused.value)

    # links to items the reader cannot read are none it reads
    world.withheld |= {("pub", t) for t in hidden}
    shown = world.hub(ISSUE, 10, prefix="v")
    assert await linked(address=ISSUE) == tuple(("pub", t) for t in shown)


async def test_a_board_with_more_links_than_the_node_cap_refuses_naming_the_setting_alone(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refusal at a board's address offers relations or a direction,
    which narrow nothing there: its items' links all run toward it."""
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 100)
    for i in range(101):
        _member(world, f"issues/{i}.md", {"status": "Blockers"})

    with pytest.raises(ValidationError) as refused:
        await linked(**ON_BOARD, attributes={"status": "Done"})
    assert refused.value.extra == {
        "reason": "limit_exceeded",
        "field": "linked_to",
        "setting": "knowledge_links_traverse_max_nodes",
        "limit": 100,
    }
    assert "the board has more links" in str(refused.value)
    assert "relations or a direction" not in str(refused.value)


async def test_a_busy_address_refuses_after_two_pages_past_the_cap(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A page reads max(max_nodes, hub_degree) + 1 rows a key, and its last link may go on
    # past it: the second page tells the cap is passed, whatever the degree.
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 100)
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 10)
    world.doc(ISSUE)
    world.hub(ISSUE, 5_000)
    resolved: list[str] = []
    heads = world.head_columns

    async def head_columns(org: str, namespace: str, uris: Any, columns: Any, **kw: Any) -> Any:
        resolved.extend(u for u in uris if u != ISSUE)
        return await heads(org, namespace, uris, columns, **kw)

    monkeypatch.setattr(item_links_read.documents, "head_columns", head_columns)

    with pytest.raises(ValidationError) as refused:
        await linked(address=ISSUE)
    assert refused.value.extra["reason"] == "limit_exceeded"
    assert len(world.pages) == 2 and sum(page.rows for page in world.pages) <= 2 * 101
    assert len(set(resolved)) <= 2 * 101


async def test_the_item_namespace_widens_linked_to_alone(world: FilterWorld) -> None:
    world.reach.add("side")
    world.beyond.add("side")  # read by name, out of the search's fan-out
    world.doc(ISSUE)
    world.doc(FIX, ns="side")
    world.doc("docs/plan.md", ns="side")
    world.link(FIX, FIX, ISSUE, ns="side", relation="fixes")
    world.link(FIX, FIX, "docs/plan.md", ns="side", relation="mentions")

    # the fix in `side` counts for neither not_linked search
    both = await search(linked_to={"address": FIX, "namespace": "side"}, not_linked=NO_FIX)
    assert both == LinkFilterTerms((("side", "docs/plan.md"),), ())
    assert await unlinked() == ()


async def test_a_link_a_downgraded_extractor_asserts_is_no_strong_link(world: FilterWorld) -> None:
    """Fails when a filter of strong links counts a link of an extractor version the
    scope does not let serve strong links, or leaves out one it does: the version's link
    is strong while the scope's serving state names it (`StrongOnly`), and a lead once
    every extractor is downgraded. The scope asks for that state for its owner namespaces."""
    world.doc(ISSUE)
    world.doc(FIX)
    world.link(FIX, FIX, ISSUE, relation="fixes", asserter="extractor:issue-refs@1")
    world.downgraded = StrongOnly(frozenset({("pub", "extractor:issue-refs@1")}))

    assert await linked(address=ISSUE) == (("pub", FIX),)
    assert await unlinked() == (("pub", ISSUE),)
    assert world.downgrade_reads and all(read == ["pub"] for read in world.downgrade_reads)

    world.downgraded = EVERY_EXTRACTOR
    assert await linked(address=ISSUE) == ()
    assert await unlinked() == ()
    assert await linked(address=ISSUE, authority="all") == (("pub", FIX),)
    assert await unlinked(not_linked={**NO_FIX, "authority": "all"}) == (("pub", ISSUE),)


# --- not_linked -------------------------------------------------------------------------


async def test_not_linked_reads_the_candidates_the_search_keeps(world: FilterWorld) -> None:
    world.doc(FIX)
    world.doc("issues/1.md", tags=("source:tracker", "state:closed"))  # closed, fixed
    world.doc("issues/2.md", tags=("source:tracker", "state:closed"))  # closed, no fix
    world.doc("issues/3.md", tags=("source:tracker", "state:open"))  # open, fixed
    world.doc("docs/x.md", tags=("state:closed",))  # no tracker issue, fixed
    for target in ("issues/1.md", "issues/3.md", "docs/x.md"):
        world.link(FIX, FIX, target, relation="fixes")
    tracker = SourceSelection(
        sources=(), homes=(("pub", "source:tracker"),), namespaces=frozenset({"pub"})
    )

    got = await search(selection=tracker, tags=["state:closed"], not_linked=NO_FIX)

    assert got == LinkFilterTerms(None, (("pub", "issues/1.md"),))
    [(candidates, after, n)] = world.candidate_reads
    assert candidates == CandidateFilter(
        namespaces=("pub",),
        source_homes=(("pub", "source:tracker"),),
        tags=TagFilter(("state:closed",), "exact_any"),
    )
    assert (after, n) == (("", ""), WITNESS_CANDIDATES)
    # the inverse spelling read from the other side leaves out the same documents
    assert await unlinked(
        selection=tracker,
        tags=["state:closed"],
        not_linked={"relations": ["fixed_by"], "direction": "out"},
    ) == (("pub", "issues/1.md"),)


async def test_a_fix_the_reader_cannot_read_is_no_fix(world: FilterWorld) -> None:
    world.doc(ISSUE)
    world.doc(FIX, ns="restricted")
    world.link(FIX, FIX, ISSUE, ns="restricted", relation="fixes")

    assert await unlinked() == ()
    assert await linked(address=ISSUE) == ()
    world.reach.add("restricted")
    assert await unlinked() == (("pub", ISSUE),)
    assert await linked(address=ISSUE) == (("restricted", FIX),)


SHADOW = "pub~derived"
LABELLED, HIDDEN_DOC, NOTE = "docs/x.md", "docs/h.md", "docs/n.md"
OPEN, HIDDEN = 7, 8  # the reader may read the first label set, not the second
EVERY_FIX = {"relations": ["fixes"], "direction": "both"}


async def test_labelled_documents_count_for_both_filters_under_the_reader_s_labels(
    world: FilterWorld,
) -> None:
    """Fails when a labelled document, which its target's shadow stores, is refused by
    reach on the shadow: no candidate it is, and no link it asserts, counts for either
    filter, so `not_linked` serves the documents it should leave out. A link that ends at
    or is asserted by a document of a set the reader lacks counts for neither filter, as a
    link that names nothing: `not_linked` keeps the document that holds it, and
    `linked_to` reaches nothing by it, so what either leaves out names no hidden document.
    A reader of that set counts it."""
    world.shadows[SHADOW] = (OPEN,)
    for uri in (ISSUE, FIX, NOTE):
        world.doc(uri)
    world.doc(LABELLED, ns=SHADOW, label_set_id=OPEN)
    world.doc(HIDDEN_DOC, ns=SHADOW, label_set_id=HIDDEN)
    world.link(LABELLED, LABELLED, ISSUE, ns=SHADOW, relation="fixes")
    world.link(FIX, FIX, HIDDEN_DOC, relation="fixes")
    world.link(HIDDEN_DOC, HIDDEN_DOC, NOTE, ns=SHADOW, relation="fixes")

    assert await unlinked(not_linked=EVERY_FIX) == (("pub", ISSUE), (SHADOW, LABELLED))
    assert await linked(address=ISSUE) == ((SHADOW, LABELLED),)
    assert await linked(address=LABELLED) == (("pub", ISSUE),)
    for unread in (FIX, NOTE, HIDDEN_DOC):
        assert await linked(address=unread) == ()
    world.shadows[SHADOW] = (OPEN, HIDDEN)
    assert await unlinked(not_linked=EVERY_FIX) == (
        ("pub", FIX),
        ("pub", NOTE),
        ("pub", ISSUE),
        (SHADOW, HIDDEN_DOC),
        (SHADOW, LABELLED),
    )
    assert await linked(address=FIX) == ((SHADOW, HIDDEN_DOC),)


async def test_linked_to_notes_the_labelled_rows_it_keeps_documents_by(
    world: FilterWorld,
) -> None:
    """Fails when `linked_to` notes no row it read on the run's record of the reader's
    reads: a search filtered by a labelled document's links keeps exactly the documents
    that document links, each noted by its own unlabelled row, so a write drawn from the
    search is stored with no label. The labelled document is noted with its set as the
    item read, and as the other end of a link to an item read; a document of a set the
    reader lacks is noted by neither."""
    world.shadows[SHADOW] = (OPEN,)
    for uri in (ISSUE, NOTE):
        world.doc(uri)
    world.doc(LABELLED, ns=SHADOW, label_set_id=OPEN)
    world.doc(HIDDEN_DOC, ns=SHADOW, label_set_id=HIDDEN)
    for target in (ISSUE, NOTE):
        world.link(LABELLED, LABELLED, target, ns=SHADOW, relation="fixes")
    world.link(HIDDEN_DOC, HIDDEN_DOC, ISSUE, ns=SHADOW, relation="fixes")

    with request_work.collect_served() as served:
        assert await linked(address=LABELLED) == (("pub", NOTE), ("pub", ISSUE))
    assert served.label_sets == {(SHADOW, OPEN)}
    with request_work.collect_served() as served:
        assert await linked(address=ISSUE) == ((SHADOW, LABELLED),)
    assert served.label_sets == {(SHADOW, OPEN)}


async def test_not_linked_notes_the_labelled_rows_a_candidate_is_left_out_by(
    world: FilterWorld,
) -> None:
    """Fails when `not_linked` notes no row behind a candidate it leaves out: the search
    leaves out an ordinary document on a labelled document's link to it, which tells the
    reader the labelled document holds that link, and a write drawn from the search is
    stored with no label. A candidate kept notes nothing, nor does a document of a set
    the reader lacks, whose link leaves nothing out."""
    world.shadows[SHADOW] = (OPEN,)
    for uri in (ISSUE, FIX, NOTE):
        world.doc(uri)
    world.doc(LABELLED, ns=SHADOW, label_set_id=OPEN)
    world.doc(HIDDEN_DOC, ns=SHADOW, label_set_id=HIDDEN)
    world.link(LABELLED, LABELLED, ISSUE, ns=SHADOW, relation="fixes")
    world.link(HIDDEN_DOC, HIDDEN_DOC, NOTE, ns=SHADOW, relation="fixes")

    with request_work.collect_served() as served:
        assert await unlinked() == (("pub", ISSUE),)
    assert served.label_sets == {(SHADOW, OPEN)}
    assert served.namespaces == {"pub"}


async def test_a_capped_shadow_s_documents_count_for_both_filters_by_their_entries(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A capped shadow, whose sets the loader did not all read, admits a row by the
    entries it carries, as its statements do. Fails when its link rows are not read, or
    a candidate's entries are not judged: `not_linked` keeps a labelled document whose
    link it never judged, and serves the document that link ends at."""
    entries = ("r1#0",)
    label = label_scope.label_identity(entries, 0)
    for uri in (ISSUE, NOTE):
        world.doc(uri)
    world.doc(LABELLED, ns=SHADOW, label_set_id=label, input_namespaces=entries)
    world.doc(HIDDEN_DOC, ns=SHADOW, label_set_id=label, input_namespaces=("r1#0", "r2#0"))
    world.link(LABELLED, LABELLED, ISSUE, ns=SHADOW, relation="fixes")
    world.link(HIDDEN_DOC, HIDDEN_DOC, NOTE, ns=SHADOW, relation="fixes")

    def capped(targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=tuple(sorted(set(targets or ()))),
            capped=frozenset({SHADOW}),
            org=ORG,
            admit=label_scope.AdmitContext(frozenset(entries)),
        )

    monkeypatch.setattr(world, "label_scope", capped)

    assert await unlinked(not_linked=EVERY_FIX) == (("pub", ISSUE), (SHADOW, LABELLED))
    assert await linked(address=ISSUE) == ((SHADOW, LABELLED),)
    assert await linked(address=NOTE) == ()


def _capped_to(entries: tuple[str, ...]) -> Any:
    """A label scope loader whose SHADOW is capped: the loader read none of its sets, and
    its rows are judged by the entries they carry, of which the request holds `entries`."""

    def capped(targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=tuple(sorted(set(targets or ()))),
            capped=frozenset({SHADOW}),
            org=ORG,
            admit=label_scope.AdmitContext(frozenset(entries)),
        )

    return capped


@pytest.mark.parametrize("shadow", ["read", "capped"])
async def test_a_later_page_judges_a_labelled_document_s_links_as_the_search_did(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch, shadow: str
) -> None:
    """A later page names a labelled document by the shadow that stores it and reads the
    links of its own documents alone (`among`). Fails when that read judges the shadow's
    heads otherwise than the search did: a holder's page keeps the labelled document
    that holds a link the filter leaves out, or serves the document it links to; a capped
    shadow's head read that selects no `input_namespaces` judges no row of it. Once the
    reader lost the set, the labelled document holds nothing and its link counts for
    nothing, and the page leaves out what, and reads what, a page whose labelled
    document is gone does."""
    entries = ("r1#0",)
    label = label_scope.label_identity(entries, 0) if shadow == "capped" else OPEN
    for uri in (ISSUE, NOTE):
        world.doc(uri)
    world.doc(LABELLED, ns=SHADOW, label_set_id=label, input_namespaces=entries)
    world.doc(HIDDEN_DOC, ns=SHADOW, label_set_id=HIDDEN, input_namespaces=("r1#0", "r2#0"))
    world.link(LABELLED, LABELLED, ISSUE, ns=SHADOW, relation="fixes")
    world.link(HIDDEN_DOC, HIDDEN_DOC, NOTE, ns=SHADOW, relation="fixes")
    if shadow == "capped":
        monkeypatch.setattr(world, "label_scope", _capped_to(entries))
    else:
        world.shadows[SHADOW] = (OPEN,)
    page = {("pub", ISSUE), ("pub", NOTE), (SHADOW, LABELLED), (SHADOW, HIDDEN_DOC)}
    inp = KnowledgeSearchInput(
        org=ORG, namespace="pub", query="release notes", not_linked=EVERY_FIX
    )

    fresh = await unlinked(not_linked=EVERY_FIX)
    assert fresh == (("pub", ISSUE), (SHADOW, LABELLED))
    with request_work.collect_served() as served:
        later = await compile_link_filters(inp, ["pub"], None, among=page)
    assert later == LinkFilterTerms(None, fresh)
    assert served.label_sets == {(SHADOW, label)}

    # The reader lost the set: the page answers, notes and reads as one whose labelled
    # document is gone.
    if shadow == "capped":
        monkeypatch.setattr(world, "label_scope", _capped_to(()))
    else:
        world.shadows[SHADOW] = ()

    async def lost_page() -> tuple[LinkFilterTerms, set[Any], list[Any], list[Any]]:
        world.head_reads.clear()
        world.pages.clear()
        with request_work.collect_served() as noted:
            terms = await compile_link_filters(inp, ["pub"], None, among=page)
        reads = [(p.keys, p.per_end) for p in world.pages]
        return terms, set(noted.label_sets), list(world.head_reads), reads

    hidden = await lost_page()
    del world.heads[SHADOW, LABELLED]
    gone = await lost_page()
    assert hidden == gone
    assert hidden[0] == LinkFilterTerms(None, ())


async def test_a_link_counts_while_the_reader_reads_its_asserter(world: FilterWorld) -> None:
    for uri in (ISSUE, FIX, "docs/triage.md"):
        world.doc(uri)
    world.link("docs/triage.md", FIX, ISSUE, relation="fixes")

    assert await unlinked() == (("pub", ISSUE),)
    world.withheld.add(("pub", "docs/triage.md"))  # its asserter leaves the reader's reach
    assert await unlinked() == ()
    assert await linked(address=ISSUE) == ()


async def test_a_link_at_an_alias_of_the_candidate_counts(world: FilterWorld) -> None:
    world.doc(ISSUE)
    world.doc(FIX)
    world.alias("kb/issue-1", ISSUE, reason="lookup_form")
    world.link(FIX, FIX, "kb/issue-1", relation="fixes")

    assert await unlinked() == (("pub", ISSUE),)
    assert await linked(address=ISSUE) == (("pub", FIX),)


async def test_copies_of_one_address_are_each_left_out(world: FilterWorld) -> None:
    copy = f"drive/notes#{SID}"
    world.mirror_sources[("acl-1", SID)] = "pub"
    world.doc(copy, ns="acl-1", tags=(f"source-id:{SID}",))
    world.admitted.add(("acl-1", copy))
    world.doc("drive/notes")
    world.doc(FIX)
    world.link(FIX, FIX, "drive/notes", relation="fixes")

    assert await unlinked() == (("acl-1", copy), ("pub", "drive/notes"))


async def test_a_candidate_search_and_listing_do_not_show_its_reader_is_no_holder(
    world: FilterWorld,
) -> None:
    """A mirrored candidate of `not_linked` is a copy the filter draws, not one its caller
    names: where a fix names the address of an ordinary document and of a mirrored copy
    that search and listing do not show the reader, the document alone is a holder."""
    copy = f"drive/notes#{SID}"
    world.mirror_sources[("acl-1", SID)] = "pub"
    world.doc(copy, ns="acl-1", tags=(f"source-id:{SID}",))
    world.admitted.add(("acl-1", copy))
    world.unlisted.add(("acl-1", copy))
    world.doc("drive/notes")
    world.doc(FIX)
    world.link(FIX, FIX, "drive/notes", relation="fixes")

    assert await unlinked() == (("pub", "drive/notes"),)


async def test_a_copy_the_request_withholds_is_no_candidate(world: FilterWorld) -> None:
    copy = assigned_uri(SID, "doc-1")
    world.doc(copy)
    world.doc(FIX)
    world.link(FIX, FIX, copy, relation="fixes")

    assert await unlinked() == (("pub", copy),)
    world.held = Withheld(pairs=frozenset({("pub", SID)}))  # its source is past the bound
    assert await unlinked() == ()
    # Stamps unread now may be read by a leg later, which then serves the copy.
    world.held = Withheld(unread=frozenset({"pub"}))
    assert await unlinked() == (("pub", copy),)


async def test_a_finding_whose_records_cannot_be_read_holds_no_link_and_says_so(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `not_linked` leaves out a document whose one link of its relations a
    finding owns while the finding records cannot be read, or answers without naming
    `knowledge: finding_records_unread` in `degraded`."""
    stored = Records()
    monkeypatch.setattr(records, "target_records", stored.target_records)
    monkeypatch.setattr(records, "schema_row", stored.schema_row)
    monkeypatch.setattr(findings, "request_narrowed", lambda: False)
    finding = stored.put("pub", "k1", {"item": ISSUE, "summary": "the fix"})
    world.doc(ISSUE)
    world.link(finding, finding, ISSUE, relation="fixes")

    assert await unlinked() == (("pub", ISSUE),)
    stored.fail = True
    with degradations.scoped():
        assert await unlinked() == ()
        notes = degradations.current()
    assert "knowledge: finding_records_unread (ConnectionError)" in notes, notes


DECIDED_OUT = {"relations": ["decided_in"], "direction": "out"}


async def test_a_link_to_a_decision_counts_only_where_the_decision_resolves(
    world: FilterWorld,
) -> None:
    """Fails when a filter counts a `decided_in` link to a decision the reader is not
    shown: one that resolves to nothing, or one stored in a namespace the reader does not
    read."""
    shown, absent = decision_address("pub", "db-choice"), decision_address("pub", "cache")
    hidden = decision_address("restricted", "db-choice")
    world.decisions[shown] = ("pub", "Use the column store")
    world.decisions[hidden] = ("restricted", "Use the column store")
    for uri in (ISSUE, FIX, "docs/note.md"):
        world.doc(uri)
    world.link(shown, ISSUE, shown, relation="decided_in", asserter=LINEAGE_ASSERTER)
    world.link(absent, FIX, absent, relation="decided_in", asserter=LINEAGE_ASSERTER)
    world.link(hidden, "docs/note.md", hidden, ns="restricted", relation="decided_in",
               asserter=LINEAGE_ASSERTER)  # fmt: skip

    assert await unlinked(not_linked=DECIDED_OUT) == (("pub", ISSUE),)
    assert await linked(address=ISSUE, **DECIDED_OUT) == (("pub", shown),)
    for uri in (FIX, "docs/note.md"):
        assert await linked(address=uri, **DECIDED_OUT) == ()


async def test_a_link_to_a_decision_counts_nowhere_while_the_decisions_are_unread(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over the decision resolver itself, its reads stood in: fails when a filter counts a
    link with a decision at an end while the decisions cannot be read, or answers without
    naming `knowledge: decisions_unread` in `degraded`."""

    async def unread(*args: Any) -> list[Any]:
        raise ConnectionError("decision store down")

    async def no_heads(idents: Any) -> dict[Any, Any]:
        return {}

    async def no_versions(*args: Any) -> list[Any]:
        return []

    monkeypatch.setattr(item_links_read.decision_ends, "resolve", RESOLVE_DECISIONS)
    monkeypatch.setattr(decision_ends, "active_decision_records", unread)
    monkeypatch.setattr(decision_ends, "guidance_heads", no_heads)
    monkeypatch.setattr(decision_ends, "decision_record_versions", no_versions)
    monkeypatch.setattr(decision_ends, "request_narrowed", lambda: False)
    decision = decision_address("pub", "db-choice")
    world.doc(ISSUE)
    world.link(decision, ISSUE, decision, relation="decided_in", asserter=LINEAGE_ASSERTER)

    with degradations.scoped():
        assert await unlinked(not_linked=DECIDED_OUT) == ()
        assert await linked(address=ISSUE, **DECIDED_OUT) == ()
        notes = degradations.current()
    assert "knowledge: decisions_unread (ConnectionError)" in notes, notes


# A per-item decision of `pub`, stored in its mirror, and the item of the mirror it governs
# from, whose list admits the reader.
PER_ITEM_MIRROR = "acl-00112233445566778899aabb"
GOVERNING = "chat://acme/general/1700000000.000100#source-1"
REFERENCES_OUT = {"relations": ["references"], "direction": "out"}


async def test_both_filters_note_the_item_a_per_item_decision_they_count_governs_from(
    world: FilterWorld,
) -> None:
    """Fails when `linked_to` keeps a document on its link to a per-item decision, or
    `not_linked` leaves one out on it, without noting the item the decision governs from
    as an item read: the check that admitted the decision notes nothing, so the filter's
    own note is the only one, and without it a write drawn from the search reaches people
    the item's list does not admit."""
    stored = decision_address(PER_ITEM_MIRROR, "db-choice")
    world.per_item[stored] = DecisionEnd(
        PER_ITEM_MIRROR,
        "Use the column store",
        "derived",
        shown="pub",
        shown_address=decision_address("pub", "db-choice"),
        access="per_item",
        item=GOVERNING,
    )
    for uri in (ISSUE, FIX):
        world.doc(uri)
    world.link(ISSUE, ISSUE, stored)

    with request_work.collect_served() as served:
        # the item a filter keeps, where it is stored
        assert await linked(address=ISSUE, **REFERENCES_OUT) == ((PER_ITEM_MIRROR, stored),)
    assert served.items == {ItemRef(PER_ITEM_MIRROR, GOVERNING)}
    with request_work.collect_served() as served:
        assert await unlinked(not_linked=REFERENCES_OUT) == (("pub", ISSUE),)
    assert served.items == {ItemRef(PER_ITEM_MIRROR, GOVERNING)}


async def test_a_busy_candidate_is_read_to_its_first_link(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 10)
    world.doc(ISSUE)
    for i in range(50):
        world.doc(f"changes/{i:02d}.md")
        world.link(f"changes/{i:02d}.md", f"changes/{i:02d}.md", ISSUE, relation="fixes")

    assert await unlinked() == (("pub", ISSUE),)
    assert [(page.per_end, page.rows) for page in world.pages] == [(11, 11)]


async def test_a_candidate_is_read_past_links_the_reader_cannot_read(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 10)
    world.doc(ISSUE)
    # The fix whose 40 assertions the reader cannot read comes first in key order.
    hidden, shown = sorted(("changes/1.md", "changes/2.md"), key=lambda a: key(ORG, a))
    world.doc(hidden)
    world.doc(shown)
    for i in range(40):
        world.doc(f"notes/{i:02d}.md")
        world.withheld.add(("pub", f"notes/{i:02d}.md"))
        world.link(f"notes/{i:02d}.md", hidden, ISSUE, relation="fixes")

    assert await unlinked() == ()
    world.pages.clear()
    world.link(shown, shown, ISSUE, relation="fixes")
    assert await unlinked() == (("pub", ISSUE),)
    # 11 rows a page, each past the last row the one before read
    assert 1 < len(world.pages) <= math.ceil(41 / 11) + 1
    assert all(isinstance(p, RowPosition) for page in world.pages[1:] for p in page.after.values())


async def test_more_candidates_holding_a_link_than_the_node_cap_refuse(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 100)
    world.doc(FIX)
    for i in range(150):
        world.doc(f"issues/{i:03d}.md", tags=("state:closed",) if i < 60 else ())
        world.link(FIX, FIX, f"issues/{i:03d}.md", relation="fixes")

    with pytest.raises(ValidationError) as refused:
        await unlinked()
    assert refused.value.extra == {
        "reason": "limit_exceeded",
        "field": "not_linked",
        "setting": "knowledge_links_traverse_max_nodes",
        "limit": 100,
    }
    assert NARROW in str(refused.value)

    assert len(await unlinked(tags=["state:closed"])) == 60
    # links asserted by an item the reader cannot read hold no candidate
    world.withheld.add(("pub", FIX))
    world.doc("changes/8.md")
    for i in range(10):
        world.link("changes/8.md", "changes/8.md", f"issues/{i:03d}.md", relation="fixes")
    assert len(await unlinked()) == 10


async def test_a_later_page_reads_the_links_of_its_own_documents_alone(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 100)
    world.doc(FIX)
    issues = [f"issues/{i:03d}.md" for i in range(102)]
    for uri in issues:
        world.doc(uri)
    for uri in issues[:101]:
        world.link(FIX, FIX, uri, relation="fixes")
    with pytest.raises(ValidationError):
        await unlinked()  # a search: 101 holders pass the node cap
    world.candidate_reads.clear()

    # A page its first answer kept under the bounds is refused by none.
    page = {("pub", uri) for uri in issues}
    inp = KnowledgeSearchInput(org=ORG, namespace="pub", query="release notes", not_linked=NO_FIX)
    got = await compile_link_filters(inp, ["pub"], None, among=page)
    assert got == LinkFilterTerms(None, tuple(("pub", uri) for uri in issues[:101]))
    assert world.candidate_reads == []


async def test_candidates_are_read_a_page_at_a_time(world: FilterWorld) -> None:
    uris = [f"docs/{i:04d}.md" for i in range(2_500)]
    for uri in uris:
        world.doc(uri)
    world.doc(FIX, ns="team")
    world.reach.add("team")
    world.link(FIX, FIX, uris[2_400], ns="team", relation="fixes")

    assert await unlinked() == (("pub", uris[2_400]),)
    assert [after for _, after, _ in world.candidate_reads] == [
        ("", ""),
        ("pub", uris[999]),
        ("pub", uris[1_999]),
    ]


@pytest.mark.parametrize("extra, refused", [(0, False), (1, True)])
async def test_one_filter_reads_a_bounded_number_of_candidates(
    world: FilterWorld, extra: int, refused: bool
) -> None:
    bound = WITNESS_PAGES_MAX * WITNESS_CANDIDATES
    for i in range(bound + extra):
        world.doc(f"docs/{i:05d}.md")
    world.reach.add("team")
    world.doc(FIX, ns="team")
    world.link(FIX, FIX, "docs/00000.md", ns="team", relation="fixes")

    if not refused:
        assert await unlinked() == (("pub", "docs/00000.md"),)
        return
    with pytest.raises(ValidationError) as e:
        await unlinked()
    assert e.value.extra == {"reason": "link_filter_candidates", "field": "not_linked"}
    assert f"{bound} candidate documents" in str(e.value) and NARROW in str(e.value)
    # every candidate is read before any link, the one past the bound by a page of one
    assert world.pages == []
    assert [n for _, _, n in world.candidate_reads] == [WITNESS_CANDIDATES] * 20 + [1]


async def test_a_search_called_directly_refuses_before_it_reads(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(WITNESS_PAGES_MAX * WITNESS_CANDIDATES + 1):
        world.doc(f"docs/{i:05d}.md")

    async def resolve_scope(input: KnowledgeSearchInput, **_: Any) -> SearchScope:
        return SearchScope(("pub",), ())

    monkeypatch.setattr(knowledge_search, "resolve_scope", resolve_scope)
    monkeypatch.setattr(knowledge_search, "_scoped_for_caller", lambda input: input)
    sent = KnowledgeSearchInput(org=ORG, namespace="pub", query="release notes", not_linked=NO_FIX)

    with pytest.raises(ValidationError) as refused:
        await knowledge_search.handle_knowledge_search(sent)
    assert refused.value.extra == {"reason": "link_filter_candidates", "field": "not_linked"}
    assert world.pages == []


# --- what not_linked counts and refuses for documents the request withholds ------------

OPS = "ops"
WIKI = "source:wiki"
_OPERATOR = AuthInfo(
    subject="sa:operator",
    org="operators",
    namespaces=("*",),
    roles=(Role.PLATFORM_ADMIN,),
    is_service_account=True,
)
# The reader's check of the rows a read found, before a world stands in for it.
_READABLE_ROWS = link_targets.readable_rows


@dataclass(frozen=True)
class Counted:
    """What one `not_linked` filter leaves: its answer, the request's `Server-Timing` and
    ledger row figures, and the namespaces whose withheld copies the check read."""

    answer: tuple[tuple[str, str], ...]
    timing: str
    ledger: dict[str, str]
    withheld_reads: list[str]


def _counted(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Awaitable[Counted]]:
    """`not_linked` of NO_FIX over `pub` and OPS by an operator whom platform grants
    admit on both, or with `among` a later page's over the documents it serves again, and
    what it leaves. Each read notes one statement of the request: a candidate page (a row
    read for each candidate it returns), a head read, an alias read, the gate's check
    (`check_authorized`) and the read of a namespace's withheld copies, which leaves out
    the documents of `world.withheld`."""
    world.reach.add(OPS)
    reads: list[str] = []

    def statement(rows: int = 1) -> None:
        request_work.note_ch_summary(
            {"read_rows": rows, "read_bytes": 4096 * rows, "elapsed_ns": 10**6}
        )

    async def claims(auth: Any, role: Role, org: str, namespace: str, **_: Any) -> bool:
        statement()
        return True

    async def served(org: str, namespace: str, uris: Any, **_: Any) -> list[str]:
        statement()
        reads.append(namespace)
        return [u for u in uris if (namespace, u) not in world.withheld]

    candidates, aliases, heads = (
        world.witness_candidates,
        world.owned_alias_addresses,
        world.head_columns,
    )

    async def witness_candidates(org: str, f: CandidateFilter, **kw: Any) -> list[dict[str, Any]]:
        rows = await candidates(org, f, **kw)
        statement(len(rows))
        return rows

    async def owned_alias_addresses(org: str, owners: Any, **kw: Any) -> Any:
        statement()
        return await aliases(org, owners, **kw)

    async def head_columns(org: str, namespace: str, uris: Any, columns: Any, **kw: Any) -> Any:
        statement()
        return await heads(org, namespace, uris, columns, **kw)

    monkeypatch.setattr(link_targets, "readable_rows", _READABLE_ROWS)
    monkeypatch.setattr(authz, "_check_authorized_claims", claims)
    monkeypatch.setattr(copy_freshness, "served", served)
    monkeypatch.setattr(link_store, "witness_candidates", witness_candidates)
    monkeypatch.setattr(link_store, "owned_alias_addresses", owned_alias_addresses)
    monkeypatch.setattr(document_store, "head_columns", head_columns)

    async def run(among: Collection[tuple[str, str]] | None = None) -> Counted:
        reads.clear()
        with acting_as(_OPERATOR), request_work.http_owner({}):
            bag = request_work.begin()
            if among is None:
                answer = await unlinked(namespaces=("pub", OPS))
            else:
                inp = KnowledgeSearchInput(
                    org=ORG,
                    namespace="pub",
                    query="release notes",
                    not_linked=NotLinked.model_validate(NO_FIX),
                )
                terms = await compile_link_filters(inp, ["pub", OPS], None, among=among)
                answer = terms.unlinked
            return Counted(
                answer,
                server_timing_header(9, 8, narrowed=False),
                request_work_columns(bag),
                sorted(set(reads)),
            )

    return run


def _withholding(world: FilterWorld, kind: str, ns: str) -> tuple[str, tuple[str, ...]]:
    """The address and tags of a document of `ns` the request withholds, `world.held` set
    to withhold it: a copy where the stamps could not be read, or a document of a native
    source withheld there."""
    if kind == "unread":
        world.held = Withheld(unread=frozenset({ns}))
        return assigned_uri(SID, "doc-1"), ()
    world.held = Withheld(org=ORG, tagged=frozenset({(ns, WIKI)}))
    return "wiki/b.md", (WIKI,)


@pytest.mark.parametrize("kind", ["unread", "native"])
async def test_a_candidate_the_request_withholds_counts_in_no_figure(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Fails when a document of OPS the request withholds moves the request's
    `Server-Timing` or ledger row, which a world without it leaves alone. A copy whose
    stamps could not be read stays a candidate: its row would count in the candidate read,
    and its check alone would run the gate's check of OPS and the read of OPS's withheld
    copies as counted statements; the check still runs. A document of a native source
    withheld there is no candidate, and nothing checks it. The answer is the same."""
    run = _counted(world, monkeypatch)
    world.doc(ISSUE)
    world.doc(FIX)
    world.link(FIX, FIX, ISSUE, relation="fixes")
    uri, tags = _withholding(world, kind, OPS)
    without = await run()
    world.doc(uri, ns=OPS, tags=tags)
    world.withheld.add((OPS, uri))

    got = await run()

    assert got.answer == without.answer == (("pub", ISSUE),)
    checked = [OPS, "pub"] if kind == "unread" else ["pub"]
    assert got.withheld_reads == checked and without.withheld_reads == ["pub"]
    assert (got.timing, got.ledger) == (without.timing, without.ledger)


async def test_the_links_of_the_candidates_kept_are_read_by_pages_of_those_kept(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a candidate the request withholds moves where the candidates kept are
    cut into pages for their links: with pages of two, `a.md` and `z.md` fill one page
    alone, and with a copy between them whose stamps could not be read two. Their links
    read page by page would send an alias read for each, one more than a world without
    the copy sends."""
    monkeypatch.setattr(link_filters, "WITNESS_CANDIDATES", 2)
    run = _counted(world, monkeypatch)
    for uri in ("a.md", "z.md"):
        world.doc(uri)
    _fix_in_team(world, "a.md")
    world.held = Withheld(unread=frozenset({"pub"}))
    without = await run()
    copy = assigned_uri(SID, "doc-1")
    assert "a.md" < copy < "z.md"
    world.doc(copy)
    world.withheld.add(("pub", copy))

    got = await run()

    assert got.answer == without.answer == (("pub", "a.md"),)
    assert (got.timing, got.ledger) == (without.timing, without.ledger)


@pytest.mark.parametrize("native", ["tagged", "unread_native"])
async def test_a_document_a_native_withhold_leaves_out_counts_toward_no_bound(
    world: FilterWorld, bound_of_20: None, native: str
) -> None:
    """Fails when the candidate bound counts a document a native withhold leaves out: one
    of a source withheld, past its deletion clock or an acknowledgement deadline, or one
    with a `source:` tag where the withhold cards could not be read. Twenty documents the
    reader reads under `docs/` fill the bound, and one such document among them would
    refuse the search where a world without it answers, telling the caller that a
    document it cannot read stands under the prefix."""
    for i in range(20):
        world.doc(f"docs/{i:02d}.md")
    _fix_in_team(world, "docs/00.md")
    world.held = (
        Withheld(org=ORG, tagged=frozenset({("pub", WIKI)}))
        if native == "tagged"
        else Withheld(org=ORG, unread_native=frozenset({"pub"}))
    )

    async def outcome() -> Any:
        try:
            return await unlinked(uri_prefix=["docs/"])
        except ValidationError as refused:
            return refused.extra

    without = await outcome()
    world.doc("docs/05-wiki.md", tags=(WIKI,))
    world.withheld.add(("pub", "docs/05-wiki.md"))

    got = await outcome()

    assert got == without == (("pub", "docs/00.md"),)


async def test_a_document_a_native_withhold_leaves_out_runs_no_check_that_marks_the_answer(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a document a native withhold leaves out is checked as a candidate: OPS
    holds only such a document, so its check alone reads the tags of OPS's documents
    (`copy_freshness.kept`), and a tags read that fails names
    `knowledge: source_withhold_unread` in `degraded`, which a world without that document
    never names."""
    world.reach.add(OPS)
    world.doc(ISSUE)
    world.doc(FIX)
    world.link(FIX, FIX, ISSUE, relation="fixes")
    world.held = Withheld(org=ORG, tagged=frozenset({(OPS, WIKI)}))

    async def claims(auth: Any, role: Role, org: str, namespace: str, **_: Any) -> bool:
        return True

    async def withheld_for(org: str, pairs: Any, **_: Any) -> Withheld:
        return world.held

    async def tags_of(org: str, namespace: str, uris: Any, **_: Any) -> Any:
        raise ConnectionError("tags unread")

    monkeypatch.setattr(link_targets, "readable_rows", _READABLE_ROWS)
    monkeypatch.setattr(authz, "_check_authorized_claims", claims)
    monkeypatch.setattr(copy_freshness, "withheld_for", withheld_for)
    monkeypatch.setattr(document_store, "tags_of", tags_of)

    async def run() -> tuple[tuple[tuple[str, str], ...], list[str]]:
        with acting_as(_OPERATOR), request_work.http_owner({}), degradations.scoped():
            request_work.begin()
            return await unlinked(namespaces=("pub", OPS)), degradations.current()

    without = await run()
    world.doc("wiki/b.md", ns=OPS, tags=(WIKI,))

    got = await run()

    assert got == without == ((("pub", ISSUE),), [])


@pytest.mark.parametrize("since", ["withheld", "label_lost"])
async def test_a_later_page_counts_no_check_of_a_document_the_reader_lost_since(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch, since: str
) -> None:
    """A later page checks the documents it serves again uncounted. Fails when that check
    counts in the request: a copy of OPS the first page served, which the request
    withholds now, would run the gate's check of OPS and the read of OPS's withheld copies
    as counted statements, which a page whose copy is gone since leaves alone. A document
    whose label set the reader lost since is dropped by the label scope before any check,
    and leaves what a gone one leaves too. The answer is the same."""
    run = _counted(world, monkeypatch)
    world.doc(ISSUE)
    world.doc(FIX)
    world.link(FIX, FIX, ISSUE, relation="fixes")
    if since == "withheld":
        lost = (OPS, assigned_uri(SID, "doc-1"))
        world.withheld.add(lost)
    else:
        lost = (f"{OPS}~derived", LABELLED)
    world.doc(lost[1], ns=lost[0], label_set_id=HIDDEN if since == "label_lost" else 0)
    page = {("pub", ISSUE), ("pub", FIX), lost}

    got = await run(among=page)
    del world.heads[lost]
    gone = await run(among=page)

    assert got.answer == gone.answer == (("pub", ISSUE),)
    checked = [OPS, "pub"] if since == "withheld" else ["pub"]
    assert got.withheld_reads == checked and gone.withheld_reads == ["pub"]
    assert (got.timing, got.ledger) == (gone.timing, gone.ledger)


# --- not_linked over a mirror's copies ---------------------------------------------------

MIRROR = "acl-1"
ONE = "doc://made-up/one"
TWO = "doc://made-up/two"
REFUSED = {"reason": "link_filter_candidates", "field": "not_linked"}


@pytest.fixture
def bound_of_20(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two pages of ten candidates: the reads take both numbers at call time."""
    monkeypatch.setattr(link_filters, "WITNESS_CANDIDATES", 10)
    monkeypatch.setattr(link_filters, "WITNESS_PAGES_MAX", 2)


def _mirrored(
    world: FilterWorld, address: str, *, readable: bool = True, shown: bool = True
) -> tuple[str, str]:
    """Store the copy of the mirrored source's document at `address`, of the source
    registered on `pub`: one its list admits the reader to unless not `readable`, and
    that search and listing show the reader unless not `shown`."""
    world.mirror_sources[(MIRROR, SID)] = "pub"
    at = (MIRROR, f"{address}#{SID}")
    world.doc(at[1], ns=MIRROR, tags=(f"source-id:{SID}",))
    if readable:
        world.admitted.add(at)
    if not shown:
        world.unlisted.add(at)
    return at


def _fix_in_team(world: FilterWorld, *fixed: str) -> None:
    """A fix the reader reads, outside the namespace searched, that names each of
    `fixed`."""
    world.reach.add("team")
    world.doc(FIX, ns="team")
    for address in fixed:
        world.link(FIX, FIX, address, ns="team", relation="fixes")


def _reads(world: FilterWorld) -> list[tuple[str, ...]]:
    return [f.namespaces for f, _, _ in world.candidate_reads]


def _runs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[bool, bool, float]]:
    """Stop a search of `pub` where its run starts: the list takes, for each run, whether
    its plan is failed, whether it is unread, and how long its asks have waited."""
    seen: list[tuple[bool, bool, float]] = []

    async def resolve_scope(input: KnowledgeSearchInput, **_: Any) -> SearchScope:
        return SearchScope(("pub",), ())

    async def run(request: SearchRequest, plan: ReadPlan) -> None:
        seen.append((plan.failed, plan.unread, plan._asked_s))

    monkeypatch.setattr(knowledge_search, "resolve_scope", resolve_scope)
    monkeypatch.setattr(knowledge_search, "_scoped_for_caller", lambda input: input)
    monkeypatch.setattr(knowledge_search, "_run_search", run)
    return seen


async def _resolved(**kw: Any) -> SearchRequest:
    """The request of a search of `pub`, its link filters compiled."""
    sent = KnowledgeSearchInput(org=ORG, namespace="pub", query="release notes", **kw)
    return await knowledge_search.resolve_search(sent)


@pytest.mark.parametrize("kind", ["absent", "deleted", "not_readable", "not_shown"])
async def test_a_mirrored_copy_is_a_candidate_only_where_its_reader_is_shown_it(
    world: FilterWorld, bound_of_20: None, kind: str
) -> None:
    """Fails when the candidate bound counts a mirrored copy its reader is not shown: with
    as many documents as the bound holds, a copy that is absent, deleted, not readable, or
    readable and not shown answers the same lists, and no source is asked about it."""
    world.mirror_sources[(MIRROR, SID)] = "pub"
    for i in range(20):
        world.doc(f"docs/{i:02d}.md")
    _fix_in_team(world, "docs/07.md")
    if kind != "absent":
        at = _mirrored(world, ONE, readable=kind != "not_readable", shown=kind != "not_shown")
        world.heads[at].deleted = kind == "deleted"

    got = await search(not_linked=NO_FIX, uri_prefix=["docs/", ONE])

    assert got == LinkFilterTerms(None, (("pub", "docs/07.md"),))
    assert world.confirmed == []


async def test_candidates_the_reader_is_shown_past_the_bound_refuse_at_the_first_past_it(
    world: FilterWorld, bound_of_20: None
) -> None:
    """Fails when a mirror is read on past the first copy kept past the bound: 12 documents
    leave room for 8 copies, and the ninth copy the reader is shown, on the mirror's first
    page, refuses before any link is read."""
    for i in range(12):
        world.doc(f"docs/{i:02d}.md")
    for i in range(30):
        # the first page: a copy not readable, then nine shown; no later copy is shown
        _mirrored(world, f"drive/{i:02d}", readable=i != 0, shown=i < 10)

    with pytest.raises(ValidationError) as refused:
        await unlinked()

    assert refused.value.extra == REFUSED
    assert str(refused.value) == (
        "not_linked: the search has more than 20 candidate documents, more than one filter "
        "reads; narrow it by kinds, sources, tags, uri_prefix or dates"
    )
    assert world.pages == []
    assert _reads(world) == [("pub",), ("pub",), (MIRROR,)]


@pytest.mark.parametrize("state", ["unread", "failed"])
async def test_a_plan_that_cannot_be_read_is_shown_no_mirrored_candidate(
    world: FilterWorld, bound_of_20: None, state: str
) -> None:
    """Fails when a mirror is read, or its copies counted, for a reader whose plan failed
    or could not be read: the filter answers from the documents of the namespaces
    searched alone."""
    world.plan_state = state
    for i in range(5):
        world.doc(f"docs/{i}.md")
    _fix_in_team(world, "docs/3.md")
    for i in range(30):
        _mirrored(world, f"drive/{i:02d}")

    assert await unlinked() == (("pub", "docs/3.md"),)
    assert _reads(world) == [("pub",)]


async def test_a_check_that_fails_ends_the_mirror_read_and_holds_no_copy(
    world: FilterWorld, bound_of_20: None
) -> None:
    """Fails when a mirror read goes on past a check that failed its plan, or keeps a copy
    an earlier check of the read admitted: the copy that holds a fix is left out while the
    plan reads, and is no candidate once the second page's check fails."""
    world.doc(ISSUE)
    first, *_rest = [_mirrored(world, f"drive/{i:02d}", readable=i == 0) for i in range(25)]
    _fix_in_team(world, "drive/00")

    assert await unlinked() == (first,)
    assert _reads(world) == [("pub",), (MIRROR,), (MIRROR,), (MIRROR,)]

    world.candidate_reads.clear()
    world.checks, world.failing_check = 0, 2
    assert await unlinked() == ()
    assert _reads(world) == [("pub",), (MIRROR,), (MIRROR,)]


async def test_a_page_whose_check_fails_refuses_nothing_though_it_kept_copies_past_the_room(
    world: FilterWorld, bound_of_20: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the bound refuses over the copies of a page whose check failed the plan:
    16 documents leave room for 4 copies, the first check of the mirror's first page keeps
    5 and the second fails the plan, so no copy is a candidate and none is counted."""
    monkeypatch.setattr(item_links_read, "_CHECK_BATCH", 5)  # two checks a page of ten
    for i in range(16):
        world.doc(f"docs/{i:02d}.md")
    copies = [_mirrored(world, f"drive/{i:02d}") for i in range(10)]
    _fix_in_team(world, "docs/07.md", "drive/00")
    world.failing_check = 2

    assert await unlinked() == (("pub", "docs/07.md"),)
    assert world.confirmed == copies[:5]  # kept by the first check, before the plan failed
    assert _reads(world) == [("pub",), ("pub",), (MIRROR,)]


# The address of a copy that asserts a link from ISSUE to NOTES, and of the copy at NOTES.
ASSERTER = "drive/hidden"
NOTES = "drive/notes"


async def _kept_and_counted(
    **linked_to: Any,
) -> tuple[tuple[tuple[str, str], ...] | None, dict[str, int]]:
    """What `linked_to` keeps, and what its compile counts into the search's coverage."""
    with coverage_tally.collect() as tally:
        kept = await linked(**linked_to)
    return kept, dict(tally.counts())


@pytest.mark.parametrize("owner_read", [False, True])
async def test_no_copy_at_the_end_of_a_row_the_owner_check_drops_is_counted(
    world: FilterWorld, owner_read: bool
) -> None:
    """Fails when a `linked_to` search's coverage depends on a row the reader may not read:
    a copy the reader may not read asserts a link from the item to NOTES, and the search
    counts nothing whether or not a copy that no source answers for stands at NOTES, and
    asks the plan about no such copy. Where the reader reads the asserting copy, the copy
    at NOTES is confirmed and counted."""
    world.doc(ISSUE)
    owner = _mirrored(world, ASSERTER, readable=owner_read)
    world.link(owner[1], ISSUE, NOTES, ns=MIRROR)
    assert await _kept_and_counted(address=ISSUE) == ((), {})

    end = _mirrored(world, NOTES)
    world.unanswered.add(end)
    counted = {"recheck_unavailable": 1} if owner_read else {}
    assert await _kept_and_counted(address=ISSUE) == ((), counted)
    assert (end in world.confirmed) is owner_read


async def test_a_check_that_fails_at_the_end_of_a_dropped_row_fails_no_plan(
    world: FilterWorld,
) -> None:
    """Fails when the copy at the end of a row the owner check drops is checked: a check
    that cannot read it fails the plan the search's mirror reads follow, so the search
    would serve no mirrored copy where the same search with no copy there serves them.
    Where the reader reads the asserting copy, the failed check fails the plan."""
    world.doc(ISSUE)
    owner = _mirrored(world, ASSERTER, readable=False)
    world.link(owner[1], ISSUE, NOTES, ns=MIRROR)
    world.failing_copies.add((MIRROR, f"{NOTES}#{SID}"))
    assert [p.failed for p in (await search(linked_to={"address": ISSUE})).plans] == [False]

    _mirrored(world, NOTES)
    assert [p.failed for p in (await search(linked_to={"address": ISSUE})).plans] == [False]
    world.admitted.add(owner)
    assert [p.failed for p in (await search(linked_to={"address": ISSUE})).plans] == [True]


async def test_a_mirror_is_read_apart_under_its_sources_tags_and_the_readers_keys(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirror's copies are read with the documents of the namespaces searched,
    without the `source-id:` tags of the sources the plan binds there, or without the stored
    keys that may admit the reader and the tags of the observed sources it presents to;
    under the Postgres authority no key term is sent."""
    tag = f"source-id:{SID}"
    world.mirror_sources[(MIRROR, SID)] = "pub"
    # a source registered on a namespace the search does not read binds no mirror read
    world.mirror_sources[("acl-2", "22222222-2222-4222-8222-222222222222")] = "team"
    world.observed_tags = [tag]

    await unlinked(tags=["state:closed"])

    searched, mirror = (f for f, _, _ in world.candidate_reads)
    closed = TagFilter(("state:closed",), "exact_any")
    assert searched == CandidateFilter(namespaces=("pub",), tags=closed)
    assert mirror == CandidateFilter(
        namespaces=(MIRROR,),
        tags=closed,
        source_tags=(tag,),
        access_keys=("anyone",),
        observed_tags=(tag,),
    )

    monkeypatch.setattr(link_filters.pg, "enabled", lambda: True)
    await unlinked()
    assert world.candidate_reads[-1][0] == CandidateFilter(
        namespaces=(MIRROR,), source_tags=(tag,), access_keys=None, observed_tags=(tag,)
    )


async def test_an_observed_copy_that_holds_a_link_is_left_out_though_it_stores_no_key(
    world: FilterWorld,
) -> None:
    """Fails when a mirror read by the reader's keys skips the copies of the observed
    sources the reader presents to, whose lists store no key: the copy its presenter is
    shown that a fix reaches is read by its source's tag and left out, as the search legs
    read it; by keys alone no read keeps it."""
    copy = _mirrored(world, ONE)
    world.stored_keys[copy] = ()
    _fix_in_team(world, ONE)

    assert await unlinked() == ()
    world.observed_tags = [f"source-id:{SID}"]
    assert await unlinked() == (copy,)


async def test_the_read_of_mirrored_copies_is_private_work_and_the_read_of_the_namespaces_is_uncounted(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mirror's copies are read as private work, as a mirror leg of search reads them,
    and the documents of the namespaces searched uncounted in a request, as written
    outside one, where no caller's figures are kept. Fails when, outside a request,
    either read runs as the other does, or when, inside one, the read of the namespaces
    counts."""
    world.doc(ISSUE)
    _mirrored(world, "drive/notes")
    read = world.witness_candidates
    private: list[tuple[tuple[str, ...], bool]] = []

    async def witness_candidates(org: str, f: CandidateFilter, **kw: Any) -> list[dict[str, Any]]:
        private.append((f.source_tags, diagnostics.codes_only()))
        return await read(org, f, **kw)

    monkeypatch.setattr(link_filters.store, "witness_candidates", witness_candidates)

    await unlinked()
    outside = private[:]
    private.clear()
    with request_work.http_owner({}):
        request_work.begin()
        await unlinked()

    assert outside == [((), False), ((f"source-id:{SID}",), True)]
    assert private == [((), True), ((f"source-id:{SID}",), True)]


async def test_a_source_filter_that_keeps_no_mirrored_source_reads_no_mirror(
    world: FilterWorld,
) -> None:
    """Fails when a mirror is read, or named among the namespaces of the first read, for
    a source the search's source filter does not keep."""
    _mirrored(world, "drive/notes")
    world.doc(ISSUE, tags=("source:tracker",))
    tracker = SourceSelection(
        sources=(), homes=(("pub", "source:tracker"),), namespaces=frozenset({"pub"})
    )

    await search(selection=tracker, not_linked=NO_FIX)
    assert _reads(world) == [("pub",)]

    # the mirrored source, selected: its mirror is read
    world.candidate_reads.clear()
    home = (MIRROR, f"source-id:{SID}")
    plans = SourceSelection(sources=(), homes=(home,), namespaces=frozenset({"pub"}))
    await search(selection=plans, not_linked=NO_FIX)
    assert _reads(world) == [("pub",), (MIRROR,)]
    assert world.candidate_reads[-1][0].source_homes == (home,)


async def test_a_mirror_read_past_the_read_ceiling_refuses(
    world: FilterWorld, bound_of_20: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirror's pages are read past the time one caller-shaped read may run,
    or when a deployment with no ceiling refuses: each page here takes 31 seconds of the
    stand-in clock, so the second page would start past a ceiling of 30."""
    for i in range(25):
        _mirrored(world, f"drive/{i:02d}", readable=False)
    monkeypatch.setattr(link_filters, "_clock", lambda: 31.0 * _reads(world).count((MIRROR,)))
    monkeypatch.setattr(settings, "ch_caller_shaped_max_execution_s", 30.0)

    with pytest.raises(ValidationError) as refused:
        await unlinked()
    assert refused.value.extra == REFUSED
    assert str(refused.value) == (
        "not_linked: the search's candidate documents take longer to read than one read "
        "may run; narrow it by kinds, sources, tags, uri_prefix or dates"
    )
    assert _reads(world) == [("pub",), (MIRROR,)] and world.pages == []

    # with no caller-shaped ceiling the read class timeout holds, and 0 is no ceiling
    world.candidate_reads.clear()
    monkeypatch.setattr(settings, "ch_caller_shaped_max_execution_s", 0.0)
    monkeypatch.setattr(link_filters, "class_timeout_s", lambda cls: {"read": 30.0}[cls])
    with pytest.raises(ValidationError) as refused:
        await unlinked()
    assert refused.value.extra == REFUSED and _reads(world) == [("pub",), (MIRROR,)]

    world.candidate_reads.clear()
    monkeypatch.setattr(link_filters, "class_timeout_s", lambda cls: 0.0)
    assert await unlinked() == ()
    assert _reads(world) == [("pub",), (MIRROR,), (MIRROR,), (MIRROR,)]


async def test_a_mirror_is_read_to_its_last_page_and_each_copy_kept_is_checked_once(
    world: FilterWorld, bound_of_20: None
) -> None:
    """Fails when a mirror read stops before its last page, starts a page anywhere but
    after the last row of the page before it, counts a link of a copy the reader is not
    shown, or checks a kept copy again when its links are read."""
    for i in range(5):
        world.doc(f"docs/{i}.md")
    copies = [
        _mirrored(world, f"drive/{i:02d}", readable=i in (0, 3, 12, 15, 24), shown=i != 12)
        for i in range(25)
    ]
    _fix_in_team(world, "drive/00", "drive/12", "drive/24")

    assert await unlinked() == (copies[0], copies[24])
    assert [(f.namespaces, after) for f, after, _ in world.candidate_reads] == [
        (("pub",), ("", "")),
        ((MIRROR,), ("", "")),
        ((MIRROR,), copies[9]),
        ((MIRROR,), copies[19]),
    ]
    assert world.confirmed == [copies[0], copies[3], copies[15], copies[24]]


async def test_more_mirrored_copies_holding_a_link_than_the_node_cap_refuse(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the holders bound leaves out the copies a mirror read kept: three copies
    the reader is shown each hold a fix, past a node cap of 2."""
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 2)
    for i in range(3):
        _mirrored(world, f"drive/{i:02d}")
    _fix_in_team(world, "drive/00", "drive/01", "drive/02")

    with pytest.raises(ValidationError) as refused:
        await unlinked()
    assert refused.value.extra == {
        "reason": "limit_exceeded",
        "field": "not_linked",
        "setting": "knowledge_links_traverse_max_nodes",
        "limit": 2,
    }


# --- a search continues the plans of its link filters -------------------------------------


@pytest.mark.parametrize("state", ["failed", "unread", "mirror_read", "links_read"])
async def test_a_search_run_is_failed_where_the_plan_of_its_link_filter_failed_or_is_unread(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """A `not_linked` search whose filter's plan failed or could not be read: before the
    mirror read, at the check of the mirror read, or at a check made while the links are
    read, after the mirror read kept both copies. The search's plan is failed before its
    run, as a failed candidate read fails it, with no note, and so is the plan of counts
    read alone."""
    seen = _runs(monkeypatch)
    one = _mirrored(world, ONE)
    if state == "links_read":
        two = _mirrored(world, TWO)
        world.link(two[1], TWO, ONE, ns=MIRROR, relation="fixes")
        world.failing_check = 2
    else:
        _fix_in_team(world, ONE)
        world.plan_state = state if state in ("failed", "unread") else ""
        world.failing_check = 1 if state == "mirror_read" else 0

    request = await _resolved(not_linked=NO_FIX)
    if state == "links_read":
        assert world.confirmed == [one, two]  # kept by the mirror read, before the plan failed
    with degradations.scoped() as notes:
        await knowledge_search.run_checked_search(request, ReadPlan(ORG, marked=True))
    assert seen == [(True, False, 0.0)]
    assert notes == []

    monkeypatch.setattr(knowledge_search, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    alone = ReadPlan(ORG, marked=True)
    await knowledge_search.counted_alone(request, alone)
    assert alone.failed and not alone.unread


async def test_the_terms_carry_the_plan_of_a_linked_to_item_outside_the_scope(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The terms carry two plans, the links scope's and the one `linked_to` read its item
    under in a namespace outside that scope. A search's plan starts at the sum of the 2 s
    each of them waited, and is failed once the second one is."""
    seen = _runs(monkeypatch)
    world.asked_s = 2.0
    world.reach.add("side")
    world.beyond.add("side")  # read by name, out of the search's fan-out
    world.doc(ISSUE)
    world.doc(FIX, ns="side")
    world.doc("docs/plan.md", ns="side")
    world.link(FIX, FIX, ISSUE, ns="side", relation="fixes")
    world.link(FIX, FIX, "docs/plan.md", ns="side", relation="mentions")

    request = await _resolved(linked_to={"address": FIX, "namespace": "side"})
    of_scope, widened = request.input._links.plans
    assert of_scope is not widened
    plan = ReadPlan(ORG, marked=True)
    await knowledge_search.run_checked_search(request, plan)
    widened.failed = True
    await knowledge_search.run_checked_search(request, plan)
    assert seen == [(False, False, 4.0), (True, False, 4.0)]


async def test_a_search_run_waits_what_its_link_filters_left(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The asks of a search's plan wait what its filter's plan left: the search's plan
    starts its run at the 2 s that plan waited, and a second run under the same plan
    keeps the 3.5 s the search's plan itself waited since."""
    seen = _runs(monkeypatch)
    world.asked_s = 2.0
    _mirrored(world, ONE)
    _fix_in_team(world, ONE)

    request = await _resolved(not_linked=NO_FIX)
    plan = ReadPlan(ORG, marked=True)
    await knowledge_search.run_checked_search(request, plan)
    plan._asked_s = 3.5  # what an ask of the first run leaves
    await knowledge_search.run_checked_search(request, plan)
    assert seen == [(False, False, 2.0), (False, False, 3.5)]
    assert plan._asked_s == 3.5


async def test_a_search_plan_that_reads_no_mirror_stays_as_prepared(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search plan that reads no mirror is left as prepared under terms whose plan
    failed: it serves the namespaces' own documents, which that plan does not decide."""
    seen = _runs(monkeypatch)
    world.plan_state = "failed"
    _mirrored(world, ONE)
    _fix_in_team(world, ONE)

    request = await _resolved(not_linked=NO_FIX)
    await knowledge_search.run_checked_search(request, ReadPlan(ORG))
    assert seen == [(False, False, 0.0)]


async def test_terms_with_no_link_filter_carry_no_plan(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The terms of a search with no link filter carry no plan, and its run takes the
    plan it was given as it is, here one that can continue nothing."""
    ran: list[Any] = []
    _runs(monkeypatch)

    async def run(request: SearchRequest, plan: Any) -> None:
        ran.append(plan)

    monkeypatch.setattr(knowledge_search, "_run_search", run)
    request = await _resolved()
    assert request.input._links.plans == ()
    plan = SimpleNamespace(org=ORG, marked=False, counting=nullcontext)
    await knowledge_search.run_checked_search(request, plan)  # type: ignore[arg-type]
    assert ran == [plan]


def test_terms_compare_by_the_documents_they_name() -> None:
    """The plans the terms carry are no part of their value: terms with a plan equal and
    hash as terms without one, and their repr names no plan."""
    with_plan = LinkFilterTerms(None, (("pub", ISSUE),), (ReadPlan(ORG),))
    assert with_plan == LinkFilterTerms(None, (("pub", ISSUE),))
    assert hash(with_plan) == hash(LinkFilterTerms(None, (("pub", ISSUE),)))
    assert "plans" not in repr(with_plan)


def test_the_feature_page_names_each_bound_and_its_narrowing() -> None:
    page = (ROOT / "docs" / "features" / "knowledge.md").read_text()
    section = page.split("\n### Link filters\n", 1)[1].split("\n### ", 1)[0]
    text = " ".join(section.replace("`", "").split())
    assert "knowledge_links_traverse_max_nodes" in text
    assert "knowledge_relation_attributes_max" in text
    assert "relations or a direction" in text  # linked_to's narrowing
    assert f"narrow the search by {NARROW}" in text  # not_linked's
    assert "link_filter_candidates" in text
    assert f"{WITNESS_PAGES_MAX * WITNESS_CANDIDATES:,} candidates" in text


# --- refusals before any read, and a store not yet upgraded ------------------------------


@pytest.mark.parametrize(
    "names", [[], [f"relation_{i}" for i in range(17)], ["r" * 65]], ids=["none", "17", "65"]
)
def test_relation_names_are_bounded(names: list[str]) -> None:
    with pytest.raises(pydantic.ValidationError):
        LinkedTo(address=ISSUE, relations=names)
    with pytest.raises(pydantic.ValidationError):
        NotLinked(relations=names, direction="in")


@pytest.mark.parametrize(
    "sent, field",
    [
        ({"linked_to": {"address": ISSUE, "relations": ["closes"]}}, "linked_to.relations"),
        ({"not_linked": {"relations": ["closes"], "direction": "in"}}, "not_linked.relations"),
    ],
)
async def test_an_unknown_relation_is_refused_before_any_read(
    world: FilterWorld, sent: dict[str, Any], field: str
) -> None:
    with pytest.raises(ValidationError) as refused:
        await search(**sent)
    assert refused.value.extra == {"reason": "relation_unknown", "field": field}
    assert world.pages == [] and world.candidate_reads == []


@pytest.mark.parametrize(
    "attributes",
    [{}, {"status": []}, {"status": [str(i) for i in range(101)]}, {"": "open"}, {"s": ""}],
    ids=["none", "empty-list", "101-values", "blank-name", "blank-value"],
)
def test_attributes_are_bounded(attributes: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        LinkedTo(address=ISSUE, relations=["mentions"], attributes=attributes)


def test_attributes_need_the_relations_they_belong_to() -> None:
    with pytest.raises(pydantic.ValidationError, match="linked_to.attributes needs relations"):
        LinkedTo(address=ISSUE, attributes={"status": "open"})
    sent = LinkedTo(address=ISSUE, relations=["mentions"], attributes={"status": ["a", "b"]})
    assert sent.attributes == {"status": ["a", "b"]}


async def test_more_attributes_than_a_link_carries_are_refused_before_any_read(
    world: FilterWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_relation_attributes_max", 2)
    many = {"address": ISSUE, "relations": ["mentions"], "attributes": dict.fromkeys("abc", "1")}

    with pytest.raises(ValidationError) as refused:
        await search(linked_to=many)
    assert refused.value.extra == {
        "reason": "limit_exceeded",
        "field": "linked_to.attributes",
        "setting": "knowledge_relation_attributes_max",
        "limit": 2,
    }
    assert world.pages == [] and world.candidate_reads == []


@pytest.mark.parametrize(
    ("relations_named", "name"),
    [
        (["member_of"], "statuss"),
        (["member_of"], "field.*"),
        (["member_of"], "field."),
        (["mentions"], "status"),  # another relation's
    ],
    ids=["unknown", "family-itself", "no-member", "not-of-the-relation"],
)
async def test_an_attribute_no_relation_named_declares_is_refused_before_any_read(
    world: FilterWorld, relations_named: list[str], name: str
) -> None:
    """Fails when a name no relation named declares, which no link of it carries, matches
    nothing quietly rather than being refused."""
    sent = {"address": BOARD, "relations": relations_named, "attributes": {name: "Blockers"}}

    with pytest.raises(ValidationError) as refused:
        await search(linked_to=sent)
    assert refused.value.extra == {"reason": "attribute_unknown", "field": "linked_to.attributes"}
    assert world.pages == [] and world.candidate_reads == []


async def test_an_address_no_link_can_name_is_refused(world: FilterWorld) -> None:
    with pytest.raises(ValidationError) as refused:
        await linked(address="entity:no-kind")
    assert refused.value.extra == {"reason": "link_filter_address", "field": "linked_to.address"}


async def test_before_the_link_store_exists_no_document_is_linked(world: FilterWorld) -> None:
    world.doc(ISSUE)
    world.doc(FIX)
    world.link(FIX, FIX, ISSUE, relation="fixes")
    world.upgraded = False

    assert await search(linked_to={"address": ISSUE}, not_linked=NO_FIX) == LinkFilterTerms((), ())
    assert await search(not_linked=NO_FIX) == LinkFilterTerms()
    assert world.pages == [] and world.candidate_reads == []
