"""How much a memory helped (`usage_score`): what each kind of report is worth, the bounds,
and the SQL that reads the folded score back."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.core import usage_counters
from server.memory.domain import usage_score
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

UINT32_MAX = 2**32 - 1


@pytest.fixture(autouse=True)
def _weights(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "memory_used_reinforcement_weight", 3)
    monkeypatch.setattr(settings, "memory_used_cited_reinforcement_weight", None)
    monkeypatch.setattr(settings, "memory_harm_reinforcement_weight", None)


def test_each_report_counts_at_its_weight(monkeypatch: pytest.MonkeyPatch) -> None:
    counts: dict[str, Any] = {"used": 2, "cited": 1, "evidence": 4, "harm": 1, "base": 5}
    # A citation and a harm weigh as a use unless their settings say otherwise.
    assert usage_score.helped(**counts) == 5 + 3 * 2 + 3 * 1 + 4 - 3 * 1
    monkeypatch.setattr(settings, "memory_used_cited_reinforcement_weight", 1)
    monkeypatch.setattr(settings, "memory_harm_reinforcement_weight", 0)
    assert usage_score.helped(**counts) == 5 + 3 * 2 + 1 + 4


def test_harm_never_takes_a_memory_below_its_base() -> None:
    assert usage_score.helped(used=1, cited=0, evidence=0, harm=50, base=5) == 5


def test_the_score_fits_the_column() -> None:
    assert usage_score.helped(used=UINT32_MAX, cited=0, evidence=0, harm=0, base=1) == UINT32_MAX


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_sql_reads_the_folded_score_back(tmp_path: Path) -> None:
    """The larger of the row's count and the folded score; a pinned row's count alone."""
    # memory_key: (pinned, the row's count, the folded score or None, what orders it)
    rows = {
        "used": (0, 1, usage_score.helped(used=1, cited=0, evidence=0, harm=0, base=1), 4),
        "restated": (0, 7, 4, 7),  # restated since its last fold
        "unfolded": (0, 2, None, 2),
        "pinned": (1, 2, 50, 2),
    }
    kept = KeptCH(tmp_path, ddl("memory"), ddl("memory_reinforcement"))
    ids = {key: f"6b47c9b7-0000-0000-0000-{i:012d}" for i, key in enumerate(rows, start=1)}
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, pinned, reinforcement_count) VALUES "
        + ", ".join(
            f"('o', 'n', 'a', '-', '-', '{key}', '{ids[key]}', 'v', 1, {pinned}, {count})"
            for key, (pinned, count, _, _) in rows.items()
        )
    )
    await kept.execute(
        "INSERT INTO loom.memory_reinforcement (org, namespace, agent, user_id, memory_key, "
        "memory_id, reinforcement_count, version) VALUES "
        + ", ".join(
            f"('o', 'n', 'a', '-', '{key}', '{ids[key]}', {folded}, 1)"
            for key, (_, _, folded, _) in rows.items()
            if folded is not None
        )
    )
    read = await kept.query_all(
        f"SELECT memory_key, {usage_score.helped_sql()} AS helped FROM loom.memory FINAL "
        f"{usage_counters.folded_join()} "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": "o", "ns": "n"},
    )
    assert {r["memory_key"]: int(r["helped"]) for r in read} == {
        key: expected for key, (_, _, _, expected) in rows.items()
    }
