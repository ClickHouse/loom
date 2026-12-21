"""A stored memory row's content, plain or sealed under its memory's content key
(storage-authority.md, "Content keys").

Under the Postgres authority a row (a head's `row`, a revision's, a journal payload's or a
shared head's) may hold its content sealed: the fields a redaction clears (`CONTENT_FIELDS`)
out of the row, their JSON as AES-256-GCM ciphertext in `enc`, and `value_len`, the length
the head filters read in SQL, in their place. The key is the memory's in its namespace, a
row of `loom.content_keys` a reader selects beside the row (`key_sql`, as `content_key`).
Every reader opens a row with `open_row`, which refuses a sealed row read without its key. A
commit, of memory heads or of a shared head, makes each memory's key
(`server/core/content_keys.py`) after it holds the heads' locks, and stores its rows sealed
under it. Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from server.core.seal import (
    SEALED,
    KeyRef,
    SealedTable,
    open_fields,
    row_sealed_sql,
    seal_fields,
)

# The fields a redaction clears (`pg_memory._SCRUB_VALUES`): what a sealed row seals.
CONTENT_FIELDS = ("value", "value_json", "evidence", "rejection_reason", "entities", "concepts")
# The plain length of a sealed row's value, beside its ciphertext (`SEALED`).
VALUE_LEN = "value_len"


def key_sql(alias: str) -> str:
    """The content key of the stored row aliased `alias` (its org, namespace and memory_id),
    selected beside the row as `content_key`; NULL when it has none."""
    return (
        "(SELECT ck.key FROM loom.content_keys ck WHERE ck.org = "
        f"{alias}.org AND ck.namespace = {alias}.namespace AND ck.key_id = {alias}.memory_id)"
    )


def fields_sql(alias: str, fields: tuple[str, ...]) -> str:
    """`fields` of the stored row `{alias}.row`, with its ciphertext when it is sealed, as
    one JSON object for `open_row`: a field the row does not hold is left out."""
    pairs = ", ".join(f"'{f}', {alias}.row->'{f}'" for f in (*fields, SEALED))
    return f"jsonb_strip_nulls(jsonb_build_object({pairs}))"


def value_len(row: Mapping[str, Any]) -> int:
    """The length the head filters compare with `max_value_chars`: the longer of the stored
    `value` and `value_json`, in characters, as Postgres's `length` counts them."""
    return max(len(row.get("value") or ""), len(row.get("value_json") or "{}"))


def seal_row(row: Mapping[str, Any], key: bytes) -> dict[str, Any]:
    """`row` with its content sealed under `key`, its memory's content key."""
    return {**seal_fields(row, CONTENT_FIELDS, key), VALUE_LEN: value_len(row)}


def open_row(row: Mapping[str, Any], key: bytes | None) -> dict[str, Any]:
    """`row` with its content in place: a sealed row opened with `key`, its memory's content
    key, and a plain row as stored."""
    if SEALED not in row:
        return dict(row)
    if key is None:
        # A key goes only with its memory's last row: the statement did not select it, or
        # read it on a snapshot older than the row (a row lock that waited on a commit).
        raise RuntimeError("a sealed memory row was read without its content key")
    out = open_fields(row, key)
    out.pop(VALUE_LEN, None)
    return out


def key_ref(row: Any) -> KeyRef:
    """The key of a memory row: its org, namespace and memory_id."""
    return (str(row["org"]), str(row["namespace"]), UUID(str(row["memory_id"])))


def sealed_rows(
    stored: Sequence[Any], rows: Sequence[dict[str, Any]], keys: dict[KeyRef, bytes]
) -> list[dict[str, Any]]:
    """Each of `rows` (the stored form of `stored[i]`) sealed under its memory's key."""
    return [seal_row(row, keys[key_ref(s)]) for s, row in zip(stored, rows, strict=True)]


# The tables a memory row lives in, which the boot seals in key order, as a commit locks
# them: the heads, the journal and the shared heads.
HEADS = SealedTable(
    table="memory_current",
    key=tuple(
        (c, "text") for c in ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
    ),
    column="row",
    sealed_sql=row_sealed_sql("row"),
    key_ref=key_ref,
    seal=seal_row,
    extra=("memory_id",),
)
JOURNAL = SealedTable(
    table="memory_journal",
    key=(
        ("org", "text"),
        ("namespace", "text"),
        ("seq", "bigint"),
        ("committed_at", "timestamptz"),
    ),
    column="payload->'row'",
    sealed_sql=row_sealed_sql("payload->'row'"),
    key_ref=key_ref,
    seal=seal_row,
    extra=("memory_id",),
    write="payload = jsonb_set(t.payload, '{row}', s.sealed)",
)
SHARED_HEADS = SealedTable(
    table="shared_current",
    key=(("org", "text"), ("namespace", "text"), ("memory_key", "text")),
    column="row",
    sealed_sql=row_sealed_sql("row"),
    key_ref=key_ref,
    seal=seal_row,
    extra=("memory_id",),
)
