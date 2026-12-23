"""A person erasure by the person's GitHub, Linear and Notion user ids on the real schema:
one namespace holding a code-host source's issue, a tracker source's issue and a wiki
source's page, each built by its kind's own builder and written as its sync writes it
(`native_write.write_native`), each with a passage of the person's and one of another
author's.

Previewed by the three user ids alone (`github:id:<n>`, `linear:<id>`, `notion:<id>`), the
answer lists the three documents, matched by `uid` with the person's one turn each, the
page's under `(unnamed)` since its turns name no speaker, answers each id as supplied, and
leaves no source unchecked. The request built from that
answer (`speaker_request_from_preview`) carries the three ids. Its erasure completes with
no residue, rewrites the three documents, and leaves none of the person's words in any
row of them, earlier revisions included, while the other author's stay. The next sync of
each item, where the person wrote again, stores none of their words, old or new, and
keeps the other author's new ones.

A defect these fail on: a native map whose participants give no `uid:` key the
namespace and document reads match; a user id a block does not answer, which the request
built from the answer then leaves out; a page whose turns name no speaker, which the
confirmation reads as left out; a native document the rewrite skips, or an earlier
revision left holding the person's words; a keep-out entry a native write passes.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import httpx
from loom.erasure import speaker_request_from_preview

from server.erasure.domain.speaker_match import UNNAMED
from server.knowledge.app import native_write
from server.knowledge.app.source_sync_notion import page_item
from server.knowledge.domain import convert
from server.knowledge.domain.kinds import github, linear, notion
from server.knowledge.domain.kinds.base import NativeDocument
from server.knowledge.domain.kinds.issues import IgnoreLists, compose_issue
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import unique_org

ANA, BEN = "ana", "ben"
# Each person's account: a GitHub login and user id, and the user id the tracker and the
# wiki answer, a lower-case UUID.
_GITHUB = {ANA: ("ana-ruiz", 4101), BEN: ("ben-ortiz", 4102)}
_UIDS = {ANA: "a0000001-aaaa-4aaa-8aaa-000000000001", BEN: "b0000002-bbbb-4bbb-8bbb-000000000002"}
_NAMES = {ANA: "Ana Ruiz", BEN: "Ben Ortiz"}
ANA_IDS = [f"github:id:{_GITHUB[ANA][1]}", f"linear:{_UIDS[ANA]}", f"notion:{_UIDS[ANA]}"]
REPO = "acme/api"
TRACKER_ORG = "9a8b7c6d-0000-4000-8000-000000000000"
# What each person writes in each kind's item, first, and again after the erasure.
SAID = {
    ANA: {
        "github": "The export drops the last rows of each page.",
        "linear": "Uploads should retry with backoff before failing.",
        "notion": "The importer moves to the new queue next sprint.",
    },
    BEN: {
        "github": "Seen on staging too, on every run.",
        "linear": "Backoff caps at one minute between tries.",
        "notion": "The cache is stale after each deploy.",
    },
}
AGAIN = {
    ANA: {
        "github": "Still dropping rows on the nightly export.",
        "linear": "The retry budget should be configurable.",
        "notion": "The importer keeps its old queue as a fallback.",
    },
    BEN: {
        "github": "Fixed by the paging change, closing soon.",
        "linear": "A configurable budget sounds right to me.",
        "notion": "The cache now refreshes on every deploy.",
    },
}
_ROWS = (
    "SELECT content FROM loom.documents"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_HEAD = (
    "SELECT content FROM loom.documents FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
Lines = Sequence[tuple[str, str]]


def _stamp(minute: int) -> str:
    return f"2026-01-01T{minute // 60:02d}:{minute % 60:02d}:00.000Z"


def _issue_on_github(minute: int, lines: Lines) -> NativeDocument:
    """Issue 7, opened by the first line's author with its text, and each later line a
    comment, changed at `minute`."""
    (opener, body), *answers = lines
    login, user_id = _GITHUB[opener]
    entry = {
        "number": 7,
        "title": "Export drops rows",
        "html_url": f"https://github.com/{REPO}/issues/7",
        "state": "open",
        "user": {"login": login, "id": user_id},
        "body": body,
        "created_at": _stamp(0),
        "updated_at": _stamp(minute),
        "labels": [],
    }
    comments = [
        {
            "author": {"login": _GITHUB[who][0], "databaseId": _GITHUB[who][1]},
            "body": text,
            "createdAt": _stamp(n),
            "url": f"https://github.com/{REPO}/issues/7#issuecomment-{n}",
        }
        for n, (who, text) in enumerate(answers, 1)
    ]
    composed = compose_issue(
        github.record_of(entry, comments, REPO), IgnoreLists(), store_kind="github"
    )
    assert composed is not None
    return github.document(entry, composed, REPO, digest=f"d{minute}")


def _tracker_user(who: str) -> dict[str, Any]:
    return {"id": _UIDS[who], "displayName": _NAMES[who], "app": False}


def _issue_on_tracker(minute: int, lines: Lines) -> NativeDocument:
    """Issue ENG-7, created by the first line's author with its text as the description,
    and each later line a comment, changed at `minute`."""
    (creator, description), *answers = lines
    node: dict[str, Any] = {
        "id": "c0000003-cccc-4ccc-8ccc-000000000003",
        "identifier": "ENG-7",
        "title": "Retry uploads",
        "description": description,
        "priorityLabel": "High",
        "url": "https://tracker.example.com/acme/issue/ENG-7",
        "createdAt": _stamp(0),
        "updatedAt": _stamp(minute),
        "archivedAt": None,
        "trashed": False,
        "team": {
            "id": "d0000004-dddd-4ddd-8ddd-000000000004",
            "key": "ENG",
            "name": "Engineering",
            "visibility": "public",
        },
        "state": {"name": "In Progress", "type": "started"},
        "project": None,
        "creator": _tracker_user(creator),
        "botActor": None,
        "assignee": None,
        "labels": {"nodes": []},
    }
    comments = [
        {
            "id": f"e0000005-eeee-4eee-8eee-{n:012d}",
            "body": text,
            "url": f"https://tracker.example.com/acme/comment/{n}",
            "createdAt": _stamp(n),
            "updatedAt": _stamp(n),
            "archivedAt": None,
            "user": _tracker_user(who),
            "botActor": None,
        }
        for n, (who, text) in enumerate(answers, 1)
    ]
    doc = linear.issue_document(
        TRACKER_ORG, node, comments, revision=_stamp(minute), max_bytes=1 << 20
    )
    assert doc is not None
    return doc


def _page_on_wiki(minute: int, lines: Lines) -> NativeDocument:
    """A page created by the first line's author, each line a paragraph its author
    created, edited last at `minute`."""
    url = "https://pages.example.com/Runbook-11111111"
    page: dict[str, Any] = {
        "object": "page",
        "id": "11111111-1111-4111-8111-111111111111",
        "url": url,
        "created_time": _stamp(0),
        "last_edited_time": _stamp(minute),
        "created_by": {"object": "user", "id": _UIDS[lines[0][0]]},
        "parent": {"type": "workspace", "workspace": True},
        "properties": {"Name": {"id": "title", "type": "title", "title": []}},
    }
    blocks = [
        {
            "id": f"f{n:07d}-ffff-4fff-8fff-000000000000",
            "type": "paragraph",
            "paragraph": {
                "rich_text": [{"type": "text", "plain_text": text, "annotations": {}, "href": None}]
            },
            "created_by": {"object": "user", "id": _UIDS[who]},
            "last_edited_by": {"object": "user", "id": _UIDS[who]},
        }
        for n, (who, text) in enumerate(lines, 1)
    ]
    markdown, spans, _ = convert.page_markdown_spans(blocks)
    return notion.page_document(page_item(page), blocks, markdown, spans, uri=url)


BUILDERS: dict[str, Callable[[int, Lines], NativeDocument]] = {
    "github": _issue_on_github,
    "linear": _issue_on_tracker,
    "notion": _page_on_wiki,
}


def _sources(org: str, ns: str) -> dict[str, KnowledgeSource]:
    """A code-host, a tracker and a wiki source of `ns`. The tracker reads a workspace's
    issues alone, whose authors its maps key by user id."""
    items: dict[str, list[dict[str, Any]]] = {
        "github": [{"type": "repository", "id": 7001, "owner": "acme", "name": "api"}],
        "linear": [{"type": "workspace", "include": ["issues"]}],
        "notion": [{"type": "workspace"}],
    }
    names = {"github": "Issues", "linear": "Tracker", "notion": "Wiki"}
    return {
        kind: KnowledgeSource(
            org=org,
            namespace=ns,
            name=names[kind],
            kind=kind,
            source_id=str(uuid.uuid4()),
            items=items[kind],
        )
        for kind in BUILDERS
    }


async def _sync(sources: Mapping[str, KnowledgeSource], minute: int, *, again: bool) -> list[str]:
    """Each kind's item written as its sync writes it, changed at `minute`: Ana's passage
    and Ben's, and with `again` one more of each; their addresses, by kind."""
    uris = []
    with pipeline_actor(SYNC_WORKER_ACTOR):
        for kind, build in BUILDERS.items():
            lines = [(ANA, SAID[ANA][kind]), (BEN, SAID[BEN][kind])]
            if again:
                lines += [(ANA, AGAIN[ANA][kind]), (BEN, AGAIN[BEN][kind])]
            doc = build(minute, lines)
            assert await native_write.write_native(sources[kind], doc) == "written", kind
            uris.append(doc.source_uri)
    return uris


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    answer: dict[str, Any] = r.json()
    return answer


def _finished(url: str, token: str, org: str, erasure_id: str) -> dict[str, Any]:
    """The saga's status once it ended."""
    status: dict[str, Any] = {}

    def done() -> bool:
        status.update(_post(url, token, "erasure.status", {"org": org, "erasure_id": erasure_id}))
        return status.get("status") in ("completed", "failed", "abandoned")

    # The census waits for writes that read the entries before the suppression step.
    wait_until(done, max_wait=420, interval=2, description="the speaker saga's end")
    return status


def test_a_persons_native_items_are_found_by_user_id_erased_and_kept_out_of_the_next_sync(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-native"), f"eng-{uuid.uuid4().hex[:8]}"
    sources = _sources(org, ns)

    async def seed() -> list[str]:
        for src in sources.values():
            await sources_store.insert_source(src)
        return await _sync(sources, 5, again=False)

    uris = run(seed)
    kinds = dict(zip(uris, BUILDERS, strict=True))
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    request = {"org": org, "namespaces": [ns], "identifiers": {"upstream_ids": ANA_IDS}}
    answer = _post(control_plane_url, admin, "erasure.speaker_preview", request)

    [block] = answer["namespaces"]
    assert {d["source_uri"]: (d["match_basis"], d["turns"]) for d in block["documents"]} == {
        uri: ("uid", 1) for uri in uris
    }
    assert {kinds[d["source_uri"]]: d["matched_names"] for d in block["documents"]} == {
        "github": [_GITHUB[ANA][0]],
        "linear": [_NAMES[ANA]],
        "notion": [UNNAMED],
    }
    assert sorted((m["kind"], m["id"], m["step"]) for m in block["matched_ids"]) == sorted(
        (kind, ident, "supplied") for kind, _, ident in (i.partition(":") for i in ANA_IDS)
    )
    assert block["unchecked"] == [], block["unchecked"]

    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-9"
    )
    assert sorted(json.loads(body["scope_value"])["identifiers"]["upstream_ids"]) == sorted(ANA_IDS)
    started = _post(control_plane_url, admin, "erasure.request", {"org": org, **body})
    status = _finished(control_plane_url, admin, org, started["erasure_id"])
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert (status["documents_rewritten"], status["turns_removed"]) == (3, 3), status

    def rows(uri: str, query: str = _ROWS) -> list[str]:
        params = {"org": org, "ns": ns, "uri": uri}
        return [str(c) for (c,) in ch_client.query(query, parameters=params).result_rows]

    # No row of any revision keeps Ana's words; every row keeps Ben's.
    for uri, kind in kinds.items():
        kept = rows(uri)
        assert kept and all(SAID[ANA][kind] not in c for c in kept), (kind, kept)
        assert all(SAID[BEN][kind] in c for c in kept), (kind, kept)

    # The next sync of each item, where both wrote again, stores none of Ana's words.
    run(lambda: _sync(sources, 20, again=True))
    for uri, kind in kinds.items():
        [head] = rows(uri, _HEAD)
        for words in (SAID[ANA][kind], AGAIN[ANA][kind]):
            assert words not in head, (kind, head)
        assert SAID[BEN][kind] in head and AGAIN[BEN][kind] in head, (kind, head)
