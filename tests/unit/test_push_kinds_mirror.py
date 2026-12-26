"""The dashboard's push kinds are the server's: `PROVIDER_KINDS` and `HINT_KINDS` in
frontend/src/api/sourcePush.ts name the kinds of `source_push.PROVIDER_KINDS` and
`source_push.HINT_KINDS`, so a source's menu offers push notifications, and its dialog the
signing schemes, for exactly the kinds the server sets up."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from server.knowledge.domain import source_push

PUSH_API = Path(__file__).resolve().parents[2] / "frontend/src/api/sourcePush.ts"


@pytest.mark.parametrize("name", ["PROVIDER_KINDS", "HINT_KINDS"])
def test_the_dashboard_lists_the_servers_kinds(name: str) -> None:
    m = re.search(rf"export const {name} = \[(.*?)\];", PUSH_API.read_text(), re.S)
    assert m, f"{name} not found in frontend/src/api/sourcePush.ts"
    kinds = re.findall(r'"(\w+)"', m.group(1))
    assert len(kinds) == len(set(kinds))
    assert set(kinds) == getattr(source_push, name)
