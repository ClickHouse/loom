"""The one 64-bit id of a set of keys (docs/architecture/labels.md).

A stored label set is named by the id of its entries, so a reader matches it on one
integer. `set_id` computes it in Python and `set_id_sql` in ClickHouse; both give the same
id for the same set, whatever the order or repetition of its keys.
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
