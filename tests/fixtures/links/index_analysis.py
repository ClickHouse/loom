"""What ClickHouse's index analysis says of a links statement (`EXPLAIN indexes = 1`):
for each table it reads, the primary key columns it prunes by and the granules it
selects. The clickhouse-local tests read it over the production tables, and the live
tests over the server's, so a statement that stops pruning by its key fails both.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

# The characters EXPLAIN draws its plan tree with.
_TREE = "│├└─ "


@dataclass(frozen=True)
class KeyRead:
    """One read of a table by its primary key: the key columns its condition prunes by,
    in key order, and the granules it selects of those it holds."""

    table: str
    keys: tuple[str, ...]
    granules: int
    total: int


def key_reads(lines: Iterable[str]) -> list[KeyRead]:
    """The primary key reads of an `EXPLAIN indexes = 1` answer, one per table read."""
    reads: list[KeyRead] = []
    keys: list[str] = []
    table, in_key, listing = "", False, False
    for raw in lines:
        line = raw.lstrip(_TREE).strip()
        if line.startswith("ReadFromMergeTree"):
            table = line[line.find("(") + 1 : line.rfind(")")]
        elif line == "PrimaryKey":
            in_key, listing, keys = True, False, []
        elif in_key and line == "Keys:":
            listing = True
        elif listing and ":" not in line:
            keys.append(line)
        elif in_key and line.startswith("Granules:"):
            got, _, total = line.removeprefix("Granules:").strip().partition("/")
            reads.append(KeyRead(table, tuple(keys), int(got), int(total)))
            in_key = listing = False
        else:
            listing = False
    return reads


def explain_sql(sql: str) -> str:
    """The statement that answers the index analysis of `sql`."""
    return f"EXPLAIN indexes = 1 {sql}"


def assert_key_read(reads: Sequence[KeyRead], table: str, prefix: Sequence[str]) -> None:
    """Every read of `table` prunes by its primary key from its first column through
    `prefix`, so it reads the granules of its keys alone."""
    mine = [r for r in reads if r.table == table]
    assert mine, f"no read of {table} in {reads}"
    for r in mine:
        assert r.keys[: len(prefix)] == tuple(prefix), f"{table} pruned by {r.keys}"


def assert_statement_key_read(
    client: Any, sql: str, params: dict[str, Any], *, key: Sequence[str], granules_max: int
) -> KeyRead:
    """The first key read of `sql`, bound to `params` and analysed by `client`, asserting
    that it prunes by the key's leading columns `key` and selects at most `granules_max`
    granules."""
    rows = client.query(explain_sql(sql), parameters=params).result_rows
    read = key_reads(str(r[0]) for r in rows)[0]
    assert read.keys[: len(key)] == tuple(key), read.keys
    assert read.granules <= granules_max, read
    return read
