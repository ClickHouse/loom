"""The first platform's message syntax as the one plain text the core reads, and the
reads a follow-up makes: a whole thread, the messages since a question, and a link to it."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from loom.assistant import AssistantCitation
from loom_chat_app import inventory, sources, threads
from loom_chat_app.adapters.base import THREAD_MAX, MessageRef, ThreadRef
from loom_chat_app.adapters.slack import blocks, events, text
from loom_chat_app.adapters.slack.calls import PlatformError
from loom_chat_app.config import UiConfig
from loom_chat_app.loom_client import AnswerResult
from loom_chat_app.renderer import compose, ir, split

from adapters.test_slack_adapter import DM, OWN_BOT, Api, adapter, ok


async def _person(user_id: str) -> str:
    return {"U2": "Grace"}.get(user_id, "")


async def _conversation(conversation: str) -> str:
    return {"C2": "random"}.get(conversation, "")


NAMES = text.Names("U-app", OWN_BOT, _person, _conversation)
INSTALL = {"bot_id": OWN_BOT, "user_id": "U-app", "url": "https://acme.example.com/"}
ASKED = "1714813200.000100"  # the question's key: its time, to the microsecond
ASKED_AT = datetime.fromtimestamp(float(ASKED), UTC)
LATER = datetime(2030, 1, 1, tzinfo=UTC)  # after every message of a thread
GONE = httpx.Response(200, json={"ok": False, "error": "thread_not_found"})


@pytest.mark.parametrize(
    ("written", "plain"),
    [
        ("<#C1|general> is quiet", "#general (id C1) is quiet"),
        ("<#C2>", "#random (id C2)"),
        ("<#C3>", "#(id C3)"),
        ("<@U-app> when are deploys frozen?", "when are deploys frozen?"),
        ("ask <@U2>", "ask Grace"),
        ("ask <@U3|ada>", "ask ada"),
        ("ask <@U4>", "ask someone"),
        ("<!subteam^S1|@oncall> please", "@oncall please"),
        ("<!subteam^S1> please", "@group please"),
        ("<!date^1714813200^{date_short}|May 4> it is", "May 4 it is"),
        ("<!here> <!channel> <!everyone>", "@here @channel @everyone"),
        ("<mailto:ada@example.com|Ada>", "Ada"),
        ("<mailto:ada@example.com>", "ada@example.com"),
        (
            "<https://example.com/a?b=1&amp;c=2|the guide>",
            "the guide (https://example.com/a?b=1&c=2)",
        ),
        ("<https://example.com/a>", "https://example.com/a"),
        ("a &lt; b &amp;&amp; c &gt; d", "a < b && c > d"),
    ],
)
async def test_each_form_of_the_platform_s_syntax_reads_as_plain_text(
    written: str, plain: str
) -> None:
    assert await text.plain(written, NAMES) == plain


def _answer_item(header: tuple[Any, ...] = ()) -> dict[str, Any]:
    """The app's answer post with two sources, as the thread read returns it."""
    cited = (
        AssistantCitation(
            "doc",
            "[doc:a]",
            True,
            ref="a",
            title="Deploy handbook",
            date="2026-03-02",
            link="https://wiki.example.com/a",
        ),
        AssistantCitation(
            "doc",
            "[doc:b]",
            True,
            ref="b",
            title="Holiday calendar",
            link="https://wiki.example.com/b",
        ),
    )
    answer = AnswerResult(
        "Deploys freeze on **Fridays** [doc:a] & [holidays](https://wiki.example.com/b) [doc:b].",
        "run-1",
        "ok",
        cited,
        support="supported",
    )
    numbered_text, numbered = sources.number(answer.text, answer.citations)
    parsed = compose.parse(answer, numbered_text, UiConfig())
    body, tail = compose.answer_document(
        answer, parsed, numbered, ui=UiConfig(), home="handbook", header=header
    )
    return _posted(body, tail)


def _posted(body: list[ir.Block], tail: list[ir.Block]) -> dict[str, Any]:
    """An answer post of `body` and `tail` in one message, as the thread read returns it."""
    [part], _ = split.parts(body, tail, blocks.LIMITS, omission=lambda chars: ir.Rule())
    [rendered] = inventory.render_parts(adapter(Api()), "answer", [part], {})
    payload = {"run_id": "run-1", "turn_id": "turn-1", "part": "answer", "seq": "1/1"}
    return {
        "ts": "171.2",
        "bot_id": OWN_BOT,
        "blocks": rendered.body["blocks"],
        "text": rendered.body["text"],
        "metadata": {"event_type": "loom_answer", "event_payload": payload},
    }


@pytest.mark.parametrize("header", [False, True], ids=["plain", "delivered"])
async def test_the_app_s_answer_reads_as_its_text_and_its_sources_titles(header: bool) -> None:
    link = "https://acme.example.com/archives/C1/p171"
    lines = threads.delivery_header("When?", link) if header else ()
    found = await text.render("D1", _answer_item(lines), NAMES)
    assert found is not None
    assert found.text == (
        "Deploys freeze on *Fridays* [1] & holidays (https://wiki.example.com/b) [2].\n"
        "Sources: Deploy handbook (Mar 2026); Holiday calendar"
    )
    assert (found.is_self, found.from_bot, found.meta_part, found.author_name) == (
        True,
        True,
        "answer",
        "",
    )


async def test_the_app_s_answer_reads_without_its_omitted_line_or_small_print() -> None:
    cited = AssistantCitation(
        "doc", "[doc:a]", True, ref="a", title="Deploy handbook", link="https://wiki.example.com/a"
    )
    answer = AnswerResult(
        "Deploys freeze on Fridays [doc:a].", "run-1", "ok", (cited,), support="unsupported"
    )
    numbered_text, numbered = sources.number(answer.text, answer.citations)
    ui = UiConfig(dashboard_url="https://loom.example.com")
    parsed = compose.parse(answer, numbered_text, ui)
    body, tail = compose.answer_document(
        answer, parsed, numbered, ui=ui, home="handbook", files=("plan.pdf",)
    )
    omitted = compose.omission(1234, ui=ui, home="handbook", run_id="run-1")
    found = await text.render("D1", _posted([*body, omitted], tail), NAMES)
    assert found is not None
    assert found.text == "Deploys freeze on Fridays [1].\nSources: Deploy handbook"


async def test_a_message_reads_with_its_attachments_and_its_author_s_name() -> None:
    item = {"ts": "171.3", "user": "U2", "text": "see <#C2>", "files": [{"name": "plan.pdf"}]}
    found = await text.render("C1", item, NAMES)
    assert found is not None
    assert (found.text, found.author, found.author_name) == (
        "see #random (id C2)\n[attachment: plan.pdf]",
        "U2",
        "Grace",
    )
    assert found.files == ("plan.pdf",) and not found.from_bot


async def test_another_bot_s_post_carries_its_name_and_the_app_s_progress_its_part() -> None:
    bot = {
        "ts": "171.4",
        "bot_id": "B-other",
        "text": "Build passed",
        "bot_profile": {"name": "CI"},
    }
    found = await text.render("C1", bot, NAMES)
    assert found is not None and (found.from_bot, found.is_self, found.author_name) == (
        True,
        False,
        "CI",
    )
    payload = {"run_id": "", "turn_id": "turn-1", "part": "progress"}
    progress = {
        "ts": "171.5",
        "bot_id": OWN_BOT,
        "text": "Searching documents",
        "metadata": {"event_type": "loom_answer", "event_payload": payload},
    }
    mine = await text.render("C1", progress, NAMES)
    assert mine is not None and (mine.is_self, mine.meta_part) == (True, "progress")


@pytest.mark.parametrize(
    "item", [{"ts": "171.6", "subtype": "tombstone", "text": ""}, {"ts": "", "text": "x"}]
)
async def test_a_deleted_message_or_one_with_no_time_reads_as_none(item: dict[str, Any]) -> None:
    assert await text.render("C1", item, NAMES) is None


async def test_a_permalink_names_the_message_and_in_a_thread_its_thread() -> None:
    platform = adapter(Api(**{"auth.test": [ok(**INSTALL)]}))
    top = await platform.permalink(MessageRef("C1", "1714813200.000100"))
    assert top == "https://acme.example.com/archives/C1/p1714813200000100"
    reply = await platform.permalink(MessageRef("C1", "1714813200.000100"), "1714813100.000100")
    assert reply == (
        "https://acme.example.com/archives/C1/p1714813200000100?thread_ts=1714813100.000100&cid=C1"
    )


async def test_a_permalink_with_no_workspace_url_fails() -> None:
    platform = adapter(Api(**{"auth.test": [ok(bot_id=OWN_BOT, user_id="U-app")]}))
    with pytest.raises(PlatformError, match="invalid_response"):
        await platform.permalink(MessageRef("C1", "171.1"))


# The app's own post keeps the count of a whole page at the limit: only the next page
# says whether more were posted.
@pytest.mark.parametrize(("limit", "counted"), [(5, (3, False)), (3, (3, False)), (2, (2, True))])
async def test_the_messages_since_a_question_at_the_top_are_read_page_by_page(
    limit: int, counted: tuple[int, bool]
) -> None:
    first = [
        {"ts": "171.3", "user": "U2"},
        {"ts": "171.4", "bot_id": OWN_BOT},
        {"ts": "171.5", "user": "U3"},
    ]
    pages = [
        ok(messages=first, has_more=True, response_metadata={"next_cursor": "c1"}),
        ok(messages=[{"ts": "171.6", "user": "U3"}], has_more=False),
    ]
    api = Api(**{"auth.test": [ok(**INSTALL)], "conversations.history": pages})
    assert await adapter(api).count_since("C1", "", ASKED_AT, limit=limit) == counted
    sent = api.sent("conversations.history")
    assert [s.get("cursor", "") for s in sent] == ["", "c1"]
    assert {(s["oldest"], s["inclusive"], s["limit"]) for s in sent} == {
        (ASKED, "false", str(limit))
    }


@pytest.mark.parametrize(("limit", "counted"), [(5, (3, False)), (2, (2, True))])
async def test_the_messages_since_a_question_in_a_thread_are_read_page_by_page(
    limit: int, counted: tuple[int, bool]
) -> None:
    root = {"ts": "171.1", "user": "U1"}
    first = [root, {"ts": "171.3", "bot_id": OWN_BOT}]
    first += [{"ts": "171.4", "user": "U2"}, {"ts": "171.5", "user": "U2"}]
    pages = [
        ok(messages=first, response_metadata={"next_cursor": "c1"}),
        ok(messages=[root, {"ts": "171.6", "user": "U3"}]),
    ]
    api = Api(**{"auth.test": [ok(**INSTALL)], "conversations.replies": pages})
    found = await adapter(api).count_since("C1", "171.1", ASKED_AT, limit=limit)
    assert found == counted
    sent = api.sent("conversations.replies")
    assert [s.get("cursor", "") for s in sent] == ["", "c1"]
    assert {(s["ts"], s["oldest"], s["inclusive"]) for s in sent} == {("171.1", ASKED, "false")}


@pytest.mark.parametrize(
    ("thread_key", "method"),
    [("", "conversations.history"), ("171.1", "conversations.replies")],
    ids=["top", "thread"],
)
async def test_counting_stops_where_a_thread_read_does(thread_key: str, method: str) -> None:
    # Every page holds only the app's own posts, so the count never passes its limit.
    mine = [{"ts": "171.2", "bot_id": OWN_BOT}]
    api = Api(
        **{
            "auth.test": [ok(**INSTALL)],
            method: lambda r: ok(messages=mine, response_metadata={"next_cursor": "c"}),
        }
    )
    found = await adapter(api).count_since("C1", thread_key, ASKED_AT, limit=100)
    assert found == (0, True)
    assert len(api.sent(method)) == THREAD_MAX // 100


async def test_a_thread_is_read_page_by_page_once_each_message() -> None:
    root = {"ts": "171.1", "user": "U1", "text": "<@U-app> who owns deploys?"}
    pages = [
        ok(
            messages=[root, {"ts": "171.2", "user": "U2", "text": "a"}],
            response_metadata={"next_cursor": "c1"},
        ),
        ok(messages=[root, {"ts": "171.3", "user": "U2", "text": "b"}]),
    ]
    api = Api(
        **{
            "auth.test": [ok(**INSTALL)],
            "users.info": lambda r: ok(user={"id": "U", "profile": {"display_name": "Grace"}}),
            "conversations.replies": pages,
        }
    )
    found = await adapter(api).thread(ThreadRef("C1", "171.1"), before=LATER, keep=50)
    assert [(m.ref.key, m.text) for m in found] == [
        ("171.1", "who owns deploys?"),
        ("171.2", "a"),
        ("171.3", "b"),
    ]
    sent = api.sent("conversations.replies")
    assert [s.get("cursor", "") for s in sent] == ["", "c1"]
    assert {s["include_all_metadata"] for s in sent} == {"true"}


async def test_a_thread_read_looks_names_up_only_where_the_history_may_keep_a_message() -> None:
    def said(ts: str, user: str, words: str) -> dict[str, Any]:
        return {"ts": ts, "user": user, "text": f"{words} <@{user}>"}

    payload = {"run_id": "run-1", "turn_id": "turn-1", "part": "answer"}
    mine = {
        "ts": "171.4",
        "bot_id": OWN_BOT,
        "text": "The platform team.",
        "metadata": {"event_type": "loom_answer", "event_payload": payload},
    }
    messages = [said("171.1", "U1", "first"), said("171.2", "U2", "second")]
    messages += [{"ts": "171.3", "user": "U3", "text": "<@U-app>"}, mine]
    messages += [said("171.5", "U5", "fifth"), said("171.7", "U7", "after")]
    api = Api(
        **{
            "auth.test": [ok(**INSTALL)],
            "users.info": lambda r: ok(user={"id": "U", "profile": {"display_name": "Grace"}}),
            "conversations.replies": [ok(messages=messages)],
        }
    )
    before = datetime.fromtimestamp(171.6, UTC)
    found = await adapter(api).thread(ThreadRef("C1", "171.1"), before=before, keep=2)
    # The newest two others' messages with text before the question, the empty one not
    # counted, and the app's own answer read whole; the rest bare.
    assert [(m.ref.key, m.text, m.author_name) for m in found] == [
        ("171.1", "", ""),
        ("171.2", "second Grace", "Grace"),
        ("171.3", "", "Grace"),
        ("171.4", "The platform team.", ""),
        ("171.5", "fifth Grace", "Grace"),
        ("171.7", "", ""),
    ]
    assert [s["user"] for s in api.sent("users.info")] == ["U5", "U3", "U2"]


async def test_each_name_is_asked_for_once_a_refused_one_too() -> None:
    refused = httpx.Response(200, json={"ok": False, "error": "user_not_found"})
    hidden = httpx.Response(200, json={"ok": False, "error": "channel_not_found"})
    messages = [
        {"ts": "171.1", "user": "U1", "text": "ask <@U9|ada> in <#C9> or <#C2>"},
        {"ts": "171.2", "user": "U1", "text": "<@U9> is in <#C9>, see <#C2>"},
    ]
    api = Api(
        **{
            "auth.test": [ok(**INSTALL)],
            "users.info": lambda r: (
                refused
                if "U9" in str(r.url)
                else ok(user={"id": "U1", "profile": {"display_name": "Grace"}})
            ),
            "conversations.info": lambda r: (
                hidden if "C9" in str(r.url) else ok(channel={"id": "C2", "name": "random"})
            ),
            "conversations.replies": [ok(messages=messages)],
        }
    )
    found = await adapter(api).thread(ThreadRef("C1", "171.1"), before=LATER, keep=50)
    assert [m.text for m in found] == [
        "ask ada in #(id C9) or #random (id C2)",
        "someone is in #(id C9), see #random (id C2)",
    ]
    assert sorted(s["user"] for s in api.sent("users.info")) == ["U1", "U9"]
    assert sorted(s["channel"] for s in api.sent("conversations.info")) == ["C2", "C9"]


@pytest.mark.parametrize(
    "kind",
    [{"is_private": True}, {"is_mpim": True, "is_private": True}, {"is_im": True}],
    ids=["private", "group_direct", "direct"],
)
async def test_a_conversation_that_is_not_public_is_referenced_by_its_id_alone(
    kind: dict[str, bool],
) -> None:
    # The app is in the conversation, so the platform names it to the app.
    messages = [{"ts": "171.1", "user": "U1", "text": "see <#C7> and <#C7>"}]
    api = Api(
        **{
            "auth.test": [ok(**INSTALL)],
            "users.info": lambda r: ok(user={"id": "U1", "profile": {"display_name": "Grace"}}),
            "conversations.info": lambda r: ok(
                channel={"id": "C7", "name": "launch-plans", **kind}
            ),
            "conversations.replies": [ok(messages=messages)],
        }
    )
    found = await adapter(api).thread(ThreadRef("C1", "171.1"), before=LATER, keep=50)
    assert [m.text for m in found] == ["see #(id C7) and #(id C7)"]
    assert len(api.sent("conversations.info")) == 1


async def test_a_thread_that_is_gone_reads_as_what_was_read_of_it() -> None:
    api = Api(**{"auth.test": [ok(**INSTALL)], "conversations.replies": [GONE]})
    assert await adapter(api).thread(ThreadRef("C1", "171.1"), before=LATER, keep=50) == []


def test_an_edit_that_adds_the_app_s_mention_says_so() -> None:
    edited = {
        **DM,
        "event": {
            "type": "message",
            "channel_type": "im",
            "channel": "D1",
            "subtype": "message_changed",
            "message": {"user": "U1", "text": "<@U-app> edited", "ts": "1714813200.000100"},
            "previous_message": {"user": "U1", "text": "edited", "ts": "1714813200.000100"},
        },
    }
    event = events.to_event(edited, "env-1", own_user="U-app")
    assert event is not None and (event.kind, event.mention_added) == ("edit", True)
    # An edit of a message that already mentioned the app adds no mention.
    again = {**edited, "event": {**edited["event"], "previous_message": edited["event"]["message"]}}
    assert events.to_event(again, "env-2", own_user="U-app").mention_added is False  # type: ignore[union-attr]
