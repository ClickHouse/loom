"""The edges of a tracker binding's items over Loom's store, read by the items' own keys:
only strong links of a relation the spec maps, between items of the spec's families in
the binding's containers that the caller reads, each far end resolved as a links read
resolves it; and the readers that follow an item's links (`edges_from`, `duplicates_of`,
the fix and release blocker reads) answer from them. An item's document is located by one
keyed read, similar items come from Loom's search of the knowledge section alone, and a
binding's health counts under one scope over all its namespaces."""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from server.core.field_classes import MASKED, Declaration
from server.identity.domain import relations
from server.identity.domain.relations import RelationDef
from server.tracker.api.models import TrackerSimilarInput
from server.tracker.app import loom_gate, loom_reads
from server.tracker.domain import store_loom
from server.tracker.domain.namespaces import TrackerNamespace
from server.tracker.domain.scope import ReadScope
from server.tracker.domain.sources import DbSource
from server.tracker.store.source import TrackerSource
from tests.fixtures.links.link_world import LinkWorld
from tests.unit import _tracker_loom as tl
from tests.unit._field_class_world import classed_world

REPO = tl.REPO
SPEC = store_loom.filled(
    store_loom.StoreSpec.model_validate(
        {
            "read_namespaces": ["team", "vault", "other"],
            # the host names a fix `resolves`
            "relations": {
                "fixes": "resolves",
                "duplicate_of": "duplicate_of",
                "references": "references",
            },
        }
    )
)


def issue(n: int, repo: str = REPO) -> str:
    return f"github://{repo}/issues/{n}"


def pull(n: int, repo: str = REPO) -> str:
    return f"github://{repo}/pull/{n}"


def ref(n: int) -> str:
    return f"{REPO}#{n}"


class Gate(tl.LoomGate):
    """The binding's gate with its real edge reads, over the world's links."""

    async def edges(self, source: Any, refs: Any, rel_types: Any) -> list[dict[str, Any]]:
        self.edge_calls.append((tuple(refs), None if rel_types is None else tuple(rel_types)))
        return await loom_reads.edges_for(source, refs, rel_types)


# the item rows the binding's projections answer, by ref
ITEMS: dict[str, dict[str, Any]] = {
    ref(5): {"title": "Crash on start", "created_at": "2026-01-05 00:00:00"},
    ref(6): {"title": "Crash on boot", "created_at": "2026-01-06 00:00:00"},
    ref(7): {"title": "Start fails", "created_at": "2026-01-07 00:00:00"},
    ref(9): {"title": "Fix crash", "pr_number": 9, "is_merged": 1, "minor_version": "1.2"},
    ref(10): {"title": "Backport fix", "pr_number": 10, "is_merged": 1, "is_backport_pr": 1},
    ref(11): {"title": "Another try", "pr_number": 11, "is_merged": 0},
}


def items(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """Each item a statement names by ref, of the item tables it reads."""
    families = {f for f in ("issue", "change") if f"'{f}' AS family" in sql}
    return [
        {"source_id": r, "id": r, "upstream_id": "", "family": family, **row}
        for r in params.get("refs", [])
        if (row := ITEMS.get(r)) is not None
        and (family := "change" if "pr_number" in row else "issue") in families
    ]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    w = LinkWorld(reach={"team", "vault"})
    for n in (5, 6, 7):
        w.doc(issue(n), ns="team")
    for n in (9, 10, 11):
        w.doc(pull(n), ns="team")
    w.doc(issue(30), ns="vault")
    w.doc(issue(20), ns="other")
    w.doc(issue(40, "acme/tools"), ns="team")
    w.doc("kb://docs/notes.md", ns="team")
    w.link(pull(9), pull(9), issue(5), ns="team", relation="resolves")
    w.link(pull(10), pull(10), issue(5), ns="team", relation="resolves")
    w.link(pull(11), pull(11), issue(5), ns="team", relation="resolves")
    w.link(issue(6), issue(6), issue(5), ns="team", relation="duplicate_of")
    w.link(issue(5), issue(5), issue(7), ns="team", relation="references")
    # a lead is no edge
    w.link(issue(7), issue(7), issue(5), ns="team", relation="duplicate_of", authority="lead")
    # a relation the spec does not map, and an end that is not an item of the binding
    w.link(issue(6), issue(6), issue(5), ns="team", relation="mentions")
    w.link(issue(5), issue(5), "kb://docs/notes.md", ns="team", relation="references")
    w.link(pull(9), pull(9), issue(40, "acme/tools"), ns="team", relation="resolves")
    # asserted by an item the caller does not read, and by a private one: a link's end is
    # found in its asserting item's namespace or the seed's, as a links read finds it
    w.link(issue(20), issue(20), issue(5), ns="other", relation="duplicate_of")
    w.link(issue(30), issue(30), issue(5), ns="vault", relation="duplicate_of")
    w.install(monkeypatch)
    tl.bind(monkeypatch, tl.loom_row(spec=SPEC))
    tl.reach(monkeypatch, {"team": True, "vault": True}, restricted=("vault",))
    monkeypatch.setattr(loom_gate, "load_relations", w.load_relations)
    tl.install(monkeypatch, Gate(respond=items))
    return w


def _source() -> TrackerSource:
    return TrackerSource(tl.ORG, tl.NAMESPACE)


def _view(edges: list[dict[str, Any]]) -> set[tuple[str, str, str, str, str]]:
    return {
        (e["rel_type"], e["src_ref"], e["direction"], e["dst_kind"], e["dst_ref"]) for e in edges
    }


async def test_an_item_s_edges_are_its_strong_links_to_items_the_caller_reads(world) -> None:
    edges = await _source().edges_from(tl.ORG, tl.NAMESPACE, [ref(5), ref(9)])
    assert _view(edges) == {
        ("fixes", ref(5), "in", "github_pr", ref(9)),
        ("fixes", ref(5), "in", "github_pr", ref(10)),
        ("fixes", ref(5), "in", "github_pr", ref(11)),
        ("duplicate_of", ref(5), "in", "github_issue", ref(6)),
        ("references", ref(5), "out", "github_issue", ref(7)),
        ("fixes", ref(9), "out", "github_issue", ref(5)),
    }
    assert all(e["src_kind"] in ("github_issue", "github_pr") for e in edges)
    assert all(e["observed_at"] is not None for e in edges)


async def test_the_edge_types_asked_for_are_read(world) -> None:
    edges = await _source().edges_from(tl.ORG, tl.NAMESPACE, [ref(5)], ["duplicate_of"])
    assert _view(edges) == {("duplicate_of", ref(5), "in", "github_issue", ref(6))}


async def test_rows_under_a_derived_rules_name_are_no_edges(world) -> None:
    # `resolves` registered again as a rule in one read namespace: the rows stored under
    # it before are no links in any of them, since a rule's links are computed at read
    world.registries["vault"] = relations.index([RelationDef("resolves", derived=tl.RULE)])
    edges = await _source().edges_from(tl.ORG, tl.NAMESPACE, [ref(5)])
    assert _view(edges) == {
        ("duplicate_of", ref(5), "in", "github_issue", ref(6)),
        ("references", ref(5), "out", "github_issue", ref(7)),
    }


async def test_a_ref_outside_the_binding_reads_nothing(world) -> None:
    assert await _source().edges_from(tl.ORG, tl.NAMESPACE, ["acme/tools#40"]) == []
    assert world.pages == []


async def test_a_restricted_namespace_reads_the_private_ends_of_its_audience(
    monkeypatch: pytest.MonkeyPatch, world
) -> None:
    standard = await _source().edges_from(tl.ORG, tl.NAMESPACE, [ref(5)])
    assert {e["dst_ref"] for e in standard} == {ref(6), ref(7), ref(9), ref(10), ref(11)}
    row = tl.loom_row(spec=SPEC, restricted=True)
    row.namespaces[tl.NAMESPACE]["audience"] = {"containers": [REPO]}
    tl.bind(monkeypatch, row)
    gate = tl.install(monkeypatch, Gate(respond=items))
    gate.restricted.add(tl.NAMESPACE)
    restricted = await _source().edges_from(tl.ORG, tl.NAMESPACE, [ref(5)])
    assert ("duplicate_of", ref(5), "in", "github_issue", ref(30)) in _view(restricted)
    assert ref(20) not in {e["dst_ref"] for e in restricted}


async def test_an_unread_namespace_s_items_are_never_seeds(
    monkeypatch: pytest.MonkeyPatch, world
) -> None:
    tl.reach(monkeypatch, {"vault": True}, restricted=("vault",))
    assert await _source().edges_from(tl.ORG, tl.NAMESPACE, [ref(5), ref(9)]) == []


async def test_duplicates_come_first_then_the_newest(world) -> None:
    rows = await _source().duplicates_of(tl.ORG, tl.NAMESPACE, number=5)
    assert [(r["rel_type"], r["direction"], r["title"]) for r in rows] == [
        ("duplicate_of", "in", "Crash on boot"),
        ("references", "out", "Start fails"),
    ]


async def test_an_issue_s_fixes_are_the_changes_that_link_it_merged_trunk_first(world) -> None:
    fixes = await _source().fix_prs_of_issue(tl.ORG, tl.NAMESPACE, 5)
    assert [(p["pr_number"], p["is_merged"], p["is_backport_pr"]) for p in fixes] == [
        (9, 1, 0),
        (10, 1, 1),
        (11, 0, 0),
    ]
    by_issue = await _source().fix_prs_of_issues(tl.ORG, tl.NAMESPACE, [(REPO, 5), (REPO, 6)])
    assert [p["pr_number"] for p in by_issue[(REPO, 5)]] == [9, 10, 11]
    assert (REPO, 6) not in by_issue


async def test_a_caller_s_repository_is_read_as_the_kind_spells_it(world) -> None:
    """The github kind lower-cases a repository in its addresses: a ref or a (repo, number)
    in a display spelling reads the same item, and answers under the caller's own key."""
    shown = REPO.title()  # "Acme/Widgets"
    assert shown != REPO
    edges = await _source().edges_from(tl.ORG, tl.NAMESPACE, [f"{shown}#5"], ["duplicate_of"])
    assert _view(edges) == {("duplicate_of", ref(5), "in", "github_issue", ref(6))}
    by_issue = await _source().fix_prs_of_issues(tl.ORG, tl.NAMESPACE, [(shown, 5)])
    assert [p["pr_number"] for p in by_issue[(shown, 5)]] == [9, 10, 11]


def test_an_item_reach_admits_what_the_item_scope_admits() -> None:
    from server.core import naming

    reach = loom_reads.ItemReach(
        frozenset({"team", "vault"}),
        frozenset({REPO}),
        private=frozenset({"vault"}),
        audience=frozenset({REPO}),
    )
    assert reach.admits("team", ref(1))
    assert reach.admits(naming.shadow_of("team"), ref(1))
    assert reach.admits("vault", ref(1))
    assert not reach.admits("vault", "acme/tools#1")
    assert not reach.admits("other", ref(1))
    standard = loom_reads.ItemReach(
        frozenset({"team", "vault"}), frozenset({REPO}), frozenset({"vault"})
    )
    assert not standard.admits("vault", ref(1))
    assert not standard.admits(naming.shadow_of("vault"), ref(1))


async def test_a_labelled_item_s_link_is_an_edge_for_a_reader_of_its_label_set(world) -> None:
    """An item stored in a read namespace's derived shadow is in reach through its target
    (`ItemReach.admits`), and its label scope decides whether its links are edges, from
    either end. Fails when a labelled item is no seed and its links no edges for a reader
    of its set, or when they are edges for a reader of another set."""
    from server.core import naming

    shadow = naming.shadow_of("team")
    world.doc(issue(8), ns=shadow, label_set_id=7)
    world.doc(issue(12), ns=shadow, label_set_id=8)
    world.link(issue(8), issue(8), issue(5), ns=shadow, relation="duplicate_of")
    world.link(issue(12), issue(12), issue(5), ns=shadow, relation="duplicate_of")
    world.link(issue(6), issue(6), issue(8), ns="team", relation="references")

    world.shadows[shadow] = (7,)
    reader = await _source().edges_from(tl.ORG, tl.NAMESPACE, [ref(5), ref(8)])
    world.shadows[shadow] = (9,)
    other = await _source().edges_from(tl.ORG, tl.NAMESPACE, [ref(5), ref(8)])

    labelled = {
        ("duplicate_of", ref(5), "in", "github_issue", ref(8)),
        ("duplicate_of", ref(8), "out", "github_issue", ref(5)),
        ("references", ref(8), "in", "github_issue", ref(6)),
    }
    assert labelled <= _view(reader)
    assert not {e for e in _view(reader) if ref(12) in e}
    assert not {e for e in _view(other) if ref(8) in e or ref(12) in e}
    assert _view(other) == _view(reader) - labelled


# --- an item's document: located, fetched ---------------------------------------------


async def test_an_item_s_document_is_located_by_one_keyed_read(
    monkeypatch: pytest.MonkeyPatch, world
) -> None:
    from server.core import naming

    located = [
        {"namespace": naming.shadow_of("team"), "source_uri": issue(5)},
        {"namespace": "team", "source_uri": issue(5)},
        # a copy in a derived shadow alone, which knowledge.get does not open
        {"namespace": naming.shadow_of("team"), "source_uri": issue(6)},
        # a private item, which a standard tracker namespace does not serve
        {"namespace": "vault", "source_uri": issue(30)},
        {"namespace": "team", "source_uri": pull(9)},
    ]
    gate = tl.install(monkeypatch, Gate(respond=lambda sql, params: located))
    found = await loom_reads.item_documents(
        _source(),
        {
            5: [("issue", ref(5))],
            6: [("issue", ref(6))],
            9: [("issue", ref(9)), ("change", ref(9))],
            30: [("issue", ref(30))],
            40: [("issue", "acme/tools#40")],
        },
    )
    assert found == {5: ("team", issue(5)), 9: ("team", pull(9))}
    (read,) = gate.statements
    assert read.tag == "located" and "FROM loom.documents FINAL" in read.sql
    # each candidate's address in the binding's containers, once
    assert read.params["lg_located"] == sorted([issue(5), issue(6), issue(9), pull(9), issue(30)])


@dataclass
class Checks:
    """The namespaces checked, in order, as knowledge.get checks a namespace a call names
    (`fetch_items.authorize_items`), and those the check refuses."""

    names: list[str] = field(default_factory=list)
    refused: set[str] = field(default_factory=set)


@pytest.fixture
def checked(monkeypatch: pytest.MonkeyPatch) -> Checks:
    from server.knowledge.app import fetch_items

    checks = Checks()

    async def authorize_items(org: str, namespaces: Any) -> frozenset[str]:
        asked = list(namespaces)
        checks.names.extend(asked)
        return frozenset(ns for ns in asked if ns not in checks.refused)

    monkeypatch.setattr(fetch_items, "authorize_items", authorize_items)
    return checks


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch, checked: Checks) -> list[Any]:
    """The knowledge.get requests the delegations send: issue 5 is found with its graph,
    issue 7 with a graph the read cut, any other item is not."""
    from server.knowledge.api.models_knowledge import FetchItemOut, KnowledgeGetOutput
    from server.knowledge.api.models_links import Graph, GraphEdge
    from server.knowledge.app import read_receipts

    sent: list[Any] = []

    async def get(request: Any) -> KnowledgeGetOutput:
        sent.append(request)
        items = [
            FetchItemOut(
                found=i.source_uri in (issue(5), issue(7)),
                source_uri=i.source_uri,
                namespace=i.namespace,
                title="#5 Crash on start",
                source_link="https://example.com/5",
                created_at="2026-01-02T03:04:05Z",
            )
            for i in request.items
        ]
        edge = GraphEdge.model_validate(
            {
                "from": pull(9),
                "to": issue(5),
                "relation": "resolves",
                "direction": "in",
                "authority": "strong",
                "basis": "declared",
                "asserters": ["field:closes"],
                "hop": 1,
            }
        )
        if request.links is None:
            return KnowledgeGetOutput(found=any(i.found for i in items), source_uri="", items=items)
        # the graph alone (`fields` the address alone): no item, found when one is live
        cut = any(i.source_uri == issue(7) for i in request.items)
        return KnowledgeGetOutput(
            found=any(i.found for i in items),
            source_uri="",
            graph=Graph(nodes=[], edges=[edge], truncated=cut),
        )

    monkeypatch.setattr(read_receipts, "receipted_knowledge_get", get)
    return sent


async def test_evidence_is_one_fetch_of_the_located_documents_without_their_text(
    fetched, checked
) -> None:
    from server.knowledge.api.models_knowledge import FetchItemOut
    from server.knowledge.app.document_reads import FETCH_ALWAYS
    from server.operations import read_projection

    src = LoomSource(_scope("team", "vault"))
    evidence = await loom_reads.fetch(src, {5: ("team", issue(5)), 6: ("vault", issue(6))})
    # the fetched title, its number prefix kept
    assert evidence == {
        5: {
            "source_uri": issue(5),
            "namespace": "team",
            "title": "#5 Crash on start",
            "source_link": "https://example.com/5",
            "created_at": "2026-01-02T03:04:05Z",
            "authority": "unrated",
            "synced_from": None,
        }
    }
    (request,) = fetched
    # addressed to the first item's namespace, one the caller reads, never to the tracker
    # namespace, and checked first as the op checks each other item's namespace
    assert request.namespace == "team" and request.links is None
    assert checked.names == ["team"]
    assert [(i.namespace, i.source_uri) for i in request.items] == [
        ("team", issue(5)),
        ("vault", issue(6)),
    ]
    assert request.fields == list(loom_reads.EVIDENCE_FIELDS)
    assert "content" not in read_projection.resolve(
        FetchItemOut, request.fields, always=FETCH_ALWAYS
    )


async def test_evidence_goes_to_the_number_whose_document_the_item_names(
    monkeypatch: pytest.MonkeyPatch, fetched
) -> None:
    from server.knowledge.app import read_receipts

    answered = read_receipts.receipted_knowledge_get

    async def get(request: Any) -> Any:
        # the items in another order than asked: each names its own document
        out = await answered(request)
        return out.model_copy(update={"items": list(reversed(out.items or []))})

    monkeypatch.setattr(read_receipts, "receipted_knowledge_get", get)
    src = LoomSource(_scope("team"))
    evidence = await loom_reads.fetch(src, {5: ("team", issue(5)), 7: ("team", issue(7))})
    assert {n: e["source_uri"] for n, e in evidence.items()} == {5: issue(5), 7: issue(7)}


async def test_evidence_is_read_only_in_the_read_namespaces_the_caller_reads(fetched) -> None:
    src = LoomSource(_scope("team"))
    evidence = await loom_reads.fetch(src, {5: ("vault", issue(5)), 7: ("team", issue(7))})
    assert list(evidence) == [7]
    (request,) = fetched
    assert request.namespace == "team"
    assert [(i.namespace, i.source_uri) for i in request.items] == [("team", issue(7))]
    # no item in a namespace the caller reads: no call
    assert await loom_reads.fetch(src, {5: ("vault", issue(5))}) == {}
    assert len(fetched) == 1


async def test_evidence_past_the_fetch_bound_is_read_for_the_lowest_numbers(
    monkeypatch: pytest.MonkeyPatch, fetched
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_fetch_max_items", 1)
    src = LoomSource(_scope("team"))
    evidence = await loom_reads.fetch(src, {6: ("team", issue(6)), 5: ("team", issue(5))})
    assert list(evidence) == [5]
    assert [i.source_uri for i in fetched[0].items] == [issue(5)]


async def test_a_subject_s_edges_are_its_document_s_graph(fetched, checked) -> None:
    from server.knowledge.api.models_links import LinksRequest

    src = LoomSource(_scope("team"))
    edges = await loom_reads.graph_edges(src, ("team", issue(5)))
    assert edges is not None
    assert [(e.from_, e.to, e.relation) for e in edges] == [(pull(9), issue(5), "resolves")]
    (request,) = fetched
    # the graph alone: strong links, both directions, one hop
    assert request.links == LinksRequest() and request.fields == ["source_uri"]
    # addressed to the item's own namespace, as the caller's own read of it is: its link
    # scope is that namespace's, never the tracker namespace's
    assert request.namespace == "team"
    assert [(i.namespace, i.source_uri) for i in request.items] == [("team", issue(5))]
    # a document the read did not find, or whose graph it cut, says nothing of its links
    assert await loom_reads.graph_edges(src, ("team", issue(6))) is None
    assert await loom_reads.graph_edges(src, ("team", issue(7))) is None
    # nor does an item outside the read namespaces the caller reads, which is never read
    assert await loom_reads.graph_edges(LoomSource(_scope()), ("team", issue(5))) is None
    assert await loom_reads.graph_edges(src, ("vault", issue(5))) is None
    assert len(fetched) == 3 and checked.names == ["team"] * 3


async def test_a_namespace_its_check_refuses_is_never_read(fetched, checked) -> None:
    """The namespace a knowledge.get is addressed to is checked before the call; refused,
    nothing is read and the answer says nothing of the items or their links."""
    checked.refused.add("team")
    src = LoomSource(_scope("team", "vault"))
    assert await loom_reads.fetch(src, {5: ("team", issue(5)), 6: ("vault", issue(6))}) == {}
    assert await loom_reads.graph_edges(src, ("team", issue(5))) is None
    assert checked.names == ["team", "team"] and fetched == []


async def test_each_restricted_read_namespace_an_evidence_read_reads_leaves_one_audit_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the real checks, every namespace restricted and each item read as one
    document: the namespace the knowledge.get is addressed to, checked before the call, and
    the other one, checked by the op, each leave one `namespace.restricted_access` row,
    however many items they hold. The tracker namespace, whose row the transport's gate
    wrote, leaves none here."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import request_work
    from server.identity.app import namespace_classification, restricted_access
    from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
    from server.knowledge.app import fetch_items, read_receipts
    from server.observability import audit
    from server.operations.base import Role

    rows: list[str] = []

    async def emit(event_type: str, *, namespace: str, **_: Any) -> str:
        assert event_type == restricted_access.EVENT_TYPE
        rows.append(namespace)
        return ""

    async def read_one(request: KnowledgeGetInput) -> KnowledgeGetOutput:
        return KnowledgeGetOutput(found=True, source_uri=request.source_uri)

    async def get(request: KnowledgeGetInput) -> KnowledgeGetOutput:
        return await fetch_items.handle_items(request, read_one, None)

    tl.reach(monkeypatch, {"team": True, "vault": True})
    monkeypatch.setattr(namespace_classification, "is_restricted_cached", lambda _o, _n: True)
    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(read_receipts, "receipted_knowledge_get", get)
    viewer = AuthInfo(
        subject="ana",
        org=tl.ORG,
        namespaces=(tl.NAMESPACE, "team", "vault"),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )
    set_current_auth(viewer)
    request_work.begin().admitted = (tl.ORG, tl.NAMESPACE)
    src = LoomSource(_scope("team", "vault"))
    located = {5: ("team", issue(5)), 6: ("vault", issue(6)), 7: ("team", issue(7))}
    assert sorted(await loom_reads.fetch(src, located)) == [5, 6, 7]
    assert sorted(rows) == ["team", "vault"]


async def test_a_subject_s_edges_leave_out_the_private_items_the_binding_withholds(
    monkeypatch: pytest.MonkeyPatch, checked
) -> None:
    from server.core import naming
    from server.knowledge.api.models_knowledge import KnowledgeGetOutput
    from server.knowledge.api.models_links import Graph, GraphEdge, GraphNode
    from server.knowledge.app import read_receipts

    plan = "kb://vault/plan.md"
    ends = {
        issue(6): "team",
        "kb://docs/notes.md": "team",
        # an item outside the binding the caller reads: knowledge.get's own link scope
        issue(20): "other",
        # private: an item of the binding's container, its shadow's and another document
        issue(30): "vault",
        issue(31): naming.shadow_of("vault"),
        plan: "vault",
        # an entity, stored in no namespace
        "entity://component/cache": "",
    }

    def edge(far: str) -> GraphEdge:
        return GraphEdge.model_validate(
            {
                "from": far,
                "to": issue(5),
                "relation": "references",
                "direction": "in",
                "authority": "strong",
                "basis": "declared",
                "asserters": ["field:links"],
                "hop": 1,
            }
        )

    async def get(request: Any) -> KnowledgeGetOutput:
        nodes = [GraphNode(address=issue(5), kind="github", namespace="team", state="live", hop=0)]
        nodes += [
            GraphNode(address=a, kind="github", namespace=ns, state="live", hop=1)
            for a, ns in ends.items()
        ]
        graph = Graph(nodes=nodes, edges=[edge(a) for a in ends])
        return KnowledgeGetOutput(found=True, source_uri="", graph=graph)

    monkeypatch.setattr(read_receipts, "receipted_knowledge_get", get)
    scope = _scope("team", "vault")
    standard = await loom_reads.graph_edges(LoomSource(scope), ("team", issue(5)))
    assert [e.from_ for e in standard or []] == [
        issue(6),
        "kb://docs/notes.md",
        issue(20),
        "entity://component/cache",
    ]
    # a restricted tracker namespace serves the private items of its audience's containers
    private = LoomSource(scope, restricted=True, audience=(REPO,))
    served = await loom_reads.graph_edges(private, ("team", issue(5)))
    assert [e.from_ for e in served or []] == [
        issue(6),
        "kb://docs/notes.md",
        issue(20),
        issue(30),
        issue(31),
        "entity://component/cache",
    ]


async def test_a_failed_evidence_read_serves_the_items_without_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.observability import degradations
    from server.tracker.api.models import TrackerItemInput
    from server.tracker.app import handlers
    from server.tracker.app import source as tsource

    class Source:
        on_loom = True

        async def items_by_number(self, org: str, ns: str, nums: list[int]) -> dict:
            return {n: {"repo": REPO, "number": n, "is_pr": 0} for n in nums}

        async def edges_from(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:
            return []

    asked: list[Any] = []

    async def item_documents(src: Any, wanted: Any) -> dict[int, tuple[str, str]]:
        asked.append({n: list(c) for n, c in wanted.items()})
        return {n: ("team", issue(n)) for n in wanted}

    async def fetch(src: Any, located: Any) -> dict[int, dict[str, Any]]:
        if 6 in located:
            raise RuntimeError("the read failed")
        return {n: {"source_uri": a, "namespace": ns} for n, (ns, a) in located.items()}

    monkeypatch.setattr(tsource, "tracker_source", lambda org, ns: Source())
    monkeypatch.setattr(loom_reads, "item_documents", item_documents)
    monkeypatch.setattr(loom_reads, "fetch", fetch)
    degradations.begin()
    out = await handlers.handle_tracker_item(
        TrackerItemInput(org=tl.ORG, namespace=tl.NAMESPACE, numbers=[5])
    )
    assert asked == [{5: [("issue", ref(5))]}]
    assert out.items[0]["evidence"] == {"source_uri": issue(5), "namespace": "team"}
    assert degradations.current() == []
    out = await handlers.handle_tracker_item(
        TrackerItemInput(org=tl.ORG, namespace=tl.NAMESPACE, numbers=[5, 6])
    )
    assert [it["number"] for it in out.items] == [5, 6]
    assert all("evidence" not in it for it in out.items)
    assert degradations.current() == ["tracker: loom_evidence_unread (RuntimeError)"]


# --- similar items: Loom's search -------------------------------------------------------


def _scope(*namespaces: str) -> ReadScope:
    """The caller's scope over `namespaces`, `vault` restricted."""
    return ReadScope("d", tuple(namespaces), restricted=("vault",), label_sql="1")


CFG = TrackerNamespace(
    org=tl.ORG, namespace=tl.NAMESPACE, repos=(REPO,), store="loom", store_spec=SPEC
)


def _request(cfg: TrackerNamespace, scope: ReadScope, item: Any, **kw: Any) -> Any:
    """The search.query a similar read of `cfg`'s binding sends for `scope`'s caller."""
    return loom_reads.similar_request(cfg, SPEC, *loom_reads.similar_scope(cfg, scope), item, **kw)


def test_a_similar_search_reads_the_knowledge_section_alone_with_the_fixed_options() -> None:
    from server.memory.api.models_loom_search import SearchInput

    item = {"title": "Crash on start", "body": "x" * 5000, "created_at": datetime(2026, 1, 5)}
    request = _request(
        CFG,
        _scope("team", "vault"),
        item,
        text="pasted",
        frames=["f1"],
        families=["issue", "change"],
        top_k=10,
    )
    # the knowledge section alone: the search never reads the tracker back, and the memory
    # and tracker sections, which ask models, are not run
    assert request.sections == ["knowledge"]
    # addressed to a read namespace the caller reads, never to the tracker namespace: the
    # search checks each other one as a name it is sent; `vault` is restricted, and a
    # standard tracker namespace serves none of its items
    assert (request.namespace, request.namespaces) == ("team", ["team"])
    audience = dataclasses.replace(CFG, restricted=True, aud_containers=(REPO,))
    private = _request(
        audience, _scope("vault", "team"), None, text="a", frames=[], families=[], top_k=1
    )
    assert (private.namespace, private.namespaces) == ("vault", ["vault", "team"])
    # an audience that holds none of the binding's containers serves none of them either
    elsewhere = dataclasses.replace(audience, aud_containers=("acme/incidents",))
    assert _request(
        elsewhere, _scope("vault", "team"), None, text="a", frames=[], families=[], top_k=1
    ).namespaces == ["team"]
    assert request.query.startswith("Crash on start\nxxx")
    assert len(request.query) == loom_reads.SIMILAR_QUERY_CHARS
    assert request.kinds == ["github"]
    # the address prefixes of the families asked for in the binding's containers, where
    # they fit the search's; none where they do not
    assert request.uri_prefix == [
        "github://acme/widgets/pull/",
        "github://acme/widgets/issues/",
    ]

    def prefixes(cfg: TrackerNamespace, families: list[str], *names: str) -> list[str]:
        return _request(
            cfg, _scope(*names), None, text="a", frames=[], families=families, top_k=1
        ).uri_prefix

    two = dataclasses.replace(CFG, repos=(REPO, "acme/tools"))
    assert prefixes(two, ["issue"], "team") == [
        "github://acme/widgets/issues/",
        "github://acme/tools/issues/",
    ]
    five = dataclasses.replace(CFG, repos=tuple(f"acme/r{i}" for i in range(5)))
    assert len(prefixes(five, ["issue"], "team")) == 5
    assert prefixes(five, ["issue", "change"], "team") == []  # ten, past the search's eight
    # a search of restricted namespaces alone keeps to the audience's containers: two of
    # ten repositories fit, though the ten do not; beside a standard one, all ten count
    ten = dataclasses.replace(
        CFG,
        repos=tuple(f"acme/r{i}" for i in range(10)),
        restricted=True,
        aud_containers=("acme/r3", "acme/r7", "acme/elsewhere"),
    )
    assert prefixes(ten, ["issue", "change"], "vault") == [
        "github://acme/r3/pull/",
        "github://acme/r7/pull/",
        "github://acme/r3/issues/",
        "github://acme/r7/issues/",
    ]
    assert prefixes(ten, ["issue"], "vault", "team") == []
    assert request.until == datetime(2026, 1, 5, tzinfo=UTC) and request.date == "created"
    # the query rewrite off and no reranker, the knowledge section's model calls, so the
    # search asks no model (it still embeds the query); no literal pass or preference
    assert (request.literal, request.rewrite, request.rerank, request.prefer) == (
        "off",
        "off",
        "none",
        [],
    )
    # no similarity floor: under `literal: off` it would drop a hit the words matched
    assert request.min_similarity == 0
    assert (request.dedupe, request.collapse_documents, request.bodies) == (True, True, "none")
    assert (request.order, request.top_k) == ("relevance", 21)
    # the same request over the wire
    sent = request.model_dump(mode="json", exclude_unset=True)
    assert SearchInput.model_validate(sent) == request
    # a creation time read back with an offset is the same instant in UTC
    east = {**item, "created_at": datetime(2026, 1, 5, 2, tzinfo=timezone(timedelta(hours=2)))}
    shifted = _request(CFG, _scope("team"), east, text="", frames=[], families=["issue"], top_k=10)
    assert shifted.until == datetime(2026, 1, 5, tzinfo=UTC)
    pasted = _request(CFG, _scope("team"), None, text="a", frames=[], families=["issue"], top_k=50)
    assert (pasted.until, pasted.date, pasted.query) == (None, None, "a")
    assert pasted.top_k == 100  # search_top_k_max


def _candidate(kind: str, n: int, repo: str = REPO) -> dict[str, Any]:
    return {"kind": kind, "repo": repo, "number": n, "source_id": f"{repo}#{n}", "title": f"t{n}"}


@dataclass
class LoomSource:
    """A binding on Loom's store as the delegations read it: the caller's scope, the
    query item, the item projection's candidates and the record's duplicates and edges."""

    scope: ReadScope
    item: dict[str, Any] | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    namespace: str = tl.NAMESPACE
    mentions: list[dict[str, Any]] = field(default_factory=list)
    on_loom: bool = True
    containers: tuple[str, ...] = (REPO,)
    duplicates: list[dict[str, Any]] = field(default_factory=list)
    edges: list[dict[str, Any]] = field(default_factory=list)
    restricted: bool = False
    audience: tuple[str, ...] = ()

    @property
    def cfg(self) -> TrackerNamespace:
        return TrackerNamespace(
            org=tl.ORG,
            namespace=tl.NAMESPACE,
            repos=self.containers,
            store="loom",
            store_spec=SPEC,
            restricted=self.restricted,
            aud_containers=self.audience,
        )

    async def repos(self) -> list[str]:
        return list(self.containers)

    async def reads_loom(self) -> bool:
        return self.on_loom

    async def read_scope(self) -> ReadScope:
        return self.scope

    async def similar_item(self, org: str, ns: str, number: int) -> dict[str, Any] | None:
        return self.item

    async def duplicates_of(
        self, org: str, ns: str, *, number: int, limit: int = 20
    ) -> list[dict[str, Any]]:
        return self.duplicates

    async def edges_from(self, org: str, ns: str, refs: Any, rel_types: Any = None) -> list:
        return self.edges

    async def similar_mentions(self, org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
        self.mentions.append(kw)
        return [
            c for c in self.candidates if c["source_id"] in kw["refs"] and c["kind"] in kw["kinds"]
        ]


HITS = [
    {"source_uri": pull(9), "namespace": "team", "score": 0.9},
    # the query item itself
    {"source_uri": issue(5), "namespace": "team", "score": 0.8},
    {"source_uri": "kb://docs/notes.md", "namespace": "team", "score": 0.7},
    {"source_uri": issue(7), "namespace": "team", "score": 0.6},
    # another container, and a private item a standard tracker namespace does not serve
    {"source_uri": issue(40, "acme/tools"), "namespace": "team", "score": 0.5},
    {"source_uri": issue(30), "namespace": "vault", "score": 0.4},
    {"source_uri": issue(6), "namespace": "team", "score": 0.3},
    # an item the projection does not serve drops out
    {"source_uri": issue(8), "namespace": "team", "score": 0.2},
    {"source_uri": issue(6), "namespace": "team", "score": 0.1},
]
CANDIDATES = [_candidate("pr", 9), _candidate("issue", 6), _candidate("issue", 7)]


@dataclass
class Searched:
    """The search requests `similar` sends, each answered with `knowledge` (`wider`, when
    set, answers a read-on) and `coverage`: its ranked hits of the namespaces the request
    names and of the addresses its `uri_prefix` keeps, at most its `top_k`, as the search
    serves them."""

    sent: list[Any] = field(default_factory=list)
    knowledge: dict[str, Any] = field(default_factory=lambda: {"results": HITS})
    wider: dict[str, Any] | None = None
    coverage: Any = None

    def answer(self, request: Any) -> dict[str, Any]:
        knowledge = self.wider if self.wider is not None and len(self.sent) > 1 else self.knowledge
        named, prefixes = set(request.namespaces), tuple(request.uri_prefix)
        ranked = [
            h
            for h in knowledge.get("results") or []
            if h["namespace"] in named and h["source_uri"].startswith(prefixes or "")
        ]
        return {**knowledge, "results": ranked[: request.top_k]}


@pytest.fixture
def searched(monkeypatch: pytest.MonkeyPatch) -> Searched:
    from server.memory.api.models_loom_search import SearchOutput
    from server.memory.app.loom_search import handler

    seen = Searched()

    async def handle_search(request: Any) -> SearchOutput:
        seen.sent.append(request)
        return SearchOutput.model_construct(knowledge=seen.answer(request), coverage=seen.coverage)

    monkeypatch.setattr(handler, "handle_search", handle_search)
    return seen


@pytest.fixture
def ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """A graph read asks 8 candidates a row, at most 1000: a page of 13 without a date is
    the widest its legs keep within them, and 6 with one."""
    from server.settings import settings

    monkeypatch.setattr(settings, "vector_hnsw_rescore_multiplier", 8.0)
    monkeypatch.setattr(settings, "vector_index_candidate_ceiling", 1000)


def _similar(**kw: Any) -> TrackerSimilarInput:
    return TrackerSimilarInput(org=tl.ORG, namespace=tl.NAMESPACE, **kw)


async def test_similar_keeps_the_search_s_order_of_the_items_it_may_serve(
    searched, ceiling
) -> None:
    item = {
        "kind": "issue",
        "source_id": ref(5),
        "title": "Crash",
        "body": "on start",
        "created_at": datetime(2026, 1, 5),
    }
    # five repositories' two families are ten address prefixes, past the search's eight:
    # the search keeps documents of every address
    five = (REPO, *(f"acme/r{i}" for i in range(4)))
    src = LoomSource(_scope("team", "vault"), item, CANDIDATES, containers=five)
    found = await loom_reads.similar(src, _similar(issue_number=5, top_k=10))
    # scored by rank as a tracker leg's candidates are, the hit's own score beside
    assert [
        (r["kind"], r["number"], r["score"], r["search_score"], r["why"]) for r in found.rows
    ] == [
        ("pr", 9, 1 / 61, 0.9, ["search"]),
        ("issue", 7, 1 / 62, 0.6, ["search"]),
        ("issue", 6, 1 / 63, 0.3, ["search"]),
    ]
    assert found.status == "served" and "not_served" not in found.query
    assert (found.query["record"], found.relations) == ("empty", {})
    assert (found.query["store"], found.query["known"]) == ("loom", True)
    assert found.query["before"] == "2026-01-05T00:00:00+00:00"
    assert "namespaces_unsearched" not in found.query
    # `vault` holds no item the binding serves and is not searched. A document that is no
    # item, an item of another repository and issue 6 again took three places among too
    # few kept hits, so the search is read on once, wider by them: the dated page of 21 is
    # already past the widest a vector index's graph serves
    request, wider = searched.sent
    assert [(r.namespaces, r.top_k) for r in searched.sent] == [(["team"], 21), (["team"], 24)]
    assert wider == request.model_copy(update={"top_k": 24})
    assert request.uri_prefix == []
    assert request.sections == ["knowledge"] and request.query == "Crash\non start"
    # the tracker's own hydration of the hits, in their order, by their own refs
    (read,) = src.mentions
    assert (read["numbers"], read["kinds"], read["before"]) == ([9, 7, 6, 8], ["issue", "pr"], None)
    assert read["refs"] == [ref(9), ref(7), ref(6), ref(8)]


def _hidden(count: int) -> list[dict[str, Any]]:
    """`count` hits of private items of acme/tools in `vault`, which the caller reads there
    and a binding whose audience holds only REPO does not serve."""
    return [
        {"source_uri": issue(n, "acme/tools"), "namespace": "vault"} for n in range(50, 50 + count)
    ]


def _audience_source() -> LoomSource:
    """A restricted tracker namespace over REPO and acme/tools whose audience holds REPO."""
    return LoomSource(
        _scope("team", "vault"),
        None,
        CANDIDATES,
        containers=(REPO, "acme/tools"),
        restricted=True,
        audience=(REPO,),
    )


async def test_similar_reads_on_past_the_items_the_binding_does_not_serve(
    searched, ceiling
) -> None:
    searched.knowledge = {
        "results": [
            *_hidden(5),
            {"source_uri": issue(7), "namespace": "team", "score": 0.4},
            {"source_uri": issue(6), "namespace": "vault", "score": 0.3},
        ]
    }
    src = _audience_source()
    found = await loom_reads.similar(src, _similar(text="crash on start", top_k=2))
    # the first page of five held none of them: the search is read on once, wider by the
    # five places, and the items the binding serves keep their score by rank among them
    assert [(r["number"], r["score"], r["search_score"]) for r in found.rows] == [
        (7, 1 / 61, 0.4),
        (6, 1 / 62, 0.3),
    ]
    assert found.status == "served"
    assert [(r.top_k, r.namespaces) for r in searched.sent] == [
        (5, ["team", "vault"]),
        (10, ["team", "vault"]),
    ]
    # a page within the widest the graph serves is read on no wider than that, 13
    searched.sent.clear()
    searched.knowledge = {
        "results": [*_hidden(11), {"source_uri": issue(7), "namespace": "team", "score": 0.4}]
    }
    found = await loom_reads.similar(src, _similar(text="crash on start", top_k=5))
    assert ([r["number"] for r in found.rows], [r.top_k for r in searched.sent]) == ([7], [11, 13])
    # and a page of that width is not read on: the answer is what it holds
    searched.sent.clear()
    searched.knowledge = {
        "results": [*_hidden(13), {"source_uri": issue(7), "namespace": "team", "score": 0.4}]
    }
    found = await loom_reads.similar(src, _similar(text="crash on start", top_k=6))
    assert (found.rows, found.status, [r.top_k for r in searched.sent]) == ([], "empty", [13])


async def test_a_dated_page_is_read_on_no_wider_than_the_graph_serves_a_dated_one(
    searched, ceiling
) -> None:
    item = {
        "kind": "issue",
        "source_id": ref(5),
        "title": "Crash",
        "body": "on start",
        "created_at": datetime(2026, 1, 5),
    }
    src = dataclasses.replace(_audience_source(), item=item)
    searched.knowledge = {
        "results": [*_hidden(5), {"source_uri": issue(7), "namespace": "team", "score": 0.4}]
    }
    found = await loom_reads.similar(src, _similar(issue_number=5, top_k=2))
    # a creation-date filter doubles each leg's rows, so 6 is the widest dated page the
    # graph serves: the page of five lost five places and is read on to 6, not 10
    assert ([r["number"] for r in found.rows], [r.top_k for r in searched.sent]) == ([7], [5, 6])
    assert all(r.date == "created" for r in searched.sent)


async def test_a_read_on_appends_its_new_items_after_the_first_page_s(searched, ceiling) -> None:
    searched.knowledge = {
        "results": [*_hidden(4), {"source_uri": issue(7), "namespace": "team", "score": 0.4}]
    }
    # the wider search ranks issue 6 first and scores issue 7 otherwise
    searched.wider = {
        "results": [
            {"source_uri": issue(6), "namespace": "team", "score": 0.9},
            *_hidden(4),
            {"source_uri": issue(7), "namespace": "team", "score": 0.5},
        ]
    }
    found = await loom_reads.similar(_audience_source(), _similar(text="crash", top_k=2))
    # issue 7 keeps the first page's place and score; issue 6 follows it
    assert [(r["number"], r["score"], r["search_score"]) for r in found.rows] == [
        (7, 1 / 61, 0.4),
        (6, 1 / 62, 0.9),
    ]
    assert [r.top_k for r in searched.sent] == [5, 9]


async def test_a_page_is_read_on_only_when_it_lost_places_and_is_short(searched, ceiling) -> None:
    src = _audience_source()
    # enough items kept, though a hit the binding does not serve took a place
    searched.knowledge = {
        "results": [
            {"source_uri": issue(7), "namespace": "team", "score": 0.4},
            *_hidden(1),
            {"source_uri": issue(6), "namespace": "team", "score": 0.3},
        ]
    }
    found = await loom_reads.similar(src, _similar(text="crash", top_k=1))
    assert ([r["number"] for r in found.rows], len(searched.sent)) == ([7], 1)
    # a short page every hit of which is kept
    searched.sent.clear()
    searched.knowledge = {"results": [{"source_uri": issue(7), "namespace": "team"}]}
    found = await loom_reads.similar(src, _similar(text="crash", top_k=5))
    assert ([r["number"] for r in found.rows], len(searched.sent)) == ([7], 1)
    # a page at the search's cap, 100 for 50 items asked for, is never read on
    searched.sent.clear()
    searched.knowledge = {
        "results": [*_hidden(1), {"source_uri": issue(7), "namespace": "team", "score": 0.4}]
    }
    found = await loom_reads.similar(src, _similar(text="crash", top_k=50))
    assert ([r["number"] for r in found.rows], [r.top_k for r in searched.sent]) == ([7], [100])


async def test_a_read_on_the_deadline_cuts_answers_tracker_unavailable(
    monkeypatch: pytest.MonkeyPatch, searched, ceiling
) -> None:
    from server.tracker.app import similar
    from server.tracker.app import source as tsource

    searched.knowledge = {
        "results": [*_hidden(5), {"source_uri": issue(7), "namespace": "team", "score": 0.4}]
    }
    searched.wider = {"results": [], "cut_off": "deadline"}
    loom = _audience_source()
    monkeypatch.setattr(tsource, "tracker_source", lambda org, ns: loom)
    out = await similar.similar_in_namespace(_similar(text="crash on start", top_k=2))
    # never the first page's short answer
    assert out.tracker_unavailable and out.legs == {"search": "tracker_unavailable"}
    assert (out.items, [r.top_k for r in searched.sent], loom.mentions) == ([], [5, 10], [])


async def test_the_binding_s_item_prefixes_keep_other_documents_off_the_page(searched) -> None:
    # a read namespace that holds other repositories and other documents beside the one
    # repository the binding binds
    searched.knowledge = {
        "results": [
            *({"source_uri": issue(n, "acme/tools"), "namespace": "team"} for n in range(50, 55)),
            {"source_uri": "kb://docs/notes.md", "namespace": "team"},
            {"source_uri": issue(7), "namespace": "team", "score": 0.4},
        ]
    }
    src = LoomSource(_scope("team"), None, CANDIDATES)
    found = await loom_reads.similar(src, _similar(text="crash on start", kinds=["issue"], top_k=1))
    assert ([r["number"] for r in found.rows], found.status) == ([7], "served")
    (request,) = searched.sent
    assert (request.uri_prefix, request.top_k) == (["github://acme/widgets/issues/"], 3)


async def test_a_restricted_search_keeps_to_the_audience_s_item_prefixes(searched) -> None:
    # private items of acme/tools, a container of the binding the audience does not hold,
    # rank first in the one restricted namespace searched
    searched.knowledge = {
        "results": [*_hidden(5), {"source_uri": issue(7), "namespace": "vault", "score": 0.4}]
    }
    src = LoomSource(
        _scope("vault"),
        None,
        CANDIDATES,
        containers=(REPO, "acme/tools"),
        restricted=True,
        audience=(REPO,),
    )
    found = await loom_reads.similar(src, _similar(text="crash on start", top_k=1))
    # the search keeps to the audience's item addresses: its one page of 3 serves issue 7
    assert ([r["number"] for r in found.rows], found.status) == ([7], "served")
    (request,) = searched.sent
    assert (request.namespaces, request.uri_prefix, request.top_k) == (
        ["vault"],
        ["github://acme/widgets/pull/", "github://acme/widgets/issues/"],
        3,
    )


async def test_a_read_namespace_whose_items_the_binding_never_serves_is_not_searched(
    searched,
) -> None:
    # a standard tracker namespace serves no private item: `vault`'s hits take no place
    searched.knowledge = {
        "results": [
            *({"source_uri": issue(n), "namespace": "vault"} for n in range(50, 55)),
            {"source_uri": issue(7), "namespace": "team", "score": 0.4},
        ]
    }
    found = await loom_reads.similar(
        LoomSource(_scope("team", "vault"), None, CANDIDATES), _similar(text="crash", top_k=1)
    )
    assert ([r["number"] for r in found.rows], found.status) == ([7], "served")
    assert [(r.top_k, r.namespaces) for r in searched.sent] == [(3, ["team"])]
    # a caller who reads only such namespaces searches nothing
    searched.sent.clear()
    found = await loom_reads.similar(LoomSource(_scope("vault")), _similar(text="crash"))
    assert (found.rows, found.status, searched.sent) == ([], "empty", [])
    # and so does a restricted tracker namespace whose audience holds none of its containers
    elsewhere = LoomSource(_scope("vault"), restricted=True, audience=("acme/incidents",))
    found = await loom_reads.similar(elsewhere, _similar(text="crash"))
    assert (found.rows, found.status, searched.sent) == ([], "empty", [])


async def test_a_hit_is_read_as_the_item_of_its_own_repository(searched) -> None:
    searched.knowledge = {"results": [{"source_uri": issue(7, "acme/tools"), "namespace": "team"}]}
    # the projection's rows of both repositories' number 7, the hit's last
    candidates = [{**_candidate("issue", 7, "acme/tools"), "title": "t"}, _candidate("issue", 7)]
    src = LoomSource(_scope("team"), None, candidates, containers=(REPO, "acme/tools"))
    found = await loom_reads.similar(src, _similar(text="crash on start"))
    assert [(r["repo"], r["title"]) for r in found.rows] == [("acme/tools", "t")]


async def test_the_hits_are_read_by_their_own_refs_however_many_repositories(
    monkeypatch: pytest.MonkeyPatch, searched
) -> None:
    # 11 repositories times 50 numbers is past the refs one keyed read binds
    repos = [f"acme/r{i:02d}" for i in range(11)]
    assert len(repos) * 50 > store_loom.BOUND_REFS_MAX
    tl.bind(monkeypatch, tl.loom_row(repos=repos))
    tl.reach(monkeypatch, {"team": True})
    gate = tl.install(monkeypatch, tl.LoomGate())
    hits = [issue(n, repos[n % len(repos)]) for n in range(1, 51)]
    searched.knowledge = {"results": [{"source_uri": u, "namespace": "team"} for u in hits]}
    await loom_reads.similar(_source(), _similar(text="crash on start", top_k=50))
    # one read of the hits' 50 refs, not one part per 512 of every number in every repository
    (read,) = [s for s in gate.statements if s.tag == "similar_mentions"]
    assert read.params["refs"] == sorted(f"{repos[n % len(repos)]}#{n}" for n in range(1, 51))
    # bound to the hits' own addresses, of the one family the statement reads
    assert read.params["lg_issue_bound"] == sorted(hits) and "lg_change_bound" not in read.params


async def test_an_incident_is_answered_over_the_families_and_named_not_served(searched) -> None:
    src = LoomSource(_scope("team"), None, CANDIDATES)
    found = await loom_reads.similar(
        src, _similar(text="crash on start", kinds=["issue", "incident"])
    )
    assert [r["number"] for r in found.rows] == [7, 6]
    assert found.query["not_served"] == ["incident"] and found.query["families"] == ["issue"]


async def test_a_caller_who_reads_no_read_namespace_searches_nothing(searched) -> None:
    found = await loom_reads.similar(LoomSource(_scope()), _similar(text="crash"))
    assert (found.rows, found.status) == ([], "empty")
    # a binding that binds no repository serves no item from any namespace
    bare = LoomSource(_scope("team"), None, CANDIDATES, containers=())
    found = await loom_reads.similar(bare, _similar(text="crash"))
    assert (found.rows, found.status) == ([], "empty")
    # a query with no word would list documents by date
    found = await loom_reads.similar(LoomSource(_scope("team")), _similar(text="-- !!"))
    assert (found.rows, found.status) == ([], "skipped")
    assert searched.sent == []


async def test_read_namespaces_past_the_search_s_limit_are_counted_unsearched(searched) -> None:
    names = [f"team-{i:03d}" for i in range(101)]
    found = await loom_reads.similar(LoomSource(_scope(*names)), _similar(text="crash"))
    assert found.query["namespaces_unsearched"] == 1
    (request,) = searched.sent
    assert request.namespaces == names[:100]
    # a restricted one a standard tracker namespace serves nothing from is not counted
    searched.sent.clear()
    standard = LoomSource(_scope(*names[:100], "vault"))
    found = await loom_reads.similar(standard, _similar(text="crash"))
    assert "namespaces_unsearched" not in found.query
    (request,) = searched.sent
    assert request.namespaces == names[:100]


async def test_similar_reads_the_query_item_s_record_beside_the_search(
    monkeypatch: pytest.MonkeyPatch, searched
) -> None:
    from server.tracker.app import similar
    from server.tracker.app import source as tsource
    from server.tracker.domain.errors import TrackerUnavailable

    item = {
        "kind": "issue",
        "source_id": ref(5),
        "title": "Crash",
        "body": "on start",
        "created_at": datetime(2026, 1, 5),
    }
    fixes = {
        "src_kind": store_loom.EDGE_TYPE["issue"],
        "src_ref": ref(5),
        "rel_type": "fixes",
        "dst_kind": store_loom.EDGE_TYPE["change"],
        "dst_ref": ref(9),
        "direction": "in",
    }
    loom = LoomSource(
        _scope("team"),
        item,
        CANDIDATES,
        duplicates=[{"source_id": ref(7), "rel_type": "duplicate_of"}],
        edges=[fixes],
    )
    monkeypatch.setattr(tsource, "tracker_source", lambda org, ns: loom)
    out = await similar.similar_in_namespace(_similar(issue_number=5, top_k=3))
    assert out.query["record"] == "served"
    assert [
        (i["number"], i["relation"], i["why"], i["score"], i["search_score"]) for i in out.items
    ] == [
        (9, "fixed_by", ["search", "fixed_by"], 0.01639, 0.9),
        (7, "duplicate_of", ["search", "duplicate_of"], 0.01613, 0.6),
        (6, "none", ["search"], 0.01587, 0.3),
    ]

    # a record that cannot be read says so; the items stand, no relation claimed
    async def unread(*args: Any, **kw: Any) -> None:
        raise TrackerUnavailable("the record read failed")

    monkeypatch.setattr(loom, "duplicates_of", unread)
    out = await similar.similar_in_namespace(_similar(issue_number=5, top_k=3))
    assert out.query["record"] == "tracker_unavailable"
    assert [(i["number"], i["relation"]) for i in out.items] == [
        (9, "none"),
        (7, "none"),
        (6, "none"),
    ]


async def test_a_failed_search_answers_once_the_record_read_beside_it_has_ended(
    monkeypatch: pytest.MonkeyPatch, searched
) -> None:
    import asyncio

    from server.core.errors import BackendUnavailableError
    from server.memory.app.loom_search import handler
    from server.tracker.app import similar
    from server.tracker.app import source as tsource

    item = {
        "kind": "issue",
        "source_id": ref(5),
        "title": "Crash",
        "created_at": datetime(2026, 1, 5),
    }
    loom = LoomSource(_scope("team"), item, CANDIDATES)
    ended: list[str] = []

    async def duplicates_of(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(0.01)
        ended.append("record")
        return []

    async def handle_search(request: Any) -> None:
        raise BackendUnavailableError("the search could not plan")

    monkeypatch.setattr(loom, "duplicates_of", duplicates_of)
    monkeypatch.setattr(handler, "handle_search", handle_search)
    monkeypatch.setattr(tsource, "tracker_source", lambda org, ns: loom)
    out = await similar.similar_in_namespace(_similar(issue_number=5))
    assert out.tracker_unavailable and out.legs == {"search": "tracker_unavailable"}
    # the record read ran to its end before the answer: nothing reads on after it
    assert ended == ["record"]


async def test_a_fan_out_scores_a_loom_binding_s_hits_as_one_leg_s_candidates(
    monkeypatch: pytest.MonkeyPatch, searched
) -> None:
    from server.tracker.api.models import TrackerSimilarOutput
    from server.tracker.app import common, similar
    from server.tracker.app import source as tsource
    from server.tracker.domain import similar as sim

    desk = "tracker-desk"
    searched.knowledge = {
        "results": [
            {"source_uri": pull(9), "namespace": "team", "score": 0.9},
            {"source_uri": issue(7), "namespace": "team", "score": 0.6},
            {"source_uri": issue(6), "namespace": "team", "score": 0.3},
        ]
    }
    loom = LoomSource(_scope("team"), None, CANDIDATES)
    monkeypatch.setattr(tsource, "tracker_source", lambda org, ns: loom)

    async def linked(org: str, ns: str) -> list[str]:
        return [tl.NAMESPACE, desk]

    async def one(input: Any, *, item_vector: Any = None) -> TrackerSimilarOutput:
        if input.namespace == tl.NAMESPACE:
            return await similar.similar_in_namespace(input)
        # another tracker's one leg, fused as its legs are
        ranked = sim.fuse(
            {"lexical": [{"source_id": f"desk#{n}", "kind": "issue", "number": n} for n in (1, 2)]}
        )
        return TrackerSimilarOutput(items=[similar._similar_item(r) for r in ranked])

    monkeypatch.setattr(common, "linked_trackers", linked)
    monkeypatch.setattr(similar, "_similar_one", one)
    out = await similar.handle_tracker_similar(_similar(text="crash on start", top_k=4))
    # a hit scores as the k-th candidate of another tracker's one leg, so neither pushes
    # the other's out
    assert [(i["namespace"], i["number"]) for i in out.items] == [
        (tl.NAMESPACE, 9),
        (desk, 1),
        (tl.NAMESPACE, 7),
        (desk, 2),
    ]


async def test_tracker_similar_on_loom_s_store_runs_the_search_leg_alone(
    monkeypatch: pytest.MonkeyPatch, searched
) -> None:
    from server.tracker.app import similar
    from server.tracker.app import source as tsource
    from server.tracker.domain.errors import TrackerUnavailable

    loom = LoomSource(_scope("team"), None, CANDIDATES)
    monkeypatch.setattr(tsource, "tracker_source", lambda org, ns: loom)
    out = await similar.similar_in_namespace(_similar(text="crash on start", top_k=1))
    assert out.legs == {"search": "served"} and out.query["store"] == "loom"
    assert not out.tracker_unavailable
    assert [
        (i["kind"], i["number"], i["why"], i["relation"], i["distance"]) for i in out.items
    ] == [("pr", 9, ["search"], "none", None)]

    async def unread(*args: Any, **kw: Any) -> None:
        raise TrackerUnavailable("the item read failed")

    monkeypatch.setattr(loom, "similar_item", unread)
    out = await similar.similar_in_namespace(_similar(issue_number=5))
    assert out.tracker_unavailable and out.legs == {"search": "tracker_unavailable"}
    assert out.items == [] and len(searched.sent) == 1
    # hits whose items cannot be read are no clearance
    monkeypatch.setattr(loom, "similar_mentions", unread)
    out = await similar.similar_in_namespace(_similar(text="crash on start", top_k=3))
    assert out.tracker_unavailable and out.legs == {"search": "tracker_unavailable"}
    assert out.items == [] and len(searched.sent) == 2


@pytest.mark.parametrize(
    ("knowledge", "leg"),
    [
        ({"results": [], "cut_off": "deadline"}, None),
        ({"error": "BACKEND_UNAVAILABLE", "results": []}, None),
        # a section the search skipped serves `{"results": []}`; its leg says why
        ({"results": []}, "skipped"),
        ({"results": []}, "cut_off"),
    ],
)
async def test_a_search_that_did_not_finish_is_no_empty_answer(
    monkeypatch: pytest.MonkeyPatch, searched, knowledge: dict[str, Any], leg: str | None
) -> None:
    from server.core.read_envelope import Coverage, LegCoverage
    from server.tracker.app import similar
    from server.tracker.app import source as tsource

    searched.knowledge = knowledge
    if leg is not None:
        legs = [LegCoverage(leg="knowledge", state=leg, reason="deadline")]
        searched.coverage = Coverage(complete=False, legs=legs, summary="")
    loom = LoomSource(_scope("team"), None, CANDIDATES)
    monkeypatch.setattr(tsource, "tracker_source", lambda org, ns: loom)
    out = await similar.similar_in_namespace(_similar(text="crash on start"))
    assert out.tracker_unavailable and out.legs == {"search": "tracker_unavailable"}
    assert out.items == [] and loom.mentions == []


# --- a field class hidden from the request -------------------------------------------------

# A read namespace the caller views declares a classed field, and the caller holds no class.
CLASSED = Declaration("team", "customer", "customer_id", "facet:gh/r1")
_READS: dict[str, Callable[[TrackerSource], Awaitable[Any]]] = {
    "edges_for": lambda src: loom_reads.edges_for(src, [ref(5)], None),
    "item_documents": lambda src: loom_reads.item_documents(src, {5: [("issue", ref(5))]}),
    "fetch": lambda src: loom_reads.fetch(src, {5: ("team", issue(5))}),
    "graph_edges": lambda src: loom_reads.graph_edges(src, ("team", issue(5))),
    "similar": lambda src: loom_reads.similar(src, _similar(text="crash on start")),
}


@pytest.mark.parametrize("read", sorted(_READS))
async def test_no_read_of_the_binding_serves_a_request_a_class_is_hidden_from(
    monkeypatch: pytest.MonkeyPatch, world, fetched, checked, searched, read: str
) -> None:
    """Each read asks the binding's scope first, which is refused: no statement, link
    read, in-process document read or search runs for the request."""
    from server.tracker.domain.errors import TrackerUnavailable

    classed_world(monkeypatch, [CLASSED])
    gate = tl.install(monkeypatch, Gate(respond=items))
    with pytest.raises(TrackerUnavailable, match="'customer_id'"):
        await _READS[read](_source())
    assert gate.statements == [] and (world.pages, world.head_reads) == ([], [])
    assert (fetched, checked.names, searched.sent) == ([], [], [])


async def test_a_subjects_edges_mask_a_link_under_a_field_class_hidden_where_its_asserting_item_is_stored(
    monkeypatch: pytest.MonkeyPatch, checked
) -> None:
    """The item's document is stored in `team`, a read namespace that classes nothing, and
    a document in `pub`, which hides `customer` from the request, asserts a link to it
    with a note that spells a value it holds: the edge the binding serves reads `masked`
    in the place of the value, with one values read that names the asserting item. `pub`
    is outside the binding's read namespaces: a class hidden in one of those refuses the
    read at the binding's scope. Fails when the graph alone of several items is served
    without its masking."""
    from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
    from server.knowledge.app import fetch_items, read_receipts

    async def read_one(request: KnowledgeGetInput) -> KnowledgeGetOutput:
        raise AssertionError("a read of the graph alone read a document")

    async def get(request: KnowledgeGetInput) -> KnowledgeGetOutput:
        return await fetch_items.handle_items(request, read_one, None)

    links = LinkWorld(reach={"pub", "team"})
    links.doc(issue(5), ns="team")
    links.doc("docs/p.md")
    links.link("docs/p.md", "docs/p.md", issue(5), attributes={"note": "about ACME-8"})
    links.install(monkeypatch)
    classed = classed_world(
        monkeypatch, [Declaration("pub", "customer", "customer_id", "facet:plans/customer")]
    )
    classed.value("docs/p.md", "ACME-8", ns="pub")
    monkeypatch.setattr(read_receipts, "receipted_knowledge_get", get)

    edges = await loom_reads.graph_edges(LoomSource(_scope("team")), ("team", issue(5)))

    assert [e.attributes for e in edges or []] == [{"note": f"about {MASKED}"}]
    assert [sorted(items) for items, _, _ in classed.reads] == [[("pub", "docs/p.md")]]
    assert checked.names == ["team"]


# --- a restricted tracker namespace that declares no audience ------------------------------


@pytest.mark.parametrize("read", sorted(_READS))
async def test_no_read_of_the_binding_serves_a_restricted_namespace_with_no_audience(
    monkeypatch: pytest.MonkeyPatch, world, fetched, checked, searched, read: str
) -> None:
    """Each read is refused at its admission with `AudienceRequired` naming the audience:
    no read scope is built, and no statement, link read, in-process document read or
    search runs for the request."""
    from server.tracker.domain.errors import AudienceRequired

    tl.bind(monkeypatch, tl.loom_row(spec=SPEC, restricted=True))
    gate = tl.install(monkeypatch, Gate(respond=items))
    gate.restricted.add(tl.NAMESPACE)
    with pytest.raises(AudienceRequired) as refused:
        await _READS[read](_source())
    assert refused.value.lacking == ["audience"]
    assert (gate.scopes, gate.statements) == ([], [])
    assert (world.pages, world.head_reads) == ([], [])
    assert (fetched, checked.names, searched.sent) == ([], [], [])


# --- a binding's health ------------------------------------------------------------------


def _two_namespaces(store: str = "loom") -> DbSource:
    """A binding of two tracker namespaces whose repositories differ."""
    return dataclasses.replace(
        tl.loom_row(spec=SPEC),
        store=store,
        namespaces={
            "qa-a": {"repos": ["o/a"], "restricted": False, "join_policy": ""},
            "qa-b": {"repos": ["o/b"], "restricted": False, "join_policy": ""},
        },
    )


@dataclass
class Counted:
    """The bindings a health read scoped, and each statement it ran with its scope, and
    the time bound of each."""

    cfgs: list[TrackerNamespace] = field(default_factory=list)
    statements: list[tuple[str, ReadScope, str]] = field(default_factory=list)
    bounds: list[float | None] = field(default_factory=list)


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> Counted:
    """The health reads, each statement answered by the figure it reads."""
    tl.reach(monkeypatch, {"team": True, "vault": True})
    seen = Counted()
    read_scope = loom_gate.read_scope

    async def scoped(cfg: TrackerNamespace, **kw: Any) -> ReadScope:
        seen.cfgs.append(cfg)
        return await read_scope(cfg, **kw)

    async def query_rows(sql: str, params: Any, *, scope: ReadScope, tag: str, **kw: Any) -> Any:
        seen.statements.append((sql, scope, tag))
        seen.bounds.append(kw["max_execution_s"])
        if "loom.item_links" in sql:
            return [{"rel_type": "fixes", "n": 3}]
        if "loom.document_facets" in sql:
            return [{"family": "change", "field": "state", "n": 1}]
        return [
            {"family": "issue", "n": 6, "unkeyed": 2},
            {"family": "change", "n": 4, "unkeyed": 0},
        ]

    monkeypatch.setattr(loom_gate, "read_scope", scoped)
    monkeypatch.setattr(loom_gate, "query_rows", query_rows)
    return seen


@pytest.mark.parametrize("store", ["loom", "external"])
async def test_ids_following_addresses_counts_once_over_every_namespace_s_repos(
    counted, store: str
) -> None:
    # an external binding's row with a candidate spec: a switch to Loom's store
    assert await loom_reads.ids_following_addresses(_two_namespaces(store), SPEC) == 2
    (cfg,) = counted.cfgs
    assert (cfg.store, cfg.store_spec, cfg.repos) == ("loom", SPEC, ("o/a", "o/b"))
    # the items figure's read: an item counted once by its address
    ((sql, scope, tag),) = counted.statements
    assert tag == "health_items" and "uniqExactIf(source_uri, host_document_id = '')" in sql
    assert scope.prefixes == {
        "issue": ("github://o/a/issues/", "github://o/b/issues/"),
        "change": ("github://o/a/pull/", "github://o/b/pull/"),
    }
    assert {scope.params[f"lg_{f}_p{i}"] for f in ("issue", "change") for i in (0, 1)} == {
        p for ps in scope.prefixes.values() for p in ps
    }


async def test_health_counts_each_figure_once_and_names_no_unread_namespace(
    monkeypatch: pytest.MonkeyPatch, counted
) -> None:
    from server.observability import degradations
    from server.settings import settings

    monkeypatch.setattr(settings, "tracker_source_check_timeout_s", 7.5)
    degradations.begin()
    health = await loom_reads.health(_two_namespaces(), SPEC)
    assert health.model_dump() == {
        "items": {"change": 4, "issue": 6},
        "ids_follow_addresses": 2,
        # only changes hold these columns: one of the four holds a state
        "columns": {"base_branch": 0.0, "merged_at": 0.0, "state": 0.25},
        "links": {"duplicate_of": 0, "fixes": 3, "references": 0},
        "unreadable_namespaces": 1,
    }
    # the items and their ids in one read of the documents, then the columns and the links
    assert sorted(tag for *_, tag in counted.statements) == [
        "health_columns",
        "health_items",
        "health_links",
    ]
    # each reads every item of the binding: under the check's bound, not a keyed read's
    assert counted.bounds == [7.5, 7.5, 7.5]
    # the figures follow the caller's reach: no cache keeps them
    assert not degradations.keepable()


@pytest.mark.parametrize(
    ("failing", "unread"),
    [("health_links", {"links"}), ("health_items", {"items", "ids_follow_addresses", "columns"})],
)
async def test_a_figure_whose_statement_fails_is_null_and_the_others_stand(
    monkeypatch: pytest.MonkeyPatch, counted, failing: str, unread: set[str]
) -> None:
    from server.core.errors import BackendUnavailableError
    from server.observability import degradations

    answered = loom_gate.query_rows

    async def query_rows(sql: str, params: Any, *, tag: str, **kw: Any) -> Any:
        if tag == failing:
            raise BackendUnavailableError("past its time budget")
        return await answered(sql, params, tag=tag, **kw)

    monkeypatch.setattr(loom_gate, "query_rows", query_rows)
    degradations.begin()
    health = (await loom_reads.health(_two_namespaces(), SPEC)).model_dump()
    # a column's share needs the items' counts
    assert {k for k, v in health.items() if v is None} == unread
    assert health["unreadable_namespaces"] == 1
    if "items" not in unread:
        assert (health["items"], health["columns"]["state"]) == ({"change": 4, "issue": 6}, 0.25)
    assert degradations.current() == [
        "tracker: loom_health_unread (BACKEND_UNAVAILABLE: past its time budget)"
    ]


async def test_health_with_no_readable_namespace_counts_every_figure_zero(
    monkeypatch: pytest.MonkeyPatch, counted
) -> None:
    tl.reach(monkeypatch, {})
    health = await loom_reads.health(_two_namespaces(), SPEC)
    # the same fields as a reader's, each 0, and no statement read
    assert health.model_dump() == {
        "items": {"change": 0, "issue": 0},
        "ids_follow_addresses": 0,
        "columns": {"base_branch": 0.0, "merged_at": 0.0, "state": 0.0},
        "links": {"duplicate_of": 0, "fixes": 0, "references": 0},
        "unreadable_namespaces": 3,
    }
    assert counted.statements == []


async def test_health_and_the_address_count_are_served_where_a_class_is_hidden(
    monkeypatch: pytest.MonkeyPatch, counted
) -> None:
    """The health statements and the address count select a family, a field name, a
    relation type and counts, and no value, so a request a field class is hidden from in a
    read namespace it views reads them. A column added to one of them fails here."""
    classed_world(monkeypatch, [CLASSED])
    assert await loom_reads.ids_following_addresses(_two_namespaces(), SPEC) == 2
    health = await loom_reads.health(_two_namespaces(), SPEC)
    assert health.model_dump() == {
        "items": {"change": 4, "issue": 6},
        "ids_follow_addresses": 2,
        "columns": {"base_branch": 0.0, "merged_at": 0.0, "state": 0.25},
        "links": {"duplicate_of": 0, "fixes": 3, "references": 0},
        "unreadable_namespaces": 1,
    }
    # the text before each statement's first FROM: what it selects
    assert {(tag, sql.split(" FROM ", 1)[0]) for sql, _, tag in counted.statements} == {
        (
            "health_items",
            "SELECT family, uniqExact(source_uri) AS n,"
            " uniqExactIf(source_uri, host_document_id = '') AS unkeyed",
        ),
        (
            "health_columns",
            "SELECT d.family AS family, f.field AS field, uniqExact(d.source_uri) AS n",
        ),
        ("health_links", "SELECT rel_type, count() AS n"),
    }


@pytest.mark.parametrize("read", ["health", "ids_following_addresses"])
async def test_a_binding_s_health_reads_nothing_while_tracker_reads_are_off(
    monkeypatch: pytest.MonkeyPatch, counted, read: str
) -> None:
    from server.settings import settings
    from server.tracker.domain.errors import TrackerUnavailable

    monkeypatch.setattr(settings, "tracker_live_serve", False)
    with pytest.raises(TrackerUnavailable, match="LOOM_TRACKER_LIVE_SERVE is off"):
        await getattr(loom_reads, read)(_two_namespaces(), SPEC)
    # no scope is read and no statement runs
    assert counted.cfgs == [] and counted.statements == []
