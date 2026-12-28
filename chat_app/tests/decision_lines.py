"""The decision lines every client shows (`tests/fixtures/decision_lines.json`, which the
server's and the dashboard's tests read too), its decisions by citation id, and a verified
citation of one as the SDK reads it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from loom.assistant import AssistantCitation

DECISION_LINES: dict[str, Any] = json.loads(
    (Path(__file__).parents[2] / "tests" / "fixtures" / "decision_lines.json").read_text(
        encoding="utf-8"
    )
)
DECISIONS: dict[str, dict[str, Any]] = {c["id"]: c["decision"] for c in DECISION_LINES["citations"]}
# The change history of the decision `history_citations` cite, one citation per version.
HISTORY: dict[str, Any] = DECISION_LINES["history"]


def decided(key: str, decision: dict[str, Any], **fields: Any) -> AssistantCitation:
    """A verified citation of `decision` under the memory key `key`."""
    text = f"[memory:{key}@v{decision['version']}]"
    return AssistantCitation("memory", text, True, ref=key, decision=decision, **fields)


def history_citations() -> list[AssistantCitation]:
    """A citation of each version `HISTORY` names, in the order of its citation numbers."""
    return [decided(h["memory_key"], h["decision"]) for h in DECISION_LINES["history_citations"]]
