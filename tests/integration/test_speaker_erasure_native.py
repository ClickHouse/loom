"""A person erasure by the person's email and GitHub, Linear and Notion user ids on the
real schema. One namespace holds a code-host source's issue, a tracker source's issue and
two pages of a wiki source, each built by its kind's own builder and written as its sync
writes it (`native_write.write_native`), beside a chat source's thread, a recording
source's meeting and a mirrored chat source's copy of a thread in the namespace's mirror.
Each item holds a passage of the person's and one of another author's. The issue also
holds a comment the other author wrote and the person edited last, which the code host
records under its author alone; the second page holds only a block the other author
created and the person edited last, which the wiki credits to its creator.

Previewed by the email and the three user ids (`github:id:<n>`, `linear:<id>`,
`notion:<id>`), the answer lists the three native items, matched by `uid` with the
person's one turn each, the first page's under `(unnamed)` since its turns name no
speaker, beside the thread and the meeting, matched by email. It answers each user id as
supplied, the second page as an edit its source credits to another author, and no source
as unsearched for want of an id. The request built from that answer
(`speaker_request_from_preview`) carries the three ids and includes the mirror line. Its
erasure completes with no residue, its scope's email running the entity step and its
census too. It leaves none of the person's words in any row of the listed items or the
mirror's copy, earlier revisions included, while the other author's stay, the edited
comment and block among them, and its receipt carries the sentence for what a source
attributes to another author. The next sync of each native item, where both wrote again,
and a reply in the thread and in the meeting store none of the person's words, old or
new, and keep the other author's new ones.

A defect these fail on: a native map whose participants give no `uid:` key the
namespace and document reads match; a user id a block does not answer, which the request
built from the answer then leaves out; a page whose turns name no speaker, which the
confirmation reads as left out; an edit credited to another author listed, or erased with
the passage it edited; a native document the rewrite skips, or an earlier revision left
holding the person's words; a keep-out entry a native write, a chat sync or a meeting sync
passes.

Covered elsewhere, since this server cannot run them: a repository namespace's
change-history rows, which only a repository the deployment reads from the code host
holds (test_speaker_erasure_sources.py runs `speaker.code_rows` in this process over the
history rows `code.blame_range` names a range's changes from); the person's entity
records, which no op writes and whose person keys this process does not hash under the
server's entity key (test_entity_person_erasure_ch.py runs `speaker.entities` in this
process); and a full re-sync of each native kind, which ends in the write the next sync
makes here (test_native_keep_out.py and test_native_keep_out_paths.py).

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from loom.erasure import speaker_request_from_preview

from server.erasure.domain.scope_sentences import UNATTRIBUTED_CLAUSE
from server.erasure.domain.speaker_match import UNNAMED
from server.knowledge.app import native_write
from server.knowledge.app.source_sync_notion import page_item
from server.knowledge.domain import convert
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.kinds import github, linear, notion
from server.knowledge.domain.kinds.base import NativeDocument
from server.knowledge.domain.kinds.issues import IgnoreLists, compose_issue
from server.knowledge.domain.sources import MIRRORED_ACCESS, SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from tests.integration import _mirrored_copy, _speakers
from tests.integration._in_process import run
from tests.integration._resources import unique_org

ANA, BEN = "ana", "ben"
EMAIL = "ana.ruiz@acme.test"
# Each person's account: a GitHub login and user id, and the user id the tracker and the
# wiki answer, a lower-case UUID.
_GITHUB = {ANA: ("ana-ruiz", 4101), BEN: ("ben-ortiz", 4102)}
_UIDS = {ANA: "a0000001-aaaa-4aaa-8aaa-000000000001", BEN: "b0000002-bbbb-4bbb-8bbb-000000000002"}
_NAMES = {ANA: "Ana Ruiz", BEN: "Ben Ortiz"}
ANA_IDS = [f"github:id:{_GITHUB[ANA][1]}", f"linear:{_UIDS[ANA]}", f"notion:{_UIDS[ANA]}"]
# Each person as the chat and the meeting list them: named, with their email.
_CHAT = {
    ANA: Participant(_NAMES[ANA], EMAIL, "U0ANA4321"),
    BEN: Participant(_NAMES[BEN], "ben@acme.test", "U0BEN8765"),
}
_ATTENDING = {
    ANA: Participant(_NAMES[ANA], EMAIL, "zoom-ana"),
    BEN: Participant(_NAMES[BEN], "ben@acme.test", "zoom-ben"),
}
REPO = "acme/api"
TRACKER_ORG = "9a8b7c6d-0000-4000-8000-000000000000"
MEETING_ID = "planning07"
# The mirrored chat source's other copy, and who may read the copies.
PINNED = "The channel keeps its pinned notes here."
_MEMBERS = AccessList(emails=(_CHAT[BEN].email,))
# What each person writes in each item, first, and again after the erasure.
SAID = {
    ANA: {
        "github": "The export drops the last rows of each page.",
        "linear": "Uploads should retry with backoff before failing.",
        "notion": "The importer moves to the new queue next sprint.",
        "chat": "Yes, the export ships on Friday after the review.",
        "meeting": "I can start with the staging cluster next sprint.",
    },
    BEN: {
        "github": "Seen on staging too, on every run.",
        "linear": "Backoff caps at one minute between tries.",
        "notion": "The cache is stale after each deploy.",
        "chat": "Is the export still on track for the release?",
        "meeting": "Then the demo moves to Monday morning.",
    },
}
AGAIN = {
    ANA: {
        "github": "Still dropping rows on the nightly export.",
        "linear": "The retry budget should be configurable.",
        "notion": "The importer keeps its old queue as a fallback.",
        "chat": "The review is booked for Thursday afternoon.",
        "meeting": "The staging cluster is ready for the demo.",
    },
    BEN: {
        "github": "Fixed by the paging change, closing soon.",
        "linear": "A configurable budget sounds right to me.",
        "notion": "The cache now refreshes on every deploy.",
        "chat": "Thanks, I will tell the release channel.",
        "meeting": "Works for me, I will book the room.",
    },
}
# A passage Ben wrote and Ana edited last: the code host keeps the comment under Ben, and
# the wiki credits the block to Ben, its creator, so each stays.
EDITED = {
    "github": "Repro steps: export a report longer than one page.",
    "notion": "Rollback: restore the previous queue settings.",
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
    comment, then Ben's comment that Ana edited, changed at `minute`."""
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
    comments.append(
        {
            "author": {"login": _GITHUB[BEN][0], "databaseId": _GITHUB[BEN][1]},
            "editor": {"login": _GITHUB[ANA][0]},
            "lastEditedAt": _stamp(4),
            "body": EDITED["github"],
            "createdAt": _stamp(4),
            "url": f"https://github.com/{REPO}/issues/7#issuecomment-40",
        }
    )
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


def _wiki_page(n: int, minute: int, blocks: Sequence[tuple[str, str, str]]) -> NativeDocument:
    """Page `n`, created by the first block's creator and edited last at `minute`, each of
    `blocks` (creator, last editor, text) a paragraph."""
    url = f"https://pages.example.com/Runbook-{n}1111111"
    page: dict[str, Any] = {
        "object": "page",
        "id": f"{n}1111111-1111-4111-8111-111111111111",
        "url": url,
        "created_time": _stamp(0),
        "last_edited_time": _stamp(minute),
        "created_by": {"object": "user", "id": _UIDS[blocks[0][0]]},
        "parent": {"type": "workspace", "workspace": True},
        "properties": {"Name": {"id": "title", "type": "title", "title": []}},
    }
    paragraphs = [
        {
            "id": f"f{n}{i:06d}-ffff-4fff-8fff-000000000000",
            "type": "paragraph",
            "paragraph": {
                "rich_text": [{"type": "text", "plain_text": text, "annotations": {}, "href": None}]
            },
            "created_by": {"object": "user", "id": _UIDS[creator]},
            "last_edited_by": {"object": "user", "id": _UIDS[editor]},
        }
        for i, (creator, editor, text) in enumerate(blocks, 1)
    ]
    markdown, spans, _ = convert.page_markdown_spans(paragraphs)
    return notion.page_document(page_item(page), paragraphs, markdown, spans, uri=url)


def _page_on_wiki(minute: int, lines: Lines) -> NativeDocument:
    """Page 1, each line a paragraph its author created and edited last."""
    return _wiki_page(1, minute, [(who, who, text) for who, text in lines])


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


def _lines(kind: str, *, again: bool, labelled: bool = False) -> list[tuple[str, str]]:
    """Ana's passage of `kind` and Ben's, and with `again` one more of each; by account
    key, or `labelled` by name as a chat or a transcript labels them."""
    said = [(ANA, SAID[ANA][kind]), (BEN, SAID[BEN][kind])]
    if again:
        said += [(ANA, AGAIN[ANA][kind]), (BEN, AGAIN[BEN][kind])]
    return [(_NAMES[who] if labelled else who, text) for who, text in said]


async def _write(src: KnowledgeSource, doc: NativeDocument) -> str:
    """`doc` written as its source's sync writes it; its address."""
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await native_write.write_native(src, doc) == "written", src.kind
    return doc.source_uri


async def _sync(
    sources: Mapping[str, KnowledgeSource], minute: int, *, again: bool
) -> dict[str, str]:
    """Each native kind's item written as its sync writes it, changed at `minute`; their
    addresses, by kind."""
    return {
        kind: await _write(sources[kind], build(minute, _lines(kind, again=again)))
        for kind, build in BUILDERS.items()
    }


@dataclass
class _Namespace:
    """The namespace's sources and the addresses written: the native items by kind, the
    second page, the thread and the meeting, and the mirror with its copy."""

    native_sources: dict[str, KnowledgeSource]
    chat: KnowledgeSource
    recording: KnowledgeSource
    native: dict[str, str]
    page: str
    thread: str
    meeting: str
    mirror: str
    copy: str

    async def chat_and_meeting(self, *, again: bool) -> tuple[str, str]:
        """The thread and the meeting written as their syncs write them, and with `again`
        each answered after the first sync."""
        changed = _speakers.START + timedelta(hours=1 if again else 0)
        people = [_CHAT[ANA], _CHAT[BEN]]
        thread = await _speakers.thread(
            self.chat,
            "#launch thread",
            _lines("chat", again=again, labelled=True),
            people,
            link=self.thread,
            modified=changed,
        )
        meeting = await _speakers.meeting(
            self.recording,
            "Planning",
            _lines("meeting", again=again, labelled=True),
            [_ATTENDING[ANA], _ATTENDING[BEN]],
            meeting_id=MEETING_ID,
            modified=changed,
        )
        return thread, meeting


async def _seed(org: str, ns: str) -> _Namespace:
    sources = _sources(org, ns)
    chat = _speakers.source(org, ns, "eng-chat", "slack")
    recording = _speakers.source(org, ns, "Weekly planning", "recording")
    for src in (*sources.values(), chat, recording):
        await sources_store.insert_source(src)
    native = await _sync(sources, 5, again=False)
    page = await _write(sources["notion"], _wiki_page(2, 5, [(BEN, ANA, EDITED["notion"])]))
    channel = {"type": "channel", "id": "C0TEAM"}
    installed = await _mirrored_copy.install(
        org, ns, PINNED, _MEMBERS, name="team-chat", kind="slack", item=channel
    )
    mirrored = KnowledgeSource(
        org=org,
        namespace=ns,
        name="team-chat",
        kind="slack",
        source_id=installed.source,
        items=[channel],
        access=MIRRORED_ACCESS,
        active=True,
        mirror=installed.mirror,
    )
    copy = await _speakers.thread(
        mirrored,
        "#team thread",
        _lines("chat", again=False, labelled=True),
        [_CHAT[ANA], _CHAT[BEN]],
        permissions=_MEMBERS,
    )
    world = _Namespace(sources, chat, recording, native, page, "", "", installed.mirror, copy)
    world.thread, world.meeting = await world.chat_and_meeting(again=False)
    return world


def test_a_persons_native_items_are_found_by_user_id_erased_and_kept_out_of_the_next_sync(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-native"), f"eng-{uuid.uuid4().hex[:8]}"
    world = run(lambda: _seed(org, ns))
    kinds = {
        **{uri: kind for kind, uri in world.native.items()},
        world.thread: "chat",
        world.meeting: "meeting",
    }
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    request = {
        "org": org,
        "namespaces": [ns],
        "identifiers": {"emails": [EMAIL], "upstream_ids": ANA_IDS},
    }
    answer = _speakers.post(control_plane_url, admin, "erasure.speaker_preview", request)

    [block] = answer["namespaces"]
    listed = {
        kinds.get(d["source_uri"], d["source_uri"]): (
            d["match_basis"],
            d["turns"],
            d["matched_names"],
        )
        for d in block["documents"]
    }
    assert listed == {
        "github": ("uid", 1, [_GITHUB[ANA][0]]),
        "linear": ("uid", 1, [_NAMES[ANA]]),
        "notion": ("uid", 1, [UNNAMED]),
        "chat": ("email", 1, [_NAMES[ANA]]),
        "meeting": ("email", 1, [_NAMES[ANA]]),
    }, listed
    supplied = {(kind, ident, "supplied") for kind, _, ident in (i.partition(":") for i in ANA_IDS)}
    assert supplied <= {(m["kind"], m["id"], m["step"]) for m in block["matched_ids"]}
    unchecked = {(u["source_name"], u["reason"]): u["documents"] for u in block["unchecked"]}
    assert unchecked.get(("Wiki", "edits_unattributed")) == 1, block["unchecked"]
    assert all(reason != "no_author_ids" for _, reason in unchecked), block["unchecked"]

    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-9"
    )
    sent = json.loads(body["scope_value"])
    assert sorted(sent["identifiers"]["upstream_ids"]) == sorted(ANA_IDS)
    assert sent["mirrors"] == {world.mirror: "include"}
    started = _speakers.post(control_plane_url, admin, "erasure.request", {"org": org, **body})
    status = _speakers.finished(control_plane_url, admin, org, started["erasure_id"])
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert status["unattributed"] == UNATTRIBUTED_CLAUSE, status
    assert status["mirror_lines"] == [
        {"code": world.mirror, "choice": "include", "count": None, "derived": None}
    ], status

    def rows(where: str, uri: str, query: str = _ROWS) -> list[str]:
        params = {"org": org, "ns": where, "uri": uri}
        return [str(c) for (c,) in ch_client.query(query, parameters=params).result_rows]

    # No row of any revision keeps Ana's words; every row keeps Ben's, the mirror's copy too.
    for where, uri, kind in (
        *((ns, uri, kind) for uri, kind in kinds.items()),
        (world.mirror, world.copy, "chat"),
    ):
        kept = rows(where, uri)
        assert kept and all(SAID[ANA][kind] not in c for c in kept), (kind, kept)
        assert all(SAID[BEN][kind] in c for c in kept), (kind, kept)
    # What Ana edited of Ben's stays, credited to him.
    assert all(EDITED["github"] in c for c in rows(ns, world.native["github"]))
    edited = rows(ns, world.page)
    assert edited and all(EDITED["notion"] in c for c in edited), edited

    # The next sync of each item, where both wrote again, and a reply in the thread and in
    # the meeting store none of Ana's words.
    async def again() -> None:
        await _sync(world.native_sources, 20, again=True)
        await world.chat_and_meeting(again=True)

    run(again)
    for uri, kind in kinds.items():
        [head] = rows(ns, uri, _HEAD)
        for words in (SAID[ANA][kind], AGAIN[ANA][kind]):
            assert words not in head, (kind, head)
        assert SAID[BEN][kind] in head and AGAIN[BEN][kind] in head, (kind, head)
