"""`namespace.export_ontology` over a fake store and repository view: every row of the
namespace read in the list's statement, code refs in display form for the repositories the
caller reads and counted for the others, a row this build cannot read named and left out,
the seed's fields in a comment above each follow, each term's meta with the digest the
list serves, and a refusal when a ref would be left out while its access was not checked."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
import yaml

from server.core.errors import BackendUnavailableError
from server.identity.api.models_ontology_files import NamespaceExportOntologyInput
from server.identity.app import namespace_ontology as onto
from server.identity.app import ontology_files
from server.identity.app.namespace_ontology import RefView, entry_sha256
from server.identity.domain import ontology_hash
from tests.unit._ontology_rows import stored_row

READ, HIDDEN = "aaaaaaaaaa", "bbbbbbbbbb"
CHANGED = datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC)
CUSTOMER = stored_row(
    "entity_type",
    "customer",
    description="A paying account.",
    code_refs=[f"{READ}:models/customer.py#Customer", f"{HIDDEN}:secret.py"],
    created_by="ann@example.com",
    updated_at=CHANGED,
    source="file:acme/billing:ontology.yaml@3f2a9c1e0b7d",
)
CAUSED_BY = stored_row(
    "relation_verb", "caused_by", "accepted", created_by="bob@example.com", updated_at=CHANGED
)
LATER = stored_row("metric", "revenue", updated_at=CHANGED)


@pytest.fixture
def read(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The statements the export sends, each by its filters."""
    sent: list[dict[str, Any]] = []

    async def read_entries(
        org: str, namespace: str, *, kind: str | None, status: str | None, with_org: bool
    ) -> list[dict[str, Any]]:
        sent.append(
            {
                "org": org,
                "namespace": namespace,
                "kind": kind,
                "status": status,
                "org_too": with_org,
            }
        )
        return [CUSTOMER, CAUSED_BY, LATER]

    async def ref_view(org: str, refs: Sequence[str], *, admin: bool = False) -> RefView:
        assert sorted(refs) == sorted(CUSTOMER["code_refs"])
        return RefView(frozenset({READ}), {READ: "acme/billing", HIDDEN: "acme/secret"})

    monkeypatch.setattr(onto.store, "read_entries", read_entries)
    monkeypatch.setattr(ontology_files, "ref_view", ref_view)
    return sent


async def test_an_export_reads_every_row_and_leaves_out_what_the_caller_cannot_read(
    read: list[dict[str, Any]],
) -> None:
    out = await ontology_files.handle_namespace_export_ontology(
        NamespaceExportOntologyInput(org="acme", namespace="billing")
    )
    assert read == [
        {"org": "acme", "namespace": "billing", "kind": None, "status": None, "org_too": True}
    ]
    assert (out.format, out.terms) == ("yaml", 2)
    assert (out.partial.code_refs_hidden, out.partial.unreadable) == (1, ["metric/revenue"])
    assert "acme/secret" not in out.document and "secret.py" not in out.document
    assert out.document == (
        "format: loom-ontology/1\n"
        "scope: {org: acme, namespace: billing}\n"
        "terms:\n"
        "  # 1 code ref in a repository you cannot read is left out\n"
        "  - kind: entity_type\n"
        "    name: customer\n"
        "    description: A paying account.\n"
        "    code_refs: [acme/billing:models/customer.py#Customer]\n"
        '  # seed at export: description "The item or entity happened because of the other '
        'one."; inverse causes\n'
        "  - kind: relation_verb\n"
        "    name: caused_by\n"
        "    follow: seed\n"
        "    memory_facts: true\n"
    )


async def test_meta_carries_the_lists_digest_and_json_has_no_comment(
    read: list[dict[str, Any]],
) -> None:
    out = await ontology_files.handle_namespace_export_ontology(
        NamespaceExportOntologyInput(org="acme", namespace="billing", format="json", with_meta=True)
    )
    assert out.format == "json"
    terms = json.loads(out.document)["terms"]
    assert terms == yaml.safe_load(out.document)["terms"]
    assert [t["meta"] for t in terms] == [
        {
            "sha256": entry_sha256(CUSTOMER, [f"{READ}:models/customer.py#Customer"]),
            "updated_at": "2026-05-01T12:00:00.000Z",
            "changed_by": "ann@example.com",
            "source": "file:acme/billing:ontology.yaml@3f2a9c1e0b7d",
        },
        {
            "sha256": entry_sha256(CAUSED_BY, []),
            "updated_at": "2026-05-01T12:00:00.000Z",
            "changed_by": "bob@example.com",
            "source": "",
        },
    ]


async def test_an_export_without_meta_hashes_no_term(
    read: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    hashed: list[object] = []
    monkeypatch.setattr(ontology_hash, "term_sha256", hashed.append)
    out = await ontology_files.handle_namespace_export_ontology(
        NamespaceExportOntologyInput(org="acme", namespace="billing", format="json")
    )
    assert hashed == []
    assert [t.get("meta") for t in json.loads(out.document)["terms"]] == [None, None]


def _view_is(monkeypatch: pytest.MonkeyPatch, view: RefView) -> None:
    async def ref_view(org: str, refs: Sequence[str], *, admin: bool = False) -> RefView:
        return view

    monkeypatch.setattr(ontology_files, "ref_view", ref_view)


@pytest.mark.parametrize(
    "view",
    [
        RefView(unread=True),
        RefView(frozenset({READ}), {READ: "acme/billing", HIDDEN: "acme/secret"}, unread=True),
    ],
    ids=["registry-unread", "grant-unverified"],
)
async def test_an_export_that_would_leave_out_a_ref_it_could_not_check_writes_no_file(
    read: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, view: RefView
) -> None:
    _view_is(monkeypatch, view)
    with pytest.raises(BackendUnavailableError) as refused:
        await ontology_files.handle_namespace_export_ontology(
            NamespaceExportOntologyInput(org="acme", namespace="billing")
        )
    assert (refused.value.status_code, refused.value.extra["reason"]) == (
        503,
        "ref_access_unread",
    )
    assert refused.value.message == (
        "Not exported: whether you can read the repositories of some code refs could not be "
        "checked; try again."
    )


async def test_an_unchecked_grant_that_leaves_out_no_ref_still_exports(
    read: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    names = {READ: "acme/billing", HIDDEN: "acme/secret"}
    _view_is(monkeypatch, RefView(frozenset(names), names, unread=True))
    out = await ontology_files.handle_namespace_export_ontology(
        NamespaceExportOntologyInput(org="acme", namespace="billing")
    )
    assert (out.terms, out.partial.code_refs_hidden) == (2, 0)
    assert "acme/secret:secret.py" in out.document
