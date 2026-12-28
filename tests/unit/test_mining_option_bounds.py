"""The CLI and the dashboard check a source's mining budget and quiet period with the
server's bounds: their copies (`server/cli/knowledge_source.py`,
`frontend/src/flows/sourceDetail/DecisionMining.tsx`) equal the `le` bounds of
`KnowledgeSourceMiningOptions`, which neither imports."""

from __future__ import annotations

import re
from pathlib import Path

from annotated_types import Le

from server.cli import knowledge_source as cli
from server.knowledge.api.models_sources import KnowledgeSourceMiningOptions

CARD = (
    Path(__file__).resolve().parents[2]
    / "frontend"
    / "src"
    / "flows"
    / "sourceDetail"
    / "DecisionMining.tsx"
)


def _most(field: str) -> float:
    """The `le` bound of `field` on the options the update and the add take."""
    metadata = KnowledgeSourceMiningOptions.model_fields[field].metadata
    [bound] = [m.le for m in metadata if isinstance(m, Le)]
    return float(bound)  # type: ignore[arg-type]


def _const(text: str, name: str) -> int:
    found = re.search(rf"^export const {name} = ([\d_]+);$", text, re.MULTILINE)
    assert found, f"{CARD.name} exports no {name}"
    return int(found.group(1))


def test_the_cli_bounds_equal_the_op_s() -> None:
    assert cli.MINING_BUDGET_MAX == _most("daily_budget_usd")
    assert cli.QUIET_PERIOD_MAX == _most("quiet_period_s")


def test_the_card_bounds_equal_the_op_s() -> None:
    text = CARD.read_text(encoding="utf-8")
    assert _const(text, "BUDGET_MAX") == _most("daily_budget_usd")
    assert _const(text, "QUIET_MAX_SECONDS") == _most("quiet_period_s")
