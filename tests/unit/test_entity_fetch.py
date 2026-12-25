"""`knowledge.get` of an entity address answers the record the reader may read there, its
identity alone, the items that mention it in `graph` and its kind's live call, which the
read never runs; an address no readable record answers is answered as a missing document
is, and a field of a document's read is refused before anything is read."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.knowledge.api.models_knowledge import (
    EntityOut,
    FetchItemOut,
    KnowledgeGetInput,
    KnowledgeGetOutput,
)
from server.knowledge.app import document_reads, fetch_items, item_labels
from server.memory.app import entity_read, read_receipts
from server.memory.app.entity_read import RecordView
from server.memory.domain.entity_kinds import LiveCall
from server.observability import metrics
from server.operations import read_projection
from tests.fixtures.links.link_world import ORG, LinkWorld
from tests.unit.ch_fake import RecordingCH

ADDRESS = "entity:instance/abc"
CALL = LiveCall("inventory", "instance_by_id", {"id": "abc"})
SEEN = datetime(2026, 3, 1, tzinfo=UTC)
LAST = datetime(2026, 3, 9, tzinfo=UTC)
LINES = {"start": 1, "end": 5}
CHARS = {"start": 0, "end": 10}


def _record(address: str = ADDRESS, *, namespace: str = "cat", **kw: Any) -> RecordView:
    kind, key = address.removeprefix("entity:").split("/", 1)
    return RecordView(
        address=address,
        kind=kind,
        key=key,
        namespace=namespace,
        names=kw.pop("names", ("abc-01",)),
        partition="",
        attributes=kw.pop("attributes", {"region": "eu-west", "size": "large"}),
        state=kw.pop("state", "live"),
        retired_at=None,
        origin="catalog:inventory/instances",
        joined=kw.pop("joined", ("entity:instance/abc-copy",)),
        first_seen=SEEN,
        last_seen=LAST,
        live=kw.pop("live", CALL),
    )


class Records:
    """The entity records of the org, each answered only where `world` reads its
    namespace, and every address `describe` was asked for."""

    def __init__(self, world: LinkWorld) -> None:
        self.world = world
        self.held: dict[str, RecordView] = {}
        self.asked: list[str] = []

    async def describe(
        self, org: str, address: str, *, namespace: str | None = None
    ) -> RecordView | None:
        self.asked.append(address)
        view = self.held.get(address)
        return view if view is not None and view.namespace in self.world.reach else None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    w = LinkWorld(reach={"pub", "cat"})
    w.install(monkeypatch)
    w.doc("docs/a.md", title="Runbook")
    w.doc("docs/b.md", title="Incident")
    w.doc("docs/c.md", ns="restricted", title="Private")
    for uri, ns in (("docs/a.md", "pub"), ("docs/b.md", "pub"), ("docs/c.md", "restricted")):
        # A mention is stored as a lead, as the seed relation declares.
        w.link(uri, uri, ADDRESS, ns=ns, relation="mentions", authority="lead")
    w.doc("teams/infra.md", ns="cat")
    w.link(ADDRESS, ADDRESS, "teams/infra.md", ns="cat", relation="member_of")

    async def label(org: str, out: KnowledgeGetOutput, stored: str) -> None:
        out.audience_label = "internal"

    monkeypatch.setattr(item_labels, "label_answer", label)
    return w


@pytest.fixture
def records(world: LinkWorld, monkeypatch: pytest.MonkeyPatch) -> Records:
    r = Records(world)
    r.held[ADDRESS] = _record()
    monkeypatch.setattr(entity_read, "describe", r.describe)
    return r


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    return RecordingCH(strict=True).install(monkeypatch)


async def _get(**kw: Any) -> dict[str, Any]:
    inp = KnowledgeGetInput(org=ORG, namespace="pub", **{"source_uri": ADDRESS, **kw})
    out = await document_reads.handle_knowledge_get(inp)
    return json.loads(out.model_dump_json())


async def test_an_entity_answers_its_identity_and_its_live_call(
    records: Records, ch: RecordingCH
) -> None:
    out = await _get()

    assert out["found"] is True and out["source_uri"] == ADDRESS
    assert out["entity"] == {
        "address": ADDRESS,
        "kind": "instance",
        "key": "abc",
        "namespace": "cat",
        "names": ["abc-01"],
        "attributes": {"region": "eu-west", "size": "large"},
        "state": "live",
        "retired_at": None,
        "first_seen": "2026-03-01T00:00:00Z",
        "last_seen": "2026-03-09T00:00:00Z",
        "origin": "catalog:inventory/instances",
        "joined": ["entity:instance/abc-copy"],
        "live": {
            "registration": "inventory",
            "operation": "instance_by_id",
            "params": {"id": "abc"},
        },
    }
    # The live call is the key under the binding's parameter, and nothing else.
    assert out["entity"]["live"]["params"] == {"id": "abc"}
    # No text, revision or hash of a document.
    assert [out.get(name) for name in ("content", "revision", "content_sha256")] == [None] * 3
    # The read writes no row.
    assert [s for s in ch.calls if s.kind in ("insert", "execute")] == []


def test_the_entity_answer_holds_identity_fields_only() -> None:
    assert set(EntityOut.model_fields) == {
        "address",
        "kind",
        "key",
        "namespace",
        "names",
        "attributes",
        "state",
        "retired_at",
        "first_seen",
        "last_seen",
        "origin",
        "joined",
        "live",
    }


async def test_the_graph_holds_the_readable_items_that_mention_it(
    world: LinkWorld, records: Records, ch: RecordingCH
) -> None:
    graph = (await _get())["graph"]

    seed, *ends = graph["nodes"]
    assert (seed["address"], seed["hop"], seed["live"]) == (ADDRESS, 0, out_live())
    assert sorted((n["address"], n["hop"]) for n in ends) == [
        ("docs/a.md", 1),
        ("docs/b.md", 1),
    ]
    # Each listed under the record, as the record reads the link.
    edges = {(e["from"], e["to"], e["relation"], e["direction"]) for e in graph["edges"]}
    assert edges == {
        ("docs/a.md", ADDRESS, "mentioned_by", "in"),
        ("docs/b.md", ADDRESS, "mentioned_by", "in"),
    }
    assert {e["authority"] for e in graph["edges"]} == {"lead"}
    # The item in a namespace the reader cannot read is absent and counted nowhere.
    assert "docs/c.md" not in json.dumps(graph)
    assert graph.get("cut") is None


def out_live() -> dict[str, Any]:
    return {"registration": "inventory", "operation": "instance_by_id", "params": {"id": "abc"}}


async def test_links_sent_replace_the_mentions(
    world: LinkWorld, records: Records, ch: RecordingCH
) -> None:
    graph = (await _get(links={"relations": ["member_of"], "direction": "out"}))["graph"]

    assert [(e["from"], e["relation"], e["to"]) for e in graph["edges"]] == [
        (ADDRESS, "member_of", "teams/infra.md")
    ]
    assert {n["address"] for n in graph["nodes"]} == {ADDRESS, "teams/infra.md"}


async def test_a_strong_only_walk_leaves_out_the_mentions_it_stores_as_leads(
    world: LinkWorld, records: Records, ch: RecordingCH
) -> None:
    graph = (await _get(links={"relations": ["mentions"], "direction": "in"}))["graph"]
    assert [n["address"] for n in graph["nodes"]] == [ADDRESS]


@pytest.mark.parametrize(
    "address",
    [
        ADDRESS,  # held only where the reader cannot read
        "entity:instance/zzz",  # no record
        "entity:spaceship/abc",  # a kind no namespace registers
    ],
)
async def test_an_unreadable_record_answers_as_an_unknown_address(
    world: LinkWorld, records: Records, ch: RecordingCH, address: str
) -> None:
    records.held[ADDRESS] = _record(namespace="restricted")
    unknown = await _get(source_uri="entity:instance/unknown")

    got = await _get(source_uri=address)

    assert got == {**unknown, "source_uri": address}
    assert got == json.loads(KnowledgeGetOutput(found=False, source_uri=address).model_dump_json())


async def test_a_key_no_entity_address_holds_reads_nothing(
    records: Records, ch: RecordingCH
) -> None:
    got = await _get(source_uri="entity:person/ada@example.com")

    assert got == json.loads(
        KnowledgeGetOutput(
            found=False, source_uri="entity:person/ada@example.com"
        ).model_dump_json()
    )
    assert records.asked == [] and ch.calls == []


@pytest.mark.parametrize(
    ("sent", "fields"),
    [
        ({"lines": LINES}, ["lines"]),
        ({"revision": 2}, ["revision"]),
        ({"lines": LINES, "chars": CHARS}, ["lines", "chars"]),
    ],
)
async def test_a_document_read_field_is_refused_before_any_read(
    records: Records, ch: RecordingCH, sent: dict[str, Any], fields: list[str]
) -> None:
    with pytest.raises(ValidationError) as caught:
        await _get(**sent)

    assert caught.value.extra == {"reason": "entity_option", "fields": fields}
    assert records.asked == []


async def test_lines_and_chars_name_both_in_the_refusal(records: Records, ch: RecordingCH) -> None:
    with pytest.raises(ValidationError) as caught:
        await _get(lines=LINES, chars=CHARS)
    assert caught.value.message == (
        "an entity address has no text or revisions; send lines, chars on a document address"
    )


async def test_fresh_answers_unavailable_and_runs_nothing(
    world: LinkWorld, records: Records, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.live.app import broker

    async def never(*_: Any, **__: Any) -> Any:
        raise AssertionError("an entity fetch ran a live call")

    monkeypatch.setattr(broker, "_run", never)
    outcomes: list[str] = []
    monkeypatch.setattr(metrics, "record_fetch_fresh", lambda *, outcome: outcomes.append(outcome))

    out = await _get(fresh=True)

    assert out["fresh_unavailable"] == "unavailable"
    assert out["entity"]["live"] == out_live()
    assert outcomes == ["unavailable"]


async def test_the_fetch_counts_found_and_missing(
    world: LinkWorld, records: Records, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_entity_fetch", counted.append)

    await _get()
    await _get(source_uri="entity:instance/zzz")

    assert counted == ["found", "missing"]


async def test_fields_keep_the_entity(records: Records, ch: RecordingCH) -> None:
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=ADDRESS, fields=["entity"])
    out = await document_reads.handle_knowledge_get(inp)

    kept = read_projection.project(out.model_dump(mode="json"), out._projection)
    assert kept["entity"]["key"] == "abc" and "content" not in kept


async def test_an_item_of_several_answers_its_record_and_the_call_walks_from_it(
    world: LinkWorld, records: Records, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def authorize(org: str, namespaces: Any) -> frozenset[str]:
        return frozenset(ns for ns in namespaces if ns in world.reach)

    monkeypatch.setattr(fetch_items, "authorize_items", authorize)
    world.records[ADDRESS] = "cat"
    world.live[ADDRESS] = CALL
    inp = KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        items=[{"source_uri": ADDRESS}, {"source_uri": "entity:instance/zzz"}],
        links={"relations": ["mentions"], "direction": "in", "authority": "all"},
    )

    out = json.loads((await document_reads.handle_knowledge_get(inp)).model_dump_json())

    found, missing = out["items"]
    assert found["entity"]["live"] == out_live() and found.get("graph") is None
    assert (missing["found"], missing.get("entity")) == (False, None)
    nodes = {n["address"]: n for n in out["graph"]["nodes"]}
    assert set(nodes) == {ADDRESS, "docs/a.md", "docs/b.md"}
    assert (nodes[ADDRESS]["hop"], nodes[ADDRESS]["live"]) == (0, out_live())


def test_no_read_receipt_names_an_entity_item() -> None:
    entity = EntityOut(
        address=ADDRESS,
        kind="instance",
        key="abc",
        namespace="cat",
        names=[],
        attributes={},
        state="live",
        first_seen=SEEN,
        last_seen=LAST,
        origin="catalog:inventory/instances",
        joined=[],
    )
    inp = KnowledgeGetInput(
        org=ORG, namespace="pub", items=[{"source_uri": ADDRESS}, {"source_uri": "docs/a.md"}]
    )
    out = KnowledgeGetOutput(
        found=True,
        source_uri="",
        items=[
            FetchItemOut(found=True, source_uri=ADDRESS, namespace="pub", entity=entity),
            FetchItemOut(found=True, source_uri="docs/a.md", namespace="pub", revision=2),
        ],
    )

    assert [i.key for i in read_receipts.knowledge_get_items(inp, out) or ()] == ["docs/a.md"]
