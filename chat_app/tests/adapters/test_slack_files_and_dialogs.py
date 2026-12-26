"""The first platform's chart files, image messages, feedback dialog and admin check,
against a mocked Web API and event connection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom_chat_app import inventory
from loom_chat_app.adapters.base import PlatformEvent, Posted, Target
from loom_chat_app.adapters.slack import adapter as slack_adapter
from loom_chat_app.adapters.slack import blocks, events
from loom_chat_app.adapters.slack.calls import PlatformError, WebApi
from loom_chat_app.renderer import ir

from adapters.test_slack_adapter import CLICK, Api, Socket, adapter, ok

UPLOAD_URL = "https://files.example.com/upload/v1/abc"
METADATA = {"type": "loom_answer", "run_id": "run-1", "turn_id": "turn-1", "part": "chart"}


def dialog(note_chars: int) -> ir.Dialog:
    return inventory.dialog(
        "feedback_dialog",
        {"owner": "Maintained by ada@example.com.", "help": ""},
        choices=("wrong", "partly_correct"),
        note_chars=note_chars,
        private='{"t":"turn-1","r":"run-1","c":"C1","h":"171.1"}',
    )


def chart_image(file: str = "F1") -> ir.Rendered:
    vars = {"file": file, "alt": "Bar chart of count by month, 12 points.", "title": "Per month"}
    return inventory.render(adapter(Api()), "chart_image", vars)


async def test_an_upload_shares_the_file_with_no_conversation() -> None:
    uploaded: list[bytes] = []

    def upload(request: httpx.Request) -> httpx.Response:
        uploaded.append(request.content)
        return httpx.Response(200, text="OK - 4")

    api = Api(
        **{
            "files.getUploadURLExternal": [ok(upload_url=UPLOAD_URL, file_id="F1")],
            "abc": upload,
            "files.completeUploadExternal": [ok(files=[{"id": "F1"}])],
        }
    )
    posted = await adapter(api).upload(b"\x89PNG", title="Per month", alt="x" * 1500)
    assert posted == Posted("", "F1", "file")
    [ticket] = api.sent("files.getUploadURLExternal")
    assert ticket == {"filename": "chart.png", "length": "4", "alt_txt": "x" * 1000}
    assert uploaded == [b"\x89PNG"]
    assert "Authorization" not in api.requests[1].headers
    [completed] = api.sent("files.completeUploadExternal")
    assert completed == {"files": [{"id": "F1", "title": "Per month"}]}
    assert "channel_id" not in completed and "channels" not in completed


@pytest.mark.parametrize(
    ("url", "answer", "code"),
    [
        ("http://files.example.com/upload", httpx.Response(200), "invalid_response"),
        (UPLOAD_URL, httpx.Response(500), "http_500"),
    ],
)
async def test_an_upload_that_fails_is_a_platform_error(
    url: str, answer: httpx.Response, code: str
) -> None:
    api = Api(
        **{
            "files.getUploadURLExternal": [ok(upload_url=url, file_id="F1")],
            "abc": [answer],
            "upload": [answer],
        }
    )
    with pytest.raises(PlatformError) as failed:
        await adapter(api).upload(b"\x89PNG", title="t", alt="a")
    assert failed.value.code == code
    assert api.sent("files.completeUploadExternal") == []


async def test_the_chart_message_names_the_file_in_an_image_block_with_the_metadata() -> None:
    api = Api(**{"chat.postMessage": [ok(channel="C1", ts="171.3")]})
    await adapter(api).post(Target("C1", "171.1"), chart_image(), metadata=METADATA)
    [body] = api.sent("chat.postMessage")
    assert body["blocks"] == [
        {
            "type": "image",
            "slack_file": {"id": "F1"},
            "alt_text": "Bar chart of count by month, 12 points.",
            "title": {"type": "plain_text", "text": "Per month", "emoji": False},
        }
    ]
    assert body["metadata"]["event_payload"]["part"] == "chart"
    assert body["thread_ts"] == "171.1"


async def test_the_chart_post_the_chat_source_test_reads_is_the_one_the_app_posts() -> None:
    # Loom's own suite checks that its chat source leaves this post out of its copies.
    held = Path(__file__).parents[1] / "fixtures" / "posts" / "chart_as_returned.json"
    post = json.loads(held.read_text(encoding="utf-8"))
    [image] = post["blocks"]
    api = Api(**{"chat.postMessage": [ok(channel="C1", ts=post["ts"])]})
    vars = {"file": image["slack_file"]["id"], "alt": image["alt_text"], "title": post["text"]}
    rendered = inventory.render(adapter(Api()), "chart_image", vars)
    await adapter(api).post(Target("C1", post["thread_ts"]), rendered, metadata=METADATA)
    [body] = api.sent("chat.postMessage")
    assert body["blocks"] == post["blocks"]
    assert post["metadata"]["event_type"] == METADATA["type"]
    assert post["metadata"]["event_payload"]["part"] == METADATA["part"]


async def test_a_chart_message_refused_while_the_file_is_processed_is_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits: list[float] = []

    async def wait(s: float) -> None:
        waits.append(s)

    monkeypatch.setattr(slack_adapter.asyncio, "sleep", wait)
    refused = httpx.Response(200, json={"ok": False, "error": "invalid_blocks"})
    api = Api(**{"chat.postMessage": [refused, refused, ok(channel="C1", ts="171.3")]})
    posted = await adapter(api).post(Target("C1", "171.1"), chart_image(), metadata=METADATA)
    assert posted == Posted("C1", "171.3") and waits == [1.0, 1.0]
    # A third refusal is the post's failure; a message with no image is never sent again.
    api = Api(**{"chat.postMessage": [refused, refused, refused]})
    with pytest.raises(PlatformError, match="invalid_blocks"):
        await adapter(api).post(Target("C1", ""), chart_image(), metadata=METADATA)
    api = Api(**{"chat.postMessage": [refused]})
    rows = inventory.render(adapter(Api()), "chart_more_rows", {"n": "4"})
    with pytest.raises(PlatformError, match="invalid_blocks"):
        await adapter(api).post(Target("C1", ""), rows, metadata=METADATA)
    assert len(api.requests) == 1


async def test_a_file_is_deleted_by_its_id_and_a_file_already_gone_is_settled() -> None:
    api = Api(**{"files.delete": [ok()]})
    await adapter(api).delete(Posted("", "F1", "file"))
    assert api.sent("files.delete") == [{"file": "F1"}]
    assert {"file_not_found", "file_deleted"} <= slack_adapter.SlackAdapter.SETTLED


async def test_the_feedback_dialog_opens_as_a_modal_bound_to_the_note_input() -> None:
    api = Api(**{"views.open": [ok(), ok(), ok()]})
    platform = adapter(api)
    await platform.open_dialog("trigger-1", dialog(500))
    await platform.open_dialog("trigger-2", dialog(5000))
    await platform.open_dialog("trigger-3", dialog(0))
    first, capped, none = api.sent("views.open")
    assert first["trigger_id"] == "trigger-1"
    view = first["view"]
    assert (view["type"], view["callback_id"]) == ("modal", "loom_feedback_dialog")
    assert view["title"]["text"] == "Feedback" and view["submit"]["text"] == "Send"
    assert json.loads(view["private_metadata"])["r"] == "run-1"
    context, choice, note = view["blocks"]
    assert context["type"] == "context"
    assert (choice["block_id"], choice["optional"]) == ("choice", True)
    assert [o["value"] for o in choice["element"]["options"]] == ["wrong", "partly_correct"]
    assert [o["text"]["text"] for o in choice["element"]["options"]] == ["Wrong", "Partly correct"]
    assert (note["block_id"], note["optional"]) == ("note", True)
    assert note["element"]["max_length"] == 500 and note["element"]["multiline"] is True
    assert capped["view"]["blocks"][2]["element"]["max_length"] == blocks.NOTE_MAX == 3000
    assert [b["block_id"] for b in none["view"]["blocks"][1:]] == ["choice"]


async def test_the_admin_check_reads_the_user_afresh_at_each_call() -> None:
    def user(**flags: bool) -> httpx.Response:
        return ok(user={"id": "U2", "is_admin": False, "is_owner": False, **flags})

    answers = [user(is_admin=True), user(is_owner=True), user(is_primary_owner=True), user()]
    api = Api(**{"users.info": answers})
    platform = adapter(api)
    assert [await platform.is_workspace_admin("U2") for _ in range(4)] == [
        True,
        True,
        True,
        False,
    ]
    assert len(api.sent("users.info")) == 4


SUBMIT: dict[str, Any] = {
    "type": "view_submission",
    "team": {"id": "T1"},
    "user": {"id": "U2", "team_id": "T1"},
    "view": {
        "callback_id": "loom_feedback_dialog",
        "private_metadata": '{"t":"turn-1","r":"run-1"}',
        "state": {
            "values": {
                "choice": {
                    "choice": {"type": "radio_buttons", "selected_option": {"value": "wrong"}}
                },
                "note": {"note": {"type": "plain_text_input", "value": "Fridays too"}},
            }
        },
    },
}


def test_a_click_carries_its_trigger_and_a_sent_dialog_its_fields() -> None:
    clicked = events.to_action({**CLICK, "trigger_id": "trigger-1"}, "env-1")
    assert clicked is not None and clicked.trigger == "trigger-1"
    sent = events.to_dialog(SUBMIT, "env-2")
    assert sent is not None
    assert (sent.kind, sent.action, sent.requester, sent.workspace) == (
        "dialog_submit",
        "feedback_dialog",
        "U2",
        "T1",
    )
    assert sent.values == {"choice": "wrong", "note": "Fridays too"}
    assert sent.private == '{"t":"turn-1","r":"run-1"}'
    empty = {"choice": {"choice": {"selected_option": None}}, "note": {"note": {"value": None}}}
    blank = {**SUBMIT, "view": {**SUBMIT["view"], "state": {"values": empty}}}
    assert (dialog_values := events.to_dialog(blank, "env-3")) is not None
    assert dialog_values.values == {}
    other = {**SUBMIT, "view": {**SUBMIT["view"], "callback_id": "someone_else"}}
    assert events.to_dialog(other, "env-4") is None


async def test_a_sent_dialog_is_acked_with_the_answer_that_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    socket = Socket(
        [{"type": "hello"}, {"type": "interactive", "envelope_id": "env-1", "payload": SUBMIT}]
    )
    monkeypatch.setattr(events.websockets, "connect", lambda url, **kw: socket)
    api = Api(
        **{
            "apps.connections.open": [ok(url="wss://socket.example.com/1")],
            "auth.test": [ok(bot_id="B-own", user_id="U-own")],
        }
    )
    web = WebApi(
        "bot-token", "app-token", client=httpx.AsyncClient(transport=httpx.MockTransport(api))
    )
    platform = slack_adapter.SlackAdapter(web)
    connection = platform._events
    seen: list[PlatformEvent] = []
    async for event in connection._connection():
        seen.append(event)
        await platform.ack(event)
    assert [e.kind for e in seen] == ["dialog_submit"]
    assert socket.sent == [{"envelope_id": "env-1", "payload": {"response_action": "clear"}}]
