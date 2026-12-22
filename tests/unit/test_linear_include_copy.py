"""The dashboard's copy of a tracker item's data sets (frontend/src/lib/knowledgeSources.ts)
is the server's: the sets it offers, in their order, and those an item with no `include`
reads, which the edit dialog ticks for a held team."""

from __future__ import annotations

import json
import re
from pathlib import Path

from server.knowledge.domain.sources import LINEAR_DATA_SETS, LINEAR_DEFAULT_INCLUDE

TS = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "knowledgeSources.ts"


def _const(name: str) -> str:
    """The text of the array the dashboard's `name` constant holds."""
    found = re.search(rf"export const {name} = (\[.*?\]) as const;", TS.read_text(), re.S)
    assert found is not None, name
    return found[1]


def test_the_dashboard_s_default_data_sets_are_the_server_s() -> None:
    assert tuple(json.loads(_const("LINEAR_DEFAULT_INCLUDE"))) == LINEAR_DEFAULT_INCLUDE


def test_the_dashboard_offers_the_server_s_data_sets_in_their_order() -> None:
    values = re.findall(r'value: "([a-z_]+)"', _const("LINEAR_DATA_SETS"))
    assert tuple(values) == LINEAR_DATA_SETS
