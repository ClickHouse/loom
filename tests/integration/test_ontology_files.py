"""namespace.export_ontology over HTTP against the real table: a viewer exports the
namespace's own terms and the seed relations it follows, copies or hides as one
`loom-ontology/1` document, YAML and JSON read back as one tree, each term's meta digest is
the list's `sha256`, and a second export writes the same bytes."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import yaml

from tests.integration._payloads import _post
from tests.integration._resources import unique_org

EXPORT = "namespace.export_ontology"


class _Namespace:
    def __init__(self, url: str, mint: Any) -> None:
        tag = uuid.uuid4().hex[:8]
        self.url, self.org, self.ns = url, unique_org("ontology-files"), f"files-{tag}"
        self.admin = mint(org=self.org, namespaces=[self.ns], roles=["admin"], subject=f"ada-{tag}")
        self.viewer = mint(
            org=self.org, namespaces=[self.ns], roles=["viewer"], subject=f"vic-{tag}"
        )

    def ask(self, op: str, token: str, **body: Any) -> httpx.Response:
        return _post(self.url, token, op, {"org": self.org, "namespace": self.ns, **body})

    def ok(self, op: str, token: str | None = None, **body: Any) -> dict[str, Any]:
        r = self.ask(op, token or self.admin, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()


def test_a_viewer_exports_the_terms_the_namespace_sets_with_the_lists_digests(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token)
    register = "namespace.register_ontology"
    space.ok(
        register,
        kind="entity_type",
        name="customer",
        description="A paying account, billed monthly.",
        usage_notes="Amounts are in cents.\nExcludes test accounts (is_test).",
        aliases=["client", "buyer"],
    )
    space.ok(register, kind="entity_type", name="lead", status="pending")
    space.ok(register, kind="relation_verb", name="fixes", inverse="resolved_by")
    inherited = "namespace.set_inherited_ontology"
    space.ok(inherited, kind="relation_verb", name="blocks", action="hide")
    space.ok(inherited, kind="relation_verb", name="caused_by", action="use_for_memory_facts")

    out = space.ok(EXPORT, space.viewer)
    assert (out["format"], out["terms"]) == ("yaml", 5)
    assert out["partial"] == {"code_refs_hidden": 0, "unreadable": []}
    document = out["document"]
    assert document.startswith(
        f"format: loom-ontology/1\nscope: {{org: {space.org}, namespace: {space.ns}}}\n"
    )
    assert "  # seed at export: description " in document
    terms = {t["name"]: t for t in yaml.safe_load(document)["terms"]}
    assert terms == {
        "customer": {
            "kind": "entity_type",
            "name": "customer",
            "aliases": ["buyer", "client"],
            "description": "A paying account, billed monthly.",
            "usage_notes": "Amounts are in cents.\nExcludes test accounts (is_test).",
        },
        "lead": {"kind": "entity_type", "name": "lead", "status": "pending"},
        "blocks": {"kind": "relation_verb", "name": "blocks", "hide": "seed"},
        "caused_by": {
            "kind": "relation_verb",
            "name": "caused_by",
            "follow": "seed",
            "memory_facts": True,
        },
        # A copy holds every relation field: those sent, and the seed's it copied.
        "fixes": {
            "kind": "relation_verb",
            "name": "fixes",
            "copy_of": "seed",
            "inverse": "resolved_by",
            "from_types": ["item"],
            "to_types": ["item"],
        },
    }
    assert space.ok(EXPORT, space.viewer)["document"] == document

    exported = space.ok(EXPORT, space.viewer, format="json", with_meta=True)
    tree = json.loads(exported["document"])
    assert [{k: v for k, v in t.items() if k != "meta"} for t in tree["terms"]] == list(
        yaml.safe_load(document)["terms"]
    )
    digests = {
        (e["kind"], e["name"]): e["sha256"]
        for status in ("accepted", "pending", "tombstoned")
        for e in space.ok("namespace.list_ontology", space.viewer, status=status)["entries"]
    }
    for term in tree["terms"]:
        meta = term["meta"]
        assert meta["sha256"] == digests[(term["kind"], term["name"])], term["name"]
        assert meta["updated_at"].endswith("Z") and meta["changed_by"]


def test_a_token_without_the_namespace_cannot_export_it(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token)
    other = mint_test_token(org=space.org, namespaces=["elsewhere"], roles=["admin"])
    r = space.ask(EXPORT, other)
    assert r.status_code in (403, 404), r.text[:300]
