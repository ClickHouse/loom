"""The edges of a tracker binding's items over Loom's store, read by the items' own keys:
only strong links of a relation the spec maps, between items of the spec's families in
the binding's containers that the caller reads, each far end resolved as a links read
resolves it; and the readers that follow an item's links (`edges_from`, `duplicates_of`,
the fix and release blocker reads) answer from them."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.domain import relations
from server.identity.domain.relations import RelationDef
from server.tracker.app import loom_reads
from server.tracker.domain import store_loom
from server.tracker.store.source import TrackerSource
from tests.fixtures.links.link_world import LinkWorld
from tests.unit import _tracker_loom as tl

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
    monkeypatch.setattr(loom_reads, "load_relations", w.load_relations)
    tl.bind(monkeypatch, tl.loom_row(spec=SPEC))
    tl.reach(monkeypatch, {"team": True, "vault": True}, restricted=("vault",))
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
    world.registries["vault"] = relations.index(
        [RelationDef("resolves", derived='{"path":[],"project":""}')]
    )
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
