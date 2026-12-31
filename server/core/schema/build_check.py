"""Which active parts of a table lack a MATERIALIZED column, a text index or a
bloom filter index.

A part written before an `ADD COLUMN ... MATERIALIZED` or an `ADD INDEX`
stores neither until a merge or a `MATERIALIZE` rewrites it.
`system.parts_columns` names the columns each part stores. No system table
names the skip indexes a part stores, so an index is probed with a lookup of a
value no row holds: the index drops every granule of a part that has it, and a
part that lacks it keeps every granule, which `EXPLAIN indexes = 1` reports. A
text index is exact, so one probe of a partition counts the parts it selected.
A bloom filter keeps a block of granules whose filter holds the value by chance,
so a part is probed alone and lacks the index when every one of `BLOOM_PROBES`
fresh values keeps each of its granules. A probe of a part that a merge or a
mutation has replaced finds no part: a mutation renames every part it applies
to, a part whose rows it leaves alone included, and builds no skip index the
part lacked. Pure: callers run the statements.
"""

from __future__ import annotations

import json
import re
import secrets
import string
from typing import Any

# A patch part stores only the columns its UPDATE wrote, so it never stores a
# MATERIALIZED column and is left out.
PARTS_SQL = """
    SELECT partition_id, count() AS parts
    FROM system.parts
    WHERE active AND database = currentDatabase() AND table = {table:String}
      AND NOT startsWith(name, 'patch')
    GROUP BY partition_id
"""

COLUMN_PARTS_SQL = """
    SELECT partition_id, column, count() AS parts
    FROM system.parts_columns
    WHERE active AND database = currentDatabase() AND table = {table:String}
      AND NOT startsWith(name, 'patch')
      AND column IN {columns:Array(String)}
    GROUP BY partition_id, column
"""

TEXT_INDEXES_SQL = """
    SELECT name, expr
    FROM system.data_skipping_indices
    WHERE database = currentDatabase() AND table = {table:String} AND type = 'text'
"""

# A probe compares the indexed column with a string, so a bloom filter on another
# type or on an expression is left out.
BLOOM_INDEXES_SQL = """
    SELECT i.name, i.expr
    FROM system.data_skipping_indices AS i
    INNER JOIN system.columns AS c ON c.name = i.expr
    WHERE i.database = currentDatabase() AND i.table = {table:String}
      AND i.type = 'bloom_filter'
      AND c.database = currentDatabase() AND c.table = {table:String}
      AND c.type IN ('String', 'LowCardinality(String)')
"""

INDEX_NAMES_SQL = """
    SELECT name
    FROM system.data_skipping_indices
    WHERE database = currentDatabase() AND table = {table:String}
"""

PART_NAMES_SQL = """
    SELECT partition_id, name
    FROM system.parts
    WHERE active AND database = currentDatabase() AND table = {table:String}
      AND NOT startsWith(name, 'patch')
    ORDER BY partition_id, name
"""

PARTITION_PART_NAMES_SQL = """
    SELECT name
    FROM system.parts
    WHERE active AND database = currentDatabase() AND table = {table:String}
      AND partition_id = {partition:String} AND NOT startsWith(name, 'patch')
    ORDER BY name
"""

# A part with the index keeps all its granules on one probe only when the filter of each
# of its blocks holds the value: for a part of one block, at the filter's false positive
# rate (0.1% for `loom.memory.memory_key_bloom`), so about 1e-9 for three.
BLOOM_PROBES = 3

# What a probe sends unquoted (a column) or inside a quoted list (an index): match it whole
# with `fullmatch`.
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def index_probe_sql(table: str, expr: str, *, in_partition: bool) -> str:
    """EXPLAIN of a lookup no row matches through the text index on `expr`,
    over the whole table or, with `in_partition`, over `{partition:String}`.
    `table` and `expr` are never request input."""
    where = "_partition_id = {partition:String} AND " if in_partition else ""
    # Drawn per probe: stored text can hold any fixed word, this module's own included.
    token = "".join(secrets.choice(string.ascii_lowercase) for _ in range(24))
    return (
        f"EXPLAIN json = 1, indexes = 1 SELECT 1 FROM {table} "
        f"WHERE {where}hasAnyTokens({expr}, ['{token}'])"
    )


def bloom_probe_sql(table: str, expr: str, ignored: list[str]) -> str:
    """EXPLAIN of a lookup no row matches in the part `{part:String}`, through the
    bloom filter index on the String column `expr` alone: the primary key and the
    table's other indexes (`ignored`) are left out, since either can drop granules
    before the bloom filter sees them. `table`, `expr` and `ignored` are never
    request input."""
    for name in (expr, *ignored):
        if not NAME.fullmatch(name):
            raise ValueError(f"unexpected name {name!r}")
    # Drawn per probe: a fixed value can be stored, and keeps every part holding it.
    value = "".join(secrets.choice(string.ascii_lowercase) for _ in range(24))
    # ClickHouse refuses an empty list.
    others = f", ignore_data_skipping_indices = '{','.join(ignored)}'" if ignored else ""
    return (
        f"EXPLAIN json = 1, indexes = 1 SELECT 1 FROM {table} "
        f"WHERE _part = {{part:String}} AND {expr} = '{value}' "
        f"SETTINGS use_primary_key = 0{others}"
    )


def part_kept_whole(explain: str, index: str) -> bool | None:
    """Whether the plan of `bloom_probe_sql` kept every granule of the part after
    `index`: a part that lacks the index does, and one that has it does only by
    chance. None when no granule of the part reached the index: the replica that
    answered does not serve the part, which a merge replaced or which it has not
    loaded yet. A plan that never consulted the index keeps what it reads."""
    for node in _reads(json.loads(explain)):
        if (step := _index_step(node, index)) is not None:
            initial = int(step.get("Initial Granules", 0))
            return int(step.get("Selected Granules", 0)) >= initial if initial else None
    return None


def parts_lacking_index(explain: str, index: str) -> int:
    """How many parts the probe's plan kept after `index`: the parts without
    it. A plan that reads no part answers 0; one that never consulted the
    index counts every part it reads."""
    steps = (_index_step(node, index) for node in _reads(json.loads(explain)))
    return sum(int(step.get("Selected Parts", 0)) for step in steps if step is not None)


def columns_missing(
    parts: dict[str, int], column_parts: list[tuple[str, str, int]], columns: list[str]
) -> dict[str, list[str]]:
    """partition -> the `columns` some of its active parts do not store, from
    the rows of PARTS_SQL (as partition -> parts) and COLUMN_PARTS_SQL."""
    stored = {(p, c): int(n) for p, c, n in column_parts}
    out: dict[str, list[str]] = {}
    for partition, n in parts.items():
        missing = [c for c in columns if stored.get((partition, c), 0) < n]
        if missing:
            out[partition] = missing
    return out


def _index_step(node: dict[str, Any], index: str) -> dict[str, Any] | None:
    """The step of a read's index analysis that `index` took, or, when the plan
    never consulted `index`, its last step, which every granule the read keeps
    passed: as if `index` had dropped none. None for a read with no index step."""
    steps = node.get("Indexes") or []
    skip = [s for s in steps if s.get("Type") == "Skip" and s.get("Name") == index]
    if skip:
        return dict(skip[-1])
    if not steps:
        return None
    kept = steps[-1]
    return {**kept, "Initial Granules": kept.get("Selected Granules", 0)}


def _reads(plan: Any) -> list[dict[str, Any]]:
    """Every plan node that reads a table, from EXPLAIN json = 1's output."""
    found: list[dict[str, Any]] = []
    stack = [p["Plan"] for p in plan] if isinstance(plan, list) else [plan]
    while stack:
        node = stack.pop()
        if "Indexes" in node:
            found.append(node)
        stack.extend(node.get("Plans") or [])
    return found
