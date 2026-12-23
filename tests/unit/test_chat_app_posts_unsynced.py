"""A chat source never copies the chat app's own answers back into Loom.

The chat app marks every post with metadata of event type `loom_answer`
(`loom_chat_app.adapters.base.POST_TYPE`).
`chat_app/tests/fixtures/posts/answer_as_returned.json` is an answer post as the platform
returns it when a source reads the conversation: the chat kind's default author list
leaves it out of the source's copies, and keeps a person's message beside it.
"""

from __future__ import annotations

import json
from pathlib import Path

from server.knowledge.domain import slack
from server.knowledge.domain.source_controls import defaults

POST = Path(__file__).resolve().parents[2] / "chat_app/tests/fixtures/posts/answer_as_returned.json"


def test_an_answer_post_is_left_out_and_a_person_s_message_beside_it_is_kept() -> None:
    post = json.loads(POST.read_text(encoding="utf-8"))
    # The chat app's suite holds the fixture to the mark the app posts with.
    assert post["metadata"]["event_type"] == slack.ANSWER_APP_EVENT
    authors = defaults("slack", "source-1").exclude_authors
    assert slack.readable(post) and slack.excluded_author(post, authors)
    person = {
        "type": "message",
        "user": "U0ACME0003",
        "text": "When are deploys frozen?",
        "ts": "1714813200.000100",
        "thread_ts": "1714813200.000100",
    }
    assert slack.readable(person) and not slack.excluded_author(person, authors)
    # The mark alone leaves it out: the app's own ids are on no list.
    unmarked = {k: v for k, v in post.items() if k != "metadata"}
    assert not slack.excluded_author(unmarked, authors)
