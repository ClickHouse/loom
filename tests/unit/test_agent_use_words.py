"""The dashboard's words for the server's codes (frontend/src/lib/agentUseWords.ts) cover each
closed set the server answers with, no more and no fewer: a code the server adds without
words fails here rather than reaching a person as a code."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

import pytest

from server.code.domain.agent_use import EMPTY_REASONS, NEW_OP_KEYS, NOTE_CODES
from server.code.domain.clients import CLIENT_IDS, CLIENT_LABELS
from server.code.domain.hook_events import (
    DECISIONS,
    FOLLOWS,
    RAN_LOCALLY_REASONS,
    REASONS_BY_DECISION,
)

WORDS = "frontend/src/lib/agentUseWords.ts"
# An entry's key at exactly two spaces, bare or quoted; Biome may wrap its value onto the
# lines below, which sit deeper.
_KEY = re.compile(r'^  "?([a-z_:.-]+)"?: ', re.MULTILINE)
# An entry whose value is one string on its line.
_STRING_ENTRY = re.compile(r'^  "?([a-z_:.-]+)"?: "([^"]*)",$', re.MULTILINE)


def _block(name: str) -> str:
    """The lines of one exported map, up to its closing brace (`};` or `} as const;`)."""
    text = (Path(__file__).resolve().parents[2] / WORDS).read_text()
    start = text.index(f"export const {name}")
    return text[start : text.index("\n}", start)]


def _keys(name: str) -> set[str]:
    return set(_KEY.findall(_block(name)))


@pytest.mark.parametrize(
    ("name", "server"),
    [
        ("DECISION_WORDS", DECISIONS),
        ("DECISION_STATE", DECISIONS),
        ("REASON_WORDS", {r for rs in REASONS_BY_DECISION.values() for r in rs if r}),
        ("FOLLOW_WORDS", FOLLOWS),
        ("EMPTY_WORDS", EMPTY_REASONS),
        ("NOTE_PLACEMENT", NOTE_CODES),
        ("NEW_OP_WORDS", NEW_OP_KEYS),
    ],
)
def test_each_code_the_server_answers_has_words(name: str, server: Iterable[str]) -> None:
    keys = _keys(name)
    missing, extra = sorted(set(server) - keys), sorted(keys - set(server))
    assert not missing and not extra, f"edit {name} in {WORDS}: missing {missing}, extra {extra}"


def test_each_client_reads_as_the_server_labels_it_in_its_order() -> None:
    # CLIENT_ORDER is the map's key order: the client filter and the tables list clients
    # in the server's order.
    entries = _STRING_ENTRY.findall(_block("CLIENT_LABELS"))
    assert [k for k, _ in entries] == list(CLIENT_IDS), f"edit CLIENT_LABELS in {WORDS}"
    assert dict(entries) == dict(CLIENT_LABELS), f"edit CLIENT_LABELS in {WORDS}"


def test_setup_reasons_are_reasons_a_call_ran_locally() -> None:
    extra = sorted(_keys("SETUP_REASONS") - RAN_LOCALLY_REASONS)
    assert not extra, f"edit SETUP_REASONS in {WORDS}: not a ran_locally reason: {extra}"


def test_each_note_placed_beside_a_client_has_its_badge() -> None:
    placed = {
        code
        for code, where in _STRING_ENTRY.findall(_block("NOTE_PLACEMENT"))
        if where == "client-badge"
    }
    assert placed and _keys("CLIENT_BADGE_WORDS") == placed, f"edit CLIENT_BADGE_WORDS in {WORDS}"
