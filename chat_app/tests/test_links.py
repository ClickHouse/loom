"""A link the answer writes stays a link only to a host a verified citation names, or the
configured docs or dashboard host; any other shows as its URL in code, which the platform
never makes a link, and no post asks the platform for a preview or a link of its own."""

from __future__ import annotations

import pytest
from loom.assistant import AssistantCitation
from loom_chat_app.adapters.slack import blocks
from loom_chat_app.config import UiConfig
from loom_chat_app.loom_client import AnswerResult
from loom_chat_app.renderer import compose, ir, markdown

CITED = "https://wiki.example.com/handbook/deploys?rev=7#freeze"
DOC = AssistantCitation("doc", "[doc:d]", True, ref="d", link=CITED)
DEFAULTS = UiConfig()


def shown(text: str, ui: UiConfig = DEFAULTS) -> str:
    """The answer's first block as the platform's markup."""
    answer = AnswerResult(text, "run-1", "ok", (DOC,))
    [block, *_] = markdown.parse(text, compose.cited(answer, ui))
    doc = ir.Document("answer", "thread", (block,), {})
    [section] = blocks.render(doc).body["blocks"]
    return str(section["text"]["text"])


@pytest.mark.parametrize(
    ("text", "markup"),
    [
        (
            "See [the plan](https://evil.example.net/plan).",
            "See the plan (`https://evil.example.net/plan`).",
        ),
        ("See https://evil.example.net/plan.", "See `https://evil.example.net/plan`."),
        (
            "See [the plan](https://user:pw@wiki.example.com/handbook/deploys).",
            "See the plan (`https://user:pw@wiki.example.com/handbook/deploys`).",
        ),
        (
            "See ![the plan](https://evil.example.net/plan.png).",
            "See the plan (`https://evil.example.net/plan.png`).",
        ),
        # Never parsed as a link: it stays the text it is.
        ("See [the plan](javascript:alert(1)).", "See [the plan](javascript:alert(1))."),
    ],
)
def test_a_link_to_an_uncited_host_shows_as_its_url_in_code(text: str, markup: str) -> None:
    assert shown(text) == markup


def test_a_cited_host_keeps_the_link_and_only_the_query_and_fragment_the_citation_has() -> None:
    same = shown(f"See [the freeze]({CITED}).")
    assert same == f"See <{CITED}|the freeze>."
    other_query = shown("See [it](https://wiki.example.com/handbook/deploys?rev=8#other).")
    assert other_query == "See <https://wiki.example.com/handbook/deploys|it>."
    other_page = shown("See [it](https://wiki.example.com/handbook/other?rev=7#freeze).")
    assert other_page == "See <https://wiki.example.com/handbook/other|it>."
    bare = shown("See https://wiki.example.com/handbook/deploys.")
    assert bare == (
        "See <https://wiki.example.com/handbook/deploys|https://wiki.example.com/handbook/deploys>."
    )


def test_the_configured_docs_and_dashboard_hosts_may_be_linked() -> None:
    ui = UiConfig(
        docs_base_url="https://docs.example.com/loom", dashboard_url="https://loom.example.com"
    )
    assert shown("See [the guide](https://docs.example.com/loom/guide/).", ui) == (
        "See <https://docs.example.com/loom/guide/|the guide>."
    )
    assert "`https://docs.example.com/loom/guide/`" in shown(
        "See [the guide](https://docs.example.com/loom/guide/)."
    )


def test_a_url_keeps_the_characters_that_would_end_the_link_encoded() -> None:
    link = ir.Link("a|b <c>", "https://wiki.example.com/a|b<c>")
    doc = ir.Document("answer", "thread", (ir.Paragraph((link,)),), {})
    [section] = blocks.render(doc).body["blocks"]
    assert section["text"]["text"] == "<https://wiki.example.com/a%7Cb%3Cc%3E|a|b &lt;c&gt;>"


def test_every_post_asks_for_no_preview_and_no_link_of_the_platform_s_own() -> None:
    body = blocks.render(ir.Document("lost_answer", "thread", (), {})).body
    assert (body["unfurl_links"], body["unfurl_media"]) == (False, False)
    assert (body["parse"], body["link_names"]) == ("none", False)
