"""A `github` source's pull requests through the real operations in this process
(`_in_process.served`, a server that requires a token), over the GitHub API of the unit
tests' fake (`tests.unit.github_issues_fake`), written by a sync turn run here into the
deployment's stores: a reader of the source's namespace finds and reads a pull request,
whose `synced_from.document_id` is its own node id, as an issue's is its entry's; a reader
of another namespace of the org, or a principal of another org, finds, reads and counts
nothing of it; and an update that turns `pulls` on for an installation that does not read
pull requests is refused, naming the permission, and stores and audits nothing.

A defect these fail on: a pull request read across its namespace or its org, a node id a
read does not serve, and a refused update that changes the source or records a change.
Skips without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

import httpx
import pytest

from server.core.secrets_at_rest import seal
from server.knowledge.app.source_sync import run_sync
from server.knowledge.domain.kinds import github
from tests.integration import _in_process
from tests.integration._resources import unique_org
from tests.integration._sources import put_source
from tests.unit.github_issues_fake import READ_ONLY, FakeGitHub, credential, pem

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

NAME = "repos"
REPO = "acme/api"
ITEM = {"type": "repository", "id": REPO, "owner": "acme", "name": "api"}
READS_PULLS = {**READ_ONLY, "pull_requests": "read"}
PULL = github.pull_address(REPO, 7)
ISSUE = github.address(REPO, 5)
_FOUND_NOTHING = (200, 403, 404)


@pytest.fixture(scope="module")
def key() -> tuple[str, Any]:
    return pem()


@pytest.fixture
def hub(key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub(key[1]).install(monkeypatch)
    fake.repo(REPO)
    return fake


def _seed(ch_client: Any, key: str, org: str, ns: str, **item: Any) -> None:
    """A source of the one repository REPO, its item with `item`, as an add stores it."""
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": ns,
            "name": NAME,
            "source_id": str(uuid.uuid4()),
            "kind": "github",
            "config_json": "{}",
            "items_json": json.dumps([ITEM | item], sort_keys=True),
            "credential_enc": seal("knowledge_sources.credential", credential(key)),
            "created_by": "ana",
            "active": True,
        },
    )


async def _post(
    client: httpx.AsyncClient, token: str, op: str, body: dict[str, Any]
) -> httpx.Response:
    return await client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60.0
    )


async def _search(
    client: httpx.AsyncClient, token: str, org: str, ns: str, word: str
) -> httpx.Response:
    body = {"org": org, "namespace": ns, "query": word, "top_k": 10, "search_mode": "lexical"}
    return await _post(client, token, "knowledge.search", body)


async def test_a_pull_request_reaches_its_namespace_alone_with_its_node_id(
    ch_client: Any,
    key: tuple[str, Any],
    hub: FakeGitHub,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a reader of the namespace cannot find the pull request or reads another
    document id than its node id, or when a reader of another namespace or org finds,
    reads or counts it."""
    org, ns = unique_org("github-pulls"), f"gp-{uuid.uuid4().hex[:8]}"
    other_ns = f"gp-other-{uuid.uuid4().hex[:8]}"
    word = f"zqpull{uuid.uuid4().hex[:10]}"
    hub.permissions = dict(READS_PULLS)
    hub.issue(REPO, 5, updated=10, node_id="I_5")
    hub.review(REPO, 7, state="APPROVED", body="Ship it.", minute=12)
    hub.issue(REPO, 7, updated=13, pull_request=True, node_id="I_7", body=f"The {word} streams.")
    _seed(ch_client, key[0], org, ns, pulls=True)
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic")
    tenant_b = mint_test_token(org=org, namespaces=[other_ns], roles=["viewer"], subject="bob")
    other_org = mint_test_token(
        org=f"{org}-other", namespaces=["*"], roles=["admin", "writer"], subject="mallory"
    )
    async with _in_process.served(monkeypatch) as client:
        done = await run_sync(org=org, namespace=ns, only=NAME)
        assert (done.failed, done.changed) == (0, 2), done.errors
        # The positive control: the namespace's reader finds it, so absence elsewhere is
        # not an empty index.
        deadline = time.monotonic() + 30
        while True:
            r = await _search(client, viewer, org, ns, word)
            assert r.status_code == 200, r.text[:300]
            if PULL in {h["source_uri"] for h in r.json()["results"]}:
                break
            assert time.monotonic() < deadline, "the namespace's reader never found it"
            await asyncio.sleep(0.5)
        reads = {}
        for uri in (PULL, ISSUE):
            got = await _post(
                client, viewer, "knowledge.get", {"org": org, "namespace": ns, "source_uri": uri}
            )
            assert got.status_code == 200, got.text[:300]
            reads[uri] = got.json()
        assert "Review (approved):\n\nShip it." in reads[PULL]["content"]
        assert reads[PULL]["synced_from"]["document_id"] == "PR_acme_api_7"
        assert reads[ISSUE]["synced_from"]["document_id"] == "I_5"
        for token, at in ((tenant_b, ns), (tenant_b, other_ns), (other_org, ns)):
            found = await _search(client, token, org, at, word)
            assert found.status_code in _FOUND_NOTHING, found.text[:300]
            assert word not in found.text and PULL not in found.text
            if found.status_code == 200:
                assert found.json()["results"] == []
            address = {"org": org, "namespace": ns, "source_uri": PULL}
            read = await _post(client, token, "knowledge.get", address)
            assert read.status_code in (403, 404), read.text[:300]
            assert word not in read.text


async def test_turning_pulls_on_without_the_permission_is_refused_and_stores_nothing(
    ch_client: Any,
    key: tuple[str, Any],
    hub: FakeGitHub,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an update that turns `pulls` on for an installation without
    `pull_requests: read` is taken, refused without naming the permission and the
    checklist line, or changes the held item or writes an audit row."""
    org, ns = unique_org("github-pulls"), f"gp-{uuid.uuid4().hex[:8]}"
    _seed(ch_client, key[0], org, ns)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ana")
    scope = {"org": org, "namespace": ns}
    async with _in_process.served(monkeypatch) as client:
        sent = {**scope, "name": NAME, "add_items": [ITEM | {"pulls": True}]}
        refused = await _post(client, admin, "knowledge.source.update", sent)
        assert refused.status_code == 422, refused.text[:300]
        detail = refused.json()["detail"]
        assert (detail["code"], detail["reason"], detail["permissions"]) == (
            "CREDENTIAL_REFUSED",
            "permission_refused",
            ["pull_requests:read"],
        )
        assert [(c["name"], c["outcome"]) for c in detail["checks"]][-1] == (
            "permissions",
            "refused",
        )
        listed = await _post(client, admin, "knowledge.source.list", scope)
        assert listed.status_code == 200, listed.text[:300]
        [source] = [s for s in listed.json()["sources"] if s["name"] == NAME]
        assert [i.get("pulls") for i in source["items"]] == [None]
    audited = ch_client.query(
        "SELECT count() FROM loom.audit_log WHERE org = {org:String} "
        "AND startsWith(event_type, 'knowledge.source')",
        parameters={"org": org},
    ).result_rows[0][0]
    assert audited == 0
