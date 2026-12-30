"""`expand.links` on `search.query` and `knowledge.search`: once the hits are ranked, each
knowledge hit carries the links of its item the caller may read, each built as
`knowledge.get` with `links` builds it, in one bounded read for the whole page, and the
expansion moves, adds and drops no hit."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
from collections.abc import Sequence
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError as ModelError
from pydantic import create_model

from server.auth import fanout as auth_fanout
from server.auth.fanout import Fanout, Split
from server.core import diagnostics, request_work
from server.core.ch import current_query_tag, query_tag
from server.core.errors import PastTimeUnsupportedError, ValidationError
from server.core.field_classes import EVERY, MASKED, Declaration
from server.core.label_scope import ItemRef, LabelScope
from server.core.read_envelope import (
    Coverage,
    LegCoverage,
    ReplyBudget,
    coverage_add_leg,
    finish_coverage,
)
from server.identity.domain import relations
from server.knowledge.api.models_knowledge import (
    KnowledgeGetInput,
    KnowledgeGetOutput,
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.api.models_links import ExpandRequest, Graph
from server.knowledge.app import field_masking, item_links_read, knowledge_search, links_expand
from server.knowledge.app.item_links_read import disjoint
from server.knowledge.domain import addresses
from server.knowledge.domain.derived_rules import DerivedRule, Step, to_json
from server.knowledge.domain.findings import finding_address
from server.knowledge.domain.item_links import LINEAGE_ASSERTER, LogicalLink, merge_forms
from server.knowledge.domain.kinds.github_boards import BoardId, board_address
from server.memory.api.models_loom_search import SearchInput
from server.memory.app.decision_ends import DecisionEnd
from server.memory.app.loom_search import handler
from server.observability import degradations
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.reply_shape import ReplyShape
from server.settings import settings
from server.transport import reply_budget
from server.transport.arg_check import ignored_block
from tests.fixtures.links.link_world import AT, ORG, LinkWorld
from tests.unit._field_class_world import ClassedWorld, classed_world

P = "docs/p.md"
Q = "docs/q.md"
R = "docs/r.md"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    w = LinkWorld()
    w.doc(P, title="P")
    w.install(monkeypatch)

    async def every_replica(_migration: int) -> bool:
        return True

    async def fanned(org: str, namespace_scope: str | None, **_: Any) -> Fanout | None:
        """The caller's fan-out a knowledge search reads: the namespaces the reader reads."""
        if namespace_scope != "all_mine":
            return None
        return Fanout(org=org, namespaces=tuple(sorted(w.reach)), cap=len(w.reach))

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace, *(ns for ns in names if ns != namespace)]

    monkeypatch.setattr(links_expand, "fleet_at_cached", every_replica)
    monkeypatch.setattr(links_expand, "load_relations", w.load_relations)
    monkeypatch.setattr(links_expand, "load_relations_of", w.load_relations_of)
    monkeypatch.setattr(auth_fanout, "fanout_to_search", fanned)
    monkeypatch.setattr(knowledge_search, "readable_namespaces", named)
    return w


def _hit(uri: str, *, ns: str = "pub", score: float = 0.6) -> _SearchHit:
    return _SearchHit(
        source_uri=uri,
        chunk_idx=0,
        content=f"text of {uri}",
        tags=[],
        distance=1.0 - score,
        similarity=score,
        score=score,
        namespace=ns,
    )


async def _knowledge(
    monkeypatch: pytest.MonkeyPatch, hits: list[_SearchHit], **fields: Any
) -> dict[str, Any]:
    """The knowledge.search answer over a ranking that serves `hits`, dumped as on the
    wire."""

    async def ranked(_input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        return KnowledgeSearchOutput(
            results=[h.model_copy(deep=True) for h in hits], embedding_model="m"
        )

    monkeypatch.setattr(knowledge_search, "_ordinary_search", ranked)
    inp = KnowledgeSearchInput(org=ORG, namespace="pub", query="q", coverage="full", **fields)
    out = await knowledge_search.handle_knowledge_search(inp)
    return out.model_dump(mode="json")


# The namespaces a search.query plan's knowledge section reads, the error resolving its
# scope raised, or None for a plan whose knowledge section does not run.
KnowledgeReads = Sequence[str] | Exception | None


async def _plan(
    request: SearchInput,
    *,
    parked: Any = None,
    served: Any = None,
    named: Any = None,
    knowledge: KnowledgeReads = ("pub",),
) -> Any:
    """A search.query plan of `request` for what is held now, by relevance, with no named
    set of namespaces, whose knowledge section reads `knowledge`."""
    scope: Any = knowledge
    if knowledge is not None and not isinstance(knowledge, Exception):
        scope = SimpleNamespace(namespaces=list(knowledge))
    return SimpleNamespace(
        input=request,
        parked=parked,
        namespace=request.namespace,
        namespaces=(request.namespace,),
        view="full",
        order="relevance",
        instants=None,
        named=None,
        repo_namespace="",
        unread_count=None,
        order_applied=None,
        live_applied=None,
        recheck_applied=None,
        knowledge=None if scope is None else (scope, None),
    )


async def _query(
    monkeypatch: pytest.MonkeyPatch,
    hits: list[dict[str, Any]],
    *,
    knowledge: KnowledgeReads = ("pub",),
    **fields: Any,
) -> dict[str, Any]:
    """The search.query answer whose knowledge section reads `knowledge` and serves
    `hits`, dumped as on the wire; a section that does not run or whose scope failed
    serves none."""

    async def sections(_plan: Any, _deadline: Any) -> tuple[dict[str, Any], Coverage]:
        cov = Coverage(complete=True, summary="")
        if knowledge is None or isinstance(knowledge, Exception):
            return {}, cov
        coverage_add_leg(cov, LegCoverage(leg="knowledge", state="searched", hits=len(hits)))
        return {"knowledge": {"results": [dict(h) for h in hits]}}, cov

    monkeypatch.setattr(handler, "build_plan", functools.partial(_plan, knowledge=knowledge))
    monkeypatch.setattr(handler, "search_sections", sections)
    monkeypatch.setattr(handler, "_record_gap_miss", lambda *_a: None)
    out = await handler.handle_search(SearchInput(org=ORG, namespace="pub", query="q", **fields))
    return out.model_dump(mode="json")


def _leg(answer: dict[str, Any]) -> dict[str, Any] | None:
    legs = answer["coverage"]["legs"]
    return next((leg for leg in legs if leg["leg"] == links_expand.LEG), None)


def _others(hit: dict[str, Any]) -> list[str]:
    return [item["node"]["address"] for item in hit.get("linked", [])]


def _without_linked(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in h.items() if k not in ("linked", "linked_cut")} for h in hits]


def _size(payload: dict[str, Any]) -> int:
    return reply_budget.HTTP_MEASURE.whole(payload)


async def _fit(
    answer: dict[str, Any],
    chars: int,
    *,
    op: str = "knowledge.search",
    args: Any = None,
    shape: ReplyShape | None = None,
) -> dict[str, Any]:
    """`answer` as the HTTP transport sends it under a budget of `chars`, by `op`'s reply
    shape unless `shape` is given."""
    shape = shape or OPERATIONS_BY_NAME[op].reply_shape
    assert shape is not None
    fitted = await reply_budget.fit_reply(
        answer,
        ReplyBudget(chars, "call"),
        op=op,
        args=args or {},
        shape=shape,
        measure=reply_budget.HTTP_MEASURE,
    )
    return fitted.payload


EXPAND: dict[str, Any] = {"links": {}}


# --- what a hit carries -------------------------------------------------------------------


async def test_expanded_target_in_unreadable_namespace_is_absent_and_uncounted(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.doc(R, ns="restricted")
    world.link(P, P, Q)
    world.link(P, P, R)

    answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    [hit] = answer["results"]
    assert _others(hit) == [Q] and "linked_cut" not in hit
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["hits"]) == ("searched", 1)
    assert not answer["coverage"].get("withheld")


async def test_ranking_is_invariant_under_hidden_links(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.doc(R, ns="restricted")
    world.doc("docs/s.md")
    world.link(P, P, Q)
    world.link("docs/s.md", "docs/s.md", P)
    hits = [_hit(P, score=0.9), _hit("docs/s.md", score=0.5), _hit(Q, score=0.3)]

    plain = await _knowledge(monkeypatch, hits)
    without = await _knowledge(monkeypatch, hits, expand=EXPAND)
    world.link(P, P, R)  # a link to an item the reader may not read
    hidden = await _knowledge(monkeypatch, hits, expand=EXPAND)

    assert hidden["results"] == without["results"]
    assert _without_linked(without["results"]) == plain["results"]
    for key in ("truncated", "cut"):
        assert hidden.get(key) == without.get(key) == plain.get(key)
    assert [sorted(_others(h)) for h in hidden["results"]] == [[Q, "docs/s.md"], [P], [P]]


async def test_expansion_edge_equals_fetch_edge(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q, title="Q")
    world.doc("docs/s.md", title="S")
    world.link(P, P, Q, relation="fixes", asserter="field:fixes", basis="declared")
    world.link(P, P, Q, relation="fixes")
    world.link("docs/s.md", "docs/s.md", P, relation="mentions")
    world.link(P, P, "entity:error_code/62")

    [hit] = (await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND))["results"]
    graph = await world.get(P)

    assert [item["edge"] for item in hit["linked"]] == graph["edges"]
    assert [item["node"] for item in hit["linked"]] == graph["nodes"][1:]


async def test_a_node_reads_as_the_fetch_with_a_link_to_it_past_the_limit(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q, revision=2)
    world.link(P, P, Q, attributes={"revision": "1"})
    world.link(P, P, Q, relation="mentions", at=AT + timedelta(minutes=1))

    expand = {"links": {"limit": 1}}
    [hit] = (await _knowledge(monkeypatch, [_hit(P)], expand=expand))["results"]
    graph = await world.get(P)

    [item] = hit["linked"]
    assert item["edge"] == graph["edges"][0] and item["edge"]["relation"] == "mentions"
    assert item["node"] == graph["nodes"][1] and item["node"]["state"] == "revised"


async def test_each_hit_reads_relations_as_its_namespace_registers_them(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = "docs/a.md"
    world.reach.add("team")
    world.registries["team"] = relations.index(
        (relations.RelationDef("tracks", inverse="tracked_by"),)
    )
    world.doc(a, ns="team")
    world.doc(Q, ns="team")
    world.doc("docs/s.md")
    world.link(Q, Q, a, ns="team", relation="tracks")
    world.link(P, P, "docs/s.md")
    hits = [_hit(P), _hit(a, ns="team")]

    every = (await _knowledge(monkeypatch, hits, expand=EXPAND))["results"]
    expand = {"links": {"relations": ["tracked_by"]}}
    tracked = (await _knowledge(monkeypatch, hits, expand=expand))["results"]
    graph = await world.get(a, ns="team")

    assert [item["edge"] for item in every[1]["linked"]] == graph["edges"]
    assert graph["edges"][0]["relation"] == "tracked_by"  # the addressed namespace reads tracks
    assert _others(every[0]) == ["docs/s.md"]
    assert "linked" not in tracked[0] and _others(tracked[1]) == [Q]


async def test_a_hit_whose_namespace_lacks_a_relation_is_neither_placed_nor_scoped(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a hit that carries nothing is read anyway: its item placed by a head read
    and its namespace added to the scope's source plan and extractor checks, inside the
    op's remaining budget."""
    a, z = "docs/a.md", "docs/z.md"
    world.reach |= {"team", "zeta"}
    world.registries["team"] = relations.index(
        (relations.RelationDef("tracks", inverse="tracked_by"),)
    )
    world.doc(a, ns="team")
    world.doc(Q, ns="team")
    world.doc(z, ns="zeta")
    world.link(Q, Q, a, ns="team", relation="tracks")
    world.head_reads.clear()
    scope_for, also = item_links_read.scope_for, []

    async def scoped(org: str, namespace: str, **kw: Any) -> Any:
        also.append(sorted(kw.get("also", ())))
        return await scope_for(org, namespace, **kw)

    monkeypatch.setattr(item_links_read, "scope_for", scoped)
    expand = {"links": {"relations": ["tracked_by"]}}
    hits = [_hit(a, ns="team"), _hit(z, ns="zeta")]
    team, zeta = (await _knowledge(monkeypatch, hits, expand=expand))["results"]

    assert _others(team) == [Q] and "linked" not in zeta
    assert [ns for ns, _uris in world.head_reads if ns == "zeta"] == []
    assert also == [["team"]]


async def test_a_page_whose_namespaces_lack_the_relations_builds_no_scope(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an expansion none of whose hits' namespaces registers the relations sent
    still builds the links scope (its fan-out, source plan, label scope and audit
    downgrade) or reads links, or answers its leg otherwise than searched with no hit
    expanded."""
    z = "docs/z.md"
    world.reach |= {"team", "zeta"}
    world.registries["team"] = relations.index(
        (relations.RelationDef("tracks", inverse="tracked_by"),)
    )
    world.doc(z, ns="zeta")
    world.head_reads.clear()
    built: list[str] = []

    async def unbuilt(*_a: Any, **_k: Any) -> Any:
        built.append("scope")
        raise AssertionError("an expansion that follows no relation built a scope")

    monkeypatch.setattr(item_links_read, "scope_for", unbuilt)
    expand = {"links": {"relations": ["tracked_by"]}}
    answer = await _knowledge(monkeypatch, [_hit(z, ns="zeta")], expand=expand)

    [zeta] = answer["results"]
    assert "linked" not in zeta and built == [] and world.head_reads == []
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["hits"]) == ("searched", 0)


async def test_expansion_and_fetch_read_the_same_authority_rows(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.doc("docs/b.md")
    world.link(P, P, Q, asserter="field:x", basis="declared")
    world.link(P, P, Q, asserter="stated:text", authority="lead")
    world.link(P, P, "docs/b.md", authority="lead")

    for authority in ("strong", "all"):
        expand = {"links": {"authority": authority}}
        [hit] = (await _knowledge(monkeypatch, [_hit(P)], expand=expand))["results"]
        graph = await world.get(P, authority=authority)
        assert [item["edge"] for item in hit["linked"]] == graph["edges"], authority
    assert [item["edge"]["asserters"] for item in hit["linked"]] == [
        ["field:x", "stated:text"],
        ["stated:text"],
    ]


async def test_relations_select_the_links_a_hit_carries(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.doc("docs/s.md")
    world.link(P, P, Q, relation="fixes")
    world.link(P, P, "docs/s.md", relation="mentions")

    expand = {"links": {"relations": ["fixes"]}}
    [hit] = (await _knowledge(monkeypatch, [_hit(P)], expand=expand))["results"]

    assert _others(hit) == [Q]


async def test_rows_stored_under_a_rules_name_are_not_expanded(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A relation tombstoned before its name became a rule keeps the links stored under it.
    world.doc(Q)
    world.doc(R)
    world.link(P, P, Q, relation="fixes")
    world.link(P, P, R, relation="owned_by")
    owned_by = to_json(DerivedRule("owned_by", (Step("fixes", "out"),)))
    ix = relations.index([relations.RelationDef("owned_by", derived=owned_by)])

    async def load_relations(org: str, namespace: str) -> relations.RelationIndex:
        return ix

    monkeypatch.setattr(links_expand, "load_relations", load_relations)
    [hit] = (await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND))["results"]

    assert _others(hit) == [Q]


async def test_a_hit_without_readable_links_carries_no_field(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.link(Q, Q, "docs/s.md")  # Q's link ends at an item stored nowhere

    answer = await _knowledge(monkeypatch, [_hit(Q)], expand=EXPAND)

    assert "linked" not in answer["results"][0] and "linked_cut" not in answer["results"][0]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["hits"]) == ("searched", 0)


# --- the limit and its cut ----------------------------------------------------------------


async def test_limit_above_setting_is_clamped_and_named(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = world.hub(P, 30)
    world.doc("docs/hidden.md", ns="restricted")
    world.link(P, P, "docs/hidden.md")

    answer = await _knowledge(monkeypatch, [_hit(P)], expand={"links": {"limit": 50}})

    [hit] = answer["results"]
    assert settings.knowledge_links_expand_max == 10
    assert _others(hit) == hub[::-1][:10]  # newest first, as the fetch's first page
    cut = hit["linked_cut"]
    assert (cut["reason"], cut["remaining"]) == ("limit", 20)
    assert cut["next"] == {
        "op": "knowledge.get",
        "arguments": {"namespace": "pub", "source_uri": P, "links": {}},
    }
    [applied] = answer["applied"]
    assert {k: v for k, v in applied.items() if v is not None} == {
        "field": "expand.links.limit",
        "requested": 50,
        "served": 10,
        "setting": "knowledge_links_expand_max",
    }


async def test_a_limit_within_the_setting_is_served_as_sent(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.hub(P, 5)

    expand = {"links": {"limit": 2, "relations": ["references"], "authority": "all"}}
    answer = await _knowledge(monkeypatch, [_hit(P)], expand=expand)

    [hit] = answer["results"]
    assert len(hit["linked"]) == 2 and hit["linked_cut"]["remaining"] == 3
    assert hit["linked_cut"]["next"]["arguments"]["links"] == {
        "relations": ["references"],
        "authority": "all",
    }
    assert not answer.get("applied")


async def test_setting_zero_skips_with_leg_not_configured(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_expand_max", 0)
    world.doc(Q)
    world.link(P, P, Q)

    answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    assert "linked" not in answer["results"][0]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["reason"]) == ("skipped", "not_configured")
    assert world.pages == []


async def test_before_every_replica_reads_the_tables_nothing_is_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def not_yet(_migration: int) -> bool:
        return False

    monkeypatch.setattr(links_expand, "fleet_at_cached", not_yet)
    world.doc(Q)
    world.link(P, P, Q)

    answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    assert "linked" not in answer["results"][0] and world.pages == []
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["hits"]) == ("searched", 0)


# --- one bounded read -------------------------------------------------------------------


async def test_one_end_read_for_a_page_of_hits(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    hits = []
    for i in range(20):
        uri = f"docs/h{i:02d}.md"
        world.doc(uri)
        for j in range(3):
            world.doc(f"docs/h{i:02d}-{j}.md")
            world.link(uri, uri, f"docs/h{i:02d}-{j}.md")
        hits.append(_hit(uri, score=1.0 - i / 100))

    answer = await _knowledge(monkeypatch, hits, expand=EXPAND)

    assert [len(h["linked"]) for h in answer["results"]] == [3] * 20
    assert len(world.pages) == 1 and world.alias_reads == 1


async def test_hub_hit_reads_bounded_pages(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.hub(P, 5000)

    [hit] = (await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND))["results"]

    per_end = max(10, settings.knowledge_links_hub_degree) + 1
    assert world.pages and all(p.per_end == per_end for p in world.pages)
    assert sum(p.rows for p in world.pages) <= 2 * per_end
    assert len(hit["linked"]) == 10
    assert hit["linked_cut"]["reason"] == "limit" and "remaining" not in hit["linked_cut"]


async def test_an_item_whose_ends_the_reader_cannot_read_reads_as_without_them(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No cap on the pages tells the reader that rows it cannot read exist: the item is
    read to the end of its rows, and the answer is the one without them."""
    world.doc(Q)
    world.link(Q, Q, P)
    hits = [_hit(P), _hit(Q)]
    clear = await _knowledge(monkeypatch, hits, expand=EXPAND)
    per_end = max(10, settings.knowledge_links_hub_degree) + 1
    for i in range(6 * per_end):
        world.link(P, P, f"r/{i:05d}.md")  # an item stored where the reader reads nothing
    world.pages.clear()

    hidden = await _knowledge(monkeypatch, hits, expand=EXPAND)

    assert hidden["results"] == clear["results"]
    assert [_others(h) for h in hidden["results"]] == [[Q], [P]]
    leg, plain_leg = _leg(hidden), _leg(clear)
    assert leg is not None and plain_leg is not None
    assert (leg["state"], leg["hits"]) == (plain_leg["state"], plain_leg["hits"]) == ("searched", 2)
    assert len(world.pages) > 6


async def test_an_expansion_past_the_op_budget_is_cut_off(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.link(P, P, Q)
    ends = world.end_rows

    async def slow(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(5)
        return await ends(*args, **kwargs)

    monkeypatch.setattr(item_links_read.store, "end_rows", slow)
    monkeypatch.setattr(links_expand, "request_time_left_s", lambda _op: 0.01)

    answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    assert "linked" not in answer["results"][0]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["reason"]) == ("cut_off", "deadline")


async def test_a_reads_own_timeout_within_the_budget_is_unavailable(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the op's budget running out cuts the expansion off: a read that times out on
    its own fails it, and the leg is unavailable."""

    async def timed_out(*_a: Any, **_k: Any) -> Any:
        raise TimeoutError("the end read timed out")

    monkeypatch.setattr(item_links_read.store, "end_rows", timed_out)
    monkeypatch.setattr(links_expand, "request_time_left_s", lambda _op: 60.0)

    answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    assert "linked" not in answer["results"][0]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["reason"]) == ("unavailable", "INTERNAL_ERROR")


async def test_two_items_of_one_address_are_each_expanded(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.reach.add("team")
    world.doc(P, ns="team")
    world.doc(Q)
    world.doc("docs/t.md", ns="team")
    world.link(P, P, Q)
    world.link(P, P, "docs/t.md", ns="team")

    hits = [_hit(P), _hit(P, ns="team")]
    answer = await _knowledge(monkeypatch, hits, expand=EXPAND)

    assert len(world.pages) == 2  # the second item reads apart: its keys are the first's
    assert world.alias_reads == 1
    for hit in answer["results"]:
        graph = await world.get(P, ns=hit["namespace"])
        assert [item["edge"] for item in hit["linked"]] == graph["edges"]
        assert sorted(_others(hit)) == [Q, "docs/t.md"]


def test_disjoint_batches_keep_items_sharing_a_key_apart() -> None:
    from server.knowledge.app.item_links_read import SeedRef

    a = SeedRef("pub", P, P, "pub", (1, 2))
    b = SeedRef("team", P, P, "team", (1,))
    c = SeedRef("pub", Q, Q, "pub", (3,))
    assert disjoint([a, b, c]) == [[a, c], [b]]


# --- mirrored copies ----------------------------------------------------------------------

SID = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
COPY = f"drive/notes#{SID}"
OTHER = f"drive/plan#{SID}"


def _mirrored(world: LinkWorld, *, admitted: bool) -> None:
    """A source registered in `team` whose mirror `acl-1` holds two copies, the first
    linking to the second; the first admitted to the reader when `admitted`."""
    world.reach.add("team")
    world.mirror_sources[("acl-1", SID)] = "team"
    world.doc(COPY, ns="acl-1", tags=(f"source-id:{SID}",), title="Notes")
    world.doc(OTHER, ns="acl-1", tags=(f"source-id:{SID}",), title="Plan")
    world.admitted.add(("acl-1", OTHER))
    if admitted:
        world.admitted.add(("acl-1", COPY))
    world.link(COPY, "drive/notes", "drive/plan", ns="acl-1")


@pytest.mark.parametrize("admitted", [True, False])
async def test_a_dumped_mirrored_hit_expands_only_through_an_admitted_copy(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    _mirrored(world, admitted=admitted)
    hit = {"namespace": "team", "source_uri": "drive/notes", "score": 0.6}

    answer = await _query(monkeypatch, [hit], expand=EXPAND)

    [served] = answer["knowledge"]["results"]
    assert _others(served) == (["drive/plan"] if admitted else [])


@pytest.mark.parametrize("admitted", [True, False])
async def test_a_search_hit_expands_where_its_item_is_stored(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    _mirrored(world, admitted=admitted)
    hit = _hit("drive/notes", ns="team")
    hit._stored_at = ("acl-1", COPY)

    [served] = (await _knowledge(monkeypatch, [hit], expand=EXPAND))["results"]

    if not admitted:  # the copy is checked again: the search's word is not taken for it
        assert "linked" not in served
        return
    [item] = served["linked"]
    assert (item["edge"]["from"], item["edge"]["to"]) == ("drive/notes", "drive/plan")
    assert (item["node"]["namespace"], item["node"]["title"]) == ("team", "Plan")


async def test_a_hit_its_own_document_places_reads_no_copy_of_its_address(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source registered in `team` holds an admitted copy of `drive/notes`, and `team`
    holds a readable document of that address of its own. Fails when placing the hit
    reads the copy's head too, a read in every mirror of the namespace's sources that a
    hit whose own document is readable discards."""
    world.reach.add("team")
    world.mirror_sources[("acl-1", SID)] = "team"
    world.doc(COPY, ns="acl-1", tags=(f"source-id:{SID}",), title="Notes")
    world.admitted.add(("acl-1", COPY))
    world.doc("drive/notes", ns="team", title="Notes")
    world.doc("drive/todo", ns="team", title="Todo")
    world.link("drive/notes", "drive/notes", "drive/todo", ns="team")

    answer = await _knowledge(monkeypatch, [_hit("drive/notes", ns="team")], expand=EXPAND)

    [served] = answer["results"]
    assert _others(served) == ["drive/todo"]
    assert [uris for _, uris in world.head_reads if COPY in uris] == []


@pytest.mark.parametrize("unlisted", [OTHER, COPY])
async def test_a_search_hit_expands_only_through_copies_search_and_listing_show(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, unlisted: str
) -> None:
    """An expansion draws copies its caller did not name: a hit stored at a mirrored copy
    lists a linked copy only where search and listing show the reader both the copy at
    the link's other end and the hit's own copy, which is checked again before its links
    are read. With either left out the hit carries no `linked`; with both shown, the
    link."""
    _mirrored(world, admitted=True)
    world.unlisted.add(("acl-1", unlisted))
    hit = _hit("drive/notes", ns="team")
    hit._stored_at = ("acl-1", COPY)

    [left_out] = (await _knowledge(monkeypatch, [hit], expand=EXPAND))["results"]

    assert "linked" not in left_out
    world.unlisted.clear()
    [shown] = (await _knowledge(monkeypatch, [hit], expand=EXPAND))["results"]
    assert [item["edge"]["to"] for item in shown["linked"]] == ["drive/plan"]


# --- label shadows ------------------------------------------------------------------------

SHADOW = "pub~derived"
REMOVAL = "pub#1:restricted"


def _shadowed(world: LinkWorld, monkeypatch: pytest.MonkeyPatch, *, shadow: bool) -> None:
    """`pub`'s own `P` carries a removal the reader does not hold and links to `Q`; with
    `shadow`, the reader's readable shadow of `pub` holds a `P` of its own, which links to
    the shadow's `docs/s.md`. A search shows either as `P` in `pub`."""
    world.doc(Q)
    world.heads[("pub", P)].reach_removed = (REMOVAL,)
    world.link(P, P, Q)
    if shadow:
        world.doc(P, ns=SHADOW, title="P, derived")
        world.doc("docs/s.md", ns=SHADOW)
        world.link(P, P, "docs/s.md", ns=SHADOW)

    async def scope(org: str, targets: Any) -> LabelScope:
        shadows = {SHADOW: (0,)} if shadow else {}
        return LabelScope(
            targets=tuple(sorted(targets or ())), unheld={"pub": (REMOVAL,)}, shadows=shadows
        )

    monkeypatch.setattr(item_links_read.label_scope, "scope", scope)


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
@pytest.mark.parametrize("shadow", [True, False])
async def test_a_hit_expands_the_item_its_reader_may_read_at_its_address(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, op: str, shadow: bool
) -> None:
    """A hit that does not say where its item is stored expands the first item at its
    address the reader may read: the readable shadow's, never the namespace's own item
    whose removal the reader does not hold, whose links would show what it states."""
    _shadowed(world, monkeypatch, shadow=shadow)

    if op == "knowledge.search":
        [served] = (await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND))["results"]
    else:
        dumped = {"namespace": "pub", "source_uri": P, "score": 0.6}
        [served] = (await _query(monkeypatch, [dumped], expand=EXPAND))["knowledge"]["results"]

    assert _others(served) == (["docs/s.md"] if shadow else [])
    assert "linked_cut" not in served


X, H = "docs/x.md", "docs/h.md"
OPEN, HIDDEN = 7, 8  # the reader may read the first label set, not the second


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
async def test_a_hit_drawn_from_a_shadow_expands_its_item_under_the_reader_s_labels(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """A search draws a labelled document from its target's shadow, and its hit names the
    shadow until the reply presents the target. Fails when the hit is refused by reach on
    the shadow, which carries no linked item; or when the shadow joins the read's scope as
    a namespace of its own, whose rows the label scope then keeps whatever set they carry:
    the hit carries the link to a document of a set the reader lacks, and the link that
    document asserts."""
    world.shadows[SHADOW] = (OPEN,)
    world.doc(Q)
    world.doc(X, ns=SHADOW, label_set_id=OPEN)
    world.doc(H, ns=SHADOW, label_set_id=HIDDEN)
    world.link(X, X, Q, ns=SHADOW)
    world.link(X, X, H, ns=SHADOW)
    world.link(H, H, X, ns=SHADOW, relation="mentions")

    linked = await _linked(monkeypatch, op, X, SHADOW)

    assert [(i["edge"]["from"], i["edge"]["to"]) for i in linked] == [(X, Q)]
    assert [i["node"]["namespace"] for i in linked] == ["pub"]


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
async def test_a_hit_drawn_from_a_shadow_follows_its_target_s_relations(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """A labelled document's hit follows the relations its target registers, where its
    fetch reads it, and its cut's `next` reads it there. Fails when the hit is placed and
    followed under the shadow it names, which registers no relation: the hit carries no
    linked item, or a `next` addressed to the shadow, which the gate refuses every
    caller."""
    world.shadows[SHADOW] = (OPEN,)
    world.registries["pub"] = relations.index((relations.RelationDef("tracks"),))
    world.doc(Q)
    world.doc(R)
    world.doc(X, ns=SHADOW, label_set_id=OPEN)
    world.link(X, X, Q, ns=SHADOW, relation="tracks")
    world.link(X, X, R, ns=SHADOW, relation="tracks")
    expand = {"links": {"limit": 1, "relations": ["tracks"]}}

    if op == "knowledge.search":
        [served] = (await _knowledge(monkeypatch, [_hit(X, ns=SHADOW)], expand=expand))["results"]
    else:
        dumped = [{**DUMPED, "namespace": SHADOW, "source_uri": X}]
        [served] = (await _query(monkeypatch, dumped, expand=expand))["knowledge"]["results"]

    assert len(served["linked"]) == 1
    assert served["linked_cut"]["next"]["arguments"]["namespace"] == "pub"


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
async def test_an_expansion_notes_the_labelled_rows_it_serves_on_the_run_s_record(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when an expansion notes no row it serves: the hit's linked item is a labelled
    document's title, and the link it asserts carries its attributes, but the run's record
    holds only what the search noted of its hits, so a write drawn from the answer carries
    no label. A document of a set the reader lacks is served nothing and noted nowhere."""
    world.shadows[SHADOW] = (OPEN,)
    world.doc(X, ns=SHADOW, label_set_id=OPEN)
    world.doc(H, ns=SHADOW, label_set_id=HIDDEN)
    world.link(X, X, P, ns=SHADOW, attributes={"note": "from X"})
    world.link(H, H, P, ns=SHADOW, relation="mentions")

    with request_work.collect_served() as served:
        linked = await _linked(monkeypatch, op)

    assert [(i["edge"]["from"], i["edge"]["to"]) for i in linked] == [(X, P)]
    assert served.label_sets == {(SHADOW, OPEN)}
    assert "pub" in served.namespaces


# A per-item decision of `pub`, stored in its mirror, and the item of the mirror it governs
# from, whose list admits the reader.
PER_ITEM_MIRROR = "acl-00112233445566778899aabb"
GOVERNING = "chat://acme/general/1700000000.000100#source-1"


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
async def test_an_expansion_notes_the_item_a_per_item_decision_it_serves_governs_from(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when an expansion that serves a link to a per-item decision does not note the
    item the decision governs from as an item read: the check that admitted the decision
    notes nothing, so the answer's own note is the only one, and without it a write drawn
    from the answer reaches people the item's list does not admit."""
    stored = addresses.decision_address(PER_ITEM_MIRROR, "db-choice")
    shown = addresses.decision_address("pub", "db-choice")
    world.per_item[stored] = DecisionEnd(
        PER_ITEM_MIRROR,
        "Use the column store",
        "derived",
        shown="pub",
        shown_address=shown,
        access="per_item",
        item=GOVERNING,
    )
    world.link(P, P, stored)

    with request_work.collect_served() as served:
        linked = await _linked(monkeypatch, op)

    assert [i["node"]["address"] for i in linked] == [shown]
    assert served.items == {ItemRef(PER_ITEM_MIRROR, GOVERNING)}
    assert "pub" in served.namespaces


# --- a field class hidden from the request ------------------------------------------------

CLASSED = [Declaration("pub", "customer", "customer_id", "facet:plans/customer")]
DUMPED = {"namespace": "pub", "source_uri": P, "score": 0.6}


async def _linked(
    monkeypatch: pytest.MonkeyPatch, op: str, uri: str = P, ns: str = "pub"
) -> list[dict[str, Any]]:
    """The linked items `op` serves on its one hit, `uri` as `ns` shows it: a search model
    for `knowledge.search`, a dump for `search.query`."""
    if op == "knowledge.search":
        hits = [_hit(uri, ns=ns)]
        [served] = (await _knowledge(monkeypatch, hits, expand=EXPAND))["results"]
    else:
        dumped = [{**DUMPED, "namespace": ns, "source_uri": uri}]
        [served] = (await _query(monkeypatch, dumped, expand=EXPAND))["knowledge"]["results"]
    return list(served.get("linked", []))


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
async def test_a_linked_item_masks_the_values_its_own_item_holds_under_a_hidden_class(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """A linked item masks the values of a class hidden from the request: the node's title
    by the values its own item holds, the edge's attributes by those of the hit's item,
    which asserts the link, each counted once under the surface `search`, in one values
    read. A request that reads the class is served both whole with no values read."""
    classed = classed_world(monkeypatch, CLASSED)
    classed.value(Q, "ACME-7", ns="pub")
    classed.value(P, "ACME-8", ns="pub")
    world.doc(Q, title="Call with ACME-7")
    world.link(P, P, Q, attributes={"note": "about ACME-8"})

    [item] = await _linked(monkeypatch, op)

    assert (item["node"]["address"], item["node"]["title"]) == (Q, f"Call with {MASKED}")
    assert item["edge"]["attributes"] == {"note": f"about {MASKED}"}
    assert classed.counted == [("customer_id", "search", 2)]
    assert [sorted(items) for items, _, _ in classed.reads] == [[("pub", P), ("pub", Q)]]
    classed.held["pub"] = EVERY
    [whole] = await _linked(monkeypatch, op)
    assert whole["node"]["title"] == "Call with ACME-7"
    assert whole["edge"]["attributes"] == {"note": "about ACME-8"}
    assert len(classed.reads) == len(classed.counted) == 1


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
async def test_a_linked_edge_is_masked_by_the_item_its_hit_was_placed_at(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """A hit that does not say where its item is stored is placed at the readable shadow's
    document, whose links it carries: an edge's attribute that spells a value the shadow's
    item holds reads `masked`, under the class its target namespace declares."""
    classed = classed_world(monkeypatch, CLASSED)
    classed.value(P, "ACME-7", ns=SHADOW)
    _shadowed(world, monkeypatch, shadow=True)
    world.link(
        P, P, "docs/s.md", ns=SHADOW, relation="mentions", attributes={"note": "about ACME-7"}
    )

    linked = await _linked(monkeypatch, op)

    notes = {item["edge"]["relation"]: item["edge"]["attributes"] for item in linked}
    assert notes == {"references": {}, "mentions": {"note": f"about {MASKED}"}}
    assert classed.counted == [("customer_id", "search", 1)]


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
async def test_a_linked_edge_is_masked_by_the_item_that_asserts_its_link(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """A link the linked document asserts toward the hit's document carries the attributes
    that document stored: an attribute reads `masked` in the place of a value the
    asserting item holds under the hidden class and of one the hit's item holds, counted
    once as the one text it is, and the title of its node in the place of its item's
    value, in one values read that names both items."""
    classed = classed_world(monkeypatch, CLASSED)
    classed.value(Q, "ACME-7", ns="pub")
    classed.value(P, "ACME-8", ns="pub")
    world.doc(Q, title="Call with ACME-7")
    world.link(Q, Q, P, attributes={"note": "ACME-7 after ACME-8"})

    [item] = await _linked(monkeypatch, op)

    assert (item["edge"]["from"], item["edge"]["to"]) == (Q, P)
    assert item["edge"]["attributes"] == {"note": f"{MASKED} after {MASKED}"}
    assert (item["node"]["address"], item["node"]["title"]) == (Q, f"Call with {MASKED}")
    assert classed.counted == [("customer_id", "search", 2)]
    assert [sorted(items) for items, _, _ in classed.reads] == [[("pub", P), ("pub", Q)]]


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
@pytest.mark.parametrize("longer", [P, Q])
async def test_a_linked_edge_masks_whole_a_value_that_holds_a_value_of_another_of_its_items(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, op: str, longer: str
) -> None:
    """An edge is masked once, by the values of the hit's item and of the item that
    asserts its link together: an attribute that spells a value of one of them, which
    holds a value of the other, reads `masked` in the whole value's place, whichever of
    the two holds the longer one, counted once."""
    classed = classed_world(monkeypatch, CLASSED)
    classed.value(longer, "ACME-7", ns="pub")
    classed.value(Q if longer == P else P, "ACME", ns="pub")
    world.doc(Q)
    world.link(Q, Q, P, attributes={"note": "about ACME-7"})

    [item] = await _linked(monkeypatch, op)

    assert item["edge"]["attributes"] == {"note": f"about {MASKED}"}
    assert classed.counted == [("customer_id", "search", 1)]


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
async def test_a_linked_edges_cell_under_a_hidden_field_is_counted_once(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """An attribute an edge carries under the name of a hidden field reads `masked`,
    counted once, on a link that another item than the hit's asserts."""
    classed = classed_world(monkeypatch, CLASSED)
    world.doc(Q)
    world.link(Q, Q, P, attributes={"customer": "ACME-7"})

    [item] = await _linked(monkeypatch, op)

    assert item["edge"]["attributes"] == {"customer": MASKED}
    assert classed.counted == [("customer_id", "search", 1)]


async def test_an_expansion_whose_classes_cannot_be_read_expands_no_hit(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Field classes that cannot be read fail the expansion as any failed read of it does:
    the leg is `unavailable`, no hit carries a linked item, `degraded` names
    `links_expand_dropped` with the reason `field_classes_unavailable` and no proof is
    retained for items the answer does not serve. With the classes read, the same search
    expands the hit and retains its proof."""
    world.doc(Q, title="Call with ACME-7")
    world.link(P, P, Q)
    plain = await _knowledge(monkeypatch, [_hit(P)])
    retained: list[Any] = []
    monkeypatch.setattr(item_links_read.source_publication, "retain", retained.append)

    async def unread(org: str) -> Any:
        raise field_masking.FieldClassesUnavailable()

    with monkeypatch.context() as down:
        down.setattr(field_masking, "org_classes", unread)
        degradations.begin()
        answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)
        noted = degradations.current()

    assert answer["results"] == plain["results"]
    leg = _leg(answer)
    assert leg is not None
    assert (leg["state"], leg["reason"]) == ("unavailable", "BACKEND_UNAVAILABLE")
    assert noted == ["search: links_expand_dropped (field_classes_unavailable)"]
    assert retained == []
    assert _others((await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND))["results"][0]) == [Q]
    assert len(retained) == 1


# --- the items an edge is masked under, on every read that serves it ----------------------

S = "docs/s.md"
IN_TEAM = Declaration("team", "customer", "customer_id", "facet:plans/customer")
MIRROR = "acl-0123456789abcdef01234567"
GRAPH_READS = ("one document", "several items")


async def _document_graph(
    world: LinkWorld, uri: str = P, *, ns: str = "pub", **links: Any
) -> Graph:
    """The graph `knowledge.get` of the one document `uri` serves with `links`: read from
    the row the fetch served, built and masked in its handler's order."""
    row = world.seed_row(uri, ns=ns)
    inp = KnowledgeGetInput(org=ORG, namespace=ns, source_uri=uri, links=links)
    walk = await item_links_read.read_links(inp, row, call={})
    out = KnowledgeGetOutput(found=True, source_uri=uri, namespace=ns)
    out.graph = item_links_read.answer_graph(walk, None)
    await field_masking.mask_document(ORG, out, (row.namespace, row.source_uri))
    assert out.graph is not None
    return out.graph


async def _items_graph(world: LinkWorld, uri: str = P, *, ns: str = "pub", **links: Any) -> Graph:
    """The graph `knowledge.get` of several items serves for the item `uri` with `links`:
    read, built and masked in its handler's order."""
    item = {"namespace": ns, "source_uri": uri}
    inp = KnowledgeGetInput(org=ORG, namespace=ns, items=[item], links=links)
    walk = await item_links_read.read_item_links(inp, [(ns, uri)], call={}, records={})
    out = KnowledgeGetOutput(found=True, source_uri="")
    out.graph = item_links_read.answer_graph(walk, None)
    await field_masking.mask_graph(ORG, out)
    assert out.graph is not None
    return out.graph


async def _graph_of(read: str, world: LinkWorld, uri: str = P, **kw: Any) -> Graph:
    return await (_document_graph if read == "one document" else _items_graph)(world, uri, **kw)


async def _served_of_p(
    read: str, world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[dict[str, str]], dict[str, str]]:
    """What `read` serves of `P`: the attributes of each edge, and the title of the node
    at each other end by its address."""
    if read == "expansion":
        linked = await _linked(monkeypatch, "knowledge.search")
        titles = {item["node"]["address"]: item["node"]["title"] for item in linked}
        return [item["edge"]["attributes"] for item in linked], titles
    graph = await _graph_of(read, world)
    return [e.attributes for e in graph.edges], {n.address: n.title for n in graph.nodes[1:]}


@dataclasses.dataclass(frozen=True)
class _Asserted:
    """A link between `P`, the item read, and `Q`, from `source`: the items whose rows
    assert it, by namespace and address, the note each row stores, and that note as a
    read serves it."""

    source: str
    by: tuple[tuple[str, str], ...]
    note: str
    masked: str


# The value each item holds under `customer`, hidden in `pub` and in `team`.
HELD = {("pub", P): "ACME-8", ("pub", Q): "ACME-7", ("pub", R): "ACME-9", ("team", S): "ACME-5"}
ASSERTED = {
    "to the item read, by its from end": _Asserted(
        Q, (("pub", Q),), "ACME-7 after ACME-8", f"{MASKED} after {MASKED}"
    ),
    "from the item read, by its to end": _Asserted(
        P, (("pub", Q),), "about ACME-7", f"about {MASKED}"
    ),
    "by a third item": _Asserted(Q, (("pub", R),), "about ACME-9", f"about {MASKED}"),
    "by both ends": _Asserted(
        Q, (("pub", P), ("pub", Q)), "ACME-7 after ACME-8", f"{MASKED} after {MASKED}"
    ),
    "by two items, one in another namespace": _Asserted(
        Q, (("pub", R), ("team", S)), "ACME-9 with ACME-5", f"{MASKED} with {MASKED}"
    ),
    "by the item read, of its other end": _Asserted(
        P, (("pub", P),), "about ACME-7", f"about {MASKED}"
    ),
}


@pytest.mark.parametrize("read", [*GRAPH_READS, "expansion"])
@pytest.mark.parametrize("link", sorted(ASSERTED))
async def test_an_edge_is_masked_by_the_values_of_its_ends_and_of_every_item_that_asserts_its_link(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str, link: str
) -> None:
    """An edge's attribute reads `masked` in the place of each value its two ends and the
    items that assert its link hold under the hidden class, on a fetch of one document,
    of several items and on a search hit: whichever end the link is from, and whether an
    end, both ends, a third item or two items (one stored in another readable namespace)
    assert it. Two rows of one link store the same note, so no case rests on which row's
    attributes the link keeps. The node at the other end is masked by its own item, the
    one values read names exactly the items of the nodes and of the edge, and the edge's
    text and the node's title are counted once each. Fails when a read masks the edge
    under fewer items: the item read alone, the node it is from, or without its other
    end."""
    case = ASSERTED[link]
    classed = classed_world(monkeypatch, [*CLASSED, IN_TEAM])
    world.reach.add("team")
    world.doc(Q, title="Call with ACME-7")
    world.doc(R)
    world.doc(S, ns="team")
    for (ns, uri), value in HELD.items():
        classed.value(uri, value, ns=ns)
    for ns, owner in case.by:
        target = Q if case.source == P else P
        world.link(owner, case.source, target, ns=ns, attributes={"note": case.note})

    notes, titles = await _served_of_p(read, world, monkeypatch)

    assert notes == [{"note": case.masked}]
    assert titles == {Q: f"Call with {MASKED}"}
    items = sorted({("pub", P), ("pub", Q), *case.by})
    assert [sorted(named) for named, _, _ in classed.reads] == [items]
    surface = "search" if read == "expansion" else "fetch"
    assert classed.counted == [("customer_id", surface, 2)]


@pytest.mark.parametrize("read", GRAPH_READS)
async def test_an_edge_past_the_first_hop_is_masked_by_its_own_items(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """At depth 2 the first edge, which `P` asserts toward `Q`, reads `masked` in the
    place of `P`'s value. The second, which `Q` asserts toward `R`, is masked by the
    values of `Q` and `R`, as a read of `Q` serves it: `Q`'s value reads `masked`, and a
    value only `P` holds stays, since `P` is no end of that edge and does not assert it.
    Fails when every edge of a graph is masked under the item read."""
    classed = classed_world(monkeypatch, CLASSED)
    classed.value(P, "ACME-8", ns="pub")
    classed.value(Q, "ACME-7", ns="pub")
    world.doc(Q)
    world.doc(R)
    world.link(P, P, Q, attributes={"note": "about ACME-8"})
    world.link(Q, Q, R, attributes={"note": "ACME-7 before ACME-8"})

    graph = await _graph_of(read, world, depth=2)

    assert {(e.from_, e.to): e.attributes for e in graph.edges} == {
        (P, Q): {"note": f"about {MASKED}"},
        (Q, R): {"note": f"{MASKED} before ACME-8"},
    }


@pytest.mark.parametrize("read", GRAPH_READS)
async def test_an_edges_cell_reads_masked_under_a_name_hidden_where_an_item_of_it_is_stored(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """The item read is stored in `team`, which classes nothing, and the item that
    asserts the link to it in `pub`, which hides `customer`: the attribute the edge
    carries under that name reads `masked`, counted once. Fails when the names hidden
    where the asserting item is stored are not among those the edge is masked under."""
    classed = classed_world(monkeypatch, CLASSED)
    world.reach.add("team")
    world.doc(S, ns="team")
    world.doc(Q)
    world.link(Q, Q, S, attributes={"customer": "ACME-7"})

    graph = await _graph_of(read, world, S, ns="team")

    assert [e.attributes for e in graph.edges] == [{"customer": MASKED}]
    assert classed.counted == [("customer_id", "fetch", 1)]


async def test_a_nodes_own_page_masks_an_edge_as_the_walk_does(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page a cut node's `next` serves builds each edge with the items the walk
    records for it: the links of `P` read one a page, the second by the first page's
    `next`, are the edges the whole walk serves, each note `masked` in the place of the
    value of the item that asserts its link. Fails when a node's own page builds an edge
    that records no item."""
    classed = classed_world(monkeypatch, CLASSED)
    classed.value(Q, "ACME-7", ns="pub")
    classed.value(R, "ACME-9", ns="pub")
    world.doc(Q)
    world.doc(R)
    world.link(Q, Q, P, attributes={"note": "about ACME-7"})
    world.link(R, R, P, relation="mentions", attributes={"note": "about ACME-9"})

    first = await _document_graph(world, limit=1)
    cut = first.nodes[0].cut
    assert cut is not None and cut.reason == "limit"
    rest = await _document_graph(world, **cut.next.arguments["links"])
    whole = await _document_graph(world)

    paged = [*first.edges, *rest.edges]
    assert [e.attributes for e in paged] == [{"note": f"about {MASKED}"}] * 2
    assert [e.model_dump() for e in paged] == [e.model_dump() for e in whole.edges]


async def test_the_graph_alone_of_a_mirrored_copy_masks_an_edge_by_the_copys_values(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read of the graph alone is masked under the namespace and address as sent,
    which hold no value when a mirrored copy answers the address: the copy's values are
    stored under its mirror's name and its own address. The copy's node and the edge of
    the link the copy asserts both read `masked` in the place of the copy's value. The
    copy alone asserts the link, with a note, so its page looks the address read up in
    its mirror, which holds a second source's copy of that address that the plan does not
    admit. The page's one head read names the copies of both sources at either end, and
    the plan is asked to confirm the copy read, then, for the page, that copy and the
    copy at the other end, each once. The edge records those two, and the one values
    read names them beside the address as sent: the copy the plan does not admit is
    neither recorded nor named. Fails when the edge is masked under the address as sent,
    when the copies at the address read are read outside the page's one head read or one
    of them is confirmed twice for the page, or when a copy the plan does not admit is
    recorded."""
    world.reach.add("team")
    world.mirror_sources[(MIRROR, SID)] = "team"
    for uri, title in ((COPY, "Notes for ACME-7"), (OTHER, "Plan")):
        world.doc(uri, ns=MIRROR, tags=(f"source-id:{SID}",), title=title)
        world.admitted.add((MIRROR, uri))
    second = "6a1b2c3d-4e5f-4a6b-8c9d-0e1f2a3b4c5d"
    world.mirror_sources[(MIRROR, second)] = "team"
    world.doc(f"drive/notes#{second}", ns=MIRROR, tags=(f"source-id:{second}",))
    world.link(COPY, "drive/notes", "drive/plan", ns=MIRROR, attributes={"note": "about ACME-7"})
    classed = classed_world(monkeypatch, [IN_TEAM])
    classed.owners[(ORG, MIRROR)] = "team"
    classed.value(COPY, "ACME-7", ns=MIRROR)
    inp = KnowledgeGetInput(org=ORG, namespace="team", source_uri="drive/notes", links={})

    walk = await item_links_read.read_links(inp, call={})
    out = KnowledgeGetOutput(found=True, source_uri="drive/notes", namespace="team")
    out.graph = item_links_read.answer_graph(walk, None, graph_only=True)
    await field_masking.mask_document(ORG, out, ("team", "drive/notes"))

    assert out.graph is not None
    assert [n.title for n in out.graph.nodes] == [f"Notes for {MASKED}", "Plan"]
    assert [e.attributes for e in out.graph.edges] == [{"note": f"about {MASKED}"}]
    recorded = ((MIRROR, COPY), (MIRROR, OTHER))
    assert [e._masked_under for e in out.graph.edges] == [recorded]
    assert [sorted(items) for items, _, _ in classed.reads] == [
        [*recorded, ("team", "drive/notes")]
    ]
    copies = [COPY, f"drive/notes#{second}", OTHER, f"drive/plan#{second}"]
    assert [reads for reads in world.head_reads if OTHER in reads[1]] == [(MIRROR, copies)]
    assert world.confirmed == [(MIRROR, COPY), *recorded]


@pytest.mark.parametrize("read", GRAPH_READS)
async def test_a_fetch_refuses_when_the_values_of_an_item_that_asserts_a_served_link_cannot_be_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """`P` and `Q` are stored where nothing is classed, and the item that asserts their
    link in `team`, which hides `customer`: its values are among those the read must
    read, so a values read that fails refuses the graph. Fails when the values of an
    asserting item that is no node of the graph are not read."""
    classed_world(monkeypatch, [IN_TEAM])
    world.reach.add("team")
    world.doc(Q)
    world.doc(S, ns="team")
    world.link(S, Q, P, ns="team", attributes={"note": "about ACME-5"})

    async def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("down")

    monkeypatch.setattr(field_masking.store, "item_values", down)

    with pytest.raises(field_masking.FieldClassesUnavailable):
        await _graph_of(read, world)


@pytest.mark.parametrize("read", GRAPH_READS)
async def test_a_graph_served_to_a_request_that_reads_the_class_takes_no_values_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """A request that reads the class is served the edge and the node whole, and the
    items an edge records add no values read and no count."""
    classed = classed_world(monkeypatch, CLASSED)
    classed.held["pub"] = EVERY
    classed.value(Q, "ACME-7", ns="pub")
    world.doc(Q, title="Call with ACME-7")
    world.doc(R)
    world.link(R, Q, P, attributes={"note": "about ACME-7"})

    graph = await _graph_of(read, world)

    assert [e.attributes for e in graph.edges] == [{"note": "about ACME-7"}]
    assert graph.nodes[1].title == "Call with ACME-7"
    assert classed.reads == [] and classed.counted == []


T = "docs/t2.md"
NOTE = {"note": "about ACME-7"}
NOTE_MASKED = {"note": f"about {MASKED}"}


def _held_twice(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, target: str = Q, *, hides: str = "pub"
) -> ClassedWorld:
    """`pub` and `team` each hold `P` and `target`, the latter titled by its namespace
    and `ACME-7`, and `hides` hides `customer` from the request: its `P` holds `ACME-8`
    and its `target` `ACME-7`. `pub`'s `P` asserts `P -references-> target` with a note
    that spells `ACME-7`, and that link's end finds `pub`'s `target`."""
    world.reach.add("team")
    world.doc(P, ns="team")
    world.doc(target, title="Pub's ACME-7")
    world.doc(target, ns="team", title="Team's ACME-7")
    classed = classed_world(monkeypatch, CLASSED if hides == "pub" else [IN_TEAM])
    classed.value(P, "ACME-8", ns=hides)
    classed.value(target, "ACME-7", ns=hides)
    world.link(P, P, target, attributes=NOTE)
    return classed


async def _links_of_p(
    read: str, world: LinkWorld, monkeypatch: pytest.MonkeyPatch, uri: str = P, ns: str = "pub"
) -> tuple[list[tuple[str, dict[str, str]]], set[tuple[str, str, str]], list[Any]]:
    """What `read` serves of `uri` (`P` unless given) as `ns` shows it, its edges in the
    order of their relations: the relation and attributes of each, the namespace, address
    and title of each node at an other end, and the items each edge of a graph records
    (none for an expansion, whose edges are served dumped)."""
    if read == "expansion":
        linked = await _linked(monkeypatch, "knowledge.search", uri, ns)
        dumped = sorted((item["edge"] for item in linked), key=lambda e: e["relation"])
        ends = [item["node"] for item in linked]
        shown = {(n["namespace"], n["address"], n["title"]) for n in ends}
        return [(e["relation"], e["attributes"]) for e in dumped], shown, []
    graph = await _graph_of(read, world, uri, ns=ns)
    edges = sorted(graph.edges, key=lambda e: e.relation)
    return (
        [(e.relation, e.attributes) for e in edges],
        {(n.namespace or "", n.address, n.title or "") for n in graph.nodes[1:]},
        [e._masked_under for e in edges],
    )


@pytest.mark.parametrize("read", [*GRAPH_READS, "expansion"])
async def test_an_edge_is_masked_by_the_item_its_link_found_where_another_item_is_shown_at_its_address(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """`pub` and `team` each hold `P` and `Q`. The `mentions` link `team`'s `P` asserts
    finds `team`'s `Q` and sorts first, so the node at `Q` is `team`'s; the `references`
    link `pub`'s `P` asserts found `pub`'s `Q`, which holds a value under the class `pub`
    hides. That edge records `pub`'s `Q` beside the item shown and reads `masked` in the
    place of its value, counted once, on a fetch of one document, of several items and
    on a search hit, and the one values read names it. The node keeps `team`'s title
    whole, and the `mentions` edge records the item it found and the one that asserts
    it. Fails when an edge records, for its other end, the item shown at the address
    alone."""
    classed = _held_twice(world, monkeypatch)
    world.link(P, P, Q, ns="team", relation="mentions")

    notes, shown, recorded = await _links_of_p(read, world, monkeypatch)

    assert notes == [("mentions", {}), ("references", NOTE_MASKED)]
    assert shown == {("team", Q, "Team's ACME-7")}
    assert [sorted(items) for items, _, _ in classed.reads] == [[("pub", P), ("pub", Q)]]
    surface = "search" if read == "expansion" else "fetch"
    assert classed.counted == [("customer_id", surface, 1)]
    if read != "expansion":
        assert recorded == [
            (("pub", P), ("team", Q), ("team", P)),
            (("pub", P), ("team", Q), ("pub", Q)),
        ]


@pytest.mark.parametrize("read", GRAPH_READS)
async def test_an_edge_is_masked_by_a_namespaces_own_document_where_a_mirrored_copy_is_shown_at_its_address(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """`team` holds `S` and its own `drive/notes`, which holds a value under the class
    `team` hides, and a source registered in `team` holds two admitted copies. The
    `mentions` link the copy of `drive/plan` asserts finds the copy of `drive/notes` and
    sorts first, so the node at `drive/notes` is the copy's; the `references` link `S`
    asserts found `team`'s own document. That edge records the own document beside the
    copy and reads `masked` in the place of its value, and the one values read names
    both. The node keeps the copy's title whole. Fails when an edge records, for its
    other end, the copy shown at the address alone."""
    world.reach.add("team")
    world.mirror_sources[(MIRROR, SID)] = "team"
    world.doc(S, ns="team")
    world.doc("drive/notes", ns="team", title="Notes")
    for uri, title in ((COPY, "Notes copy for ACME-7"), (OTHER, "Plan copy")):
        world.doc(uri, ns=MIRROR, tags=(f"source-id:{SID}",), title=title)
        world.admitted.add((MIRROR, uri))
    classed = classed_world(monkeypatch, [IN_TEAM])
    classed.owners[(ORG, MIRROR)] = "team"
    classed.value("drive/notes", "ACME-7", ns="team")
    world.link(S, S, "drive/notes", ns="team", attributes=NOTE)
    world.link(OTHER, S, "drive/notes", ns=MIRROR, relation="mentions")

    graph = await _graph_of(read, world, S, ns="team")

    [edge] = [e for e in graph.edges if e.relation == "references"]
    assert edge.attributes == NOTE_MASKED
    assert edge._masked_under == (("team", S), (MIRROR, COPY), ("team", "drive/notes"))
    [node] = graph.nodes[1:]
    assert (node.namespace, node._stored_at) == ("team", (MIRROR, COPY))
    assert node.title == "Notes copy for ACME-7"
    named = [(MIRROR, COPY), (MIRROR, OTHER), ("team", S), ("team", "drive/notes")]
    assert [sorted(items) for items, _, _ in classed.reads] == [named]


@pytest.mark.parametrize(
    ("target", "hides", "read"),
    [
        *((Q, "pub", read) for read in (*GRAPH_READS, "expansion")),
        *((T, "team", read) for read in GRAPH_READS),
    ],
)
async def test_an_edge_joined_from_two_address_forms_is_masked_by_the_item_each_form_found(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, target: str, hides: str, read: str
) -> None:
    """`pub`'s `P` asserts `P -references-> target`, whose end finds `pub`'s `target`,
    and `team`'s `P` asserts the same relation toward an address `team` moved to
    `target`, whose end finds `team`'s. A read joins the two forms into one link, keyed
    by the form first in key order, and the node at `target` is the item that form
    found: toward `Q` the moved address is first and the node is `team`'s, toward `T`
    the link's own address is and the node is `pub`'s. The one edge records the item
    each form found, and its note reads `masked` in the place of the value the item
    stored where the class is hidden holds, counted once, with one values read that
    names it. Both rows store the same note, so the case rests on no rule of which row's
    attributes a joined link keeps. Fails when an edge records only the item the form
    its link is keyed by found."""
    moved = target.replace(".md", "-old.md")
    own_first = addresses.key(ORG, target) < addresses.key(ORG, moved)
    assert own_first == (target == T)  # the order of the two forms, which the case rests on
    classed = _held_twice(world, monkeypatch, target, hides=hides)
    world.alias(moved, target, ns="team", reason="moved")
    world.link(P, P, moved, ns="team", attributes=NOTE)

    notes, shown, recorded = await _links_of_p(read, world, monkeypatch)

    assert notes == [("references", NOTE_MASKED)]
    first, other = ("pub", "team") if own_first else ("team", "pub")
    assert shown == {(first, target, "Pub's ACME-7" if own_first else "Team's ACME-7")}
    assert [sorted(items) for items, _, _ in classed.reads] == [[(hides, P), (hides, target)]]
    surface = "search" if read == "expansion" else "fetch"
    assert classed.counted == [("customer_id", surface, 1)]
    if read != "expansion":
        assert recorded == [(("pub", P), (first, target), (other, target), ("team", P))]


async def test_a_nodes_own_page_masks_an_edge_under_the_item_its_link_found(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page a cut node's `next` serves records for an edge the items the walk records
    for it: the two links of `P`, read one a page, are the edges the whole walk serves,
    and the `references` edge, whose link found `pub`'s `Q` where `team`'s is shown,
    reads `masked` in the place of that item's value on its own page. Fails when a
    node's own page records fewer items for an edge than the walk does."""
    _held_twice(world, monkeypatch)
    world.link(P, P, Q, ns="team", relation="mentions")

    first = await _document_graph(world, limit=1)
    cut = first.nodes[0].cut
    assert cut is not None and cut.reason == "limit"
    rest = await _document_graph(world, **cut.next.arguments["links"])
    whole = await _document_graph(world)

    paged = [*first.edges, *rest.edges]
    assert [(e.relation, e.attributes) for e in paged] == [
        ("mentions", {}),
        ("references", NOTE_MASKED),
    ]
    assert [e.model_dump() for e in paged] == [e.model_dump() for e in whole.edges]
    assert [e._masked_under for e in paged] == [e._masked_under for e in whole.edges]


@pytest.mark.parametrize("read", GRAPH_READS)
async def test_an_edge_records_no_item_the_links_read_did_not_resolve(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """`pub`'s `Q` is withheld from the reader, so the `references` link whose end names
    it finds no item and is not served: the one edge is the `mentions` link's, which both
    `P`s assert and whose end finds `team`'s `Q`, and no edge and no values read names
    the withheld item. Fails when an edge records a place read from a link's row, the
    namespace of its asserting item with its other end's address, and not the item the
    links read resolved."""
    classed = _held_twice(world, monkeypatch)
    world.link(P, P, Q, ns="team", relation="mentions")
    world.link(P, P, Q, relation="mentions")
    world.withheld.add(("pub", Q))

    notes, shown, recorded = await _links_of_p(read, world, monkeypatch)

    assert notes == [("mentions", {})] and shown == {("team", Q, "Team's ACME-7")}
    assert recorded == [(("pub", P), ("team", Q), ("team", P))]
    assert [sorted(items) for items, _, _ in classed.reads] == [[("pub", P)]]


def test_a_bounded_read_records_the_places_of_the_forms_up_to_its_last_link() -> None:
    """A bounded read keeps the links up to its last one, each joined of the address
    forms up to it alone: a form keyed past it, which a read gathers or not as the rows
    its checks dropped fall, is neither joined into a link it keeps nor recorded among
    the places what that link names was found. Fails when a kept link joins it."""
    kept, later = ("references", 1, 1), ("references", 1, 2)
    seed = item_links_read.SeedRef("pub", P, P, "pub", (9,))

    def form(other_key: int, authority: str) -> LogicalLink:
        return LogicalLink(
            9, "out", other_key, Q, "references", (LINEAGE_ASSERTER,), (("pub", P),),
            authority, "stated", {}, None, None, AT,
        )  # fmt: skip

    read = item_links_read._Read(
        seed,
        [],
        parts=[form(1, "lead"), form(2, "strong")],
        resolved={
            kept: item_links_read.Resolved(Q, "team", "team", Q, "live"),
            later: item_links_read.Resolved(Q, "pub", "pub", Q, "live"),
        },
    )
    read.links = merge_forms(read.parts, read.nodes)

    got = item_links_read._served(read, 0, None, {}, {}, False)

    assert [(x.link, x.authority) for x in got.links] == [(kept, "lead")]
    assert (got.degree, got.degree_bounded, got.last_key) == (1, True, kept)
    assert list(got.resolved) == [kept] and got.resolved[kept].also_found == ()


def _held_in_both(world: LinkWorld, monkeypatch: pytest.MonkeyPatch) -> ClassedWorld:
    """`pub` and `team` each hold `P` and `Q`, and `team` hides `customer` from the
    request: its `P` holds `ACME-8` and its `Q` `ACME-7`. A case adds its own links."""
    world.reach.add("team")
    world.doc(Q, title="Pub's Q")
    world.doc(P, ns="team", title="Team's P")
    world.doc(Q, ns="team", title="Team's ACME-7")
    classed = classed_world(monkeypatch, [IN_TEAM])
    classed.value(P, "ACME-8", ns="team")
    classed.value(Q, "ACME-7", ns="team")
    return classed


def _own_beside_a_copy(world: LinkWorld, monkeypatch: pytest.MonkeyPatch) -> ClassedWorld:
    """`team` holds its own `drive/notes`, and a source registered in `team` holds the
    admitted copies of `drive/notes` and `drive/plan`, whose values are masked as `team`
    declares: it hides `customer`. A case adds its own values and links."""
    world.reach.add("team")
    world.mirror_sources[(MIRROR, SID)] = "team"
    world.doc("drive/notes", ns="team", title="Notes")
    for uri, title in ((COPY, "Notes copy"), (OTHER, "Plan copy")):
        world.doc(uri, ns=MIRROR, tags=(f"source-id:{SID}",), title=title)
        world.admitted.add((MIRROR, uri))
    classed = classed_world(monkeypatch, [IN_TEAM])
    classed.owners[(ORG, MIRROR)] = "team"
    return classed


def _looked_up(world: LinkWorld, read: str) -> list[tuple[str, list[str]]]:
    """The head reads of the links `read` read, each a namespace with its addresses, past
    the head of the item read, which every read but a fetch handed its row reads first."""
    reads = world.head_reads if read == "one document" else world.head_reads[1:]
    return sorted((ns, sorted(uris)) for ns, uris in reads)


def _owners_first(world: LinkWorld, read: str) -> tuple[str, list[str]]:
    """The first head read of the links `read` read, past the head of the item read."""
    ns, uris = (world.head_reads if read == "one document" else world.head_reads[1:])[0]
    return ns, sorted(uris)


@pytest.mark.parametrize("read", [*GRAPH_READS, "expansion"])
async def test_an_edge_is_masked_by_the_item_a_namespace_asserting_its_link_stores_at_the_address_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """`pub` and `team` each hold `Q`, and four items of `team` each assert a
    `references` link toward `Q` with a note that spells the value `team`'s `Q` holds
    under the class `team` hides. Read from `pub`'s `Q`, each edge records `team`'s `Q`
    beside the item read and its asserting item, and its note reads `masked` in the place
    of that value, counted once each, on a fetch of one document, of several items and on
    a search hit, with one values read that names `team`'s five items. The one page of
    links reads `team`'s heads of the four asserting items, then, once their check kept
    the rows, `pub`'s of the four other ends and `team`'s of `Q`, and the alias read is
    made once for the page, not once a link. Fails when an edge records, at the address
    its link is read from, the item read alone, when the item there is looked up once for
    each link, or when an end or the item at the address read is looked up before the
    check of the items asserting its link."""
    classed = _held_in_both(world, monkeypatch)
    others = [P, R, S, T]
    for uri in others:
        if uri != P:
            world.doc(uri, ns="team")
        world.link(uri, uri, Q, ns="team", attributes=NOTE)
    alias_reads: list[Sequence[int]] = []

    async def alias_rows(org: str, keys: Sequence[int], owners: Sequence[str]) -> list[Any]:
        alias_reads.append(keys)
        return await world.alias_rows(org, keys, owners)

    monkeypatch.setattr(item_links_read.store, "alias_rows", alias_rows)

    notes, shown, recorded = await _links_of_p(read, world, monkeypatch, Q)

    assert notes == [("referenced_by", NOTE_MASKED)] * 4
    assert shown == {("team", P, "Team's P"), *(("team", uri, uri) for uri in (R, S, T))}
    in_team = sorted(("team", uri) for uri in (*others, Q))
    assert [sorted(items) for items, _, _ in classed.reads] == [in_team]
    surface = "search" if read == "expansion" else "fetch"
    assert classed.counted == [("customer_id", surface, 4)]
    assert _looked_up(world, read) == [
        ("pub", sorted(others)),
        ("team", sorted(others)),
        ("team", [Q]),
    ]
    assert _owners_first(world, read) == ("team", sorted(others))
    assert len(world.pages) == 1 and len(alias_reads) == 1
    if read != "expansion":
        at_q = [(("pub", Q), ("team", uri), ("team", Q)) for uri in sorted(others)]
        assert sorted(recorded) == at_q


async def test_a_nodes_own_page_masks_an_edge_under_the_item_an_asserting_namespace_stores_at_its_address(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page a cut node's `next` serves records for an edge the items the walk records
    for it: the two links `team`'s `P` asserts toward `Q`, read one a page from `pub`'s
    `Q`, are the edges the whole walk serves, each recording `team`'s `Q`, and the
    `references` edge reads `masked` in the place of that item's value on its own page.
    Each of the three reads takes one values read, of `team`'s two items. Fails when a
    node's own page records fewer items for an edge than the walk does."""
    classed = _held_in_both(world, monkeypatch)
    world.link(P, P, Q, ns="team", attributes=NOTE)
    world.link(P, P, Q, ns="team", relation="mentions")

    first = await _document_graph(world, Q, limit=1)
    cut = first.nodes[0].cut
    assert cut is not None and cut.reason == "limit"
    rest = await _document_graph(world, Q, **cut.next.arguments["links"])
    whole = await _document_graph(world, Q)

    paged = [*first.edges, *rest.edges]
    assert [(e.relation, e.attributes) for e in paged] == [
        ("mentioned_by", {}),
        ("referenced_by", NOTE_MASKED),
    ]
    assert [e.model_dump() for e in paged] == [e.model_dump() for e in whole.edges]
    assert [e._masked_under for e in paged] == [(("pub", Q), ("team", P), ("team", Q))] * 2
    assert [sorted(items) for items, _, _ in classed.reads] == [[("team", P), ("team", Q)]] * 3


@pytest.mark.parametrize(
    ("hides", "ns", "uri", "read", "recorded", "count"),
    [
        *(
            ("team", "pub", P, read, (("pub", P), ("pub", Q), ("team", Q), ("team", P)), 1)
            for read in (*GRAPH_READS, "expansion")
        ),
        ("team", "team", P, "one document", (("team", P), ("pub", Q), ("team", Q), ("pub", P)), 1),
        ("team", "pub", Q, "one document", (("pub", Q), ("pub", P), ("team", Q), ("team", P)), 1),
        ("pub", "team", Q, "one document", (("team", Q), ("pub", P), ("pub", Q), ("team", P)), 1),
        # the title of a node spells the value too: the item read's, then the other end's
        ("team", "team", Q, "one document", (("team", Q), ("pub", P), ("pub", Q), ("team", P)), 2),
        ("pub", "team", P, "one document", (("team", P), ("pub", Q), ("team", Q), ("pub", P)), 2),
    ],
)
async def test_an_edge_two_namespaces_assert_is_masked_by_the_item_each_stores_at_either_end(
    world: LinkWorld,
    monkeypatch: pytest.MonkeyPatch,
    hides: str,
    ns: str,
    uri: str,
    read: str,
    recorded: tuple[tuple[str, str], ...],
    count: int,
) -> None:
    """`pub` and `team` each hold `P` and `Q`, and the `P` of each asserts `P
    -references-> Q` with one note, which spells the value the `Q` of `hides` holds under
    the class that namespace hides: one link with two asserting items. Read from any of
    the four items, its edge records the item each of the two namespaces stores at the
    other end beside the item shown there, then the asserting items, and its note reads
    `masked` in the place of the value, with one values read that names the two items of
    `hides`. Fails when an edge two namespaces assert records, at an end, only the item
    the read shows there."""
    classed = _held_twice(world, monkeypatch, hides=hides)
    world.link(P, P, Q, ns="team", attributes=NOTE)

    notes, _, items = await _links_of_p(read, world, monkeypatch, uri, ns)

    assert [attributes for _, attributes in notes] == [NOTE_MASKED]
    assert [sorted(named) for named, _, _ in classed.reads] == [[(hides, P), (hides, Q)]]
    surface = "search" if read == "expansion" else "fetch"
    assert classed.counted == [("customer_id", surface, count)]
    if read != "expansion":
        assert items == [recorded]


@pytest.mark.parametrize("read", [*GRAPH_READS, "expansion"])
async def test_an_edge_is_masked_by_a_mirrored_copy_and_a_namespaces_own_document_at_the_address_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """`team` holds its own `drive/notes` beside a source's admitted copy of it. On a
    fetch of the own document, the edge of the link the copy of `drive/plan` asserts
    toward `drive/notes` records the copy of `drive/notes`, which holds a value under the
    class `team` hides. On a search hit stored at the copy, the edge of the link `team`'s
    `S` asserts toward `drive/notes` records the own document, which holds the value. In
    both the note reads `masked` in the place of the value, counted once, with one values
    read that names the item read, the asserting item and the item recorded. Fails when
    an edge records, at the address its link is read from, the item read alone."""
    classed = _own_beside_a_copy(world, monkeypatch)
    if read == "expansion":
        world.doc(S, ns="team")
        classed.value("drive/notes", "ACME-7", ns="team")
        world.link(S, S, "drive/notes", ns="team", attributes=NOTE)
        hit = _hit("drive/notes", ns="team")
        hit._stored_at = (MIRROR, COPY)
        [served] = (await _knowledge(monkeypatch, [hit], expand=EXPAND))["results"]
        notes = [item["edge"]["attributes"] for item in served["linked"]]
        named = [(MIRROR, COPY), ("team", S), ("team", "drive/notes")]
    else:
        classed.value(COPY, "ACME-7", ns=MIRROR)
        world.link(OTHER, "drive/plan", "drive/notes", ns=MIRROR, attributes=NOTE)
        graph = await _graph_of(read, world, "drive/notes", ns="team")
        notes = [e.attributes for e in graph.edges]
        named = [(MIRROR, COPY), (MIRROR, OTHER), ("team", "drive/notes")]
        recorded = (("team", "drive/notes"), (MIRROR, OTHER), (MIRROR, COPY))
        assert [e._masked_under for e in graph.edges] == [recorded]

    assert notes == [NOTE_MASKED]
    assert [sorted(items) for items, _, _ in classed.reads] == [named]
    surface = "search" if read == "expansion" else "fetch"
    assert classed.counted == [("customer_id", surface, 1)]


@pytest.mark.parametrize("read", GRAPH_READS)
async def test_an_edge_is_masked_by_the_item_an_asserting_namespace_names_by_an_alias_of_the_address_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """`team` stores no item at `Q`: it moved the address to `docs/q-new.md`, whose item
    holds a value under the class `team` hides, and its `P` asserts `P -references-> Q`
    with a note that spells the value. Read from `pub`'s `Q`, the edge records the item
    `team`'s alias of `Q` names, and its note reads `masked` in the place of the value,
    with one values read that names it and the asserting item. Fails when the item an
    asserting namespace holds at the address read is looked for by the address's stored
    forms alone."""
    classed = _held_in_both(world, monkeypatch)
    del world.heads[("team", Q)]
    world.doc("docs/q-new.md", ns="team", title="Team's ACME-7")
    classed.value("docs/q-new.md", "ACME-7", ns="team")
    world.alias(Q, "docs/q-new.md", ns="team", reason="moved")
    world.link(P, P, Q, ns="team", attributes=NOTE)

    graph = await _graph_of(read, world, Q)

    [edge] = graph.edges
    assert edge.attributes == NOTE_MASKED
    assert edge._masked_under == (("pub", Q), ("team", P), ("team", "docs/q-new.md"))
    named = [("team", P), ("team", "docs/q-new.md")]
    assert [sorted(items) for items, _, _ in classed.reads] == [named]


BILLING = "entity:service/billing"
# A link by the item that asserts it, its ends and that item's namespace.
_TO_Q = (P, P, Q, "team")
_TO_NOTES = (OTHER, "drive/plan", "drive/notes", MIRROR)
_AT_Q = (("pub", Q), ("team", P))
_AT_NOTES = (("team", "drive/notes"), (MIRROR, OTHER))


@pytest.mark.parametrize("read", GRAPH_READS)
@pytest.mark.parametrize(
    ("link", "change", "recorded"),
    [
        (_TO_Q, lambda w: w.withheld.add(("team", Q)), _AT_Q),
        (_TO_Q, lambda w: w.heads.pop(("team", Q)), _AT_Q),
        (_TO_NOTES, lambda w: w.admitted.discard((MIRROR, COPY)), _AT_NOTES),
        (_TO_NOTES, lambda w: w.unlisted.add((MIRROR, COPY)), _AT_NOTES),
        # `pub`'s `P` asserts the link too, and `team`'s `P` is withheld
        (_TO_Q, lambda w: (w.link(P, P, Q), w.withheld.add(("team", P))), (("pub", Q), ("pub", P))),
        # `team`'s alias of `Q` names `docs/q-new.md`, and `team`'s `S` asserts it
        (
            _TO_Q,
            lambda w: (
                w.doc(S, ns="team"),
                w.doc("docs/q-new.md", ns="team"),
                w.alias(Q, "docs/q-new.md", ns="team", reason="moved", owner=S),
                w.withheld.add(("team", S)),
            ),
            (*_AT_Q, ("team", Q)),
        ),
        (
            _TO_Q,
            lambda w: (w.doc("docs/q-new.md"), w.alias(Q, "docs/q-new.md", reason="moved")),
            (*_AT_Q, ("team", Q)),
        ),
        (_TO_Q, lambda w: w.doc(Q, ns="team", deleted=True), (*_AT_Q, ("team", Q))),
        # `team`'s `Q` asserts the link too
        (
            _TO_Q,
            lambda w: (w.link(Q, P, Q, ns="team"), w.doc(Q, ns="team", deleted=True)),
            (*_AT_Q, ("team", Q)),
        ),
        ((P, Q, BILLING, "team"), None, (("pub", Q), ("team", Q), ("team", P))),
        ((Q, Q, BILLING, "pub"), None, (("pub", Q),)),
    ],
    ids=[
        "withheld",
        "never stored",
        "a copy not admitted",
        "a copy not listed",
        "an asserting item withheld",
        "an alias asserted by a withheld item",
        "an alias in a namespace that asserts no row",
        "deleted",
        "an asserting item deleted",
        "to an entity",
        "to an entity, by the item read",
    ],
)
async def test_an_edge_records_at_the_address_read_only_an_item_the_reader_may_read(
    world: LinkWorld,
    monkeypatch: pytest.MonkeyPatch,
    read: str,
    link: tuple[str, str, str, str],
    change: Any,
    recorded: tuple[tuple[str, str], ...],
) -> None:
    """The item an asserting namespace stores at the address read is recorded as the
    links read resolved it, and the one values read names the items recorded that are
    stored where the class is hidden. `team`'s `Q` withheld from the reader or never
    stored, and the copy of `drive/notes` the plan does not admit or search and listing
    do not show, are not recorded, and neither is `team`'s `Q` where the item of `team`
    that asserts the link is withheld: only the namespace of an asserting item the reader
    may read is looked in. An alias of `Q` names a place only in such a namespace, and
    only where the reader may read the item that asserts the alias: the item it names is
    not recorded where a withheld item of `team` asserts it, nor where it is `pub`'s,
    which asserts no row of the link, and in neither case is its head read. A deleted `Q` of `team`, an ordinary namespace, is
    recorded, as a deleted other end is, and also where it asserts the link: its rows are
    dropped, so it is not among the asserting items the edge lists. A link from `Q` to an
    entity, whose other end is no item, records `team`'s `Q` when `team`'s `P` asserts
    it, with two head reads, `team`'s, of `P` and then, once its check kept the row, of
    `Q`; asserted by the item read alone, it records that item, with one head read,
    `pub`'s, of `Q`, and no values read. Fails
    when a place is taken from a link's row, the namespace of its asserting item with the
    address read, without the read's check of the head stored there and of the asserting
    item, when an alias names a place without either condition or the item it names is
    read all the same, when a deleted item that
    asserts the link is left out of the places, or when a place is looked for only where
    the other end is an item."""
    owner, source, target, ns = link
    if ns == MIRROR:
        classed = _own_beside_a_copy(world, monkeypatch)
        classed.value(COPY, "ACME-7", ns=MIRROR)
    else:
        classed = _held_in_both(world, monkeypatch)
    world.link(owner, source, target, ns=ns, attributes=NOTE)
    if change is not None:
        change(world)

    graph = await _graph_of(read, world, recorded[0][1], ns=recorded[0][0])

    assert [e._masked_under for e in graph.edges] == [recorded]
    assert not any("docs/q-new.md" in uris for _, uris in world.head_reads)
    hiding = sorted(at for at in recorded if at[0] != "pub")
    assert [sorted(items) for items, _, _ in classed.reads] == ([hiding] if hiding else [])
    if target == BILLING:
        assert _looked_up(world, read) == (
            [("team", [P]), ("team", [Q])] if hiding else [("pub", [Q])]
        )
        if hiding:
            assert _owners_first(world, read) == ("team", [P])


def test_what_an_address_names_keeps_the_places_each_link_recorded() -> None:
    """Four links toward `Q`: a `fixes` link that found `team`'s `Q`, the item the
    address names, and records `team`'s `R`, a `mentions` link that found that item and
    records no place, a `references` link that found it too and records `team`'s `P`, and
    the second address form of that link, which found `pub`'s `Q`. The `fixes` link keeps
    its own place, the `mentions` link records none, and both `references` links record
    `pub`'s `Q`, then `team`'s `P`. Fails when a link takes the places another link
    toward the address recorded, when a link's places are not joined with what its forms
    found, or when places come out in another order than namespace, then address."""
    in_team = item_links_read.Resolved(Q, "team", "team", Q, "live")
    found = {
        ("fixes", 1, 1): dataclasses.replace(in_team, also_found=(("team", R),)),
        ("mentions", 1, 1): in_team,
        ("references", 1, 1): dataclasses.replace(in_team, also_found=(("team", P),)),
        ("references", 1, 2): item_links_read.Resolved(Q, "pub", "pub", Q, "live"),
    }

    named = item_links_read._one_item_per_address(found)

    assert {link: end.also_found for link, end in named.items()} == {
        ("fixes", 1, 1): (("team", R),),
        ("mentions", 1, 1): (),
        ("references", 1, 1): (("pub", Q), ("team", P)),
        ("references", 1, 2): (("pub", Q), ("team", P)),
    }
    assert [end.stands_in for end in named.values()] == [False, False, False, True]


@pytest.mark.parametrize(
    ("read", "relation"),
    [
        (addresses.decision_address("pub", "b"), "revises"),
        (finding_address("pub", "schema", "k"), "decided_in"),
    ],
    ids=["a decision", "a finding's record"],
)
async def test_an_item_read_that_is_no_document_looks_up_no_item_at_its_own_address(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str, relation: str
) -> None:
    """A decision, or a finding's record, is read with the one link another decision
    asserts toward it. The link is served, and no item is looked for at the address read:
    the read makes no alias read and no head read. Fails when the address of a decision
    or of a finding's record is looked up as a document's is."""
    other = addresses.decision_address("pub", "a")
    world.decisions[other] = ("pub", "A")
    world.link(other, other, read, relation=relation, asserter=LINEAGE_ASSERTER)
    alias_reads: list[Sequence[int]] = []

    async def alias_rows(org: str, keys: Sequence[int], owners: Sequence[str]) -> list[Any]:
        alias_reads.append(keys)
        return await world.alias_rows(org, keys, owners)

    monkeypatch.setattr(item_links_read.store, "alias_rows", alias_rows)
    scope = await item_links_read.scope_for(ORG, "pub")
    ref = item_links_read.SeedRef("pub", read, read, "pub", ())
    [seed] = await item_links_read.with_keys(ORG, [ref])
    terms = item_links_read.authority_terms(scope, "strong")
    hub = settings.knowledge_links_hub_degree

    got = await item_links_read.node_links(
        scope, [seed], [], terms, 10, hub_degree=hub, skip=(), direction="in"
    )

    assert [link.other_address for link in got[seed].links] == [other]
    assert world.head_reads == [] and alias_reads == []


_ADDRESSES_READ = [(BILLING, False), (board_address(BoardId("acme", 7)), False), (Q, True)]


@pytest.mark.parametrize(
    ("read", "listed", "by"),
    [
        *((read, listed, "another item") for read, listed in _ADDRESSES_READ),
        *((read, listed, "the item read") for read, listed in _ADDRESSES_READ),
        (Q, True, "the item read, as the to end"),
    ],
)
def test_the_rows_of_a_link_list_the_address_read_only_where_it_names_a_document(
    world: LinkWorld, read: str, listed: bool, by: str
) -> None:
    """One link of the address read: `P` asserts it toward that address with no
    attribute, or the item read itself asserts it with a note, from that address or, for
    `Q`, toward it. The link's end lists the address its rows are read from, by their
    key and address, for a document, and lists nothing for an entity or a board, where no
    item is looked for. Fails when an item is looked for at the address of an entity or
    of a board, also where it is looked for there because a row of the link carries an
    attribute."""
    if by == "another item":
        world.link(P, P, read, relation="mentions")
    elif by == "the item read":
        world.link(read, read, P, relation="mentions", attributes=NOTE)
    else:
        world.link(read, P, read, relation="mentions", attributes=NOTE)
    at = addresses.key(ORG, read)
    seed = item_links_read.SeedRef("pub", read, read, "pub", (at,))
    rows = [r for r in world.ends.values() if r.end_key == at]

    [end] = item_links_read._ends(rows, seed).values()

    assert end.owners == (("pub", P if by == "another item" else read),)
    assert end.listed == (((at, read),) if listed else ())


Q_NEW = "docs/q-new.md"
ONE = "https://git.example/acme/team?tab=notes"
OTHER_FORM = "https://git.example/acme/team"
BOARD = board_address(BoardId("acme", 7))


def _team_with_p(world: LinkWorld, monkeypatch: pytest.MonkeyPatch) -> ClassedWorld:
    """`team`, which the reader reads, holds `P` and hides `customer` from the request. A
    case adds its own items, values, aliases and links."""
    world.reach.add("team")
    world.doc(P, ns="team")
    return classed_world(monkeypatch, [IN_TEAM])


def _asserted_by_q_alone(world: LinkWorld, monkeypatch: pytest.MonkeyPatch) -> ClassedWorld:
    """`team` holds `P`, `Q` and `docs/q-new.md`, which holds `ACME-7` under the class
    `team` hides, and `team`'s `Q` alone asserts `Q -references-> P` with a note that
    spells the value. A case adds its own alias of `Q`."""
    classed = _team_with_p(world, monkeypatch)
    world.doc(Q, ns="team")
    world.doc(Q_NEW, ns="team")
    classed.value(Q_NEW, "ACME-7", ns="team")
    world.link(Q, Q, P, ns="team", attributes=NOTE)
    return classed


def _read_by_its_alias(world: LinkWorld, monkeypatch: pytest.MonkeyPatch) -> ClassedWorld:
    """`team` holds `P`, `docs/q-new.md`, which a `moved` alias of `Q` names, so its
    links are read by the key of `Q` too, and another item stored at `Q`, which holds
    `ACME-7` under the class `team` hides. A case adds its own links."""
    classed = _team_with_p(world, monkeypatch)
    world.doc(Q_NEW, ns="team")
    world.doc(Q, ns="team")
    classed.value(Q, "ACME-7", ns="team")
    world.alias(Q, Q_NEW, ns="team", reason="moved")
    return classed


def _under_two_forms(world: LinkWorld, monkeypatch: pytest.MonkeyPatch) -> ClassedWorld:
    """`team` holds `P`, an item at a web address with a query and another at that address
    without it, a stored form of the first, which holds `ACME-7` under the class `team`
    hides. The first alone asserts a `references` link from itself to `P` with a note
    that spells the value."""
    classed = _team_with_p(world, monkeypatch)
    world.doc(ONE, ns="team")
    world.doc(OTHER_FORM, ns="team")
    classed.value(OTHER_FORM, "ACME-7", ns="team")
    world.link(ONE, ONE, P, ns="team", attributes=NOTE)
    return classed


def _alias_reads(world: LinkWorld, monkeypatch: pytest.MonkeyPatch) -> list[Sequence[int]]:
    """The keys of each alias read a links read makes from here on, in order."""
    reads: list[Sequence[int]] = []

    async def alias_rows(org: str, keys: Sequence[int], owners: Sequence[str]) -> list[Any]:
        reads.append(keys)
        return await world.alias_rows(org, keys, owners)

    monkeypatch.setattr(item_links_read.store, "alias_rows", alias_rows)
    return reads


@pytest.mark.parametrize("read", [*GRAPH_READS, "expansion"])
async def test_an_edge_the_item_read_alone_asserts_is_masked_by_the_item_its_namespace_names_by_an_alias_of_the_address_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """`team` holds `Q` and `docs/q-new.md`, which a `moved` alias of `Q` names and which
    holds a value under the class `team` hides. `team`'s `Q` alone asserts `Q
    -references-> P` with a note that spells the value. Read from `team`'s `Q`, the edge
    records the item the alias names after the item read and the other end, and its note
    reads `masked` in the place of the value, counted once, on a fetch of one document,
    of several items and on a search hit, with one values read that names the three
    items. The one page of links makes one alias read, of the keys of `P` and of `Q`, and
    one head read, of `team`'s three addresses."""
    classed = _asserted_by_q_alone(world, monkeypatch)
    world.alias(Q, Q_NEW, ns="team", reason="moved")
    alias_reads = _alias_reads(world, monkeypatch)

    notes, _, recorded = await _links_of_p(read, world, monkeypatch, Q, "team")

    assert notes == [("references", NOTE_MASKED)]
    items = [("team", P), ("team", Q_NEW), ("team", Q)]
    assert [sorted(named) for named, _, _ in classed.reads] == [items]
    surface = "search" if read == "expansion" else "fetch"
    assert classed.counted == [("customer_id", surface, 1)]
    assert _looked_up(world, read) == [("team", [P, Q_NEW, Q])]
    assert [len(keys) for keys in alias_reads] == [2] and len(world.pages) == 1
    if read != "expansion":
        assert recorded == [(("team", Q), ("team", P), ("team", Q_NEW))]


@pytest.mark.parametrize("read", GRAPH_READS)
async def test_an_edge_the_item_read_asserts_at_an_address_its_alias_names_it_by_is_masked_by_the_item_stored_there(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """`team` holds `docs/q-new.md`, which a `moved` alias of `Q` names, and another item
    stored at `Q`, which holds a value under the class `team` hides. The item read
    asserts `Q -references-> P` with a note that spells the value, so its row lists `Q`,
    the address it is read from. The edge records the item `team` stores at `Q` after the
    item read and the other end, and its note reads `masked` in the place of the value,
    counted once, with one values read that names the three items."""
    classed = _read_by_its_alias(world, monkeypatch)
    world.link(Q_NEW, Q, P, ns="team", attributes=NOTE)

    graph = await _graph_of(read, world, Q_NEW, ns="team")

    [edge] = graph.edges
    assert edge.attributes == NOTE_MASKED
    assert edge._masked_under == (("team", Q_NEW), ("team", P), ("team", Q))
    items = [("team", P), ("team", Q_NEW), ("team", Q)]
    assert [sorted(named) for named, _, _ in classed.reads] == [items]
    assert classed.counted == [("customer_id", "fetch", 1)]


@pytest.mark.parametrize("read", [*GRAPH_READS, "expansion"])
async def test_an_edge_the_item_read_alone_asserts_is_masked_by_the_item_its_namespace_stores_under_another_form_of_the_address_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """`team` holds the item read at a web address with a query and another item at that
    address without it, a stored form of the first, which holds a value under the class
    `team` hides. The item read alone asserts a `references` link from itself to `P`
    with a note that spells the value. The edge records the item stored under the other
    form after the item read and the other end, and its note reads `masked` in the place
    of the value, counted once, on a fetch of one document, of several items and on a
    search hit, with one values read that names the three items and one head read, of
    `team`'s three addresses."""
    classed = _under_two_forms(world, monkeypatch)

    notes, _, recorded = await _links_of_p(read, world, monkeypatch, ONE, "team")

    assert notes == [("references", NOTE_MASKED)]
    items = [("team", P), ("team", OTHER_FORM), ("team", ONE)]
    assert [sorted(named) for named, _, _ in classed.reads] == [items]
    surface = "search" if read == "expansion" else "fetch"
    assert classed.counted == [("customer_id", surface, 1)]
    assert _looked_up(world, read) == [("team", [P, OTHER_FORM, ONE])]
    if read != "expansion":
        assert recorded == [(("team", ONE), ("team", P), ("team", OTHER_FORM))]


def _alias_by_s(w: LinkWorld) -> None:
    """`team`'s `S` asserts that `Q` names `docs/q-new.md`."""
    w.doc(S, ns="team")
    w.alias(Q, Q_NEW, ns="team", reason="moved", owner=S)


_AT_TEAM_Q = (("team", Q), ("team", P))
_AT_ONE = (("team", ONE), ("team", P))


@pytest.mark.parametrize("read", GRAPH_READS)
@pytest.mark.parametrize(
    ("state", "change", "recorded"),
    [
        (_asserted_by_q_alone, None, _AT_TEAM_Q),
        (
            _asserted_by_q_alone,
            lambda w: (_alias_by_s(w), w.withheld.add(("team", S))),
            _AT_TEAM_Q,
        ),
        (
            _asserted_by_q_alone,
            lambda w: (_alias_by_s(w), w.withheld.add(("team", Q_NEW))),
            _AT_TEAM_Q,
        ),
        (
            _asserted_by_q_alone,
            lambda w: (w.doc(Q_NEW), w.alias(Q, Q_NEW, reason="moved")),
            _AT_TEAM_Q,
        ),
        (
            _asserted_by_q_alone,
            lambda w: (_alias_by_s(w), w.doc(Q_NEW, ns="team", deleted=True)),
            (*_AT_TEAM_Q, ("team", Q_NEW)),
        ),
        (_under_two_forms, lambda w: w.withheld.add(("team", OTHER_FORM)), _AT_ONE),
        (_under_two_forms, lambda w: w.heads.pop(("team", OTHER_FORM)), _AT_ONE),
        (
            _under_two_forms,
            lambda w: w.doc(OTHER_FORM, ns="team", deleted=True),
            (*_AT_ONE, ("team", OTHER_FORM)),
        ),
    ],
    ids=[
        "no alias",
        "an alias asserted by a withheld item",
        "an alias that names a withheld item",
        "an alias in a namespace that asserts no row",
        "an alias that names a deleted item",
        "another form withheld",
        "another form never stored",
        "another form deleted",
    ],
)
async def test_an_edge_the_item_read_alone_asserts_records_at_the_address_read_only_an_item_the_reader_may_read(
    world: LinkWorld,
    monkeypatch: pytest.MonkeyPatch,
    read: str,
    state: Any,
    change: Any,
    recorded: tuple[tuple[str, str], ...],
) -> None:
    """The item the namespace of the item read holds at the address read is recorded as
    the links read resolved it, and the one values read names the items recorded. `team`'s
    `Q` alone asserts `Q -references-> P` with a note. With no alias of `Q` the edge
    records the item read and the other end alone, and so it does where a withheld item
    of `team` asserts the alias, where the item the alias names is withheld, and where
    the alias and the item it names are `pub`'s, which asserts no row of the link. A
    deleted item the alias names is recorded, as a deleted other end is. An item `team`
    stores under another form of the address read is not recorded when it is withheld or
    never stored, and is when it is deleted."""
    classed = state(world, monkeypatch)
    if change is not None:
        change(world)

    graph = await _graph_of(read, world, recorded[0][1], ns="team")

    assert [e._masked_under for e in graph.edges] == [recorded]
    assert [sorted(items) for items, _, _ in classed.reads] == [sorted(recorded)]


@pytest.mark.parametrize("noted", [True, False], ids=["an attribute", "no attribute"])
@pytest.mark.parametrize("end", [BILLING, BOARD, P], ids=["an entity", "a board", "a document"])
async def test_a_row_the_item_read_asserts_lists_the_address_read_only_where_its_link_carries_an_attribute(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, end: str, noted: bool
) -> None:
    """`pub`'s `Q` alone asserts one link, to an entity, a board or the document `P`. With
    an attribute its row lists `Q`: the page looks `Q` up in one alias read and one head
    read of `pub`, beside `P` where the end is a document. With no attribute the row
    lists nothing: a link to an entity or a board makes no alias read and no head read,
    and a link to `P` reads the key and the head of `P` alone. The edge records the item
    read, and `P` where it is the end, with or without an attribute, and the one values
    read names them."""
    classed = classed_world(monkeypatch, CLASSED)
    classed.value(Q, "ACME-7", ns="pub")
    world.doc(Q)
    world.link(Q, Q, end, attributes=NOTE if noted else None)
    alias_reads = _alias_reads(world, monkeypatch)

    graph = await _document_graph(world, Q)

    uris = [*([P] if end == P else []), *([Q] if noted else [])]
    assert [len(keys) for keys in alias_reads] == ([len(uris)] if uris else [])
    assert _looked_up(world, "one document") == ([("pub", uris)] if uris else [])
    recorded = (("pub", Q), ("pub", P)) if end == P else (("pub", Q),)
    assert [e._masked_under for e in graph.edges] == [recorded]
    assert [sorted(items) for items, _, _ in classed.reads] == [sorted(recorded)]


@pytest.mark.parametrize(
    ("store", "read"),
    [(item_links_read.store, "alias_rows"), (item_links_read.documents, "head_columns")],
    ids=["the alias read", "the head read"],
)
async def test_a_failed_alias_read_or_head_read_of_the_address_read_fails_the_links_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, store: Any, read: str
) -> None:
    """`pub`'s `Q` alone asserts one link with a note to an entity, so its page makes one
    alias read and one head read, both for the address read alone. Where either fails, a
    search expansion over the hit `Q` serves its hits as ranked with no linked item, its
    leg `unavailable`, and notes `links_expand_dropped`, and a fetch of `Q` with `links`
    raises the failure. Fails when the failure of either read is swallowed, the edge then
    served under fewer items."""
    classed = classed_world(monkeypatch, CLASSED)
    classed.value(Q, "ACME-7", ns="pub")
    world.doc(Q)
    world.link(Q, Q, BILLING, attributes=NOTE)
    plain = await _knowledge(monkeypatch, [_hit(Q)])
    made = getattr(store, read)

    async def broken(*a: Any, **k: Any) -> Any:
        if not world.pages:  # the read of the hits' heads, before any page of links
            return await made(*a, **k)
        raise ConnectionError("the read failed")

    monkeypatch.setattr(store, read, broken)
    degradations.begin()
    answer = await _knowledge(monkeypatch, [_hit(Q)], expand=EXPAND)
    noted = degradations.current()

    assert answer["results"] == plain["results"]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["reason"]) == ("unavailable", "INTERNAL_ERROR")
    assert noted == ["search: links_expand_dropped (ConnectionError)"]
    assert len(world.pages) == 1
    with pytest.raises(ConnectionError, match="the read failed"):
        await _document_graph(world, Q)


@pytest.mark.parametrize("noted", [True, False], ids=["an attribute", "no attribute"])
async def test_one_expansion_looks_the_addresses_of_its_hits_up_in_one_alias_read_and_one_head_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, noted: bool
) -> None:
    """Three hits of `pub` each alone assert one link to an entity. Where the links carry
    an attribute, the expansion looks the three addresses up in one alias read of three
    keys and one head read of `pub`, made once for the page after the read of the hits'
    heads, with one page of ends. Where they carry none, it makes no alias read and no
    head read past the hits'. Each hit carries its one linked item in both."""
    hits = [Q, R, S]
    for uri in hits:
        world.doc(uri)
        world.link(uri, uri, BILLING, attributes=NOTE if noted else None)
    alias_reads = _alias_reads(world, monkeypatch)

    answer = await _knowledge(monkeypatch, [_hit(uri) for uri in hits], expand=EXPAND)

    assert [_others(h) for h in answer["results"]] == [[BILLING]] * 3
    assert [len(keys) for keys in alias_reads] == ([3] if noted else [])
    assert world.head_reads == [("pub", hits)] * (2 if noted else 1)
    assert len(world.pages) == 1


async def test_a_nodes_own_page_masks_an_edge_the_item_read_alone_asserts_as_the_walk_does(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page a cut node's `next` serves records for an edge the items the walk records
    for it. `team`'s `Q` alone asserts `Q -mentions-> P` with no attribute and `Q
    -references-> P` with a note that spells the value of the item a `moved` alias of `Q`
    names. Read one a page from `team`'s `Q`, the two edges are the ones the whole walk
    serves: the `mentions` edge records the item read and `P`, the `references` edge the
    item the alias names too, and its note reads `masked` in the place of that item's
    value on its own page. Each of the three reads takes one values read, of the items
    its edges record."""
    classed = _asserted_by_q_alone(world, monkeypatch)
    world.alias(Q, Q_NEW, ns="team", reason="moved")
    world.link(Q, Q, P, ns="team", relation="mentions")

    first = await _document_graph(world, Q, ns="team", limit=1)
    cut = first.nodes[0].cut
    assert cut is not None and cut.reason == "limit"
    rest = await _document_graph(world, Q, ns="team", **cut.next.arguments["links"])
    whole = await _document_graph(world, Q, ns="team")

    paged = [*first.edges, *rest.edges]
    assert [(e.relation, e.attributes) for e in paged] == [
        ("mentions", {}),
        ("references", NOTE_MASKED),
    ]
    assert [e.model_dump() for e in paged] == [e.model_dump() for e in whole.edges]
    recorded = [_AT_TEAM_Q, (*_AT_TEAM_Q, ("team", Q_NEW))]
    assert [e._masked_under for e in paged] == recorded
    assert [e._masked_under for e in whole.edges] == recorded
    with_named = [("team", P), ("team", Q_NEW), ("team", Q)]
    assert [sorted(items) for items, _, _ in classed.reads] == [
        [("team", P), ("team", Q)],
        with_named,
        with_named,
    ]


_AT_Q_NEW = (("team", Q_NEW), ("team", P))


@pytest.mark.parametrize("read", GRAPH_READS)
@pytest.mark.parametrize(
    ("rows", "note", "recorded", "uris", "keys"),
    [
        (
            ((Q_NEW, Q_NEW, NOTE), (Q_NEW, Q, None)),
            NOTE_MASKED,
            (*_AT_Q_NEW, ("team", Q)),
            [P, Q_NEW, Q],
            3,
        ),
        (
            ((S, Q_NEW, NOTE), (Q_NEW, Q, None)),
            NOTE_MASKED,
            (*_AT_Q_NEW, ("team", Q), ("team", S)),
            [P, Q_NEW, Q, S],
            3,
        ),
        (((Q_NEW, Q_NEW, None), (Q_NEW, Q, None)), {}, _AT_Q_NEW, [P], 1),
    ],
    ids=[
        "the note on its own row from its own address",
        "the note on the row of another item",
        "no attribute",
    ],
)
async def test_a_row_the_item_read_asserts_with_no_attribute_lists_its_address_where_a_row_of_its_link_carries_one(
    world: LinkWorld,
    monkeypatch: pytest.MonkeyPatch,
    read: str,
    rows: tuple[tuple[str, str, dict[str, str] | None], ...],
    note: dict[str, str],
    recorded: tuple[tuple[str, str], ...],
    uris: list[str],
    keys: int,
) -> None:
    """`team` holds `docs/q-new.md`, which a `moved` alias of `Q` names, and another item
    stored at `Q`, which holds a value under the class `team` hides. One `references`
    link toward `P` has two rows, one read from each address of the item read: the item
    read asserts the row from `Q` with no attribute, and it or `team`'s `S` asserts the
    row from its own address. Where that row carries a note that spells the value, every
    row of the link lists the address it is read from: the edge records the item stored
    at `Q`, its note reads `masked` in the place of the value, counted once, and the one
    alias read binds the keys of `P` and of the two addresses. Where neither row carries
    an attribute the rows list nothing: the edge records the item read and `P`, and the
    alias read binds the key of `P` alone. The one values read names the items recorded.
    The one head read, `team`'s, is of `P`, and with a note of the two addresses of the
    item read too, and of `S` where it asserts a row."""
    classed = _read_by_its_alias(world, monkeypatch)
    world.doc(S, ns="team")
    for owner, source, attributes in rows:
        world.link(owner, source, P, ns="team", attributes=attributes)
    alias_reads = _alias_reads(world, monkeypatch)

    notes, _, items = await _links_of_p(read, world, monkeypatch, Q_NEW, "team")

    assert notes == [("references", note)]
    assert items == [recorded]
    assert [sorted(named) for named, _, _ in classed.reads] == [sorted(recorded)]
    assert classed.counted == ([("customer_id", "fetch", 1)] if note else [])
    assert _looked_up(world, read) == [("team", uris)]
    assert [len(bound) for bound in alias_reads] == [keys]


# --- a reply budget -----------------------------------------------------------------------


async def test_a_reply_budget_gives_up_linked_items_before_any_hit(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    hits = []
    for i in range(5):
        uri = f"docs/h{i}.md"
        world.doc(uri)
        world.hub(uri, 10, prefix=f"t{i}")
        hits.append(_hit(uri, score=0.9 - i / 10))
    plain = await _knowledge(monkeypatch, hits)
    expanded = await _knowledge(monkeypatch, hits, expand=EXPAND)
    # What the expansion adds besides its linked items: the coverage leg.
    extra = _size({**expanded, "results": _without_linked(expanded["results"])}) - _size(plain)
    assert 0 < extra < 100

    for chars in (_size(plain), _size(plain) - 600, _size(plain) - 1200):
        cut = await _fit(plain, chars)
        shed = await _fit(expanded, chars + extra, args={"expand": EXPAND})
        assert shed["results"] == cut["results"], chars
        assert (shed.get("truncated"), shed.get("cut")) == (cut.get("truncated"), cut.get("cut"))
    assert cut["cut"]["dropped"] > 0  # the smallest budget left hits out of both


async def test_a_hit_that_gave_up_its_linked_items_keeps_the_fetch(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.hub(Q, 5, prefix="u")
    world.hub(P, 1)
    hits = [_hit(Q, score=0.9), _hit(P, score=0.5)]
    expand = {"links": {"limit": 2}}
    plain = await _knowledge(monkeypatch, hits)
    expanded = await _knowledge(monkeypatch, hits, expand=expand)
    args = {"expand": expand}
    held = expanded["results"][0]["linked_cut"]

    one = await _fit(expanded, _size(expanded) - 10, args=args)
    leaner = [links_expand.shed_linked(args, h, _http) for h in expanded["results"]]
    both = await _fit(expanded, _size({**expanded, "results": leaner}), args=args)

    assert "truncated" not in one and "truncated" not in both
    assert one["results"][0] == expanded["results"][0]  # the first hit keeps its items
    assert both["results"] == leaner
    assert _without_linked(both["results"]) == plain["results"]
    first, last = (h["linked_cut"] for h in both["results"])
    assert first == {**held, "reason": "reply_budget", "remaining": 5}
    assert last == {
        "reason": "reply_budget",
        "remaining": 1,
        "next": {
            "op": "knowledge.get",
            "arguments": {"namespace": "pub", "source_uri": P, "links": {}},
        },
    }


async def test_search_query_gives_up_linked_items_before_any_hit(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.hub(P, 10)
    hits = [{"namespace": "pub", "source_uri": P, "score": 0.6, "content": "x" * 200}]
    plain = await _query(monkeypatch, hits)
    expanded = await _query(monkeypatch, hits, expand=EXPAND)
    extra = _size(
        {**expanded, "knowledge": {"results": _without_linked(expanded["knowledge"]["results"])}}
    ) - _size(plain)

    shed = await _fit(expanded, _size(plain) + extra, op="search.query", args={"expand": EXPAND})

    assert "truncated" not in shed
    assert shed["knowledge"]["results"] == plain["knowledge"]["results"]
    # The fit leaves the leg as the expansion answered it: the hit is still counted.
    leg = _leg(shed)
    assert leg is not None and leg == _leg(expanded)
    assert (leg["state"], leg["hits"]) == ("searched", 1)


def _http(call: Any) -> dict[str, Any]:
    return {"op": call.op, "arguments": call.arguments}


# --- search.query -------------------------------------------------------------------------


async def test_search_query_expands_its_knowledge_hits(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.hub(P, 12)
    hits = [{"namespace": "pub", "source_uri": P, "score": 0.6}]

    plain = await _query(monkeypatch, hits)
    answer = await _query(monkeypatch, hits, expand={"links": {"limit": 20}})

    [hit] = answer["knowledge"]["results"]
    assert len(hit["linked"]) == 10 and hit["linked_cut"]["remaining"] == 2
    assert _without_linked(answer["knowledge"]["results"]) == plain["knowledge"]["results"]
    assert [a["field"] for a in answer["applied"]] == ["expand.links.limit"]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["hits"]) == ("searched", 1)


async def test_reply_without_expand_is_byte_identical(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.link(P, P, Q)

    answer = await _knowledge(monkeypatch, [_hit(P)])
    query = await _query(monkeypatch, [{"namespace": "pub", "source_uri": P, "score": 0.6}])

    assert "linked" not in answer["results"][0] and _leg(answer) is None
    assert "linked" not in query["knowledge"]["results"][0] and _leg(query) is None
    assert "applied" not in query and world.pages == []
    assert "linked" not in _hit(P).model_dump(mode="json")


# --- failure and refusal --------------------------------------------------------------------


async def test_failed_expansion_leaves_hits_and_marks_leg_unavailable(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.link(P, P, Q)
    hits = [_hit(P, score=0.9), _hit(Q, score=0.4)]
    plain = await _knowledge(monkeypatch, hits)

    async def broken(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("the end read failed")

    monkeypatch.setattr(item_links_read.store, "end_rows", broken)
    answer = await _knowledge(monkeypatch, hits, expand=EXPAND)

    assert answer["results"] == plain["results"]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["reason"]) == ("unavailable", "INTERNAL_ERROR")
    assert answer["coverage"]["complete"] is False


async def test_a_failed_relation_check_runs_the_search_and_expands_no_hit(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The relation check reads the registries of the namespaces the search reads before
    the search, for a name the addressed namespace lacks: one that fails refuses
    nothing, and the leg is unavailable with the hits as ranked."""
    world.doc(Q)
    world.link(P, P, Q, relation="fixes")
    world.reach.add("team")
    hits = [{"namespace": "pub", "source_uri": P, "score": 0.6}]
    plain = await _knowledge(monkeypatch, [_hit(P)])
    plain_query = await _query(monkeypatch, hits)
    load = world.load_relations_of

    async def failing(org: str, namespaces: Any) -> dict[str, relations.RelationIndex]:
        if "team" in namespaces:
            raise ConnectionError("the registry read failed")
        return await load(org, namespaces)

    monkeypatch.setattr(links_expand, "load_relations_of", failing)
    expand = {"links": {"relations": ["tracks"]}}  # a name `pub` does not register
    answer = await _knowledge(monkeypatch, [_hit(P)], expand=expand)
    query = await _query(monkeypatch, hits, knowledge=["pub", "team"], expand=expand)

    assert answer["results"] == plain["results"]
    assert query["knowledge"]["results"] == plain_query["knowledge"]["results"]
    for leg in (_leg(answer), _leg(query)):
        assert leg is not None and (leg["state"], leg["reason"]) == (
            "unavailable",
            "INTERNAL_ERROR",
        )
    assert world.pages == []


async def test_failed_expansion_names_the_leg_in_words(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("the end read failed")

    monkeypatch.setattr(item_links_read.store, "end_rows", broken)

    answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    summary = answer["coverage"]["summary"]
    assert "linked items" in summary and links_expand.LEG not in summary


def test_empty_expand_relations_is_refused() -> None:
    with pytest.raises(ModelError):
        KnowledgeSearchInput(
            org=ORG, namespace="pub", query="q", expand={"links": {"relations": []}}
        )
    with pytest.raises(ModelError):
        SearchInput(org=ORG, namespace="pub", query="q", expand={"links": {"limit": 101}})


async def test_a_relation_no_namespace_of_the_scope_registers_is_refused_before_the_search(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal turns on the namespaces the expansion may read, never on the hits that
    ranked: a name only a fan-out namespace without a hit registers is served."""
    world.reach.add("team")
    world.registries["team"] = relations.index((relations.RelationDef("tracks"),))
    searched: list[str] = []

    async def ranked(_input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        searched.append("knowledge.search")
        return KnowledgeSearchOutput(results=[_hit(P)], embedding_model="m")

    async def sections(_plan: Any, _deadline: Any) -> Any:
        searched.append("search.query")
        raise AssertionError("the search ran")

    monkeypatch.setattr(knowledge_search, "_ordinary_search", ranked)
    monkeypatch.setattr(handler, "build_plan", _plan)
    monkeypatch.setattr(handler, "search_sections", sections)
    unknown = {"links": {"relations": ["shuts"]}}
    refusals = []
    for call in (
        knowledge_search.handle_knowledge_search(
            KnowledgeSearchInput(org=ORG, namespace="pub", query="q", expand=unknown)
        ),
        handler.handle_search(SearchInput(org=ORG, namespace="pub", query="q", expand=unknown)),
    ):
        with pytest.raises(ValidationError) as refused:
            await call
        refusals.append(refused.value)
    served = await _knowledge(monkeypatch, [_hit(P)], expand={"links": {"relations": ["tracks"]}})

    assert searched == []
    for refusal in refusals:
        assert refusal.extra == {"reason": "relation_unknown", "field": "expand.links.relations"}
        assert "registered here" in str(refusal)
    assert "linked" not in served["results"][0]  # `pub` registers no `tracks`
    leg = _leg(served)
    assert leg is not None and (leg["state"], leg["hits"]) == ("searched", 0)


async def test_a_relation_the_addressed_namespace_registers_reads_no_other_registry(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every registry holds the seed relations, so a name the addressed namespace
    registers is checked against its registry alone, however wide the fan-out, and the
    namespaces the search reads are not resolved for the check."""
    world.doc(Q)
    world.link(P, P, Q, relation="fixes")
    world.reach.update(f"team-{i}" for i in range(30))
    read: list[str] = []
    load, load_of = world.load_relations, world.load_relations_of

    async def recorded(org: str, namespace: str) -> relations.RelationIndex:
        read.append(namespace)
        return await load(org, namespace)

    async def recorded_of(org: str, namespaces: Any) -> dict[str, relations.RelationIndex]:
        read.extend(namespaces)
        return await load_of(org, namespaces)

    async def unresolved(_input: KnowledgeSearchInput) -> Any:
        raise AssertionError("the search scope was resolved")

    monkeypatch.setattr(links_expand, "load_relations", recorded)
    monkeypatch.setattr(links_expand, "load_relations_of", recorded_of)
    monkeypatch.setattr(knowledge_search, "_search_scope", unresolved)
    answer = await _knowledge(monkeypatch, [_hit(P)], expand={"links": {"relations": ["fixes"]}})

    assert set(read) == {"pub"}
    assert _others(answer["results"][0]) == [Q]


async def test_the_registries_of_the_searched_namespaces_are_read_in_one_statement(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name the addressed namespace lacks is looked up in the registries of the
    namespaces the search reads, all of them read together, whatever their number. The
    registry reads are tagged as the expansion's, the search's own scope read is not."""
    world.reach.update(f"team-{i}" for i in range(30))
    world.registries["team-29"] = relations.index((relations.RelationDef("tracks"),))
    batches: list[set[str]] = []
    tags: dict[str, str] = {}
    load_of = world.load_relations_of

    async def recorded_of(org: str, namespaces: Any) -> dict[str, relations.RelationIndex]:
        batches.append(set(namespaces))
        tags["registries"] = current_query_tag()
        return await load_of(org, namespaces)

    async def reads() -> list[str]:
        tags["scope"] = current_query_tag()
        return sorted(world.reach)

    monkeypatch.setattr(links_expand, "load_relations_of", recorded_of)
    expand = ExpandRequest.model_validate({"links": {"relations": ["tracks"]}})
    with query_tag("knowledge.search"):
        expanding = await links_expand.prepare(
            ORG, "pub", expand, op="knowledge.search", reads=reads
        )

    assert expanding is not None and expanding.failed is None
    assert batches == [{f"team-{i}" for i in range(30)}]
    assert tags == {"scope": "knowledge.search", "registries": links_expand.QUERY_TAG}


async def test_the_registries_of_the_hits_namespaces_are_read_a_bounded_few_at_once(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The expansion reads the registry of each namespace its hits are shown in, at most
    `_REGISTRY_READS_AT_ONCE` of them at once."""
    shown = [f"team-{i}" for i in range(3 * links_expand._REGISTRY_READS_AT_ONCE)]
    world.reach.update(shown)
    load = world.load_relations
    reading, most = 0, 0

    async def slow(org: str, namespace: str) -> relations.RelationIndex:
        nonlocal reading, most
        reading += 1
        most = max(most, reading)
        await asyncio.sleep(0.001)
        reading -= 1
        return await load(org, namespace)

    monkeypatch.setattr(links_expand, "load_relations", slow)
    answer = await _knowledge(monkeypatch, [_hit(P, ns=ns) for ns in shown], expand={"links": {}})

    leg = _leg(answer)
    assert leg is not None and leg["state"] == "searched"
    assert 1 < most <= links_expand._REGISTRY_READS_AT_ONCE


def _registered_only_in(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, ns: str
) -> tuple[str, str]:
    """A world where `ns`, which the reader reads, alone registers `tracks`, and its item
    `docs/a.md` tracks Q, while the links read's own fan-out is the addressed namespace
    alone, as an end user's is or a fan-out whose kinds leave `ns` out. The relation
    `tracks` and that item's address."""
    a = "docs/a.md"
    world.reach.add(ns)
    world.registries[ns] = relations.index((relations.RelationDef("tracks"),))
    world.doc(a, ns=ns)
    world.doc(Q, ns=ns)
    world.link(a, a, Q, ns=ns, relation="tracks")

    async def addressed_alone(org: str, namespace: str, scope: str, **_: Any) -> Split:
        return Split([namespace], [])

    monkeypatch.setattr(item_links_read, "namespaces_to_search", addressed_alone)
    return "tracks", a


async def test_an_end_user_naming_namespaces_is_checked_against_them(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An end user's links read reads the addressed namespace alone, but a search that
    names `namespaces` reads them: a relation only a named one registers is served
    there, as `knowledge.get` on the hit serves it."""
    relation, a = _registered_only_in(world, monkeypatch, "coll")
    monkeypatch.setattr(item_links_read, "is_end_user", lambda _auth: True)
    monkeypatch.setattr("server.auth.gateway.is_end_user", lambda _auth: True)

    expand = {"links": {"relations": [relation]}}
    answer = await _knowledge(monkeypatch, [_hit(a, ns="coll")], namespaces=["coll"], expand=expand)

    assert _others(answer["results"][0]) == [Q]


async def test_a_named_namespace_outside_the_fan_out_is_checked_against_its_registry(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A named namespace the caller's fan-out leaves out, by its kind or past the cap,
    is read by the search, so a relation only it registers is served there."""
    relation, a = _registered_only_in(world, monkeypatch, "svc")

    expand = {"links": {"relations": [relation]}}
    answer = await _knowledge(monkeypatch, [_hit(a, ns="svc")], namespaces=["svc"], expand=expand)

    assert _others(answer["results"][0]) == [Q]


async def test_a_source_past_the_namespace_limit_is_checked_against_its_registry(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sources` reads a selected source in a namespace past the fan-out's limit in place
    of one that holds none, so a relation only that namespace registers is served on its
    hits."""
    relation, a = _registered_only_in(world, monkeypatch, "svc")
    world.reach.add("team")

    async def capped(org: str, namespace_scope: str | None, **_: Any) -> Fanout:
        return Fanout(org=org, namespaces=("pub", "team", "svc"), cap=1, ordered=True)

    monkeypatch.setattr(auth_fanout, "fanout_to_search", capped)
    expand = {"links": {"relations": [relation]}}
    answer = await _knowledge(
        monkeypatch,
        [_hit(a, ns="svc")],
        namespace_scope="all_mine",
        sources=["tickets"],
        expand=expand,
    )

    assert _others(answer["results"][0]) == [Q]


async def test_search_query_is_checked_against_what_its_knowledge_section_reads(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan's knowledge section reads the repository a code scope adds: a relation
    only the repository registers is served on its hits, and one it does not read is
    refused."""
    relation, a = _registered_only_in(world, monkeypatch, "repo")
    hits = [{"namespace": "repo", "source_uri": a, "score": 0.6}]
    expand = {"links": {"relations": [relation]}}

    answer = await _query(monkeypatch, hits, knowledge=["pub", "repo"], expand=expand)
    with pytest.raises(ValidationError) as refused:
        await _query(monkeypatch, hits, knowledge=["pub"], expand=expand)

    assert _others(answer["knowledge"]["results"][0]) == [Q]
    assert refused.value.extra["reason"] == "relation_unknown"


async def test_a_relation_check_past_the_op_budget_cuts_the_expansion_off(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check runs within the op's budget: past it, nothing is refused, the search
    runs, and the leg is cut off with no hit expanded and no end read."""
    world.reach.add("team")
    world.doc(Q)
    world.link(P, P, Q, relation="fixes")

    async def slow(org: str, namespaces: Any) -> dict[str, relations.RelationIndex]:
        await asyncio.sleep(5)
        raise AssertionError("the check outlived the budget")

    monkeypatch.setattr(links_expand, "load_relations_of", slow)
    monkeypatch.setattr(links_expand, "request_time_left_s", lambda _op: 0.01)
    answer = await _knowledge(monkeypatch, [_hit(P)], expand={"links": {"relations": ["tracks"]}})

    assert "linked" not in answer["results"][0]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["reason"]) == ("cut_off", "deadline")
    assert world.pages == []


@pytest.mark.parametrize("knowledge", [None, ConnectionError("the scope read failed")])
async def test_a_search_without_a_knowledge_section_checks_and_names_nothing(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, knowledge: KnowledgeReads
) -> None:
    """No other section's hit carries linked items: a plan whose knowledge section does
    not run, or reads nothing as its scope failed, reads no registry, refuses no name,
    names no clamp and adds no leg."""
    read: list[str] = []

    async def recorded(org: str, namespace: str) -> relations.RelationIndex:
        read.append(namespace)
        return relations.index(())

    monkeypatch.setattr(links_expand, "load_relations", recorded)
    expand = {"links": {"relations": ["shuts"], "limit": 50}}
    answer = await _query(monkeypatch, [], knowledge=knowledge, expand=expand)

    assert read == []
    assert not any(a["field"].startswith("expand") for a in answer.get("applied", ()))
    assert _leg(answer) is None


async def test_the_reads_after_a_scope_that_marks_the_request_run_as_private_work(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scope's source plan may be the first read to mark the request mirrored: the
    reads after it, and the note of a failure, run as private work from there."""
    world.doc(Q)
    world.link(P, P, Q)
    marked: list[bool] = []
    private: list[bool] = []
    scope_for, expand = item_links_read.scope_for, item_links_read.expand

    async def marking(*args: Any, **kwargs: Any) -> Any:
        scope = await scope_for(*args, **kwargs)
        marked.append(True)
        return scope

    async def expanding(*args: Any, **kwargs: Any) -> Any:
        private.append(diagnostics.codes_only())
        return await expand(*args, **kwargs)

    monkeypatch.setattr(item_links_read, "scope_for", marking)
    monkeypatch.setattr(item_links_read, "expand", expanding)
    monkeypatch.setattr(links_expand.request_work, "mirror_marked", lambda: bool(marked))
    answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    async def broken(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("the end read failed")

    def noted(*_a: Any, **_k: Any) -> None:
        private.append(diagnostics.codes_only())

    marked.clear()
    monkeypatch.setattr(item_links_read.store, "end_rows", broken)
    monkeypatch.setattr(links_expand.degradations, "partial", noted)
    failed = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    assert _others(answer["results"][0]) == [Q]
    assert "linked" not in failed["results"][0]
    assert private == [True, True, True]
    assert not diagnostics.codes_only()


async def test_a_reply_without_linked_items_is_cut_as_without_a_shed_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reply whose hits carry nothing to shed is cut as a shape without the hook cuts
    it."""
    hits = [_hit(f"docs/h{i}.md", score=0.9 - i / 10) for i in range(5)]
    plain = await _knowledge(monkeypatch, hits)
    shape = OPERATIONS_BY_NAME["knowledge.search"].reply_shape
    assert shape is not None and shape.shed is not None
    chars = _size(plain) - 300

    cut = await _fit(plain, chars)
    unshed = await _fit(plain, chars, shape=dataclasses.replace(shape, shed=None))

    assert cut == unshed
    assert cut["cut"]["dropped"] > 0


async def test_a_search_at_a_past_time_refuses_expand(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both ops refuse `expand` at a past time before they check its relations, so a name
    no namespace registers is refused as a past-time read, with no registry read."""
    read: list[str] = []

    async def recorded(org: str, namespace: str) -> relations.RelationIndex:
        read.append(namespace)
        return relations.index(())

    monkeypatch.setattr(links_expand, "load_relations", recorded)
    unknown = {"links": {"relations": ["shuts"]}}
    with pytest.raises(PastTimeUnsupportedError, match="expand"):
        await handler.handle_search(
            SearchInput(
                org=ORG, namespace="pub", query="q", as_of="2026-01-01T00:00:00Z", expand=unknown
            )
        )
    with pytest.raises(PastTimeUnsupportedError, match="expand"):
        await knowledge_search.handle_knowledge_search(
            KnowledgeSearchInput(
                org=ORG,
                namespace="pub",
                query="q",
                known_as_of="2026-01-01T00:00:00Z",
                expand=unknown,
            )
        )
    assert read == []


@pytest.mark.parametrize("name", ["search.query", "knowledge.search"])
def test_a_build_without_expand_names_it_ignored(name: str) -> None:
    op = OPERATIONS_BY_NAME[name]
    fields: dict[str, Any] = {
        f: (info.annotation, info)
        for f, info in op.input_model.model_fields.items()
        if f != "expand"
    }
    before = create_model("Before", **fields)  # type: ignore[call-overload]
    args = {"org": ORG, "namespace": "pub", "query": "q", "expand": {"links": {}}}
    older = dataclasses.replace(op, input_model=before)

    assert ignored_block(older, args)["ignored_args"] == ["expand"]
    assert ignored_block(op, args) == {}


def test_the_expansion_leg_finishes_into_the_answer_coverage() -> None:
    cov = Coverage(complete=True, summary="")
    coverage_add_leg(cov, LegCoverage(leg="knowledge", state="searched", hits=1))
    coverage_add_leg(cov, LegCoverage(leg=links_expand.LEG, state="searched", hits=1))
    done = finish_coverage(cov, empty=False, view="full")
    assert done.complete and [leg.leg for leg in done.legs] == ["knowledge", links_expand.LEG]
