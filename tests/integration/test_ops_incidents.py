"""ops.incidents over the transport against the real store: the caller org's failing
document sources, read from their sync states, and nothing of another org's."""

from __future__ import annotations

import json
from typing import Any

import httpx

from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

NS = "team-incidents"


def _sync_state(ch: Any, org: str, name: str, status: str, synced_at: str) -> None:
    detail = json.dumps({"status": status, "last_synced_at": synced_at}, sort_keys=True)
    ch.insert(
        "loom.code_index_state",
        [[org, NS, f"knowledge_source:{name}", detail]],
        column_names=["org", "namespace", "state_key", "detail"],
    )


def test_the_answer_lists_the_callers_failing_sources_only(
    control_plane_url: str, ch_client: Any
) -> None:
    org, other = unique_org("incidents"), unique_org("incidents")
    for each in (org, other):
        for name in ("decks", "notes", "wiki"):
            seed_source(ch_client, each, NS, name)
    _sync_state(ch_client, org, "decks", "credential_invalid", "2026-01-02T00:00:00+00:00")
    _sync_state(ch_client, org, "wiki", "rate_limited", "2026-01-03T00:00:00+00:00")
    _sync_state(ch_client, org, "notes", "ok", "2026-01-04T00:00:00+00:00")
    _sync_state(ch_client, other, "notes", "failed", "2026-01-05T00:00:00+00:00")

    resp = httpx.post(f"{control_plane_url}/v1/ops.incidents", json={"org": org}, timeout=30.0)

    assert resp.status_code == 200, resp.text
    assert resp.json()["sources"] == {
        "failing": 2,
        "sample": [
            {"namespace": NS, "name": "wiki", "status": "rate_limited"},
            {"namespace": NS, "name": "decks", "status": "credential_invalid"},
        ],
        "read": "read",
    }
