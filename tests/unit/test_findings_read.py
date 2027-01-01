"""A finding in a links read: `resolve_records` answers each finding address with its
record, titled with the record's own text, only in the reader's own namespaces, only to a
request that reads whole namespaces, only while the record is active and only when the
reader's label scope admits it; and `knowledge.get` shows the agent's lead from the item to
a `record` node, dropping a link whose record the reader cannot see."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Collection, Iterable
from typing import Any

import pytest

from server.core.label_scope import LabelScope
from server.knowledge.app import findings, item_links_read
from server.knowledge.app.findings import RecordNode
from server.knowledge.app.item_links_read import EndRef, LinkScope, StrongOnly
from server.knowledge.domain.addresses import key
from server.knowledge.domain.findings import finding_address
from server.memory.app import records
from server.memory.app.records import RecordHead
from server.observability import degradations
from tests.fixtures.links.link_world import ORG, LinkWorld

NS = "pub"
ISSUE = "issue://example/app/2"
LINK_JSON = '{"address_field":"item","relation":"suspected_cause","title_field":"summary"}'
SUMMARY = "The retry loop drops the last page."


class Records:
    """The records and schemas a links read resolves findings with, and each read. A record
    whose key is in `hidden` is one the reader's label scope leaves out."""

    def __init__(self) -> None:
        self.heads: dict[tuple[str, str, str], RecordHead] = {}
        self.schemas: dict[tuple[str, str], dict[str, Any]] = {}
        self.hidden: set[tuple[str, str, str]] = set()
        self.head_reads: list[list[tuple[str, str, str]]] = []
        self.schema_reads: list[tuple[str, str]] = []
        self.fail = False

    def put(
        self,
        ns: str,
        key: str,
        fields: dict[str, Any],
        *,
        schema: str = "finding",
        source_class: str = "asserted",
    ) -> str:
        self.heads[(ns, schema, key)] = RecordHead(
            ns, schema, key, "r1", "bot", "bo@example.com", "s1", json.dumps(fields), source_class
        )
        self.schemas.setdefault((ns, schema), {"status": "active", "link_json": LINK_JSON})
        return finding_address(ns, schema, key)

    async def target_records(
        self, org: str, refs: Collection[tuple[str, str, str]]
    ) -> dict[tuple[str, str, str], RecordHead]:
        self.head_reads.append(sorted(refs))
        if self.fail:
            raise ConnectionError("records unavailable")
        return {k: self.heads[k] for k in refs if k in self.heads and k not in self.hidden}

    async def schema_row(self, org: str, namespace: str, name: str) -> dict[str, Any] | None:
        self.schema_reads.append((namespace, name))
        return self.schemas.get((namespace, name))


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> Records:
    r = Records()
    monkeypatch.setattr(records, "target_records", r.target_records)
    monkeypatch.setattr(records, "schema_row", r.schema_row)
    monkeypatch.setattr(findings, "request_narrowed", lambda: False)
    return r


def resolve(namespaces: tuple[str, ...], addresses: list[str]) -> dict[str, RecordNode | None]:
    return asyncio.run(findings.resolve_records(ORG, namespaces, addresses))


@pytest.mark.parametrize(
    ("stored_class", "named"),
    [("imported", "imported"), ("external", "external"), ("", "imported"), ("asserted", "")],
)
def test_a_finding_s_record_names_the_class_of_its_title(
    stored: Records, stored_class: str, named: str
) -> None:
    """Fails when a finding's record node names no class for a copied record: its title is
    the record's own text, which the fence reads by the node's class, and a record written
    before records stored a class reads as copied."""
    from server.knowledge.app.item_links_read import _node_end

    address = stored.put(NS, "k1", {"item": ISSUE, "summary": SUMMARY}, source_class=stored_class)
    node = resolve((NS,), [address])[address]
    assert node == RecordNode(NS, SUMMARY, named)
    assert _node_end(address, node, "record").source_class == named


def test_a_finding_resolves_to_its_record_titled_with_its_own_text(stored: Records) -> None:
    address = stored.put(NS, "k1", {"item": ISSUE, "summary": SUMMARY})

    assert resolve((NS,), [address, ISSUE]) == {address: RecordNode(NS, SUMMARY, "")}
    assert stored.schema_reads == [(NS, "finding")]


def test_a_percent_encoded_key_resolves_the_decoded_key(stored: Records) -> None:
    address = stored.put(NS, "finding:3f9a", {"item": ISSUE, "summary": SUMMARY})
    assert address == "record:pub/finding/finding%3A3f9a"
    stored.put(NS, "finding%3A3f9a", {"item": ISSUE, "summary": "the undecoded key"})

    assert resolve((NS,), [address]) == {address: RecordNode(NS, SUMMARY, "")}
    assert stored.head_reads == [[(NS, "finding", "finding:3f9a")]]


def test_one_head_read_and_one_schema_read_per_distinct_schema(stored: Records) -> None:
    a = stored.put(NS, "k1", {"item": ISSUE, "summary": "one"})
    b = stored.put(NS, "k2", {"item": ISSUE, "summary": "two"})
    c = stored.put(NS, "k3", {"item": ISSUE, "summary": "three"}, schema="cause")
    stored.schemas[(NS, "cause")]["link_json"] = ""

    got = resolve((NS,), [a, b, c])

    assert got == {
        a: RecordNode(NS, "one", ""),
        b: RecordNode(NS, "two", ""),
        c: RecordNode(NS, "cause/k3", ""),
    }
    assert len(stored.head_reads) == 1
    assert sorted(stored.schema_reads) == [(NS, "cause"), (NS, "finding")]


def test_a_record_outside_the_readers_namespaces_is_unseen(stored: Records) -> None:
    address = stored.put("ops", "k1", {"item": ISSUE, "summary": SUMMARY})

    assert resolve((NS,), [address]) == {address: None}
    assert stored.head_reads == []


def test_a_key_with_no_active_record_is_unseen(stored: Records) -> None:
    address = finding_address(NS, "finding", "gone")

    assert resolve((NS,), [address]) == {address: None}


def test_a_narrowed_request_sees_no_record(
    stored: Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    address = stored.put(NS, "k1", {"item": ISSUE, "summary": SUMMARY})
    monkeypatch.setattr(findings, "request_narrowed", lambda: True)

    assert resolve((NS,), [address]) == {address: None}
    assert stored.head_reads == []


def test_records_that_cannot_be_read_are_unseen_and_the_read_answers(stored: Records) -> None:
    address = stored.put(NS, "k1", {"item": ISSUE, "summary": SUMMARY})
    stored.fail = True

    assert resolve((NS,), [address]) == {address: None}


def test_no_finding_address_reads_nothing(stored: Records) -> None:
    assert resolve((NS,), [ISSUE, "record:pub/finding"]) == {}
    assert stored.head_reads == [] and stored.schema_reads == []


# --- through a links read ------------------------------------------------------------------


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, stored: Records) -> LinkWorld:
    w = LinkWorld()
    w.doc(ISSUE, title="Issue 2")
    w.install(monkeypatch)
    return w


def lead(world: LinkWorld, owner: str, *, ns: str = NS) -> None:
    world.link(
        owner,
        ISSUE,
        owner,
        ns=ns,
        relation="suspected_cause",
        asserter="agent:process:bot",
        authority="lead",
        basis="inferred",
    )


async def test_the_item_shows_the_agents_lead_to_a_record_node(
    world: LinkWorld, stored: Records
) -> None:
    owner = stored.put(NS, "k1", {"item": ISSUE, "summary": SUMMARY})
    lead(world, owner)

    graph = await world.get(ISSUE, authority="all")

    (node,) = [n for n in graph["nodes"] if n["address"] == owner]
    assert (node["kind"], node["state"], node["title"], node["namespace"]) == (
        "record",
        "live",
        SUMMARY,
        NS,
    )
    (edge,) = graph["edges"]
    assert (edge["relation"], edge["basis"], edge["authority"], edge["asserters"]) == (
        "suspected_cause",
        "inferred",
        "lead",
        ["agent:process:bot"],
    )


async def test_a_link_whose_record_the_reader_cannot_see_is_dropped(
    world: LinkWorld, stored: Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = stored.put(NS, "k1", {"item": ISSUE, "summary": SUMMARY})
    lead(world, owner)
    monkeypatch.setattr(findings, "request_narrowed", lambda: True)

    graph = await world.get(ISSUE, authority="all")

    assert graph["edges"] == [] and [n["address"] for n in graph["nodes"]] == [ISSUE]


async def test_a_namespace_the_label_scope_may_narrow_shows_a_record_it_admits(
    world: LinkWorld, stored: Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace that holds some row the reader's label scope leaves out
    hides every finding of it: each record is judged by its own entries."""
    owner = stored.put(NS, "k1", {"item": ISSUE, "summary": SUMMARY})
    lead(world, owner)

    async def narrowed(org: str, targets: Iterable[str] | None) -> LabelScope:
        named = tuple(sorted(targets or ()))
        return LabelScope(targets=named, unheld={ns: ("team#1:everyone",) for ns in named})

    monkeypatch.setattr(item_links_read.label_scope, "scope", narrowed)

    graph = await world.get(ISSUE, authority="all")

    assert [n["title"] for n in graph["nodes"] if n["address"] == owner] == [SUMMARY]
    assert stored.head_reads == [[(NS, "finding", "k1")]]


async def test_a_record_the_label_scope_hides_drops_its_link(
    world: LinkWorld, stored: Records
) -> None:
    """Fails when a link is served while the version of its record the namespace holds is
    hidden from the reader, even a link whose own row carries no removal entry (one an
    earlier version of the record asserted): the record's read decides."""
    owner = stored.put(NS, "k1", {"item": ISSUE, "summary": SUMMARY})
    lead(world, owner)
    stored.hidden.add((NS, "finding", "k1"))

    graph = await world.get(ISSUE, authority="all")

    assert graph["edges"] == [] and [n["address"] for n in graph["nodes"]] == [ISSUE]
    assert stored.head_reads == [[(NS, "finding", "k1")]]


async def test_records_that_cannot_be_read_drop_their_links_and_say_so(
    world: LinkWorld, stored: Records
) -> None:
    """Fails when a links read whose finding records cannot be read serves their links, or
    answers without naming `knowledge: finding_records_unread` in `degraded`."""
    owner = stored.put(NS, "k1", {"item": ISSUE, "summary": SUMMARY})
    lead(world, owner)
    stored.fail = True

    with degradations.scoped():
        graph = await world.get(ISSUE, authority="all")
        notes = degradations.current()

    assert graph["edges"] == [] and [n["address"] for n in graph["nodes"]] == [ISSUE]
    assert "knowledge: finding_records_unread (ConnectionError)" in notes, notes


async def test_a_retired_record_drops_its_link(world: LinkWorld, stored: Records) -> None:
    owner = finding_address(NS, "finding", "k1")
    lead(world, owner)

    graph = await world.get(ISSUE, authority="all")

    assert graph["edges"] == []


async def test_a_deleted_item_still_reads_gone_beside_a_record_end(
    world: LinkWorld, stored: Records
) -> None:
    owner = stored.put(NS, "k1", {"item": ISSUE, "summary": SUMMARY})
    world.doc(ISSUE, title="Issue 2", deleted=True)
    plan = await world.prepare(ORG, [NS])
    scope = LinkScope(ORG, (NS,), 0, plan, (), _labels(), StrongOnly(frozenset()))
    ends = {a: EndRef(key(ORG, a), a, ((NS, owner),), NS) for a in (ISSUE, owner)}

    resolved, readable = await item_links_read.resolve(scope, ends, [(NS, owner)])

    issue, record = resolved[ISSUE], resolved[owner]
    assert (issue.state, record.state, record.kind) == ("gone", "live", "record")
    assert readable == {(NS, owner): None}


def _labels() -> LabelScope:
    return LabelScope(targets=(NS,))
