"""The grant an `obo` leg sends its upstream as its only bearer: an EdDSA JWT signed with
the registration's own Ed25519 key, alive at most `MAX_HOP_GRANT_S`, that names the org,
the person, the bot, the audience and the operation, with a new `jti` for every request.

A namespace admin's list of the registration shows the public key and the issuer, which
the upstream pins. `verify` is the check an upstream makes: that issuer, key and
audience, exactly these claims, a lifetime of 1 to `MAX_HOP_GRANT_S` seconds and an `iat`
at most `CLOCK_LEAD_S` ahead of its clock; the upstream also refuses a `jti` it accepted
before, holding each until its grant's `exp` has passed. A grant is never stored, cached
or logged, and never carries a Loom token. Pure: no I/O.
"""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Final

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field

from server.live.domain.model import LegFailure
from server.settings import settings

# The longest a grant lives.
# not a setting: the bound an upstream checks, alike on every deployment
MAX_HOP_GRANT_S: Final = 30
# A grant whose `iat` is this far ahead of the verifier's clock is still accepted; its
# expiry has no leeway.
# not a setting: the clock lead an upstream allows, equal to the source worker's
# ISSUER_CLOCK_LEAD_SECONDS
CLOCK_LEAD_S: Final = 2
# not a setting: a header's size an upstream accepts, alike on every deployment
_MAX_GRANT_BYTES: Final = 4096
_ALGORITHM: Final = "EdDSA"
_CLAIMS: Final = (
    "iss",
    "aud",
    "iat",
    "exp",
    "jti",
    "org",
    "person",
    "bot",
    "audience",
    "operation",
    "request_id",
)


class HopGrantRefused(Exception):
    """A grant the upstream must not accept."""


class HopGrantClaims(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # `issuer()`
    iss: str = Field(min_length=1, max_length=255)
    # `audience_of` the registration
    aud: str = Field(min_length=1, max_length=512)
    iat: int
    exp: int
    jti: str = Field(pattern=r"^[0-9a-f]{32}$")
    org: str = Field(min_length=1, max_length=128)
    # The person's login handle.
    person: str = Field(min_length=1, max_length=320)
    # The bot reading for the person; '' in the person's own session.
    bot: str = Field(default="", max_length=128)
    # Whom the answer reaches; '' for the person alone.
    audience: str = Field(default="", max_length=320)
    # `<source>@<spec digest>/<operation>`
    operation: str = Field(min_length=1, max_length=200)
    request_id: str = Field(min_length=1, max_length=64)


def issuer() -> str:
    """The `iss` of every grant this deployment signs: Loom's token issuer as a URN."""
    return f"urn:loom:{settings.jwt_issuer}"


def audience_of(source_id: str) -> str:
    """The `aud` of a registration's grants."""
    return f"urn:loom:live:{source_id}"


def new_key() -> tuple[str, str]:
    """A new Ed25519 key pair: (private PEM, public PEM)."""
    private = Ed25519PrivateKey.generate()
    return (
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
        public_pem(private.public_key()),
    )


def public_pem(key: Ed25519PublicKey) -> str:
    return key.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()


def private_key(pem: str) -> Ed25519PrivateKey:
    """The Ed25519 key `pem` holds; ValueError for anything else, '' included."""
    try:
        key = serialization.load_pem_private_key(pem.encode(), password=None)
    except (TypeError, ValueError, UnsupportedAlgorithm):
        raise ValueError("not an Ed25519 private key") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("not an Ed25519 private key")
    return key


def issue(claims: HopGrantClaims, *, key: Ed25519PrivateKey) -> str:
    """`claims` signed with `key`. ValueError for a lifetime outside 1 to
    `MAX_HOP_GRANT_S` seconds, or for a grant past the byte bound `verify` holds: a
    claim's bound counts characters, and the grant's JSON writes each one beyond ASCII as
    an escape of 6 or 12 bytes."""
    if not 1 <= claims.exp - claims.iat <= MAX_HOP_GRANT_S:
        raise ValueError(f"a grant lives 1 to {MAX_HOP_GRANT_S} seconds")
    signed = jwt.encode(claims.model_dump(), key, algorithm=_ALGORITHM)
    if len(signed) > _MAX_GRANT_BYTES:
        raise ValueError(f"a grant is at most {_MAX_GRANT_BYTES} bytes")
    return signed


def verify(token: str, *, key: Ed25519PublicKey, issuer: str, audience: str) -> HopGrantClaims:
    """The claims of `token` as an upstream checks them; HopGrantRefused otherwise."""
    if not token or not token.isascii() or len(token) > _MAX_GRANT_BYTES:
        raise HopGrantRefused("invalid grant")
    try:
        payload = jwt.decode(
            token,
            key,
            algorithms=[_ALGORITHM],
            issuer=issuer,
            audience=audience,
            options={"require": list(_CLAIMS), "strict_aud": True, "verify_iat": False},
        )
        claims = HopGrantClaims.model_validate_json(json.dumps(payload))
    except (jwt.PyJWTError, ValueError, TypeError, OverflowError, RecursionError):
        raise HopGrantRefused("invalid grant") from None
    if (
        not 1 <= claims.exp - claims.iat <= MAX_HOP_GRANT_S
        or claims.iat > time.time() + CLOCK_LEAD_S
    ):
        raise HopGrantRefused("invalid grant")
    return claims


@dataclass(frozen=True, slots=True)
class Signer:
    """Signs a new grant for each request one leg sends: its own `jti`, and a lifetime that
    ends with the leg's deadline, within 1 to `MAX_HOP_GRANT_S` seconds. Past the deadline
    it signs none: TimeoutError, as for a runner the broker cuts there. Claims no grant
    can carry, such as a long handle beyond ASCII, end the leg `unavailable` with no
    breaker verdict: the upstream was never asked."""

    key: Ed25519PrivateKey = field(repr=False)
    aud: str
    org: str
    person: str
    bot: str
    audience: str
    operation: str
    request_id: str
    # Monotonic: the leg's deadline.
    deadline: float

    def __call__(self) -> str:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("the leg's deadline has passed: no grant is signed")
        now = int(time.time())
        try:
            return issue(
                HopGrantClaims(
                    iss=issuer(),
                    aud=self.aud,
                    iat=now,
                    exp=now + min(MAX_HOP_GRANT_S, max(1, int(left))),
                    jti=secrets.token_hex(16),
                    org=self.org,
                    person=self.person,
                    bot=self.bot,
                    audience=self.audience,
                    operation=self.operation,
                    request_id=self.request_id,
                ),
                key=self.key,
            )
        except ValueError:
            raise LegFailure("unavailable", None, breaker=False) from None
