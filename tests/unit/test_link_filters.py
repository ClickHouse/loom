"""A search's link filters: `linked_to` keeps the documents a visible link reaches from
the item it names, `not_linked` leaves out each candidate that holds a visible link of
its relations, and each refuses past a bound with the narrowing to send rather than filter
part of what it names."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pydantic
import pytest

from server.auth.fanout import Split
from server.core.errors import ValidationError
from server.core.tag_sql import TagFilter
from server.identity.domain import relations
from server.identity.domain.relations import RelationDef
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.api.models_links import LinkedTo, NotLinked
from server.knowledge.app import findings, item_links_read, knowledge_search, link_filters
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.app.item_links_read import EVERY_EXTRACTOR, StrongOnly
from server.knowledge.app.knowledge_search import SearchScope
from server.knowledge.app.link_filters import (
    NARROW,
    WITNESS_CANDIDATES,
    WITNESS_PAGES_MAX,
    LinkFilterTerms,
    compile_link_filters,
)
from server.knowledge.app.source_filter import SourceSelection
from server.knowledge.domain.addresses import decision_address, key
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.item_links import LINEAGE_ASSERTER, RowPosition
from server.knowledge.store.item_links import CandidateFilter
from server.memory.app import decision_ends, records
from server.memory.app.decision_ends import resolve as RESOLVE_DECISIONS
from server.observability import degradations
from server.settings import settings
from tests.fixtures.links.link_world import ORG, LinkWorld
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
    call may still name."""

    candidate_reads: list[tuple[CandidateFilter, tuple[str, str], int]] = field(
        default_factory=list
    )
    upgraded: bool = True
    beyond: set[str] = field(default_factory=set)
    # What `copy_freshness.withheld` answers the request.
    held: Withheld = field(default_factory=Withheld)

    async def namespaces_to_search(self, org: str, namespace: str, scope: str, **_: Any) -> Split:
        return Split(sorted(self.reach - self.beyond), list(self.skipped))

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
        for (ns, uri), head in sorted(self.heads.items()):
            if ns not in f.namespaces or head.deleted or (ns, uri) <= after:
                continue
            if left_out.hides_address(ns, uri, tags=head.tags):
                continue
            if f.source_homes and not {(ns, tag) for tag in head.tags} & set(f.source_homes):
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
                    "label_set_id": 0,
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
    assert world.candidate_reads[-1][0].namespaces == ("acl-1", "pub")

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
    monkeypatch.setattr(records, "key_heads", stored.key_heads)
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


def test_the_feature_page_names_each_bound_and_its_narrowing() -> None:
    page = (ROOT / "docs" / "features" / "knowledge.md").read_text()
    section = page.split("\n### Link filters\n", 1)[1].split("\n### ", 1)[0]
    text = " ".join(section.replace("`", "").split())
    assert "knowledge_links_traverse_max_nodes" in text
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
