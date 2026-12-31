"""In-process seeding of the discussion integration cases: a Zoom transcript, a Meet
export, a Slack thread and an issue written as their sources' sync passes write them, an
issue with an assignee composed as a tracker's sync composes one, a Slack thread rendered
from its messages as the Slack sync renders one, and a decision the extractor holds from a
transcript with one located quote. Also the calls the person
erasure cases make of the server: an op, its answer, and a saga's status once it ended.

Every seeding call runs with this process's ClickHouse client connected: inside
`_in_process.stores()` in an async test, or `_in_process.run` from a sync one."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from server.knowledge.app import discussion_writes
from server.knowledge.app.source_sync_recording import listing_meta
from server.knowledge.domain import slack
from server.knowledge.domain.access_list import UNREAD, AccessList
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta, Participant, Turn, TurnMap
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, mirror_uri
from server.knowledge.domain.transcripts import (
    Entry,
    drive_export_turn_map,
    recording_turn_map,
    speaker_ref,
)
from server.memory.domain.lineage import Quote
from server.memory.domain.provenance import pipeline_actor
from tests.integration import _lineage
from tests.integration._eventually import wait_until

START = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)
_MEET_NOTICE = (
    "*This editable transcript was computer generated and might contain errors. "
    "People can also change the text after it was created.*\n"
)


def source(org: str, namespace: str, name: str, kind: str) -> KnowledgeSource:
    return KnowledgeSource(
        org=org, namespace=namespace, name=name, kind=kind, source_id=str(uuid.uuid4())
    )


async def meeting(
    src: KnowledgeSource,
    title: str,
    lines: Sequence[tuple[str, str]],
    participants: Sequence[Participant] = (),
    *,
    at: datetime = START,
    meeting_id: str = "",
    modified: datetime | None = None,
    permissions: AccessList = UNREAD,
) -> str:
    """Write a Zoom transcript of `lines` (speaker, words), one every 12 seconds, as a
    recording source's sync pass writes it, with the participants its store listed; its
    address. Speakers take turns, so line n is turn n + 1. `meeting_id` syncs that meeting
    again (the last part of its address), changed at `modified`. `permissions`: the list
    a mirrored source's turn read for it."""
    meeting_id = meeting_id or uuid.uuid4().hex[:10]
    link = f"https://api.zoom.us/v2/meetings/{meeting_id}/recordings"
    f = {
        "id": f"rec-{meeting_id}",
        "name": title,
        "modifiedTime": (modified or at).isoformat().replace("+00:00", "Z"),
        "start": at.isoformat().replace("+00:00", "Z"),
        "uri": mirror_uri(link, src.source_id) if src.mirror else link,
        "meeting_id": meeting_id,
    }
    entries = [Entry(12.0 * n, 12.0 * n + 10.0, who, words) for n, (who, words) in enumerate(lines)]
    text, tm = recording_turn_map(
        entries, recording_start=at, item_time=at, participants=participants
    )
    item = DiscussionItem(listing_meta(f), title, text, tm, {})
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(
            src, f, item, ingested_format="transcript", permissions=permissions
        )
    return str(f["uri"])


async def meet_export(
    src: KnowledgeSource, title: str, attendees: Sequence[str], lines: Sequence[tuple[str, str]]
) -> str:
    """Write a Meet transcript exported to Drive as a Drive source writes one: its text as
    exported, with a `marker` map of names alone; its address."""
    doc_id = uuid.uuid4().hex
    said = "".join(f"{who}: {words}\n\n" for who, words in lines)
    content = (
        f"## **{title}**\n\n# **Attendees**\n\n{', '.join(attendees)}\n\n# **Transcript**\n\n"
        f"### 00:05:00\n\n{said}### Meeting ended after 00:30:00 👋\n\n{_MEET_NOTICE}"
    )
    tm = drive_export_turn_map(content, item_time=START)
    assert tm is not None and tm.time_precision == "marker"
    uri = f"https://docs.google.com/document/d/{doc_id}"
    f = {"id": doc_id, "name": title, "modifiedTime": "2026-11-03T14:00:00Z"}
    meta = ItemMeta(doc_id, uri, "meeting_transcript", START, title)
    item = DiscussionItem(meta, title, content, tm, {})
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(src, f, item, ingested_format="transcript")
    return uri


async def thread(
    src: KnowledgeSource,
    title: str,
    lines: Sequence[tuple[str, str]],
    participants: Sequence[Participant],
    *,
    permissions: AccessList = UNREAD,
    link: str = "",
    numbers: Sequence[int] = (),
    modified: datetime | None = None,
) -> str:
    """Write a Slack thread as a Slack source writes a chat item: one message a line,
    each placed on the participant of its name; its address. A mirrored source with its
    `mirror` set writes it there, under `permissions`, at the address its copy keeps
    (`mirror_uri`). `link`, a thread's link, syncs that thread again, changed at
    `modified`; `numbers` are its messages' numbers in their links (1, 2, ... when
    empty)."""
    link = link or f"https://acme.slack.com/archives/C0LAUNCH/p{uuid.uuid4().int % 10**16:016d}"
    uri = mirror_uri(link, src.source_id) if src.mirror else link
    item_id = link.rsplit("/p", 1)[-1]
    await _chat(
        src,
        f"thread-{item_id}",
        uri,
        "slack_thread",
        title,
        lines,
        participants,
        link=link,
        permissions=permissions,
        numbers=numbers,
        modified=modified,
    )
    return uri


async def issue(
    src: KnowledgeSource,
    title: str,
    lines: Sequence[tuple[str, str]],
    participants: Sequence[Participant],
) -> str:
    """Write an issue as a tracker source writes a chat item: the first line its body,
    each later one a comment, each placed on the participant of its name; its address."""
    number = uuid.uuid4().int % 10**6
    uri = f"https://tracker.example.com/acme/billing/issues/{number}"
    await _chat(src, f"issue-{number}", uri, "issue_thread", title, lines, participants)
    return uri


async def assigned_issue(
    org: str,
    namespace: str,
    body: str,
    comments: Sequence[tuple[str, str]],
    emails: Mapping[str, str],
) -> str:
    """Write an issue Ben opened with `body` and Dana Smith is assigned to, composed as a
    tracker's sync composes one (`compose_issue`, its `Assignee` head line the one a Linear
    issue carries), with `comments` (author, words) after its body, each participant with
    their verified email of `emails`; its address."""
    from server.knowledge.domain.kinds.issues import (
        IgnoreLists,
        IssueComment,
        IssueRecord,
        compose_issue,
    )

    number = uuid.uuid4().int % 10**6
    uri = f"https://tracker.example.com/acme/export/issues/{number}"
    record = IssueRecord(
        number=f"EXP-{number}",
        title="Export retries",
        url=uri,
        container_label="Team",
        container="Export",
        state="open",
        labels=(),
        author="Ben",
        author_id="user-ben",
        author_non_human=False,
        opened_at=START,
        body=body,
        comments=tuple(
            IssueComment(
                author=who,
                author_id=f"user-{n}",
                non_human=False,
                created_at=START + timedelta(hours=n),
                url=f"{uri}#comment-{n}",
                body=words,
                hidden=False,
            )
            for n, (who, words) in enumerate(comments, 1)
        ),
        extra_head=(("Assignee", "Dana Smith"),),
    )
    composed = compose_issue(record, IgnoreLists(), store_kind="linear")
    assert composed is not None
    turn_map = composed.turn_map(topic=record.title, item_time=START)
    verified = tuple(
        replace(p, email=emails[p.name], email_verified=True) for p in turn_map.participants
    )
    title = f"{record.number} {record.title}"
    f = {
        "id": f"issue-{number}",
        "name": title,
        "modifiedTime": START.isoformat().replace("+00:00", "Z"),
    }
    meta = ItemMeta(f["id"], uri, "issue_thread", START, title)
    item = DiscussionItem(
        meta,
        title,
        composed.text,
        replace(turn_map, participants=verified),
        {"source_item_type": "issue_thread"},
    )
    src = source(org, namespace, "tracker", "linear")
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(src, f, item, ingested_format="markdown")
    return uri


async def _chat(
    src: KnowledgeSource,
    item_id: str,
    uri: str,
    item_type: str,
    title: str,
    lines: Sequence[tuple[str, str]],
    participants: Sequence[Participant],
    *,
    link: str = "",
    permissions: AccessList = UNREAD,
    numbers: Sequence[int] = (),
    modified: datetime | None = None,
) -> None:
    """Write a chat item of `item_type` at `uri` as its source's sync pass writes one: one
    message a line, each placed on the participant of its name and linked from `link`
    (`uri` when empty) by its number in `numbers` (1, 2, ... when empty)."""
    link = link or uri
    text, turns = "", []
    for n, (who, words) in enumerate(lines, 1):
        number = numbers[n - 1] if numbers else n
        paragraph = f"{who}: {words}"
        turns.append(
            Turn(
                turn_id=n,
                speaker=who,
                speaker_ref=speaker_ref(who, participants),
                offset_start_ms=None,
                offset_end_ms=None,
                said_at=START + timedelta(minutes=number),
                char_start=len(text),
                char_end=len(text) + len(paragraph),
                permalink=f"{link}?m={number}",
                asr_confidence=None,
            )
        )
        text += f"{paragraph}\n\n"
    tm = TurnMap(
        kind="chat",
        item_type=item_type,
        item_time=START,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic="",
        participants=tuple(participants),
        turns=tuple(turns),
        low_confidence=(),
        confidence_available=False,
    )
    f = {
        "id": item_id,
        "name": title,
        "modifiedTime": (modified or START).isoformat().replace("+00:00", "Z"),
    }
    meta = ItemMeta(item_id, uri, item_type, START, title)
    item = DiscussionItem(meta, title, text, tm, {"source_item_type": item_type})
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(
            src, f, item, ingested_format="markdown", permissions=permissions
        )


async def rendered_thread(
    src: KnowledgeSource,
    messages: Sequence[Mapping[str, Any]],
    people: Mapping[str, slack.Person],
    *,
    team: str,
    channel: str,
    channel_name: str,
) -> str:
    """Write the Slack thread `messages`, the first its parent, as the Slack sync renders
    and writes one, each turn with its author kind; its address."""
    ts = str(messages[0]["ts"])
    rendered = slack.render(
        messages,
        item_type="slack_thread",
        channel_id=channel,
        channel_name=channel_name,
        team_url="https://acme.slack.com/",
        thread_ts=ts,
        people=people,
    )
    assert rendered is not None
    uri = slack.thread_address(team, channel, ts)
    title = slack.thread_title(channel_name, rendered.first_at)
    f = {"id": f"{channel}/{ts}", "name": title, "modifiedTime": rendered.last_at.isoformat()}
    meta = slack.rendered_meta(
        rendered,
        item_id=f["id"],
        address=uri,
        title=title,
        channel_id=channel,
        channel_name=channel_name,
        thread_ts=ts,
    )
    metadata = {"source_item_type": "slack_thread", "source_channel_id": channel}
    item = DiscussionItem(meta, title, rendered.text, rendered.turn_map, metadata)
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(
            src, f, item, ingested_format="slack", description=f"Slack thread in #{channel_name}"
        )
    return uri


async def mined(
    org: str,
    namespace: str,
    doc_namespace: str,
    uri: str,
    *,
    scenario: str,
    speaker: str,
    words: str,
    turn_id: int,
) -> tuple[str, str]:
    """A decision the extractor holds in `namespace`, mined from the transcript `uri` of
    `doc_namespace` at revision 1, its outcome and one quote being `speaker`'s turn
    `turn_id`: (memory key, memory id)."""
    outcome = f"{speaker}: {words}"
    citation = f"knowledge:{doc_namespace}/{uri}#{scenario}"
    key = await _lineage.record_as_extractor(org, namespace, citation, scenario, outcome)
    quote = Quote(words, turn_id, speaker, None, None, None, "")
    await _lineage.record_mined(org, namespace, key, doc_namespace, uri, scenario, quote)
    return key, str((await _lineage.rows(org, namespace))[key]["memory_id"])


def call(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )


def post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    """The op's answer, which must be a 200."""
    r = call(url, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    answer: dict[str, Any] = r.json()
    return answer


def finished(url: str, token: str, org: str, erasure_id: str) -> dict[str, Any]:
    """The saga's status once it ended."""
    status: dict[str, Any] = {}

    def done() -> bool:
        status.update(post(url, token, "erasure.status", {"org": org, "erasure_id": erasure_id}))
        return status.get("status") in ("completed", "failed", "abandoned")

    # The census waits for writes that read the entries before the suppression step.
    wait_until(done, max_wait=420, interval=2, description="the speaker saga's end")
    return status
