"""What an insert does to its rows before a byte is sent, with no server: the
deduplication token `CHClient.insert` draws, then the driver's own writer over the
table's column types."""

from __future__ import annotations

import re
from typing import Any

from clickhouse_connect.datatypes.registry import get_from_name
from clickhouse_connect.driver.insert import InsertContext
from clickhouse_connect.driver.transform import NativeTransform

from server.core.ch_writes import insert_dedup_token
from tests.unit.schema_ddl import columns

# A column's type ends where its first modifier starts.
_MODIFIER = re.compile(r" (?:DEFAULT|MATERIALIZED|ALIAS|CODEC)\b")


def _write(table: str, names: list[str], declared: dict[str, str], data: list[list[Any]]) -> None:
    types = [get_from_name(_MODIFIER.split(declared[name], maxsplit=1)[0]) for name in names]
    context = InsertContext(table=table, column_names=names, column_types=types, data=data)
    for _ in NativeTransform().build_insert(context):
        pass
    if context.insert_exception is not None:
        raise context.insert_exception


def encode_insert(table: str, rows: list[dict[str, Any]]) -> None:
    """Raise what `CHClient.insert` raises on `rows` of `table` before it sends them."""
    names = list(rows[0])
    insert_dedup_token(table, names, rows, "nonce")
    declared = columns(table.removeprefix("loom."))
    _write(table, names, declared, [[row.get(name) for name in names] for row in rows])


class EncodingClient:
    """A client whose `insert` encodes its rows as `CHClient.insert` does and keeps them."""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: Any = None, **_: Any
    ) -> None:
        encode_insert(table, rows)
        self.inserts.append((table, rows))
