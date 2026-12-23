"""`knowledge.get` of several documents with `links`: one graph walks from every item,
those read and those deferred past the documents one call reads, whose `next` the server
accepts and reads on through to the last item, walking their links again only when it
names more items than a call without `links` may; an item the caller cannot read answers
as a missing one in `items` and is absent from the graph; and a call that asks for the
graph alone reads no document."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import pytest

from server.code.domain import units
from server.core.read_envelope import ReplyBudget, bind_budget
from server.knowledge.api.models_knowledge import (
    DocumentAnswer,
    KnowledgeGetInput,
    KnowledgeGetOutput,
)
from server.knowledge.app import document_reads, fetch_items
from server.operations.read_projection import FETCH_ALWAYS
from server.settings import settings
from tests.fixtures.links.link_world import ORG, LinkWorld

SHARED = "shared.md"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    w = LinkWorld()
    w.install(monkeypatch)

    async def authorize(org: str, namespaces: Iterable[str]) -> frozenset[str]:
        return frozenset(ns for ns in namespaces if ns in w.reach)

    monkeypatch.setattr(fetch_items, "authorize_items", authorize)
    return w


def reader(read: list[str], content: str = "text") -> Any:
    async def read_one(inp: KnowledgeGetInput) -> KnowledgeGetOutput:
        assert inp.links is None  # the items' one graph holds the links
        read.append(inp.source_uri)
        return KnowledgeGetOutput(found=True, source_uri=inp.source_uri, content=content)

    return read_one


async def test_every_item_seeds_the_graph_read_or_deferred(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_fetch_max_items", 20)
    uris = [f"d/{i:02d}.md" for i in range(30)]
    world.doc(SHARED)
    for uri in uris:
        world.doc(uri)
        world.link(uri, uri, SHARED)
    inp = KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        items=[{"source_uri": u} for u in uris],
        links={"depth": 2},
    )
    read: list[str] = []

    out = await fetch_items.handle_items(inp, reader(read), None)

    assert read == uris[:20]
    dumped = out.model_dump(mode="json")
    assert [i.get("deferred", False) for i in dumped["items"]] == [False] * 20 + [True] * 10
    # Deferred past the documents one call reads, not past a budget.
    assert (dumped["cut"]["reason"], dumped["cut"]["remaining"]) == ("cap", 10)
    nxt = dumped["cut"]["next"]["arguments"]
    assert [i["source_uri"] for i in nxt["items"]] == uris[20:]
    # The graph walked from the deferred items too, so their `next` walks no link.
    assert "links" not in nxt
    graph = dumped["graph"]
    assert {n["address"] for n in graph["nodes"] if n["hop"] == 0} == set(uris)
    assert len(graph["edges"]) == 30


async def test_every_next_is_accepted_and_reads_on_until_every_item_is_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_fetch_max_items", 20)
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_seeds", 50)
    uris = [f"d/{i:02d}.md" for i in range(50)]
    for uri in uris:
        world.doc(uri)
    arguments: dict[str, Any] | None = {
        "namespace": "pub",
        "items": [{"source_uri": u} for u in uris],
        "links": {"depth": 2},
    }
    read: list[str] = []
    reasons: list[str] = []
    graphs: list[bool] = []

    while arguments is not None:
        inp = KnowledgeGetInput(org=ORG, **arguments)
        document_reads._check_items(inp)  # what the server refuses before any read
        out = (await fetch_items.handle_items(inp, reader(read), None)).model_dump(mode="json")
        graphs.append("graph" in out)
        cut = out.get("cut")
        reasons += [cut["reason"]] if cut else []
        arguments = cut["next"]["arguments"] if cut else None

    assert read == uris
    assert reasons == ["cap", "cap"]
    # The second call names 30 items, more than a call without `links` may, so it keeps
    # `links`; the third, of 10, leaves it out.
    assert graphs == [True, True, False]


async def test_a_cap_next_keeps_links_only_past_the_items_one_call_reads(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `cap` cut's `next` keeps `links` while it names more items than a call without
    `links` may, so the call is accepted, and leaves them out once it names no more;
    either way it keeps the call's `fields`, which a read of documents alone resolves."""
    monkeypatch.setattr(settings, "knowledge_fetch_max_items", 20)
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_seeds", 50)
    uris = [f"d/{i:02d}.md" for i in range(50)]
    for uri in uris:
        world.doc(uri)
    arguments: dict[str, Any] | None = {
        "namespace": "pub",
        "items": [{"source_uri": u} for u in uris],
        "links": {},
        "fields": ["content"],
    }
    nexts: list[dict[str, Any]] = []

    while arguments is not None:
        inp = KnowledgeGetInput(org=ORG, **arguments)
        keep = frozenset(inp.fields or ()) | FETCH_ALWAYS
        out = await fetch_items.handle_items(inp, reader([]), keep)
        arguments = out.cut.next.arguments if out.cut and out.cut.next else None
        nexts += [arguments] if arguments else []

    assert [("links" in a, a["fields"]) for a in nexts] == [
        (True, ["content"]),
        (False, ["content"]),
    ]
    assert set(nexts[-1]["fields"]) <= set(DocumentAnswer.model_fields)


async def test_an_unreadable_item_is_missing_and_absent_from_the_graph(world: LinkWorld) -> None:
    world.doc("a.md")
    world.doc("b.md", ns="restricted")
    world.link("b.md", "b.md", "a.md", ns="restricted")
    named = [{"source_uri": "a.md"}, {"source_uri": "b.md", "namespace": "restricted"}]
    inp = KnowledgeGetInput(org=ORG, namespace="pub", items=named, links={})
    missing = KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        items=[{"source_uri": "a.md"}, {"source_uri": "b.md", "namespace": "gone"}],
        links={},
    )
    read: list[str] = []

    out = (await fetch_items.handle_items(inp, reader(read), None)).model_dump(mode="json")
    other = (await fetch_items.handle_items(missing, reader([]), None)).model_dump(mode="json")

    assert read == ["a.md"]
    unread, gone = out["items"][1], other["items"][1]
    assert unread.pop("namespace") == "restricted" and gone.pop("namespace") == "gone"
    assert unread == gone and unread["found"] is False
    assert out["graph"] == other["graph"]
    assert [n["address"] for n in out["graph"]["nodes"]] == ["a.md"]


async def test_fields_keep_the_graph_and_how_the_links_were_served(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_hops", 1)
    world.doc("a.md")
    inp = KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        items=[{"source_uri": "a.md"}],
        links={"depth": 2},
        fields=["content"],
    )
    keep = frozenset(inp.fields or ()) | FETCH_ALWAYS

    out = (await fetch_items.handle_items(inp, reader([]), keep)).model_dump(mode="json")

    assert out["graph"]["nodes"][0]["address"] == "a.md"
    assert out["applied"][0]["field"] == "links.depth"


async def test_a_graph_alone_reads_no_document_and_defers_none(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_fetch_max_items", 20)
    uris = [f"d/{i:02d}.md" for i in range(30)]
    world.doc(SHARED)
    for uri in uris:
        world.doc(uri)
        world.link(uri, uri, SHARED)
    inp = KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        items=[{"source_uri": u} for u in uris],
        links={},
        fields=["source_uri"],
    )
    keep = frozenset(inp.fields or ()) | FETCH_ALWAYS
    read: list[str] = []

    out = (await fetch_items.handle_items(inp, reader(read), keep)).model_dump(mode="json")

    assert read == []
    assert "items" not in out and out.get("cut") is None and out["found"] is True
    # Served with the projection asked for: no field of a document beside the graph.
    assert set(out) <= FETCH_ALWAYS | {"source_uri", "graph"}
    assert {n["address"] for n in out["graph"]["nodes"]} == {*uris, SHARED}
    missing = KnowledgeGetInput(
        org=ORG, namespace="pub", items=[{"source_uri": "none.md"}], links={}, fields=inp.fields
    )
    alone = await fetch_items.handle_items(missing, reader(read), keep)
    assert alone.found is False and read == []


async def test_the_items_are_fitted_beside_the_least_graph_and_both_cuts_are_served(
    world: LinkWorld,
) -> None:
    """The items take what the budget leaves beside the least graph the answer serves, so
    the graph fits after them: the answer stays within the budget with the deferred
    items' `next` and the graph's `reply_budget` cut."""
    uris = [f"d/{i:02d}.md" for i in range(10)]
    for uri in uris:
        world.doc(uri)
        for j in range(20):
            world.doc(f"{uri}-{j}.md")
            world.link(uri, uri, f"{uri}-{j}.md")
    inp = KnowledgeGetInput(
        org=ORG, namespace="pub", items=[{"source_uri": u} for u in uris], links={}
    )
    budget = 9000

    with bind_budget(ReplyBudget(budget, "call")):
        out = await fetch_items.handle_items(inp, reader([], "A line of the notes. " * 100), None)
    dumped = out.model_dump(mode="json")

    assert units.reply_chars(dumped) <= budget
    assert dumped["items"][-1]["deferred"] is True and dumped["cut"]["next"]["arguments"]["items"]
    assert dumped["graph"]["cut"]["reason"] == "reply_budget"


@pytest.mark.parametrize(
    ("fields", "alone"),
    [(["source_uri"], True), (["found"], False), (["source_uri", "range"], False)],
)
async def test_only_fields_naming_the_address_alone_read_the_graph_alone(
    world: LinkWorld, fields: list[str], alone: bool
) -> None:
    """Fails when `fields` that name another field every answer keeps, such as `range`,
    read the graph alone, which answers no item and so leaves out the field they name."""
    world.doc("a.md")
    world.doc("b.md")
    world.link("a.md", "a.md", "b.md")
    inp = KnowledgeGetInput(
        org=ORG, namespace="pub", items=[{"source_uri": "a.md"}], links={}, fields=fields
    )
    keep = frozenset(fields) | FETCH_ALWAYS
    read: list[str] = []

    out = (await fetch_items.handle_items(inp, reader(read), keep)).model_dump(mode="json")

    assert read == ([] if alone else ["a.md"]) and ("items" in out) is not alone
    assert {n["address"] for n in out["graph"]["nodes"]} == {"a.md", "b.md"}
