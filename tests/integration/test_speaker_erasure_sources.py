"""A person erasure confirmed against what its documents hold since the preview, on the
real schema: meetings of one recording source, each synced again between the preview and
the confirmation.

When the person's words in one meeting change at the same place in the recording, the
confirmation built from that preview refuses 409 `preview_stale` naming that meeting
alone: another speaker's edit of their own words and a third speaker's reply in a second
meeting refuse nothing. The confirmation built from a new preview is accepted, and the
erasure leaves none of the person's words, old or new, in any row of either meeting while
the other speakers' stay.

When the person's line is gone from a meeting's next sync while the revision below still
holds it, the confirmation refuses nothing: the erasure counts the meeting in
`copies_purged`, purges every revision below its head, and the next sync of the meeting
with the person's line stores none of it. The receipt carries the fixed sentences for
what the erasure leaves inside another author's unit and for what a namespace admin's
erasure covered. When the revisions below were purged too, as retention purges them, no
copy holds the line: the meeting is counted `already_removed` and nothing is purged.
When the meeting was deleted after the sync that dropped the line, its restorable head
holds none of the person's words while the revision below does: the meeting is counted in
`copies_purged`, and no row of it is left, the deleted head included.

In a namespace whose mirrored chat source keeps its copy of a thread in the namespace's
mirror, a mirror line the request includes loses the person's words in every row of the
mirror while the other author's stay, the census counts none left, and the receipt's line
withholds the count even from a platform admin. A line the request leaves keeps the mirror's
copies as they were, and the namespace's own thread is erased all the same. When the
person's message in a thread is deleted and posted again corrected between the preview
and the confirmation, the confirmation refuses nothing, and no row of the thread holds
either message while the other author's stays.

In a repository namespace whose history is read from the code host, the code-row step
run in this process takes the text out of the change history, review comment and
decision read of the person's login, keeping each row's number, files and merge commit
and every row of another author; the census counts none left, and a later sync of the
change history, the keep-out entry written, stores the person's change without its text.

A defect these fail on: a stale check that misses an edit in place or refuses on another
author's edit or reply; a confirmation that refuses a passage its source removed, or an
erasure that leaves the revision below the head holding it; a passage no copy holds
reported erased, or a deleted head left restorable; an included mirror line that keeps the
person's words or loses another author's, a left one written to, or a line's count shown
to a namespace admin; a message posted again corrected that refuses the confirmation, or
either of its versions left; a code row that keeps the person's text, or loses another
author's; a keep-out entry the next sync passes; a receipt without its sentences or with
another view's.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from loom.erasure import speaker_request_from_preview

from server.erasure.app import speaker_entries, speaker_saga
from server.erasure.domain import scopes
from server.erasure.domain.scope_sentences import SCOPE_SENTENCES, UNATTRIBUTED_CLAUSE
from server.erasure.domain.speaker_match import HashedPerson
from server.erasure.store import speaker_code_rows, speaker_suppressions
from server.knowledge.app import speaker_documents
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.sources import MIRRORED_ACCESS, SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import sources as sources_store
from tests.integration import _mirrored_copy, _speakers
from tests.integration._in_process import run
from tests.integration._resources import unique_org

EMAIL = "ana.ruiz@acme.test"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
SHIP = "We ship the export on Friday after the review."
SHIP_EDITED = "We ship the export on Thursday before the review starts."
STAGING = "I can start with the staging cluster next sprint."
DEMO = "Then the demo moves to Monday morning."
DEMO_EDITED = "Then the demo moves to Tuesday afternoon instead."
REPLY = "Works for me, I will book the room."
_ROWS = (
    "SELECT content FROM loom.documents"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_HEAD = (
    "SELECT content FROM loom.documents FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)


def _request(
    url: str, token: str, org: str, ns: str, leave_mirrors: tuple[str, ...] = ()
) -> dict[str, Any]:
    """The erasure.request body built from a new preview of Ana in `ns`, each mirror line
    included but those of `leave_mirrors`."""
    request = {"org": org, "namespaces": [ns], "identifiers": {"emails": [EMAIL]}}
    answer = _speakers.post(url, token, "erasure.speaker_preview", request)
    body = speaker_request_from_preview(
        {"request": request, "answer": answer},
        requester="ops@acme.test",
        reference="T-7",
        leave_mirrors=leave_mirrors,
    )
    return {"org": org, **body}


class _Meetings:
    """Meetings of one recording source of `ns`, each synced again by its id."""

    def __init__(self, ch: Any, org: str, ns: str) -> None:
        self.ch, self.org, self.ns = ch, org, ns
        self.src = _speakers.source(org, ns, "Weekly planning", "recording")
        run(lambda: sources_store.insert_source(self.src))

    def sync(
        self,
        meeting_id: str,
        lines: list[tuple[str, str]],
        participants: list[Participant],
        hours: int,
    ) -> str:
        """The meeting `meeting_id` written as its sync writes it, changed `hours` after
        the first; its address."""
        return run(
            lambda: _speakers.meeting(
                self.src,
                f"Planning {meeting_id}",
                lines,
                participants,
                meeting_id=meeting_id,
                modified=_speakers.START + timedelta(hours=hours),
            )
        )

    def rows(self, uri: str) -> list[str]:
        params = {"org": self.org, "ns": self.ns, "uri": uri}
        return [str(c) for (c,) in self.ch.query(_ROWS, parameters=params).result_rows]

    def head(self, uri: str) -> str:
        params = {"org": self.org, "ns": self.ns, "uri": uri}
        return str(self.ch.query(_HEAD, parameters=params).result_rows[0][0])


@dataclasses.dataclass
class _Left:
    """A meeting Ana's words left after the preview, and the request built from it."""

    meetings: _Meetings
    org: str
    admin: str
    sent: dict[str, Any]
    meeting_id: str
    gone: str


def _left_below_the_head(build: Callable[[], _Left]) -> _Left:
    """What `build` makes, in a new org each time, once the revision below the meeting's
    head still holds Ana's words: a background merge can drop that revision first."""
    for _ in range(5):
        left = build()
        if any(SHIP in content for content in left.meetings.rows(left.gone)):
            return left
    raise AssertionError("no revision below the head held the words in any of five tries")


def test_an_edit_of_the_persons_words_refuses_until_a_new_preview_and_another_authors_does_not(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-stale"), f"eng-{uuid.uuid4().hex[:8]}"
    meetings = _Meetings(ch_client, org, ns)
    first, second = uuid.uuid4().hex[:10], uuid.uuid4().hex[:10]
    edited = meetings.sync(first, [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN], 0)
    other = meetings.sync(second, [("Ana Ruiz", STAGING), ("Ben Ortiz", DEMO)], [ANA, BEN], 0)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    sent = _request(control_plane_url, admin, org, ns)

    # Ana's words change in place; Ben edits his own words and Cy answers.
    meetings.sync(first, [("Ana Ruiz", SHIP_EDITED), ("Ben Ortiz", DEMO)], [ANA, BEN], 1)
    meetings.sync(
        second,
        [("Ana Ruiz", STAGING), ("Ben Ortiz", DEMO_EDITED), ("Cy Park", REPLY)],
        [ANA, BEN],
        1,
    )
    stale = _speakers.call(control_plane_url, admin, "erasure.request", sent)
    assert stale.status_code == 409, stale.text[:500]
    detail = stale.json()["detail"]
    assert detail["reason"] == "preview_stale"
    assert detail["documents"] == [{"namespace": ns, "source_uri": edited}], detail

    started = _speakers.post(
        control_plane_url, admin, "erasure.request", _request(control_plane_url, admin, org, ns)
    )
    status = _speakers.finished(control_plane_url, admin, org, started["erasure_id"])
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert status["documents_rewritten"] == 2, status
    for content in meetings.rows(edited):
        assert SHIP not in content and SHIP_EDITED not in content, content
        assert DEMO in content, content
    for content in meetings.rows(other):
        assert STAGING not in content, content
        assert DEMO_EDITED in content and REPLY in content, content


def test_a_passage_gone_from_the_head_since_the_preview_is_purged_from_every_revision(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    def build() -> _Left:
        org, ns = unique_org("speaker-gone"), f"eng-{uuid.uuid4().hex[:8]}"
        meetings = _Meetings(ch_client, org, ns)
        first, second = uuid.uuid4().hex[:10], uuid.uuid4().hex[:10]
        gone = meetings.sync(first, [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN], 0)
        meetings.sync(second, [("Ana Ruiz", STAGING), ("Ben Ortiz", DEMO)], [ANA, BEN], 0)
        admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
        sent = _request(control_plane_url, admin, org, ns)
        # The next sync of the first meeting holds Ben's line alone; the revision below
        # keeps Ana's.
        meetings.sync(first, [("Ben Ortiz", DEMO)], [BEN], 1)
        return _Left(meetings, org, admin, sent, first, gone)

    left = _left_below_the_head(build)
    meetings, org, admin, sent = left.meetings, left.org, left.admin, left.sent
    first, gone = left.meeting_id, left.gone

    started = _speakers.post(control_plane_url, admin, "erasure.request", sent)
    status = _speakers.finished(control_plane_url, admin, org, started["erasure_id"])
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert (status["copies_purged"], status["already_removed"]) == (1, 0), status
    rows = meetings.rows(gone)
    assert rows and all(SHIP not in content and DEMO in content for content in rows), rows
    assert status["unattributed"] == UNATTRIBUTED_CLAUSE
    assert status["scope_sentence"] == SCOPE_SENTENCES["namespace_admin"]

    # The next sync with Ana's line stores none of it.
    meetings.sync(first, [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN], 2)
    head = meetings.head(gone)
    assert SHIP not in head and DEMO in head, head


def test_a_passage_no_copy_holds_since_the_preview_is_already_removed(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-removed"), f"eng-{uuid.uuid4().hex[:8]}"
    meetings = _Meetings(ch_client, org, ns)
    meeting_id = uuid.uuid4().hex[:10]
    gone = meetings.sync(meeting_id, [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN], 0)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    sent = _request(control_plane_url, admin, org, ns)

    # The next sync holds Ben's line alone, and the revision below is purged as retention
    # purges it: no row holds Ana's line.
    meetings.sync(meeting_id, [("Ben Ortiz", DEMO)], [BEN], 1)

    async def retention() -> None:
        heads = await speaker_documents.version_heads(org, ns, [gone])
        res = await speaker_documents.purge_older_versions(
            org, ns, heads, pass_id=str(uuid.uuid4()), actor=SYNC_WORKER_ACTOR, cause="retention"
        )
        assert (res.done, res.left) == ([gone], [])

    run(retention)
    assert all(SHIP not in content for content in meetings.rows(gone))

    started = _speakers.post(control_plane_url, admin, "erasure.request", sent)
    status = _speakers.finished(control_plane_url, admin, org, started["erasure_id"])
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert (status["copies_purged"], status["already_removed"]) == (0, 1), status
    assert status["documents_rewritten"] == 0, status
    assert DEMO in meetings.head(gone)


def test_a_meeting_deleted_after_the_person_left_it_is_purged_with_its_restorable_head(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    def build() -> _Left:
        org, ns = unique_org("speaker-retired"), f"eng-{uuid.uuid4().hex[:8]}"
        meetings = _Meetings(ch_client, org, ns)
        meeting_id = uuid.uuid4().hex[:10]
        gone = meetings.sync(meeting_id, [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN], 0)
        admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
        sent = _request(control_plane_url, admin, org, ns)
        # The next sync holds Ben's line alone, then the meeting is deleted: its restorable
        # head holds none of Ana's words, the revision below still does.
        meetings.sync(meeting_id, [("Ben Ortiz", DEMO)], [BEN], 1)
        deleted = _speakers.post(
            control_plane_url,
            admin,
            "knowledge.delete",
            {"org": org, "namespace": ns, "source_uri": gone},
        )
        assert deleted["deleted"] is True, deleted
        return _Left(meetings, org, admin, sent, meeting_id, gone)

    left = _left_below_the_head(build)
    meetings, org, admin, sent, gone = left.meetings, left.org, left.admin, left.sent, left.gone

    started = _speakers.post(control_plane_url, admin, "erasure.request", sent)
    status = _speakers.finished(control_plane_url, admin, org, started["erasure_id"])
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert (status["copies_purged"], status["already_removed"]) == (1, 0), status
    assert meetings.rows(gone) == []


# A thread of Ana and Ben, as a chat source of the namespace keeps it and as a mirrored
# one keeps it in the namespace's mirror.
ANA_CHAT = Participant("Ana Ruiz", EMAIL, "U0ANA4321")
BEN_CHAT = Participant("Ben Ortiz", "ben@acme.test", "U0BEN8765")
ASK = "Is the export still on track for the release?"
ANSWER = "Yes, the export ships on Friday after the review."
PINNED = "The channel keeps its pinned notes here."
_MEMBERS = AccessList(emails=(BEN_CHAT.email,))
_CONTENTS = (
    "SELECT content FROM loom.documents WHERE org = {org:String} AND namespace = {ns:String}"
    " UNION ALL"
    " SELECT content FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String}"
)
_HEADS = (
    "SELECT source_uri, revision, title, content FROM loom.documents FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String} ORDER BY source_uri"
)


class _Chats:
    """A chat source of `ns` holding one thread, and a mirrored chat source whose copy of
    a thread lives in the namespace's mirror beside the source's other copy."""

    def __init__(self, ch: Any, org: str, ns: str) -> None:
        self.ch, self.org, self.ns = ch, org, ns
        self.home, self.mirror, self.copy = run(self._seed)

    async def _seed(self) -> tuple[str, str, str]:
        lines = [("Ben Ortiz", ASK), ("Ana Ruiz", ANSWER)]
        chat = _speakers.source(self.org, self.ns, "eng-chat", "slack")
        await sources_store.insert_source(chat)
        home = await _speakers.thread(chat, "#launch thread", lines, [ANA_CHAT, BEN_CHAT])
        channel = {"type": "channel", "id": "C0TEAM"}
        installed = await _mirrored_copy.install(
            self.org, self.ns, PINNED, _MEMBERS, name="team-chat", kind="slack", item=channel
        )
        mirrored = KnowledgeSource(
            org=self.org,
            namespace=self.ns,
            name="team-chat",
            kind="slack",
            source_id=installed.source,
            items=[channel],
            access=MIRRORED_ACCESS,
            active=True,
            mirror=installed.mirror,
        )
        copy = await _speakers.thread(
            mirrored, "#team thread", lines, [ANA_CHAT, BEN_CHAT], permissions=_MEMBERS
        )
        return home, installed.mirror, copy

    def contents(self, ns: str) -> list[str]:
        """The text of every row of `ns`, documents and chunks, each version a merge has
        not replaced included."""
        params = {"org": self.org, "ns": ns}
        return [str(c) for (c,) in self.ch.query(_CONTENTS, parameters=params).result_rows]

    def thread_rows(self, ns: str, uri: str) -> list[str]:
        params = {"org": self.org, "ns": ns, "uri": uri}
        return [str(c) for (c,) in self.ch.query(_ROWS, parameters=params).result_rows]

    def heads(self, ns: str) -> list[tuple[Any, ...]]:
        """Each live document of `ns`: its address, revision, title and text."""
        params = {"org": self.org, "ns": ns}
        return list(self.ch.query(_HEADS, parameters=params).result_rows)


def _erased(url: str, token: str, org: str, sent: dict[str, Any]) -> dict[str, Any]:
    """The finished saga of the request `sent`, after its checks of a whole erasure."""
    started = _speakers.post(url, token, "erasure.request", sent)
    status = _speakers.finished(url, token, org, started["erasure_id"])
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert status["documents_rewritten"] == 1, status
    return status


def test_an_included_mirror_line_loses_the_persons_words_and_hides_counts_from_a_platform_admin(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-mirror"), f"eng-{uuid.uuid4().hex[:8]}"
    chats = _Chats(ch_client, org, ns)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    # The platform role grants no extra visibility into a mirror.
    platform = mint_test_token(
        org=org, namespaces=[ns], roles=["admin", "platform_admin"], subject="root"
    )
    sent = _request(control_plane_url, admin, org, ns)
    assert json.loads(sent["scope_value"])["mirrors"] == {chats.mirror: "include"}
    assert any(ANSWER in content for content in chats.contents(chats.mirror))

    status = _erased(control_plane_url, admin, org, sent)
    for where, uri in ((ns, chats.home), (chats.mirror, chats.copy)):
        assert all(ANSWER not in content for content in chats.contents(where)), where
        rows = chats.thread_rows(where, uri)
        assert rows and all(ASK in content for content in rows), (where, rows)
    assert PINNED in chats.contents(chats.mirror)
    line = {"code": chats.mirror, "choice": "include"}
    assert status["mirror_lines"] == [{**line, "count": None, "derived": None}], status
    read = {"org": org, "erasure_id": status["erasure_id"]}
    by_platform = _speakers.post(control_plane_url, platform, "erasure.status", read)
    assert by_platform["mirror_lines"] == [{**line, "count": None, "derived": None}], by_platform


def test_a_left_mirror_line_keeps_its_copies_and_the_namespace_is_still_erased(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-mirror-left"), f"eng-{uuid.uuid4().hex[:8]}"
    chats = _Chats(ch_client, org, ns)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    sent = _request(control_plane_url, admin, org, ns, leave_mirrors=(chats.mirror,))
    assert json.loads(sent["scope_value"])["mirrors"] == {chats.mirror: "leave"}
    kept = chats.heads(chats.mirror)
    assert any(ANSWER in str(row[-1]) for row in kept), kept

    status = _erased(control_plane_url, admin, org, sent)
    assert all(ANSWER not in content for content in chats.contents(ns))
    rows = chats.thread_rows(ns, chats.home)
    assert rows and all(ASK in content for content in rows), rows
    assert chats.heads(chats.mirror) == kept
    assert status["mirror_lines"] == [
        {"code": chats.mirror, "choice": "leave", "count": None, "derived": None}
    ], status


ANSWER_CORRECTED = "Yes, the export ships on Thursday after the review."


def test_a_message_posted_again_corrected_refuses_nothing_and_neither_is_left(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-repost"), f"eng-{uuid.uuid4().hex[:8]}"
    chat = _speakers.source(org, ns, "eng-chat", "slack")
    run(lambda: sources_store.insert_source(chat))
    people = [ANA_CHAT, BEN_CHAT]
    lines = [("Ben Ortiz", ASK), ("Ana Ruiz", ANSWER)]
    uri = run(lambda: _speakers.thread(chat, "#launch thread", lines, people))
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    sent = _request(control_plane_url, admin, org, ns)

    # Ana deletes her answer and posts it again corrected: a new message, at a new link.
    corrected = [("Ben Ortiz", ASK), ("Ana Ruiz", ANSWER_CORRECTED)]
    run(
        lambda: _speakers.thread(
            chat,
            "#launch thread",
            corrected,
            people,
            link=uri,
            numbers=(1, 3),
            modified=_speakers.START + timedelta(hours=1),
        )
    )
    params = {"org": org, "ns": ns}

    def contents() -> list[str]:
        return [str(c) for (c,) in ch_client.query(_CONTENTS, parameters=params).result_rows]

    before = contents()
    assert any(ANSWER in c for c in before) and any(ANSWER_CORRECTED in c for c in before)

    _erased(control_plane_url, admin, org, sent)
    left = contents()
    assert all(ANSWER not in c and ANSWER_CORRECTED not in c for c in left), left
    assert any(ASK in c for c in left), left


# The code rows' columns as the code plane's tables define them.
_REVIEWS = ["org", "namespace", "pr_number", "comment_id", "path", "author", "body"]
_REVIEWS += ["comment_created_at", "version"]
_READS = ["org", "namespace", "pr_number", "body_sha256", "requeue", "repo_id", "title", "body"]
_READS += ["block_claims", "files", "merged_at", "queued_at", "version"]
_LOGIN = "ana-dev"
_OTHER = "ben-ops"


def _code_run(org: str, ns: str) -> speaker_saga.SpeakerRun:
    """The saga run of a request naming Ana by email and her code-host login in `ns`, its
    scope stored as `prepare` stores it."""
    request = {
        "namespaces": [ns],
        "identifiers": {"emails": [EMAIL], "upstream_ids": [f"github:{_LOGIN}"]},
        "selection": {},
        "titles": {},
        "retitle_later": False,
        "include_naming_decisions": False,
    }
    stored = scopes.hash_speaker_scope(
        org,
        scopes.parse_speaker_scope(json.dumps(request)),
        preview_sha256="",
        narrowed={},
        decisions_reach="scope",
    )
    scope = scopes.parse_speaker_scope(stored)
    return speaker_saga.SpeakerRun(
        org=org,
        erasure_id=str(uuid.uuid4()),
        scope=scope,
        person=HashedPerson.of_scope(org, scope),
        detail=speaker_saga._fresh_detail(),
        requested_at=_speakers.START.replace(tzinfo=None),
        actor="human:ada",
        reference="T-7",
        namespaces=scope.namespaces,
    )


def _code_rows(ch: Any, table: str, columns: str, org: str, ns: str) -> list[tuple[Any, ...]]:
    """Every row of `table` in `ns`, each version a merge has not replaced included."""
    return ch.query(
        f"SELECT pr_number, {columns} FROM {table}"
        " WHERE org = {org:String} AND namespace = {ns:String} ORDER BY pr_number",
        parameters={"org": org, "ns": ns},
    ).result_rows


def test_the_persons_code_rows_lose_their_text_and_a_later_sync_writes_none_back(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.clients.github import MergedPR
    from server.code.app import person_rows
    from server.code.domain.index.repos import RepoConfig
    from server.code.store.index import CodeRepo
    from server.code.workers import pr_history
    from server.core.datetimes import naive_utc_now

    org = unique_org("speaker-code-rows")
    cfg = RepoConfig(
        org=org,
        namespace=f"code-shop-{uuid.uuid4().hex[:6]}",
        repo="acme/shop",
        git_dir="",
        git_remote="https://github.com/acme/shop.git",
        git_branch="main",
        path_prefixes=("",),
        github_token="",
    )
    ns = cfg.namespace
    # The deployment's repository list: the one entry, its history read from the code host.
    monkeypatch.setattr(person_rows, "configured_repos", lambda: [cfg])
    at = naive_utc_now().replace(microsecond=0)
    prs = {
        n: MergedPR(
            number=n,
            title=f"Retry uploads, by {author}",
            author=author,
            labels=[],
            merge_commit_sha="f" * 40,
            merged_at=at,
            updated_at=at,
            files=["services/upload/retry.py"],
            body=f"The upload client retries with backoff. Written by {author}.",
        )
        for n, author in ((41, _LOGIN), (42, _OTHER))
    }

    async def merged(cfg: Any, since: Any) -> list[MergedPR]:
        return list(prs.values())

    monkeypatch.setattr(pr_history, "_merged_prs", merged)

    async def sync() -> None:
        keep = pr_history.KeepOut(cfg, pr_history.WORKER_ACTOR)
        result = pr_history.CodePrHistoryResult()
        assert await pr_history._sync_repo(cfg, CodeRepo(), result, keep)

    run(sync)
    ch_client.insert(
        "loom.code_pr_reviews",
        [
            [org, ns, n, n * 10, "services/upload/retry.py", a, f"Rename this, {a}", at, 1]
            for n, a in ((41, _LOGIN), (42, _OTHER))
        ],
        column_names=_REVIEWS,
    )
    ch_client.insert(
        "loom.code_pr_decision_reads",
        [
            [
                org,
                ns,
                n,
                f"{n:064}",
                0,
                "r1",
                f"Retry uploads, by {a}",
                f"We decided to retry uploads, {a}.",
                ["## Decisions"],
                ["services/upload/retry.py"],
                at,
                at,
                1,
            ]
            for n, a in ((41, _LOGIN), (42, _OTHER))
        ],
        column_names=_READS,
    )
    saga = _code_run(org, ns)

    async def strip() -> tuple[int, dict[str, int]]:
        stripped = await speaker_saga.step_code_rows(saga)
        return stripped, await speaker_code_rows.count_code_rows(org, [ns], await saga.logins())

    stripped, left = run(strip)
    # The change, its review comment and its decision read: one live row each.
    assert stripped == 3 and set(left.values()) == {0}, (stripped, left)
    history = _code_rows(
        ch_client, "loom.code_pr_history", "title, body_excerpt, files, merge_commit_sha", org, ns
    )
    assert [r for r in history if r[0] == 41] == [
        (41, "", "", ["services/upload/retry.py"], b"f" * 40)
    ], history
    assert all(_OTHER in r[1] for r in history if r[0] == 42), history
    reviews = _code_rows(ch_client, "loom.code_pr_reviews", "body", org, ns)
    assert reviews == [(41, ""), (42, f"Rename this, {_OTHER}")], reviews
    reads = _code_rows(
        ch_client, "loom.code_pr_decision_reads", "title, body, block_claims, files", org, ns
    )
    assert [r for r in reads if r[0] == 41] == [(41, "", "", [], ["services/upload/retry.py"])]
    assert [r[1] for r in reads if r[0] == 42] == [f"Retry uploads, by {_OTHER}"], reads

    # The keep-out entry the saga writes, then a sync of the change edited upstream: it is
    # written without its text, and another author's change with its own.
    async def resync() -> None:
        await speaker_suppressions.insert_entry(
            org,
            ns,
            entry_id=speaker_entries.entry_id_of(saga.erasure_id, ns),
            erasure_id=saga.erasure_id,
            reference="T-7",
            emails=sorted(saga.person.emails),
            slack_ids=[],
            names=[],
            title_tokens=[],
            retitled=[],
            kept_titles=[],
            selected={},
            decision_reach=[ns],
            include_naming_decisions=False,
            retitle_later=False,
            counts={"emails": 1, "slack_user_ids": 0, "speaker_names": 0},
            uids=sorted(saga.person.uids),
        )
        edited = f"{prs[41].body} Now with jitter."
        prs[41] = dataclasses.replace(prs[41], body=edited, updated_at=at + timedelta(days=1))
        await sync()

    run(resync)
    history = _code_rows(ch_client, "loom.code_pr_history", "title, body_excerpt", org, ns)
    assert [r for r in history if r[0] == 41] and all(
        r[1:] == ("", "") for r in history if r[0] == 41
    ), history
    assert all(_OTHER in r[1] for r in history if r[0] == 42), history
