"""The decision relations against a running server: `namespace.list_ontology` lists
`decided_in`, `supersedes`, `restates` and `revises` as reserved seed entries with their
inverses; a registration that gives one relation fields, a source profile rule, and a
record schema's `link` that name one are refused `relation_reserved` with the field at
fault, while a `link` on the decision schema is refused `invalid_link` first; and a read
may name one, answering no link, since only decision lineage writes them.

A defect these fail on: a reserved entry the list leaves out, or serves without its
inverse or its flag; a writer that stores a decision relation from a request; a refusal
on the read side, which would break every reader that lists a document's decisions.

Skips without LOOM_BASE_URL; the source profile case also needs the server's ClickHouse
(LOOM_CH_*), where its source is seeded."""

from __future__ import annotations

import uuid
from typing import Any

import httpx

from tests.integration._payloads import _post
from tests.integration._resources import past_rate_limit_sync, unique_org
from tests.integration._sources import seed_source

DECISION_RELATIONS = {
    "decided_in": "decided_from",
    "supersedes": "superseded_by",
    "restates": "restated_by",
    "revises": "revised_by",
}
FIELDS = [
    {"name": "item", "type": "string", "required": True, "identity": True},
    {"name": "summary", "type": "string", "required": True},
]
TEXT_END = "use another relation, registered under a name of your own"


class _Namespace:
    def __init__(self, url: str, mint: Any, prefix: str) -> None:
        tag = uuid.uuid4().hex[:8]
        self.url, self.org, self.ns = url, unique_org(prefix), f"dec-{tag}"
        self.admin = mint(org=self.org, namespaces=[self.ns], roles=["admin"], subject=f"ada-{tag}")

    def ask(self, op: str, **body: Any) -> httpx.Response:
        payload = {"org": self.org, "namespace": self.ns, **body}
        return past_rate_limit_sync(lambda: _post(self.url, self.admin, op, payload))

    def ok(self, op: str, **body: Any) -> dict[str, Any]:
        r = self.ask(op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    def refused(self, op: str, **body: Any) -> dict[str, Any]:
        r = self.ask(op, **body)
        assert r.status_code == 422, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json()["detail"])


def test_the_list_serves_the_decision_relations_as_reserved_and_the_register_refuses_them(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token, "decision-relations")
    entries = space.ok("namespace.list_ontology", kind="relation_verb")["entries"]
    listed = {e["name"]: e for e in entries}
    assert {
        name: (listed[name]["inverse"], listed[name]["origin"], listed[name]["reserved"])
        for name in DECISION_RELATIONS
    } == {name: (inverse, "seed", True) for name, inverse in DECISION_RELATIONS.items()}
    assert not any(listed[name]["shadowed"] for name in DECISION_RELATIONS)
    assert listed["fixes"]["reserved"] is False

    detail = space.refused(
        "namespace.register_ontology",
        kind="relation_verb",
        name="decided_in",
        inverse="decided_by",
    )
    assert (detail["reason"], detail["field"]) == ("relation_reserved", "name")
    assert detail["message"].startswith("Not registered: decided_in is a decision relation")
    entries = space.ok("namespace.list_ontology", kind="relation_verb", origin="namespace")[
        "entries"
    ]
    assert [e["name"] for e in entries] == []


def test_a_profile_rule_naming_a_decision_relation_is_refused_at_its_field(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token, "decision-profile")
    seed_source(ch_client, space.org, space.ns, "tickets")
    rule = {
        "id": "replaces",
        "field": "replaces",
        "relation": "supersedes",
        "template": "https://tracker.example.com/acme/{value}",
    }
    detail = space.refused("knowledge.source.update", name="tickets", profile={"links": [rule]})
    assert (detail["reason"], detail["field"]) == ("relation_reserved", "profile.links[0].relation")
    assert detail["message"].rstrip(".").endswith(TEXT_END)


def test_a_schema_link_by_a_decision_relation_is_refused(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token, "decision-schema")
    link = {"relation": "revises", "address_field": "item", "title_field": "summary"}
    # The decision schema is a built-in record kind: its link is refused whatever it names.
    detail = space.refused("memory_schema.register", name="decision", fields=FIELDS, link=link)
    assert (detail["reason"], detail["field"]) == ("invalid_link", "link")
    detail = space.refused("memory_schema.register", name="finding", fields=FIELDS, link=link)
    assert (detail["reason"], detail["field"]) == ("relation_reserved", "link.relation")
    assert detail["message"].rstrip(".").endswith(TEXT_END)
    assert "finding" not in {s["name"] for s in space.ok("memory_schema.list")["schemas"]}


def test_a_read_may_name_a_decision_relation_and_finds_no_link(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token, "decision-read")
    uri = "https://docs.example.com/acme/plan"
    space.ok("knowledge.upsert", source_uri=uri, content="# Plan\n\nShip the export.\n")
    got = space.ok("knowledge.get", source_uri=uri, links={"relations": ["decided_in"]})
    # The links were read: the graph holds the item itself, and no edge.
    graph = got["graph"]
    assert [(n["address"], n["hop"]) for n in graph["nodes"]] == [(uri, 0)]
    assert graph["edges"] == []
