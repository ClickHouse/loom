"""A signed-note verifier written from the format's specification alone, apart from Loom's
code, to check that a note Loom signs verifies with any standard verifier.

A verifier key is `<name>+<hash>+<base64(0x01 || Ed25519 public key)>`, where `<hash>` is
the first four bytes, in hex, of SHA-256 over the name, a newline and the encoded key. A
note is its text, a blank line, then signature lines `— <name> <base64(hash || sig)>`,
each signing the text through its final newline."""

from __future__ import annotations

import base64
import hashlib

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

_DASH = "\u2014 "


def verify(note: str, vkey: str) -> bool:
    """Whether a signature line of `note` by the key `vkey` names verifies."""
    name, hash_hex, encoded = vkey.split("+", 2)
    raw = base64.b64decode(encoded)
    if raw[:1] != b"\x01" or len(raw) != 33:
        return False
    key_id = hashlib.sha256(name.encode() + b"\n" + raw).digest()[:4]
    if key_id.hex() != hash_hex:
        return False
    public = Ed25519PublicKey.from_public_bytes(raw[1:])
    split = note.rfind("\n\n")
    if split < 0:
        return False
    text, block = note[: split + 1], note[split + 2 :]
    for line in block.splitlines():
        if not line.startswith(_DASH):
            return False
        signer, _, sig = line[len(_DASH) :].partition(" ")
        blob = base64.b64decode(sig)
        if signer != name or blob[:4] != key_id:
            continue
        try:
            public.verify(blob[4:], text.encode())
        except InvalidSignature:
            return False
        return True
    return False
