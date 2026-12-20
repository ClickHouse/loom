"""`knowledge.source.held` end to end, in this process on a server that requires a token:
a source under the `hold` policy syncs two documents that each hold a credential-shaped
value. The admin lists both, releases one, which is then embedded and searchable and stays
released when the source syncs it again, and purges the other, which leaves its mask, an
empty sealed value, no row below the rewrite and the audit rows. Another org's admin naming
the item id is answered as for an unknown id.

The credential-shaped values are joined from parts while a test runs.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.integration import _in_process
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source
from tests.integration.test_knowledge_sources import FOLDER

KEY_A = "AKIA" + "Q7" * 8
KEY_B = "AKIA" + "R8" * 8
HELD = "/v1/knowledge.source.held"
SOURCE = "notes"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """The real operations, gates and handlers on a server that requires a token, in this
    process, every replica current."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from fastapi import FastAPI

    from server.auth import machines, revocation
    from server.auth.context import set_current_auth
    from server.settings import settings
    from server.transport import http as http_transport

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(machines, "fleet_state", every_replica_current)
    async with _in_process.stores():
        await revocation.refresh()
        app = FastAPI()
        http_transport.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    set_current_auth(None)


def _drive(files: dict[str, str], modified: str) -> httpx.AsyncClient:
    """A shared folder of native documents, file id -> text, each modified at `modified`."""

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            listed = [
                {
                    "id": file_id,
                    "name": f"Page {n}",
                    "mimeType": "application/vnd.google-apps.document",
                    "modifiedTime": modified,
                    "webViewLink": f"https://docs.example.com/document/d/{file_id}/edit",
                }
                for n, file_id in enumerate(files, start=1)
            ]
            return httpx.Response(200, json={"files": listed})
        file_id = path.split("/")[-2] if path.endswith("/export") else ""
        if file_id in files:
            return httpx.Response(200, text=files[file_id])
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(answer))


class Place:
    """One org's namespace with a `hold` source, its admin's calls, and its documents."""

    def __init__(self, client: httpx.AsyncClient, mint: Callable[..., str], tag: str) -> None:
        self.client = client
        self.org, self.ns = unique_org(f"held-{tag}"), f"held-{uuid.uuid4().hex[:8]}"
        token = mint(
            org=self.org, namespaces=[self.ns], roles=["admin"], subject=f"admin-{tag}@example.com"
        )
        self.headers = {"Authorization": f"Bearer {token}"}

    async def post(self, path: str, body: dict[str, Any]) -> httpx.Response:
        sent = {"org": self.org, "namespace": self.ns, **body}
        return await self.client.post(path, json=sent, headers=self.headers, timeout=60.0)

    async def held(self, **body: Any) -> httpx.Response:
        return await self.post(HELD, {"name": SOURCE, **body})

    async def hold_source(self, ch_client: Any) -> None:
        from server.core.secrets_at_rest import seal

        key = '{"type": "service_account", "client_email": "a@b", "private_key": "k"}'
        seed_source(
            ch_client,
            self.org,
            self.ns,
            SOURCE,
            credential=seal("knowledge_sources.credential", key),
        )
        r = await self.post(
            "/v1/knowledge.source.update", {"name": SOURCE, "secret_policy": "hold"}
        )
        assert r.status_code == 200, r.text

    async def sync(self, monkeypatch: pytest.MonkeyPatch, files: dict[str, str], at: str) -> None:
        from server.clients import gdrive
        from server.embedding import embedder
        from server.knowledge.app.source_sync import run_sync

        client = _drive(files, at)

        async def _token(account: Any) -> str:
            return "tok"

        monkeypatch.setattr(gdrive, "access_token", _token)
        monkeypatch.setattr(gdrive, "get_client", lambda: client)
        embedder.reset()
        try:
            result = await run_sync(org=self.org, namespace=self.ns, only=SOURCE)
        finally:
            await client.aclose()
        assert not result.errors, result.errors


def _uri(file_id: str) -> str:
    return f"https://docs.example.com/document/d/{file_id}/edit"


def _held_row(ch_client: Any, p: Place, uri: str) -> tuple[Any, ...]:
    (found,) = ch_client.query(
        "SELECT state, sealed_span, preview FROM loom.knowledge_held_items FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters={"org": p.org, "ns": p.ns, "uri": uri},
    ).result_rows
    return tuple(found)


@pytest.mark.asyncio
async def test_a_release_is_searchable_and_a_purge_leaves_nothing_below_its_rewrite(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.store import document_purge

    p = Place(served, mint_test_token, "a")
    await p.hold_source(ch_client)
    word = f"zyx{uuid.uuid4().hex[:10]}"
    a, b = f"1{uuid.uuid4().hex}", f"1{uuid.uuid4().hex}"
    files = {
        a: f"# The {word} page\n\nThe {word} key is {KEY_A} for now.\n",
        b: f"# The board page\n\nThe board key is {KEY_B} for now.\n",
    }
    await p.sync(monkeypatch, files, "2026-01-01T00:00:00.000Z")

    listed = await p.held()
    assert listed.status_code == 200, listed.text
    items = {i["source_uri"]: i for i in listed.json()["items"]}
    assert set(items) == {_uri(a), _uri(b)}
    assert KEY_A not in listed.text and KEY_B not in listed.text
    item_a, item_b = items[_uri(a)]["item_id"], items[_uri(b)]["item_id"]

    # Unconfirmed: described, nothing written.
    asked = await p.held(action="release", item_id=item_a)
    assert asked.status_code == 422 and asked.json()["detail"]["code"] == "CONFIRM_REQUIRED"
    assert _held_row(ch_client, p, _uri(a))[0] == "held"

    released = await p.held(action="release", item_id=item_a, confirm=item_a)
    assert released.status_code == 200, released.text
    assert (released.json()["state"], released.json()["rewritten"]) == ("released", True)
    got = await p.post("/v1/knowledge.get", {"source_uri": _uri(a)})
    assert KEY_A in got.json()["content"]
    chunks = ch_client.query(
        "SELECT embedding_dim, hidden FROM loom.chunks WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_uri = {uri:String} AND doc_superseded_at IS NULL "
        "AND position(content, {key:String}) > 0",
        parameters={"org": p.org, "ns": p.ns, "uri": _uri(a), "key": KEY_A},
    ).result_rows
    assert chunks and all(dim > 0 and hidden == 0 for dim, hidden in chunks)
    found = await p.post("/v1/knowledge.search", {"query": f"{word} key", "top_k": 5})
    assert any(h["source_uri"] == _uri(a) for h in found.json()["results"]), found.text

    purged = await p.held(action="purge", item_id=item_b, confirm=item_b)
    assert purged.status_code == 200, purged.text
    revision = purged.json()["revision"]
    assert (purged.json()["state"], purged.json()["rewritten"], revision) == ("purged", True, 2)
    got = await p.post("/v1/knowledge.get", {"source_uri": _uri(b)})
    assert "[secret removed: cloud_key]" in got.json()["content"]
    state, sealed, preview = _held_row(ch_client, p, _uri(b))
    assert (state, sealed, preview) == ("purged", "", "")
    left = await document_purge.residue(p.org, p.ns, [_uri(b)], below_revision={_uri(b): revision})
    assert left == {}
    events = ch_client.query(
        "SELECT event_type, count() FROM loom.audit_log WHERE org = {org:String} "
        "AND namespace = {ns:String} AND event_type IN "
        "('knowledge.source.held', 'knowledge.document.purged') GROUP BY event_type",
        parameters={"org": p.org, "ns": p.ns},
    ).result_rows
    assert dict(events) == {"knowledge.source.held": 2, "knowledge.document.purged": 1}
    listed = await p.held()
    assert listed.json()["items"] == []

    # The next sync keeps the released value as text and masks the purged one: the
    # document purge below the rewrite kept both decisions.
    files[a] += "A later line.\n"
    files[b] += "A later line.\n"
    await p.sync(monkeypatch, files, "2026-02-01T00:00:00.000Z")
    got = await p.post("/v1/knowledge.get", {"source_uri": _uri(a)})
    assert KEY_A in got.json()["content"] and "A later line." in got.json()["content"]
    assert _held_row(ch_client, p, _uri(a))[0] == "released"
    got = await p.post("/v1/knowledge.get", {"source_uri": _uri(b)})
    assert "A later line." in got.json()["content"] and KEY_B not in got.json()["content"]
    assert "[secret removed: cloud_key]" in got.json()["content"]
    assert _held_row(ch_client, p, _uri(b)) == ("purged", "", "")
    assert (await p.held()).json()["items"] == []


@pytest.mark.asyncio
async def test_knowledge_source_held_out_of_reach_answers_as_missing(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another org's admin, with a source of the same name, names this org's held item.
    Fails when the answer differs from the one for an id nobody holds, or acts on the item."""
    p = Place(served, mint_test_token, "home")
    await p.hold_source(ch_client)
    file_id = f"1{uuid.uuid4().hex}"
    await p.sync(
        monkeypatch, {file_id: f"The key is {KEY_A} for now.\n"}, "2026-01-01T00:00:00.000Z"
    )
    (item,) = (await p.held()).json()["items"]

    other = Place(served, mint_test_token, "other")
    await other.hold_source(ch_client)
    theirs = await other.held(action="purge", item_id=item["item_id"], confirm=item["item_id"])
    nobody = await other.held(action="purge", item_id="f" * 24, confirm="f" * 24)
    assert theirs.status_code == nobody.status_code == 404, theirs.text
    assert theirs.json()["detail"]["code"] == "RESOURCE_NOT_FOUND"
    assert (
        theirs.json()["detail"]["message"].replace(item["item_id"], "f" * 24)
        == (nobody.json()["detail"]["message"])
    )
    assert _held_row(ch_client, p, _uri(file_id))[0] == "held"
    # Naming this org's namespace with its own token is refused at the gate.
    foreign = await served.post(
        HELD,
        json={"org": p.org, "namespace": p.ns, "name": SOURCE},
        headers=other.headers,
        timeout=60.0,
    )
    assert foreign.status_code == 403, foreign.text
