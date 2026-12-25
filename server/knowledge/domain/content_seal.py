"""The sealing of content-shard rows under the Postgres authority (docs/architecture/
content-shards.md, "Sealing"): the two subkeys a source key yields, a document key's wrap,
and the seal of a row's sealed columns and of an upload's original. Pure: no I/O, and no key
kept past the call that took it.

A source key (`loom.content_source_keys`, made by Postgres) yields two subkeys by
HKDF-SHA-256 under distinct labels: the wrap subkey, which wraps document keys with AES key
wrap (RFC 3394), and the sealing subkey, which seals upload originals with AES-256-GCM, so
no key bytes serve two algorithms. Each kind of key is a type of its own, and each function
refuses the others.

A document key is 32 random bytes per (document, content version), drawn by the writer and
stored wrapped in the head row: 40 bytes. Key wrap takes no nonce, so the wraps one subkey
makes never meet AES-GCM's limit of 2^32 random nonces under one key, and its integrity
check fails an unwrap under another source key's subkey instead of returning other bytes.

A sealed column keeps the format of `server/core/seal.py`, AES-256-GCM over compressed JSON,
under the document key, with associated data that names the table, the row's (org_id, ns_id,
doc_key, content_version) and its chunk (`place`), so a ciphertext copied to another row,
namespace or org does not open.

A speaker key on a content shard is stored as its HMAC-SHA-256 under the org's speaker key
(`loom.content_speaker_keys`), so a speaker erasure still finds its turns in SQL and the
same person in another org matches nothing.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import struct
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.keywrap import InvalidUnwrap, aes_key_unwrap, aes_key_wrap

from server.core.seal import seal_content, unseal_content

KEY_BYTES = 32
# RFC 3394 adds one 8-byte block to the 32-byte key.
WRAPPED_BYTES = 40
DOC_KEY_BYTES = 16
# The `source_id` of a namespace's direct writes and uploads, the design's source 0.
DIRECT = UUID(int=0)
_NONCE_BYTES = 12
_WRAP_LABEL = b"loom content shard: document key wrap"
_SEALING_LABEL = b"loom content shard: original seal"


class SealBroken(RuntimeError):
    """A wrapped key or a sealed value that does not open under the key and place given: an
    internal error, logged without key or content, and nothing is served."""


@dataclass(frozen=True)
class _Key:
    secret: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if len(self.secret) != KEY_BYTES:
            raise ValueError(f"a {type(self).__name__} is {KEY_BYTES} bytes")


class SourceKey(_Key):
    """A source key as its read unwrapped it: only `subkeys` takes it."""


class WrapKey(_Key):
    """A source key's wrap subkey: wraps and unwraps document keys."""


class SealingKey(_Key):
    """A source key's sealing subkey: seals and opens upload originals."""


class DocumentKey(_Key):
    """A document key: seals and opens one content version's sealed columns."""


class SpeakerKey(_Key):
    """An org's speaker key as its read unwrapped it: keys the HMACs of its speaker keys."""


def _expect(key: object, kind: type[_Key]) -> None:
    if type(key) is not kind:
        raise TypeError(f"takes a {kind.__name__}, not a {type(key).__name__}")


def _derive(secret: bytes, label: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=KEY_BYTES, salt=None, info=label).derive(secret)


def subkeys(source: SourceKey) -> tuple[WrapKey, SealingKey]:
    """The wrap subkey and the sealing subkey of `source`."""
    _expect(source, SourceKey)
    return WrapKey(_derive(source.secret, _WRAP_LABEL)), SealingKey(
        _derive(source.secret, _SEALING_LABEL)
    )


def new_document_key() -> DocumentKey:
    return DocumentKey(os.urandom(KEY_BYTES))


def wrap(key: WrapKey, document: DocumentKey) -> bytes:
    """`document` wrapped under `key` by AES key wrap: 40 bytes, no nonce."""
    _expect(key, WrapKey)
    _expect(document, DocumentKey)
    return aes_key_wrap(key.secret, document.secret)


def unwrap(key: WrapKey, wrapped: bytes) -> DocumentKey:
    """The document key `wrap` wrapped under `key`; `SealBroken` when its integrity check
    fails, as under another source key's subkey."""
    _expect(key, WrapKey)
    try:
        return DocumentKey(aes_key_unwrap(key.secret, wrapped))
    except (InvalidUnwrap, ValueError):
        raise SealBroken("a document key did not unwrap under its source key") from None


def place(
    table: str, org_id: int, ns_id: int, doc_key: bytes, content_version: int, chunk: int = 0
) -> bytes:
    """The associated data of a sealed value: its table, its row's (org_id, ns_id, doc_key,
    content_version) and its chunk (0 for a row with none, as the head's metadata)."""
    if len(doc_key) != DOC_KEY_BYTES or "\0" in table:
        raise ValueError("a place names a table and a 16-byte document key")
    ids = struct.pack(">QQ", org_id, ns_id)
    return table.encode() + b"\0" + ids + doc_key + struct.pack(">QQ", content_version, chunk)


def seal(content: Any, key: DocumentKey, at: bytes) -> str:
    """`content` sealed under `key` for the place `at`, as a sealed column stores it."""
    _expect(key, DocumentKey)
    return seal_content(content, key.secret, at)


def unseal(sealed: str, key: DocumentKey, at: bytes) -> Any:
    """What `seal` sealed; `SealBroken` when it was sealed under another key or place."""
    _expect(key, DocumentKey)
    try:
        return unseal_content(sealed, key.secret, at)
    except (InvalidTag, ValueError):
        raise SealBroken("a sealed value did not open under its key and place") from None


def original_place(org_id: int, ns_id: int, name: str) -> bytes:
    """The associated data of an upload's original: its namespace and its object name."""
    return b"original\0" + struct.pack(">QQ", org_id, ns_id) + name.encode()


def seal_original(data: bytes, key: SealingKey, at: bytes) -> bytes:
    """An upload's original sealed under its namespace's source-0 sealing subkey: a fresh
    nonce, then the AES-256-GCM ciphertext. A namespace's uploads stay far below the 2^32
    random nonces one key takes."""
    _expect(key, SealingKey)
    nonce = os.urandom(_NONCE_BYTES)
    return nonce + AESGCM(key.secret).encrypt(nonce, data, at)


def open_original(sealed: bytes, key: SealingKey, at: bytes) -> bytes:
    """What `seal_original` sealed; `SealBroken` under another key or place, or when the
    stored bytes are cut short."""
    _expect(key, SealingKey)
    try:
        return AESGCM(key.secret).decrypt(sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:], at)
    except (InvalidTag, ValueError):
        raise SealBroken("an original did not open under its key and place") from None


def speaker_hmacs(key: SpeakerKey, speaker_keys: Iterable[str]) -> list[str]:
    """The HMAC-SHA-256, in hex, of each speaker key (`discussion.speaker_key`, already
    normalised) under the org's speaker key: what a content shard's
    `discussion_turns.speaker_keys` holds, and what a speaker preview asks it for."""
    _expect(key, SpeakerKey)
    return [hmac.new(key.secret, k.encode(), hashlib.sha256).hexdigest() for k in speaker_keys]
