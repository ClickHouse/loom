"""Credentials stored in a loom table (a repository token, a tracker source's
password, a signing key, the audit key), sealed with a Fernet key derived from a root
secret and a per-purpose salt, so one purpose's ciphertext never opens another's.

Two roots seal: the sealing root (`LOOM_SEALING_SECRET`, or the root an external key
manager unwraps from `LOOM_SEALING_KMS_KEY`, `server.auth.sealing`) and the signing root
(`LOOM_JWT_SECRET`). A value opens under either, or under the one each replaced while a
reseal runs. A new value is sealed under the sealing root once one is configured and every
replica opens it (`set_seal_target`, from `fleet_at(SEALING_MIGRATION)`), else under the
signing root, so a leaked signing root opens no value sealed since.

A handle a caller holds and hands back (a cookie, a cursor, a link) is no stored value: it is
sealed and opened under the signing root alone (`seal_handle`, `open_sealed`)."""

from __future__ import annotations

import base64
import binascii
import functools
import hashlib
import logging
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Final, Literal

from server.core.errors import BackendUnavailableError
from server.settings import settings

log = logging.getLogger(__name__)

# The migration that adds loom.audit_keys; once every live replica runs it, every replica
# opens the sealing root, and values are sealed under it.
SEALING_MIGRATION: Final = 344  # schemas/migrations/344_audit_keys.sql

# The root a stored value opens under: a sealing root, a signing root, or the one each
# replaced.
Root = Literal["sealing", "sealing_previous", "jwt", "jwt_previous", "none"]
# Each root this process opens with and its key for one purpose (`root_keys`).
RootKeys = tuple[tuple[Root, Any], ...]
# Whether this process holds the sealing root: none configured, held, or configured and
# not unwrapped by the key manager.
RootState = Literal["none", "ready", "unavailable"]
# A token opens with its version byte, then its creation time in 8 big-endian seconds: 9
# bytes, the first 12 characters of its text.
HEAD_CHARS = 12
_VERSION = 0x80
# Each root's environment name, for the messages that name one.
_ENV: Final[dict[Root, str]] = {
    "sealing": "LOOM_SEALING_SECRET",
    "sealing_previous": "LOOM_SEALING_SECRET_PREVIOUS",
    "jwt": "LOOM_JWT_SECRET",
    "jwt_previous": "LOOM_JWT_SECRET_PREVIOUS",
}
# How messages name the sealing root a key manager unwraps.
KMS_ROOT: Final = "the root LOOM_SEALING_KMS_KEY unwraps"
# How the messages that ask for a first sealing root say to set it: every replica holds it,
# sealing nothing, before any replica seals under it, since a replica without it opens a
# value sealed under it as ''.
FIRST_SET: Final = (
    "roll it as LOOM_SEALING_SECRET_PREVIOUS alone, then move it to LOOM_SEALING_SECRET in "
    "a second roll, then run `loom secrets reseal --to-sealing-root` and "
    "`loom secrets reseal --check-open`"
)

# The root the key manager unwrapped in this process ('' until it answers).
_unwrapped = ""
# Whether every live replica opens the sealing root, as this process last read it.
_seal_under_root = False
_unseal_failed: Any = None


class SealingUnavailable(BackendUnavailableError):
    """503 BACKEND_UNAVAILABLE, reason sealing_unavailable: a sealing root is configured
    and the key manager has not unwrapped it in this process."""

    def __init__(self) -> None:
        super().__init__(
            "the sealing root is not available: the key manager did not unwrap "
            "LOOM_SEALING_KMS_KEY",
            reason="sealing_unavailable",
            retry_after_s=30,
        )


def set_sealing_root(root: str) -> None:
    """The root the key manager unwrapped ('' after a failed unwrap); `server.auth.sealing`
    only."""
    global _unwrapped
    _unwrapped = root


def set_seal_target(fleet_at_sealing: bool) -> None:
    """Whether every live replica runs SEALING_MIGRATION: from then on a configured sealing
    root seals."""
    global _seal_under_root
    _seal_under_root = fleet_at_sealing


def configured(cfg: Any = None) -> bool:
    """A sealing root is configured in `cfg` (by default this process's settings):
    LOOM_SEALING_SECRET or LOOM_SEALING_KMS_KEY."""
    cfg = cfg or settings
    return bool(cfg.sealing_secret or cfg.sealing_kms_key)


def _sealing() -> tuple[RootState, str]:
    if settings.sealing_secret:
        return "ready", str(settings.sealing_secret)
    if not settings.sealing_kms_key:
        return "none", ""
    return ("ready", _unwrapped) if _unwrapped else ("unavailable", "")


def sealing_root() -> str:
    """The sealing root this process opens with; '' when none is configured or the key
    manager has not unwrapped it."""
    return _sealing()[1]


def sealing_state() -> tuple[RootState, bool]:
    """Whether this process holds the sealing root, and whether it seals under it now."""
    state, _ = _sealing()
    return state, state == "ready" and _seal_under_root


def _roots() -> list[tuple[Root, str]]:
    """Every root this process opens with, in the order a value's root is told."""
    found: tuple[tuple[Root, str], ...] = (
        ("sealing", sealing_root()),
        ("sealing_previous", str(settings.sealing_secret_previous)),
        ("jwt", str(settings.jwt_secret)),
        ("jwt_previous", str(settings.jwt_secret_previous)),
    )
    return [(name, secret) for name, secret in found if secret]


def target_root() -> Root:
    """The root a value is sealed under now, by name: the sealing root once one is
    configured and every replica opens it, else the signing root."""
    return "sealing" if _seal_under_root and configured() else "jwt"


def _target() -> tuple[Root, str]:
    """The root a value is sealed under now. SealingUnavailable when that is the sealing
    root and the key manager has not unwrapped it: a value is never sealed under the
    signing root instead."""
    if target_root() == "sealing":
        state, root = _sealing()
        if state != "ready":
            raise SealingUnavailable()
        return "sealing", root
    return "jwt", str(settings.jwt_secret)


def require_sealable() -> None:
    """SealingUnavailable when a value cannot be sealed now. A caller that spends what it
    then seals (an upstream refresh token, which its provider rotates) asks first, so the
    spend never happens with nowhere to keep its successor."""
    _target()


def root_name(root: Root) -> str:
    """A root as an operator sets it; 'no root' for 'none'."""
    if root == "sealing" and not settings.sealing_secret:
        return KMS_ROOT
    return _ENV.get(root, "no root")


def target_name() -> str:
    """The root a reseal moves values to, as an operator sets it."""
    return root_name(target_root())


def root_names() -> str:
    """The roots that may open a value none opens here, by their environment names."""
    if not configured():
        return f"{_ENV['jwt']} or {_ENV['jwt_previous']}"
    first = _ENV["sealing"] if settings.sealing_secret else "LOOM_SEALING_KMS_KEY"
    return f"{first} or {_ENV['sealing_previous']}"


def other_root_names() -> str:
    """The configured roots other than the one values are sealed under now."""
    current = target_root()
    return " or ".join(_ENV[name] for name, _ in _roots() if name != current)


@functools.lru_cache(maxsize=256)
def _fernet(purpose: str, secret: str) -> Any:
    from cryptography.fernet import Fernet  # pyjwt[crypto] guarantees it

    if not secret:
        raise RuntimeError(f"this deployment has no JWT secret; a {purpose} cannot be stored")
    salt = f"loom.{purpose}:".encode()
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(salt + secret.encode()).digest()))


def root_keys(purpose: str) -> RootKeys:
    """Each root this process opens with and its key for `purpose`, in the order a stored
    value's root is told (`sealed_root`)."""
    return tuple((root, _fernet(purpose, secret)) for root, secret in _roots())


def _opener(purpose: str, secrets: Iterable[str]) -> Any:
    from cryptography.fernet import MultiFernet

    return MultiFernet([_fernet(purpose, s) for s in secrets])


def _made_by(key: Any, token: bytes) -> bool:
    """Whether `key` made the token: its signature verifies, nothing is decrypted."""
    from cryptography.fernet import InvalidToken

    try:
        key.extract_timestamp(token)
    except (InvalidToken, ValueError):
        return False
    return True


def _signed_by(purpose: str, secret: str, enc: str) -> bool:
    """Whether `secret`'s key made the token."""
    return _made_by(_fernet(purpose, secret), enc.encode())


def _count_failed(purpose: str) -> None:
    global _unseal_failed
    try:
        if _unseal_failed is None:
            from opentelemetry import metrics

            _unseal_failed = metrics.get_meter("loom.secrets").create_counter(
                "loom.secrets.unseal_failed",
                description="stored values that opened under no root, by purpose",
                unit="1",
            )
        _unseal_failed.add(1, attributes={"purpose": purpose[:64]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the read
        pass


def seal(purpose: str, plain: str) -> str:
    """The ciphertext of `plain` for `purpose`, under the current seal root; '' for ''."""
    if not plain:
        return ""
    _, secret = _target()
    return str(_fernet(purpose, secret).encrypt(plain.encode()).decode())


def unseal(purpose: str, enc: str, *, warn: bool = True) -> str:
    """The plaintext, or '' for '' and for a value no configured root opens (a rotated
    root without its previous one makes the credential unusable, not fatal). While the
    key manager has not unwrapped a configured sealing root, a value no other root opens
    may be under it: SealingUnavailable. `warn=False` leaves the warning to a caller that
    reports it once."""
    if not enc:
        return ""
    try:
        return str(_opener(purpose, (s for _, s in _roots())).decrypt(enc.encode()).decode())
    except Exception:  # noqa: BLE001 — a value no root opens is unusable, not fatal
        if _sealing()[0] == "unavailable":
            raise SealingUnavailable() from None
        _count_failed(purpose)
        if warn:
            log.warning(
                "a stored %s opens under no root (%s); enter it again", purpose, root_names()
            )
        return ""


def unseal_or_lost(purpose: str, enc: str) -> tuple[str, bool]:
    """`unseal`'s answer, and whether `enc` is a sealed value that does not open. For a
    caller that must tell a credential a rotated secret lost from one never stored:
    `unseal` answers '' for both."""
    plain = unseal(purpose, enc)
    return plain, bool(enc) and not plain  # `seal` writes '' only for ''


def seal_handle(purpose: str, plain: str) -> str:
    """The ciphertext of `plain` for `purpose` under the signing root, for a value a caller
    holds and hands back (a cookie, a cursor, a link) to `open_sealed`. A handle is no stored
    credential: it never waits for the key manager, and it opens on every replica whatever
    sealing roots each holds during their rolls."""
    return str(_fernet(purpose, str(settings.jwt_secret)).encrypt(plain.encode()).decode())


def open_sealed(purpose: str, enc: str) -> str | None:
    """A handle `seal_handle` made: None, and no log line, when it was not sealed here for
    `purpose`. The signing root only: a previous one opens stored values during a rotation,
    never what a caller hands in."""
    if not enc:
        return None
    try:
        return str(_fernet(purpose, str(settings.jwt_secret)).decrypt(enc.encode()).decode())
    except Exception:  # noqa: BLE001 — forged or foreign: the caller refuses it
        return None


def under_target(purpose: str, enc: str) -> bool:
    """Whether `enc` is sealed under the current seal root, which a reseal leaves as it is:
    a reseal that scanned such a value neither locks its row nor reads it again."""
    return bool(enc) and _signed_by(purpose, _target()[1], enc)


def resealed(purpose: str, enc: str) -> str | None:
    """`enc` sealed again under the current seal root when another root opens it; None
    when it is under the current seal root already, or under none (nothing to rewrite).
    The token's time is kept."""
    from cryptography.fernet import InvalidToken, MultiFernet

    if not enc:
        return None
    _, target = _target()
    if _signed_by(purpose, target, enc):
        return None
    keys = [_fernet(purpose, target)] + [_fernet(purpose, s) for _, s in _roots() if s != target]
    try:
        # rotate encrypts under the first key: the target.
        return str(MultiFernet(keys).rotate(enc.encode()).decode())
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
    'none' when no root does. `keys` are `root_keys(purpose)`, derived once for many
    values."""
    token = enc.encode()
    found = root_keys(purpose) if keys is None else keys
    return next((root for root, key in found if _made_by(key, token)), "none")


def _reset_for_tests() -> None:
    set_sealing_root("")
    set_seal_target(False)
