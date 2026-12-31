"""A tracker source of teams end to end: a sync turn run in this process
(`source_sync.run_sync`) over the tracker fake of the unit tests writes a public team's
issue into the deployment's stores, where a reader of the namespace finds it through
`knowledge.search` on the running server, a reader of another namespace or another org
finds nothing, and a private team's issue is stored nowhere and found by no one.

A defect these fail on: a turn that reads a private team's issues, a copy written outside
its source's namespace, and a search that crosses the namespace or the org.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

import httpx
import pytest

from tests.integration import _in_process
from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org
from tests.integration._sources import put_source

NAME = "tracker"
KEY = "lin_api_integration-test-key"
_FOUND_NOTHING = (200, 403, 404)


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=120
    )


def _search(url: str, token: str, org: str, ns: str, word: str) -> httpx.Response:
    body = {"org": org, "namespace": ns, "query": word, "top_k": 10, "search_mode": "lexical"}
    return _post(url, token, "knowledge.search", body)


def _seed(ch_client: Any, org: str, ns: str, items: list[dict[str, Any]]) -> None:
    """A shared tracker source of `items`, as an add stores it: the legacy `kind` empty,
    since the id-list form holds projects alone."""
    from server.core.secrets_at_rest import seal

    put_source(
        ch_client,
        {
            "org": org,
            "namespace": ns,
            "name": NAME,
            "source_id": str(uuid.uuid4()),
            "kind": "",
            "source_kind": "linear",
            "config_json": "{}",
            "items_json": json.dumps(items, sort_keys=True),
            "credential_enc": seal("knowledge_sources.credential", KEY),
            "created_by": "ana",
            "active": True,
            "credential_mode": "shared",
        },
    )


@pytest.mark.asyncio
async def test_a_public_team_s_issue_reaches_its_namespace_alone_and_a_private_one_nobody(
    control_plane_url: str, ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.clients import linear
    from server.knowledge.app.source_sync import run_sync
    from server.knowledge.domain.kinds import linear as kind
    from tests.unit.linear_fake import ORG_ID, FakeTracker, uid

    org, ns = unique_org("lin-teams"), f"lt-{uuid.uuid4().hex[:8]}"
    other_ns = f"lt-other-{uuid.uuid4().hex[:8]}"
    public_word, private_word = (f"zqlin{uuid.uuid4().hex[:10]}" for _ in range(2))
    tracker = FakeTracker().install(monkeypatch)

    async def _no_pause(seconds: float) -> None:
        return None

    monkeypatch.setattr(linear, "pause", _no_pause)
    eng = tracker.team(1, "ENG")
    sec = tracker.team(2, "SEC", visibility="private")
    tracker.issue(1, eng, updated=10, description=f"The {public_word} cache stays warm.")
    tracker.issue(2, sec, updated=11, description=f"The {private_word} key rotates weekly.")
    _seed(ch_client, org, ns, [{"type": "team", "id": eng}, {"type": "team", "id": sec}])

    async with _in_process.stores():
        done = await run_sync(org=org, namespace=ns, only=NAME)
    assert (done.failed, done.changed) == (0, 1), done.errors

    url = control_plane_url
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic")
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ana")

    issue = kind.address(ORG_ID, "issue", uid(1))

    def _viewer_finds() -> bool:
        r = _search(url, viewer, org, ns, public_word)
        return r.status_code == 200 and issue in {h["source_uri"] for h in r.json()["results"]}

    wait_until(_viewer_finds, description="a reader of the namespace to find the public issue")
    # No version of any document of the org holds the private team's issue.
    stored = ch_client.query(
        "SELECT source_uri, content FROM loom.documents WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    assert not any(private_word in repr(row) for row in stored)

    # Tenant B, a reader of another namespace of the org, and a principal of another org.
    tenant_b = mint_test_token(org=org, namespaces=[other_ns], roles=["viewer"], subject="bob")
    other_org = mint_test_token(
        org=f"{org}-other", namespaces=["*"], roles=["admin", "writer"], subject="mallory"
    )
    for token, at in ((tenant_b, ns), (tenant_b, other_ns), (other_org, ns)):
        r = _search(url, token, org, at, public_word)
        assert r.status_code in _FOUND_NOTHING, r.text[:300]
        assert public_word not in r.text, at

    # The private team's issue: no one of the namespace, its admin included, finds it.
    for token in (viewer, admin):
        r = _search(url, token, org, ns, private_word)
        assert r.status_code == 200, r.text[:300]
        assert private_word not in r.text
