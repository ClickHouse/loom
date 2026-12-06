"""A namespace erasure deletes every copy rule stored in the namespace or reading from
it, and no other rule.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.integration.test_copy_rules_stored import ok, person


@pytest.mark.slow
def test_an_erasure_of_either_namespace_deletes_the_rule(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org, tag = unique_org("copy-rule-erasure"), uuid.uuid4().hex[:6]
    erased_team, team, kept_team = f"erased-team-{tag}", f"team-{tag}", f"kept-team-{tag}"
    erased_source, source = f"erased-notes-{tag}", f"notes-{tag}"
    alice = person(org, [erased_team, team, kept_team, erased_source, source], "alice")
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    conditions = {"conditions": {"pinned": True}}

    def save(namespace: str, rule_id: str, from_namespace: str) -> None:
        body = {"rule_id": rule_id, "from_namespace": from_namespace, **conditions}
        ok(
            control_plane_url,
            alice,
            "memory.copy_rule.set",
            {"org": org, "namespace": namespace, **body},
        )

    save(erased_team, "into-erased", source)
    save(team, "from-erased", erased_source)
    save(kept_team, "kept", source)
    # A deleted rule's tombstone leaves with its namespace too.
    save(erased_team, "deleted", source)
    gone = {"org": org, "namespace": erased_team, "rule_id": "deleted"}
    assert ok(control_plane_url, alice, "memory.copy_rule.delete", gone)["deleted"] is True

    def stored() -> set[str]:
        """Every rule id the table holds for the org, tombstones and old versions included."""
        rows = ch_client.query(
            "SELECT DISTINCT rule_id FROM loom.memory_copy_rules WHERE org = {org:String}",
            parameters={"org": org},
        ).result_rows
        return {str(r[0]) for r in rows}

    def erase(namespace: str) -> None:
        request = {"scope_type": "namespace", "scope_value": namespace, "requester": "sa:ops"}
        result = ok(control_plane_url, admin, "erasure.request", {"org": org, **request})
        assert result["status"] == "completed", result

    assert stored() == {"into-erased", "from-erased", "kept", "deleted"}
    erase(erased_team)
    assert stored() == {"from-erased", "kept"}
    erase(erased_source)
    assert stored() == {"kept"}
    kept = {"org": org, "namespace": kept_team}
    listed = ok(control_plane_url, alice, "memory.copy_rule.list", kept)
    assert [r["rule_id"] for r in listed["rules"]] == ["kept"]
    for namespace in (erased_team, team):
        scope = {"org": org, "namespace": namespace}
        assert ok(control_plane_url, alice, "memory.copy_rule.list", scope) == {"rules": []}
