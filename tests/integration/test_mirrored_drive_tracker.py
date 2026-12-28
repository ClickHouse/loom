"""Shared Drive and tracker sources read per item, end to end on the deployment's stores.
Each add goes through the real operations in this process (`_in_process.served`), each sync
turn runs here (`source_sync.run_sync`) over a Drive fake with per-file permissions or the
tracker fake of the unit tests with a private team, and each reader reads through the same
operations as a signed-in person whose account has a verified email.

- A Drive source added with `access: "mirrored"` keeps each copy for the readers its file's
  permission list names: a listed reader reads it, a reader of the namespace the list does
  not name reads it as an address never written.
- A file whose readers may all comment keeps its comments; a file with a viewer leaves them
  out for the placeholder, which the viewer reads with no comment text.
- A tracker add with `access: "mirrored"` is refused 422 `capability_missing`, and the
  issues of a private team added with member access are read by the team's members alone.

A defect these fail on: a per-item copy read by a reader its file does not list, a comment
served to a Drive viewer, a tracker source stored per item with no proof that its lists are
kept, and a private team's issue read outside the team.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.integration import _in_process
from tests.integration._eventually import eventually
from tests.integration._resources import mirrored_sources_on, register_rows, unique_org

pytestmark = pytest.mark.asyncio

NS = "designs"
FOLDER = "1AbCdEfGhIjKlMnOp"
# Shared with its editor and a commenter, who may both read its comments; and with its
# editor and a viewer, whom Drive shows no comment.
COMMENTED, VIEWED = "1QrStUvWxYz0123456", "1QrStUvWxYz6543210"
DOC = "application/vnd.google-apps.document"
DRIVE_KEY = '{"type": "service_account", "client_email": "sync@example.com", "private_key": "k"}'
TRACKER_KEY = "lin_api_integration-test-key"
EDITOR, COMMENTER, VIEWER, OUTSIDER = "ann", "bob", "vic", "cy"
MEMBER = "person1"  # the tracker fake's first member of a team


def _email(name: str) -> str:
    return f"{name}@example.com"


def _shared(name: str, role: str) -> dict[str, str]:
    return {"type": "user", "role": role, "emailAddress": _email(name)}


def _link(file_id: str) -> str:
    return f"https://docs.example.com/document/d/{file_id}/edit"


@dataclass
class _Drive:
    """The folder's two documents, each with its permission list and one comment; each
    document's text and its comment name `word`."""

    word: str = field(default_factory=lambda: f"heron{uuid.uuid4().hex[:8]}")
    files: dict[str, list[dict[str, str]]] = field(
        default_factory=lambda: {
            COMMENTED: [_shared(EDITOR, "writer"), _shared(COMMENTER, "commenter")],
            VIEWED: [_shared(EDITOR, "writer"), _shared(VIEWER, "reader")],
        }
    )

    def listed(self, file_id: str) -> dict[str, Any]:
        return {
            "id": file_id,
            "name": f"Plan {file_id[-4:]}",
            "mimeType": DOC,
            "modifiedTime": "2026-03-01T10:00:00.000Z",
            "webViewLink": f"{_link(file_id)}?usp=drivesdk",
            "permissions": self.files[file_id],
        }

    def text(self, file_id: str) -> str:
        return f"# Plan\n\nThe {self.word} plan {file_id[-4:]} ships in May."

    def comment(self) -> str:
        return f"Hold the {self.word} launch until legal signs off."

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            asked = DOC in request.url.params.get("q", "")
            files = [self.listed(f) for f in self.files] if asked else []
            return httpx.Response(200, json={"files": files})
        file_id = path.removeprefix("/drive/v3/files/").split("/")[0]
        if file_id not in self.files:
            return httpx.Response(404)
        if path.endswith("/permissions"):
            return httpx.Response(200, json={"permissions": self.files[file_id]})
        if path.endswith("/comments"):
            said = {"author": {"displayName": "Ann Lee"}, "content": self.comment()}
            created = {"createdTime": "2026-03-01T09:00:00.000Z", "replies": []}
            return httpx.Response(200, json={"comments": [said | created]})
        if path.endswith("/export"):
            return httpx.Response(200, text=self.text(file_id))
        return httpx.Response(200, json=self.listed(file_id))


@dataclass
class _Org:
    """An org whose people have verified emails, and the server in this process."""

    client: httpx.AsyncClient
    mint: Any
    org: str = field(default_factory=lambda: unique_org("per-item"))

    def admin(self) -> str:
        return str(self.mint(org=self.org, namespaces=[NS], roles=["admin", "writer"]))

    def person(self, name: str) -> str:
        return str(
            self.mint(
                org=self.org,
                namespaces=[NS],
                roles=["viewer"],
                subject=name,
                is_service_account=False,
                session_id=uuid.uuid4().hex,
                ttl_seconds=1800,
            )
        )

    async def people(self, *names: str) -> None:
        """An account of each of `names`, `<name>@example.com` its verified email."""
        from server.core.ch import get_client

        now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        rows = [
            {
                "org": self.org,
                "namespace": f"person-{name}",
                "owner_email": name,
                "contact_email": _email(name),
                "password_hash": "",
                "description": "",
                "active": True,
                "visibility": "private",
                "created_at": now,
                "updated_at": now,
            }
            for name in names
        ]
        await register_rows(get_client(), rows)

    async def post(self, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
        return await self.client.post(
            f"/v1/{op}",
            json={"org": self.org, "namespace": NS, **body},
            headers={"Authorization": f"Bearer {token}", "X-Loom-Session-Protection": "v1"},
            timeout=60.0,
        )

    async def read(self, token: str, uri: str) -> dict[str, Any]:
        """`knowledge.get` of the address a reader of the namespace names."""
        r = await self.post(token, "knowledge.get", {"source_uri": uri})
        assert r.status_code == 200, r.text[:300]
        return dict(r.json())

    async def found(self, token: str, word: str) -> list[str]:
        """The addresses a search of the namespace for `word` answers, each once: a copy's
        text and its comments are passages of their own."""
        body = {"query": word, "top_k": 10, "search_mode": "lexical", "namespace_scope": "this"}
        r = await self.post(token, "knowledge.search", body)
        assert r.status_code == 200, r.text[:300]
        return sorted({hit["source_uri"] for hit in r.json()["results"]})

    async def sync(self, name: str) -> None:
        from server.knowledge.app.source_sync import run_sync

        done = await run_sync(org=self.org, namespace=NS, only=name)
        assert done.failed == 0, done.errors


@pytest_asyncio.fixture
async def org(monkeypatch: pytest.MonkeyPatch, mint_test_token: Any) -> AsyncIterator[_Org]:
    """The server in this process with mirrored sources on, and a fresh org."""
    async with _in_process.served(monkeypatch) as client:
        mirrored_sources_on(monkeypatch)
        yield _Org(client, mint_test_token)


@pytest_asyncio.fixture
async def drive(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Drive]:
    from server.clients import gdrive

    fake = _Drive()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.answer))

    async def token(account: Any) -> str:
        return "tok"

    monkeypatch.setattr(gdrive, "access_token", token)
    monkeypatch.setattr(gdrive, "get_client", lambda: client)
    try:
        yield fake
    finally:
        await client.aclose()


async def test_a_drive_source_added_per_item_serves_each_copy_to_its_file_s_readers(
    org: _Org, drive: _Drive
) -> None:
    """Fails when a copy reaches a reader of the namespace its file does not list, when a
    listed reader does not read it, when a file whose readers may all comment loses its
    comments, or when a viewer reads a comment Drive does not show them."""
    from server.knowledge.domain.parts import PLACEHOLDER

    await org.people(EDITOR, COMMENTER, VIEWER, OUTSIDER)
    add = {
        "name": "plans",
        "kind": "gdrive",
        "links": [f"https://drive.google.com/drive/folders/{FOLDER}"],
        "include": ["docs"],
        "credential": DRIVE_KEY,
        "access": "mirrored",
        "kind_options": {"include_comments": True},
        "mine_decisions": False,
    }
    added = await org.post(org.admin(), "knowledge.source.add", add)
    assert added.status_code == 200, added.text[:400]
    assert added.json()["access_rule"]["reader_policy"] == "source_permission_checked"
    await org.sync("plans")

    commenter, viewer = org.person(COMMENTER), org.person(VIEWER)
    await eventually(
        lambda: org.found(commenter, drive.word),
        max_wait=30,
        interval=1,
        description="the commenter to find the copy of the file shared with them",
    )
    assert await org.found(commenter, drive.word) == [_link(COMMENTED)]
    kept = await org.read(commenter, _link(COMMENTED))
    assert kept["found"] and drive.comment() in str(kept["content"])
    assert PLACEHOLDER not in str(kept["content"])

    cut = await org.read(viewer, _link(VIEWED))
    assert cut["found"] and drive.text(VIEWED).split("\n")[-1] in str(cut["content"])
    assert PLACEHOLDER in str(cut["content"]) and drive.comment() not in str(cut["content"])
    assert await org.found(viewer, drive.word) == [_link(VIEWED)]

    # A reader of the namespace whom neither file lists finds and reads nothing.
    outsider = org.person(OUTSIDER)
    assert await org.found(outsider, drive.word) == []
    for uri in (_link(COMMENTED), _link(VIEWED)):
        assert (await org.read(outsider, uri))["found"] is False
    editor = org.person(EDITOR)
    assert await org.found(editor, drive.word) == sorted(map(_link, (COMMENTED, VIEWED)))


async def test_a_tracker_source_is_refused_per_item_and_its_private_team_read_by_members(
    org: _Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a tracker add with `access: mirrored` is stored though no release proves
    the tracker's lists, or when an issue of a private team added with member access is
    found by a reader of the namespace outside the team."""
    from server.clients import linear
    from server.knowledge.domain.kinds import linear as kind
    from server.knowledge.store import sources as sources_store
    from tests.unit.linear_fake import ORG_ID, FakeTracker, uid

    tracker = FakeTracker().install(monkeypatch)

    async def _no_pause(seconds: float) -> None:
        return None

    monkeypatch.setattr(linear, "pause", _no_pause)
    word = f"tern{uuid.uuid4().hex[:8]}"
    sec = tracker.team(2, "SEC", visibility="private")
    tracker.issue(1, sec, updated=10, description=f"The {word} key rotates weekly.")
    assert tracker.member(sec, 1) == _email(MEMBER)
    await org.people(MEMBER, OUTSIDER)
    add = {
        "name": "tracker",
        "kind": "linear",
        "items": [{"type": "team", "id": sec}],
        "credential": TRACKER_KEY,
        "mine_decisions": False,
    }
    refused = await org.post(org.admin(), "knowledge.source.add", {**add, "access": "mirrored"})
    assert refused.status_code == 422, refused.text[:300]
    assert refused.json()["detail"]["reason"] == "capability_missing"
    assert await sources_store.latest_source(org.org, NS, "tracker") is None

    members = {**add, "kind_options": {"private_teams": {"access": "members"}}}
    added = await org.post(org.admin(), "knowledge.source.add", members)
    assert added.status_code == 200, added.text[:400]
    await org.sync("tracker")

    issue = kind.address(ORG_ID, "issue", uid(1))
    member = org.person(MEMBER)
    await eventually(
        lambda: org.found(member, word),
        max_wait=30,
        interval=1,
        description="the team's member to find its issue",
    )
    assert await org.found(member, word) == [issue]
    assert await org.found(org.person(OUTSIDER), word) == []
