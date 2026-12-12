"""The extraction reply's parse with its second key: the facts as `_parse_fact_list` reads
them, and the `user_corrections` list the coding-session prompt asks for beside them."""

from __future__ import annotations

from typing import Any

from server.memory.app.extract.models import ExtractedFact
from server.memory.app.extract.parse import facts_in, reply_payload
from server.memory.domain.user_corrections import MAX_ITEMS


class FactsAndCorrections:
    """A reply parser for `extract_from_messages`. `discards` belongs to the last parse;
    `user_corrections` holds the list of the first reply that carried one, None while no
    reply did (the key absent or not a list, a salvaged or unparseable reply), so a window
    the model did not examine never reads as one with no correction."""

    def __init__(self) -> None:
        self.discards: list[str] = []
        self.user_corrections: list[dict[str, Any]] | None = None

    def __call__(self, text: str) -> list[ExtractedFact]:
        self.discards.clear()
        payload = reply_payload(text)
        facts = facts_in(payload, discards=self.discards)
        items = payload.get("user_corrections")
        if self.user_corrections is None and isinstance(items, list):
            self.user_corrections = [i for i in items if isinstance(i, dict)][:MAX_ITEMS]
        return facts
