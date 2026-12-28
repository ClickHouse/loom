"""The native readers map each client's answer to an item state, and each typed error to a
state or to why nothing was read; the slack reader against a Slack API in memory, the
others with their client functions replaced. No network."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import pytest

from server.clients import gdrive, linear, notion, slack
from server.clients.upstream_draw import DrawScope
from server.core.datetimes import parse_iso_aware
from server.core.errors import AuthInsufficientError
from server.knowledge.app import connected_accounts, read_item, source_sync
from server.knowledge.app import read_item_native as native
from server.knowledge.app.read_item import ItemRead, ReadOptions, ReadUnavailable
from server.knowledge.domain import access_list
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.kinds import linear as linear_kind
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, mirror_uri
from tests.unit.connected_account_fake import checked, connect
from tests.unit.slack_fake import TEAM, TOKEN, FakeSlack, refused

CHANNEL = "C0123ABCD"
PARENT = "1700000000.000100"
REPLY = "1700000300.000200"
EARLIER = "1690000000.000100"
THREAD = slack_domain.thread_address(TEAM, CHANNEL, PARENT)
PROJECT = "0f3c2b1a-1111-4222-8333-444455556666"
DOC_ID = "9a8b7c6d-1111-4222-8333-444455556666"
PAGE_ID = "1c2d3e4f-1111-4222-8333-444455556666"
FILE_ID = "file-abc_123"


def _opts(**over: Any) -> ReadOptions:
    values: dict[str, Any] = {
        "text": False,
        "deadline": time.monotonic() + 5,
        "credential": "key-acme",
    }
    values.update(over)
    return ReadOptions(**values)


def _source(kind: str, **over: Any) -> KnowledgeSource:
    items = {
        "slack": [{"type": "channel", "id": CHANNEL, "read_from": "2026-01-01T00:00:00+00:00"}],
        "linear": [{"type": "project", "id": PROJECT}],
    }.get(kind, [])
    return KnowledgeSource("acme", "team", f"{kind}-docs", kind, "src-1", items=items, **over)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, draw_scope: DrawScope) -> FakeSlack:
    fake = FakeSlack().install(monkeypatch)
    fake.channel(CHANNEL, "eng")
    return fake


# --- slack -------------------------------------------------------------------------------


async def test_a_thread_reads_its_newest_reply_from_its_parent(fake: FakeSlack) -> None:
    """The parent says the newest reply, as the sync stamps the copy: one message of one
    request, however long the thread."""
    fake.threads[(CHANNEL, PARENT)] = [
        {"ts": PARENT, "text": "question", "reply_count": 2, "latest_reply": REPLY},
        {"ts": "1700000100.000100", "text": "first answer"},
        {"ts": REPLY, "text": "answer"},
    ]
    opts = _opts(credential=TOKEN, stored={"reply_count": "2", "message_count": "3", "read_at": ""})
    got = await native.slack_thread_item(_source("slack"), THREAD, opts)
    at = slack_domain.parse_ts(REPLY)
    assert at is not None
    assert got == ItemRead(
        state="present",
        revision=source_sync.stamp_of(at),
        source_modified_at=at,
    )
    [request] = fake.requests
    assert request.url.params["limit"] == "1"


async def test_a_thread_with_no_reply_reads_its_parents_time(fake: FakeSlack) -> None:
    fake.threads[(CHANNEL, PARENT)] = [{"ts": PARENT, "text": "question"}]
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    at = slack_domain.parse_ts(PARENT)
    assert at is not None
    assert got == ItemRead(
        state="present",
        revision=source_sync.stamp_of(at),
        source_modified_at=at,
    )


async def test_a_thread_outside_the_sources_channels_reads_no_access(fake: FakeSlack) -> None:
    elsewhere = slack_domain.thread_address(TEAM, "C9999ZZZZ", PARENT)
    got = await native.slack_thread_item(_source("slack"), elsewhere, _opts(credential=TOKEN))
    assert got == ItemRead(state="no_access")
    assert fake.requests == []


async def test_a_deleted_thread_reads_gone(fake: FakeSlack) -> None:
    """Not found, its parent gone from the channel's history too, and Slack still returns
    an older message of the channel: the evidence a turn removes the copy on."""
    fake.messages[CHANNEL] = [{"ts": EARLIER, "text": "before"}]
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    assert got == ItemRead(state="gone", status="deleted")
    assert fake.methods() == [
        "conversations.replies",
        "conversations.history",
        "conversations.history",
    ]


async def test_a_thread_below_slacks_history_reads_unknown(fake: FakeSlack) -> None:
    """Slack stopped returning the channel's history from before a later time: no message
    older than the thread comes back, and the sync keeps the copy, so never `gone`."""
    fake.threads[(CHANNEL, PARENT)] = [{"ts": PARENT, "text": "question"}]
    fake.messages[CHANNEL] = [{"ts": EARLIER, "text": "before"}, {"ts": PARENT, "text": "q"}]
    fake.history_floor[CHANNEL] = "1710000000.000000"
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    assert got == ItemRead(state="unknown")


async def test_a_thread_whose_channel_is_gone_reads_unknown(fake: FakeSlack) -> None:
    """A channel Slack no longer finds is the channel's failure, never the thread's
    deletion, as a turn takes it."""
    elsewhere = "C0999ZZZZ"
    items = [{"type": "channel", "id": elsewhere}]
    src = KnowledgeSource("acme", "team", "slack-docs", "slack", "src-1", items=items)
    address = slack_domain.thread_address(TEAM, elsewhere, PARENT)
    got = await native.slack_thread_item(src, address, _opts(credential=TOKEN))
    assert got == ItemRead(state="unknown")


async def test_a_thread_whose_parent_stays_reads_unknown(fake: FakeSlack) -> None:
    """A not-found the history does not confirm is never `gone`."""
    fake.messages[CHANNEL] = [{"ts": PARENT, "text": "question"}]
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    assert got == ItemRead(state="unknown")


# When the copy was read: after the parent and its replies, before any edit below.
READ_AT = "2023-11-14T22:20:00.000Z"
EDITED_AFTER = "1700000500.000000"
EDITED_BEFORE = "1700000100.000000"


@pytest.mark.parametrize(
    ("parent", "copy", "changed"),
    [
        # The parent was deleted and the copy still holds it (two messages, one reply):
        # the sync writes the thread again without it, at the same revision.
        ({"subtype": "tombstone", "reply_count": 1}, (1, 2), True),
        # The copy was written again without the deleted parent: nothing left to write.
        ({"subtype": "tombstone", "reply_count": 1}, (1, 1), False),
        # The parent was edited after the copy was read.
        ({"reply_count": 1, "edited": {"ts": EDITED_AFTER}}, (1, 2), True),
        ({"reply_count": 1, "edited": {"ts": EDITED_BEFORE}}, (1, 2), False),
        # A middle reply was deleted: the newest reply, and so the revision, stay.
        ({"reply_count": 1}, (2, 3), True),
    ],
)
async def test_a_thread_reads_changed_on_the_syncs_own_refetch_test(
    fake: FakeSlack, parent: dict[str, Any], copy: tuple[int, int], changed: bool
) -> None:
    """At the copy's revision, a thread reads changed exactly when a turn would fetch it
    again against the copy's reply count, message count and read time."""
    fake.threads[(CHANNEL, PARENT)] = [
        {"ts": PARENT, "text": "question", "latest_reply": REPLY, **parent},
        {"ts": REPLY, "text": "answer"},
    ]
    replies, messages = copy
    # The strings the sync's own read of its copies answers.
    stored = {"reply_count": str(replies), "message_count": str(messages), "read_at": READ_AT}
    opts = _opts(credential=TOKEN, stored=stored)
    got = await native.slack_thread_item(_source("slack"), THREAD, opts)
    at = slack_domain.parse_ts(REPLY)
    assert at is not None
    assert got == ItemRead(
        state="present", revision=source_sync.stamp_of(at), source_modified_at=at, changed=changed
    )


async def test_a_throttled_thread_reads_rate_limited_with_the_wait(fake: FakeSlack) -> None:
    fake.queue("conversations.replies", httpx.Response(429, headers={"Retry-After": "30"}))
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    assert got == ReadUnavailable("rate_limited", 30.0)


@pytest.mark.parametrize("error", ["invalid_auth", "not_in_channel"])
async def test_a_refused_token_reads_credential(fake: FakeSlack, error: str) -> None:
    fake.queue("conversations.replies", refused(error))
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    assert got == ReadUnavailable("credential")


async def test_a_thread_past_the_answer_bound_reads_unknown(
    fake: FakeSlack, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.threads[(CHANNEL, PARENT)] = [{"ts": PARENT, "text": "question"}]
    monkeypatch.setattr(slack, "_MAX_BODY", 8)
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    assert got == ItemRead(state="unknown")


@pytest.mark.parametrize(
    "answer",
    [httpx.Response(500), refused("fatal_error"), refused("internal_error")],
)
async def test_a_failing_thread_read_reads_unavailable(
    fake: FakeSlack, answer: httpx.Response
) -> None:
    fake.queue("conversations.replies", answer)
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    assert got == ReadUnavailable("unavailable")


async def test_a_thread_without_a_token_reads_credential(fake: FakeSlack) -> None:
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=None))
    assert got == ReadUnavailable("credential")
    assert fake.requests == []


# --- linear ------------------------------------------------------------------------------


def _linear(
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, Any] | Exception,
    doc: dict[str, Any] | Exception | None = None,
) -> list[str]:
    calls: list[str] = []

    async def document_reach(key: Any, document_id: str) -> dict[str, Any]:
        calls.append("state")
        if isinstance(state, Exception):
            raise state
        return state

    async def document(key: Any, document_id: str, *, max_bytes: int) -> dict[str, Any]:
        calls.append("document")
        if isinstance(doc, Exception):
            raise doc
        return doc or {}

    monkeypatch.setattr(linear, "document_reach", document_reach)
    monkeypatch.setattr(linear, "document", document)
    return calls


_LINEAR_STATE = {
    "project": {"id": PROJECT},
    "updatedAt": "2026-02-01T10:00:00.000Z",
    "url": "https://linear.example.com/acme/document/plan",
}


async def test_a_linear_document_reads_its_update_and_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _linear(monkeypatch, _LINEAR_STATE, {"content": "# Plan"})
    got = await native.linear_document_item(
        _source("linear"), _LINEAR_STATE["url"], _opts(text=True, upstream_id=DOC_ID)
    )
    assert isinstance(got, ItemRead)
    assert (got.state, got.revision, got.permalink, got.text) == (
        "present",
        "2026-02-01T10:00:00.000Z",
        _LINEAR_STATE["url"],
        "# Plan",
    )
    assert got.source_modified_at is not None
    assert calls == ["state", "document"]


@pytest.mark.parametrize(
    "over",
    [
        {},  # no text asked for: a permission recheck
        {"text": True, "stored_revision": "2026-02-01T10:00:00.000Z"},  # unchanged
    ],
)
async def test_a_linear_document_reads_no_content_it_does_not_need(
    monkeypatch: pytest.MonkeyPatch, over: dict[str, Any]
) -> None:
    calls = _linear(monkeypatch, _LINEAR_STATE, {"content": "# Plan"})
    got = await native.linear_document_item(
        _source("linear"), _LINEAR_STATE["url"], _opts(upstream_id=DOC_ID, **over)
    )
    assert isinstance(got, ItemRead)
    assert (got.state, got.revision, got.text) == ("present", "2026-02-01T10:00:00.000Z", None)
    assert calls == ["state"]


@pytest.mark.parametrize(
    "error",
    [
        linear.TooLarge("document", "too_large"),
        linear.NotFound("document", "not_found"),
        linear.LinearError("document", "forbidden", kind="forbidden"),
        linear.CredentialRefused("document", "http_401", status=401),
        linear.RateLimited("document", "rate_limited", status=429),
        linear.LinearError("document", "http_500", status=500),
    ],
)
async def test_a_linear_document_whose_text_fails_keeps_its_state(
    monkeypatch: pytest.MonkeyPatch, error: linear.LinearError
) -> None:
    """The state was read present: a failure of the text call after it drops the text,
    and never reads the document gone, refused or unavailable."""
    calls = _linear(monkeypatch, _LINEAR_STATE, error)
    got = await native.linear_document_item(
        _source("linear"), _LINEAR_STATE["url"], _opts(text=True, upstream_id=DOC_ID)
    )
    assert isinstance(got, ItemRead)
    assert (got.state, got.revision, got.permalink, got.text) == (
        "present",
        "2026-02-01T10:00:00.000Z",
        _LINEAR_STATE["url"],
        None,
    )
    assert calls == ["state", "document"]


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"trashed": True}, ItemRead(state="gone", status="deleted")),
        ({"archivedAt": "2026-02-01T10:00:00Z"}, ItemRead(state="gone", status="archived")),
        ({"project": {"id": "another"}}, ItemRead(state="moved")),
        (linear.NotFound("document", "not_found"), ItemRead(state="gone", status="deleted")),
        (
            linear.RateLimited("document", "rate_limited", status=429),
            ReadUnavailable("rate_limited"),
        ),
        (
            linear.CredentialRefused("document", "http_401", status=401),
            ReadUnavailable("credential"),
        ),
        (
            linear.LinearError("document", "forbidden", kind="forbidden"),
            ItemRead(state="no_access"),
        ),
        (linear.LinearError("document", "http_500", status=500), ReadUnavailable("unavailable")),
    ],
)
async def test_a_linear_document_state(
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, Any] | Exception,
    expected: ItemRead | ReadUnavailable,
) -> None:
    calls = _linear(monkeypatch, state)
    got = await native.linear_document_item(
        _source("linear"), "https://linear.example.com/acme/document/x", _opts(upstream_id=DOC_ID)
    )
    assert got == expected
    # Out of the source's projects, nothing but its state is read.
    assert calls == ["state"]


async def test_a_linear_copy_with_no_document_id_reads_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _linear(monkeypatch, {"project": {"id": PROJECT}})
    got = await native.linear_document_item(
        _source("linear"), "https://linear.example.com/acme/document/x", _opts(upstream_id="x")
    )
    assert got == ItemRead(state="unknown") and calls == []


# --- linear issues -----------------------------------------------------------------------

ISSUE_ID = "3c4d5e6f-1111-4222-8333-444455556666"
TEAM_ID = "7e8f9a0b-1111-4222-8333-444455556666"
ISSUE_ADDRESS = linear_kind.address("org-1", "issue", ISSUE_ID)
ISSUE_UPDATED = "2026-02-01T10:00:00.000Z"
ATTESTED = {
    "private_teams": {"access": "namespace"},
    "private_teams_attested": {"at": "2026-01-01T00:00:00Z", "sha256": "ab" * 32},
}


def _team_source(**over: Any) -> KnowledgeSource:
    over.setdefault("items", [{"type": "team", "id": TEAM_ID}])
    return KnowledgeSource("acme", "team", "tracker", "linear", "src-1", **over)


def _issue_state(*comments: str, **over: Any) -> dict[str, Any]:
    """An issue as its state read answers it, its comments' change times newest first."""
    return {
        "id": ISSUE_ID,
        "trashed": False,
        "archivedAt": None,
        "updatedAt": ISSUE_UPDATED,
        "url": "https://linear.example.com/acme/issue/ENG-7/login-fails",
        "team": {"id": TEAM_ID, "visibility": "public"},
        "comments": {"nodes": [{"updatedAt": at} for at in comments[:1]]},
        **over,
    }


def _linear_issue(monkeypatch: pytest.MonkeyPatch, state: dict[str, Any] | Exception) -> list[str]:
    asked: list[str] = []

    async def issue_state(key: Any, issue_id: str) -> dict[str, Any]:
        asked.append(issue_id)
        if isinstance(state, Exception):
            raise state
        return state

    monkeypatch.setattr(linear, "issue_state", issue_state)
    return asked


@pytest.mark.parametrize(
    ("address", "binds"),
    [
        (ISSUE_ADDRESS, True),
        (mirror_uri(ISSUE_ADDRESS, "src-1"), True),  # a source's own copy
        ("https://linear.example.com/acme/document/plan-1c2d", True),
        (linear_kind.address("org-1", "project", ISSUE_ID), False),
        (linear_kind.address("org-1", "project-update", ISSUE_ID), False),
        (linear_kind.address("org-1", "customer-request", ISSUE_ID), False),
    ],
)
def test_the_linear_reader_binds_an_issue_and_a_document(address: str, binds: bool) -> None:
    entry = read_item.reader_for("linear")
    assert entry is not None and entry.binds(address) is binds


async def test_a_linear_issue_reads_its_change_and_link_in_one_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read through the kind's registered reader, as a fresh read reads it, with nothing
    asked of the document reader."""
    asked = _linear_issue(monkeypatch, _issue_state())
    calls = _linear(monkeypatch, _LINEAR_STATE)
    entry = read_item.reader_for("linear")
    assert entry is not None
    opts = _opts(upstream_id=ISSUE_ID, stored_revision=ISSUE_UPDATED)
    got = await entry.reader(_team_source(), ISSUE_ADDRESS, opts)
    assert got == ItemRead(
        state="present",
        revision=ISSUE_UPDATED,
        source_modified_at=parse_iso_aware(ISSUE_UPDATED),
        permalink="https://linear.example.com/acme/issue/ENG-7/login-fails",
    )
    assert (asked, calls) == ([ISSUE_ID], [])


COMMENTED = "2026-02-02T10:00:00.000Z"
LATER = "2026-02-03T10:00:00.000Z"


@pytest.mark.parametrize(
    ("state", "stored", "recorded", "revision"),
    [
        # A team's first turn stamps the copy with the issue's own change and records its
        # later comment, which no comment stream named: unchanged.
        (_issue_state(COMMENTED), ISSUE_UPDATED, COMMENTED, ISSUE_UPDATED),
        # The comment stream moved the copy's revision to its comment.
        (_issue_state(COMMENTED), COMMENTED, COMMENTED, COMMENTED),
        # A comment changed since the copy recorded its newest one.
        (_issue_state(LATER), ISSUE_UPDATED, COMMENTED, LATER),
        # The first comment on an issue whose copy recorded none.
        (_issue_state(COMMENTED), ISSUE_UPDATED, "", COMMENTED),
        # The issue changed since the copy.
        (_issue_state(COMMENTED, updatedAt=LATER), COMMENTED, COMMENTED, LATER),
        # The newest comment was deleted: the copy's revision stays, as a turn keeps it.
        (_issue_state(), COMMENTED, COMMENTED, COMMENTED),
        # A copy that recorded no comment change compares the issue's own time alone.
        (_issue_state(LATER), ISSUE_UPDATED, None, ISSUE_UPDATED),
        (_issue_state(COMMENTED, updatedAt=LATER), ISSUE_UPDATED, None, LATER),
    ],
)
async def test_a_linear_issue_reads_the_revision_its_turn_stamps(
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, Any],
    stored: str,
    recorded: str | None,
    revision: str,
) -> None:
    _linear_issue(monkeypatch, state)
    kept = {} if recorded is None else {"commented_at": recorded}
    opts = _opts(upstream_id=ISSUE_ID, stored_revision=stored, stored=kept)
    got = await native.linear_issue_item(_team_source(), ISSUE_ADDRESS, opts)
    assert isinstance(got, ItemRead)
    assert (got.state, got.revision, got.source_modified_at) == (
        "present",
        revision,
        parse_iso_aware(revision),
    )


async def test_a_linear_issue_reads_its_revision_under_the_source_s_history_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy written under other history fields reads changed, as its turn writes it
    again; one under the fields in effect reads unchanged."""
    _linear_issue(monkeypatch, _issue_state())
    fields = ["status", "title"]
    src = _team_source(kind_options={"issue_event_fields": fields})
    digest = linear_kind.history_digest(fields)
    for stored, revision in (
        (ISSUE_UPDATED, f"{ISSUE_UPDATED}#{digest}"),
        (f"{ISSUE_UPDATED}#{digest}", f"{ISSUE_UPDATED}#{digest}"),
    ):
        opts = _opts(upstream_id=ISSUE_ID, stored_revision=stored)
        got = await native.linear_issue_item(src, ISSUE_ADDRESS, opts)
        assert isinstance(got, ItemRead)
        assert (got.revision, got.source_modified_at) == (revision, parse_iso_aware(ISSUE_UPDATED))


@pytest.mark.parametrize(
    ("metadata", "kept"),
    [
        ({"source_commented_at": COMMENTED}, {"commented_at": COMMENTED}),
        ({"source_commented_at": ""}, {"commented_at": ""}),  # written with no comment
        ({"source_revision": ISSUE_UPDATED}, {}),  # written without the field
    ],
)
def test_a_linear_copy_hands_its_reader_the_comment_change_it_recorded(
    metadata: dict[str, Any], kept: dict[str, str]
) -> None:
    entry = read_item.reader_for("linear")
    assert entry is not None and entry.stored(metadata) == kept


@pytest.mark.parametrize(
    ("state", "src", "expected"),
    [
        (_issue_state(trashed=True), _team_source(), ItemRead(state="gone", status="deleted")),
        # In a team the source does not read: nothing of it is answered.
        (
            _issue_state(team={"id": "another", "visibility": "public"}),
            _team_source(),
            ItemRead(state="moved"),
        ),
        (_issue_state(team=None), _team_source(), ItemRead(state="moved")),
        # A workspace item that reads no issues.
        (
            _issue_state(),
            _team_source(items=[{"type": "workspace", "include": ["projects"]}]),
            ItemRead(state="moved"),
        ),
        # Private now, on a source that withholds private teams.
        (
            _issue_state(team={"id": TEAM_ID, "visibility": "private"}),
            _team_source(),
            ItemRead(state="moved"),
        ),
        (
            _issue_state(archivedAt=LATER),
            _team_source(kind_options={"archived": "retire"}),
            ItemRead(state="gone", status="archived"),
        ),
        (
            linear.NotFound("issue", "not_found"),
            _team_source(),
            ItemRead(state="gone", status="deleted"),
        ),
        (
            linear.RateLimited("issue", "rate_limited", status=429),
            _team_source(),
            ReadUnavailable("rate_limited"),
        ),
        (
            linear.CredentialRefused("issue", "http_401", status=401),
            _team_source(),
            ReadUnavailable("credential"),
        ),
        (
            linear.LinearError("issue", "forbidden", kind="forbidden"),
            _team_source(),
            ItemRead(state="no_access"),
        ),
        (
            linear.LinearError("issue", "http_500", status=500),
            _team_source(),
            ReadUnavailable("unavailable"),
        ),
    ],
)
async def test_a_linear_issue_state(
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, Any] | Exception,
    src: KnowledgeSource,
    expected: ItemRead | ReadUnavailable,
) -> None:
    _linear_issue(monkeypatch, state)
    opts = _opts(upstream_id=ISSUE_ID, stored_revision=ISSUE_UPDATED)
    assert await native.linear_issue_item(src, ISSUE_ADDRESS, opts) == expected


@pytest.mark.parametrize(
    ("state", "src", "status"),
    [
        # Archived, on a source that keeps archived issues marked.
        (_issue_state(archivedAt=LATER), _team_source(), "archived"),
        # Any team on a workspace item that reads issues.
        (_issue_state(), _team_source(items=[{"type": "workspace"}]), None),
        # A private team, on a source whose namespace readers a person attested.
        (
            _issue_state(team={"id": TEAM_ID, "visibility": "private"}),
            _team_source(kind_options=ATTESTED),
            None,
        ),
    ],
)
async def test_a_linear_issue_the_source_reads_is_present(
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, Any],
    src: KnowledgeSource,
    status: str | None,
) -> None:
    _linear_issue(monkeypatch, state)
    opts = _opts(upstream_id=ISSUE_ID, stored_revision=ISSUE_UPDATED)
    got = await native.linear_issue_item(src, ISSUE_ADDRESS, opts)
    assert isinstance(got, ItemRead) and (got.state, got.status) == ("present", status)


@pytest.mark.parametrize(("upstream_id", "credential"), [("ENG-7", "key-acme"), (ISSUE_ID, "")])
async def test_a_linear_issue_read_sends_nothing_it_cannot_ask(
    monkeypatch: pytest.MonkeyPatch, upstream_id: str, credential: str
) -> None:
    """A copy whose upstream id is no issue id reads `unknown`, and a source with no
    credential `credential`, with nothing sent."""
    asked = _linear_issue(monkeypatch, _issue_state())
    opts = _opts(upstream_id=upstream_id, credential=credential)
    got = await native.linear_issue_item(_team_source(), ISSUE_ADDRESS, opts)
    assert got == (ItemRead(state="unknown") if credential else ReadUnavailable("credential"))
    assert asked == []


# --- a linear project document on a team or workspace source ----------------------------

OTHER_TEAM = "5a6b7c8d-1111-4222-8333-444455556666"
PUBLIC = (TEAM_ID, "public")
PRIVATE = (TEAM_ID, "private")
ELSEWHERE = (OTHER_TEAM, "public")
DOC_UPDATED = "2026-02-01T10:00:00.000Z"
DOC_LINK = "https://linear.example.com/acme/document/plan"


def _document_reach(
    *teams: tuple[str, str], more: bool = False, paged: bool = True
) -> dict[str, Any]:
    """A document as its reach read answers it, its project reached by `teams` (each an id
    and a visibility), `more` when the project has teams past those; without the teams'
    page info unless `paged`."""
    nodes = [{"id": team_id, "visibility": visibility} for team_id, visibility in teams]
    page: dict[str, Any] = {"nodes": nodes}
    if paged:
        page["pageInfo"] = {"hasNextPage": more}
    project = {"id": PROJECT, "teams": page}
    return {"project": project, "updatedAt": DOC_UPDATED, "url": DOC_LINK}


# A reach read whose project names no teams.
UNTEAMED = {"project": {"id": PROJECT}, "updatedAt": DOC_UPDATED, "url": DOC_LINK}


@pytest.mark.parametrize(
    ("state", "src", "expected"),
    [
        # A project item reads its project's documents, whatever teams reach it.
        (_document_reach(ELSEWHERE), _source("linear"), "present"),
        # A team item that reads documents by default, or names them, and reaches it.
        (_document_reach(PUBLIC), _team_source(), "present"),
        (
            _document_reach(ELSEWHERE, PUBLIC),
            _team_source(items=[{"type": "team", "id": TEAM_ID, "include": ["documents"]}]),
            "present",
        ),
        # Any public team on a workspace item that reads documents.
        (_document_reach(ELSEWHERE), _team_source(items=[{"type": "workspace"}]), "present"),
        # A private team, on a source whose namespace readers a person attested.
        (_document_reach(PRIVATE), _team_source(kind_options=ATTESTED), "present"),
        # The first page of teams names one the source reads: the rest cannot undo it, nor
        # an answer without page info.
        (_document_reach(PUBLIC, more=True), _team_source(), "present"),
        (_document_reach(PUBLIC, paged=False), _team_source(), "present"),
        # Moved to a project out of the source's teams, or one no team reaches.
        (_document_reach(ELSEWHERE), _team_source(), "moved"),
        (_document_reach(), _team_source(), "moved"),
        (_document_reach(), _team_source(items=[{"type": "workspace"}]), "moved"),
        # A team or workspace item that does not read documents.
        (
            _document_reach(PUBLIC),
            _team_source(items=[{"type": "team", "id": TEAM_ID, "include": ["issues"]}]),
            "moved",
        ),
        (
            _document_reach(ELSEWHERE),
            _team_source(items=[{"type": "workspace", "include": ["issues"]}]),
            "moved",
        ),
        # A private team the source withholds, named by a team item or on a workspace.
        (_document_reach(PRIVATE), _team_source(), "moved"),
        (_document_reach(PRIVATE), _team_source(items=[{"type": "workspace"}]), "moved"),
        # A private team on a source in the mirror, whose document copies admit anyone.
        (
            _document_reach(PRIVATE),
            _team_source(
                access=MIRRORED_ACCESS, kind_options={"private_teams": {"access": "members"}}
            ),
            "moved",
        ),
        # More teams than were read, none of them one the source reads, or an answer that
        # does not say whether more follow or names no teams: no evidence.
        (_document_reach(ELSEWHERE, more=True), _team_source(), "unknown"),
        (_document_reach(ELSEWHERE, paged=False), _team_source(), "unknown"),
        (UNTEAMED, _team_source(), "unknown"),
        (UNTEAMED, _team_source(items=[{"type": "workspace"}]), "unknown"),
    ],
)
async def test_a_linear_document_is_in_reach_while_a_team_the_source_reads_reaches_it(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, Any], src: KnowledgeSource, expected: str
) -> None:
    """A team or workspace source reads a project's documents through the project's teams,
    as its documents stream does (`kinds.linear.set_filter`); a project item reads its own
    project's. Nothing but the state is read."""
    calls = _linear(monkeypatch, state)
    got = await native.linear_document_item(src, DOC_LINK, _opts(upstream_id=DOC_ID))
    assert isinstance(got, ItemRead) and got.state == expected
    if expected == "present":
        assert got == ItemRead(
            state="present",
            revision=DOC_UPDATED,
            source_modified_at=parse_iso_aware(DOC_UPDATED),
            permalink=DOC_LINK,
        )
    else:
        assert got == ItemRead(state=got.state)  # its state and nothing else
    assert calls == ["state"]


ARCHIVED_AT = "2026-02-02T10:00:00.000Z"
ARCHIVED_PRESENT = ItemRead(
    state="present",
    revision=DOC_UPDATED,
    source_modified_at=parse_iso_aware(DOC_UPDATED),
    status="archived",
    permalink=DOC_LINK,
)


@pytest.mark.parametrize(
    ("teams", "src", "expected"),
    [
        # A team or workspace source's turn keeps the copy, marked archived: on a team item
        # that reads documents and no issues too, and on a source that retires archived
        # issues, since that option applies to issues alone.
        ((PUBLIC,), _team_source(), ARCHIVED_PRESENT),
        ((ELSEWHERE,), _team_source(items=[{"type": "workspace"}]), ARCHIVED_PRESENT),
        (
            (PUBLIC,),
            _team_source(items=[{"type": "team", "id": TEAM_ID, "include": ["documents"]}]),
            ARCHIVED_PRESENT,
        ),
        ((PUBLIC,), _team_source(kind_options={"archived": "retire"}), ARCHIVED_PRESENT),
        # Out of its reach, it is moved first.
        ((ELSEWHERE,), _team_source(), ItemRead(state="moved")),
        # A project item's turn retires it.
        ((PUBLIC,), _source("linear"), ItemRead(state="gone", status="archived")),
    ],
)
async def test_an_archived_linear_document_reads_as_its_turn_keeps_it(
    monkeypatch: pytest.MonkeyPatch,
    teams: tuple[tuple[str, str], ...],
    src: KnowledgeSource,
    expected: ItemRead,
) -> None:
    calls = _linear(monkeypatch, {**_document_reach(*teams), "archivedAt": ARCHIVED_AT})
    got = await native.linear_document_item(src, DOC_LINK, _opts(upstream_id=DOC_ID))
    assert got == expected
    assert calls == ["state"]


async def test_the_reach_read_asks_for_the_projects_teams_archived_ones_too(
    monkeypatch: pytest.MonkeyPatch, draw_scope: DrawScope
) -> None:
    """The fresh read's own query asks for the project's first 50 teams, archived ones too,
    as a turn lists teams; the state read the turn's lookup and the live search's
    revalidation send asks for no teams. Each sends the document's id alone."""
    sent: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {"document": {"id": DOC_ID}}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(linear, "get_client", lambda: client)
    await linear.document_reach("key-acme", DOC_ID)
    await linear.document_state("key-acme", DOC_ID)
    reach, state = (" ".join(body["query"].split()) for body in sent)
    assert reach.startswith("query DocumentReach(")
    assert (
        "project { id teams(first: 50, includeArchived: true) "
        "{ nodes { id visibility } pageInfo { hasNextPage } } }"
    ) in reach
    assert state.startswith("query DocumentState(") and "teams" not in state
    assert [body["variables"] for body in sent] == [{"id": DOC_ID}, {"id": DOC_ID}]


# --- notion ------------------------------------------------------------------------------


def _notion(
    monkeypatch: pytest.MonkeyPatch,
    page: dict[str, Any] | Exception,
    blocks: Exception | None = None,
) -> list[str]:
    calls: list[str] = []

    async def read_page(token: Any, page_id: str) -> dict[str, Any]:
        calls.append("page")
        if isinstance(page, Exception):
            raise page
        return page

    async def page_blocks(token: Any, page_id: str, *, max_requests: int) -> list[dict[str, Any]]:
        calls.append("blocks")
        if blocks is not None:
            raise blocks
        return [
            {
                "type": "paragraph",
                "paragraph": {"rich_text": [{"plain_text": "Current text."}]},
            }
        ]

    monkeypatch.setattr(notion, "page", read_page)
    monkeypatch.setattr(notion, "page_blocks", page_blocks)
    return calls


_PAGE = {
    "last_edited_time": "2026-03-01T09:00:00.000Z",
    "url": "https://notion.example.com/Plan-1c2d",
    "properties": {"title": {"type": "title", "title": [{"plain_text": "Plan"}]}},
}


async def test_an_unchanged_notion_page_reads_no_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _notion(monkeypatch, _PAGE)
    got = await native.notion_page_item(
        _source("notion"),
        _PAGE["url"],
        _opts(text=True, upstream_id=PAGE_ID, stored_revision=_PAGE["last_edited_time"]),
    )
    assert isinstance(got, ItemRead)
    assert (got.state, got.revision, got.title, got.permalink, got.text) == (
        "present",
        _PAGE["last_edited_time"],
        "Plan",
        _PAGE["url"],
        None,
    )
    assert calls == ["page"]


async def test_a_changed_notion_page_reads_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _notion(monkeypatch, _PAGE)
    got = await native.notion_page_item(
        _source("notion"),
        _PAGE["url"],
        _opts(text=True, upstream_id=PAGE_ID, stored_revision="2026-01-01T00:00:00.000Z"),
    )
    assert isinstance(got, ItemRead) and got.text is not None
    assert "Current text." in got.text
    assert calls == ["page", "blocks"]


@pytest.mark.parametrize(
    "error",
    [
        notion.TooLarge("page: over the bound"),
        notion.NotFound("blocks: not found", status=404),
        notion.CredentialRefused("blocks: refused", status=403),
        notion.RateLimited("blocks: rate limited", status=429),
        notion.VendorError("blocks: failed", status=500),
    ],
)
async def test_a_notion_page_whose_blocks_fail_keeps_its_state(
    monkeypatch: pytest.MonkeyPatch, error: notion.VendorError
) -> None:
    """The state was read present: a failure of the blocks call after it drops the text,
    and never reads the page gone, refused or unavailable."""
    calls = _notion(monkeypatch, _PAGE, error)
    got = await native.notion_page_item(
        _source("notion"),
        _PAGE["url"],
        _opts(text=True, upstream_id=PAGE_ID, stored_revision="2026-01-01T00:00:00.000Z"),
    )
    assert isinstance(got, ItemRead)
    assert (got.state, got.revision, got.title, got.text) == (
        "present",
        _PAGE["last_edited_time"],
        "Plan",
        None,
    )
    assert calls == ["page", "blocks"]


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        ({**_PAGE, "in_trash": True}, ItemRead(state="gone", status="deleted")),
        (notion.NotFound("page: not found", status=404), ItemRead(state="gone", status="deleted")),
        (notion.RateLimited("page: rate limited", status=429), ReadUnavailable("rate_limited")),
        (notion.CredentialRefused("page: refused", status=403), ItemRead(state="no_access")),
        (notion.CredentialRefused("page: refused", status=401), ReadUnavailable("credential")),
        (notion.VendorError("page: failed", status=500), ReadUnavailable("unavailable")),
    ],
)
async def test_a_notion_page_state(
    monkeypatch: pytest.MonkeyPatch,
    page: dict[str, Any] | Exception,
    expected: ItemRead | ReadUnavailable,
) -> None:
    _notion(monkeypatch, page)
    got = await native.notion_page_item(_source("notion"), "", _opts(upstream_id=PAGE_ID))
    assert got == expected


# --- gdrive ------------------------------------------------------------------------------


def _gdrive(
    monkeypatch: pytest.MonkeyPatch,
    meta: dict[str, Any] | Exception,
    permissions: list[dict[str, Any]] | None = None,
    export: Exception | None = None,
) -> list[str]:
    calls: list[str] = []

    async def file_meta(token: Any, file_id: str) -> dict[str, Any]:
        calls.append("meta")
        if isinstance(meta, Exception):
            raise meta
        return meta

    async def file_permissions(token: Any, file_id: str) -> list[dict[str, Any]] | None:
        calls.append("permissions")
        return permissions

    async def export_markdown(token: Any, file_id: str, *, max_bytes: int) -> str:
        calls.append("export")
        if export is not None:
            raise export
        return "Current text."

    monkeypatch.setattr(gdrive, "file_meta", file_meta)
    monkeypatch.setattr(gdrive, "file_permissions", file_permissions)
    monkeypatch.setattr(gdrive, "export_markdown", export_markdown)
    return calls


_FILE = {
    "id": FILE_ID,
    "name": "Plan",
    "mimeType": "application/vnd.google-apps.document",
    "modifiedTime": "2026-03-01T09:00:00.000Z",
    "webViewLink": "https://docs.example.com/document/d/file-abc_123/edit",
}


def _mirrored(credential_mode: str = "shared") -> KnowledgeSource:
    return _source(
        "gdrive",
        access=MIRRORED_ACCESS,
        credential_mode=credential_mode,
        owner_subject="alice@example.com" if credential_mode == "connected" else "",
    )


async def test_a_mirrored_file_reads_its_current_list(monkeypatch: pytest.MonkeyPatch) -> None:
    permissions = [{"type": "user", "role": "reader", "emailAddress": "bob@example.com"}]
    calls = _gdrive(monkeypatch, _FILE, permissions)
    got = await native.gdrive_file_item(
        _mirrored(), "", _opts(upstream_id=FILE_ID, credential=checked())
    )
    assert isinstance(got, ItemRead)
    assert (got.state, got.title, got.revision) == ("present", "Plan", _FILE["modifiedTime"])
    assert got.access == access_list.AccessList(emails=("bob@example.com",))
    assert calls == ["meta", "permissions"]


async def test_a_file_whose_list_the_store_withholds_reads_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gdrive(monkeypatch, _FILE, None)
    got = await native.gdrive_file_item(
        _mirrored(), "", _opts(upstream_id=FILE_ID, credential=checked())
    )
    assert isinstance(got, ItemRead) and got.access == access_list.UNREAD


async def test_a_namespace_files_list_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _gdrive(monkeypatch, _FILE)
    got = await native.gdrive_file_item(
        _source("gdrive"),
        "",
        _opts(text=True, upstream_id=FILE_ID, credential=checked(), stored_revision="old"),
    )
    assert isinstance(got, ItemRead)
    assert (got.access, got.text) == (None, "Current text.")
    assert calls == ["meta", "export"]


@pytest.mark.parametrize(
    "error",
    [
        gdrive.TooLarge("export: over the bound"),
        gdrive.NotFound("export: not found", status=404),
        gdrive.CredentialRefused("export: refused", status=403),
        gdrive.RateLimited("export: rate limited", status=429),
        gdrive.VendorError("export: failed", status=500),
    ],
)
async def test_a_file_whose_export_fails_keeps_its_state(
    monkeypatch: pytest.MonkeyPatch, error: gdrive.VendorError
) -> None:
    """The state and the mirrored file's list were read: a failure of the export after
    them drops the text, and never reads the file gone, refused or unavailable."""
    permissions = [{"type": "user", "role": "reader", "emailAddress": "bob@example.com"}]
    calls = _gdrive(monkeypatch, _FILE, permissions, error)
    got = await native.gdrive_file_item(
        _mirrored(),
        "",
        _opts(text=True, upstream_id=FILE_ID, credential=checked(), stored_revision="old"),
    )
    assert isinstance(got, ItemRead)
    assert (got.state, got.revision, got.title, got.text) == (
        "present",
        _FILE["modifiedTime"],
        "Plan",
        None,
    )
    assert got.access == access_list.AccessList(emails=("bob@example.com",))
    assert calls == ["meta", "permissions", "export"]


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        ({**_FILE, "trashed": True}, ItemRead(state="gone", status="deleted")),
        (gdrive.NotFound("file: not found", status=404), ItemRead(state="gone", status="deleted")),
        (gdrive.RateLimited("file: rate limited", status=429), ReadUnavailable("rate_limited")),
        (gdrive.CredentialRefused("file: refused", status=403), ItemRead(state="no_access")),
        (gdrive.CredentialRefused("file: refused", status=401), ReadUnavailable("credential")),
        (gdrive.VendorError("file: failed", status=500), ReadUnavailable("unavailable")),
    ],
)
async def test_a_gdrive_file_state(
    monkeypatch: pytest.MonkeyPatch,
    meta: dict[str, Any] | Exception,
    expected: ItemRead | ReadUnavailable,
) -> None:
    _gdrive(monkeypatch, meta)
    got = await native.gdrive_file_item(
        _source("gdrive"), "", _opts(upstream_id=FILE_ID, credential=checked())
    )
    assert got == expected


async def test_a_copy_with_no_file_id_reads_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _gdrive(monkeypatch, _FILE)
    got = await native.gdrive_file_item(
        _source("gdrive"), "", _opts(upstream_id="", credential=checked())
    )
    assert got == ItemRead(state="unknown") and calls == []


# --- a connected account -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (AuthInsufficientError("the account no longer holds"), ReadUnavailable("credential")),
        (connected_accounts.unavailable(), ReadUnavailable("credential")),
        (TimeoutError("connected checkout expired"), ReadUnavailable("deadline")),
    ],
)
@pytest.mark.parametrize(
    ("kind", "upstream_id"), [("linear", DOC_ID), ("notion", PAGE_ID), ("gdrive", FILE_ID)]
)
async def test_an_account_that_fails_during_the_text_call_fails_the_read(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    upstream_id: str,
    error: Exception,
    expected: ReadUnavailable,
) -> None:
    """The account's standing, checked again around each call, is no client error: when it
    fails during the text call, after the state read present, the read fails closed."""
    src = _source(kind, credential_mode="connected", owner_subject="alice@example.com")
    calls = {
        "linear": _linear(monkeypatch, _LINEAR_STATE, error),
        "notion": _notion(monkeypatch, _PAGE, error),
        "gdrive": _gdrive(monkeypatch, _FILE, export=error),
    }[kind]
    connect(monkeypatch, src)
    entry = read_item.reader_for(kind)
    assert entry is not None
    opts = _opts(text=True, upstream_id=upstream_id, stored_revision="old", credential=None)
    assert await read_item.read_once(src, entry, "", opts) == expected
    assert len(calls) == 2  # the state, then the text call that failed
