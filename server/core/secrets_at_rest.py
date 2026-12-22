"""Credentials stored in a loom table (a repository token, a tracker source's
password), sealed with a Fernet key derived from the deployment's JWT secret
and a per-purpose salt, so one purpose's ciphertext never opens another's."""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
from datetime import UTC, datetime
from typing import Any, Literal

from server.settings import settings

log = logging.getLogger(__name__)

# The root a stored value opens under: the root secret, or the one it replaced.
Root = Literal["jwt", "jwt_previous", "none"]
# Each configured root with its key for one purpose (`root_keys`).
RootKeys = tuple[tuple[Root, Any], ...]
# A token opens with its version byte, then its creation time in 8 big-endian seconds: 9
# bytes, the first 12 characters of its text.
HEAD_CHARS = 12
_VERSION = 0x80


def _fernet(purpose: str, secret: str) -> Any:
    from cryptography.fernet import Fernet  # pyjwt[crypto] guarantees it

    if not secret:
        raise RuntimeError(f"this deployment has no JWT secret; a {purpose} cannot be stored")
    salt = f"loom.{purpose}:".encode()
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(salt + secret.encode()).digest()))


def root_keys(purpose: str) -> RootKeys:
    """Each configured root with its key for `purpose`, in the order a stored value is
    opened and its root told (`sealed_root`): the root secret, then the previous one during
    a rotation."""
    roots: list[tuple[Root, str]] = [("jwt", str(settings.jwt_secret))]
    if settings.jwt_secret_previous:
        roots.append(("jwt_previous", str(settings.jwt_secret_previous)))
    return tuple((root, _fernet(purpose, secret)) for root, secret in roots if secret)


def _openers(purpose: str) -> Any:
    """Each root's key, in `root_keys` order."""
    from cryptography.fernet import MultiFernet

    return MultiFernet([key for _, key in root_keys(purpose)])


def seal(purpose: str, plain: str) -> str:
    """The ciphertext of `plain` for `purpose`, under the root secret; '' for ''."""
    if not plain:
        return ""
    return str(_fernet(purpose, str(settings.jwt_secret)).encrypt(plain.encode()).decode())


def unseal(purpose: str, enc: str, *, warn: bool = True) -> str:
    """The plaintext, or '' for '' and for a value that no longer decrypts (a
    rotated secret without LOOM_JWT_SECRET_PREVIOUS makes the credential
    unusable, not fatal). `warn=False` leaves the warning to a caller that
    reports it once."""
    if not enc:
        return ""
    try:
        return str(_openers(purpose).decrypt(enc.encode()).decode())
    except Exception:  # noqa: BLE001 — a rotated secret: the credential is unusable, say so
        if warn:
            log.warning("a stored %s no longer decrypts (secret rotated?)", purpose)
        return ""


def unseal_or_lost(purpose: str, enc: str) -> tuple[str, bool]:
    """`unseal`'s answer, and whether `enc` is a sealed value that does not open. For a
    caller that must tell a credential a rotated secret lost from one never stored:
    `unseal` answers '' for both."""
    plain = unseal(purpose, enc)
    return plain, bool(enc) and not plain  # `seal` writes '' only for ''


def open_sealed(purpose: str, enc: str) -> str | None:
    """`unseal` for a value from outside (a cookie): None, and no log line,
    when it was not sealed here for `purpose`. The root secret only: a
    previous one opens stored values during a rotation, never what a caller
    hands in."""
    if not enc:
        return None
    try:
        return str(_fernet(purpose, str(settings.jwt_secret)).decrypt(enc.encode()).decode())
    except Exception:  # noqa: BLE001 — forged or foreign: the caller refuses it
        return None


def resealed(purpose: str, enc: str) -> str | None:
    """`enc` sealed again under the root secret when only
    LOOM_JWT_SECRET_PREVIOUS opens it; None when it already opens with the
    root secret, or with neither (nothing to rewrite)."""
    from cryptography.fernet import InvalidToken

    if not enc:
        return None
    try:
        _fernet(purpose, str(settings.jwt_secret)).decrypt(enc.encode())
        return None
    except InvalidToken:
        pass
    try:
        return str(_openers(purpose).rotate(enc.encode()).decode())
    except InvalidToken:
        return None


def sealed_at(enc: str) -> datetime | None:
    """When the token was made, read from its header (`HEAD_CHARS`), which a reseal
    (`MultiFernet.rotate`) keeps and a new value restarts. It needs no key and opens
    nothing, so the head alone answers. None for '' and for text that is no token."""
    try:
        head = base64.urlsafe_b64decode(enc[:HEAD_CHARS])
    except (binascii.Error, ValueError):
        return None
    if len(head) < 9 or head[0] != _VERSION:
        return None
    try:
        return datetime.fromtimestamp(int.from_bytes(head[1:9], "big"), tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None  # a time no token holds: past what a datetime can carry


def sealed_root(purpose: str, enc: str, keys: RootKeys | None = None) -> Root:
    """The first root whose key verifies the token's signature, which decrypts nothing;
    'none' when neither does. `keys` are `root_keys(purpose)`, derived once for many
    values."""
    from cryptography.fernet import InvalidToken

    token = enc.encode()
    for root, key in root_keys(purpose) if keys is None else keys:
        try:
            key.extract_timestamp(token)
        except (InvalidToken, ValueError):
            continue
        return root
    return "none"
