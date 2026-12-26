"""The vector index budget counts a graph's loaded bytes by the allocator's block model
of its parts (`server/core/vectors/index/arena.py`), or by the cache's growth measured
once, and never by the bytes ClickHouse reports for a part's skip indexes: those are
the graph's serialized form, without the blocks' free room. In the build, the budget
and the stores of the index tables, that column may only say whether a part holds a
graph (`> 0`).

A defect this fails on: a statement or a computation that sums, compares or returns
`secondary_indices_uncompressed_bytes` as a size, such as a staging table's parts read
that admits a build by it.
"""

from __future__ import annotations

import re

from tests.unit.clickhouse_local import ROOT

COLUMN = "secondary_indices_uncompressed_bytes"
PRESENCE = re.compile(rf"\b{COLUMN} > 0\b")
# A prose mention, as the allocator model's docstring makes when it says why.
MENTION = re.compile(rf"`{COLUMN}`")
PATHS = [
    *sorted((ROOT / "server" / "core" / "vectors").rglob("*.py")),
    ROOT / "server" / "knowledge" / "store" / "vector_index.py",
    ROOT / "server" / "knowledge" / "store" / "vector_copy.py",
    ROOT / "server" / "memory" / "store" / "vector_index.py",
]


def test_the_serialized_index_bytes_only_say_whether_a_part_holds_a_graph() -> None:
    presence = 0
    for path in PATHS:
        text = path.read_text()
        presence += len(PRESENCE.findall(text))
        left = PRESENCE.sub("", MENTION.sub("", text))
        assert COLUMN not in left, f"{path.relative_to(ROOT)} reads {COLUMN} as a size"
    # The parts reads of each index table, and the one of the staging tables.
    assert presence >= 3
