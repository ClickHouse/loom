"""Mentions in an answer's text, as synced chat documents can carry them, post as the
plain text a thread message reads as: no broadcast, group, person or conversation mention
survives into the post, and the platform is asked to add none."""

from __future__ import annotations

import json

from adapters.test_slack_adapter import Api, adapter, ok
from adapters.test_slack_text import INSTALL, NAMES
from loom_chat_app import inventory
from loom_chat_app.adapters.slack import text
from loom_chat_app.config import UiConfig
from loom_chat_app.loom_client import AnswerResult
from loom_chat_app.renderer import compose

SAID = (
    "Ask <!channel>, <!here>, <!subteam^S1|@ops>, <@U2>, <@U3|ada> and @everyone in <#C1|deploys>."
)


def _api() -> Api:
    def person(request: object) -> object:
        return ok(user={"id": "U2", "profile": {"display_name": "Grace"}})

    def conversation(request: object) -> object:
        return ok(channel={"id": "C9", "name": "secret-plans", "is_private": True})

    return Api(
        **{"auth.test": [ok(**INSTALL)], "users.info": person, "conversations.info": conversation}
    )


async def test_each_mention_reads_as_a_thread_message_reads_it() -> None:
    platform = adapter(_api())
    assert await platform.plain_mentions(SAID) == (
        "Ask @channel, @here, @ops, Grace, Grace and @everyone in #deploys (id C1)."
    )
    # The same syntax reads the same in a thread's history.
    assert await text.mentions(SAID, NAMES) == await text.plain(SAID, NAMES)


async def test_the_app_s_own_mention_is_removed() -> None:
    assert await adapter(_api()).plain_mentions("<@U-app> Ask <@U2>.") == " Ask Grace."


async def test_a_private_conversation_with_no_label_reads_by_its_id_alone() -> None:
    assert await adapter(_api()).plain_mentions("See <#C9>.") == "See #(id C9)."


async def test_markup_that_is_no_mention_keeps_its_text() -> None:
    sample = "<!DOCTYPE html> <!-- note --> <![CDATA[x]]> <!date^1714813200^{date}|3 May>"
    assert await adapter(_api()).plain_mentions(sample) == (
        "<!DOCTYPE html> <!-- note --> <![CDATA[x]]> 3 May"
    )


async def test_an_answer_with_mentions_posts_none() -> None:
    platform = adapter(_api())
    answer = AnswerResult(SAID, "run-1", "ok", (), support="supported")
    text, numbered = await compose.answer_text(platform, answer, show_statements=False)
    blocks = compose.parse(answer, text, UiConfig())
    [part], _ = compose.answer_parts(
        answer, blocks, numbered, platform.limits, ui=UiConfig(), home="handbook"
    )
    [rendered] = inventory.render_parts(platform, "answer", [part], {})
    dumped = json.dumps(rendered.body)
    assert not any(token in dumped for token in ("<!", "<@", "<#"))
    assert rendered.body["link_names"] is False and rendered.body["parse"] == "none"
    assert "Grace" in rendered.text and "@everyone" in rendered.text
