"""The dashboard words every state `knowledge.source.locate` answers: the keys of
`LOCATE_STATE_WORDS` in frontend/src/lib/sourceLocate.ts are `LocateState`'s values, in the
same order, so Check a link never shows a state as a bare code."""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

from server.knowledge.domain.source_locate import LocateState

SOURCE_LOCATE = Path(__file__).resolve().parents[2] / "frontend/src/lib/sourceLocate.ts"


def test_the_dashboard_words_the_servers_states_in_order() -> None:
    m = re.search(
        r"export const LOCATE_STATE_WORDS = \{(.*?)\} as const;", SOURCE_LOCATE.read_text(), re.S
    )
    assert m, "LOCATE_STATE_WORDS not found in frontend/src/lib/sourceLocate.ts"
    assert tuple(re.findall(r"^\s*(\w+):", m.group(1), re.M)) == get_args(LocateState)
