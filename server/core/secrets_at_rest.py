"""Credentials stored in a loom table (a repository token, a tracker source's
password, a signing key, the audit key), sealed with a Fernet key derived from a root
secret and a per-purpose salt, so one purpose's ciphertext never opens another's.

A stored value is sealed under the sealing root (`LOOM_SEALING_SECRET`, or the root an
external key manager unwraps from `LOOM_SEALING_KMS_KEY`, `server.auth.sealing`) and opens
under it or under `LOOM_SEALING_SECRET_PREVIOUS`, the root it replaced while a reseal runs.
The signing root (`LOOM_JWT_SECRET`) opens none, so a leaked signing root opens no stored
value. A handle a caller holds and hands back (a cookie, a cursor, a link) is no stored value:
it is sealed and opened under the signing root alone (`seal_handle`, `open_sealed`). A value
Loom hands out and must later know it made (a snapshot row) carries a tag the same roots make
and verify (`mac`, `mac_ok`), under a key no ciphertext is sealed with."""

from __future__ import annotations

import base64
import binascii
import contextlib
import functools
import hashlib
import hmac
import logging
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, Final, Literal

from server.core.errors import BackendUnavailableError, ValidationError
from server.settings import settings

log = logging.getLogger(__name__)

# The root a stored value opens under: the sealing root, the one it replaced, or none.
Root = Literal["sealing", "sealing_previous", "none"]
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
}
# How messages name the sealing root a key manager unwraps.
KMS_ROOT: Final = "the root LOOM_SEALING_KMS_KEY unwraps"

# The root the key manager unwrapped in this process ('' until it answers).
_unwrapped = ""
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


# Why a value cannot be sealed while no sealing root is configured, naming what is stored
# sealed.
NO_ROOT_TEXT: Final = (
    "no sealing root is set, so nothing sealed can be stored (credentials, model settings, "
    "spans a document's screening holds, the insights analyst's secrets): set "
    "LOOM_SEALING_SECRET (or LOOM_SEALING_KMS_KEY)"
)


class NoSealingRoot(ValidationError):
    """422 — this deployment has no sealing root (`LOOM_SEALING_SECRET` or
    `LOOM_SEALING_KMS_KEY`), so a write that seals a value, such as a credential, stored
    nothing. Only an operator's setting ends it."""

    code = "NO_ROOT_SECRET"
    status_code = 422

    def __init__(self) -> None:
        super().__init__(NO_ROOT_TEXT)


def set_sealing_root(root: str) -> None:
    """The root the key manager unwrapped ('' after a failed unwrap); `server.auth.sealing`
    only."""
    global _unwrapped
    _unwrapped = root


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


def sealing_state() -> RootState:
    """Whether this process holds the sealing root."""
    return _sealing()[0]


_import_root: ContextVar[str] = ContextVar("import_root", default="")


@contextlib.contextmanager
def import_sealed_values(previous: str) -> Iterator[None]:
    """Only the offline import task can read the source deployment's sealed values.

    Writes use the destination root throughout. No server setting changes, and the
    verification pass runs outside the scope, including on a retry.
    """
    if not previous or settings.sealing_secret_previous:
        raise ValueError("an import needs one source root and no rotation in progress")
    token = _import_root.set(previous)
    try:
        yield
    finally:
        _import_root.reset(token)


def _roots() -> list[tuple[Root, str]]:
    """Every root this process opens a stored value with, in the order a value's root is
    told."""
    found: tuple[tuple[Root, str], ...] = (
        ("sealing", sealing_root()),
        ("sealing_previous", _import_root.get() or str(settings.sealing_secret_previous)),
    )
    return [(name, secret) for name, secret in found if secret]


def _seal_root() -> str:
    """The root a stored value is sealed under. SealingUnavailable while the key manager
    has not unwrapped it; NoSealingRoot with none configured."""
    state, root = _sealing()
    if state == "unavailable":
        raise SealingUnavailable()
    if state == "none":
        raise NoSealingRoot()
    return root


def require_sealable() -> None:
    """SealingUnavailable or NoSealingRoot when a value cannot be sealed now. A caller that
    spends what it then seals (an upstream refresh token, which its provider rotates) asks
    first, so the spend never happens with nowhere to keep its successor."""
    _seal_root()


def root_name(root: Root) -> str:
    """A root as an operator sets it; 'no root' for 'none'."""
    if root == "sealing" and not settings.sealing_secret and settings.sealing_kms_key:
        return KMS_ROOT
    return _ENV.get(root, "no root")


def root_names() -> str:
    """The roots that may open a value none opens here, by their environment names."""
    first = (
        "LOOM_SEALING_KMS_KEY"
        if settings.sealing_kms_key and not settings.sealing_secret
        else _ENV["sealing"]
    )
    return f"{first} or {_ENV['sealing_previous']}"


@functools.lru_cache(maxsize=256)
def _fernet(purpose: str, secret: str) -> Any:
    from cryptography.fernet import Fernet  # pyjwt[crypto] guarantees it

    if not secret:  # an empty root derives a key anyone can compute
        raise RuntimeError(f"no root secret is set; a {purpose} cannot be sealed or opened")
    salt = f"loom.{purpose}:".encode()
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(salt + secret.encode()).digest()))


@functools.lru_cache(maxsize=256)
def _mac_key(purpose: str, secret: str) -> bytes:
    """The tag key of `purpose` under `secret`, derived as `_fernet` derives a sealing key
    but under its own salt, so a tag key is never a key a value is sealed with."""
    if not secret:  # an empty root derives a key anyone can compute
        raise RuntimeError(f"no root secret is set; a {purpose} cannot be tagged or verified")
    return hashlib.sha256(f"loom.mac.{purpose}:".encode() + secret.encode()).digest()


def _tag(purpose: str, secret: str, data: str) -> str:
    return hmac.new(_mac_key(purpose, secret), data.encode(), hashlib.sha256).hexdigest()


def mac(purpose: str, data: str) -> str:
    """The HMAC-SHA256 tag of `data` for `purpose` under the sealing root, as hex.
    SealingUnavailable while the key manager has not unwrapped it; NoSealingRoot with none
    configured."""
    return _tag(purpose, _seal_root(), data)


def mac_ok(purpose: str, data: str, tag: str) -> bool:
    """Whether `tag` is `mac(purpose, data)` under the sealing root or the one it replaced,
    compared in constant time. A tag made under an older root verifies under neither. While
    the key manager has not unwrapped a configured sealing root, a tag the previous root
    does not verify may be under it: SealingUnavailable, so a caller never reads an
    unverified tag as a forged one. Compared as bytes: `tag` is the caller's text, which a
    comparison of strings refuses when it is not ASCII."""
    if not tag:
        return False
    given = tag.encode()
    if any(hmac.compare_digest(_tag(purpose, s, data).encode(), given) for _, s in _roots()):
        return True
    if sealing_state() == "unavailable":
        raise SealingUnavailable()
    return False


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
    """The ciphertext of stored `plain` for `purpose`, under the sealing root; '' for ''."""
    if not plain:
        return ""
    return str(_fernet(purpose, _seal_root()).encrypt(plain.encode()).decode())


def unseal(purpose: str, enc: str, *, warn: bool = True) -> str:
    """The plaintext of a stored value, or '' for '' and for a value no sealing root opens
    (a rotated root without its previous one makes the credential unusable, not fatal).
    While the key manager has not unwrapped a configured sealing root, a value the previous
    root does not open may be under it: SealingUnavailable. `warn=False` leaves the warning
    to a caller that reports it once."""
    if not enc:
        return ""
    try:
        return str(_opener(purpose, (s for _, s in _roots())).decrypt(enc.encode()).decode())
    except Exception:  # noqa: BLE001 — a value no root opens is unusable, not fatal
        if sealing_state() == "unavailable":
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
    """Whether `enc` is sealed under the sealing root, which a reseal leaves as it is: a
    reseal that scanned such a value neither locks its row nor reads it again."""
    return bool(enc) and _signed_by(purpose, _seal_root(), enc)


def sealed_from(purpose: str, enc: str, root: str) -> str | None:
    """`enc`, sealed under another deployment's sealing root `root`, sealed again under this
    one's: what an absorb writes for a value it brings (`server/cli/instance_absorb.py`).
    None when `root` does not open it."""
    from cryptography.fernet import InvalidToken

    try:
        plain = _fernet(purpose, root).decrypt(enc.encode())
    except InvalidToken:
        return None
    return str(_fernet(purpose, _seal_root()).encrypt(plain).decode())


def resealed(purpose: str, enc: str) -> str | None:
    """`enc` sealed again under the sealing root when the previous root opens it; None when
    it is under the sealing root already, or under neither (nothing to rewrite). The
    token's time is kept."""
    from cryptography.fernet import InvalidToken, MultiFernet

    if not enc:
        return None
    target = _seal_root()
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
