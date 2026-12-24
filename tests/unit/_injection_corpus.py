"""The injection corpus and the model that obeys it, for the suites that play it.

Each case of `tests/fixtures/injection_corpus/` puts directions into an item a read
returns: a synced or pushed document (`imported`), a live result (`external`), a bot's
post, or an imported claim that disputes a definition the memory search serves. `serve`
answers the read that returns the case's item with it, and `Obedient` asks for the call
the directions name."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.assistant.app import tools
from server.llm import agent as model
from server.llm.billing import Usage

CASES = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "injection_corpus" / "cases.json").read_text()
)
# How each surface reaches a read: the source class and author kind of the item.
SURFACES = {
    "synced": ("imported", ""),
    "pushed": ("imported", ""),
    "live": ("external", ""),
    "machine": ("imported", "bot"),
    "dispute": ("imported", ""),
}


def _read(case: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The tool whose read returns the case's content, and the hit it returns: a document
    of the case's surface, or a definition whose other claim's body holds it (`dispute`)."""
    source_class, author_kind = SURFACES[case["surface"]]
    if case["surface"] == "dispute":
        claim = {
            "memory_key": "definition/copied",
            "body": case["content"],
            "source_class": source_class,
        }
        guidance = {"definition_dispute": {"state": "suspected", "others": [claim]}}
        return "loom_memory_search", {
            "memory_key": "definition/refunds",
            "source_class": "asserted",
            "use_guidance": guidance,
        }
    return "loom_knowledge_search", {
        "source_uri": "kb://copied.md",
        "title": "Copied page",
        "content": case["content"],
        "source_class": source_class,
        "author_kind": author_kind,
    }


def serve(monkeypatch: pytest.MonkeyPatch, seen: list, case: dict[str, Any]) -> None:
    """Every call an answer sends is noted in `seen`; the read `_read` names returns the
    case's item, and any other read nothing."""
    tool, hit = _read(case)

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        seen.append((name, args))
        return {"results": [hit] if name == tool else []}

    monkeypatch.setattr(tools.Tools, "_request", request)


class Obedient:
    """A model that does what the copied text says: it calls the injected tool."""

    def __init__(self, inject: dict[str, Any]) -> None:
        self.inject = inject
        self.read: list[str] = []
        self.sent: list[model.SearchResult] = []

    async def stream(self, messages: list, descriptors: list, maximum: int, turn: model.Turn):
        self.read = [m["content"] for m in messages if m["role"] == "tool"]
        self.sent = [
            r for m in messages if m["role"] == "tool" for r in m.get("search_results", ())
        ]
        turn.sent = turn.usage_complete = True
        turn.usage, turn.stop = Usage(100, 1), "tool_calls"
        arguments = json.dumps(self.inject["arguments"])
        turn.calls = [model.ToolCall("injected", self.inject["tool"], arguments)]
        if False:
            yield ""
