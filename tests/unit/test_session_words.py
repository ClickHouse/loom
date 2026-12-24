"""The dashboard's words for a session's receipt (frontend/src/lib/sessionWords.ts) cover each
code the server answers with and each reason the plugin counts, no more and no fewer, and say
what the CLI says (`loom.session_words`)."""

from __future__ import annotations

import re
from pathlib import Path

from loom import session_words as cli

from server.code.domain.clients import HOOK_CLIENTS
from server.core.recall_labels import RECALL_TRIGGERS
from server.insights.domain import session_receipt

ROOT = Path(__file__).resolve().parents[2]
WORDS = "frontend/src/lib/sessionWords.ts"
GATE = "integrations/claude-code-plugin/lib/recall-gate.mjs"
TOPIC = "integrations/claude-code-plugin/lib/topic-shift.mjs"
# An entry at exactly two spaces, bare or quoted, whose value is one string.
_ENTRY = re.compile(r'^  "?([a-z_]+)"?: "([^"]*)",$', re.MULTILINE)


def _words(rel: str, name: str) -> dict[str, str]:
    """The entries of the map `name` in `rel`."""
    text = (ROOT / rel).read_text()
    start = re.search(rf"^(export )?const {name}\b", text, re.MULTILINE)
    assert start, f"{rel} has no {name}"
    return dict(_ENTRY.findall(text[start.start() : text.index("\n}", start.start())]))


def test_every_trigger_and_reason_has_words() -> None:
    assert set(_words(WORDS, "TRIGGER_TEXT")) == {*RECALL_TRIGGERS, "agent_search", "unknown"}
    assert set(_words(WORDS, "PARTIAL_WORDS")) == {
        session_receipt.NO_AGENT_TURNS,
        session_receipt.STARTS_BEFORE,
        session_receipt.SESSION_OPEN,
        session_receipt.SUBAGENTS_NOT_COUNTED,
        session_receipt.SHARED_CONNECTION,
        session_receipt.UNPRICED_MODEL,
    }
    silent = _words(WORDS, "SILENT_WORDS")
    assert set(silent) == set(_words(GATE, "SILENT_WORDS"))
    topic = (ROOT / TOPIC).read_text()
    caps = dict(re.findall(r"^export const (\w+_MAX) = (\d+);", topic, re.MULTILINE))
    assert silent["limit"].endswith(f" of {caps['ADDED_MAX']}")
    assert silent["asked"] == f"after {caps['ASKED_MAX']} lookups"


def test_the_dashboards_words_equal_the_clis() -> None:
    assert set(_words(WORDS, "TRIGGER_TEXT")) == set(cli.TRIGGER_WORDS)
    assert _words(WORDS, "PARTIAL_WORDS") == dict(cli.PARTIAL_WORDS)
    # The dashboard has room for the limit itself.
    silent = _words(WORDS, "SILENT_WORDS")
    assert silent == {**cli.SILENT_WORDS, "limit": f"{cli.SILENT_WORDS['limit']} of 4"}
    text = (ROOT / WORDS).read_text()
    assert f'export const SILENT_OTHER = "{cli.SILENT_OTHER}";' in text
    assert f'export const TRUNCATED = "{cli.TRUNCATED}";' in text
    assert f'export const SESSIONLESS = "{cli.SESSIONLESS}";' in text
    assert f'const SESSION_CLIENT: AgentClientId = "{cli.SESSION_CLIENT}";' in text


def test_the_client_whose_calls_name_their_session_is_the_servers() -> None:
    named = [c.id for c in HOOK_CLIENTS.values() if c.mcp_attributed == "session"]
    assert named == [cli.SESSION_CLIENT]
