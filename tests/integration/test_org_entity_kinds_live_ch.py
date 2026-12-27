"""The reads that find where an entity kind's records live, over the real table: a
namespace's follow of an org type with a spec of its own names the kind there, and a follow
of a type the org retired or holds pending names it nowhere, as the namespace's snapshot
reads it (`entity_kind`)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.core.ch import get_client
from server.core.datetimes import naive_utc_now_ms
from server.identity.domain.ontology_layers import ORG_LAYER
from server.identity.store import ontology as store
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

PERSON = json.dumps({"key_pattern": "E-[0-9]+", "person": True})


def _row(org: str, namespace: str, name: str, status: str, spec: str = "") -> dict[str, Any]:
    at = naive_utc_now_ms()
    # Every column starts empty, so a String column added later needs no edit here; the
    # columns of other types, and those the term sets, are named.
    return dict.fromkeys(store.ROW_COLUMNS, "") | {
        "org": org,
        "namespace": namespace,
        "kind": "entity_type",
        "name": name,
        "status": status,
        "created_at": at,
        "updated_at": at,
        "from_types": [],
        "to_types": [],
        "attributes": "[]",
        "aliases": [],
        "code_refs": [],
        "transitive": 0,
        "ever_accepted": 1,
        "entity_spec": spec,
    }


async def test_only_a_follow_of_a_live_org_type_names_its_kind_where_it_is_stored() -> None:
    await get_client().connect()
    org = unique_org("orgkinds")
    await store.insert_entries(
        [
            _row(org, ORG_LAYER, "employee", "accepted"),
            _row(org, ORG_LAYER, "contractor", "tombstoned"),
            _row(org, ORG_LAYER, "intern", "pending"),
            _row(org, "billing", "employee", "follows", PERSON),
            _row(org, "billing", "contractor", "follows", PERSON),
            _row(org, "billing", "intern", "follows", PERSON),
            _row(org, "payments", "contractor", "accepted", PERSON),
        ]
    )
    found = {
        kind: await store.entity_kind_namespaces(org, kind, limit=10)
        for kind in ("employee", "contractor", "intern")
    }
    # payments keeps contractor as its own type; billing's follow of it applies nowhere
    assert found == {"employee": ["billing"], "contractor": ["payments"], "intern": []}
    people = await store.person_kind_specs(org, limit=10)
    assert [(ns, kind) for ns, kind, _ in people] == [
        ("billing", "employee"),
        ("payments", "contractor"),
    ]
    assert await store.next_entity_namespace(org, "", ()) == (org, "billing")
    assert await store.next_entity_namespace(org, "billing", ()) == (org, "payments")


async def test_a_namespace_holding_only_follows_of_retired_types_is_walked_past() -> None:
    await get_client().connect()
    org = unique_org("orgkinds")
    await store.insert_entries(
        [
            _row(org, ORG_LAYER, "contractor", "tombstoned"),
            _row(org, "billing", "contractor", "follows", PERSON),
        ]
    )
    assert await store.entity_kind_namespaces(org, "contractor", limit=10) == []
    assert await store.person_kind_specs(org, limit=10) == []
    found = await store.next_entity_namespace(org, "", ())
    assert found is None or found[0] != org
