"""The one 64-bit id of a set of keys (docs/architecture/labels.md).

A stored label set is named by the id of its entries, so a reader matches it on one
integer. `set_id` computes it in Python and `set_id_sql` in ClickHouse; both give the same
id for the same set, whatever the order or repetition of its keys. Postgres keeps the
unsigned id in a signed `bigint` (`pg_int64`, read back with `u64`).
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable


def set_id(keys: Iterable[str]) -> int:
    """0 for no key; else the first 8 bytes of SHA-256 over the sorted distinct keys joined
    by a newline (UTF-8), read big-endian. Python's code-point order equals ClickHouse's
    UTF-8 byte order, so `set_id_sql` agrees. No key holds a newline: a label entry is a
    namespace name with its incarnation, and a namespace name refuses one."""
    ks = sorted(set(keys))
    if not ks:
        return 0
    return int.from_bytes(hashlib.sha256("\n".join(ks).encode("utf-8")).digest()[:8], "big")


def set_id_sql(column: str) -> str:
    """The same id in ClickHouse for an Array(String) column or expression."""
    return (
        f"if(empty({column}), toUInt64(0), reinterpretAsUInt64(reverse(substring("
        f"SHA256(arrayStringConcat(arraySort(arrayDistinct({column})), '\\n')), 1, 8))))"
    )


_U64 = 2**64


def pg_int64(value: int) -> int:
    """An unsigned 64-bit id as a signed `bigint` stores it: `value - 2**64` at or above
    2**63."""
    return value - _U64 if value >= 2**63 else value


def u64(value: int) -> int:
    """The unsigned id a signed `bigint` holds (`pg_int64` reversed)."""
    return value + _U64 if value < 0 else value
