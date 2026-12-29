"""A content shard's load, as placement reads it
(docs/architecture/content-directory.md#placement-at-creation).

Once an hour the metering worker writes a shard's totals with its namespaces' stored bytes,
in the same insert, under `org_id` and `ns_id` 0, which no directory id takes: the bytes on
disk of every table's rows (`STORED`), the text bytes its writers wrote in the hour before
(`WRITTEN`) and the CPU of the newest hour of its search service's statements the worker
metered (`SEARCH_CPU`). A read takes the newest hour's, by key. The stored total counts the
`metering` table's own rows, so it is never 0 once a shard is metered; a total the table
summed to 0 and dropped is read as 0. Placement puts a new namespace on the candidate shard
with the most free capacity (`by_free_capacity`). ClickHouse-only and Loom Lite have no
content shard.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from server.core import ch

# The metrics of a shard's totals, each a row of `org_id` and `ns_id` 0 an hour.
STORED: Final = "shard:stored_bytes"
WRITTEN: Final = "shard:written_bytes"
SEARCH_CPU: Final = "shard:search_cpu_us"

# The totals of the newest hour the worker wrote them in.
_READ = (
    "/* content:shard_load */ SELECT metric, toInt64(sum(value)) AS value FROM metering "
    "WHERE org_id = 0 AND ns_id = 0 AND metric IN {metrics:Array(String)} "
    "AND hour = (SELECT max(hour) FROM metering "
    "WHERE org_id = 0 AND ns_id = 0 AND metric = {stored:String}) "
    "GROUP BY metric"
)


@dataclass(frozen=True)
class Load:
    """A shard's newest totals; 0 for one never metered."""

    stored_bytes: int = 0
    written_bytes: int = 0
    search_cpu_us: int = 0


async def read(c: ch.ContentShardClient) -> Load:
    """The newest totals of the shard behind `c`."""
    rows = await c.query_all(_READ, {"metrics": [STORED, WRITTEN, SEARCH_CPU], "stored": STORED})
    found = {str(r["metric"]): int(r["value"]) for r in rows}
    return Load(found.get(STORED, 0), found.get(WRITTEN, 0), found.get(SEARCH_CPU, 0))


def by_free_capacity(candidates: Sequence[tuple[int, int, Load]]) -> list[int]:
    """The shards of `candidates`, each (shard, target bytes, load), the most free first.
    A shard's use is the largest of its stored bytes over its target size and its shares
    of the candidates' written bytes and search CPU, so a shard that takes most of either
    is passed over while another has room. A tie goes to the lowest id, so with no metering
    rows yet the first registered shard takes every namespace."""
    written = sum(load.written_bytes for _, _, load in candidates)
    cpu = sum(load.search_cpu_us for _, _, load in candidates)

    def use(target: int, load: Load) -> float:
        return max(
            load.stored_bytes / target,
            load.written_bytes / written if written else 0.0,
            load.search_cpu_us / cpu if cpu else 0.0,
        )

    ranked = sorted(candidates, key=lambda c: (use(c[1], c[2]), c[0]))
    return [shard for shard, _, _ in ranked]
