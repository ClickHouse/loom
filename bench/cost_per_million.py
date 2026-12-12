"""Cost per million memories a month at list prices: the tables of "Cost per million
memories" in docs/benchmarks/results.md#memory-at-scale.

Reads the measured runs in bench/results/scale_memory.json and the prices and the priced
cell in bench/results/cost_prices.json, and prints two Markdown tables:

- each memory op's ClickHouse CPU a call, measured on 20,000 keys in one namespace,
  priced a million calls at busy CPU and fixed for peak;
- each line of a Postgres-mode cell's monthly bill a million memories, fixed for peak,
  at the low and the high end of its inputs.

Model token prices are the server's price table's, for the models
bench/results/models.json names. Nothing is called: no store, server or provider.

    PYTHONPATH=$PWD .venv/bin/python bench/cost_per_million.py
"""

from __future__ import annotations

import argparse
import json
import math
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from server.observability.cost_accumulator import PRICE_PER_1K_TOKENS

RESULTS = Path(__file__).resolve().parent / "results"
SCALE = RESULTS / "scale_memory.json"
PRICES = RESULTS / "cost_prices.json"
MODELS = RESULTS / "models.json"

# The runs that metered ClickHouse CPU a call, one under each authority.
POSTGRES_RUN = "cost_20k_postgres"
CLICKHOUSE_RUN = "cost_20k_clickhouse"
# The run whose table sizes price storage: 250,000 keys under the Postgres authority.
SIZE_RUN = "single_250k_postgres"
CLICKHOUSE_TABLES = ("memory", "memory_versions", "memory_embeddings")
# Reads take both runs. Writes take the ClickHouse run alone: under Postgres a write's
# inserts are sent by the publication batch, whose statements carry no op.
UNIT_OPS = (
    ("memory.get", "`memory.get`", (POSTGRES_RUN, CLICKHOUSE_RUN)),
    ("memory.set", "`memory.set`", (CLICKHOUSE_RUN,)),
    ("memory.search", "`memory.search`", (POSTGRES_RUN, CLICKHOUSE_RUN)),
    ("memory.bulk_set", "`memory.bulk_set`, 20 entries", (CLICKHOUSE_RUN,)),
)
GIB = 2**30

Json = dict[str, Any]
# A bill line at one end: its name, its basis and its dollars.
Row = tuple[str, str, float]


class Line(NamedTuple):
    name: str
    basis: str
    low: float
    high: float


def _cpu_ms(scale: Json, run: str, op: str) -> float:
    return float(scale["runs"][run]["ops"][op]["clickhouse"]["clickhouse_cpu_ms_per_call"])


def _clickhouse_gb_a_million(scale: Json) -> float:
    """ClickHouse bytes a key of the size run, its memory tables after its ops over its
    keys (Postgres heads), as GB a million keys."""
    run = scale["runs"][SIZE_RUN]
    stored = sum(run["parts_after"][table]["bytes"] for table in CLICKHOUSE_TABLES)
    return float(stored / run["pg"]["memory_current"]["rows"] / 1000)


def _at(value: Any, end: int) -> float:
    """One end of an input: its [low, high] pair's, or its one value."""
    return float(value[end] if isinstance(value, list) else value)


def _number(value: float) -> str:
    return f"{value:,g}"


def _ms(value: float) -> str:
    return f"{round(value):,}"


def _usd(value: float) -> str:
    """Two significant figures, as the measured CPU carries no more."""
    places = 1 - math.floor(math.log10(value))
    return f"${round(value, places):,.{max(places, 0)}f}"


def _span(value: Any, show: Callable[[float], str] = _number) -> str:
    """An input as the page shows it: one value, or its low and high end."""
    low, high = show(_at(value, 0)), show(_at(value, 1))
    return low if low == high else f"{low} to {high}"


def unit_costs(scale: Json, costs: Json) -> list[tuple[str, str, str, str]]:
    """Each op's ClickHouse CPU a call and its price a million calls, at busy CPU and
    provisioned for the peak."""
    cell = costs["cell"]
    vcpu_second = costs["prices"]["clickhouse_unit_hour_usd"] / 2 / 3600
    peak = cell["peak_over_average"] / cell["clickhouse_busy_share"]
    rows = []
    for op, label, runs in UNIT_OPS:
        ms = sorted(_cpu_ms(scale, run, op) for run in runs)
        busy = [m / 1000 * 1e6 * vcpu_second for m in ms]
        rows.append(
            (
                label,
                _span([ms[0], ms[-1]], _ms),
                _span([busy[0], busy[-1]], _usd),
                _span([busy[0] * peak, busy[-1] * peak], _usd),
            )
        )
    return rows


class _End(NamedTuple):
    """What every line reads at one end of the inputs."""

    end: int
    hours: float
    # Millions of memories in a full cell, and in one at this end's fill.
    full: float
    filled: float
    # ClickHouse: a vCPU-hour's price and the busy share it is provisioned at.
    vcpu_hour: float
    share: float

    def at(self, value: Any) -> float:
        return _at(value, self.end)


def _clickhouse_compute(scale: Json, cell: Json, e: _End) -> list[Row]:
    """ClickHouse CPU, provisioned at its busy share: a memory's calls for the cell's peak,
    and the cell's passes and scan headroom whatever its traffic."""
    sets = cell["sets_a_memory_a_month"]
    searches = cell["searches_a_memory_a_month"]
    gets = cell["gets_a_memory_a_month"]
    search_ms = e.at(cell["search_cpu_ms"])
    get_ms = _cpu_ms(scale, POSTGRES_RUN, "memory.get")
    set_ms = _cpu_ms(scale, POSTGRES_RUN, "memory.set")
    publication_ms = cell["publication_cpu_ms_a_set"]
    re_emit_ms = cell["entity_re_emit_cpu_ms_a_set"]
    peak = float(cell["peak_over_average"])

    def calls(per_memory: float, ms: float) -> float:
        busy_seconds = per_memory * 1e6 * ms / 1000
        return busy_seconds * peak / e.share * e.vcpu_hour / 3600

    def vcpu_a_cell(busy: float, memories: float) -> float:
        return busy / e.share * e.vcpu_hour * e.hours / memories

    # The scan threads may run above a full cell's peak up to a higher busy share than the
    # peak's own, so the room the peak's provisioning leaves under that share counts
    # against them.
    ms_a_memory = (
        searches * search_ms + gets * get_ms + sets * (set_ms + publication_ms + re_emit_ms)
    )
    peak_busy = ms_a_memory / 1000 * e.full * 1e6 / (e.hours * 3600) * peak
    threads = cell["scan_threads_above_peak"]
    headroom = (peak_busy + threads) / cell["scan_busy_share"] - peak_busy / e.share
    passes, pass_vcpu = cell["publication_passes_a_second"], cell["publication_pass_vcpu"]
    return [
        (
            "ClickHouse, searches",
            f"{_number(searches)} a memory a month at {_span(cell['search_cpu_ms'])} ms",
            calls(searches, search_ms),
        ),
        (
            "ClickHouse, gets",
            f"{_number(gets)} a memory a month at {_number(get_ms)} ms",
            calls(gets, get_ms),
        ),
        (
            "ClickHouse, a set's reads",
            f"{_number(sets)} a memory a month at {_number(set_ms)} ms",
            calls(sets, set_ms),
        ),
        (
            "ClickHouse, publication",
            f"{_number(publication_ms)} ms a set",
            calls(sets, publication_ms),
        ),
        ("ClickHouse, entity re-emit", f"{_number(re_emit_ms)} ms a set", calls(sets, re_emit_ms)),
        (
            "ClickHouse, publication passes",
            f"{passes} passes a second a cell beyond those in the per-set figure,"
            f" {_number(pass_vcpu)} vCPU each",
            vcpu_a_cell(passes * pass_vcpu, e.filled),
        ),
        (
            "ClickHouse, erasure compaction",
            f"{_span(cell['compaction_vcpu'])} vCPU a cell",
            vcpu_a_cell(e.at(cell["compaction_vcpu"]), e.full),
        ),
        (
            "ClickHouse, headroom for scan slots",
            f"{threads} threads above a full cell's peak at {cell['scan_busy_share']:.0%} busy",
            headroom * e.vcpu_hour * e.hours / e.full,
        ),
    ]


def _storage(scale: Json, prices: Json, cell: Json, e: _End) -> list[Row]:
    """ClickHouse bytes and backups, and the Postgres instances, whose disk they carry."""
    gb = _clickhouse_gb_a_million(scale)
    backups = cell["clickhouse_backups"]
    tb_month = prices["clickhouse_tb_month_usd"]
    instances, gib = cell["postgres_instances"], cell["postgres_instance_gib"]
    postgres = instances * gib / 8 * prices["postgres_i8g_8gib_hour_usd"] * e.hours
    return [
        (
            "ClickHouse storage and backups",
            f"{gb:.1f} GB a million memories, {backups} backups",
            gb * (1 + backups) * tb_month / 1000,
        ),
        (
            "ClickHouse, backups of compacted parts",
            f"{_number(cell['compaction_backup_tb'])} TB a cell",
            cell["compaction_backup_tb"] * tb_month / e.full,
        ),
        ("Postgres", f"{instances} i8g instances of {gib} GiB a cell", postgres / e.filled),
    ]


def _models(cell: Json, models: Json) -> list[Row]:
    """Model tokens at the server's price table, in dollars a million tokens."""
    sets = cell["sets_a_memory_a_month"]
    searches = cell["searches_a_memory_a_month"]
    embedder, llm = models["embedding_model"], models["llm_model"]
    embed_rate = PRICE_PER_1K_TOKENS[embedder][0] * 1000
    llm_in, llm_out = (rate * 1000 for rate in PRICE_PER_1K_TOKENS[llm])
    set_tokens, query_tokens = cell["embedding_tokens_a_set"], cell["embedding_tokens_a_query"]
    embeds = cell["embeds_a_search"]
    entity_in, entity_out = cell["entity_input_tokens_a_set"], cell["entity_output_tokens_a_set"]
    return [
        (
            "Embeddings",
            f"{_number(set_tokens)} tokens a set; {_number(query_tokens)} a query,"
            f" {embeds} query embeds a search; `{embedder}`",
            (sets * set_tokens + searches * embeds * query_tokens) * embed_rate,
        ),
        (
            "Entity extraction",
            f"{_number(entity_in)} input and {_number(entity_out)} output tokens a set; `{llm}`",
            sets * (entity_in * llm_in + entity_out * llm_out),
        ),
    ]


def _loom(prices: Json, cell: Json, e: _End) -> list[Row]:
    """Loom's own processes, nodes and volumes. The web processes follow the traffic; the
    nodes and volumes are the cell's."""
    vcpu = cell["worker_vcpu"]
    return [
        (
            "Loom web",
            f"{_span(cell['web_processes'])} one-vCPU processes a cell",
            e.at(cell["web_processes"]) * prices["web_vcpu_hour_usd"] * e.hours / e.full,
        ),
        (
            "Loom workers",
            f"{vcpu} vCPU of nodes a cell, general-purpose to memory-optimized",
            vcpu * e.at(prices["worker_vcpu_hour_usd"]) * e.hours / e.filled,
        ),
        (
            "Loom volumes",
            f"{_number(cell['volume_gib'])} GiB a cell",
            cell["volume_gib"] * GIB / 1e9 * prices["volume_gb_month_usd"] / e.filled,
        ),
    ]


def _bill_at(scale: Json, costs: Json, models: Json, end: int) -> list[Row]:
    """Every line of the bill at one end of the inputs, in dollars a million memories a
    month. A line the cell pays whatever its traffic divides by the memories the cell
    holds at that end's fill; the other lines grow with the memories or the traffic."""
    prices, cell = costs["prices"], costs["cell"]
    full = cell["memories"] / 1e6
    e = _End(
        end=end,
        hours=cell["hours_a_month"],
        full=full,
        filled=full * _at(cell["fill"], end),
        vcpu_hour=prices["clickhouse_unit_hour_usd"] / 2,
        share=cell["clickhouse_busy_share"],
    )
    return [
        *_clickhouse_compute(scale, cell, e),
        *_storage(scale, prices, cell, e),
        *_models(cell, models),
        *_loom(prices, cell, e),
    ]


def bill(scale: Json, costs: Json, models: Json) -> list[Line]:
    """Every line of the bill, each with its value at the low and the high end."""
    low, high = (_bill_at(scale, costs, models, end) for end in (0, 1))
    return [
        Line(name, basis, low_value, high_value)
        for (name, basis, low_value), (_, _, high_value) in zip(low, high, strict=True)
    ]


def render(scale: Json, costs: Json, models: Json) -> str:
    """The two tables as Markdown."""
    out = [
        "| Op | ClickHouse CPU a call (ms) | A million calls, busy | A million calls,"
        " fixed for peak |",
        "| --- | ---: | ---: | ---: |",
        *("| " + " | ".join(row) + " |" for row in unit_costs(scale, costs)),
        "",
        "| Line | Basis | Low | High |",
        "| --- | --- | ---: | ---: |",
    ]
    lines = bill(scale, costs, models)
    out += [f"| {line.name} | {line.basis} | {line.low:.2f} | {line.high:.2f} |" for line in lines]
    low, high = sum(line.low for line in lines), sum(line.high for line in lines)
    out.append(f"| **Total** | | **{low:.2f}** | **{high:.2f}** |")
    return "\n".join(out)


def _load(path: Path) -> Json:
    data: Json = json.loads(path.read_text(encoding="utf-8"))
    return data


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--scale", type=Path, default=SCALE, help="the measured runs")
    ap.add_argument("--prices", type=Path, default=PRICES, help="the prices and the cell")
    args = ap.parse_args(argv)
    print(render(_load(args.scale), _load(args.prices), _load(MODELS)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
