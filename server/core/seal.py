"""Content sealed under a content key: AES-256-GCM over its JSON (storage-authority.md,
"Content keys").

A sealed row keeps its metadata plain and holds the fields it seals as one ciphertext in
`enc`; a row with no `enc` is plain. The key is a row of `loom.content_keys`
(`server/core/content_keys.py`). Pure: no I/O.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# A sealed row's ciphertext.
SEALED = "enc"
_NONCE_BYTES = 12
# A content id's key, a row of `loom.content_keys`: its (org, namespace, key_id).
KeyRef = tuple[str, str, UUID]


def seal(content: Any, key: bytes) -> str:
    """`content`'s JSON sealed under `key`, with a fresh nonce, in base64."""
    nonce = os.urandom(_NONCE_BYTES)
    return base64.b64encode(
        nonce + AESGCM(key).encrypt(nonce, json.dumps(content).encode(), None)
    ).decode()


def unseal(sealed: str, key: bytes) -> Any:
    """`seal`'s content back."""
    blob = base64.b64decode(sealed)
    return json.loads(AESGCM(key).decrypt(blob[:_NONCE_BYTES], blob[_NONCE_BYTES:], None))


def seal_fields(row: Mapping[str, Any], fields: tuple[str, ...], key: bytes) -> dict[str, Any]:
    """`row` with the `fields` it holds sealed under `key` into `enc`, the rest plain."""
    out = {c: v for c, v in row.items() if c not in fields}
    out[SEALED] = seal({f: row[f] for f in fields if f in row}, key)
    return out


def open_fields(row: Mapping[str, Any], key: bytes | None) -> dict[str, Any]:
    """`row` with what `seal_fields` sealed back in place; a plain row as it is. A
    sealed row read without its key fails."""
    out = dict(row)
    sealed = out.pop(SEALED, None)
    if sealed is None:
        return out
    if key is None:
        raise RuntimeError("a sealed row was read without its content key")
    out.update(unseal(sealed, key))
    return out


def name_key_id(name: str) -> UUID:
    """The content key id of the content stored under `name` (a document's source address,
    a replay answer's key): the first 16 bytes of its UTF-8 SHA-256."""
    return UUID(hashlib.sha256(name.encode()).hexdigest()[:32])


def name_key_id_sql(name: str) -> str:
    """`name_key_id` of the SQL text expression `name`, in SQL."""
    return f"substr(encode(sha256(convert_to({name}, 'UTF8')), 'hex'), 1, 32)::uuid"


@dataclass(frozen=True)
class Plain:
    """A table of schema `loom` whose `column` its writer stores sealed, which the boot
    seals where it is stored plain (`content_keys.seal_plain`): its primary key's columns,
    each with its type, whether a stored value is sealed, in SQL, a row's key (`key_ref`,
    of the key and `extra` columns) and the stored value sealed under it (`seal`)."""

    table: str
    key: tuple[tuple[str, str], ...]
    column: str
    sealed_sql: str
    key_ref: Callable[[Any], KeyRef]
    seal: Callable[[Any, bytes], Any]
    extra: tuple[str, ...] = ()


def row_sealed_sql(column: str) -> str:
    """Whether the stored row `column` is sealed (`seal_fields`), in SQL."""
    return f"{column} ? '{SEALED}'"
