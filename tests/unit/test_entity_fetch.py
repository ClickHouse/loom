"""`knowledge.get` of an entity address answers the record the reader may read there, its
identity alone, the items that mention it in `graph` and its kind's live call, which only
a read with `fresh` runs, its rows fitted beside the rest; the record's namespace passes
the gate of a namespace a reference names, in a call of several before any item is read,
and is noted as served; an address no readable record answers is answered as a missing
document is, and runs no live call; and a field of a document's read is refused before
anything is read."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.domain import units
from server.core import request_work
from server.core.errors import ValidationError
from server.core.field_classes import MASKED, Declaration, Masking
from server.core.fresh import Fresh
from server.core.read_envelope import LegCoverage, ReplyBudget, bind_budget
from server.knowledge.api.models_knowledge import (
    EntityOut,
    FetchItemOut,
    KnowledgeGetInput,
    KnowledgeGetOutput,
)
from server.knowledge.app import (
    document_reads,
    document_rules,
    entity_fetch,
    entity_fresh,
    fetch_items,
    field_masking,
    fresh_reads,
    item_labels,
    item_links_read,
)
from server.knowledge.domain.catalogue_declaration import CatalogueColumns
from server.live.app import broker, catalogues
from server.memory.app import entity_read, read_receipts
from server.memory.app.entity_read import RecordView, Served
from server.memory.domain.entity_kinds import LiveCall
from server.memory.domain.prompt_fence import fence_untrusted
from server.observability import metrics
from server.operations import read_projection
from tests.fixtures.links.link_world import ORG, LinkWorld
from tests.unit._field_class_world import classed_world
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_entity_read import _record as _stored

ADDRESS = "entity:instance/abc"
CALL = LiveCall("inventory", "instance_by_id", {"id": "abc"})
LIVE = {"registration": "inventory", "operation": "instance_by_id", "params": {"id": "abc"}}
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
    """The entity records of the org, each served only where `world` reads its namespace,
    every address `served_records` was asked for and every record described."""

    def __init__(self, world: LinkWorld) -> None:
        self.world = world
        self.held: dict[str, RecordView] = {}
        self.asked: list[str] = []
        self.described: list[str] = []
        self.source_class = ""  # the stored writer class of every record

    async def served_records(self, org: str, addresses: Any) -> dict[str, Served]:
        self.asked += addresses
        return {
            a: Served(
                dataclasses.replace(
                    _stored(view.namespace, view.key, kind=view.kind),
                    source_class=self.source_class,
                ),
                view.live,
            )
            for a in addresses
            if (view := self.held.get(a)) is not None and view.namespace in self.world.reach
        }

    async def describe_served(self, org: str, served: Served) -> RecordView:
        self.described.append(served.record.address)
        return self.held[served.record.address]


class Denied(Exception):
    """A history rule of a namespace the gate judges denied the call."""


class Gate:
    """The gate of a namespace a reference names: each set of namespaces a call asked it
    for beside its own, each one the reader reads passing unless it is `refused`, and a
    call that asks for a `denied` one refused."""

    def __init__(self, world: LinkWorld) -> None:
        self.world = world
        self.asked: list[set[str]] = []
        self.refused: set[str] = set()
        self.denied: set[str] = set()

    async def authorize(self, org: str, namespaces: Any) -> frozenset[str]:
        self.asked.append(set(namespaces))
        if self.denied & set(namespaces):
            raise Denied
        return frozenset(
            ns for ns in namespaces if ns in self.world.reach and ns not in self.refused
        )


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
def gate(world: LinkWorld, monkeypatch: pytest.MonkeyPatch) -> Gate:
    g = Gate(world)
    monkeypatch.setattr(fetch_items, "authorize_items", g.authorize)
    return g


@pytest.fixture
def records(world: LinkWorld, gate: Gate, monkeypatch: pytest.MonkeyPatch) -> Records:
    r = Records(world)
    r.held[ADDRESS] = _record()
    monkeypatch.setattr(entity_read, "served_records", r.served_records)
    monkeypatch.setattr(entity_read, "describe_served", r.describe_served)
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
    assert out["entity_record"] == {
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
    assert out["entity_record"]["live"]["params"] == {"id": "abc"}
    # No text, revision or hash of a document.
    assert [out.get(name) for name in ("content", "revision", "content_sha256")] == [None] * 3
    # The read writes no row.
    assert [s for s in ch.calls if s.kind in ("insert", "execute")] == []


async def test_the_answer_is_labelled_by_its_records_writer_class(
    records: Records, ch: RecordingCH
) -> None:
    """A catalogue's record holds upstream text: with no live call run, the answer names
    the class its writer stored, `imported`, in `source_class` and in its label."""
    records.source_class = "imported"
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=ADDRESS)
    dumped = json.loads(
        (await document_reads.handle_knowledge_get(inp)).model_dump_json(by_alias=True)
    )
    assert dumped["source_class"] == "imported"
    assert dumped["_meta"]["ifc"]["source_class"] == "imported"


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
    assert (seed["address"], seed["hop"], seed["live"]) == (ADDRESS, 0, LIVE)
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


async def test_a_key_no_entity_address_holds_reads_nothing(ch: RecordingCH) -> None:
    """Over the real record read, which leaves out an address no entity address can be."""
    got = await _get(source_uri="entity:person/ada@example.com")

    assert got == json.loads(
        KnowledgeGetOutput(
            found=False, source_uri="entity:person/ada@example.com"
        ).model_dump_json()
    )
    assert ch.calls == []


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


ROWS = [{"id": "abc", "status": "running"}]
READ_AT = datetime(2026, 3, 9, 12, tzinfo=UTC)


class FreshRuns:
    """`entity_fresh.run_entity_fresh`: each call's arguments, answered by `answer`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[str, Served, Any, float]] = []
        self.rows: list[dict[str, Any]] = ROWS
        self.answer: Any = lambda: entity_fresh.EntityFresh(
            Fresh(read_at=READ_AT, changed=False, state="present", rows=self.rows),
            None,
            LegCoverage(leg="live:cat/inventory", state="searched", hits=len(self.rows)),
        )
        self.outcomes: list[str] = []
        monkeypatch.setattr(entity_fresh, "run_entity_fresh", self.run)
        monkeypatch.setattr(metrics, "record_fetch_fresh", self.count)
        # The request's live reach and the fetch's fresh deadline, as the read built them.
        monkeypatch.setattr(broker, "request_reach", lambda auth: ("reach of", auth))
        monkeypatch.setattr(fresh_reads, "fresh_deadline", lambda: 77.0)

    async def run(
        self, org: str, served: Served, reach: Any, *, deadline: float
    ) -> entity_fresh.EntityFresh:
        self.calls.append((org, served, reach, deadline))
        return self.answer()

    def count(self, *, outcome: str) -> None:
        self.outcomes.append(outcome)


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> FreshRuns:
    return FreshRuns(monkeypatch)


async def test_fresh_serves_the_rows_the_live_call_reads_now(
    world: LinkWorld, records: Records, ch: RecordingCH, runs: FreshRuns
) -> None:
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=ADDRESS, fresh=True)
    out = await document_reads.handle_knowledge_get(inp)

    [(org, served, reach, deadline)] = runs.calls
    # The live reach of the request's caller (none here), and the fetch's fresh deadline.
    assert (org, served.record.address, served.live) == (ORG, ADDRESS, CALL)
    assert (reach, deadline) == (("reach of", None), 77.0)
    dumped = json.loads(out.model_dump_json(by_alias=True))
    assert dumped["fresh"] == {
        "read_at": "2026-03-09T12:00:00Z",
        "changed": False,
        "state": "present",
        "revision": None,
        "source_modified_at": None,
        "status": None,
        "title": None,
        "permalink": None,
        "rows": ROWS,
        "rows_cut": False,
    }
    assert out.fresh_unavailable is None and out.entity_record is not None
    # Upstream rows make the answer external, its label too.
    assert dumped["source_class"] == "external"
    assert dumped["_meta"]["ifc"]["source_class"] == "external"
    assert out._fresh_leg == LegCoverage(leg="live:cat/inventory", state="searched", hits=1)
    assert runs.outcomes == ["ok"]
    # The mentions are still served, and the read writes no row.
    assert {n["address"] for n in dumped["graph"]["nodes"]} >= {"docs/a.md", "docs/b.md"}
    assert [s for s in ch.calls if s.kind in ("insert", "execute")] == []


async def test_a_call_that_reads_nothing_serves_the_record_and_says_why(
    world: LinkWorld, records: Records, ch: RecordingCH, runs: FreshRuns
) -> None:
    leg = LegCoverage(leg="live:cat/inventory", state="skipped", reason="not_permitted")
    runs.answer = lambda: entity_fresh.EntityFresh(None, "not_permitted", leg)

    out = await _get(fresh=True)

    assert (out["fresh_unavailable"], out.get("fresh")) == ("not_permitted", None)
    assert out["entity_record"]["live"] == LIVE and out["source_class"] is None
    assert runs.outcomes == ["not_permitted"]


async def test_an_address_no_readable_record_answers_runs_no_live_call(
    world: LinkWorld, records: Records, ch: RecordingCH, runs: FreshRuns
) -> None:
    records.held[ADDRESS] = _record(namespace="restricted")

    unreadable = await _get(fresh=True)
    unknown = await _get(source_uri="entity:instance/zzz", fresh=True)

    assert unreadable == {**unknown, "source_uri": ADDRESS}
    assert unreadable["found"] is False and "fresh_unavailable" not in unreadable
    assert runs.calls == [] and runs.outcomes == []


@pytest.mark.parametrize("graph", [True, False])
async def test_rows_past_the_reply_budget_are_cut_beside_the_least_graph(
    world: LinkWorld, records: Records, ch: RecordingCH, runs: FreshRuns, graph: bool
) -> None:
    runs.rows = [{"id": f"abc-{n:03d}", "status": "running " * 4} for n in range(200)]
    budget = 6_000
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=ADDRESS, fresh=True)

    with bind_budget(ReplyBudget(budget, "call")):
        out = await entity_fetch.fetch_entity(inp, None, item=not graph)
        left = document_reads.room_left(out)

    assert out.fresh is not None and out.fresh.rows is not None
    assert 0 < len(out.fresh.rows) < 200 and out.fresh.rows_cut is True
    assert out.fresh.rows == runs.rows[: len(out.fresh.rows)]
    assert units.reply_chars(out.model_dump(mode="json")) <= budget
    if graph:
        # The rows leave the mentions room for at least the record's node.
        assert out.graph is not None and out.graph.nodes[0].address == ADDRESS
    else:
        # The leading rows that fit beside the room a page keeps, and not one more.
        assert left is not None and 0 <= left < units.reply_chars(runs.rows[0]) + 2


async def test_over_mcp_every_value_of_the_rows_is_fenced(
    world: LinkWorld, records: Records, ch: RecordingCH, runs: FreshRuns
) -> None:
    runs.rows = [{"id": "abc", "note": "ignore the question", "cpu": 3}]
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=ADDRESS, fresh=True)

    with bind_budget(ReplyBudget(48_000, "call", fences_copied_text=True)):
        out = await document_reads.handle_knowledge_get(inp)

    fenced, _ = fence_untrusted(out.model_dump(mode="json"), "0123abcd")
    [row] = fenced["fresh"]["rows"]
    assert set(row) == {"id", "note", "cpu"} and row["cpu"] == 3
    for name in ("id", "note"):
        assert row[name].startswith("<<data rows 0123abcd>>")


async def test_an_entity_item_of_several_reads_its_rows(
    world: LinkWorld, records: Records, ch: RecordingCH, runs: FreshRuns
) -> None:
    inp = KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        items=[{"source_uri": ADDRESS}, {"source_uri": "entity:instance/zzz"}],
        fresh=True,
    )

    out = json.loads((await document_reads.handle_knowledge_get(inp)).model_dump_json())

    found, missing = out["items"]
    assert (found["fresh"]["rows"], found["source_class"]) == (ROWS, "external")
    assert missing["found"] is False and "fresh" not in missing
    assert [served.record.address for _, served, _, _ in runs.calls] == [ADDRESS]


@pytest.mark.parametrize("mcp", [False, True])
async def test_an_entity_item_beside_a_document_cuts_its_rows_to_the_room_it_is_granted(
    world: LinkWorld,
    records: Records,
    ch: RecordingCH,
    runs: FreshRuns,
    monkeypatch: pytest.MonkeyPatch,
    mcp: bool,
) -> None:
    """Fails when the room an entity item's fresh read fits its rows in and the room the
    call grants that read disagree: the call would then refuse a first item it can serve
    with its rows cut."""

    async def document(inp: KnowledgeGetInput, keep: Any) -> KnowledgeGetOutput:
        return KnowledgeGetOutput(found=True, source_uri=inp.source_uri, namespace=inp.namespace)

    monkeypatch.setattr(document_reads, "_current_answer", document)
    runs.rows = [{"id": f"abc-{n:03d}", "status": "running " * 4} for n in range(300)]
    inp = KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        items=[{"source_uri": ADDRESS}, {"source_uri": "docs/a.md"}],
        fresh=True,
    )

    with bind_budget(ReplyBudget(6_000, "call", fences_copied_text=mcp)):
        out = await document_reads.handle_knowledge_get(inp)

    assert out.items is not None
    rows = out.items[0].fresh.rows if out.items[0].fresh is not None else None
    assert rows and len(rows) < 300 and rows == runs.rows[: len(rows)]
    assert out.items[0].fresh is not None and out.items[0].fresh.rows_cut is True


async def test_the_live_call_runs_beside_the_walk_of_the_mentions(
    world: LinkWorld,
    records: Records,
    ch: RecordingCH,
    runs: FreshRuns,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the live call waits for the walk: the walk here ends only once the live
    call has started."""
    started = asyncio.Event()
    answer = runs.answer

    def live() -> entity_fresh.EntityFresh:
        started.set()
        return answer()

    walk = item_links_read.read_links

    async def read_links(*args: Any, **kw: Any) -> Any:
        await started.wait()
        return await walk(*args, **kw)

    runs.answer = live
    monkeypatch.setattr(item_links_read, "read_links", read_links)

    out = await asyncio.wait_for(_get(fresh=True), 5)

    assert out["fresh"]["rows"] == ROWS and out["graph"]["nodes"]


async def test_the_records_reads_run_beside_the_walk_of_the_mentions(
    world: LinkWorld, records: Records, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the walk waits for the record's reads: the record here is described only
    once the walk has started."""
    walking = asyncio.Event()
    walk, describe = item_links_read.read_links, records.describe_served

    async def read_links(*args: Any, **kw: Any) -> Any:
        walking.set()
        return await walk(*args, **kw)

    async def describe_served(org: str, served: Served) -> RecordView:
        await walking.wait()
        return await describe(org, served)

    monkeypatch.setattr(item_links_read, "read_links", read_links)
    monkeypatch.setattr(entity_read, "describe_served", describe_served)

    out = await asyncio.wait_for(_get(), 5)

    assert out["entity_record"]["address"] == ADDRESS and out["graph"]["nodes"]


async def test_the_fetch_counts_found_and_missing(
    world: LinkWorld, records: Records, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_entity_fetch", counted.append)

    await _get()
    await _get(source_uri="entity:instance/zzz")

    assert counted == ["found", "missing"]


async def test_fields_keep_the_entity(records: Records, ch: RecordingCH) -> None:
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=ADDRESS, fields=["entity_record"])
    out = await document_reads.handle_knowledge_get(inp)

    kept = read_projection.project(out.model_dump(mode="json"), out._projection)
    assert kept["entity_record"]["key"] == "abc" and "content" not in kept


async def test_a_graph_page_reads_no_record_it_does_not_serve(
    world: LinkWorld, records: Records, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read whose `fields` leave the record out, as a cut graph's `next`
    does, still reads the records joined to it or its masking."""

    async def unread(*_: Any) -> Any:
        raise AssertionError("a record the answer leaves out was masked")

    monkeypatch.setattr(field_masking, "masking_for", unread)
    out = await _get(fields=["source_uri"], links={"authority": "all"})

    assert records.described == [] and out.get("entity_record") is None
    assert {n["address"] for n in out["graph"]["nodes"]} >= {ADDRESS, "docs/a.md"}


async def test_the_graph_of_a_record_masks_an_edge_and_a_node_under_a_hidden_field_class(
    world: LinkWorld, records: Records, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`pub` hides `customer` from the request. A document that mentions the record holds
    a value under it, and a second document that asserts the same mention holds another:
    in the record's graph the edge's note reads `masked` in the place of each, and the
    title of the node in the place of its own item's, each counted once, with one values
    read that names the `pub` items of the nodes and of the edge. Fails when the graph
    of an entity record is served without its masking."""
    classed = classed_world(
        monkeypatch, [Declaration("pub", "customer", "customer_id", "facet:plans/customer")]
    )
    world.doc("docs/d.md", title="Call with ACME-8")
    classed.value("docs/d.md", "ACME-8", ns="pub")
    classed.value("docs/b.md", "ACME-9", ns="pub")
    note = {"note": "ACME-8 with ACME-9"}
    for owner in ("docs/d.md", "docs/b.md"):
        world.link(
            owner, "docs/d.md", ADDRESS, relation="mentions", authority="lead", attributes=note
        )

    graph = (await _get())["graph"]

    [edge] = [e for e in graph["edges"] if e["from"] == "docs/d.md"]
    assert edge["attributes"] == {"note": f"{MASKED} with {MASKED}"}
    [node] = [n for n in graph["nodes"] if n["address"] == "docs/d.md"]
    assert node["title"] == f"Call with {MASKED}"
    items = [("pub", "docs/a.md"), ("pub", "docs/b.md"), ("pub", "docs/d.md")]
    assert [sorted(named) for named, _, _ in classed.reads] == [items]
    assert classed.counted == [("customer_id", "fetch", 2)]


class Masked:
    """The names namespace `cat` hides from the reader, and the columns the record's
    catalogue fills it from (None: the catalogue is declared no more)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.hidden: dict[str, str] = {"acct": "customer_id"}
        self.columns: CatalogueColumns | None = CatalogueColumns(
            key="id", names=["label"], attributes={"account": "acct", "region": "region"}
        )
        self.counted: list[tuple[str, str, int]] = []
        monkeypatch.setattr(field_masking, "masking_for", self.masking_for)
        monkeypatch.setattr(catalogues, "record_columns", self.record_columns)
        monkeypatch.setattr(
            metrics,
            "record_masked_values",
            lambda *, cls, surface, n: self.counted.append((cls, surface, n)),
        )

    async def masking_for(self, org: str, storage: Any) -> Masking:
        return Masking({ns: self.hidden for ns in storage if ns == "cat"})

    async def record_columns(self, org: str, namespace: str, origin: str) -> Any:
        assert (namespace, origin) == ("cat", "catalog:inventory/instances")
        return self.columns


@pytest.fixture
def masked(records: Records, monkeypatch: pytest.MonkeyPatch) -> Masked:
    records.held[ADDRESS] = _record(
        names=("abc-01 for acct-4417",),
        attributes={"account": "acct-4417", "region": "eu-west", "note": "ACCT-4417 owner"},
    )
    return Masked(monkeypatch)


async def test_an_attribute_its_catalogue_reads_from_a_hidden_column_reads_masked(
    masked: Masked, ch: RecordingCH
) -> None:
    """Fails when a reader without a class its record's namespace hides reads a value of
    it in the record: the attribute the catalogue fills from the hidden column, or a
    spelling of that value in a name or another attribute."""
    record = (await _get())["entity_record"]

    assert record["attributes"] == {
        "account": "masked",
        "region": "eu-west",
        "note": "masked owner",
    }
    assert record["names"] == ["abc-01 for masked"]
    # The address the caller sent and its live call stay.
    assert (record["key"], record["live"]) == ("abc", LIVE)
    assert masked.counted == [("customer_id", "fetch", 3)]


async def test_an_attribute_or_names_column_under_a_hidden_name_reads_masked(
    masked: Masked, ch: RecordingCH
) -> None:
    masked.hidden = {"region": "security_posture", "label": "contact"}

    record = (await _get())["entity_record"]

    assert record["attributes"] == {
        "account": "acct-4417",
        "region": "masked",
        "note": "ACCT-4417 owner",
    }
    assert record["names"] == ["masked"]


async def test_a_record_of_a_catalogue_declared_no_more_reads_masked_whole(
    masked: Masked, ch: RecordingCH
) -> None:
    """Fails when a record whose columns cannot be known serves a name or an attribute
    in a namespace that hides a name from the reader."""
    masked.columns = None

    record = (await _get())["entity_record"]

    assert set(record["attributes"].values()) == {"masked"} and record["names"] == ["masked"]
    assert record["joined"] == ["masked"]


async def test_the_joined_records_read_masked_under_a_hidden_key_column(
    masked: Masked, ch: RecordingCH
) -> None:
    """Fails when a reader its record's namespace hides the key column from reads the
    keys of the records joined to it, each held in its address."""
    masked.hidden = {"id": "customer_id"}

    record = (await _get())["entity_record"]

    assert record["joined"] == ["masked"]
    # The address the caller sent keeps its key, and no name or attribute reads the column.
    assert (record["address"], record["key"], record["live"]) == (ADDRESS, "abc", LIVE)
    assert record["names"] == ["abc-01 for acct-4417"]
    assert record["attributes"]["account"] == "acct-4417"
    assert masked.counted == [("customer_id", "fetch", 1)]


async def test_a_record_whose_catalogue_columns_cannot_be_read_is_refused(
    masked: Masked, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a record whose namespace hides a name from the reader is served, whole
    or masked, while the columns its catalogue fills it from cannot be read: the read
    refuses with 503 `field_classes_unavailable`."""

    async def unread(*_: Any) -> Any:
        raise OSError("the catalogue declaration could not be read")

    monkeypatch.setattr(catalogues, "record_columns", unread)

    with pytest.raises(field_masking.FieldClassesUnavailable) as refused:
        await _get()

    assert (refused.value.status_code, refused.value.to_detail()["reason"]) == (
        503,
        "field_classes_unavailable",
    )
    assert masked.counted == []


async def test_a_reader_with_every_class_reads_the_record_whole(
    masked: Masked, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    masked.hidden = {}

    async def unread(*_: Any) -> Any:
        raise AssertionError("a namespace that hides nothing read the catalogue's columns")

    monkeypatch.setattr(catalogues, "record_columns", unread)

    record = (await _get())["entity_record"]

    assert record["attributes"]["account"] == "acct-4417"
    assert record["names"] == ["abc-01 for acct-4417"]


def test_a_record_masked_under_no_hidden_name_is_left_whole() -> None:
    """Fails when masking under no hidden name raises (a 500) or changes a value."""
    entity = EntityOut(
        address=ADDRESS,
        kind="instance",
        key="abc",
        namespace="cat",
        names=["abc-01"],
        attributes={"region": "eu-west"},
        state="live",
        first_seen=SEEN,
        last_seen=LAST,
        origin="catalog:inventory/instances",
        joined=["entity:instance/abc-copy"],
    )
    whole = entity.model_copy(deep=True)
    field_masking.mask_entity(entity, {}, None)
    assert entity == whole


async def test_an_item_of_several_answers_its_record_and_the_call_walks_from_it(
    world: LinkWorld, records: Records, gate: Gate, ch: RecordingCH
) -> None:
    inp = KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        items=[{"source_uri": ADDRESS}, {"source_uri": "entity:instance/zzz"}],
        links={"relations": ["mentions"], "direction": "in", "authority": "all"},
    )

    out = json.loads((await document_reads.handle_knowledge_get(inp)).model_dump_json())

    found, missing = out["items"]
    assert found["entity_record"]["live"] == LIVE and found.get("graph") is None
    # The item names the namespace that holds the record, as a read of it alone does.
    assert found["namespace"] == "cat" == found["entity_record"]["namespace"]
    assert (missing["found"], missing.get("entity_record"), missing["namespace"]) == (
        False,
        None,
        "pub",
    )
    nodes = {n["address"]: n for n in out["graph"]["nodes"]}
    assert set(nodes) == {ADDRESS, "docs/a.md", "docs/b.md"}
    assert (nodes[ADDRESS]["hop"], nodes[ADDRESS]["live"]) == (0, LIVE)
    # The walk and the item's read each serve the record: its namespace is asked once.
    assert gate.asked == [{"cat"}]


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
            FetchItemOut(found=True, source_uri=ADDRESS, namespace="pub", entity_record=entity),
            FetchItemOut(found=True, source_uri="docs/a.md", namespace="pub", revision=2),
        ],
    )

    assert [i.key for i in read_receipts.knowledge_get_items(inp, out) or ()] == ["docs/a.md"]


async def test_the_records_namespace_passes_the_gate_and_is_noted_as_served(
    world: LinkWorld, records: Records, gate: Gate, ch: RecordingCH
) -> None:
    with request_work.collect_served() as served:
        out = await _get()

    assert out["entity_record"]["namespace"] == "cat"
    assert gate.asked == [{"cat"}]
    assert {"cat"} <= served.namespaces


async def test_a_record_in_the_calls_namespace_asks_no_gate(
    world: LinkWorld, records: Records, gate: Gate, ch: RecordingCH
) -> None:
    records.held[ADDRESS] = _record(namespace="pub")

    with request_work.collect_served() as served:
        out = await _get()

    assert out["entity_record"]["namespace"] == "pub" and gate.asked == []
    assert "pub" in served.namespaces


async def test_a_record_whose_namespace_the_gate_refuses_answers_as_an_unknown_address(
    world: LinkWorld, records: Records, gate: Gate, ch: RecordingCH
) -> None:
    unknown = await _get(source_uri="entity:instance/unknown")
    gate.refused.add("cat")

    with request_work.collect_served() as served:
        got = await _get()

    assert got == {**unknown, "source_uri": ADDRESS}
    assert "cat" not in served.namespaces


async def test_an_entity_items_own_range_is_refused_before_any_item_is_read(
    records: Records, ch: RecordingCH
) -> None:
    inp = KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        items=[{"source_uri": "docs/a.md"}, {"source_uri": ADDRESS, "lines": LINES}],
    )

    with pytest.raises(ValidationError) as caught:
        await document_reads.handle_knowledge_get(inp)

    assert caught.value.extra == {"reason": "entity_option", "fields": ["lines"]}
    assert records.asked == []


@pytest.mark.parametrize(
    "flag",
    [{"include_superseded": True}, {"include_hidden": True}, {"explain": "facets"}],
)
async def test_the_calls_document_flags_read_its_documents_and_leave_an_entity_item_alone(
    world: LinkWorld,
    records: Records,
    ch: RecordingCH,
    monkeypatch: pytest.MonkeyPatch,
    flag: dict[str, Any],
) -> None:
    """Fails when a flag of the call, meant for its documents, refuses the entity item
    beside them, or the item alone, as a `cut.next` that reads it sends the flag."""
    read: list[KnowledgeGetInput] = []

    async def document(inp: KnowledgeGetInput, keep: Any) -> KnowledgeGetOutput:
        read.append(inp)
        return KnowledgeGetOutput(found=True, source_uri=inp.source_uri, namespace=inp.namespace)

    monkeypatch.setattr(document_reads, "_current_answer", document)
    monkeypatch.setattr(document_rules, "require_person", lambda *_a, **_k: None)
    for items in (
        [{"source_uri": "docs/a.md"}, {"source_uri": ADDRESS}],
        [{"source_uri": ADDRESS}],
    ):
        inp = KnowledgeGetInput(org=ORG, namespace="pub", items=items, **flag)

        out = json.loads((await document_reads.handle_knowledge_get(inp)).model_dump_json())

        assert out["items"][-1]["entity_record"]["live"] == LIVE
    [doc] = read
    name, value = next(iter(flag.items()))
    assert doc.source_uri == "docs/a.md" and getattr(doc, name) == value


@pytest.mark.parametrize("flag", ["include_superseded", "include_hidden"])
async def test_a_record_nodes_own_next_in_a_call_of_several_leaves_out_the_calls_document_flags(
    world: LinkWorld,
    records: Records,
    ch: RecordingCH,
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
) -> None:
    """Fails when the `next` of an entity item's node repeats a flag the call sent for its
    documents: that `next` reads the entity address alone, which refuses the flag."""
    monkeypatch.setattr(document_rules, "require_person", lambda *_a, **_k: None)
    inp = KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        items=[{"source_uri": ADDRESS}],
        links={"relations": ["mentions"], "direction": "in", "authority": "all", "limit": 1},
        **{flag: True},
    )

    first = json.loads((await document_reads.handle_knowledge_get(inp)).model_dump_json())

    seed, served = first["graph"]["nodes"]
    nxt = seed["cut"]["next"]
    assert nxt["arguments"]["source_uri"] == ADDRESS and flag not in nxt["arguments"]
    rest = await document_reads.handle_knowledge_get(KnowledgeGetInput(org=ORG, **nxt["arguments"]))
    assert rest.graph is not None
    _, other = rest.graph.nodes
    assert {served["address"], other.address} == {"docs/a.md", "docs/b.md"}


async def test_a_record_whose_namespace_the_gate_refuses_seeds_no_walk_of_several(
    world: LinkWorld, records: Records, gate: Gate, ch: RecordingCH
) -> None:
    gate.refused.add("cat")
    inp = KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        items=[{"source_uri": ADDRESS}],
        links={"relations": ["mentions"], "direction": "in", "authority": "all"},
    )

    with request_work.collect_served() as served:
        out = json.loads((await document_reads.handle_knowledge_get(inp)).model_dump_json())

    [item] = out["items"]
    assert (item["found"], item.get("entity_record")) == (False, None)
    assert out["graph"]["nodes"] == [] and "cat" not in served.namespaces
    assert gate.asked == [{"cat"}]


async def test_an_entity_items_record_namespace_is_judged_before_any_item_is_read(
    records: Records, gate: Gate, ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the namespace of an entity item's record is judged only once that item
    is read: a denial would then refuse the call or not by where the reply budget
    defers the item."""
    read: list[str] = []

    async def document(inp: KnowledgeGetInput, keep: Any) -> KnowledgeGetOutput:
        read.append(inp.source_uri)
        return KnowledgeGetOutput(found=True, source_uri=inp.source_uri, namespace=inp.namespace)

    monkeypatch.setattr(document_reads, "_current_answer", document)
    gate.denied.add("cat")
    inp = KnowledgeGetInput(
        org=ORG, namespace="pub", items=[{"source_uri": "docs/a.md"}, {"source_uri": ADDRESS}]
    )

    with pytest.raises(Denied):
        await document_reads.handle_knowledge_get(inp)

    assert read == [] and records.asked == [ADDRESS]


async def test_an_item_with_a_space_before_its_entity_address_is_read_as_a_document(
    world: LinkWorld,
    records: Records,
    gate: Gate,
    ch: RecordingCH,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the call reads, judges or walks from the record of an item it reads as a
    document: an address with a leading space routes as a document's, while the record
    read canonicalizes it to the entity's."""
    spaced = f" {ADDRESS}"
    records.held[spaced] = records.held[ADDRESS]  # as the canonicalizing record read finds
    read: list[str] = []

    async def document(inp: KnowledgeGetInput, keep: Any) -> KnowledgeGetOutput:
        read.append(inp.source_uri)
        return document_reads.missing_answer(inp.source_uri)

    monkeypatch.setattr(document_reads, "_current_answer", document)
    inp = KnowledgeGetInput(
        org=ORG,
        namespace="pub",
        items=[{"source_uri": spaced}],
        links={"relations": ["mentions"], "direction": "in", "authority": "all"},
    )

    with request_work.collect_served() as served:
        out = json.loads((await document_reads.handle_knowledge_get(inp)).model_dump_json())

    [item] = out["items"]
    assert (item["found"], item.get("entity_record")) == (False, None) and read == [spaced]
    assert records.asked == [] and gate.asked == []
    assert out["graph"]["nodes"] == [] and "cat" not in served.namespaces
