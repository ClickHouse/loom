"""The dashboard's copies of what `knowledge.source.locate` answers and takes, held equal
to the server's: the keys of `LOCATE_STATE_WORDS` in frontend/src/lib/sourceLocate.ts are
`LocateState`'s values in the same order, so Check a link never shows a state as a bare
code, and its entry limits are the server's, so the dialog neither blocks an entry the
server takes nor sends one it refuses."""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

import pytest

from server.knowledge.domain import source_locate
from server.knowledge.domain.source_locate import LocateState

SOURCE_LOCATE = Path(__file__).resolve().parents[2] / "frontend/src/lib/sourceLocate.ts"


def test_the_dashboard_words_the_servers_states_in_order() -> None:
    m = re.search(
        r"export const LOCATE_STATE_WORDS = \{(.*?)\} as const;", SOURCE_LOCATE.read_text(), re.S
    )
    assert m, "LOCATE_STATE_WORDS not found in frontend/src/lib/sourceLocate.ts"
    assert tuple(re.findall(r"^\s*(\w+):", m.group(1), re.M)) == get_args(LocateState)


@pytest.mark.parametrize("name", ["LOCATE_MAX_ENTRIES", "ENTRY_MAX_CHARS"])
def test_the_dashboard_limits_are_the_servers(name: str) -> None:
    m = re.search(rf"^export const {name} = (\d+);$", SOURCE_LOCATE.read_text(), re.M)
    assert m, f"{name} not found in frontend/src/lib/sourceLocate.ts"
    assert int(m.group(1)) == getattr(source_locate, name)
