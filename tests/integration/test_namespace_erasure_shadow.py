"""A namespace erasure deletes the rows of its derived namespace (`<namespace>~derived`),
the label sets of that shadow, the namespace's label removals and label settings, and
records the namespace's new incarnation; another namespace's keep theirs
(docs/architecture/labels.md).

Seeds the shadow's rows and the label state straight to ClickHouse, so the case tests the
erasure alone, whatever a labelled write needs first (a run that read the label's
namespaces, a fleet at the label migration). Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.integration.test_copy_rules_stored import ok


def _insert(ch_client: Any, table: str, rows: list[dict[str, Any]]) -> None:
    ch_client.insert(table, [list(r.values()) for r in rows], column_names=list(rows[0]))


def _count(ch_client: Any, table: str, org: str, namespace: str) -> int:
    rows = ch_client.query(
        f"SELECT count() FROM {table} FINAL WHERE org = {{org:String}} "
        "AND namespace = {ns:String}",
        parameters={"org": org, "ns": namespace},
    ).result_rows
    return int(rows[0][0])


def _seed(ch_client: Any, org: str, namespace: str, tag: str) -> None:
    """One derived row and one label set in the namespace's shadow, and one removal
    entry and the label settings of the namespace itself."""
    shadow = f"{namespace}~derived"
    now = datetime.now(UTC).replace(tzinfo=None)
    _insert(
        ch_client,
        "loom.decision_sources",
        [
            {
                "org": org,
                "namespace": shadow,
                "agent": "a",
                "memory_key": "decision",
                "doc_namespace": namespace,
                "source_uri": "https://example.com/notes",
                "memory_id": uuid.uuid4(),
                "origin": "mined",
                "item_type": "document",
                "item_time": now,
                "state": "linked",
                "version": 1,
                "said_at": now,
            }
        ],
    )
    entry = f"team-{tag}#0"
    _insert(
        ch_client,
        "loom.label_sets",
        [{"org": org, "namespace": shadow, "label_set_id": 7, "input_namespaces": [entry]}],
    )
    _insert(
        ch_client,
        "loom.label_removals",
        [
            {
                "org": org,
                "namespace": namespace,
                "removed_namespace": f"team-{tag}",
                "incarnation": 0,
                "rule": "copy",
            }
        ],
    )
    _insert(
        ch_client,
        "loom.namespace_label_settings",
        [{"org": org, "namespace": namespace, "working_for": ["bot:helper"], "set_by": "it"}],
    )


@pytest.mark.slow
def test_a_namespace_erasure_deletes_its_shadow_and_label_state(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org, tag = unique_org("erase-shadow"), uuid.uuid4().hex[:6]
    erased, kept = f"erased-{tag}", f"kept-{tag}"
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    for namespace in (erased, kept):
        body = {"org": org, "namespace": namespace, "agent": "a", "memory_key": "k"}
        ok(control_plane_url, admin, "memory.set", {**body, "value": "v"})
        _seed(ch_client, org, namespace, tag)

    def state(namespace: str) -> dict[str, int]:
        shadow = f"{namespace}~derived"
        return {
            "derived rows": _count(ch_client, "loom.decision_sources", org, shadow),
            "label sets": _count(ch_client, "loom.label_sets", org, shadow),
            "removals": _count(ch_client, "loom.label_removals", org, namespace),
            "settings": _count(ch_client, "loom.namespace_label_settings", org, namespace),
        }

    seeded = {"derived rows": 1, "label sets": 1, "removals": 1, "settings": 1}
    assert state(erased) == seeded and state(kept) == seeded
    request = {"scope_type": "namespace", "scope_value": erased, "requester": "sa:ops"}
    result = ok(control_plane_url, admin, "erasure.request", {"org": org, **request})
    assert result["status"] == "completed", result

    assert state(erased) == dict.fromkeys(seeded, 0)
    assert state(kept) == seeded
    incarnations = ch_client.query(
        "SELECT namespace, incarnation FROM loom.namespace_incarnations FINAL "
        "WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    assert [ns for ns, _ in incarnations] == [erased], incarnations
    assert incarnations[0][1] > 0, incarnations
