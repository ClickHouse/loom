"""Content sealed under a content key: AES-256-GCM over its compressed JSON
(storage-authority.md, "Content keys").

A sealed row keeps its metadata plain and holds the fields it seals as one ciphertext in
`enc`; a row with no `enc` is plain. The key is a row of `loom.content_keys`
(`server/core/content_keys.py`), or for a replay answer the row of `loom.answer_keys` of its
org and of the day of its claim (`server/core/idempotency.py`). Pure: no I/O.
"""

from __future__ import annotations

import base64
import json
import os
import zlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# A sealed row's ciphertext.
SEALED = "enc"
_NONCE_BYTES = 12
# A content id's key, a row of `loom.content_keys`: its (org, namespace, key_id).
KeyRef = tuple[str, str, UUID]


def seal_content(content: Any, key: bytes) -> str:
    """`content`'s JSON, compressed, sealed under `key` with a fresh nonce, in base64.
    Compressed first: Postgres compresses a large plain value, but not ciphertext."""
    nonce = os.urandom(_NONCE_BYTES)
    # Level 1: a document's text can be megabytes, compressed on the event loop.
    plain = zlib.compress(json.dumps(content).encode(), 1)
    return base64.b64encode(nonce + AESGCM(key).encrypt(nonce, plain, None)).decode()


def unseal_content(sealed: str, key: bytes) -> Any:
    """`seal_content`'s content back."""
    blob = base64.b64decode(sealed)
    plain = AESGCM(key).decrypt(blob[:_NONCE_BYTES], blob[_NONCE_BYTES:], None)
    return json.loads(zlib.decompress(plain))


def seal_fields(row: Mapping[str, Any], fields: tuple[str, ...], key: bytes) -> dict[str, Any]:
    """`row` with the `fields` it holds sealed under `key` into `enc`, the rest plain."""
    out = {c: v for c, v in row.items() if c not in fields}
    out[SEALED] = seal_content({f: row[f] for f in fields if f in row}, key)
    return out


def open_fields(row: Mapping[str, Any], key: bytes | None) -> dict[str, Any]:
    """`row` with what `seal_fields` sealed back in place; a plain row as it is. A sealed
    row read without its key fails."""
    out = dict(row)
    sealed = out.pop(SEALED, None)
    if sealed is None:
        return out
    if key is None:
        raise RuntimeError("a sealed row was read without its content key")
    out.update(unseal_content(sealed, key))
    return out


@dataclass(frozen=True, kw_only=True)
class SealedTable:
    """A table whose writer stores `column` sealed: the boot seals the rows it finds stored
    plain (`content_keys.seal_plain`)."""

    # The table, in schema `loom`.
    table: str
    # Its primary key's columns, each with its Postgres type.
    key: tuple[tuple[str, str], ...]
    # What a writer seals: a column, or a JSON field of one (`write` stores it back).
    column: str
    # Whether a row's `column` is sealed, in SQL.
    sealed_sql: str
    # A row's content key, from its key and `extra` columns: a `KeyRef` unless `keys_for`
    # names keys another way.
    key_ref: Callable[[Any], Any]
    # A stored value sealed under its key.
    seal: Callable[[Any, bytes], Any]
    # The columns `key_ref` reads beside the key.
    extra: tuple[str, ...] = ()
    # How an update stores the sealed value `s.sealed` (empty: `column = s.sealed`).
    write: str = ""
    # The key of each of the refs given, made where missing, in the caller's transaction
    # (None: `loom.content_keys`, through `content_keys.keys_for`).
    keys_for: Callable[[Any, list[Any]], Awaitable[Mapping[Any, bytes]]] | None = None


def row_sealed_sql(column: str) -> str:
    """Whether the stored row `column` is sealed (`seal_fields`), in SQL."""
    return f"{column} ? '{SEALED}'"
