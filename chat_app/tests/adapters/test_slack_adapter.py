"""The first platform's adapter against a mocked Web API and event connection."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from loom_chat_app import intake, inventory
from loom_chat_app.adapters.base import (
    POST_TYPE,
    ConversationInfo,
    ConversationRef,
    MessageRef,
    PlatformRateLimited,
    Posted,
    Prompt,
    Target,
    ThreadRef,
)
from loom_chat_app.adapters.slack import SlackAdapter, blocks, calls, events
from loom_chat_app.adapters.slack.calls import PlatformError, WebApi
from loom_chat_app.renderer import ir, markdown

Handler = Callable[[httpx.Request], httpx.Response]
OWN_BOT = "B-own"
METADATA = {
    "type": "loom_answer",
    "run_id": "run-1",
    "turn_id": "turn-1",
    "part": "answer",
    "seq": "1/1",
}


class Api:
    """A mocked Web API: each method's answers in order, and every request it took."""

    def __init__(self, **answers: list[httpx.Response] | Handler) -> None:
        self.answers = answers
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        method = request.url.path.rsplit("/", 1)[-1]
        answer = self.answers[method]
        return answer(request) if callable(answer) else answer.pop(0)

    def sent(self, method: str) -> list[dict[str, Any]]:
        """The arguments of each call of `method`."""
        out: list[dict[str, Any]] = []
        for r in self.requests:
            if r.url.path.endswith("/" + method):
                if r.method == "GET":
                    out.append({k: v[0] for k, v in parse_qs(r.url.query.decode()).items()})
                elif r.headers["Content-Type"].startswith("application/json"):
                    out.append(json.loads(r.content))
                else:
                    out.append({k: v[0] for k, v in parse_qs(r.content.decode()).items()})
        return out


def ok(**body: Any) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, **body})


def adapter(api: Api) -> SlackAdapter:
    client = httpx.AsyncClient(transport=httpx.MockTransport(api))
    return SlackAdapter(WebApi("bot-token", "app-token", client=client))


def answer(text: str) -> ir.Rendered:
    blocks = tuple(markdown.parse(text, []))
    [rendered] = inventory.render_parts(adapter(Api()), "answer", [blocks], {"answer": text})
    return rendered


async def test_a_post_carries_the_payload_the_thread_and_the_app_s_metadata() -> None:
    api = Api(**{"chat.postMessage": [ok(channel="D1", ts="171.2")]})
    posted = await adapter(api).post(
        Target("D1", "171.1"), answer("Ask <!channel> or <@U123> & co."), metadata=METADATA
    )
    assert posted == Posted("D1", "171.2")
    [body] = api.sent("chat.postMessage")
    assert body["channel"] == "D1" and body["thread_ts"] == "171.1"
    assert (body["unfurl_links"], body["unfurl_media"]) == (False, False)
    assert (body["parse"], body["link_names"]) == ("none", False)
    assert body["metadata"] == {
        "event_type": "loom_answer",
        "event_payload": {"run_id": "run-1", "turn_id": "turn-1", "part": "answer", "seq": "1/1"},
    }
    assert body["blocks"][0] == {
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": "Ask &lt;!channel&gt; or &lt;@U123&gt; &amp; co.",
            "verbatim": True,
        },
    }
    assert "<" not in json.dumps(body)
    assert api.requests[0].headers["Authorization"] == "Bearer bot-token"


def test_the_answer_post_the_chat_source_test_reads_carries_the_app_s_mark() -> None:
    # Loom's own suite checks that its chat source leaves this post out of its copies.
    posted = Path(__file__).parents[1] / "fixtures" / "posts" / "answer_as_returned.json"
    post = json.loads(posted.read_text(encoding="utf-8"))
    assert post["metadata"]["event_type"] == POST_TYPE


async def test_a_post_of_anything_but_an_inventory_answer_is_refused() -> None:
    api = Api()
    platform = adapter(api)
    payload = answer("Deploys freeze on Fridays.")
    with pytest.raises(ValueError, match="loom_answer"):
        await platform.post(Target("D1", ""), payload, metadata={**METADATA, "type": "other"})
    unsealed = blocks.render(ir.Document("answer", "thread", (), {}))
    with pytest.raises(TypeError):
        await platform.post(Target("D1", ""), unsealed, metadata=METADATA)  # type: ignore[arg-type]
    assert api.requests == []


async def test_a_rate_limited_call_waits_and_is_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(calls.asyncio, "sleep", sleep)
    limited = httpx.Response(429, headers={"Retry-After": "1"})
    api = Api(**{"chat.postMessage": [limited, ok(channel="D1", ts="171.2")]})
    await adapter(api).post(Target("D1", "171.1"), answer("x"), metadata=METADATA)
    assert waited == [1.0] and len(api.requests) == 2


async def test_a_refused_call_raises_its_error_code_alone() -> None:
    refused = httpx.Response(
        200,
        json={
            "ok": False,
            "error": "channel_not_found",
            "warning": "the token sk-live-0000 is old",
            "response_metadata": {"messages": ["/etc/loom/secret.pem"]},
        },
    )
    api = Api(**{"chat.postMessage": [refused]})
    with pytest.raises(PlatformError) as caught:
        await adapter(api).post(Target("D1", ""), answer("x"), metadata=METADATA)
    assert (str(caught.value), caught.value.code, caught.value.retryable) == (
        "channel_not_found",
        "channel_not_found",
        False,
    )


@pytest.mark.parametrize(
    ("response", "code", "retryable"),
    [
        (httpx.Response(503), "http_503", True),
        (httpx.Response(200, text="<html>"), "invalid_response", False),
        (
            httpx.Response(200, json={"ok": False, "error": "internal_error"}),
            "internal_error",
            True,
        ),
    ],
)
async def test_a_failed_call_says_whether_it_can_succeed_later(
    response: httpx.Response, code: str, retryable: bool
) -> None:
    api = Api(**{"users.info": [response]})
    with pytest.raises(PlatformError) as caught:
        await adapter(api).person("U1")
    assert (caught.value.code, caught.value.retryable) == (code, retryable)


async def test_a_person_is_read_once_and_kept_for_ten_minutes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr("loom_chat_app.adapters.slack.adapter._now", lambda: now[0])
    user = {
        "id": "U1",
        "is_email_confirmed": True,
        "is_restricted": True,
        "is_bot": False,
        "deleted": False,
        "real_name": "Ada",
        "profile": {"email": "Ada@Example.com", "display_name": "ada"},
    }
    api = Api(**{"users.info": [ok(user=user), ok(user={**user, "is_email_confirmed": False})]})
    platform = adapter(api)
    first = await platform.person("U1")
    assert (first.email, first.email_verified, first.is_guest, first.display_name) == (
        "Ada@Example.com",
        True,
        True,
        "ada",
    )
    now[0] += 599
    assert await platform.person("U1") == first
    now[0] += 2
    assert (await platform.person("U1")).email_verified is False
    assert [s["user"] for s in api.sent("users.info")] == ["U1", "U1"]


async def test_each_person_is_kept_ten_minutes_from_their_own_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr("loom_chat_app.adapters.slack.adapter._now", lambda: now[0])
    api = Api(**{"users.info": lambda r: ok(user={"id": r.url.params["user"]})})
    platform = adapter(api)
    await platform.person("U1")
    now[0] += 300
    await platform.person("U2")
    now[0] += 300
    # U1 was read 600 s ago and is read again; U2, read 300 s ago, is not.
    await platform.person("U1")
    await platform.person("U2")
    assert [s["user"] for s in api.sent("users.info")] == ["U1", "U2", "U1"]


async def test_message_picks_the_reply_by_its_key_not_its_place() -> None:
    root = {"ts": "171.1", "user": "U1", "text": "the thread's first message"}
    reply = {"ts": "171.5", "user": "U2", "text": "When are deploys frozen?"}
    api = Api(
        **{
            "auth.test": [ok(bot_id=OWN_BOT, user_id="U-app")],
            "users.info": [ok(user={"id": "U2", "profile": {"display_name": "Grace"}})],
            "conversations.replies": [
                ok(messages=[root, reply]),
                httpx.Response(200, json={"ok": False, "error": "thread_not_found"}),
            ],
        }
    )
    platform = adapter(api)
    found = await platform.message(MessageRef("D1", "171.5"))
    assert found is not None and (found.author, found.text) == ("U2", "When are deploys frozen?")
    assert (found.author_name, found.is_self, found.from_bot) == ("Grace", False, False)
    [sent] = api.sent("conversations.replies")
    assert (sent["ts"], sent["oldest"], sent["latest"], sent["inclusive"]) == (
        "171.5",
        "171.5",
        "171.5",
        "true",
    )
    assert sent["include_all_metadata"] == "true"
    assert await platform.message(MessageRef("D1", "171.5")) is None


def _post(ts: str, bot_id: str, turn_id: str, part: str) -> dict[str, Any]:
    payload = {"run_id": "run-1", "turn_id": turn_id, "part": part}
    return {
        "ts": ts,
        "bot_id": bot_id,
        "metadata": {"event_type": "loom_answer", "event_payload": payload},
    }


async def test_find_post_keeps_only_the_app_s_own_answer_post_for_the_turn() -> None:
    first = [
        {"ts": "171.1", "user": "U1", "text": "question"},
        _post("171.2", OWN_BOT, "turn-1", "progress"),
        _post("171.3", "B-other", "turn-1", "answer"),
    ]
    second = [
        _post("171.4", OWN_BOT, "turn-1", "answer"),
        _post("171.5", OWN_BOT, "turn-1", "note"),
        _post("171.6", OWN_BOT, "turn-2", "answer"),
    ]
    api = Api(
        **{
            "auth.test": [ok(bot_id=OWN_BOT)],
            "conversations.replies": [
                ok(messages=first, response_metadata={"next_cursor": "page-2"}),
                ok(messages=second, response_metadata={"next_cursor": ""}),
            ],
        }
    )
    [found] = await adapter(api).find_post(Target("D1", "171.1"), "turn-1")
    assert found.posted == Posted("D1", "171.4")
    pages = api.sent("conversations.replies")
    assert [p.get("cursor") for p in pages] == [None, "page-2"]
    assert all(p["include_all_metadata"] == "true" and p["ts"] == "171.1" for p in pages)


async def test_find_post_at_the_top_of_a_conversation_reads_its_newest_messages() -> None:
    newest_first = [
        _post("171.6", OWN_BOT, "turn-1", "note"),
        _post("171.5", OWN_BOT, "turn-1", "answer"),
        _post("171.4", "B-other", "turn-1", "answer"),
        _post("171.3", OWN_BOT, "turn-2", "answer"),
    ]
    api = Api(
        **{
            "auth.test": [ok(bot_id=OWN_BOT)],
            "conversations.history": [ok(messages=newest_first)],
        }
    )
    [found] = await adapter(api).find_post(Target("D1", ""), "turn-1")
    assert found.posted == Posted("D1", "171.5")
    [sent] = api.sent("conversations.history")
    assert sent == {"channel": "D1", "include_all_metadata": "true", "limit": "100"}


async def test_find_post_in_a_direct_conversation_not_yet_named_asks_nothing() -> None:
    api = Api()
    assert await adapter(api).find_post(Target.dm("U1"), "turn-1") == []
    assert api.requests == []


async def test_a_post_to_a_person_lands_in_their_direct_conversation() -> None:
    api = Api(**{"chat.postMessage": [ok(channel="D9", ts="171.2")]})
    posted = await adapter(api).post(
        Target.dm("U1"), answer("Deploys freeze on Fridays."), metadata=METADATA
    )
    assert posted == Posted("D9", "171.2")
    [body] = api.sent("chat.postMessage")
    assert body["channel"] == "U1" and "thread_ts" not in body


async def test_members_reads_every_page_of_a_conversation() -> None:
    api = Api(
        **{
            "conversations.members": [
                ok(members=["U1", "U2"], response_metadata={"next_cursor": "page-2"}),
                ok(members=["U3"], response_metadata={"next_cursor": ""}),
            ]
        }
    )
    assert await adapter(api).members(ConversationRef("T1", "C1")) == ["U1", "U2", "U3"]
    pages = api.sent("conversations.members")
    assert [(p["channel"], p.get("cursor")) for p in pages] == [("C1", None), ("C1", "page-2")]


async def test_members_of_a_conversation_past_the_page_bound_fail_the_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("loom_chat_app.adapters.slack.adapter.MEMBERS_PAGES", 2)
    more = ok(members=["U1"], response_metadata={"next_cursor": "next"})
    api = Api(**{"conversations.members": lambda r: more})
    with pytest.raises(PlatformError, match="too_many_members"):
        await adapter(api).members(ConversationRef("T1", "C1"))
    assert len(api.sent("conversations.members")) == 2


async def test_everyone_reads_the_directory_as_persons() -> None:
    confirmed = {"email": "ana@example.com"}
    api = Api(
        **{
            "users.list": [
                ok(
                    members=[
                        {"id": "U1", "is_email_confirmed": True, "profile": confirmed},
                        {"id": "U2", "is_restricted": True},
                    ],
                    response_metadata={"next_cursor": "page-2"},
                ),
                ok(members=[{"id": "B1", "is_bot": True}, {"name": "no id"}]),
            ]
        }
    )
    people = await adapter(api).everyone()
    assert [(p.user_id, p.email_verified, p.is_guest, p.is_bot) for p in people] == [
        ("U1", True, False, False),
        ("U2", False, True, False),
        ("B1", False, False, True),
    ]
    sent = api.sent("users.list")
    assert [(p.get("cursor"), p["limit"]) for p in sent] == [(None, "1000"), ("page-2", "1000")]


async def test_a_directory_past_the_page_bound_fails_its_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("loom_chat_app.adapters.slack.adapter.DIRECTORY_PAGES", 2)
    more = ok(members=[{"id": "U1"}], response_metadata={"next_cursor": "next"})
    api = Api(**{"users.list": lambda r: more})
    with pytest.raises(PlatformError, match="too_many_people") as refused:
        await adapter(api).everyone()
    # No later read can succeed: the directory waits a period before the next.
    assert not refused.value.retryable
    assert len(api.sent("users.list")) == 2


def _paragraph(text: str) -> ir.Document:
    return ir.Document("answer", "thread", (ir.Paragraph((ir.Text(text),)),), {})


def test_a_block_over_the_platform_s_limit_is_cut_and_counted() -> None:
    # The splitter keeps every block within the limit; the renderer still guards it.
    payload = blocks.render(_paragraph("a" * 3500))
    [section] = payload.body["blocks"]
    assert len(section["text"]["text"]) == blocks.TEXT_MAX and payload.omitted == 500


def test_an_escaped_block_is_measured_after_escaping() -> None:
    # The cut falls inside an escaped character, which is dropped whole.
    payload = blocks.render(_paragraph("a" + "<" * 1000))
    text = payload.body["blocks"][0]["text"]["text"]
    assert len(text) <= blocks.TEXT_MAX and text.endswith("&lt;")
    assert payload.omitted > 0


DM = {
    "team_id": "T1",
    "event": {
        "type": "message",
        "channel_type": "im",
        "channel": "D1",
        "user": "U1",
        "text": "When are deploys frozen?",
        "ts": "1714813200.000100",
    },
}


def test_a_direct_message_envelope_maps_to_an_event() -> None:
    event = events.to_event(DM, "env-1")
    assert event is not None
    assert (event.kind, event.platform, event.workspace, event.conversation) == (
        "direct",
        "slack",
        "T1",
        "D1",
    )
    assert (event.key, event.thread_key, event.requester, event.delivery_tag) == (
        "1714813200.000100",
        "",
        "U1",
        "env-1",
    )
    assert not event.from_bot
    reply = {**DM, "event": {**DM["event"], "thread_ts": "1714813100.000100"}}
    assert events.to_event(reply, "env-2").thread_key == "1714813100.000100"  # type: ignore[union-attr]


def test_an_edit_maps_as_an_edit_and_other_events_map_to_nothing() -> None:
    edited = {
        **DM,
        "event": {
            "type": "message",
            "channel_type": "im",
            "channel": "D1",
            "subtype": "message_changed",
            "message": {"user": "U1", "text": "edited", "ts": "1714813200.000100"},
        },
    }
    event = events.to_event(edited, "env-3")
    assert event is not None and (event.kind, event.subtype) == ("edit", "")
    assert (event.key, event.requester, event.mention_added) == ("1714813200.000100", "U1", False)
    channel = {**DM, "event": {**DM["event"], "channel_type": "channel"}}
    reaction = {**DM, "event": {"type": "reaction_added", "user": "U1"}}
    assert events.to_event(channel, "env-5") is None
    assert events.to_event(reaction, "env-6") is None


def test_a_mention_maps_to_a_mention_in_its_thread_or_its_own() -> None:
    sent = {"type": "app_mention", "channel": "C1", "user": "U1", "ts": "1714813200.000100"}
    top = events.to_event({"team_id": "T1", "event": sent}, "env-1")
    assert top is not None
    assert (top.kind, top.conversation, top.key, top.thread_key, top.requester) == (
        "mention",
        "C1",
        "1714813200.000100",
        "1714813200.000100",
        "U1",
    )
    assert not top.from_bot and top.bot_id == ""
    reply = {**sent, "thread_ts": "1714813100.000100"}
    assert events.to_event({"event": reply}, "env-2").thread_key == "1714813100.000100"  # type: ignore[union-attr]
    by_bot = {k: v for k, v in sent.items() if k != "user"} | {"bot_id": "B9"}
    event = events.to_event({"team_id": "T1", "event": by_bot}, "env-3")
    assert event is not None
    assert (event.requester, event.from_bot, event.bot_id) == ("B9", True, "B9")
    assert events.to_event({"event": {**sent, "ts": "not-a-time"}}, "env-4") is None
    with_file = events.to_event({"event": {**sent, "subtype": "file_share"}}, "env-5")
    assert with_file is not None and with_file.subtype == "file"


def test_a_bot_s_direct_message_carries_its_bot_id() -> None:
    sent = {**DM["event"], "bot_id": "B9"}
    del sent["user"]
    event = events.to_event({**DM, "event": sent}, "env-1")
    assert event is not None and (event.from_bot, event.bot_id, event.requester) == (
        True,
        "B9",
        "B9",
    )


@pytest.mark.parametrize(
    ("channel", "kind", "external"),
    [
        ({"is_mpim": True, "is_private": True}, "group_direct", False),
        ({"is_private": True}, "private", False),
        ({}, "public", False),
        ({"is_ext_shared": True}, "public", True),
        ({"is_pending_ext_shared": True}, "public", True),
        ({"is_shared": True}, "public", True),
        ({"is_shared": True, "is_org_shared": True}, "public", False),
    ],
)
async def test_a_conversation_s_kind_and_sharing_come_from_its_info(
    channel: dict[str, Any], kind: str, external: bool
) -> None:
    api = Api(**{"conversations.info": [ok(channel={"id": "C1", **channel})]})
    info = await adapter(api).conversation(ConversationRef("T1", "C1"))
    assert info == ConversationInfo(kind, external)  # type: ignore[arg-type]
    assert api.sent("conversations.info") == [{"channel": "C1"}]


ORG_MEMBER = {"team_id": "T2", "enterprise_user": {"enterprise_id": "E1"}}


@pytest.mark.parametrize(
    ("user", "installed_in", "external"),
    [
        ({"team_id": "T1"}, "", False),
        ({"team_id": "T2"}, "", True),
        ({"team_id": "T1", "is_stranger": True}, "", True),
        # Another workspace of the organisation the app is installed in, as a channel
        # shared within it.
        (ORG_MEMBER, "E1", False),
        (ORG_MEMBER, "E2", True),
        (ORG_MEMBER, "", True),
        ({"team_id": "T2"}, "E1", True),
        # A record that names no workspace is taken for one from elsewhere.
        ({}, "E1", True),
    ],
)
async def test_a_direct_conversation_is_shared_when_its_other_party_is_from_elsewhere(
    user: dict[str, Any], installed_in: str, external: bool
) -> None:
    api = Api(
        **{
            "conversations.info": [ok(channel={"id": "D1", "is_im": True, "user": "U1"})],
            "users.info": [ok(user={"id": "U1", **user})],
            "auth.test": [ok(bot_id=OWN_BOT, enterprise_id=installed_in)],
        }
    )
    info = await adapter(api).conversation(ConversationRef("T1", "D1"))
    assert info == ConversationInfo("direct", external)
    assert api.sent("users.info") == [{"user": "U1"}]
    # The install is read only for a person of another named workspace.
    read = [r for r in api.requests if r.url.path.endswith("/auth.test")]
    assert len(read) == (user.get("team_id", "T1") != "T1")


async def test_a_private_post_goes_to_the_asker_alone_in_the_thread() -> None:
    api = Api(**{"chat.postEphemeral": [ok(message_ts="171.3")]})
    payload = inventory.render(adapter(Api()), "delivered_pointer", {})
    await adapter(api).post_private(Target("C1", "171.1"), "U1", payload)
    [body] = api.sent("chat.postEphemeral")
    assert (body["channel"], body["user"], body["thread_ts"]) == ("C1", "U1", "171.1")
    assert "metadata" not in body
    with pytest.raises(TypeError):
        unsealed = blocks.render(inventory.document("busy", {}))
        await adapter(api).post_private(Target("C1", ""), "U1", unsealed)  # type: ignore[arg-type]


async def test_a_mark_is_a_reaction_and_a_repeated_one_is_no_failure() -> None:
    again = httpx.Response(200, json={"ok": False, "error": "already_reacted"})
    gone = httpx.Response(200, json={"ok": False, "error": "message_not_found"})
    api = Api(**{"reactions.add": [ok(), again, gone]})
    platform = adapter(api)
    await platform.mark(MessageRef("C1", "171.1"), "hourglass")
    await platform.mark(MessageRef("C1", "171.1"), "hourglass")
    with pytest.raises(PlatformError, match="message_not_found"):
        await platform.mark(MessageRef("C1", "171.1"), "hourglass")
    assert api.sent("reactions.add")[0] == {
        "channel": "C1",
        "timestamp": "171.1",
        "name": "hourglass",
    }


@pytest.mark.parametrize(
    ("subtype", "neutral"),
    [
        ("", ""),
        ("file_share", "file"),
        ("thread_broadcast", "broadcast_reply"),
        ("channel_join", "channel_join"),
    ],
)
def test_a_message_subtype_maps_to_the_neutral_name_intake_keeps(
    subtype: str, neutral: str
) -> None:
    event = events.to_event({**DM, "event": {**DM["event"], "subtype": subtype}}, "env-6")
    assert event is not None
    assert (event.subtype, intake.skipped(event)) == (neutral, subtype == "channel_join")


class Socket:
    """An event connection that sends `frames` and records what the app sends back."""

    def __init__(self, frames: list[dict[str, Any]]) -> None:
        self.frames = [json.dumps(f) for f in frames]
        self.sent: list[dict[str, Any]] = []

    async def __aenter__(self) -> Socket:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def __aiter__(self) -> AsyncIterator[str]:
        return self._frames()

    async def _frames(self) -> AsyncIterator[str]:
        for frame in self.frames:
            yield frame

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))


async def test_the_connection_yields_direct_messages_and_acks_the_rest_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = {**DM, "event": {**DM["event"], "channel_type": "channel"}}
    socket = Socket(
        [
            {"type": "hello"},
            {"type": "events_api", "envelope_id": "env-1", "payload": DM},
            {"type": "events_api", "envelope_id": "env-2", "payload": channel},
            {"type": "slash_commands", "envelope_id": "env-3", "payload": {}},
            {"type": "disconnect", "reason": "refresh_requested"},
            {"type": "events_api", "envelope_id": "env-4", "payload": DM},
        ]
    )
    urls: list[str] = []

    def connect(url: str, **kw: Any) -> Socket:
        urls.append(url)
        return socket

    monkeypatch.setattr(events.websockets, "connect", connect)
    api = Api(**{"apps.connections.open": [ok(url="wss://socket.example.com/1")]})
    web = WebApi(
        "bot-token", "app-token", client=httpx.AsyncClient(transport=httpx.MockTransport(api))
    )
    connection = events.SocketEvents(web)
    seen = []
    async for event in connection._connection():
        seen.append(event)
        await connection.ack(event.delivery_tag)
    assert [e.delivery_tag for e in seen] == ["env-1"]
    assert socket.sent == [
        {"envelope_id": "env-1"},
        {"envelope_id": "env-2"},
        {"envelope_id": "env-3"},
    ]
    assert urls == ["wss://socket.example.com/1"]
    assert api.requests[0].headers["Authorization"] == "Bearer app-token"


async def test_the_connection_is_down_from_the_start_and_from_each_close_until_hello(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    down: list[float] = []  # down_for as each connection opens

    def opening(request: httpx.Request) -> httpx.Response:
        nonlocal now
        now += 5  # each connection takes 5 seconds to open
        down.append(connection.down_for())
        return ok(url="wss://socket.example.com/1")

    # Each connection says hello, sends one event and closes.
    socket = Socket(
        [{"type": "hello"}, {"type": "events_api", "envelope_id": "env-1", "payload": DM}]
    )
    monkeypatch.setattr(events.websockets, "connect", lambda url, **kw: socket)
    monkeypatch.setattr(events, "RECONNECT_MAX_S", 0.01)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(Api(**{"apps.connections.open": opening}))
    )
    connection = events.SocketEvents(
        WebApi("bot-token", "app-token", client=client), clock=lambda: now
    )
    assert connection.down_for() == 0  # not opened yet: not down
    stream = connection.events()
    await anext(stream)
    assert (down, connection.down_for()) == ([5.0], 0.0)
    now = 200.0
    await anext(stream)  # the first connection closed at 200, and the next said hello
    assert (down, connection.down_for()) == ([5.0, 5.0], 0.0)
    await stream.aclose()


async def test_the_granted_scopes_are_the_bot_token_s_listed_by_auth_test() -> None:
    scopes = "chat:write, reactions:write,users:read"
    listed = httpx.Response(200, json={"ok": True}, headers={"x-oauth-scopes": scopes})
    none = httpx.Response(200, json={"ok": True}, headers={"x-oauth-scopes": ""})
    api = Api(**{"auth.test": [listed, none, ok()]})
    platform = adapter(api)
    assert await platform.granted_scopes() == {"chat:write", "reactions:write", "users:read"}
    assert await platform.granted_scopes() == frozenset()
    # No header: the platform did not say, which is no answer rather than no scope.
    with pytest.raises(PlatformError) as unread:
        await platform.granted_scopes()
    assert unread.value.code == "invalid_response"
    assert api.requests[0].headers["Authorization"] == "Bearer bot-token"


def progress(label: str, stop: str = "turn-1") -> ir.Rendered:
    return inventory.render(adapter(Api()), "progress", {"label": label, "stop": stop})


STOP_BUTTON = {
    "type": "button",
    "action_id": "loom_stop",
    "value": "turn-1",
    "text": {"type": "plain_text", "text": "Stop", "emoji": False},
    "style": "danger",
}


async def test_an_update_shows_a_payload_in_place_and_a_delete_removes_the_post() -> None:
    api = Api(**{"chat.update": [ok()], "chat.delete": [ok()]})
    platform = adapter(api)
    await platform.update(Posted("C1", "171.2"), progress("Searching…"))
    await platform.delete(Posted("C1", "171.2"))
    [body] = api.sent("chat.update")
    assert (body["channel"], body["ts"], body["text"]) == ("C1", "171.2", "Searching…")
    assert "metadata" not in body  # the post keeps its own
    assert body["blocks"] == [
        {"type": "section", "text": {"type": "mrkdwn", "text": "Searching…", "verbatim": True}},
        {"type": "actions", "elements": [STOP_BUTTON]},
    ]
    assert api.sent("chat.delete") == [{"channel": "C1", "ts": "171.2"}]


def test_a_progress_message_with_no_stop_value_has_no_button() -> None:
    payload = progress("Searching…", stop="")
    assert [b["type"] for b in payload.body["blocks"]] == ["section"]
    assert payload.text == "Searching…"


# Each signal's call, by the platform method it makes.
SIGNALS: dict[str, Callable[[SlackAdapter], Awaitable[object]]] = {
    "chat.postMessage": lambda a: a.post(
        Target("C1", "171.1"), progress("Reading…"), metadata={**METADATA, "part": "progress"}
    ),
    "chat.update": lambda a: a.update(Posted("C1", "171.2"), progress("Reading…")),
    "chat.delete": lambda a: a.delete(Posted("C1", "171.2")),
    "reactions.add": lambda a: a.mark(MessageRef("C1", "171.1"), "eyes"),
    "reactions.remove": lambda a: a.unmark(MessageRef("C1", "171.1"), "eyes"),
    "agents.sessions.setStatus": lambda a: a.set_status(ThreadRef("C1", "171.1"), "idle"),
}


@pytest.mark.parametrize("method", SIGNALS)
async def test_a_rate_limited_signal_is_never_waited_out(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    async def sleep(seconds: float) -> None:
        raise AssertionError("a signal's call waits for nothing")

    monkeypatch.setattr(calls.asyncio, "sleep", sleep)
    limited = httpx.Response(429, headers={"Retry-After": "7"})
    api = Api(**{method: [limited]})
    with pytest.raises(PlatformRateLimited) as caught:
        await SIGNALS[method](adapter(api))
    assert (caught.value.retry_after_s, caught.value.retryable) == (7.0, True)
    assert caught.value.code == "ratelimited" and len(api.requests) == 1


async def test_the_session_status_names_its_title_and_asker_only_when_set() -> None:
    api = Api(**{"agents.sessions.setStatus": [ok(), ok()]})
    platform = adapter(api)
    thread = ThreadRef("C1", "171.1")
    await platform.set_status(thread, "processing", title="x" * 250, initiator="U1")
    await platform.set_status(thread, "idle")
    assert api.sent("agents.sessions.setStatus") == [
        {
            "channel_id": "C1",
            "thread_ts": "171.1",
            "status": "processing",
            "title": "x" * 200,
            "initiator_user_id": "U1",
        },
        {"channel_id": "C1", "thread_ts": "171.1", "status": "active"},
    ]
    shown = {kind: platform.status_in(kind) for kind in ("direct", "group_direct", "public")}
    assert shown == {"direct": True, "group_direct": False, "public": True}


async def test_unmark_removes_the_app_s_reaction() -> None:
    api = Api(**{"reactions.remove": [ok()]})
    await adapter(api).unmark(MessageRef("C1", "171.1"), "eyes")
    assert api.sent("reactions.remove") == [{"channel": "C1", "timestamp": "171.1", "name": "eyes"}]


@pytest.mark.parametrize(
    ("code", "settled", "gone"),
    [
        ("message_not_found", True, False),
        ("no_reaction", True, False),
        ("thread_not_found", True, False),
        ("channel_not_found", False, True),
        ("not_in_channel", False, True),
        ("is_archived", False, True),
        ("internal_error", False, False),
    ],
)
async def test_a_clearing_call_s_error_says_whether_anything_is_left_to_clear(
    code: str, settled: bool, gone: bool
) -> None:
    api = Api(**{"chat.delete": [httpx.Response(200, json={"ok": False, "error": code})]})
    with pytest.raises(PlatformError) as caught:
        await adapter(api).delete(Posted("C1", "171.2"))
    assert caught.value.code == code
    assert (code in SlackAdapter.SETTLED, code in SlackAdapter.GONE) == (settled, gone)


def test_a_session_stop_maps_to_a_stop_of_its_thread() -> None:
    stopped = {
        "type": "agent_session_stopped",
        "channel": "C1",
        "thread_ts": "171.1",
        "user": "U1",
    }
    event = events.to_event({"team_id": "T1", "event": stopped}, "env-1")
    assert event is not None
    assert (event.kind, event.workspace, event.conversation, event.thread_key) == (
        "stop",
        "T1",
        "C1",
        "171.1",
    )
    assert (event.requester, event.key, event.delivery_tag) == ("U1", "", "env-1")


CLICK: dict[str, Any] = {
    "type": "block_actions",
    "team": {"id": "T1"},
    "user": {"id": "U2", "team_id": "T1"},
    "container": {"channel_id": "C1", "message_ts": "171.2", "thread_ts": "171.1"},
    "actions": [{"action_id": "loom_stop", "value": "turn-1", "type": "button"}],
}


def test_a_click_on_the_app_s_button_maps_to_its_neutral_action() -> None:
    event = events.to_action(CLICK, "env-1")
    assert event is not None
    assert (event.kind, event.action, event.value, event.requester) == (
        "action",
        "stop",
        "turn-1",
        "U2",
    )
    assert (event.workspace, event.conversation, event.key, event.thread_key) == (
        "T1",
        "C1",
        "171.2",
        "171.1",
    )
    other = {**CLICK, "actions": [{"action_id": "approve", "value": "x"}]}
    assert events.to_action(other, "env-2") is None
    assert events.to_action({**CLICK, "type": "view_submission"}, "env-3") is None
    assert events.to_action({**CLICK, "actions": []}, "env-4") is None


async def test_the_connection_yields_the_app_s_button_clicks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    socket = Socket(
        [
            {"type": "hello"},
            {"type": "interactive", "envelope_id": "env-1", "payload": CLICK},
            {"type": "interactive", "envelope_id": "env-2", "payload": {"type": "shortcut"}},
        ]
    )
    monkeypatch.setattr(events.websockets, "connect", lambda url, **kw: socket)
    api = Api(**{"apps.connections.open": [ok(url="wss://socket.example.com/1")]})
    web = WebApi(
        "bot-token", "app-token", client=httpx.AsyncClient(transport=httpx.MockTransport(api))
    )
    connection = events.SocketEvents(web)
    seen = [event async for event in connection._connection()]
    assert [(e.kind, e.action, e.delivery_tag) for e in seen] == [("action", "stop", "env-1")]
    assert socket.sent == [{"envelope_id": "env-2"}]


@pytest.mark.parametrize(("tab", "kind"), [("home", "home_opened"), ("messages", None)])
def test_opening_the_home_tab_maps_to_a_home_open_and_another_tab_to_nothing(
    tab: str, kind: str | None
) -> None:
    opened = {"type": "app_home_opened", "user": "U1", "channel": "D1", "tab": tab}
    event = events.to_event({"team_id": "T1", "event": opened}, "env-1")
    if kind is None:
        assert event is None
        return
    assert event is not None
    assert (event.kind, event.workspace, event.requester, event.conversation) == (
        kind,
        "T1",
        "U1",
        "",
    )
    assert event.delivery_tag == "env-1"


def test_a_new_conversation_in_the_agent_view_maps_to_its_thread_and_who_started_it() -> None:
    started = {
        "type": "assistant_thread_started",
        "assistant_thread": {"user_id": "U1", "channel_id": "D1", "thread_ts": "171.1"},
    }
    event = events.to_event({"team_id": "T1", "event": started}, "env-1")
    assert event is not None
    assert (event.kind, event.conversation, event.thread_key, event.requester) == (
        "conversation_started",
        "D1",
        "171.1",
        "U1",
    )
    nameless = {"type": "assistant_thread_started", "assistant_thread": {"user_id": "U1"}}
    assert events.to_event({"team_id": "T1", "event": nameless}, "env-2") is None


async def test_a_home_view_is_published_for_its_person_with_no_text_fallback() -> None:
    api = Api(**{"views.publish": [ok()]})
    platform = adapter(api)
    vars = {"welcome": "Ask *me*.", "note": "Answers are unavailable right now."}
    await platform.publish_home("U1", inventory.render(platform, "home_limited", vars))
    [body] = api.sent("views.publish")
    assert body["user_id"] == "U1"
    assert body["view"]["type"] == "home"
    assert set(body["view"]) == {"type", "blocks"}
    assert "Answers are unavailable right now." in json.dumps(body["view"]["blocks"])
    with pytest.raises(ValueError, match="rendered for home"):
        await platform.publish_home("U1", inventory.render(platform, "welcome", vars))


async def test_the_suggested_prompts_go_to_the_new_conversation_s_thread() -> None:
    api = Api(**{"assistant.threads.setSuggestedPrompts": [ok()]})
    prompts = [Prompt(title=f"Prompt {n}", message=f"Question {n}?") for n in range(4)]
    await adapter(api).set_prompts(ThreadRef("D1", "171.1"), prompts)
    assert api.sent("assistant.threads.setSuggestedPrompts") == [
        {
            "channel_id": "D1",
            "thread_ts": "171.1",
            "prompts": [{"title": f"Prompt {n}", "message": f"Question {n}?"} for n in range(4)],
        }
    ]
