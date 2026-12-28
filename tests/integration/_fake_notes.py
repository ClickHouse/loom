"""The fake model of this process answering one fact for each `Note <key> reads <text>.` of
the messages it is asked about, under that key, for a test that extracts in this process
and names the keys it captures. The stock answer keys a fact by the first words of a
sentence of the prompt, the prompt's header included, so no test could name them."""

from __future__ import annotations

import re
from typing import Any

import pytest

NOTE = re.compile(r"Note (\w+) reads ([^.]+)\.")


@pytest.fixture
def notes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each `Note <key> reads <text>.` of the current messages extracted as the fact
    `<text>` under `<key>`. Skipped unless this process runs the fake model: the
    extraction runs here, whatever the server under test runs."""
    from server.llm import fake
    from server.llm.client import llm_is_fake

    if not llm_is_fake():
        pytest.skip("asserts the fake LLM's output (this process runs a real provider)")

    def _facts(user: str, *, agent_rules: bool = False) -> dict[str, Any]:
        current = user.rpartition("current_messages (extract from these):")[2]
        return {
            "facts": [
                {"key": m[1], "value": m[2], "source_message_indices": [0]}
                for m in NOTE.finditer(current)
            ]
        }

    monkeypatch.setattr(fake, "_extract_facts_from_user_prompt", _facts)
