"""The dashboard's words for a decision by where it came from
(frontend/src/lib/decisionWords.ts) cover each origin the server serves, no more and no
fewer, each with its badge, what Confirm means there and what the Mark as wrong dialog
says a mark does; a chat decision's words name no product and never a thread, since `chat`
covers threads and channel-days alike. The server's own origin words
(`review_copy.ORIGIN_WORDS`, for refusals) cover the mined origins exactly and name no
product: a refusal names the item's source by its name.
`loom review` names each origin with the dashboard's badge."""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

from loom import cli_review

from server.memory.api.models_trust import Origin
from server.memory.domain.lineage import DISCUSSION_ORIGINS, ORIGINS
from server.memory.domain.review_copy import ORIGIN_WORDS
from server.memory.domain.review_state import MINED_ORIGINS

WORDS = "frontend/src/lib/decisionWords.ts"
# An entry of ORIGIN_WORDS: its key at two spaces, then its object, on one line or wrapped.
_ENTRY = re.compile(r"^  ([a-z]+): \{(.*?)\},?$", re.MULTILINE | re.DOTALL)
# A field's words: a string, a constant, or the mark-wrong sentence of a place.
_FIELD = re.compile(r'(\w+):\s+(?:"([^"]*)"|([A-Z_]+)\b|markWrong\("([^"]*)"\))')
_MARK_WRONG = re.compile(r"function markWrong\(place: string\): string \{\s*return `([^`]*)`;")


def _entries() -> dict[str, dict[str, str]]:
    text = (Path(__file__).resolve().parents[2] / WORDS).read_text()
    consts = dict(re.findall(r'^const ([A-Z_]+) = "([^"]*)";$', text, re.MULTILINE))
    mark = _MARK_WRONG.search(text)
    assert mark, f"markWrong not found in {WORDS}"
    start = text.index("export const ORIGIN_WORDS")
    block = text[start : text.index("\n};", start) + 1]
    out: dict[str, dict[str, str]] = {}
    for key, body in _ENTRY.findall(block):
        out[key] = {
            name: lit or (consts[const] if const else mark[1].replace("${place}", place))
            for name, lit, const, place in _FIELD.findall(body)
        }
    return out


def test_every_origin_has_its_badge_and_confirm_words() -> None:
    entries = _entries()
    assert set(entries) == set(ORIGINS) == set(get_args(Origin))
    for origin, words in entries.items():
        assert words.get("badge"), origin
        assert words.get("confirmTip", "").startswith("Confirm "), origin


def test_a_discussions_confirm_says_it_is_no_agreement() -> None:
    entries = _entries()
    for origin in DISCUSSION_ORIGINS:
        assert "It doesn't mean you agree." in entries[origin]["confirmTip"]
    for origin in set(ORIGINS) - set(DISCUSSION_ORIGINS):
        assert entries[origin]["confirmTip"] == "Confirm this decision is right, as written."


def test_the_mark_dialog_says_what_a_mark_does_where_the_decision_came_from() -> None:
    entries = _entries()
    places = {
        "meeting": "in this transcript",
        "chat": "in this conversation",
        "email": "in this email thread",
        "issue": "in this issue",
        "document": "in this document",
    }
    for origin, words in entries.items():
        mark = words.get("markWrong", "")
        assert mark.startswith("Mark this decision as wrong? It leaves search"), origin
        assert mark.endswith("You or a namespace admin can reopen it from the decision."), origin
        assert "Undo" not in mark, origin
        if origin in places:
            assert "will not mine it again from this quote " + places[origin] + "." in mark
        else:
            assert "mine" not in mark, origin


def test_chat_words_name_no_product_and_never_a_thread() -> None:
    chat = _entries()["chat"]
    assert chat["badge"] == "From a chat conversation"
    assert all("thread" not in text.lower() for text in chat.values())
    for words in ORIGIN_WORDS["chat"]:
        assert "thread" not in words and "Slack" not in words


def test_the_servers_origin_words_cover_the_mined_origins() -> None:
    assert set(ORIGIN_WORDS) == set(MINED_ORIGINS)


def test_the_cli_names_each_origin_with_the_dashboards_badge() -> None:
    """Each origin but chat, whose badge names a product the command's words leave out."""
    badges = {o: w["badge"] for o, w in _entries().items()}
    assert dict(cli_review.ORIGIN_WORDS) == badges | {"chat": "From a chat conversation"}
