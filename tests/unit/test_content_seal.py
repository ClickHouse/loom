"""The sealing of content-shard rows (`server/knowledge/domain/content_seal.py`): the two
subkeys of a source key, a document key's AES key wrap, a sealed column bound to its place,
an upload original's seal, and the speaker HMACs (storage-authority.md, "Content shard
keys")."""

from __future__ import annotations

import ast
import hashlib
import inspect
import os
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from server.knowledge.domain import content_seal as cs
from server.knowledge.domain.content_seal import (
    DocumentKey,
    SealBroken,
    SealingKey,
    SourceKey,
    SpeakerKey,
    WrapKey,
)

ROOT = Path(__file__).resolve().parents[2]
DOC = bytes(range(16))
VERSION = 1_700_000_000_000_000_000
PLACE = cs.place("segments", "enc", 7, 11, DOC, VERSION, 3)
PDF = hashlib.sha256(b"%PDF-1.7").hexdigest()
ORIGINAL = cs.original_place(7, 11, PDF, 0, 0)


def _source() -> SourceKey:
    return SourceKey(os.urandom(32))


def test_a_sealed_column_opens_only_at_its_own_place() -> None:
    key = cs.new_document_key()
    sealed = cs.seal({"text": "the quarterly numbers"}, key, PLACE)
    assert cs.unseal(sealed, key, PLACE) == {"text": "the quarterly numbers"}
    others = [
        cs.place("segments", "enc", 7, 11, bytes(16), VERSION, 3),
        cs.place("segments", "enc", 7, 11, DOC, VERSION + 1, 3),
        cs.place("segments", "enc", 7, 11, DOC, VERSION, 4),
        cs.place("segments", "enc", 7, 12, DOC, VERSION, 3),
        cs.place("segments", "enc", 8, 11, DOC, VERSION, 3),
        cs.place("heads", "enc", 7, 11, DOC, VERSION, 3),
        cs.place("segments", "enc", 7, 11, DOC, VERSION),
    ]
    for other in others:
        with pytest.raises(SealBroken):
            cs.unseal(sealed, key, other)
    with pytest.raises(SealBroken):
        cs.unseal(sealed, cs.new_document_key(), PLACE)


def test_a_value_opens_in_no_other_column_or_row_of_its_version() -> None:
    """A row with several sealed columns, or a table keyed past (doc_key, content_version),
    binds the column and the rest of the row key: a parse's sections do not open as its
    properties, nor one facet item's value as another field's."""
    key = cs.new_document_key()
    sections = cs.place("document_parses", "sections_enc", 7, 11, DOC, VERSION)
    sealed = cs.seal(["Intro"], key, sections)
    assert cs.unseal(sealed, key, sections) == ["Intro"]
    with pytest.raises(SealBroken):
        cs.unseal(sealed, key, cs.place("document_parses", "properties_enc", 7, 11, DOC, VERSION))
    author = cs.place("document_facet_items", "value_enc", 7, 11, DOC, VERSION, "author", "a1")
    sealed = cs.seal("alice", key, author)
    for other in (
        cs.place("document_facet_items", "value_enc", 7, 11, DOC, VERSION, "owner", "a1"),
        cs.place("document_facet_items", "value_enc", 7, 11, DOC, VERSION, "author", "a2"),
        cs.place("document_facet_items", "explain_enc", 7, 11, DOC, VERSION, "author", "a1"),
    ):
        with pytest.raises(SealBroken):
            cs.unseal(sealed, key, other)


def test_a_place_encodes_each_part_with_its_length() -> None:
    """Parts that run together the same way still make different places."""
    assert cs.place("t", "ab", 1, 2, DOC, 3, "c") != cs.place("t", "a", 1, 2, DOC, 3, "bc")
    assert cs.place("t", "c", 1, 2, DOC, 3, "x", "") != cs.place("t", "c", 1, 2, DOC, 3, "x")
    with pytest.raises(ValueError):
        cs.place("segments", "enc", 7, 11, DOC.hex().encode(), VERSION, 3)


def test_a_tag_mismatch_raises_and_returns_nothing() -> None:
    key = cs.new_document_key()
    sealed = cs.seal("text", key, PLACE)
    flipped = sealed[:-6] + ("A" if sealed[-6] != "A" else "B") + sealed[-5:]
    with pytest.raises(SealBroken) as broken:
        cs.unseal(flipped, key, PLACE)
    # Nothing of the key or the content in what is logged.
    assert "text" not in str(broken.value) and key.secret.hex() not in str(broken.value)


def test_the_subkeys_differ_from_each_other_and_from_their_source_key() -> None:
    source = _source()
    wrap_key, sealing_key = cs.subkeys(source)
    secrets = {source.secret, wrap_key.secret, sealing_key.secret}
    assert len(secrets) == 3
    # Derived again, the same subkeys; another source key's differ.
    assert cs.subkeys(source) == (wrap_key, sealing_key)
    assert not set(k.secret for k in cs.subkeys(_source())) & secrets
    assert repr(source) == "SourceKey()"  # no key bytes in a log line


def test_the_wrap_and_the_original_sealer_never_take_the_same_key_bytes() -> None:
    source = _source()
    wrap_key, sealing_key = cs.subkeys(source)
    document = cs.new_document_key()
    for wrong in (sealing_key, source, DocumentKey(wrap_key.secret)):
        with pytest.raises(TypeError):
            cs.wrap(wrong, document)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            cs.unwrap(wrong, b"\0" * 40)  # type: ignore[arg-type]
    for wrong in (wrap_key, source, DocumentKey(sealing_key.secret)):
        with pytest.raises(TypeError):
            cs.seal_original(b"%PDF", wrong, ORIGINAL)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            cs.open_original(b"\0" * 40, wrong, ORIGINAL)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        cs.subkeys(WrapKey(source.secret))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        cs.seal("text", SealingKey(document.secret), PLACE)  # type: ignore[arg-type]
    sealed = cs.seal_original(b"%PDF-1.7", sealing_key, ORIGINAL)
    assert cs.open_original(sealed, sealing_key, ORIGINAL) == b"%PDF-1.7"


def test_an_original_opens_only_at_its_own_row() -> None:
    """An original's place is its `document_blobs` row key, not a name it was uploaded
    under: another namespace, digest, hold or part does not open it."""
    _, sealing_key = cs.subkeys(_source())
    sealed = cs.seal_original(b"%PDF-1.7", sealing_key, ORIGINAL)
    other_digest = hashlib.sha256(b"%PDF-1.6").hexdigest()
    for other in (
        cs.original_place(7, 12, PDF, 0, 0),
        cs.original_place(8, 11, PDF, 0, 0),
        cs.original_place(7, 11, other_digest, 0, 0),
        cs.original_place(7, 11, PDF, 1, 0),
        cs.original_place(7, 11, PDF, 0, 1),
    ):
        with pytest.raises(SealBroken):
            cs.open_original(sealed, sealing_key, other)
    for not_a_digest in ("uploads/a.pdf", PDF.upper(), PDF[:-1]):
        with pytest.raises(ValueError):
            cs.original_place(7, 11, not_a_digest, 0, 0)


def test_an_original_cut_short_does_not_open() -> None:
    """A truncated or empty stored object is `SealBroken`, whatever its length, as a sealed
    column is."""
    _, sealing_key = cs.subkeys(_source())
    sealed = cs.seal_original(b"%PDF-1.7", sealing_key, ORIGINAL)
    for n in range(len(sealed)):
        with pytest.raises(SealBroken):
            cs.open_original(sealed[:n], sealing_key, ORIGINAL)


def test_each_original_is_sealed_under_a_key_of_its_own() -> None:
    """The sealing subkey derives a key for each original's place, so a namespace's
    originals never share one key's random nonces."""
    _, sealing_key = cs.subkeys(_source())
    other = cs.original_place(7, 11, hashlib.sha256(b"%PDF-1.6").hexdigest(), 0, 0)
    sealed = cs.seal_original(b"%PDF-1.7", sealing_key, ORIGINAL)
    nonce, body = sealed[:12], sealed[12:]
    own = AESGCM(cs._derive(sealing_key.secret, ORIGINAL))
    assert own.decrypt(nonce, body, ORIGINAL) == b"%PDF-1.7"
    # Neither the subkey itself nor the key another original's place derives opens it.
    for key in (sealing_key.secret, cs._derive(sealing_key.secret, other)):
        with pytest.raises(InvalidTag):
            AESGCM(key).decrypt(nonce, body, ORIGINAL)


def test_a_wrapped_document_key_is_40_bytes_and_unwraps_only_under_its_source_key() -> None:
    wrap_key, _ = cs.subkeys(_source())
    document = cs.new_document_key()
    wrapped = cs.wrap(wrap_key, document)
    assert len(wrapped) == cs.WRAPPED_BYTES == 40
    # No nonce: the same key wraps the same way.
    assert cs.wrap(wrap_key, document) == wrapped
    assert cs.unwrap(wrap_key, wrapped) == document
    other, _ = cs.subkeys(_source())
    with pytest.raises(SealBroken):
        cs.unwrap(other, wrapped)
    with pytest.raises(SealBroken):
        cs.unwrap(wrap_key, wrapped[:-1])


def test_the_wrap_has_no_aes_gcm_nonce_path() -> None:
    for fn in (cs.wrap, cs.unwrap):
        names = {
            getattr(n, "id", "") or getattr(n, "attr", "")
            for n in ast.walk(ast.parse(inspect.getsource(fn)))
        }
        assert not names & {"AESGCM", "urandom", "seal_content", "_NONCE_BYTES"}, names
        assert {"aes_key_wrap", "aes_key_unwrap"} & names


def test_the_key_modules_keep_no_key_bytes_at_module_level() -> None:
    """Nothing in the sealing or key modules holds keys past the call: no module-level
    container, cache or global to keep one in."""
    mutable = (ast.Dict, ast.List, ast.Set, ast.DictComp, ast.ListComp, ast.SetComp)
    for path in (
        "server/knowledge/domain/content_seal.py",
        "server/knowledge/store/source_keys.py",
    ):
        tree = ast.parse((ROOT / path).read_text())
        for node in tree.body:
            if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
                assert not isinstance(node.value, mutable), (path, ast.unparse(node))
                if isinstance(node.value, ast.Call):
                    called = ast.unparse(node.value.func)
                    assert called in {"UUID"}, (path, called)
        for node in ast.walk(tree):
            assert not isinstance(node, ast.Global), path
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                assert not node.decorator_list, (path, node.name)


def test_a_speaker_key_matches_only_under_its_own_orgs_key() -> None:
    mine, theirs = SpeakerKey(os.urandom(32)), SpeakerKey(os.urandom(32))
    asked = cs.speaker_hmacs(mine, ["name:alice"])
    stored = cs.speaker_hmacs(mine, ["name:alice", "email:bob@example.com"])
    assert asked[0] in stored and "name:alice" not in stored
    assert all(len(h) == 64 for h in stored)
    assert not set(cs.speaker_hmacs(theirs, ["name:alice"])) & set(stored)


def test_the_speaker_hmacs_take_only_a_speaker_key() -> None:
    source = _source()
    for wrong in (source, *cs.subkeys(source), DocumentKey(source.secret), source.secret):
        with pytest.raises(TypeError):
            cs.speaker_hmacs(wrong, ["name:alice"])  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            cs.lookup_key_hmacs(wrong, ["sql:orders"])  # type: ignore[arg-type]


def test_a_lookup_key_spelled_as_a_speaker_key_never_takes_its_hmac() -> None:
    """A chunk's lookup keys are hashed under a subkey of the speaker key, so a shard's
    `chunk_terms.keys` never joins to its `discussion_turns.speaker_keys`; each matches
    only under its own org's key."""
    mine, theirs = SpeakerKey(os.urandom(32)), SpeakerKey(os.urandom(32))
    spelled = ["email:ann@example.com", "name:alice"]
    stored = cs.lookup_key_hmacs(mine, spelled)
    assert all(len(h) == 64 for h in stored)
    assert not set(stored) & set(cs.speaker_hmacs(mine, spelled))
    assert cs.lookup_key_hmacs(mine, ["name:alice"]) == stored[1:]
    assert not set(cs.lookup_key_hmacs(theirs, spelled)) & set(stored)
