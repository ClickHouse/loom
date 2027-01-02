"""The sealing of content-shard rows under the Postgres authority
(docs/architecture/storage-authority.md, "Content shard keys"): a source key's two subkeys,
a document key's wrap, and the seal of a sealed column and of an upload's original. Pure: no
I/O, and no key kept past the call that took it. Each kind of key is a type of its own, and
each function refuses the others.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import zlib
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
# The length of a row's `doc_key`, the document's address on the shard.
DOC_ADDRESS_BYTES = 16
# The `source_id` of a namespace's direct writes and uploads, the design's source 0.
DIRECT = UUID(int=0)
_NONCE_BYTES = 12
_WRAP_LABEL = b"loom content shard: document key wrap"
_SEALING_LABEL = b"loom content shard: original seal"
_DIGEST_LABEL = b"loom content shard: vector input digest"
_HOLD_WRAP_LABEL = b"loom content hold: document key wrap"
_HOLD_SEALING_LABEL = b"loom content hold: original seal"
_LOOKUP_KEYS_LABEL = b"loom content shard: lookup key hmac"
# How `document_blobs.sha256` spells a digest.
_HEX_DIGITS = "0123456789abcdef"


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
    """An org's speaker key as its read unwrapped it: keys the HMACs of its speaker keys
    and, through a subkey, of its chunks' lookup keys."""


class HoldKey(_Key):
    """A legal hold's key as its read unwrapped it. Postgres re-wraps whole source keys
    under it; in a process only `hold_wrap_key` takes it."""


def _expect(key: object, kind: type[_Key]) -> None:
    if type(key) is not kind:
        raise TypeError(f"takes a {kind.__name__}, not a {type(key).__name__}")


def _derive(secret: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=KEY_BYTES, salt=None, info=info).derive(secret)


def subkeys(source: SourceKey) -> tuple[WrapKey, SealingKey]:
    """The wrap subkey and the sealing subkey of `source`, by HKDF-SHA-256 under distinct
    labels, so no key bytes serve two algorithms."""
    _expect(source, SourceKey)
    wrap_key = WrapKey(_derive(source.secret, _WRAP_LABEL))
    sealing_key = SealingKey(_derive(source.secret, _SEALING_LABEL))
    return wrap_key, sealing_key


def hold_wrap_key(hold: HoldKey) -> WrapKey:
    """The subkey of a hold's key that wraps the document keys of `held_keys` rows, derived
    as `subkeys` derives a source key's, under a label of its own. Postgres takes the whole
    key, as AES-CBC under pgcrypto, to re-wrap source keys, so no key bytes serve two
    algorithms."""
    _expect(hold, HoldKey)
    return WrapKey(_derive(hold.secret, _HOLD_WRAP_LABEL))


def hold_sealing_key(hold: HoldKey) -> SealingKey:
    """The subkey of a hold's key that seals the originals the hold keeps in
    `document_blobs`, derived as `hold_wrap_key` is, under a label of its own."""
    _expect(hold, HoldKey)
    return SealingKey(_derive(hold.secret, _HOLD_SEALING_LABEL))


def new_document_key() -> DocumentKey:
    return DocumentKey(os.urandom(KEY_BYTES))


def wrap(key: WrapKey, document: DocumentKey) -> bytes:
    """`document` wrapped under `key` by AES key wrap (RFC 3394): 40 bytes, no nonce."""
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


def input_digest(document: DocumentKey, embed_input: str) -> bytes:
    """`vectors.input_hmac` of a chunk embedded from `embed_input`: its HMAC-SHA-256 under a
    subkey of the version's document key (HKDF-SHA-256, a label of its own, so the document
    key's bytes serve one algorithm). Only the document's writer, which unwraps that key,
    can match an input to a stored vector, and the same input under another version's key
    gives another digest."""
    _expect(document, DocumentKey)
    key = _derive(document.secret, _DIGEST_LABEL)
    return hmac.new(key, embed_input.encode(), hashlib.sha256).digest()


def _fields(*values: int | str | bytes) -> bytes:
    """`values`, each prefixed by its length, so no two lists of the same types encode
    alike. An int takes 8 bytes, big-endian."""
    out = b""
    for v in values:
        if isinstance(v, int):
            v = v.to_bytes(8, "big")
        elif isinstance(v, str):
            v = v.encode()
        out += len(v).to_bytes(4, "big") + v
    return out


def doc_address(source_uri: str) -> bytes:
    """A document's `doc_key` on its shard: the first 16 bytes of the SHA-256 of its source
    address, as its content key id is on the cell (`sealed_documents.name_key_id`)."""
    return hashlib.sha256(source_uri.encode()).digest()[:DOC_ADDRESS_BYTES]


def place(
    table: str,
    column: str,
    org_id: int,
    ns_id: int,
    doc_key: bytes,
    content_version: int,
    *row_key: int | str | bytes,
) -> bytes:
    """The associated data of a value sealed in `column` of a row of `table`: the row's
    (org_id, ns_id, doc_key, content_version) and the rest of its row key, in the table's
    key order (a segment's chunk, a facet item's field and value, a turn's revision), so the
    value opens in no other column, row, namespace or org."""
    if len(doc_key) != DOC_ADDRESS_BYTES:
        raise ValueError(f"a place's doc_key is {DOC_ADDRESS_BYTES} bytes")
    return _fields(table, column, org_id, ns_id, doc_key, content_version, *row_key)


def seal(content: Any, key: DocumentKey, at: bytes) -> str:
    """`content` sealed under `key` for the place `at`, as a sealed column stores it:
    `server/core/seal.py`'s AES-256-GCM over compressed JSON."""
    _expect(key, DocumentKey)
    return seal_content(content, key.secret, at)


def unseal(sealed: str, key: DocumentKey, at: bytes) -> Any:
    """What `seal` sealed; `SealBroken` when it was sealed under another key or place."""
    _expect(key, DocumentKey)
    try:
        return unseal_content(sealed, key.secret, at)
    except (InvalidTag, ValueError):
        raise SealBroken("a sealed value did not open under its key and place") from None


def seal_bytes(content: Any, key: DocumentKey, at: bytes) -> bytes:
    """`content` sealed under `key` for the place `at` as raw bytes, for a column that holds
    bytes (`segments.enc`): a fresh nonce, then the AES-256-GCM ciphertext and tag of its
    JSON compressed by zlib at its default level, 28 bytes over the compressed JSON. Text
    stays UTF-8 in the JSON, a lone surrogate included, so no character takes an escape."""
    _expect(key, DocumentKey)
    plain = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
    nonce = os.urandom(_NONCE_BYTES)
    packed = zlib.compress(plain.encode("utf-8", "surrogatepass"))
    return nonce + AESGCM(key.secret).encrypt(nonce, packed, at)


def unseal_bytes(sealed: bytes, key: DocumentKey, at: bytes) -> Any:
    """What `seal_bytes` sealed; `SealBroken` when it was sealed under another key or place,
    or the stored bytes are cut short."""
    _expect(key, DocumentKey)
    try:
        packed = AESGCM(key.secret).decrypt(sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:], at)
    except (InvalidTag, ValueError):
        raise SealBroken("a sealed value did not open under its key and place") from None
    return json.loads(zlib.decompress(packed).decode("utf-8", "surrogatepass"))


def original_place(org_id: int, ns_id: int, sha256: str, hold_no: int, part: int) -> bytes:
    """The place of an original in `document_blobs`: its namespace and the rest of its row
    key, the hex SHA-256 of its bytes, its hold and its part."""
    if len(sha256) != 64 or not all(c in _HEX_DIGITS for c in sha256):
        raise ValueError("an original's place takes the hex SHA-256 of its bytes")
    return _fields("document_blobs", "data", org_id, ns_id, sha256, hold_no, part)


def _original_cipher(key: SealingKey, at: bytes) -> AESGCM:
    # A key of the original's own, derived from the sealing subkey and its place, so the
    # random nonces of a namespace's originals never share one key.
    _expect(key, SealingKey)
    return AESGCM(_derive(key.secret, at))


def seal_original(data: bytes, key: SealingKey, at: bytes) -> bytes:
    """An original sealed for the place `at` under a sealing subkey, its namespace's
    source-0 one or the key of a hold that keeps it (`hold_sealing_key`): a fresh nonce,
    then the AES-256-GCM ciphertext."""
    nonce = os.urandom(_NONCE_BYTES)
    return nonce + _original_cipher(key, at).encrypt(nonce, data, at)


def open_original(sealed: bytes, key: SealingKey, at: bytes) -> bytes:
    """What `seal_original` sealed; `SealBroken` under another key or place, or when the
    stored bytes are cut short."""
    cipher = _original_cipher(key, at)
    try:
        return cipher.decrypt(sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:], at)
    except (InvalidTag, ValueError):
        raise SealBroken("an original did not open under its key and place") from None


def speaker_hmacs(key: SpeakerKey, speaker_keys: Iterable[str]) -> list[str]:
    """The HMAC-SHA-256, in hex, of each speaker key (`discussion.speaker_key`, already
    normalised) under the org's speaker key: what a content shard's
    `discussion_turns.speaker_keys` holds, and what a speaker preview asks it for. A chunk's
    lookup keys take a subkey of their own (`lookup_key_hmacs`)."""
    _expect(key, SpeakerKey)
    return [hmac.new(key.secret, k.encode(), hashlib.sha256).hexdigest() for k in speaker_keys]


def lookup_key_hmacs(key: SpeakerKey, lookup_keys: Iterable[str]) -> list[str]:
    """The HMAC-SHA-256, in hex, of each of a chunk's exact lookup keys (`Chunk.keys`) under
    a subkey of the org's speaker key, derived under a label of its own, so a lookup key
    spelled as a speaker key (`email:ann@example.com`) never takes that speaker's HMAC: what
    a content shard's `chunk_terms.keys` holds, and what a search naming keys asks it for."""
    _expect(key, SpeakerKey)
    subkey = _derive(key.secret, _LOOKUP_KEYS_LABEL)
    return [hmac.new(subkey, k.encode(), hashlib.sha256).hexdigest() for k in lookup_keys]
