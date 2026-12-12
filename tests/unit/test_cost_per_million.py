"""bench/cost_per_million.py: the cost tables in docs/benchmarks/results.md are the ones
the script prints for the committed runs and prices, and each price moves the lines it
prices and the total."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from bench.cost_per_million import MODELS, PRICES, SCALE, bill, render
from server.observability import cost_accumulator

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "docs" / "benchmarks" / "results.md"


def _committed() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    scale, costs, models = (json.loads(path.read_text()) for path in (SCALE, PRICES, MODELS))
    return scale, costs, models


def _tables(text: str) -> list[list[tuple[str, ...]]]:
    """Each Markdown table of a text as its rows of cells, without padding or the
    separator row."""
    tables: list[list[tuple[str, ...]]] = []
    table: list[tuple[str, ...]] = []
    for line in [*text.splitlines(), ""]:
        line = line.strip()
        if not line.startswith("|"):
            if table:
                tables.append(table)
            table = []
            continue
        cells = tuple(cell.strip() for cell in line.strip("|").split("|"))
        if not all(set(cell) <= set("-: ") for cell in cells):
            table.append(cells)
    return tables


def _by_name(lines: list[Any]) -> dict[str, Any]:
    return {line.name: line for line in lines}


def test_the_page_holds_the_tables_the_script_prints() -> None:
    printed = _tables(render(*_committed()))
    assert len(printed) == 2
    page = _tables(PAGE.read_text(encoding="utf-8"))
    for table in printed:
        assert table in page, f"{table[0]}: print it with bench/cost_per_million.py"


def test_a_dearer_clickhouse_raises_its_compute_lines_and_the_total() -> None:
    scale, costs, models = _committed()
    dearer = copy.deepcopy(costs)
    dearer["prices"]["clickhouse_unit_hour_usd"] *= 1.5
    before, after = _by_name(bill(scale, costs, models)), _by_name(bill(scale, dearer, models))
    assert after["ClickHouse, searches"].low == pytest.approx(
        1.5 * before["ClickHouse, searches"].low
    )
    assert after["Postgres"] == before["Postgres"]
    assert sum(line.high for line in after.values()) > sum(line.high for line in before.values())


def test_a_dearer_postgres_raises_only_the_postgres_line() -> None:
    scale, costs, models = _committed()
    dearer = copy.deepcopy(costs)
    dearer["prices"]["postgres_i8g_8gib_hour_usd"] *= 2
    before, after = _by_name(bill(scale, costs, models)), _by_name(bill(scale, dearer, models))
    changed = [name for name in before if before[name] != after[name]]
    assert changed == ["Postgres"]
    assert after["Postgres"].high == pytest.approx(2 * before["Postgres"].high)


def test_the_embedding_line_takes_the_server_price_of_the_named_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scale, costs, models = _committed()
    before = _by_name(bill(scale, costs, models))["Embeddings"]
    rate = cost_accumulator.PRICE_PER_1K_TOKENS[models["embedding_model"]]
    monkeypatch.setitem(
        cost_accumulator.PRICE_PER_1K_TOKENS, models["embedding_model"], (2 * rate[0], rate[1])
    )
    after = _by_name(bill(scale, costs, models))["Embeddings"]
    assert after.low == pytest.approx(2 * before.low)


def test_a_dearer_search_needs_less_headroom_above_its_larger_peak() -> None:
    # The headroom provisions the scan threads at their busy share above the cell's peak,
    # less the room the peak's own provisioning leaves, so a busier peak leaves more.
    scale, costs, models = _committed()
    dearer = copy.deepcopy(costs)
    dearer["cell"]["search_cpu_ms"] = [ms * 1.2 for ms in costs["cell"]["search_cpu_ms"]]
    before, after = _by_name(bill(scale, costs, models)), _by_name(bill(scale, dearer, models))
    assert after["ClickHouse, searches"].low > before["ClickHouse, searches"].low
    headroom = "ClickHouse, headroom for scan slots"
    assert after[headroom].low < before[headroom].low
