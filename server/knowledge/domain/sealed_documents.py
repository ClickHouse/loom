"""A stored knowledge document row's text, sealed under its source's content key
(storage-authority.md, "Content keys").

Under the Postgres authority a delivery's `row` holds the document's text (`CONTENT_FIELDS`)
sealed in `enc`, and every other column plain, with the text's stored size
(`CONTENT_BYTES`). The list's preview and the description are sealed again apart (`LISTED`),
so a listing's read of an owed delivery opens them, not the whole text. A published copy
keeps the sealed fields and the other text columns alone, and a head holds no text
(`document_heads`). The key is the source's in its namespace: one row of `loom.content_keys`
per source address, which every version of the source is sealed under, so an erasure that
leaves no row of the source deletes it, and the source's published copies with it
(`DROP_KEYS`). A purge of older versions that keeps rows of the source rotates its key: a
new key under the same id, which those rows are sealed again under (`ROTATED_KEYS`,
`reseal`). Pure: no I/O.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from server.core.seal import (
    SEALED,
    KeyRef,
    SealedTable,
    ciphertext,
    open_fields,
    rekey,
    seal_content,
    seal_fields,
    unseal_content,
    unwrapped_key_sql,
)

# The document's text and the description its writer gave it. The title, like a memory's
# key, stays plain: listings read it before they admit a caller to the text.
CONTENT_FIELDS = ("content", "description")
# A sealed row's `text_bytes`, plain beside its ciphertext.
CONTENT_BYTES = "content_bytes"
# A sealed row's list fields, sealed apart from its text under the same key: the preview
# (`content_preview`, the first `PREVIEW_BYTES` of the text) and the description.
LISTED = "enc_listed"
# The preview's bytes, as ClickHouse materializes a document's `content_preview`.
PREVIEW_BYTES = 220
# A value a stored row holds in place of text Postgres cannot store (a NUL character, a lone
# surrogate): the text's UTF-8 bytes, surrogates kept, in base64 (`pg_documents.keep_text`).
ENCODED = "$loom_base64"


def name_key_id(source_uri: str) -> UUID:
    """The content key id of a source's rows: the first 16 bytes of its address's UTF-8
    SHA-256."""
    return UUID(hashlib.sha256(source_uri.encode()).hexdigest()[:32])


def name_key_id_sql(source_uri: str) -> str:
    """`name_key_id` of the SQL text expression `source_uri`, in SQL."""
    return f"substr(encode(sha256(convert_to({source_uri}, 'UTF8')), 'hex'), 1, 32)::uuid"


def source_key_ref(org: str, namespace: str, source_uri: str) -> KeyRef:
    """The key of a source's rows: its org, namespace and the id of its address."""
    return (org, namespace, name_key_id(source_uri))


def key_ref(row: Any) -> KeyRef:
    """The key of a stored head or delivery: its source's."""
    return source_key_ref(str(row["org"]), str(row["namespace"]), str(row["source_uri"]))


def key_sql(alias: str) -> str:
    """The content key of the head or delivery aliased `alias`, selected beside its row (as
    `content_key`); NULL when it has none."""
    return unwrapped_key_sql(
        f"ck.org = {alias}.org AND ck.namespace = {alias}.namespace "
        f"AND ck.key_id = {name_key_id_sql(f'{alias}.source_uri')}"
    )


def text_bytes(content: Any) -> int:
    """The size of a stored row's `content` as Postgres's `octet_length` gives it: its UTF-8
    bytes, or those of the JSON text of its base64 form."""
    if content is None:
        return 0
    return len((content if isinstance(content, str) else json.dumps(content)).encode())


def preview(content: Any) -> str:
    """The list's preview of a stored row's `content`: its first `PREVIEW_BYTES` UTF-8
    bytes, of text kept in base64 (`pg_documents.keep_text`) too."""
    if isinstance(content, dict):
        text = base64.b64decode(content[ENCODED])
    elif isinstance(content, str):
        text = content.encode()
    else:
        text = b""
    return text[:PREVIEW_BYTES].decode("utf-8", "replace")


def seal_document(row: Mapping[str, Any], key: bytes) -> dict[str, Any]:
    """A stored row (`pg_documents.encode_row`'s) with its text sealed under `key`."""
    listed = {"content_preview": preview(row.get("content")), "description": row.get("description")}
    return {
        **seal_fields(row, CONTENT_FIELDS, key),
        CONTENT_BYTES: text_bytes(row.get("content")),
        LISTED: seal_content(listed, key),
    }


def open_document(row: Mapping[str, Any], key: bytes | None) -> dict[str, Any]:
    """A stored row with its text in place, opened with `key`, its source's content key."""
    out = open_fields(row, key)
    out.pop(CONTENT_BYTES, None)
    out.pop(LISTED, None)
    return out


def reseal(sealed: Mapping[str, Any], old: bytes, new: bytes) -> dict[str, Any]:
    """The sealed fields of a stored row (`SEALED`, and `LISTED` where it has one), opened
    with `old` and sealed again under `new`: what a key rotation writes back."""
    return {
        field: rekey(ciphertext(sealed, field), old, new)
        for field in (SEALED, LISTED)
        if field in sealed
    }


def open_listed(row: Mapping[str, Any], key: bytes | None) -> dict[str, Any]:
    """A row of list fields with its `LISTED` opened in place with `key`, its source's
    content key, `content_preview` among them. A plain row, or one read without its key,
    fails."""
    listed = ciphertext(row, LISTED)
    if key is None:
        raise RuntimeError("a sealed row was read without its content key")
    out = {c: v for c, v in row.items() if c != LISTED}
    return {**out, **unseal_content(listed, key)}


# The key `k` of a source `p` (namespace, uri) of org $1 that no head or owed delivery holds
# any more. A settled delivery and a published copy hold no key: a settled delivery is opened
# only when it is owed again, which a head of the source holds, and a key's deletion takes
# the source's copies with it (`DROP_KEYS`). A user's erasure leaves another user's rows of
# a source, and the key they are sealed under.
_UNHELD = (
    f"k.org = $1 AND k.namespace = p.namespace AND k.key_id = {name_key_id_sql('p.uri')} "
    "AND NOT EXISTS (SELECT 1 FROM loom.knowledge_heads h WHERE h.org = $1 "
    "AND h.namespace = p.namespace AND h.source_uri = p.uri) "
    "AND NOT EXISTS (SELECT 1 FROM loom.knowledge_deliveries d WHERE d.org = $1 "
    "AND d.namespace = p.namespace AND d.source_uri = p.uri AND NOT d.settled)"
)
_SOURCES = "unnest($2::text[], $3::text[]) AS p(namespace, uri)"
# Delete the unheld keys of the sources ($2 namespaces, $3 addresses), and the published
# copies of each source whose key it deleted, sealed under that key: how many keys it
# deleted. Its caller holds the namespaces' document lock alone, so no commit is between
# making a key and committing the rows sealed under it.
DROP_KEYS = (
    f"WITH gone AS (DELETE FROM loom.content_keys k USING {_SOURCES} WHERE {_UNHELD} "
    "RETURNING p.namespace, p.uri), "
    "copies AS (DELETE FROM loom.knowledge_published c USING gone WHERE c.org = $1 "
    "AND c.namespace = gone.namespace AND c.source_uri = gone.uri) "
    "SELECT count(*) FROM gone"
)
# Which of the sources have an unheld key, read without the lock: the namespaces whose lock
# a deleter must take.
UNHELD_KEYS = f"SELECT p.namespace, p.uri FROM {_SOURCES} JOIN loom.content_keys k ON {_UNHELD}"
# Delete the keys of namespace $2 of org $1 with the ids $3, which a rotation inserts again
# under the same ids (`pg_documents.rotate_keys`). Its caller holds the namespace's document
# lock alone, as for `DROP_KEYS`.
ROTATED_KEYS = (
    "DELETE FROM loom.content_keys WHERE org = $1 AND namespace = $2 AND key_id = ANY($3::uuid[])"
)


# The knowledge deliveries the boot seals, in key order as a commit locks them; the heads
# are `document_heads.HEADS`.
DELIVERIES = SealedTable(
    table="knowledge_deliveries",
    key=(("org", "text"), ("namespace", "text"), ("source_uri", "text"), ("version", "bigint")),
    column="row",
    key_ref=key_ref,
    seal=seal_document,
)
