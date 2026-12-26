"""A stand-in for `server.core.audit_keys` over two Ed25519 keys, before and after a
rotation, with the module's names and shapes: `active()`, `ready()`, `sign_note(body, *,
kids=None)`, `verify_note` (the module's own) and `public_keys()`. `install` patches the
module, so a test runs against the real verifier and the fake key store."""

from __future__ import annotations

import base64
import struct
from datetime import UTC, datetime
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from server.core import audit_keys

T0 = datetime(2026, 1, 1, tzinfo=UTC)


class FakeAuditKeys:
    def __init__(self, keys: int = 2) -> None:
        self.private = [Ed25519PrivateKey.generate() for _ in range(keys)]
        self.public = [
            k.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw) for k in self.private
        ]
        self.kids = [f"ak-test{i}" for i in range(keys)]
        self.current = 0  # the index of the key signing now
        self.signed_with: list[str] = []

    def rotate(self) -> None:
        """The next key signs from now on; the earlier ones stay in the history."""
        self.current += 1

    def vkey(self, i: int) -> str:
        return audit_keys.vkey(self.public[i])

    async def active(self) -> audit_keys.AuditKey:
        i = self.current
        return audit_keys.AuditKey(self.kids[i], self.public[i], T0, None)

    async def ready(self) -> bool:
        return True

    async def public_keys(self) -> list[tuple[str, str]]:
        return [(self.kids[i], self.vkey(i)) for i in range(self.current + 1)]

    def sign_with(self, body: str, i: int) -> str:
        """`body` signed by key `i`, as `sign_note` signs it."""
        sig = struct.pack(">I", audit_keys.key_hash(self.public[i])) + self.private[i].sign(
            body.encode()
        )
        return f"{body}\n\u2014 {audit_keys.KEY_NAME} {base64.b64encode(sig).decode()}\n"

    async def sign_note(self, body: str, *, kids: Any = None) -> str:
        if not body.endswith("\n"):
            raise ValueError("a signed note's body ends in a newline")
        named = list(kids) if kids is not None else [self.kids[self.current]]
        lines = []
        for kid in named:
            if kid not in self.kids[: self.current + 1]:
                raise audit_keys.AuditKeyGone(kid)
            self.signed_with.append(kid)
            lines.append(self.sign_with(body, self.kids.index(kid)).split("\n\n", 1)[1])
        return body + "\n" + "".join(lines)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeAuditKeys:
        monkeypatch.setattr(audit_keys, "active", self.active)
        monkeypatch.setattr(audit_keys, "ready", self.ready)
        monkeypatch.setattr(audit_keys, "public_keys", self.public_keys)
        monkeypatch.setattr(audit_keys, "sign_note", self.sign_note)
        return self


def fake_audit_key(monkeypatch: pytest.MonkeyPatch, keys: int = 2) -> FakeAuditKeys:
    """The fake key store, installed over `server.core.audit_keys`."""
    return FakeAuditKeys(keys).install(monkeypatch)
