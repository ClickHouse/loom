"""The set-aside reason words: the dashboard's copy in `frontend/src/lib/kinds.ts` says what
the server's labels say (`record_kinds.REASON_WORDS`), so a change to one reason's words
cannot leave the other behind."""

from __future__ import annotations

import re
from pathlib import Path

from server.memory.domain import record_kinds

TS = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "kinds.ts"


def _ts_record(name: str) -> dict[str, str]:
    """A `export const NAME: Record<string, string> = {...};` literal of the TS file."""
    body = re.search(
        rf"export const {name}: Record<string, string> = \{{(.*?)\}};", TS.read_text(), re.S
    )
    assert body, name
    return dict(re.findall(r'^\s*(\w+): "([^"]*)",$', body.group(1), re.M))


def test_the_dashboard_reason_words_are_the_servers() -> None:
    assert _ts_record("REASON_WORDS") == dict(record_kinds.REASON_WORDS)
