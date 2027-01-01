"""`knowledge.get` with `links`: the item's own readable links, each once, under one
authority rule, with per-node cuts and cursors that serve every link once."""

from __future__ import annotations

import json
from datetime import UTC, timedelta
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

from server.auth import fail_closed
from server.auth.reader_identity import ReaderIdentity
from server.code.domain import units
from server.core import ch_params, cursor_envelope, cursors, label_scope, request_tail, request_work
from server.core.ch import current_query_tag, query_tag
from server.core.diagnostics import private_work
from server.core.errors import CursorFiltersChangedError, CursorInvalidError, ValidationError
from server.core.label_scope import ItemRef, LabelScope
from server.core.read_envelope import ReplyBudget, bind_budget
from server.identity.domain import relations
from server.identity.domain.relations import RelationDef
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
from server.knowledge.api.models_links import ExpandLinks
from server.knowledge.app import (
    coverage_tally,
    document_reads,
    item_links_read,
    link_targets,
    source_access,
)
from server.knowledge.app.item_links_read import (
    EVERY_EXTRACTOR,
    EndRef,
    LinkScope,
    Room,
    StrongOnly,
    authority_terms,
    every_row_terms,
    node_links,
)
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.addresses import (
    canonical,
    decision_address,
    key,
    parse_decision_address,
)
from server.knowledge.domain.item_links import (
    LINEAGE_ASSERTER,
    LinkPosition,
    RowPosition,
    WalkCursor,
    node_name,
    walk_digest,
)
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import documents
from server.knowledge.store import item_links as store
from server.memory.app.decision_ends import resolve as RESOLVE_DECISIONS
from server.memory.domain.lineage import EXTRACTOR_WRITER
from server.memory.store.records import DecisionRecord
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.observability.event_args import request_work_columns
from server.settings import settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from server.transport.http import server_timing_header
from tests.fixtures.links.link_world import AT, ORG, LinkWorld, next_call
from tests.unit.ch_fake import RecordingCH

SEED = "docs/seed.md"
# The reader's check of a link's ends and the request's label scopes, before a world stands
# in for them.
_READABLE_ROWS = link_targets.readable_rows
_LABEL_SCOPE = label_scope.scope
_PREPARE = source_access.prepare


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    w = LinkWorld()
    w.doc(SEED, title="Seed")
    w.install(monkeypatch)
    return w


@pytest.fixture
def fetched(world: LinkWorld, monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    """The world, with `knowledge.get` reading its documents."""
    from server.knowledge.store import documents

    async def get_one(org: str, namespace: str, uri: str, **_: Any) -> Any:
        return world.seed_row(uri, ns=namespace) if (namespace, uri) in world.heads else None

    monkeypatch.setattr(documents, "get_one", get_one)
    return world


async def handled(budget: int | None = None, **fields: Any) -> KnowledgeGetOutput:
    """`knowledge.get` of the seed with `fields`, under an MCP connection's `budget`."""
    asked = KnowledgeGetInput.model_validate(
        {"org": ORG, "namespace": "pub", "source_uri": SEED, **fields}
    )
    with bind_budget(ReplyBudget(budget, "transport_ceiling" if budget else None)):
        return await document_reads.handle_knowledge_get(asked)


def targets(graph: dict[str, Any]) -> list[str]:
    return [e["to"] if e["direction"] == "out" else e["from"] for e in graph["edges"]]


def served(pages: list[dict[str, Any]]) -> list[str]:
    return [t for page in pages for t in targets(page)]


# --- what one link reads as -----------------------------------------------------------


async def test_strong_both_directions_each_once_with_fields(world: LinkWorld) -> None:
    world.doc("docs/issue.md", title="Issue")
    world.doc("docs/change.md", title="Change")
    world.link(
        SEED, SEED, "docs/issue.md", relation="fixes", asserter="field:fixes", basis="declared"
    )
    world.link(SEED, SEED, "docs/issue.md", relation="fixes")  # a second asserter of one link
    world.link("docs/change.md", "docs/change.md", SEED, relation="fixes")

    graph = await world.get(SEED)

    seed, *others = graph["nodes"]
    assert seed == {
        "address": SEED, "title": "Seed", "kind": "document", "namespace": "pub",
        "source_class": "asserted", "state": "live", "hop": 0, "degree": 2,
    }  # fmt: skip
    assert {n["address"]: (n["title"], n["state"], n["hop"]) for n in others} == {
        "docs/issue.md": ("Issue", "live", 1),
        "docs/change.md": ("Change", "live", 1),
    }
    edges = {(e["from"], e["to"]): e for e in graph["edges"]}
    assert len(graph["edges"]) == 2
    out = edges[(SEED, "docs/issue.md")]
    assert (out["relation"], out["direction"], out["authority"], out["basis"]) == (
        "fixes", "out", "strong", "declared",
    )  # fmt: skip
    assert out["asserters"] == ["field:fixes", "stated:text"]
    assert out["hop"] == 1 and out["validity"] == {}
    inbound = edges[("docs/change.md", SEED)]
    assert (inbound["relation"], inbound["direction"]) == ("fixed_by", "in")
    assert graph["truncated"] is False and "cut" not in graph


async def test_each_node_names_its_kind_read_once_for_the_answer(world: LinkWorld) -> None:
    """Fails when the kinds are read apart: the seed's and each page's own, a read for
    each, the seed's before the read knows its address can be linked at all; or when a
    `source:` tag a caller set on its own document names a source: only the sync worker's
    rows are a source's."""
    world.heads[("pub", SEED)].tags = ("source:notes",)
    world.heads[("pub", SEED)].actor = SYNC_WORKER_ACTOR
    world.doc("docs/call.md", tags=("source:calls",), actor=SYNC_WORKER_ACTOR)
    world.doc("docs/pushed.md", tags=("source:calls", "source:drive"), actor="human:ana")
    world.doc("docs/plain.md")
    world.kinds += [
        ("pub", "notes", "", "web"),
        ("pub", "calls", "", "recording"),
        ("pub", "drive", "", "gdrive"),
    ]
    for target in ("docs/call.md", "docs/pushed.md", "docs/plain.md", "entity:error_code/62"):
        world.link(SEED, SEED, target)

    graph = await world.get(SEED)

    assert {n["address"]: n["kind"] for n in graph["nodes"]} == {
        SEED: "web",
        "docs/call.md": "recording",
        "docs/pushed.md": "document",
        "docs/plain.md": "document",
        "entity:error_code/62": "error_code",
    }
    assert world.kind_reads == [([("pub", "calls"), ("pub", "notes")], [])]


async def test_each_node_names_its_items_source_class(world: LinkWorld) -> None:
    """Fails when the node of an item copied from outside Loom names no class: over MCP
    its title would take a trusted seed's class and reach the model unfenced. An entity
    names none, and takes the answer's."""
    world.heads[("pub", SEED)].source_class = "asserted"
    world.doc("docs/copied.md", source_class="external")
    world.link(SEED, SEED, "docs/copied.md")
    world.link(SEED, SEED, "entity:error_code/62")

    graph = await world.get(SEED)

    assert {n["address"]: n.get("source_class") for n in graph["nodes"]} == {
        SEED: "asserted",
        "docs/copied.md": "external",
        "entity:error_code/62": None,
    }


@pytest.mark.parametrize("stored", ["", "mirrored"])
async def test_a_node_of_an_item_that_names_no_class_is_read_as_copied(
    world: LinkWorld, stored: str
) -> None:
    """Fails when the node of an item that stores no class, or one Loom does not know, names
    the stored class as it is: the seed of one item's read, a linked item's node, and each
    seed of a read of several items. Over MCP its title would then reach the model
    unfenced."""
    world.heads[("pub", SEED)].source_class = stored
    world.doc("docs/old.md", source_class=stored)
    world.link(SEED, SEED, "docs/old.md")
    read_as = {SEED: "imported", "docs/old.md": "imported"}

    graph = await world.get(SEED)
    assert {n["address"]: n.get("source_class") for n in graph["nodes"]} == read_as

    several = await world.get_many([SEED, "docs/old.md"])
    assert {n["address"]: n.get("source_class") for n in several["nodes"]} == read_as


async def test_direction_and_relations_select_the_stored_pairs(world: LinkWorld) -> None:
    for t in ("docs/a.md", "docs/b.md", "docs/c.md"):
        world.doc(t)
    world.link(SEED, SEED, "docs/a.md", relation="fixes")
    world.link(SEED, SEED, "docs/b.md", relation="mentions")
    world.link("docs/c.md", "docs/c.md", SEED, relation="fixes")

    assert targets(await world.get(SEED, direction="out")) == ["docs/a.md", "docs/b.md"]
    assert targets(await world.get(SEED, direction="in")) == ["docs/c.md"]
    assert sorted(targets(await world.get(SEED, relations=["fixes"]))) == ["docs/a.md", "docs/c.md"]
    # An inverse spelling reads its relation the other way.
    assert targets(await world.get(SEED, relations=["fixed_by"], direction="out")) == ["docs/c.md"]


async def test_unknown_relation_is_refused_before_any_read(world: LinkWorld) -> None:
    with pytest.raises(ValidationError) as refused:
        await world.get(SEED, relations=["shuts"])
    assert refused.value.extra == {"reason": "relation_unknown", "field": "links.relations"}
    assert "relation shuts is not registered here. Registered: " in str(refused.value)
    # A read lists the decision relations, which it may name.
    assert "decided_in" in str(refused.value)
    assert world.pages == []


async def test_an_empty_relations_list_is_refused_and_unset_follows_every_relation(
    world: LinkWorld,
) -> None:
    with pytest.raises(pydantic.ValidationError, match="links.relations"):
        KnowledgeGetInput.model_validate(
            {"org": ORG, "namespace": "pub", "source_uri": SEED, "links": {"relations": []}}
        )
    for target, relation in (("docs/a.md", "fixes"), ("docs/b.md", "mentions")):
        world.doc(target)
        world.link(SEED, SEED, target, relation=relation)

    assert sorted(targets(await world.get(SEED))) == ["docs/a.md", "docs/b.md"]


async def test_all_adds_marked_leads_and_strong_lists_strong_asserters(world: LinkWorld) -> None:
    world.doc("docs/a.md")
    world.doc("docs/b.md")
    world.link(SEED, SEED, "docs/a.md", asserter="field:x", basis="declared")
    world.link(SEED, SEED, "docs/a.md", asserter="stated:text", authority="lead")
    world.link(SEED, SEED, "docs/b.md", authority="lead")

    strong = await world.get(SEED)
    assert [(e["to"], e["asserters"], e["authority"]) for e in strong["edges"]] == [
        ("docs/a.md", ["field:x"], "strong"),
    ]
    every = await world.get(SEED, authority="all")
    assert [(e["to"], e["asserters"], e["authority"]) for e in every["edges"]] == [
        ("docs/a.md", ["field:x", "stated:text"], "strong"),
        ("docs/b.md", ["stated:text"], "lead"),
    ]


def test_authority_terms_one_rule() -> None:
    def terms(downgraded: Any, authority: str) -> tuple[str, str, dict[str, Any]]:
        scope = LinkScope(ORG, ("pub",), 0, None, (), None, downgraded)  # type: ignore[arg-type]
        t = authority_terms(scope, authority)  # type: ignore[arg-type]
        return t.where, t.served, dict(t.params)

    # Under both rules a row under a decision relation's name or inverse is kept only as
    # lineage asserted it.
    reserved = (
        "(relation NOT IN {reserved_relations:Array(String)} "
        "OR asserter = {lineage_asserter:String})"
    )
    bound = {
        "reserved_relations": [
            "decided_from",
            "decided_in",
            "restated_by",
            "restates",
            "revised_by",
            "revises",
            "superseded_by",
            "supersedes",
        ],
        "lineage_asserter": "lineage:decision",
    }
    every = terms(EVERY_EXTRACTOR, "strong")
    assert every[0] == (
        f"{reserved} AND authority = 'strong' AND NOT (startsWith(asserter, 'extractor:'))"
    )
    assert terms(EVERY_EXTRACTOR, "all") == (
        reserved,
        "if(startsWith(asserter, 'extractor:'), 'lead', toString(authority))",
        bound,
    )
    only = terms(StrongOnly(frozenset({("pub", "extractor:s/r@2")})), "all")
    assert only[0] == reserved
    assert "{strong:Array(Tuple(String, String))}" in only[1]
    assert only[2] == {**bound, "strong": [("pub", "extractor:s/r@2")]}
    # A read that selects no served authority keeps the rows `all` keeps, under any scope.
    assert (every_row_terms().where, dict(every_row_terms().params)) == (reserved, bound)


async def test_a_link_to_a_relation_listing_a_decision_inverse_reads_under_its_own_name(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace relation stored with a decision relation's inverse as its own
    serves a link to the item under that inverse, as if decision lineage had stated it."""

    async def registry(org: str, namespace: str) -> relations.RelationIndex:
        return relations.index([RelationDef("amends", inverse="revised_by")])

    monkeypatch.setattr(item_links_read, "load_relations", registry)
    world.doc("docs/change.md")
    world.link("docs/change.md", "docs/change.md", SEED, relation="amends")

    [edge] = (await world.get(SEED))["edges"]
    assert (edge["from"], edge["relation"], edge["direction"]) == ("docs/change.md", "amends", "in")
    assert targets(await world.get(SEED, relations=["amends"])) == ["docs/change.md"]


# --- what the reader may read -----------------------------------------------------------


async def test_a_decisions_lineage_link_is_served_as_a_decision_titled_with_its_outcome(
    world: LinkWorld,
) -> None:
    """Fails when a source's `decided_in` link to a decision the reader reads is left out,
    or its end is not a decision node titled with the outcome."""
    world.doc("docs/a.md")
    world.link(SEED, SEED, "docs/a.md", relation="fixes")
    decision = decision_address("pub", "db-choice")
    world.decisions[decision] = ("pub", "Use the column store")
    world.link(decision, SEED, decision, relation="decided_in", asserter=LINEAGE_ASSERTER)

    for authority in ("all", "strong"):
        graph = await world.get(SEED, authority=authority)
        assert targets(graph) == sorted(["docs/a.md", decision])
        node = next(n for n in graph["nodes"] if n["address"] == decision)
        assert (node["kind"], node["title"]) == ("decision", "Use the column store")
    assert targets(await world.get(SEED, relations=["decided_in"])) == [decision]


async def test_a_lineage_link_to_a_decision_the_reader_cannot_read_counts_nowhere(
    world: LinkWorld,
) -> None:
    """Fails when a link to a decision that holds nothing, or one stored in a namespace the
    reader does not read, is served or counted in a degree."""
    world.doc("docs/a.md")
    world.link(SEED, SEED, "docs/a.md", relation="fixes")
    before = await world.get(SEED, authority="all")
    absent = decision_address("pub", "db-choice")
    hidden = decision_address("restricted", "db-choice")
    world.decisions[hidden] = ("restricted", "Use the column store")
    world.link(absent, SEED, absent, relation="decided_in", asserter=LINEAGE_ASSERTER)
    world.link(hidden, SEED, hidden, ns="restricted", relation="decided_in",
               asserter=LINEAGE_ASSERTER)  # fmt: skip
    world.link(absent, decision_address("pub", "db-choice", "v2"), decision_address(
        "pub", "db-choice", "v1"), relation="supersedes", asserter=LINEAGE_ASSERTER)  # fmt: skip

    for authority in ("all", "strong"):
        graph = await world.get(SEED, authority=authority)
        assert targets(graph) == ["docs/a.md"]
        assert graph["nodes"][0]["degree"] == 1
    assert await world.get(SEED, authority="all") == before
    assert targets(await world.get(SEED, relations=["decided_in"])) == []


async def test_a_decision_marked_wrong_shows_no_link_and_a_high_one_no_outcome(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over the decision resolver itself, its reads stood in: fails when a `decided_in`
    link to a decision marked wrong, whose record stays active, is served, or when a
    `high` decision's outcome is its node's title, which no list shows."""
    from server.memory.app import decision_ends

    heads = {"db-choice": {"sensitivity": "high"}, "cache": {"status": "rejected"}}

    async def active(org: str, ns: str, keys: list[str], **kw: Any) -> list[DecisionRecord]:
        body = json.dumps({"outcome": "Use the column store"})
        return [
            DecisionRecord(k, body, AT, False, "v1", EXTRACTOR_WRITER, None, "derived")
            for k in keys
        ]

    async def guidance(idents: list[Any]) -> dict[Any, dict[str, Any]]:
        served = {"status": "active", "sensitivity": "", "tombstoned_at": None}
        return {i: served | heads[i[-1]] for i in idents}

    monkeypatch.setattr(item_links_read.decision_ends, "resolve", RESOLVE_DECISIONS)
    monkeypatch.setattr(decision_ends, "active_decision_records", active)
    monkeypatch.setattr(decision_ends, "guidance_heads", guidance)
    monkeypatch.setattr(decision_ends, "request_narrowed", lambda: False)
    high, wrong = decision_address("pub", "db-choice"), decision_address("pub", "cache")
    world.link(high, SEED, high, relation="decided_in", asserter=LINEAGE_ASSERTER)
    world.link(wrong, SEED, wrong, relation="decided_in", asserter=LINEAGE_ASSERTER)

    for authority in ("all", "strong"):
        graph = await world.get(SEED, authority=authority)
        assert targets(graph) == [high]
        node = next(n for n in graph["nodes"] if n["address"] == high)
        assert (node["kind"], node["title"], node["state"]) == ("decision", "", "live")
        assert "column store" not in json.dumps(graph)


_PER_ITEM_MIRROR = "acl-0123456789abcdef01234567"


def _per_item_decisions(monkeypatch: pytest.MonkeyPatch, stored: str, shown: str) -> None:
    """The decision at `stored` in the mirror of `pub` is a per-item decision its item's
    list admits the reader to, shown under `pub` at `shown`; no other decision resolves."""
    from server.memory.app.decision_ends import DecisionEnd

    async def resolve(
        org: str, namespaces: Any, addresses: Any, *, mirrors: Any = None
    ) -> dict[str, DecisionEnd | None]:
        admitted = (mirrors or {}).get(_PER_ITEM_MIRROR) in namespaces
        end = DecisionEnd(
            _PER_ITEM_MIRROR,
            "Use the column store",
            "derived",
            shown="pub",
            shown_address=shown,
            access="per_item",
        )
        return {
            a: end if a == stored and admitted else None
            for a in addresses
            if parse_decision_address(a) is not None
        }

    monkeypatch.setattr(item_links_read.decision_ends, "resolve", resolve)


async def test_a_per_item_decision_is_shown_at_its_collections_address_and_never_its_mirrors(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A per-item decision's `decided_in` link is stored in the collection's mirror at the
    mirror's address of the decision. Fails when its node or its edge names the mirror, or
    its node does not show the collection and `access: per_item`."""
    world.mirror_sources[(_PER_ITEM_MIRROR, SID)] = "pub"
    stored = decision_address(_PER_ITEM_MIRROR, "db-choice")
    shown = decision_address("pub", "db-choice")
    _per_item_decisions(monkeypatch, stored, shown)
    world.link(stored, SEED, stored, ns=_PER_ITEM_MIRROR, relation="decided_in",
               asserter=LINEAGE_ASSERTER)  # fmt: skip

    for authority in ("all", "strong"):
        graph = await world.get(SEED, authority=authority)
        assert targets(graph) == [shown]
        node = next(n for n in graph["nodes"] if n["address"] == shown)
        assert (node["kind"], node["namespace"], node["access"]) == ("decision", "pub", "per_item")
        assert _PER_ITEM_MIRROR not in json.dumps(graph)


async def test_a_per_item_decision_node_is_linked_by_its_stored_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a walk that reaches a per-item decision reads its links at the address its
    node shows alone, where no link is stored, and not at the mirror's address its links
    name."""
    from server.knowledge.app.item_links_read import SeedRef

    async def no_aliases(org: str, named: Any) -> dict[Any, list[str]]:
        return {}

    monkeypatch.setattr(store, "owned_alias_addresses", no_aliases)
    stored = decision_address(_PER_ITEM_MIRROR, "db-choice")
    shown = decision_address("pub", "db-choice")
    per_item, plain = await item_links_read.with_keys(
        ORG,
        [
            SeedRef(_PER_ITEM_MIRROR, stored, shown, "pub", ()),
            SeedRef("pub", shown, shown, "pub", ()),
        ],
    )
    assert per_item.keys == (key(ORG, shown), key(ORG, stored))
    assert plain.keys == (key(ORG, shown),)


async def test_a_link_is_served_only_to_a_reader_of_its_owner_and_both_ends(
    world: LinkWorld,
) -> None:
    world.doc("docs/open.md")
    world.doc("docs/secret.md")
    world.withheld.add(("pub", "docs/secret.md"))  # an end the reader may not read
    world.doc("docs/owner.md", ns="restricted")
    world.link(SEED, SEED, "docs/open.md")
    world.link(SEED, SEED, "docs/secret.md")
    world.link("docs/owner.md", SEED, "docs/open.md", ns="restricted", relation="mentions")

    graph = await world.get(SEED, limit=1)
    assert targets(graph) == ["docs/open.md"]
    assert graph["nodes"][0]["degree"] == 1 and "cut" not in graph["nodes"][0]

    world.reach.add("restricted")
    graph = await world.get(SEED)
    assert sorted((e["relation"], e["to"]) for e in graph["edges"]) == [
        ("mentions", "docs/open.md"),
        ("references", "docs/open.md"),
    ]
    assert graph["nodes"][0]["degree"] == 2 and len(graph["nodes"]) == 2


def seed_ref() -> item_links_read.SeedRef:
    """The seed as a links read of it starts: stored in `pub`, linked by its own key."""
    return item_links_read.SeedRef("pub", SEED, SEED, "pub", (key(ORG, SEED),))


async def links_of(
    scope: LinkScope, seed: item_links_read.SeedRef, want: int
) -> item_links_read.NodeLinks:
    """`seed`'s strong links as `node_links` reads them, under the hub degree set now."""
    terms, hub = authority_terms(scope, "strong"), settings.knowledge_links_hub_degree
    return (await node_links(scope, [seed], [], terms, want, hub_degree=hub, skip=()))[seed]


async def test_stored_ends_are_kept_as_stored_and_every_owner_is_checked(
    world: LinkWorld,
) -> None:
    """Fails when a read of stored ends drops a link whose other end no stored item holds,
    or keeps one whose owner the reader cannot read: it checks the owners alone and
    leaves each other end for its caller to check."""
    pr = "https://code.example.com/acme/app/pull/7"  # no stored item holds it
    world.doc("docs/owner.md", ns="restricted")
    world.link(SEED, SEED, pr)
    world.link("docs/owner.md", SEED, "docs/open.md", ns="restricted")
    scope = await item_links_read.scope_for(ORG, "pub")
    terms, hub = authority_terms(scope, "strong"), settings.knowledge_links_hub_degree
    seed = item_links_read.SeedRef("", "", SEED, "pub", (key(ORG, SEED),))

    resolved = (await node_links(scope, [seed], [], terms, 10, hub_degree=hub, skip=()))[seed]
    stored = (
        await node_links(scope, [seed], [], terms, 10, hub_degree=hub, skip=(), ends="stored")
    )[seed]

    assert resolved.links == []
    assert [link.other_address for link in stored.links] == [canonical(pr)]
    assert stored.resolved == {}


@pytest.mark.parametrize("last_first", [False, True])
async def test_invisible_rows_never_fill_a_page(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, last_first: bool
) -> None:
    """Fails when a page counts its rows before they are checked: 30 rows toward items
    the reader cannot read, ahead of 3 readable links in key order, would end a read that
    wants 2 links at its first page of 11 rows. Fails too when a key's next page starts
    past the row that arrived last rather than the furthest: a page sent last first
    would be read again from its second row. Holding more links than it wants, the read
    is bounded, as a read of the 3 readable rows alone is."""
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 10)
    world.last_first = last_first
    names = sorted((f"t/{i:02d}.md" for i in range(33)), key=lambda t: key(ORG, t))
    for i, t in enumerate(names):
        world.doc(t, ns="restricted" if i < 30 else "pub")
        world.link(SEED, SEED, t)
    scope, seed = await item_links_read.scope_for(ORG, "pub"), seed_ref()

    got = await links_of(scope, seed, 2)

    assert sorted(link.other_address for link in got.links) == sorted(names[30:])
    assert got.degree == 3 and got.degree_bounded
    assert [p.rows for p in world.pages] == [11, 11, 11, 0]
    # Each page starts past the last row of the page before.
    positions = [p.after[seed.node_key] for p in world.pages[1:]]
    assert all(isinstance(a, RowPosition) for a in positions)
    assert positions == sorted(set(positions))


def _counted(read: Any) -> Any:
    """`read`, folding a statement's summary into the request for each call, as the
    client does, its rows and bytes growing with the rows it answers."""

    async def call(*args: Any, **kw: Any) -> Any:
        got = await read(*args, **kw)
        n = len(got) if hasattr(got, "__len__") else 1
        request_work.note_ch_summary(
            {"read_rows": 10 * n, "read_bytes": 4096 * n, "elapsed_ns": 10**6}
        )
        return got

    return call


def _memoized(read: Any) -> Any:
    """`documents.head_columns` read through `read`, counted as `_counted` counts it, and
    each head kept in the request's memo, so a later read of the request reads only the
    heads none read before."""

    async def call(
        org: str, namespace: str, uris: Any, columns: Any, *, deleted: bool
    ) -> dict[str, Any]:
        memo = request_work.memo("test.heads")
        if missing := [u for u in uris if (namespace, u) not in memo]:
            got = await _counted(read)(org, namespace, missing, columns, deleted=deleted)
            memo.update({(namespace, u): got.get(u) for u in missing})
        return {u: h for u in uris if (h := memo[(namespace, u)]) is not None}

    return call


# One statement the request sends outside a links read.
_OWN = {"read_rows": 5, "read_bytes": 2048, "elapsed_ns": 2 * 10**6}
_OWN_TIMING = 'app;dur=9, handler;dur=8, ch;dur=2.0;desc="1 statement, 2 kB"'


async def _work_of(read: Any) -> tuple[Any, str, dict[str, str]]:
    """`read`'s answer in an HTTP request that sends one statement of its own first, with
    the request's `Server-Timing` and its ledger row's figures."""
    with request_work.http_owner({}):
        bag = request_work.begin()
        request_work.note_ch_summary(dict(_OWN))
        got = await read
        header = server_timing_header(9, 8, narrowed=False)
    return got, header, request_work_columns(bag)


def _hidden_first(world: LinkWorld) -> tuple[list[str], list[str]]:
    """Seven documents in key order, the first two withheld from the reader and the other
    five linked from the seed: links toward the two take places in the first pages of a
    read that wants one link, at hub degree one, once the seed links them too."""
    names = sorted((f"t/{i:02d}.md" for i in range(7)), key=lambda t: key(ORG, t))
    hidden, shown = names[:2], names[2:]
    for t in names:
        world.doc(t)
    for t in shown:
        world.link(SEED, SEED, t)
    world.withheld.update(("pub", t) for t in hidden)
    return hidden, shown


async def test_the_pages_a_refused_row_costs_count_in_no_part_of_the_request(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when what a links read sends past rows its checks drop counts in the request:
    on a scope that binds no mirror, links toward two documents the reader may not read
    take places in the first pages, so the read sends a third, with its end, head, alias,
    finding record and decision reads. The request's `Server-Timing` and its ledger row's
    figures are those of the one statement it sent outside the read, with those links or
    without them. Fails too when the read leaves the request's own statement out, and
    when a read inside private work answers otherwise."""
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 1)
    monkeypatch.setattr(item_links_read.store, "end_rows", _counted(world.end_rows))
    monkeypatch.setattr(item_links_read.documents, "head_columns", _counted(world.head_columns))
    monkeypatch.setattr(item_links_read.store, "alias_rows", _counted(world.alias_rows))
    findings, decisions = item_links_read.findings, item_links_read.decision_ends
    monkeypatch.setattr(findings, "resolve_records", _counted(findings.resolve_records))
    monkeypatch.setattr(decisions, "resolve", _counted(decisions.resolve))
    hidden, shown = _hidden_first(world)
    scope, seed = await item_links_read.scope_for(ORG, "pub"), seed_ref()

    async def answered() -> tuple[list[str], str, dict[str, str], int]:
        pages = len(world.pages)
        got, header, columns = await _work_of(links_of(scope, seed, 1))
        ends = sorted(link.other_address for link in got.links)
        return ends, header, columns, len(world.pages) - pages

    readable = await answered()
    for t in hidden:
        world.link(SEED, SEED, t)
    refused = await answered()
    assert (readable[3], refused[3]) == (2, 3)
    assert readable[0] == shown[:2]
    assert readable[1] == _OWN_TIMING
    assert readable[2]["out_ch_statements"] == "1"
    assert readable[2]["out_ch_read_bytes"] == "2048"
    assert refused[:3] == readable[:3]
    with private_work():
        nested = await links_of(scope, seed, 1)
    assert sorted(link.other_address for link in nested.links) == shown[:2]


async def test_a_links_read_leaves_no_fact_a_later_read_of_the_request_takes(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a links read fills the request's memos: the heads of the two documents
    the reader may not read, read for the links toward them, would answer a later read of
    the request from the memo, which then sends no statement where it sends one after a
    read with no such links."""
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 1)
    heads = _memoized(world.head_columns)
    monkeypatch.setattr(item_links_read.documents, "head_columns", heads)
    hidden, shown = _hidden_first(world)
    scope, seed = await item_links_read.scope_for(ORG, "pub"), seed_ref()

    async def read_then_heads() -> list[str]:
        got = await links_of(scope, seed, 1)
        await heads(ORG, "pub", hidden, (), deleted=False)
        return sorted(link.other_address for link in got.links)

    readable = await _work_of(read_then_heads())
    for t in hidden:
        world.link(SEED, SEED, t)
    refused = await _work_of(read_then_heads())
    assert readable[0] == refused[0] == shown[:2]
    assert readable[2]["out_ch_statements"] == "2"
    assert refused[1:] == readable[1:]


async def test_a_links_read_leaves_no_label_scope_a_later_read_of_the_request_takes(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a links read builds a label scope into the request's memo: a row the
    owner check drops is the lineage of a decision that a second namespace no longer
    holds, and that namespace carries a removal entry, so the decision read that checks
    the row takes the namespace's scope, whose build reads the incarnations of the entry's
    names. A later read of the request that takes the same scope would find it built and
    send no such statement, where it sends one after a read with no such row. Fails too
    when a second links read of the request builds the scope again: the links reads of a
    request share the memos they keep apart."""
    from server.auth import context, namespace_labels
    from server.auth.jwt import AuthInfo
    from server.core.label_scope import Removal
    from server.operations.base import Role

    entries = (Removal("decisions", "hr", 0, "org_readable"),)
    builds: list[tuple[str, ...]] = []

    async def removals(org: str) -> Any:
        return namespace_labels._Removals(entries)

    async def built(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        if any(r.target in (targets or ()) for r in removals.entries):
            builds.append(targets)
            request_work.note_ch_summary({"read_rows": 1, "read_bytes": 512, "elapsed_ns": 10**6})
        return LabelScope(targets=targets)

    async def with_shadows(org: str, scope: LabelScope, **_: Any) -> LabelScope:
        return scope

    resolve = item_links_read.decision_ends.resolve

    async def decisions(org: str, namespaces: Any, addresses: Any, **kw: Any) -> Any:
        # As `active_decision_records` does, a decision is read under its namespace's
        # scope, whether or not the namespace holds it.
        named = {r.namespace for a in addresses if (r := parse_decision_address(a)) is not None}
        for ns in sorted(named & set(namespaces)):
            await label_scope.scope(org, [ns])
        return await resolve(org, namespaces, addresses, **kw)

    # A decision the namespace no longer holds, whose lineage row the owner check drops.
    decision = decision_address("decisions", "db-choice")
    world.reach.add("decisions")
    world.doc("docs/a.md")
    world.link(SEED, SEED, "docs/a.md")
    scope = await item_links_read.scope_for(ORG, "pub")
    monkeypatch.setattr(label_scope, "scope", _LABEL_SCOPE)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(namespace_labels, "_removals", removals)
    monkeypatch.setattr(namespace_labels, "_scope", built)
    monkeypatch.setattr(namespace_labels, "_with_shadows", with_shadows)
    monkeypatch.setattr(item_links_read.decision_ends, "resolve", decisions)
    reader = AuthInfo(
        subject="ana",
        org=ORG,
        namespaces=("pub", "decisions"),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )

    async def read_then_scope() -> list[str]:
        context.set_current_auth(reader)
        try:
            got = await links_of(scope, seed_ref(), 1)
            assert (await links_of(scope, seed_ref(), 1)).links == got.links
            await label_scope.scope(ORG, ["decisions"])
        finally:
            context.set_current_auth(None)
        return sorted(link.other_address for link in got.links)

    readable = await _work_of(read_then_scope())
    world.link(decision, SEED, decision, ns="decisions", relation="decided_in",
               asserter=LINEAGE_ASSERTER)  # fmt: skip
    refused = await _work_of(read_then_scope())
    assert readable[0] == refused[0] == ["docs/a.md"]
    assert readable[2]["out_ch_statements"] == "2"
    assert refused[1:] == readable[1:]
    assert builds == [("decisions",)] * 3


# The item a per-item decision governs from, as its mirror stores it.
_ITEM = "chat://acme/general/1700000000.000100#source-1"


def _decisions_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, held: dict[str, str]
) -> list[tuple[str, ...]]:
    """Decision ends resolved by the decision resolver itself, through the real check of a
    per-item decision (`decision_mirror.admit`), its reads stood in: `held` maps each
    namespace to the decision key it holds, a mirror's a per-item decision of `pub` that
    governs from `_ITEM`, whose list admits the reader. Each record read takes its
    namespace's label scope, as `active_decision_records` does, and the scope built for
    `decisions` alone notes a shadow it lets in, a per-item row it leaves out, a platform
    grant and a check a repeat of the call must pass. The request's label scopes are built
    by the real loader. Returns the targets of each scope built."""
    from server.auth import namespace_labels
    from server.memory.app import decision_ends, decision_mirror
    from server.operations.base import Role

    builds: list[tuple[str, ...]] = []
    body = json.dumps({"outcome": "Use the column store", "scope": "C0456", "origin_item": _ITEM})

    async def built(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        builds.append(targets)
        if targets != ("decisions",):
            return LabelScope(targets=targets)
        request_work.note_platform_access(org, "hr")
        request_work.note_handler_check(org, "hr", Role.VIEWER.name, int(Role.VIEWER))
        return LabelScope(
            targets=targets,
            shadows={"decisions~derived": (7,)},
            left_out=frozenset({(_PER_ITEM_MIRROR, "chat://acme/hr/1#s")}),
        )

    async def active(org: str, ns: str, keys: list[str], **kw: Any) -> list[DecisionRecord]:
        await label_scope.scope(org, [ns])
        return [
            DecisionRecord(k, body, AT, False, "v1", EXTRACTOR_WRITER, None, "derived")
            for k in keys
            if held.get(ns) == k
        ]

    async def guidance(idents: list[Any]) -> dict[Any, dict[str, Any]]:
        return {i: {"status": "active", "sensitivity": "", "tombstoned_at": None} for i in idents}

    async def versions(org: str, ns: str, named: Any) -> list[Any]:
        return []

    async def mirror_of(org: str, collection: str) -> str:
        return _PER_ITEM_MIRROR if collection == "pub" else ""

    async def records(org: str, mirror: str, keys: Any) -> dict[str, dict[str, Any]]:
        return {k: json.loads(body) for k in keys if held.get(mirror) == k}

    async def plan(org: str, collection: str, *, counting: bool) -> Any:
        return SimpleNamespace(sources={(_PER_ITEM_MIRROR, SID): "pub"}, failed=False, unread=False)

    async def opened(plan: Any, collection: str, mirror: str, items: Any) -> set[str]:
        return {k for k, item in items.items() if item == _ITEM}

    async def removals(org: str) -> Any:
        return namespace_labels._Removals(())

    async def with_shadows(org: str, scope: LabelScope, **_: Any) -> LabelScope:
        return scope

    monkeypatch.setattr(item_links_read.decision_ends, "resolve", RESOLVE_DECISIONS)
    monkeypatch.setattr(decision_ends, "active_decision_records", active)
    monkeypatch.setattr(decision_ends, "guidance_heads", guidance)
    monkeypatch.setattr(decision_ends, "decision_record_versions", versions)
    monkeypatch.setattr(decision_ends, "request_narrowed", lambda: False)
    monkeypatch.setattr(decision_mirror, "item_mirror", mirror_of)
    monkeypatch.setattr(decision_mirror, "_records", records)
    monkeypatch.setattr(decision_mirror, "_plan", plan)
    monkeypatch.setattr(decision_mirror, "_open_keys", opened)
    monkeypatch.setattr(label_scope, "scope", _LABEL_SCOPE)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(namespace_labels, "_removals", removals)
    monkeypatch.setattr(namespace_labels, "_scope", built)
    monkeypatch.setattr(namespace_labels, "_with_shadows", with_shadows)
    world.reach.add("decisions")
    world.mirror_sources[(_PER_ITEM_MIRROR, SID)] = "pub"
    return builds


async def _noted(world: LinkWorld) -> dict[str, Any]:
    """What `knowledge.get` of the seed's links serves and leaves on its request: the
    links' targets, what the run's record of its reads takes (`Served`) and what the
    stored answer of an idempotent call keeps (`served_items`, `handler_checks`), the
    platform grants its audit rows name, the per-item rows its `include_per_item` entry
    counts and the notes its `degraded` names."""
    from server.auth import context
    from server.auth.jwt import AuthInfo
    from server.core import per_item_scope
    from server.core.per_item_scope import Items, PerItemScope, Rows
    from server.observability import degradations
    from server.operations.base import Role

    reader = AuthInfo(
        subject="ana",
        org=ORG,
        namespaces=("pub", "decisions"),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )
    counted = PerItemScope(Items.ADMITTED, Rows.ADMITTED, counts=True)
    with request_work.http_owner({}):
        request_work.begin()
        context.set_current_auth(reader)
        try:
            with (
                per_item_scope.bound(counted),
                per_item_scope.counting_rows(),
                request_work.handler_checks_noted(),
                request_work.collect_served() as served,
                degradations.scoped(),
            ):
                graph = await world.get(SEED)
                entry = per_item_scope.applied_entry()
                notes = degradations.current()
            return {
                "targets": targets(graph),
                "items": request_work.served_items(),
                "namespaces": request_work.served_namespaces(),
                "admitted": served.admitted,
                "checks": request_work.handler_checks(),
                "platform": request_work.take_platform_access(),
                "left_out": None if entry is None else entry.left_out,
                "degraded": notes,
            }
        finally:
            context.set_current_auth(None)


async def test_a_dropped_rows_decision_end_leaves_nothing_on_the_request(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when what a links read leaves on its request depends on a row the reader may
    not read: an item it may not read links the seed to a per-item decision whose item's
    list admits the reader, and a decision that a namespace it reads no longer holds
    asserts its lineage toward the seed; the owner check drops both rows. The answer, the run's
    record of its reads, the stored answer of an idempotent call (its items and the checks
    a repeat must pass), the platform grants its audit rows name and its count of per-item
    rows left out are those of a world without those rows, though checking the second
    built the label scope of its namespace. Fails too when the per-item decision is read
    for the dropped row toward it, or an answer that serves a link to it does not note its
    governing item as an item read, or names its mirror."""
    stored = decision_address(_PER_ITEM_MIRROR, "db-choice")
    absent = decision_address("decisions", "cache")
    builds = _decisions_read(
        world, monkeypatch, {_PER_ITEM_MIRROR: "db-choice", "decisions": "db-choice"}
    )
    world.doc("docs/a.md")
    world.link(SEED, SEED, "docs/a.md")
    world.doc("docs/hidden.md")
    world.withheld.add(("pub", "docs/hidden.md"))

    readable = await _noted(world)
    world.link("docs/hidden.md", SEED, stored)
    world.link(absent, SEED, absent, ns="decisions", relation="decided_in",
               asserter=LINEAGE_ASSERTER)  # fmt: skip
    refused = await _noted(world)

    assert ("decisions",) in builds and (_PER_ITEM_MIRROR,) not in builds
    assert readable["targets"] == ["docs/a.md"]
    assert readable["items"] == [] and readable["admitted"] == {}
    assert readable["checks"] == {} and readable["platform"] == []
    assert readable["left_out"] is None
    assert refused == readable

    world.link(SEED, SEED, stored)
    served = await _noted(world)
    assert sorted(served["targets"]) == sorted(["docs/a.md", decision_address("pub", "db-choice")])
    assert served["items"] == [ItemRef(_PER_ITEM_MIRROR, _ITEM)]
    assert "pub" in served["namespaces"] and _PER_ITEM_MIRROR not in served["namespaces"]


def _unread(monkeypatch: pytest.MonkeyPatch, kind: str) -> tuple[str, str, str, str]:
    """The finding records (`record`) or the decisions (`decision`) of `pub` unread, below
    the real resolver of each: two addresses of that kind in `pub`, the note `degraded`
    names and the warning the resolver logs while they cannot be read."""
    from server.knowledge.app import findings
    from server.knowledge.domain.findings import finding_address
    from server.memory.app import decision_ends
    from server.memory.app import records as memory_records

    async def down(*args: Any, **kw: Any) -> Any:
        raise ConnectionError(f"{kind} store down")

    if kind == "record":
        monkeypatch.setattr(memory_records, "target_records", down)
        monkeypatch.setattr(memory_records, "schema_row", down)
        monkeypatch.setattr(findings, "request_narrowed", lambda: False)
        return (
            finding_address("pub", "finding", "k1"),
            finding_address("pub", "finding", "k2"),
            "knowledge: finding_records_unread (ConnectionError)",
            "finding records unread, their links dropped: ConnectionError",
        )

    async def no_heads(idents: Any) -> dict[Any, Any]:
        return {}

    async def no_versions(*args: Any) -> list[Any]:
        return []

    monkeypatch.setattr(item_links_read.decision_ends, "resolve", RESOLVE_DECISIONS)
    monkeypatch.setattr(decision_ends, "active_decision_records", down)
    monkeypatch.setattr(decision_ends, "guidance_heads", no_heads)
    monkeypatch.setattr(decision_ends, "decision_record_versions", no_versions)
    monkeypatch.setattr(decision_ends, "request_narrowed", lambda: False)
    return (
        decision_address("pub", "db-choice"),
        decision_address("pub", "cache"),
        "knowledge: decisions_unread (ConnectionError)",
        "decisions unread, their links dropped: ConnectionError",
    )


async def _unread_answer(
    world: LinkWorld, caplog: pytest.LogCaptureFixture
) -> tuple[list[str], list[str], list[str]]:
    """The targets of the seed's links `knowledge.get` serves in an HTTP request, the notes
    its `degraded` names and the warnings it logs."""
    import logging

    from server.observability import degradations

    caplog.clear()
    with (
        caplog.at_level(logging.WARNING),
        request_work.http_owner({}),
        degradations.scoped(),
    ):
        request_work.begin()
        graph = await world.get(SEED)
        notes = degradations.current()
    return targets(graph), notes, [r.getMessage() for r in caplog.records]


def _hidden_owner(world: LinkWorld) -> None:
    """The seed links to `docs/a.md`, and `docs/hidden.md` is a document the reader may
    not read."""
    world.doc("docs/a.md")
    world.link(SEED, SEED, "docs/a.md")
    world.doc("docs/hidden.md")
    world.withheld.add(("pub", "docs/hidden.md"))


@pytest.mark.parametrize(
    ("kind", "owner"),
    [
        ("record", "docs/hidden.md"),
        ("decision", "docs/hidden.md"),
        ("record", decision_address("pub", "unheld")),
    ],
)
async def test_a_dropped_rows_end_that_cannot_be_read_is_noted_nowhere(
    world: LinkWorld,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kind: str,
    owner: str,
) -> None:
    """Fails when a links read whose finding records or decisions cannot be read names
    that in `degraded` or its log for the end of a row the owner check drops: an item the
    reader may not read (a document, or a decision its namespace does not hold) links the
    seed to a record or a decision. The answer, its notes and its warnings are those of a
    read without that row, which reads no record or decision."""
    end, _, _, _ = _unread(monkeypatch, kind)
    _hidden_owner(world)

    readable = await _unread_answer(world, caplog)
    world.link(owner, SEED, end)
    dropped = await _unread_answer(world, caplog)

    assert readable == (["docs/a.md"], [], [])
    assert dropped == readable


@pytest.mark.parametrize("kind", ["record", "decision"])
async def test_a_served_rows_end_that_cannot_be_read_is_noted_beside_a_dropped_one(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """Fails when the end of a row the reader is served is no longer noted unread, in
    `degraded` and the log, once a row the owner check drops names a second end of its
    kind: the answer, its note and its warning are those of a read without that row."""
    end, other, note, warning = _unread(monkeypatch, kind)
    _hidden_owner(world)
    world.link(SEED, SEED, end)

    served = await _unread_answer(world, caplog)
    world.link("docs/hidden.md", SEED, other)
    beside = await _unread_answer(world, caplog)

    assert served == (["docs/a.md"], [note], [warning])
    assert beside == served


async def test_an_owner_that_could_not_be_checked_stays_noted(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a decision that asserts a row of the seed goes unnoted while the
    decisions cannot be read: the read cannot tell whether that row is one the reader may
    read, so `degraded` and the log name the failure. Fails too when the record at the
    row's other end is read: the row is dropped whatever it holds, so the records, unread
    too, are named nowhere."""
    record, _, _, _ = _unread(monkeypatch, "record")
    decision, _, note, warning = _unread(monkeypatch, "decision")
    _hidden_owner(world)
    world.link(decision, SEED, record)

    assert await _unread_answer(world, caplog) == (["docs/a.md"], [note], [warning])


async def test_the_ends_of_rows_another_readable_item_asserts_are_served(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a record or a decision at the end of a row the owner check keeps goes
    unread: `docs/b.md`, which the reader may read and the read does not start from,
    asserts the seed's links to a record and to a decision, which the read resolves once
    the check has kept those rows, and serves."""
    from server.knowledge.app import findings
    from server.knowledge.app.findings import RecordNode
    from server.knowledge.domain.findings import finding_address, parse_finding_address

    record = finding_address("pub", "finding", "k1")
    decision = decision_address("pub", "db-choice")

    async def resolve_records(org: str, namespaces: Any, addresses: Any) -> dict[str, Any]:
        return {
            a: RecordNode("pub", "The retry loop drops the last page", "") if a == record else None
            for a in addresses
            if parse_finding_address(a) is not None
        }

    monkeypatch.setattr(findings, "resolve_records", resolve_records)
    world.decisions[decision] = ("pub", "Use the column store")
    world.doc("docs/b.md")
    world.link("docs/b.md", SEED, record)
    world.link("docs/b.md", SEED, decision)

    graph = await world.get(SEED)

    assert targets(graph) == sorted([record, decision])
    titles = {n["address"]: n["title"] for n in graph["nodes"]}
    assert (titles[record], titles[decision]) == (
        "The retry loop drops the last page",
        "Use the column store",
    )


@pytest.mark.parametrize("kind", ["record", "decision"])
async def test_the_end_of_a_row_another_readable_item_asserts_is_noted_unread(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """Fails when the end of a row the owner check keeps goes unnoted while it cannot be
    read: `docs/b.md`, which the reader may read and the read does not start from,
    asserts the seed's link to a record or a decision, and `degraded` and the log name
    the failure as for a row the seed asserts."""
    end, _, note, warning = _unread(monkeypatch, kind)
    _hidden_owner(world)
    world.doc("docs/b.md")
    world.link("docs/b.md", SEED, end)

    assert await _unread_answer(world, caplog) == (["docs/a.md"], [note], [warning])


def _decision_statements(
    monkeypatch: pytest.MonkeyPatch, *, held: bool = True, down: str = ""
) -> list[str]:
    """The decision statements below the real resolver: the active records (`records`),
    the extractor's rows (`rows`) and the versions (`versions`), each named in the list
    returned as it is sent. Every key named holds an active record unless not `held`, and
    the statement `down` names raises instead."""
    from server.memory.app import decision_ends

    sent: list[str] = []
    body = json.dumps({"outcome": "Use the column store"})

    def send(statement: str) -> None:
        sent.append(statement)
        if statement == down:
            raise ConnectionError(f"{statement} down")

    async def active(org: str, ns: str, keys: list[str], **kw: Any) -> list[DecisionRecord]:
        send("records")
        return [DecisionRecord(k, body, AT, False, "v2", EXTRACTOR_WRITER, None, "derived")
                for k in keys if held]  # fmt: skip

    async def guidance(idents: list[Any]) -> dict[Any, dict[str, Any]]:
        send("rows")
        return {i: {"status": "active", "sensitivity": "", "tombstoned_at": None} for i in idents}

    async def versions(org: str, ns: str, named: Any) -> list[DecisionRecord]:
        if not named:  # the store sends no statement for no version
            return []
        send("versions")
        return [DecisionRecord(k, body, AT, False, v, EXTRACTOR_WRITER, None, "derived")
                for k, v in named]  # fmt: skip

    monkeypatch.setattr(item_links_read.decision_ends, "resolve", RESOLVE_DECISIONS)
    monkeypatch.setattr(decision_ends, "active_decision_records", active)
    monkeypatch.setattr(decision_ends, "guidance_heads", guidance)
    monkeypatch.setattr(decision_ends, "decision_record_versions", versions)
    monkeypatch.setattr(decision_ends, "request_narrowed", lambda: False)
    return sent


async def test_a_version_seed_reads_its_decision_and_the_version_before_it_at_once(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read from a decision's version, as the chain reads its why side, reads
    the version before it apart from the decision that asserts the `supersedes` row
    between them: that decision's check reads its key, so the version joins that read,
    which sends three decision statements (the records, the extractor's rows and the
    versions), not five over two rounds."""
    sent = _decision_statements(monkeypatch)
    owner = decision_address("pub", "db-choice")
    later, earlier = (decision_address("pub", "db-choice", v) for v in ("v2", "v1"))
    world.link(owner, later, earlier, relation="supersedes", asserter=LINEAGE_ASSERTER)
    scope = await item_links_read.scope_for(ORG, "pub")
    seed = item_links_read.SeedRef("pub", later, later, "pub", (key(ORG, later),))

    got = await links_of(scope, seed, 5)

    assert [link.other_address for link in got.links] == [earlier]
    assert sorted(sent) == ["records", "rows", "versions"]


@pytest.mark.parametrize("down", ["records", "versions"])
async def test_a_version_another_item_links_to_is_not_read_with_its_decision(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, down: str
) -> None:
    """Fails when the version of a decision is read with that decision's check though the
    decision does not assert the row that names it: the decision asserts the seed's
    `decided_in` row, and `docs/hidden.md`, which the reader may not read, links the seed
    to a version of it. The answer, its notes and its warnings are those of a read without
    that row, whether the decision's records cannot be read (its own failure, noted) or
    only the versions read would fail, which no read sends."""
    sent = _decision_statements(monkeypatch, down=down)
    owner = decision_address("pub", "db-choice")
    _hidden_owner(world)
    world.link(owner, SEED, owner, relation="decided_in", asserter=LINEAGE_ASSERTER)

    readable = await _unread_answer(world, caplog)
    world.link("docs/hidden.md", SEED, decision_address("pub", "db-choice", "v0"))
    dropped = await _unread_answer(world, caplog)

    unread = (
        ["docs/a.md"],
        ["knowledge: decisions_unread (ConnectionError)"],
        ["decisions unread, their links dropped: ConnectionError"],
    )
    assert readable == (unread if down == "records" else (sorted(["docs/a.md", owner]), [], []))
    assert dropped == readable
    assert "versions" not in sent


async def test_a_version_its_dropped_decision_asserts_fails_as_that_decision(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a version of a decision whose row the owner check drops goes unread, or
    its failure is named more than once: the decision holds no active record, so its
    `supersedes` row toward the version before it is dropped, and the version, read with
    the decision's check, fails that check, which `degraded` and the log name once."""
    import logging

    from server.observability import degradations

    sent = _decision_statements(monkeypatch, held=False, down="versions")
    owner = decision_address("pub", "db-choice")
    later, earlier = (decision_address("pub", "db-choice", v) for v in ("v2", "v1"))
    world.link(owner, later, earlier, relation="supersedes", asserter=LINEAGE_ASSERTER)
    scope = await item_links_read.scope_for(ORG, "pub")
    seed = item_links_read.SeedRef("pub", later, later, "pub", (key(ORG, later),))

    with caplog.at_level(logging.WARNING), degradations.scoped():
        got = await links_of(scope, seed, 5)
        notes = degradations.current()

    assert got.links == []
    assert notes == ["knowledge: decisions_unread (ConnectionError)"]
    assert [r.getMessage() for r in caplog.records] == [
        "decisions unread, their links dropped: ConnectionError"
    ]
    assert sorted(sent) == ["records", "rows", "versions"]


async def test_a_dropped_rows_per_item_decision_whose_lists_go_unread_is_noted_nowhere(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the check of a per-item decision at the end of a row the owner check
    drops names `knowledge: mirror_unread` in `degraded`: the plan the check prepares for
    the decision's mirror fails at its first read, and the answer and what it leaves on
    its request are those of a read without that row. A row of the seed's own toward the
    decision keeps the note."""
    from dataclasses import replace

    from server.core import per_item_scope
    from server.memory.app import decision_mirror

    async def down(*args: Any, **kw: Any) -> Any:
        raise ConnectionError("grants unread")

    async def plan(org: str, collection: str, *, counting: bool) -> Any:
        # The check's own plan, prepared as `decision_mirror._plan` prepares it.
        checks = replace(per_item_scope.current(), checks_rows=True)
        with per_item_scope.bound(checks), private_work():
            return await _PREPARE(org, [collection])

    stored = decision_address(_PER_ITEM_MIRROR, "db-choice")
    _decisions_read(world, monkeypatch, {_PER_ITEM_MIRROR: "db-choice"})
    monkeypatch.setattr(decision_mirror, "_plan", plan)
    monkeypatch.setattr(source_access, "check_authorized", down)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    _hidden_owner(world)

    readable = await _noted(world)
    world.link("docs/hidden.md", SEED, stored)
    dropped = await _noted(world)
    assert (readable["targets"], readable["degraded"]) == (["docs/a.md"], [])
    assert dropped == readable

    world.link(SEED, SEED, stored)
    served = await _noted(world)
    assert (served["targets"], served["degraded"]) == (["docs/a.md"], ["knowledge: mirror_unread"])


async def test_a_dropped_rows_end_is_read_and_checked_by_none(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a links read reads or checks the item at the other end of a row its
    owner check drops: a copy and a document the reader may not read link the seed to a
    copy and a document, and no head read names either end, nor is the reach or the plan
    asked about one, so no count, failure or note of their reads and checks follows those
    rows. A check of the end copy that would fail its plan fails none: a copy the reader
    reads that links to the seed is served. Once the reader reads the asserting items,
    both ends are read and checked."""
    sid = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
    world.mirror_sources[("acl-1", sid)] = "pub"
    hidden, end, shown = (f"drive/{name}#{sid}" for name in ("hidden", "notes", "shown"))
    for uri in (hidden, end, shown):
        world.doc(uri, ns="acl-1", tags=(f"source-id:{sid}",))
    world.admitted |= {("acl-1", end), ("acl-1", shown)}
    world.link(hidden, SEED, "drive/notes", ns="acl-1")
    world.link(shown, "drive/shown", SEED, ns="acl-1")
    _hidden_owner(world)
    world.doc("docs/end.md")
    world.link("docs/hidden.md", SEED, "docs/end.md")
    asked: list[tuple[str, str]] = []
    checked: list[tuple[str, str]] = []

    async def readable(org: str, wanted: Any, **kw: Any) -> set[tuple[str, str]]:
        wanted = list(wanted)
        asked.extend(wanted)
        return await world.readable(org, wanted, **kw)

    async def prepare(org: str, namespaces: list[str], **kw: Any) -> Any:
        plan = await world.prepare(org, namespaces, **kw)
        admits = plan.check

        async def check(candidates: list[dict[str, Any]], *, live: bool = True) -> list[Any]:
            got = [(c["namespace"], c["source_uri"]) for c in candidates]
            checked.extend(got)
            if ("acl-1", end) in got:  # a check that reads the end copy fails its plan
                plan.failed = True
                return []
            return list(await admits(candidates, live=live))

        plan.check = check
        return plan

    monkeypatch.setattr(item_links_read.link_targets, "readable_rows", readable)
    monkeypatch.setattr(item_links_read.source_access, "prepare", prepare)

    assert targets(await world.get(SEED)) == ["docs/a.md", "drive/shown"]
    assert ("pub", "docs/end.md") not in asked and ("acl-1", end) not in checked
    assert not {("pub", "docs/end.md"), ("acl-1", end)} & _heads_read(world)

    world.admitted.add(("acl-1", hidden))
    world.withheld.clear()
    asked.clear()
    world.head_reads.clear()
    await world.get(SEED)
    assert ("pub", "docs/end.md") in asked and ("acl-1", end) in checked
    assert {("pub", "docs/end.md"), ("acl-1", end)} <= _heads_read(world)


def _heads_read(world: LinkWorld) -> set[tuple[str, str]]:
    """Every head the world's head reads named."""
    return {(ns, uri) for ns, uris in world.head_reads for uri in uris}


async def test_a_dropped_rows_end_key_gets_no_alias_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a links read reads the aliases of the key at the other end of a row its
    owner check drops: a document the reader may not read links the seed to `docs/end.md`,
    and no alias read names that address's key, while the key of the seed's own link's end
    is read. Once the reader may read the asserting document, the key is read."""
    _hidden_owner(world)
    world.doc("docs/end.md")
    world.link("docs/hidden.md", SEED, "docs/end.md")
    keys: list[int] = []

    async def alias_rows(org: str, read: Any, owners: Any, **kw: Any) -> list[Any]:
        keys.extend(read)
        return await world.alias_rows(org, read, owners, **kw)

    monkeypatch.setattr(item_links_read.store, "alias_rows", alias_rows)
    end, shown = key(ORG, "docs/end.md"), key(ORG, "docs/a.md")

    assert targets(await world.get(SEED)) == ["docs/a.md"]
    assert shown in keys and end not in keys

    world.withheld.clear()
    keys.clear()
    assert targets(await world.get(SEED)) == ["docs/a.md", "docs/end.md"]
    assert end in keys


async def test_a_failed_check_at_a_kept_rows_end_keeps_the_owner_admitted_before_it(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a check that fails at the end copy of a row the owner check kept takes
    the owners that check admitted with it: a copy the reader may read links the seed to
    a document and to a second copy, whose check fails the plan. The copy owner was
    admitted in the round before, so its link to the document is served and the link to
    the failed copy is not; a single check of the owner and both ends would drop both."""
    sid = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
    world.mirror_sources[("acl-1", sid)] = "pub"
    owner, end = f"drive/owner#{sid}", f"drive/end#{sid}"
    for uri in (owner, end):
        world.doc(uri, ns="acl-1", tags=(f"source-id:{sid}",))
    world.admitted |= {("acl-1", owner), ("acl-1", end)}
    world.doc("docs/end.md")
    world.link(owner, SEED, "docs/end.md", ns="acl-1")
    world.link(owner, SEED, "drive/end", ns="acl-1")
    checks: list[list[tuple[str, str]]] = []

    async def prepare(org: str, namespaces: list[str], **kw: Any) -> Any:
        plan = await world.prepare(org, namespaces, **kw)
        admits = plan.check

        async def check(candidates: list[dict[str, Any]], *, live: bool = True) -> list[Any]:
            checks.append([(c["namespace"], c["source_uri"]) for c in candidates])
            if ("acl-1", end) in checks[-1]:  # a check that reads the end copy fails its plan
                plan.failed = True
                return []
            return list(await admits(candidates, live=live))

        plan.check = check
        return plan

    monkeypatch.setattr(item_links_read.source_access, "prepare", prepare)

    assert targets(await world.get(SEED)) == ["docs/end.md"]
    assert checks == [[("acl-1", owner)], [("acl-1", end)]]


async def test_an_alias_names_its_item_only_once_its_asserter_is_admitted(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a links read reads or checks the item an alias names before the check
    of the item asserting the alias admitted it: an item the reader may read links an old
    address to the seed, and a copy the reader may not read maps that address to a copy
    the reader may read, which is neither read nor checked, so the link names nothing.
    Once the reader may read the asserting copy, the named copy is read and checked in a
    third round, after the owner's and the asserter's."""
    sid = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
    world.mirror_sources[("acl-1", sid)] = "pub"
    asserter, named = f"drive/asserter#{sid}", f"drive/new#{sid}"
    for uri in (asserter, named):
        world.doc(uri, ns="acl-1", tags=(f"source-id:{sid}",))
    world.admitted.add(("acl-1", named))
    world.doc("docs/owner.md")
    world.link("docs/owner.md", "docs/old.md", SEED)
    world.alias("docs/old.md", "drive/new", ns="acl-1", reason="moved", owner=asserter)
    checks: list[list[tuple[str, str]]] = []

    async def prepare(org: str, namespaces: list[str], **kw: Any) -> Any:
        plan = await world.prepare(org, namespaces, **kw)
        admits = plan.check

        async def check(candidates: list[dict[str, Any]], *, live: bool = True) -> list[Any]:
            checks.append([(c["namespace"], c["source_uri"]) for c in candidates])
            return list(await admits(candidates, live=live))

        plan.check = check
        return plan

    monkeypatch.setattr(item_links_read.source_access, "prepare", prepare)

    assert targets(await world.get(SEED)) == []
    assert ("acl-1", named) not in _heads_read(world)
    assert checks == [[("acl-1", asserter)]]

    world.admitted.add(("acl-1", asserter))
    world.head_reads.clear()
    checks.clear()
    assert targets(await world.get(SEED)) == ["drive/new"]
    assert checks == [[("acl-1", asserter)], [("acl-1", named)]]
    order = [
        next(i for i, (ns, uris) in enumerate(world.head_reads) if ns == at[0] and at[1] in uris)
        for at in (("pub", "docs/owner.md"), ("acl-1", asserter), ("acl-1", named))
    ]
    assert order == sorted(set(order))  # the owner's, the asserter's, then the named copy's


@pytest.mark.parametrize("judged_after_a_read", [False, True])
async def test_a_links_read_loads_and_checks_no_item_the_request_judged(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, judged_after_a_read: bool
) -> None:
    """Fails when a label scope a links read builds, over the namespaces it reads or for
    the decision asserting a row it drops, loads and checks again the items of a set the
    request's own scope judged, before the request's first links read or after it
    (`judged_after_a_read`: a scope of a namespace the first read's did not cover): a check
    that fails the second time, as a plan whose read fails does, would mark the request as
    one that read a mirror, note it degraded, mark its answer the server's and leave its
    per-item entry with no count, where a read without that row does none of it. Fails too
    when a links read charges the set to its bound of item rows other than once, past
    which it is refused."""
    from server.auth import context, namespace_labels
    from server.auth.jwt import AuthInfo
    from server.auth.namespace_labels import ShadowSet
    from server.core import per_item_scope
    from server.core.label_scope import ItemRef, ItemsChecked
    from server.core.per_item_scope import Items, PerItemScope, Rows
    from server.observability import degradations
    from server.operations.base import Role

    carried = ShadowSet(31, ("decisions#0",), 131, 2)
    items = [ItemRef(_PER_ITEM_MIRROR, f"https://docs.example.com/{n}") for n in "ab"]
    loads: list[list[int]] = []
    checks: list[list[ItemRef]] = []

    async def read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        loads.append(list(ids))
        return [(i, item.mirror, item.source_uri) for i in ids for item in items]

    async def check(org: str, asked: Any) -> ItemsChecked:
        checks.append(list(asked))
        if len(checks) > 1:
            # As a plan whose read fails marks the request and notes it degraded.
            degradations.partial("knowledge", "mirror_unread")
            request_work.mark_mirrored()
            raise RuntimeError("the source's lists are unread")
        return ItemsChecked(frozenset(asked))

    async def removals(org: str) -> Any:
        return namespace_labels._Removals(())

    async def built(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        return LabelScope(targets=targets)

    async def with_shadows(org: str, scope: LabelScope, **_: Any) -> LabelScope:
        # The decisions' shadow holds a set that carries items.
        if "decisions" in (scope.targets or ()):
            await namespace_labels._readable_item_sets(org, [carried], with_items=False)
        return scope

    resolve = item_links_read.decision_ends.resolve

    async def decisions(org: str, namespaces: Any, addresses: Any, **kw: Any) -> Any:
        # As `active_decision_records` does, a decision is read under its namespace's
        # scope, whether or not the namespace holds it.
        named = {r.namespace for a in addresses if (r := parse_decision_address(a)) is not None}
        for ns in sorted(named & set(namespaces)):
            await label_scope.scope(org, [ns])
        return await resolve(org, namespaces, addresses, **kw)

    # A decision the namespace no longer holds, whose lineage row the owner check drops.
    decision = decision_address("decisions", "db-choice")
    world.reach.add("decisions")
    world.doc("docs/a.md")
    world.link(SEED, SEED, "docs/a.md")
    scope = await item_links_read.scope_for(ORG, "pub")
    monkeypatch.setattr(label_scope, "scope", _LABEL_SCOPE)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(label_scope, "_item_check", check)
    # The request's own scope loads the whole bound.
    monkeypatch.setattr(label_scope, "LABEL_ITEM_ROWS_LOADED_MAX", carried.item_count)
    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    monkeypatch.setattr(namespace_labels, "_removals", removals)
    monkeypatch.setattr(namespace_labels, "_scope", built)
    monkeypatch.setattr(namespace_labels, "_with_shadows", with_shadows)
    monkeypatch.setattr(item_links_read.decision_ends, "resolve", decisions)
    reader = AuthInfo(
        subject="ana",
        org=ORG,
        namespaces=("pub", "decisions"),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )

    # A seed no link joins to the decision.
    first = item_links_read.SeedRef(
        "pub", "docs/a.md", "docs/a.md", "pub", (key(ORG, "docs/a.md"),)
    )
    bounds: list[int] = []

    async def answered() -> tuple[Any, ...]:
        checks.clear()
        with request_work.http_owner({}):
            bag = request_work.begin()
            degradations.begin()
            context.set_current_auth(reader)
            try:
                with per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)):
                    request_work.note_ch_summary(dict(_OWN))
                    # The request's own scope over what it reads, as `scope_for` builds it.
                    if judged_after_a_read:
                        await label_scope.scope(ORG, ["pub"])
                        await links_of(scope, first, 1)
                        await label_scope.scope(ORG, ["decisions"])
                    else:
                        await label_scope.scope(ORG, ["decisions", "pub"])
                    got = await links_of(scope, seed_ref(), 1)
                    uncounted = per_item_scope.uncounted()
                    # The item rows the links reads' own memo holds charged.
                    apart = request_work.kept_apart(item_links_read._APART)
                    bounds.append(apart.principal.own[1].loaded if apart else -1)
            finally:
                context.set_current_auth(None)
            header = server_timing_header(9, 8, narrowed=False)
        shown = sorted(link.other_address for link in got.links)
        return (
            shown,
            header,
            bag.mirror_marked,
            bag.answered_unverified,
            uncounted,
            degradations.current(),
        )

    readable = await answered()
    world.link(decision, SEED, decision, ns="decisions", relation="decided_in",
               asserter=LINEAGE_ASSERTER)  # fmt: skip
    refused = await answered()
    assert readable == (["docs/a.md"], _OWN_TIMING, False, False, False, [])
    assert refused == readable
    assert (loads, checks, bounds) == ([[131]] * 2, [items], [carried.item_count] * 2)


async def test_a_scope_that_binds_a_mirror_is_marked_whatever_rows_its_checks_drop(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row the owner check drops changes whether the request is marked as one
    that read a mirror: the scope's plan binds the mirror that holds a per-item decision,
    which marks the request when it is prepared, so a read with a dropped row toward that
    decision and one without it are both marked."""
    from server.memory.app.decision_ends import DecisionEnd

    world.mirror_sources[(_PER_ITEM_MIRROR, SID)] = "pub"
    stored = decision_address(_PER_ITEM_MIRROR, "db-choice")
    shown = decision_address("pub", "db-choice")
    end = DecisionEnd(
        _PER_ITEM_MIRROR,
        "Use the column store",
        "derived",
        shown="pub",
        shown_address=shown,
        access="per_item",
    )

    async def resolve(
        org: str, namespaces: Any, addresses: Any, *, mirrors: Any = None
    ) -> dict[str, DecisionEnd | None]:
        # As `decision_mirror.admit` does, the check admits the decision once it marks.
        admitted = (mirrors or {}).get(_PER_ITEM_MIRROR) in namespaces
        return {
            a: end if a == stored and admitted and request_work.mark_mirrored() else None
            for a in addresses
            if parse_decision_address(a) is not None
        }

    monkeypatch.setattr(item_links_read.decision_ends, "resolve", resolve)
    world.doc("docs/a.md")
    world.link(SEED, SEED, "docs/a.md")
    world.doc("docs/hidden.md")
    world.withheld.add(("pub", "docs/hidden.md"))

    async def answered() -> tuple[int, str, bool]:
        with request_work.http_owner({}):
            bag = request_work.begin()
            request_work.note_ch_summary(dict(_OWN))
            scope = await item_links_read.scope_for(ORG, "pub")
            got = await links_of(scope, seed_ref(), 5)
            header = server_timing_header(9, 8, narrowed=False)
        return len(got.links), header, bag.mirror_marked

    readable = await answered()
    world.link("docs/hidden.md", SEED, stored)
    dropped = await answered()
    assert readable == dropped == (1, "app;dur=9, handler;dur=8", True)


# The item of the mirror the per-item decision at `db-choice` governs from.
_GOVERNS = "chat://acme/general/1700000000.000100#source-1"


def _admitted_per_item_decision(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, *, status: str = "active"
) -> str:
    """The real decision resolver and admission check over the mirror of `pub`, whose
    decision at `db-choice` governs from `_GOVERNS`, an item whose list admits the reader
    (`decision_mirror.admit`; the plan, the decision's record and row and the item's list
    stood in). The decision's row is in `status`: `rejected` marks it wrong, so it resolves
    to nothing past its check (`decision_ends._of_namespace`). Each read of its records
    sends a statement. Its stored address."""
    from server.memory.app import decision_ends, decision_mirror

    body = json.dumps({"outcome": "Use the column store"})

    async def active(org: str, ns: str, keys: list[str], **kw: Any) -> list[DecisionRecord]:
        return [
            DecisionRecord(k, body, AT, False, "v1", EXTRACTOR_WRITER, None, "derived")
            for k in keys
        ]

    async def guidance(idents: list[Any]) -> dict[Any, dict[str, Any]]:
        return {i: {"status": status, "sensitivity": "", "tombstoned_at": None} for i in idents}

    async def versions(org: str, ns: str, named: Any) -> list[Any]:
        return []

    async def item_mirror(org: str, collection: str) -> str:
        return _PER_ITEM_MIRROR

    async def plan(org: str, collection: str, *, counting: bool) -> Any:
        sources = {(_PER_ITEM_MIRROR, SID): "pub"}
        return SimpleNamespace(sources=sources, failed=False, unread=False)

    async def records(org: str, mirror: str, keys: Any) -> dict[str, dict[str, str]]:
        return {k: {"scope": "C0456", "origin_item": _GOVERNS} for k in keys}

    async def opened(plan: Any, collection: str, mirror: str, items: Any) -> set[str]:
        return set(items)

    world.mirror_sources[(_PER_ITEM_MIRROR, SID)] = "pub"
    monkeypatch.setattr(item_links_read.decision_ends, "resolve", RESOLVE_DECISIONS)
    monkeypatch.setattr(decision_ends, "request_narrowed", lambda: False)
    monkeypatch.setattr(decision_ends, "active_decision_records", _counted(active))
    monkeypatch.setattr(decision_ends, "guidance_heads", guidance)
    monkeypatch.setattr(decision_ends, "decision_record_versions", versions)
    monkeypatch.setattr(decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(decision_mirror, "_plan", plan)
    monkeypatch.setattr(decision_mirror, "_records", records)
    monkeypatch.setattr(decision_mirror, "_open_keys", opened)
    return decision_address(_PER_ITEM_MIRROR, "db-choice")


async def _noted_with_figures(world: LinkWorld, **links: Any) -> tuple[Any, ...]:
    """The seed's links, with `links`, as `knowledge.get` answers them in an HTTP request
    that sends one statement of its own first: the graph, what the run's record of the
    reader's reads takes, the statements counted, the `Server-Timing` and the ledger row's
    figures."""
    with request_work.http_owner({}):
        bag = request_work.begin()
        with request_work.collect_served() as served:
            request_work.note_ch_summary(dict(_OWN))
            graph = await world.get(SEED, **links)
        header = server_timing_header(9, 8, narrowed=False)
    return graph, served, bag.ch_statements, header, request_work_columns(bag)


@pytest.mark.parametrize("hidden", ["marked_wrong", "other_end_unread"])
async def test_a_per_item_decision_the_answer_does_not_serve_notes_no_item(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """Fails when a per-item decision whose item's list admits the reader, which a links
    answer does not serve, notes the item it governs from on the run's record of the
    reader's reads: one marked wrong, which resolves to nothing past its check
    (`marked_wrong`), and one asserting a link whose other end the reader may not read
    (`other_end_unread`). Each answers as a read with no such link: the same graph, items,
    namespaces and removals served, statements, `Server-Timing` and ledger figures."""
    status = "rejected" if hidden == "marked_wrong" else "active"
    stored = _admitted_per_item_decision(world, monkeypatch, status=status)
    world.doc("docs/a.md")
    world.link(SEED, SEED, "docs/a.md")
    world.doc("docs/secret.md")
    world.withheld.add(("pub", "docs/secret.md"))

    none = await _noted_with_figures(world)
    if hidden == "marked_wrong":
        world.link(SEED, SEED, stored)
    else:
        world.link(stored, SEED, "docs/secret.md", ns=_PER_ITEM_MIRROR)
    assert await _noted_with_figures(world) == none
    graph, served, statements, header, _ = none
    assert targets(graph) == ["docs/a.md"] and served.items == set()
    assert (statements, header) == (1, "app;dur=9, handler;dur=8")


@pytest.mark.parametrize("noted_as", ["asserter", "counted"])
async def test_a_per_item_decision_the_answer_serves_or_counts_is_noted_as_a_read_of_its_item(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, noted_as: str
) -> None:
    """Fails when a per-item decision whose link a links answer serves or counts is not
    noted as a read of the item it governs from, under the collection that shows it: as
    the item asserting a served link (`asserter`), and as the end of a link past the
    seed's `limit`, which the answer counts in the seed's cut but does not serve
    (`counted`). A write drawn from the answer would then reach people that item's list
    does not admit."""
    from server.core.label_scope import ItemRef

    stored = _admitted_per_item_decision(world, monkeypatch)
    world.doc("docs/b.md")
    if noted_as == "asserter":
        world.link(stored, SEED, "docs/b.md", ns=_PER_ITEM_MIRROR)
        links: dict[str, Any] = {}
    else:
        world.link(SEED, SEED, "docs/b.md")
        world.link(SEED, SEED, stored)
        links = {"limit": 1}
    graph, served, *_ = await _noted_with_figures(world, **links)
    assert targets(graph) == ["docs/b.md"]
    if noted_as == "counted":
        assert graph["nodes"][0]["cut"]
    assert served.items == {ItemRef(_PER_ITEM_MIRROR, _GOVERNS)}
    assert "pub" in served.namespaces and _PER_ITEM_MIRROR not in served.namespaces


async def test_a_links_read_that_raises_keeps_the_mark_of_a_check_it_could_not_verify(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a check that could not verify, noted inside a links read whose failure
    it swallowed, leaves the request unmarked once a later statement of the read raises:
    a caller that swallows the error (a closure, a search's expansion) answers with less,
    and the answer is the server's."""
    resolve = item_links_read.decision_ends.resolve

    async def noted(*args: Any, **kw: Any) -> Any:
        fail_closed.note_answered_unverified()
        return await resolve(*args, **kw)

    async def unread(*args: Any, **kw: Any) -> Any:
        raise RuntimeError("alias rows unread")

    monkeypatch.setattr(item_links_read.decision_ends, "resolve", noted)
    monkeypatch.setattr(item_links_read.store, "alias_rows", unread)
    world.doc("docs/a.md")
    world.link(SEED, SEED, "docs/a.md")
    scope = await item_links_read.scope_for(ORG, "pub")
    with request_work.http_owner({}):
        bag = request_work.begin()
        with pytest.raises(RuntimeError, match="alias rows unread"):
            await links_of(scope, seed_ref(), 1)
    assert bag.answered_unverified is True


async def test_placing_a_hit_counts_no_head_the_reader_may_not_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the head read that places a search hit before its links are read counts
    in the request: the hit's first candidate is its namespace's own document at its
    address, which may be one the reader may not read where the search served a shadow's
    document or a copy, and its rows and bytes would tell it from an address that holds
    none."""
    counted = _counted(world.owned_alias_addresses)

    async def aliases(org: str, owners: Any, **kw: Any) -> Any:
        # The store sends no statement for no item.
        return await (counted if owners else world.owned_alias_addresses)(org, owners, **kw)

    monkeypatch.setattr(item_links_read.documents, "head_columns", _counted(world.head_columns))
    monkeypatch.setattr(item_links_read.store, "owned_alias_addresses", aliases)
    scope = await item_links_read.scope_for(ORG, "pub")
    follows = {"pub": item_links_read.Following(relations.index(()))}

    async def expanded(uri: str) -> list[Any]:
        hit = item_links_read.HitAt("pub", uri)
        [got] = await item_links_read.expand(scope, [hit], ExpandLinks(), 1, follows)
        return list(got.linked)

    reads = len(world.head_reads)
    missing = await _work_of(expanded("docs/x.md"))
    world.doc("docs/x.md")
    world.withheld.add(("pub", "docs/x.md"))
    hidden = await _work_of(expanded("docs/x.md"))
    assert len(world.head_reads) - reads == 2
    assert hidden == missing
    assert missing[1] == _OWN_TIMING
    # The alias read of a hit placed at an item the reader is served is the request's own.
    world.doc("docs/y.md")
    served = await _work_of(expanded("docs/y.md"))
    assert served[2]["out_ch_statements"] == "2"


@pytest.mark.parametrize("read", ["seed_refs", "linked_to"])
async def test_a_hidden_starting_item_costs_what_a_missing_one_does(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Fails when the head read that finds the item a links read starts from, or the
    check of the head it found, counts in the request: a hidden item's head is read, and
    the reader's reach of its namespace and the copies withheld there are read, before
    the check refuses it, so their rows and bytes would tell it from an address that
    holds no item, whose read finds none and checks nothing. Both the seeds of a
    tracker's edges (`seed_refs`) and a search's `linked_to` item (`link_filters._seed`)
    answer no seed, with the `Server-Timing` and the ledger row's figures of the
    request's one statement of its own."""
    from server.knowledge.app import link_filters

    async def reach(org: str, namespace: str, role: Any = None) -> bool:
        return namespace in world.reach

    async def served(org: str, namespace: str, uris: Any, **_: Any) -> list[str]:
        return [u for u in uris if (namespace, u) not in world.withheld]

    checks: list[str] = []

    def asked(check: Any) -> Any:
        async def call(org: str, namespace: str, *args: Any, **kw: Any) -> Any:
            checks.append(namespace)
            return await check(org, namespace, *args, **kw)

        return _counted(call)

    monkeypatch.setattr(item_links_read.documents, "head_columns", _counted(world.head_columns))
    monkeypatch.setattr(link_targets, "readable_rows", _READABLE_ROWS)
    monkeypatch.setattr(link_targets, "row_reach", asked(reach))
    monkeypatch.setattr(link_targets.copy_freshness, "served", asked(served))
    world.doc("docs/hidden.md")
    world.withheld.add(("pub", "docs/hidden.md"))
    scope = await item_links_read.scope_for(ORG, "pub")

    async def seeded(uri: str) -> list[Any]:
        if read == "linked_to":
            seed = await link_filters._seed(scope, uri, "pub")
            return [] if seed is None else [seed]
        return (await item_links_read.seed_refs(scope, [("pub", uri)]))[0]

    reads = len(world.head_reads)
    hidden = await _work_of(seeded("docs/hidden.md"))
    assert checks == ["pub", "pub"]
    missing = await _work_of(seeded("docs/missing.md"))
    assert checks == ["pub", "pub"]
    assert len(world.head_reads) - reads == 2
    assert hidden[0] == missing[0] == []
    assert hidden[1:] == missing[1:]
    assert hidden[1] == _OWN_TIMING and hidden[2]["out_ch_statements"] == "1"


async def test_an_entity_end_is_unresolved_and_a_deleted_one_gone(world: LinkWorld) -> None:
    world.doc("docs/old.md", deleted=True)
    world.doc("docs/new.md", revision=3)
    world.link(SEED, SEED, "entity:error_code/62")
    world.link(SEED, SEED, "docs/old.md", at=AT - timedelta(minutes=1))
    world.link(
        SEED, SEED, "docs/new.md", attributes={"revision": "2"}, at=AT - timedelta(minutes=2)
    )

    nodes = {n["address"]: n for n in (await world.get(SEED))["nodes"][1:]}

    assert nodes["entity:error_code/62"]["state"] == "unresolved"
    assert nodes["entity:error_code/62"]["kind"] == "error_code"
    assert (
        nodes["entity:error_code/62"]["title"] == ""
        and nodes["entity:error_code/62"]["namespace"] == ""
    )
    assert nodes["docs/old.md"]["state"] == "gone"
    assert nodes["docs/new.md"]["state"] == "revised"


async def test_a_board_end_is_an_unresolved_board_and_another_unstored_end_dropped(
    world: LinkWorld,
) -> None:
    """Fails when a board listing's member link is dropped for want of an item at the
    board's address, or when any other address no item holds is served."""
    board = "github://acme/projects/7"
    world.link(SEED, SEED, board, relation="member_of")
    world.link(SEED, SEED, "github://acme/projects/7/views/1", relation="member_of")
    world.link(SEED, SEED, "docs/never.md")

    nodes = {n["address"]: n for n in (await world.get(SEED))["nodes"][1:]}

    assert list(nodes) == [board]
    assert (nodes[board]["state"], nodes[board]["kind"]) == ("unresolved", "board")
    assert (nodes[board]["title"], nodes[board]["namespace"]) == ("", "")


async def test_a_revision_attribute_that_is_not_ascii_digits_names_no_revision(
    world: LinkWorld,
) -> None:
    """Fails when a link's `revision` attribute is read with `str.isdigit` alone, which
    passes digits `int` refuses: the read would raise, where a link whose attribute is no
    number names no revision and its item reads live."""
    world.doc("docs/new.md", revision=3)
    world.link(SEED, SEED, "docs/new.md", attributes={"revision": "\u00b2"})

    nodes = {n["address"]: n for n in (await world.get(SEED))["nodes"][1:]}

    assert nodes["docs/new.md"]["state"] == "live"


async def test_a_retired_owners_links_vanish_and_a_link_toward_it_reads_gone(
    world: LinkWorld,
) -> None:
    """Fails when an owner is read by its deleted head: the rows of an item retired before
    its links are retracted would still be served and counted."""
    world.doc("docs/o.md", deleted=True)  # retired, its link rows not yet retracted
    world.doc("docs/l.md")
    for t in ("docs/t.md", "docs/u.md"):
        world.doc(t)
    world.link("docs/o.md", SEED, "docs/t.md", relation="mentions")
    world.link("docs/l.md", SEED, "docs/u.md", relation="mentions")
    world.link(SEED, SEED, "docs/o.md", at=AT - timedelta(minutes=1))

    graph = await world.get(SEED)

    assert [(e["relation"], e["to"]) for e in graph["edges"]] == [
        ("mentions", "docs/u.md"),
        ("references", "docs/o.md"),
    ]
    assert graph["nodes"][0]["degree"] == 2
    assert {n["address"]: n["state"] for n in graph["nodes"][1:]}["docs/o.md"] == "gone"


async def test_an_end_is_found_in_the_namespace_of_any_item_asserting_it(
    world: LinkWorld,
) -> None:
    """Fails when an end is looked for in one asserting row's namespace alone: the row of
    `zeta`, last in key order, would decide, and the link toward T, stored in `team`,
    would be dropped for both its asserters."""
    world.reach |= {"team", "zeta"}
    world.doc("docs/t.md", ns="team")
    world.doc("docs/a.md", ns="team")
    world.doc("docs/z.md", ns="zeta")
    world.link("docs/a.md", SEED, "docs/t.md", ns="team", asserter="person:a")
    world.link("docs/z.md", SEED, "docs/t.md", ns="zeta", asserter="person:z")

    graph = await world.get(SEED)

    assert [(e["to"], e["asserters"]) for e in graph["edges"]] == [
        ("docs/t.md", ["person:a", "person:z"]),
    ]
    assert graph["nodes"][1]["namespace"] == "team"


async def test_an_unreadable_asserter_never_decides_where_an_end_is_found(
    world: LinkWorld,
) -> None:
    """Fails when an end is looked for in the namespace of an item the reader cannot
    read: that item's row would find T in `team` for a readable link of `pub`, and the
    answer would tell the reader that the item exists."""
    world.reach.add("team")
    world.doc("docs/t.md", ns="team")
    world.doc("docs/r.md")
    world.doc("docs/hidden.md", ns="team")
    world.withheld.add(("team", "docs/hidden.md"))
    world.link("docs/r.md", SEED, "docs/t.md", asserter="person:r")
    without = await world.get(SEED)

    world.link("docs/hidden.md", SEED, "docs/t.md", ns="team", asserter="person:h")

    assert without["edges"] == [] and await world.get(SEED) == without


async def test_an_end_is_looked_for_by_the_asserters_of_its_own_link(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an end is looked for by every row naming it on the page: T, stored in
    `team` alone, would be found for the link `zeta` asserts when the link `team`
    asserts shares its page and dropped when it does not, so the page size would decide
    which links a read serves."""
    world.reach |= {"team", "zeta"}
    world.doc("docs/t.md", ns="team")
    world.doc("docs/a.md", ns="team")
    world.doc("docs/z.md", ns="zeta")
    world.link("docs/z.md", SEED, "docs/t.md", ns="zeta", relation="mentions")
    world.link("docs/a.md", SEED, "docs/t.md", ns="team")
    for i in range(11):  # between the two in key order, toward items the reader cannot read
        world.doc(f"docs/n{i:02d}.md", ns="restricted")
        world.link(SEED, SEED, f"docs/n{i:02d}.md", relation="notes")
    scope = await item_links_read.scope_for(ORG, "pub")

    async def read() -> list[tuple[str, str]]:
        seed = seed_ref()
        got = await links_of(scope, seed, 5)
        return [(link.relation, link.other_address) for link in got.links]

    wide = await read()
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 10)
    world.pages.clear()

    assert await read() == wide == [("references", "docs/t.md")]
    assert len(world.pages) == 2  # the narrow read holds the two links on two pages


@pytest.mark.parametrize("last_first", [False, True])
async def test_an_end_is_looked_for_in_its_asserters_namespaces_in_one_order(
    world: LinkWorld, last_first: bool
) -> None:
    """Fails when an end is looked for in its asserters' namespaces in the order their
    rows arrived: X, stored in `alpha` and in `zeta`, would be found in `zeta` when the
    row at the seed's own key comes before the one at its alias's key, and in `alpha`
    when the rows come the other way, so the order of a statement's rows would decide
    which item a link names."""
    world.last_first = last_first
    world.reach |= {"alpha", "zeta"}
    world.alias("kb/seed", SEED, reason="lookup_form")
    for ns in ("alpha", "zeta"):
        world.doc("docs/x.md", ns=ns, title=f"X of {ns}")
        world.doc(f"docs/{ns}.md", ns=ns)
    world.link("docs/zeta.md", SEED, "docs/x.md", ns="zeta", asserter="person:z")
    world.link("docs/alpha.md", "kb/seed", "docs/x.md", ns="alpha", asserter="person:a")

    graph = await world.get(SEED)

    assert [(e["to"], e["asserters"]) for e in graph["edges"]] == [
        ("docs/x.md", ["person:a", "person:z"]),
    ]
    assert (graph["nodes"][1]["namespace"], graph["nodes"][1]["title"]) == ("alpha", "X of alpha")


async def test_a_document_pushed_into_a_third_namespace_resolves_on_the_next_read(
    world: LinkWorld,
) -> None:
    """T is pushed into `team` after the link `pub` asserts toward its address: `team` is
    neither the asserter's namespace nor the seed's, so T is found there only through
    the lookup alias of its own address that it owns. A reader of `pub` alone gets the
    graph of a world without T."""
    world.link(SEED, SEED, "docs/t.md")
    alone = await world.get(SEED)
    world.reach.add("team")
    assert (await world.get(SEED))["edges"] == []

    world.doc("docs/t.md", ns="team", title="T")
    world.alias("docs/t.md", "docs/t.md", ns="team", reason="lookup_form")

    graph = await world.get(SEED)
    assert targets(graph) == ["docs/t.md"]
    node = graph["nodes"][1]
    assert (node["namespace"], node["title"], node["state"]) == ("team", "T", "live")
    world.reach.discard("team")
    assert await world.get(SEED) == alone


async def test_a_link_across_pages_is_checked_with_every_row(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page decides the rows it read alone: the first page holds the link's
    rows of `alpha`, where T is not stored, and would drop them before the page whose row
    of `team` finds T, leaving the link 2 of its 13 asserters."""
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 10)
    world.reach |= {"alpha", "team"}
    world.doc("docs/t.md", ns="team")
    for i in range(12):
        world.doc(f"o/{i:02d}.md", ns="alpha")
        world.link(f"o/{i:02d}.md", SEED, "docs/t.md", ns="alpha", asserter=f"person:p{i:02d}")
    world.doc("docs/b.md", ns="team")
    world.link("docs/b.md", SEED, "docs/t.md", ns="team", asserter="person:b")
    scope = await item_links_read.scope_for(ORG, "pub")

    seed = seed_ref()
    got = await links_of(scope, seed, 5)

    (link,) = got.links
    assert len(link.asserters) == 13 and len(world.pages) == 2


async def test_a_target_stored_after_its_link_resolves_on_the_next_read(world: LinkWorld) -> None:
    world.link(SEED, SEED, "docs/later.md")
    assert (await world.get(SEED))["edges"] == []

    world.doc("docs/later.md")
    assert targets(await world.get(SEED)) == ["docs/later.md"]


async def test_a_moved_item_resolves_through_its_alias(world: LinkWorld) -> None:
    world.doc("docs/now.md")
    world.alias("docs/then.md", "docs/now.md", reason="moved")
    world.link(SEED, SEED, "docs/then.md")

    node = (await world.get(SEED))["nodes"][1]

    assert (node["address"], node["moved_from"]) == ("docs/now.md", "docs/then.md")


async def test_moved_from_names_only_a_move_whose_item_was_found(world: LinkWorld) -> None:
    """Fails when `moved_from` follows the alias alone: the item a move named is deleted,
    a new one lives at the old address, and its node would name its own address."""
    world.doc("docs/o.md")
    world.doc("docs/y.md", deleted=True)
    world.doc("docs/x.md")
    world.alias("docs/x.md", "docs/y.md", reason="moved", owner="docs/o.md")
    world.link(SEED, SEED, "docs/x.md")

    node = (await world.get(SEED))["nodes"][1]

    assert (node["address"], node["state"]) == ("docs/x.md", "live")
    assert "moved_from" not in node


async def test_an_alias_counts_only_when_its_asserter_is_readable(world: LinkWorld) -> None:
    world.doc("docs/now.md")
    world.doc("docs/secret.md")
    world.withheld.add(("pub", "docs/secret.md"))
    world.alias("docs/then.md", "docs/now.md", reason="moved", owner="docs/secret.md")
    world.link(SEED, SEED, "docs/then.md")

    assert (await world.get(SEED))["edges"] == []
    world.withheld.clear()
    node = (await world.get(SEED))["nodes"][1]
    assert (node["address"], node["moved_from"]) == ("docs/now.md", "docs/then.md")


async def test_a_mirrors_mapping_of_no_item_is_not_followed(world: LinkWorld) -> None:
    """A mirror holds no source mapping whose access list could be checked: an alias
    there counts only as a copy's own."""
    sid = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
    copy = f"drive/notes#{sid}"
    world.mirror_sources[("acl-1", sid)] = "team"
    world.doc(copy, ns="acl-1", tags=(f"source-id:{sid}",))
    world.admitted.add(("acl-1", copy))
    world.alias("drive/old-notes", copy, ns="acl-1", reason="lookup_form", owner="")
    world.link(SEED, SEED, "drive/old-notes")

    assert (await world.get(SEED))["edges"] == []
    world.alias("drive/old-notes", copy, ns="acl-1", reason="lookup_form")
    assert targets(await world.get(SEED)) == ["drive/notes"]


async def test_two_forms_of_one_item_are_one_node(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a node is an address key: an item named by its address under one
    relation and by an alias under another is listed twice and counted twice against the
    node cap, which would cut this graph of 61 items at 99 links."""
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 100)
    for i in range(60):
        target = f"docs/d{i:02d}.md"
        world.doc(target)
        world.alias(f"kb/d{i:02d}", target, reason="lookup_form")
        world.link(SEED, SEED, target, relation="fixes")
        world.link(SEED, SEED, f"kb/d{i:02d}")

    graph = await world.get(SEED)

    assert len(graph["edges"]) == 120 and "cut" not in graph
    assert sorted(n["address"] for n in graph["nodes"][1:]) == [
        f"docs/d{i:02d}.md" for i in range(60)
    ]
    assert sorted(e["relation"] for e in graph["edges"] if e["to"] == "docs/d00.md") == [
        "fixes",
        "references",
    ]


async def test_an_address_names_one_item_in_a_read(world: LinkWorld) -> None:
    """Fails when each link names the item its own end found: X, stored in `alpha` and in
    `beta`, is found in `beta` for the link `beta` asserts and in `alpha` for the newer
    one `alpha` asserts, so the one node X would show `alpha`'s item beside an edge that
    found `beta`'s, and each page of a cursor walk a different item."""
    world.reach |= {"alpha", "beta"}
    for ns in ("alpha", "beta"):
        world.doc("docs/x.md", ns=ns, title=f"X of {ns}")
        world.doc(f"docs/{ns}.md", ns=ns)
    world.link("docs/beta.md", SEED, "docs/x.md", ns="beta", relation="fixes")
    # newer, so served first, but after `fixes` in key order
    world.link("docs/alpha.md", SEED, "docs/x.md", ns="alpha", at=AT + timedelta(minutes=1))

    whole = await world.get(SEED)
    pages = await world.follow(SEED, limit=1)

    assert [(e["relation"], e["to"]) for e in whole["edges"]] == [
        ("references", "docs/x.md"),
        ("fixes", "docs/x.md"),
    ]
    assert [len(p["edges"]) for p in pages] == [1, 1]
    shown = [(n["namespace"], n["title"]) for g in (whole, *pages) for n in g["nodes"][1:]]
    assert shown == [("beta", "X of beta")] * 3


async def test_an_address_names_its_live_item_before_a_deleted_one(world: LinkWorld) -> None:
    """Fails when the first link toward an address in key order decides what it names:
    `fixes`, asserted in `alpha`, finds X deleted there, so X would read `gone` beside the
    `references` link `beta` asserts, which finds X live in `beta`. Fails too when the
    revision `fixes` names, that of `alpha`'s X, marks `beta`'s X revised."""
    world.reach |= {"alpha", "beta"}
    world.doc("docs/x.md", ns="alpha", title="X of alpha", deleted=True)
    world.doc("docs/x.md", ns="beta", title="X of beta", revision=3)
    for ns in ("alpha", "beta"):
        world.doc(f"docs/{ns}.md", ns=ns)
    world.link(
        "docs/alpha.md", SEED, "docs/x.md", ns="alpha", relation="fixes",
        attributes={"revision": "2"},
    )  # fmt: skip
    world.link("docs/beta.md", SEED, "docs/x.md", ns="beta", attributes={"revision": "3"})

    whole = await world.get(SEED)
    pages = await world.follow(SEED, limit=1)

    assert [e["relation"] for e in whole["edges"]] == ["fixes", "references"]
    assert [[e["relation"] for e in p["edges"]] for p in pages] == [["fixes"], ["references"]]
    shown = [
        (n["namespace"], n["title"], n["state"]) for g in (whole, *pages) for n in g["nodes"][1:]
    ]
    assert shown == [("beta", "X of beta", "live")] * 3


@pytest.mark.parametrize("first", ["a", "b"])
async def test_tied_aliases_keep_one_asserters_proof_whatever_their_order(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """Fails when two items asserting one alias at the same time tie: the answer would
    keep the proof of whichever the alias read sent first."""
    sid = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
    world.mirror_sources[("acl-1", sid)] = "team"
    node, a, b = (f"drive/{name}#{sid}" for name in ("notes", "a", "b"))
    for uri in (node, a, b):
        world.doc(uri, ns="acl-1", tags=(f"source-id:{sid}",))
        world.admitted.add(("acl-1", uri))
    for owner in (a, b) if first == "a" else (b, a):
        world.alias("drive/old-notes", node, ns="acl-1", reason="lookup_form", owner=owner)
    world.link(SEED, SEED, "drive/old-notes")
    proved: list[tuple[Any, ...]] = []
    monkeypatch.setattr(item_links_read, "Proofs", lambda _plan, items: proved.append(items))

    assert targets(await world.get(SEED)) == ["drive/notes"]
    assert sorted(item.candidate["source_uri"] for item in proved[0]) == [a, node]


async def test_resolve_binds_keys_and_addresses_a_form_field_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a list is bound whole: ClickHouse refuses a form field past 128 KiB, so
    an item linking a few thousand targets would answer 500."""
    from server.knowledge.store import documents

    ch = RecordingCH(strict=False)
    monkeypatch.setattr(documents, "_default_client", lambda: ch)
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    plan = SimpleNamespace(sources={})
    scope = LinkScope(ORG, ("pub",), 0, plan, (), LabelScope(targets=("pub",)), EVERY_EXTRACTOR)  # type: ignore[arg-type]
    addresses = [f"https://example.com/{'p' * 60}/{i}" for i in range(6_000)]

    # Ends that name no owner, as their caller checked them: their aliases and heads are
    # read at once.
    ends = {key(ORG, a): EndRef(key(ORG, a), a, (), "pub") for a in addresses}
    await item_links_read.resolve(scope, ends)

    aliases = [c for c in ch.calls if "loom.address_aliases" in c.sql]
    heads = [c for c in ch.calls if "loom.documents" in c.sql]
    assert len(aliases) > 1 and len(heads) > 1
    assert sorted(k for c in aliases for k in c.params["keys"]) == sorted(
        key(ORG, a) for a in addresses
    )
    assert all(ch_params.fits(c.params["keys"]) for c in aliases)
    assert sorted(u for c in heads for u in c.params["uris"]) == sorted(addresses)
    assert all(ch_params.fits(c.params["uris"]) for c in heads)


async def test_an_access_check_keeps_the_callers_query_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the check sets its tag for the rest of the caller's statements, which
    `system.query_log` would then lay at the check's door."""
    plan = source_access.ReadPlan(org=ORG, sources={("acl-1", "s"): "team"})
    seen: list[str] = []

    async def check(candidates: Any, *, chunks: bool) -> list[Any]:
        seen.append(current_query_tag())
        return []

    monkeypatch.setattr(plan, "_check", check)
    with query_tag("knowledge.links.read"):
        await plan.check([{"namespace": "acl-1", "source_uri": "a#s"}])
        assert (seen, current_query_tag()) == (["knowledge.mirror.check"], "knowledge.links.read")


async def test_two_address_forms_of_the_seed_read_as_one_link(world: LinkWorld) -> None:
    world.doc("docs/x.md")
    world.alias("kb/seed", SEED, reason="lookup_form")
    world.link("docs/x.md", "docs/x.md", SEED, asserter="field:refs", basis="declared")
    world.link("docs/x.md", "docs/x.md", "kb/seed")

    graph = await world.get(SEED)

    assert [(e["from"], e["to"], e["asserters"]) for e in graph["edges"]] == [
        ("docs/x.md", SEED, ["field:refs", "stated:text"]),
    ]


async def test_an_alias_the_seed_asserts_for_another_item_adds_no_key(world: LinkWorld) -> None:
    """Fails when the seed is linked by every alias it asserts: a link to the item its
    alias names would be served as a link to the seed."""
    world.doc("docs/other.md")
    world.doc("docs/x.md")
    world.alias("kb/other", "docs/other.md", reason="lookup_form", owner=SEED)
    world.link("docs/x.md", "docs/x.md", "kb/other")

    assert (await world.get(SEED))["edges"] == []
    assert targets(await world.get("docs/x.md")) == ["docs/other.md"]


async def test_a_mirrored_node_shows_its_registration_and_bare_address(world: LinkWorld) -> None:
    sid = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
    copy = f"drive/notes#{sid}"
    world.mirror_sources[("acl-1", sid)] = "team"
    world.doc(copy, ns="acl-1", tags=(f"source-id:{sid}",), title="Notes")
    world.admitted.add(("acl-1", copy))
    world.link(copy, "drive/notes", SEED, ns="acl-1")

    graph = await world.get(SEED)

    node = graph["nodes"][1]
    assert (node["address"], node["namespace"], node["title"]) == ("drive/notes", "team", "Notes")
    assert graph["edges"][0]["from"] == "drive/notes"
    assert "acl-1" not in str(graph) and sid not in str(graph)
    world.admitted.clear()  # the copy's access list no longer admits the reader
    assert (await world.get(SEED))["edges"] == []


SID = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
COPY = f"drive/notes#{SID}"


def _unlisted_copy(world: LinkWorld) -> None:
    """A source registered in `team` whose mirror `acl-1` holds the copy `COPY`: its
    access list admits the reader, and search and listing do not show it to them."""
    world.mirror_sources[("acl-1", SID)] = "team"
    world.doc(COPY, ns="acl-1", tags=(f"source-id:{SID}",), title="Harbour notes")
    world.admitted.add(("acl-1", COPY))
    world.unlisted.add(("acl-1", COPY))


@pytest.mark.parametrize("drawn_as", ["asserter_and_end", "alias", "asserter"])
async def test_a_copy_search_and_listing_leave_out_is_no_node_of_a_read_that_did_not_name_it(
    world: LinkWorld, drawn_as: str
) -> None:
    """A mirrored copy a read did not start from is kept only where search and listing
    show it to the reader: as the item that asserts a link to the seed and is its other
    end, as the end a seed's link reaches through the copy's alias, and as the item that
    asserts a link between the seed and a third item. Left out, the copy is no node, its
    link is no edge, and the seed's `degree` and `cut` count nothing of it; shown, the
    same world serves the link."""
    _unlisted_copy(world)
    if drawn_as == "asserter_and_end":
        world.link(COPY, "drive/notes", SEED, ns="acl-1")
    elif drawn_as == "alias":
        world.alias("drive/old-notes", COPY, ns="acl-1", reason="lookup_form")
        world.link(SEED, SEED, "drive/old-notes")
    else:
        world.doc("docs/x.md")
        world.link(COPY, SEED, "docs/x.md", ns="acl-1", relation="mentions")

    graph = await world.get(SEED)

    [seed] = graph["nodes"]
    assert graph["edges"] == [] and seed["degree"] == 0
    assert "cut" not in graph and "cut" not in seed
    assert "drive/notes" not in str(graph) and "Harbour notes" not in str(graph)
    world.unlisted.clear()  # search and listing show the copy to the reader
    assert targets(await world.get(SEED)) == [
        "docs/x.md" if drawn_as == "asserter" else "drive/notes"
    ]


async def test_a_copy_its_caller_names_reads_its_links_whatever_its_class(
    world: LinkWorld,
) -> None:
    """A copy a read starts from is found by its address, as a read by address finds it:
    named among the items of a call, or read for its graph alone, a copy search and
    listing do not show the reader is the seed node, and a link an ordinary item asserts
    to it is read. Fails when the seed lookup filters as a draw does."""
    _unlisted_copy(world)
    world.reach.add("team")
    world.doc("docs/x.md")
    world.link("docs/x.md", "docs/x.md", "drive/notes")
    alone = KnowledgeGetInput(org=ORG, namespace="team", source_uri="drive/notes", links={})

    many = await world.get_many([("team", "drive/notes")])
    walk = await item_links_read.read_links(alone, None, call={})

    for graph in (many, item_links_read.answer_graph(walk, None).model_dump(mode="json")):
        assert [(n["address"], n["namespace"], n["hop"]) for n in graph["nodes"]] == [
            ("drive/notes", "team", 0),
            ("docs/x.md", "pub", 1),
        ]
        assert graph["nodes"][0]["degree"] == 1
        assert [(e["from"], e["to"]) for e in graph["edges"]] == [("docs/x.md", "drive/notes")]


async def test_a_copy_the_call_names_is_no_other_end_of_another_named_item(
    world: LinkWorld,
) -> None:
    """Only the seed lookup is a read by address: a copy the call names, which search and
    listing do not show the reader, is a seed node, and as the other end of a second
    named item's link it is under the filter. Here the link names the copy by an alias
    the copy asserts and the read takes both directions, so it is read at the copy's own
    node and served once, and the other item's `degree` does not count it."""
    _unlisted_copy(world)
    world.reach.add("team")
    world.alias("drive/old-notes", COPY, ns="acl-1", reason="lookup_form")
    world.link(SEED, SEED, "drive/old-notes")

    graph = await world.get_many([SEED, ("team", "drive/notes")])

    assert {n["address"]: (n["hop"], n["degree"]) for n in graph["nodes"]} == {
        SEED: (0, 0),
        "drive/notes": (0, 1),
    }
    assert [(e["from"], e["to"]) for e in graph["edges"]] == [(SEED, "drive/notes")]


async def test_a_named_copy_reads_a_link_to_it_only_where_the_direction_covers_its_end(
    world: LinkWorld,
) -> None:
    """A link to a copy the call names is not read at the other named item's node, and
    the copy's own node reads it only where the read's `direction` covers the copy's end.
    A read of `out` links takes the other item's row alone, whose other end is under the
    filter: both items are seed nodes and no edge is served."""
    _unlisted_copy(world)
    world.reach.add("team")
    world.alias("drive/notes", COPY, ns="acl-1", reason="lookup_form")  # of its own address
    world.link(SEED, SEED, "drive/notes")
    named = [SEED, ("team", "drive/notes")]

    graph = await world.get_many(named, direction="out")

    assert {n["address"]: (n["hop"], n["degree"]) for n in graph["nodes"]} == {
        SEED: (0, 0),
        "drive/notes": (0, 0),
    }
    assert graph["edges"] == []
    both = await world.get_many(named)  # the copy's end is covered: its node reads the link
    assert [(e["from"], e["to"]) for e in both["edges"]] == [(SEED, "drive/notes")]


async def test_a_named_copy_reads_a_link_to_it_only_by_its_address_or_an_alias_it_asserts(
    world: LinkWorld,
) -> None:
    """A link to a copy the call names is not read at the other named item's node, and
    the copy's own node reads it only where the link names the copy by its address or by
    an alias the copy asserts. A link that names it through an alias a second copy
    asserts is served at neither node: both items are seed nodes with no edge."""
    _unlisted_copy(world)
    world.reach.add("team")
    shown = f"drive/plan#{SID}"
    world.doc(shown, ns="acl-1", tags=(f"source-id:{SID}",))
    world.admitted.add(("acl-1", shown))
    world.alias("drive/old-notes", COPY, ns="acl-1", reason="lookup_form", owner=shown)
    world.link(SEED, SEED, "drive/old-notes")

    graph = await world.get_many([SEED, ("team", "drive/notes")])

    assert {n["address"]: (n["hop"], n["degree"]) for n in graph["nodes"]} == {
        SEED: (0, 0),
        "drive/notes": (0, 0),
    }
    assert graph["edges"] == []


async def test_the_check_keeps_an_unnamed_copy_only_where_it_is_shown(world: LinkWorld) -> None:
    """The one check of a links read keeps an ordinary row and a copy search and listing
    show the reader, and a copy they do not show only for a caller that names it; the
    plan is asked to confirm the copies kept and no other."""
    _unlisted_copy(world)
    listed = f"drive/plan#{SID}"
    world.doc(listed, ns="acl-1", tags=(f"source-id:{SID}",))
    world.admitted.add(("acl-1", listed))
    scope = await item_links_read.scope_for(ORG, "pub")
    at = [("pub", SEED), ("acl-1", listed), ("acl-1", COPY)]
    heads = [world.heads[a].row() for a in at]

    drawn = await item_links_read.visible(ORG, scope, heads)

    assert list(drawn) == at[:2] and world.confirmed == [("acl-1", listed)]
    world.confirmed.clear()
    named = await item_links_read.visible(ORG, scope, heads, named=True)
    assert list(named) == at and world.confirmed == at[1:]


async def test_a_copy_the_check_leaves_out_moves_no_count(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The filter runs between the read check and the live confirmation: a copy past its
    source's recheck age that search and listing do not show the reader is left out
    before any source is asked about it, so it is not counted `recheck_unavailable`. The
    same copy, named, is confirmed as a read by address confirms it: a source that
    cannot answer withholds it and the count says so."""
    world.doc(COPY, ns="acl-1", tags=(f"source-id:{SID}",))
    plan = source_access.ReadPlan(
        org=ORG,
        sources={("acl-1", SID): "team"},
        reader=ReaderIdentity("u1", frozenset({"u1@acme.example"}), frozenset({"acme.example"})),
        recheck_ages={("acl-1", SID): source_access.RecheckAge(60, "no-such-kind")},
    )
    head = world.heads[("acl-1", COPY)].row()
    shared = AccessList(owner="u2", domains=("acme.example",))

    async def check(candidates: list[dict[str, Any]], *, chunks: bool) -> list[Any]:
        return [source_access.Admitted("team", c, head, access=shared) for c in candidates]

    monkeypatch.setattr(plan, "_check", check)
    scope = LinkScope(
        ORG, ("pub",), 0, plan, ("acl-1",), LabelScope(targets=("pub",)), EVERY_EXTRACTOR
    )

    with coverage_tally.collect() as drawn:
        assert await item_links_read.visible(ORG, scope, [head]) == {}
    with coverage_tally.collect() as named:
        assert await item_links_read.visible(ORG, scope, [head], named=True) == {}
    assert (drawn.counts(), named.counts()) == ({}, {"recheck_unavailable": 1})


@pytest.mark.parametrize("ended", ["", "node", "asserter"])
async def test_a_served_copy_is_proved_again_before_the_answer_is_sent(
    world: LinkWorld, ended: str
) -> None:
    """Fails when a mirrored copy the graph serves keeps no proof: access to the copy a
    node shows, or to the copy asserting a served link, that ends between the read's
    check and the answer would still send its address and title, or its link."""
    copies: dict[str, str] = {}
    for name, sid in (
        ("node", "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"),
        ("asserter", "6a1d2e3f-4b5c-4d6e-9f0a-1b2c3d4e5f60"),
    ):
        copies[name] = f"drive/{name}#{sid}"
        world.mirror_sources[("acl-1", sid)] = "team"
        world.doc(copies[name], ns="acl-1", tags=(f"source-id:{sid}",), title=name)
        world.admitted.add(("acl-1", copies[name]))
    world.alias("drive/node", copies["node"], ns="acl-1", reason="lookup_form")
    world.doc("docs/x.md")
    world.link(SEED, SEED, "drive/node")
    world.link(copies["asserter"], SEED, "docs/x.md", ns="acl-1", relation="mentions")
    sent: list[dict[str, Any]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        graph = await world.get(SEED)
        assert sorted(targets(graph)) == ["docs/x.md", "drive/node"]
        if ended:  # the copy's access list no longer admits the reader
            world.admitted.discard(("acl-1", copies[ended]))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": json.dumps(graph).encode()})

    async def deliver(message: dict[str, Any]) -> None:
        sent.append(message)

    answer = request_tail.RequestTailMiddleware(app)({"type": "http"}, None, deliver)
    if not ended:
        await answer
        assert b"drive/node" in sent[-1]["body"]
        return
    with pytest.raises(request_tail.RequiredTailError):
        await answer
    assert sent == []


async def test_namespaces_past_the_fan_out_cap_are_counted(world: LinkWorld) -> None:
    world.skipped = ["far-1", "far-2"]
    assert (await world.get(SEED))["_unread"] == 2


# --- cuts, order and cursors ----------------------------------------------------------


async def test_limit_cuts_with_what_remains_and_next_serves_the_rest(world: LinkWorld) -> None:
    hub = world.hub(SEED, 120)

    pages = await world.follow(SEED, limit=50)

    first = pages[0]["nodes"][0]
    assert first["truncated"] is True and first["degree"] == 120
    assert (first["cut"]["reason"], first["cut"]["remaining"]) == ("limit", 70)
    assert first["cut"]["next"]["op"] == "knowledge.get"
    assert first["cut"]["next"]["arguments"]["links"]["limit"] == 50
    assert [len(p["edges"]) for p in pages] == [50, 50, 20]
    assert served(pages) == hub[::-1]  # newest first, each once


async def test_limit_unset_serves_every_link(world: LinkWorld) -> None:
    world.hub(SEED, 120)
    graph = await world.get(SEED)
    assert len(graph["edges"]) == 120 and graph["nodes"][0]["degree"] == 120
    assert "cut" not in graph and "cut" not in graph["nodes"][0]


async def test_limit_unset_past_the_node_cap_cuts_nodes(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 100)
    hub = world.hub(SEED, 150)

    pages = await world.follow(SEED)

    assert len(pages[0]["nodes"]) == 100 and pages[0]["cut"]["reason"] == "nodes"
    assert pages[0]["truncated"] is True
    assert [len(p["edges"]) for p in pages] == [99, 51]
    assert served(pages) == hub[::-1]


async def test_a_page_the_node_cap_stops_is_cut_for_nodes_whatever_its_limit(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page the node cap stops under a larger `limit` is cut as past its
    `limit` alone: the graph's cut serves the rest up to the limit, and the node's cut the
    links past it."""
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 100)
    hub = world.hub(SEED, 150)

    pages = await world.follow(SEED, limit=120)

    first = pages[0]
    assert first["cut"]["reason"] == "nodes"
    assert first["nodes"][0]["cut"]["reason"] == "limit"
    assert first["nodes"][0]["cut"]["remaining"] == 30
    assert [len(p["edges"]) for p in pages] == [99, 21, 30]
    assert served(pages) == hub[::-1]


async def test_strong_links_come_first_then_the_newest(world: LinkWorld) -> None:
    hub = world.hub(SEED, 300, strong_every=3)

    pages = await world.follow(SEED, authority="all", limit=50)

    order = served(pages)
    strong = [t for i, t in enumerate(hub) if i % 3 == 0][::-1]
    lead = [t for i, t in enumerate(hub) if i % 3][::-1]
    assert order == strong + lead
    assert [e["authority"] for p in pages for e in p["edges"]] == ["strong"] * 100 + ["lead"] * 200


async def test_hub_order_sorts_strong_then_newest_from_visible_rows(world: LinkWorld) -> None:
    """Fails when a link's recency is taken from every row of it: the newest assertion of
    the link to A, made by an item the reader cannot read, would move A ahead of B, and
    the order would tell the reader that the item exists."""
    world.reach.add("team")
    world.doc("docs/a.md")
    world.doc("docs/b.md")
    world.doc("docs/hidden.md", ns="team")
    world.withheld.add(("team", "docs/hidden.md"))
    world.link(SEED, SEED, "docs/a.md", at=AT)
    world.link(SEED, SEED, "docs/b.md", at=AT + timedelta(minutes=1))
    world.link(
        "docs/hidden.md", SEED, "docs/a.md", ns="team", asserter="person:h",
        at=AT + timedelta(minutes=2),
    )  # fmt: skip

    graph = await world.get(SEED)

    assert targets(graph) == ["docs/b.md", "docs/a.md"]
    assert [e["asserters"] for e in graph["edges"]] == [["stated:text"], ["stated:text"]]


async def test_the_order_is_the_same_whatever_the_page_size(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.hub(SEED, 300, strong_every=3)
    wide = served(await world.follow(SEED, authority="all", limit=50))
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 10)
    assert served(await world.follow(SEED, authority="all", limit=50)) == wide


async def test_links_past_the_block_follow_in_key_order(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(item_links_read, "SEED_ORDER_MAX", 99)
    hub = world.hub(SEED, 250)

    pages = await world.follow(SEED, limit=40)

    assert [len(p["edges"]) for p in pages] == [40, 40, 20, 40, 40, 40, 30]
    assert sorted(served(pages)) == sorted(hub) and len(served(pages)) == 250
    block = served(pages[:3])
    assert block == sorted(block, reverse=True)  # the block's links, newest first
    third = pages[2]["nodes"][0]
    assert third["degree_bounded"] is True and "remaining" not in third["cut"]
    tail = served(pages[3:])
    by_key = sorted(tail, key=lambda t: key(ORG, t))
    assert tail == by_key  # the tail in key order
    # The first tail page reads up to the hub degree past its cursor, as an expansion
    # does, so it counts the 150 links past the block and names those it leaves.
    assert pages[3]["nodes"][0]["cut"]["remaining"] == 110
    # A tail page counts from its position, so it names no degree, the last one included.
    assert all(not {"degree", "degree_bounded"} & p["nodes"][0].keys() for p in pages[3:]), [
        p["nodes"][0] for p in pages[3:]
    ]
    # Each tail page reads by whole-link position, never a row's.
    tail_reads = [
        p for p in world.pages if any(isinstance(a, LinkPosition) for a in p.after.values())
    ]
    assert tail_reads and all(
        a.rank == 2 for p in tail_reads for a in p.after.values() if isinstance(a, LinkPosition)
    )


async def test_degree_bounded_omits_remaining(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(item_links_read, "SEED_ORDER_MAX", 100)
    world.hub(SEED, 500)

    node = (await world.get(SEED, limit=50))["nodes"][0]

    assert node["degree_bounded"] is True and node["degree"] == 101
    assert node["cut"]["reason"] == "limit" and "remaining" not in node["cut"]


async def test_a_link_longer_than_a_page_advances_and_is_served_whole(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 10)
    world.doc("docs/long.md")
    for i in range(40):
        world.doc(f"o/{i:02d}.md")
        world.link(f"o/{i:02d}.md", SEED, "docs/long.md", relation="mentions")
    for i in range(6):
        world.doc(f"docs/s{i}.md")
        world.link(
            SEED, SEED, f"docs/s{i}.md", relation="mentions", at=AT + timedelta(hours=1, minutes=i)
        )

    pages = await world.follow(SEED, limit=5)

    assert [len(p["edges"]) for p in pages] == [5, 2]
    long = [e for p in pages for e in p["edges"] if e["to"] == "docs/long.md"]
    assert len(long) == 1 and len(long[0]["asserters"]) == 1
    assert sorted(served(pages)) == sorted(["docs/long.md", *(f"docs/s{i}.md" for i in range(6))])


async def test_node_links_carries_a_link_across_pages(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 10)
    world.doc("docs/long.md")
    for i in range(40):
        world.doc(f"o/{i:02d}.md")
        world.link(
            f"o/{i:02d}.md", SEED, "docs/long.md", relation="mentions", asserter=f"person:p{i}"
        )
    for i in range(6):
        world.doc(f"docs/s{i}.md")
        world.link(SEED, SEED, f"docs/s{i}.md", relation="mentions")
    scope, seed = await item_links_read.scope_for(ORG, "pub"), seed_ref()

    got = await links_of(scope, seed, 7)  # every link it holds

    assert len(got.links) == 7 and not got.degree_bounded
    long = next(link for link in got.links if link.other_address == "docs/long.md")
    assert len(long.asserters) == 40
    assert len(world.pages) <= -(-46 // 11) + 1
    # Each later page binds the last row the page before returned, all six columns.
    assert all(isinstance(a, RowPosition) for p in world.pages[1:] for a in p.after.values())
    assert all(p.per_end == 11 for p in world.pages)


async def test_a_cursor_from_another_caller_or_request_is_refused(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.hub(SEED, 30)
    nxt = next_call(await world.get(SEED, limit=10))
    assert nxt is not None
    cursor = nxt["arguments"]["links"]["cursor"]

    with pytest.raises(CursorFiltersChangedError):
        await world.get(SEED, limit=20, cursor=cursor)
    world.doc("docs/other.md")
    with pytest.raises(CursorFiltersChangedError):
        await world.get("docs/other.md", limit=10, cursor=cursor)
    world.install(monkeypatch, subject="bob")
    with pytest.raises(ValidationError):
        await world.get(SEED, limit=10, cursor=cursor)


async def test_a_cursor_naming_another_node_is_refused(world: LinkWorld) -> None:
    world.hub(SEED, 3)
    req = {"limit": 1}
    digest = walk_digest(
        ["pub\n" + SEED], relations=None, authority="strong", direction="both", depth=1, limit=1
    )
    forged = WalkCursor("limit", 1, node_name(7), LinkPosition(0, -1, "references", 1, 9), AT)
    packed = cursor_envelope.pack(forged.fields(), digest)
    cursor = cursors.encode_bound_key(("knowledge.get", ORG, "pub", "ana"), packed)

    with pytest.raises(CursorInvalidError):
        await world.get(SEED, cursor=cursor, **req)


async def test_a_reply_cursor_continues_as_nodes(world: LinkWorld) -> None:
    hub = world.hub(SEED, 5)
    first_link = key(ORG, hub[-1])
    start = AT.replace(tzinfo=UTC)
    asserted_at = start + timedelta(minutes=4)
    after = LinkPosition(0, -int(asserted_at.timestamp() * 1000), "references", 1, first_link)
    digest = walk_digest(
        ["pub\n" + SEED], relations=None, authority="strong", direction="both", depth=1, limit=None
    )
    # A continuation reads at its first page's time, after every link was asserted.
    reply = WalkCursor("reply", 1, node_name(key(ORG, SEED)), after, start + timedelta(hours=1))
    cursor = cursors.encode_bound_key(
        ("knowledge.get", ORG, "pub", "ana"), cursor_envelope.pack(reply.fields(), digest)
    )

    graph = await world.get(SEED, cursor=cursor)

    assert targets(graph) == hub[-2::-1]


async def test_depth_past_the_hops_setting_is_named_in_applied(world: LinkWorld) -> None:
    graph = await world.get(SEED, depth=6)
    assert graph["_applied"] == [
        {
            "field": "links.depth",
            "requested": 6,
            "served": 3,
            "setting": "knowledge_links_traverse_max_hops",
        }
    ]
    assert (await world.get(SEED, depth=3))["_applied"] == []


async def test_a_request_is_checked_before_the_gate(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the gate answers first: a replica that sees the fleet behind would
    serve an empty graph where one that sees it ready refuses the same request."""

    async def behind(_migration: int) -> bool:
        return False

    monkeypatch.setattr(item_links_read, "fleet_at_cached", behind)

    with pytest.raises(ValidationError) as refused:
        await world.get(SEED, relations=["shuts"])
    assert refused.value.extra["reason"] == "relation_unknown"
    with pytest.raises(ValidationError, match="cursor is not one this op issued"):
        await world.get(SEED, cursor="not-a-cursor")
    assert world.pages == []


async def test_before_every_replica_reads_the_tables_nothing_is_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def behind(_migration: int) -> bool:
        return False

    world.hub(SEED, 3)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", behind)

    assert await world.get(SEED) == {
        "nodes": [], "edges": [], "truncated": False, "_applied": [], "_unread": 0
    }  # fmt: skip
    assert world.pages == []


async def test_a_read_of_an_address_no_link_can_name_is_timed(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    timed: list[int] = []

    def record(seconds: float, *, depth: int, cuts: Any = ()) -> None:
        timed.append(depth)

    monkeypatch.setattr(item_links_read.metrics, "record_link_read", record)
    long = "docs/" + "a" * 2_100 + ".md"  # past what an address a link names holds
    world.doc(long)

    graph = await world.get(long)

    assert [n["address"] for n in graph["nodes"]] == [long] and graph["edges"] == []
    assert timed == [1]


# --- the knowledge.get answer -----------------------------------------------------------


async def test_a_links_read_is_priced_as_its_own_shape(
    fetched: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read with `links` keeps the op's base budget, which every read of a
    document with more than a few links passes, or when a walk over several hops is held
    to the bound of a read at depth 1, which an ordinary walk passes. The shape follows
    the depth served."""
    shapes = OP_SHAPE_BUDGETS_P99_MS["knowledge.get"]
    walk, links = item_links_read.WALK_SHAPE, item_links_read.LINKS_SHAPE
    assert shapes[walk] > shapes[links]

    async def priced(**fields: Any) -> str:
        """The shape a request of `fields` is priced as, from none, as each request
        starts (`begin_request`)."""
        note_budget_shape("")
        await handled(**fields)
        return current_budget_shape()

    assert await priced() == ""
    assert await priced(links={}) == links
    assert await priced(links={"depth": 2}) == walk
    assert await priced(links={"depth": 2}, fields=["source_uri"]) == walk  # the graph alone
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_hops", 1)
    assert await priced(links={"depth": 2}) == links


async def test_get_names_the_link_options_it_does_not_serve(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput

    world.skipped = ["far"]
    inp = KnowledgeGetInput(
        org=ORG, namespace="pub", items=[{"namespace": "pub", "source_uri": SEED}],
        links={"as_of": "2026-01-01T00:00:00Z", "derived": True, "depth": 6},
    )  # fmt: skip
    out = KnowledgeGetOutput(found=True, source_uri=SEED)

    walk = await item_links_read.read_item_links(inp, [("pub", SEED)], call={}, records={})
    item_links_read.note_walk(out, walk, inp)
    out.graph = item_links_read.answer_graph(walk, None)

    assert out.graph is not None and out.graph.nodes[0].address == SEED
    assert out.ignored_args == ["links.derived"]  # a read of several walks no derived rule
    assert [a.field for a in out.applied] == ["links.depth"]
    assert out.namespaces_unread_count == 1
    assert "derived_warnings" not in out.graph.model_dump(mode="json")


async def test_derived_is_served(world: LinkWorld) -> None:
    """`links.derived` is served, not named in `ignored_args`: the graph always carries
    `derived_warnings`, [] when no rule answered fewer links."""
    from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput

    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=SEED, links={"derived": True})
    out = KnowledgeGetOutput(found=True, source_uri=SEED)

    await document_reads._links(inp, world.seed_row(SEED), out)

    assert out.ignored_args is None
    assert out.graph is not None
    assert out.graph.model_dump(mode="json")["derived_warnings"] == []


def test_a_graph_is_measured_as_the_fence_sends_it() -> None:
    """Fails when a graph is measured unfenced over MCP: a copied item's fenced title and
    the line that says what the markers mean would push the reply past its budget. A
    graph with nothing to fence measures alike."""
    from server.knowledge.api.models_links import Graph, GraphNode
    from server.memory.domain import prompt_fence

    def node(address: str, source_class: str, hop: int) -> GraphNode:
        return GraphNode(
            address=address, title=address.upper(), kind="document",
            source_class=source_class, state="live", hop=hop,
        )  # fmt: skip

    trusted = Graph(nodes=[node("a", "asserted", 0)], edges=[])
    copied = Graph(nodes=[*trusted.nodes, node("b", "external", 1)], edges=[])
    plain = units.reply_chars(copied.model_dump(mode="json"))

    mcp = ReplyBudget(fences_copied_text=True)
    assert item_links_read.graph_chars(copied, "asserted", ReplyBudget()) == plain
    fenced = item_links_read.graph_chars(copied, "asserted", mcp)
    assert fenced > plain + len(prompt_fence.UNTRUSTED_NOTE)
    assert item_links_read.graph_chars(trusted, "asserted", mcp) == units.reply_chars(
        trusted.model_dump(mode="json")
    )


async def test_a_graph_past_its_room_is_cut_at_the_last_link_that_fits(world: LinkWorld) -> None:
    hub = world.hub(SEED, 40)
    room = Room(15, lambda graph: len(graph.edges), "reply_budget")

    pages = await world.follow(SEED, room=room, limit=20)

    # The links up to `limit` in two pages, then the node's own `next` past it in two.
    assert [len(p["edges"]) for p in pages] == [15, 5, 15, 5]
    assert served(pages) == hub[::-1]
    first = pages[0]
    assert first["cut"]["reason"] == "reply_budget" and first["truncated"] is True
    assert first["nodes"][0]["cut"]["reason"] == "limit"
    nxt = first["cut"]["next"]["arguments"]
    assert nxt["links"]["limit"] == 20 and nxt["fields"] == ["source_uri"]


async def test_a_graph_past_the_reply_budget_is_cut_and_continued(fetched: LinkWorld) -> None:
    """Fails when the graph is not fitted: 300 links on an MCP fetch with `links: {}`
    leave the text no room, and the fetch is refused for a budget the caller cannot
    raise."""
    hub = fetched.hub(SEED, 300)
    budget = 48_000

    pages = [await handled(budget, links={})]
    while pages[-1].graph is not None and (cut := pages[-1].graph.cut) is not None:
        assert len(pages) < 20 and cut.reason == "transport_ceiling"
        pages.append(await handled(budget, **cut.next.arguments))

    assert len(pages) > 1
    assert all(units.reply_chars(p.model_dump(mode="json")) <= budget for p in pages)
    assert [e.to for p in pages if p.graph for e in p.graph.edges] == hub[::-1]
    assert pages[0].content == "text" and pages[0].complete  # the text keeps its page
    assert all(p.content is None for p in pages[1:])  # a continuation reads the graph alone


async def test_a_graph_is_fitted_beside_the_fields_the_links_read_adds(world: LinkWorld) -> None:
    """Fails when the room is measured before `applied`, `ignored_args` and the unread
    count are set: an answer with no text, its graph fitted to that room, ends past its
    budget whenever the last link left out was shorter than they are."""
    world.hub(SEED, 80)
    world.skipped = [f"far-{i}" for i in range(12)]
    inp = KnowledgeGetInput(
        org=ORG, namespace="pub", source_uri=SEED,
        links={"depth": 6, "as_of": "2026-12-02T00:00:00Z", "derived": True},
    )  # fmt: skip

    for budget in range(8_000, 8_400, 20):  # across more than one link's share of a reply
        out = KnowledgeGetOutput(found=True, source_uri=SEED)
        with bind_budget(ReplyBudget(budget, "transport_ceiling")):
            await document_reads._links(inp, world.seed_row(SEED), out)
        assert out.graph is not None and out.graph.cut is not None
        assert units.reply_chars(out.model_dump(mode="json")) <= budget, budget
    assert (out.applied, out.namespaces_unread_count) != ([], None)


async def test_a_links_next_repeats_the_calls_text_and_budget_fields(fetched: LinkWorld) -> None:
    """Fails when a links `next` names the item and its links alone: it would read on
    under another budget than the call's `reply_chars` (over HTTP, none, so every link
    left at once) and serve another span of the text."""
    fetched.hub(SEED, 300)
    asked: dict[str, Any] = {
        "reply_chars": 9_000,
        "chars": {"start": 0, "end": 2},
        "include_superseded": True,
    }

    limited = await handled(**asked, links={"limit": 5})
    fitted = await handled(9_000, **asked, links={})

    assert limited.graph is not None and fitted.graph is not None
    node_cut, graph_cut = limited.graph.nodes[0].cut, fitted.graph.cut
    assert node_cut is not None and graph_cut is not None
    for nxt in (node_cut.next, graph_cut.next):
        assert {k: nxt.arguments[k] for k in asked} == asked
        assert {"reply_offset", "reply_set"}.isdisjoint(nxt.arguments)


async def test_a_deleted_document_answers_no_graph(
    fetched: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import links_read

    async def replacers(org: str, keys: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(links_read, "replacers", replacers)
    fetched.hub(SEED, 3)
    fetched.heads[("pub", SEED)].deleted = True

    out = await handled(include_superseded=True, links={"depth": 2})

    assert out.graph is None and out.applied == []
    assert not {"graph", "applied", "ignored_args"} & out.model_dump(mode="json").keys()
    assert fetched.pages == []


async def test_a_mirrored_copy_reads_its_links_by_its_bare_address(
    fetched: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import source_documents, source_publication

    sid = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
    copy = f"drive/notes#{sid}"
    fetched.marked = True
    fetched.mirror_sources[("acl-1", sid)] = "pub"
    fetched.doc(copy, ns="acl-1", tags=(f"source-id:{sid}",), title="Notes")
    fetched.doc("docs/x.md")
    fetched.link("docs/x.md", "docs/x.md", "drive/notes", relation="mentions")

    async def admitted(plan: Any, namespace: str, uri: str) -> Any:
        assert (namespace, uri) == ("pub", "drive/notes")
        row = fetched.seed_row(copy, ns="acl-1")
        return SimpleNamespace(row=row, admitted=SimpleNamespace(namespace="pub"))

    monkeypatch.setattr(source_documents, "get", admitted)
    monkeypatch.setattr(source_publication, "retain_document", lambda plan, checked: None)

    out = await handled(source_uri="drive/notes", links={})

    assert out.graph is not None
    seed = out.graph.nodes[0]
    assert (seed.address, seed.namespace, seed.degree) == ("drive/notes", "pub", 1)
    assert [(e.from_, e.to, e.relation) for e in out.graph.edges] == [
        ("docs/x.md", "drive/notes", "mentioned_by")
    ]
    assert "acl-1" not in str(out.graph) and sid not in str(out.graph)


async def test_a_read_of_the_past_names_links_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
    from server.knowledge.app import past_time

    async def get_past(inp: Any) -> KnowledgeGetOutput:
        return KnowledgeGetOutput(found=True, source_uri=inp.source_uri)

    monkeypatch.setattr(past_time, "get_past", get_past)
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=SEED, revision=1, links={})

    out = await document_reads.handle_knowledge_get(inp)

    assert out.ignored_args == ["links"] and out.graph is None


async def test_fields_keep_the_graph_and_what_says_how_it_was_read(fetched: LinkWorld) -> None:
    """Fails when `fields` drops the graph of a request that sent `links`, or a field that
    says how it was read: an answer that reads links keeps them whatever `fields` names."""
    fetched.doc("docs/issue.md")
    fetched.link(SEED, SEED, "docs/issue.md")

    dumped = (await handled(fields=["title"], links={"depth": 6})).model_dump(mode="json")

    assert targets(dumped["graph"]) == ["docs/issue.md"]
    assert [a["field"] for a in dumped["applied"]] == ["links.depth"]
    assert "content" not in dumped


def test_a_catalogue_card_names_links_ignored() -> None:
    from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput

    address = "catalog://pub/docs"
    card = KnowledgeGetOutput(found=True, source_uri=address)
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=address, links={})

    out = document_reads._card_answer(card, inp, None)

    assert out.ignored_args == ["links"] and out.graph is None


def test_an_answer_without_links_carries_none_of_their_fields() -> None:
    from server.knowledge.api.models_knowledge import KnowledgeGetOutput

    dumped = KnowledgeGetOutput(found=True, source_uri=SEED).model_dump(mode="json")
    assert not {"graph", "applied", "ignored_args", "namespaces_unread_count"} & dumped.keys()


# --- the statements ---------------------------------------------------------------------


async def test_end_rows_one_arm_per_key() -> None:
    ch = RecordingCH(strict=False)
    terms = authority_terms(
        LinkScope(ORG, ("pub",), 0, None, (), None, EVERY_EXTRACTOR),  # type: ignore[arg-type]
        "strong",
    )
    keys = list(range(1, 301))
    after = {2: RowPosition("mentions", 2, 9, "pub", "docs/o.md", "stated:text"),
             3: LinkPosition(2, 0, "fixes", 1, 7)}  # fmt: skip

    await store.end_rows(
        ORG, keys, ["pub"], pairs=[("fixes", "out")], direction="both", terms=terms,
        after=after, per_end=11, ch=ch,
    )  # fmt: skip

    statements = ch.calls
    assert len(statements) == 3
    first = statements[0]
    assert first.sql.count("UNION ALL") == store.END_ARMS_MAX - 1
    arms = first.sql.split(" UNION ALL ")
    assert "end_key = {k0:UInt64}" in arms[0] and "{p0_" not in arms[0]  # a first page
    assert "LIMIT {per_end:UInt32}" in arms[0] and "FINAL" in arms[0]
    row_arm, link_arm = arms[1], arms[2]
    assert "(relation > {p1_0:String} OR (relation = {p1_0:String} AND" in row_arm
    assert "asserter > {p1_5:String}" in row_arm and ") > (" not in row_arm
    assert "other_key > {p2_2:UInt64}" in link_arm and "{p2_3" not in link_arm
    assert first.params["p1_1"] == "in" and first.params["p2_1"] == "out"
    assert "(relation, toString(direction)) IN {pairs:Array(Tuple(String, String))}" in arms[0]
    assert "authority = 'strong' AND NOT (startsWith(asserter, 'extractor:'))" in arms[0]
    assert first.params["per_end"] == 11 and first.params["pairs"] == [("fixes", "out")]


async def test_alias_reads_bind_a_hop_in_chunks_that_each_fit_a_form_field() -> None:
    """A hop binds every node it reached, past what one form field carries: each alias
    read takes them in chunks, one statement each, every key once and in order."""
    ch = RecordingCH(strict=False)
    keys = list(range(1 << 63, (1 << 63) + 8_000))
    uris = [f"kb://docs/{'notes-' * 10}{i:05d}.md" for i in range(3_000)]
    owners = {("pub", uri): [uri] for uri in uris}

    await store.alias_rows(ORG, keys, ["pub"], ch=ch)
    await store.owned_alias_addresses(ORG, owners, ch=ch)

    for needle, param, sent in (
        ("FROM loom.address_aliases ", "keys", keys),
        ("FROM loom.address_alias_owners ", "owners", [("pub", uri) for uri in uris]),
        ("FROM loom.address_alias_owners ", "names", [("pub", uri, uri) for uri in uris]),
    ):
        parts = [s.params[param] for s in ch.statements(needle)]
        assert len(parts) > 1 and all(ch_params.fits(part) for part in parts), needle
        assert [v for part in parts for v in part] == sent


async def test_head_reads_bind_a_hop_in_chunks_that_each_fit_a_form_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hop's head reads bind its addresses past what one form field carries: one read
    per namespace and chunk, every address once and in order."""
    read: list[tuple[str, list[str]]] = []

    async def head_columns(
        org: str, ns: str, uris: list[str], columns: Any, *, deleted: bool
    ) -> dict[str, dict[str, Any]]:
        assert deleted
        read.append((ns, list(uris)))
        return {u: {"namespace": ns, "source_uri": u} for u in uris}

    monkeypatch.setattr(documents, "head_columns", head_columns)
    uris = [f"kb://docs/{'notes-' * 10}{i:05d}.md" for i in range(3_000)]
    wanted = {(ns, uri) for ns in ("pub", "team") for uri in uris}

    found = await item_links_read.head_rows(ORG, wanted)

    assert set(found) == wanted
    for ns in ("pub", "team"):
        parts = [part for n, part in read if n == ns]
        assert len(parts) > 1 and all(ch_params.fits(part) for part in parts), ns
        assert [u for part in parts for u in part] == uris


async def test_head_columns_reads_the_columns_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[bool, Any, bool]] = []

    async def newest(
        org: str,
        ns: str,
        uris: list[str],
        superseded: bool,
        ch: Any,
        columns: Any,
        own_write: bool = False,
    ) -> Any:
        seen.append((superseded, columns, own_write))
        return {"a": {"superseded_at": None}, "b": {"superseded_at": AT}}

    monkeypatch.setattr(documents, "_newest", newest)

    both = await documents.head_columns(ORG, "pub", ["a", "b"], ("title", "version"), deleted=True)
    assert set(both) == {"a", "b"}
    assert seen[-1] == (True, ("source_uri", "version", "superseded_at", "title"), False)
    assert set(await documents.head_columns(ORG, "pub", ["a", "b"], (), deleted=False)) == {"a"}
    # `own_write` reaches the read as asked.
    own = await documents.head_columns(ORG, "pub", ["a"], (), deleted=False, own_write=True)
    assert set(own) == {"a"}
    assert seen[-1] == (False, ("source_uri", "version", "superseded_at"), True)
    # `head_labels` is the same read over its own columns.
    assert set(await documents.head_labels(ORG, "pub", ["a", "b"])) == {"a"}
    assert seen[-1] == (False, documents._HEAD_LABELS, False)


async def test_the_target_check_finds_who_holds_each_key_with_no_reach_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A target is held where a stored form of its address has a live head in the link's
    namespace, where a live alias of its key names a head or an entity, and as a mirror in
    a reserved namespace, each holder with the removals of the head that holds it and an
    entity record's with none; a key nothing holds is absent."""
    from server.knowledge.app import link_targets
    from server.knowledge.app.item_links_read import TargetEnd, resolve_keys
    from server.knowledge.domain.link_checks import Holder
    from server.knowledge.store.documents import DocumentHead
    from server.memory.app import entity_read

    mirror = "acl-" + "0" * 24
    plan, moved, gone = "https://example.com/plan?tab=1", "kb://old.md", "kb://none.md"
    service, project = "entity:service/billing", "entity:project/apollo"
    k = {a: key(ORG, a) for a in (plan, moved, gone, service, project)}
    heads = {("pub", "https://example.com/plan"), (mirror, "https://example.com/plan")}
    heads |= {("team", "kb://new.md")}
    asked: list[Any] = []

    async def alias_targets(org: str, keys: list[int]) -> list[tuple[int, str, str]]:
        asked.append(sorted(keys))
        return [
            (k[plan], mirror, "https://example.com/plan"),
            (k[moved], "team", "kb://new.md"),
            (k[moved], "team", project),
        ]

    lapsed = ("x#1:everyone",)

    async def document_heads(org: str, targets: Any) -> dict[tuple[str, str], DocumentHead]:
        # the moved document's head carries a removal
        carried = {("team", "kb://new.md"): lapsed}
        return {
            t: DocumentHead(1, "", "-", 1, reach_removed=carried.get(t, ()))
            for t in targets
            if t in heads
        }

    async def holders(org: str, addresses: Any) -> dict[str, tuple[str, ...]]:
        asked.append(sorted(addresses))
        return {service: ("ops",), project: ("eng", mirror)}

    monkeypatch.setattr(store, "alias_targets", alias_targets)
    monkeypatch.setattr(link_targets, "document_heads", document_heads)
    monkeypatch.setattr(entity_read, "holders", holders)
    got = await resolve_keys(
        ORG,
        [TargetEnd("pub", a, k[a]) for a in (plan, moved, gone, service)],
    )
    assert got == {
        k[plan]: (Holder(mirror, True), Holder("pub", False)),
        k[moved]: (Holder(mirror, True), Holder("eng", False), Holder("team", False, lapsed)),
        k[service]: (Holder("ops", False),),
    }
    # the alias read takes only item keys; the entity read the entities and aliased ones
    assert asked == [sorted([k[plan], k[moved], k[gone]]), sorted([service, project])]
