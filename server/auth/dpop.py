"""Sender-constrained tokens (RFC 9449, DPoP): a bot's token bound to the key it signs its
proofs with.

A bot that sends a `DPoP` proof to /oauth/token, while `auth_sender_constrained_tokens` is
on and every live process checks bound tokens (`SENDER_CONSTRAINED_MIGRATION`), gets a token
whose `cnf.jkt` claim is the proof key's thumbprint, answered as `token_type: DPoP`. Such a
token is served only with `Authorization: DPoP <token>` and one fresh proof of that key for
the request (`enforce`), on every transport and whatever the setting says later: the
setting only decides whether new tokens are bound.

A proof names the request's method and URL (`htu`, compared without its query and fragment
against the URL this host's metadata advertises and this host's own origin), was made
within `PROOF_WINDOW_S`, and on a resource request carries the hash of the token it is sent
with (`ath`). No nonce is asked for and no proof `jti` is remembered: a store every replica
shares would cost a write per request, and one per process guards nothing. A captured proof
can therefore be replayed within the window, for the same method, URL and token.

`server.transport.proof_context` binds each HTTP request's `ProofRequest`; outside one,
`current_request()` is None and a bound token is refused.
"""

from __future__ import annotations

import base64
import contextvars
import hashlib
import hmac
import json
import time
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

import jwt
from starlette.requests import Request

from server.auth.jwt import AuthorizationClaims, TokenError
from server.auth.keyring import MIN_RSA_BITS
from server.settings import settings

if TYPE_CHECKING:
    from starlette.types import Scope

# schemas/migrations/337_sender_constrained_gate.sql: tokens are bound only once every live
# process runs it, since an older one ignores `cnf` and would serve a bound token as bearer.
SENDER_CONSTRAINED_MIGRATION: Final = 337
ALGORITHMS: Final = ("ES256", "EdDSA", "RS256", "PS256")
# RFC 9449 section 11.1: a proof is accepted for a limited time after it was made.
PROOF_WINDOW_S: Final = 60  # not a setting: the replay bound the docs state
MAX_PROOF_BYTES: Final = 8192  # not a setting: a proof with an RSA key of 4096 bits fits
# The key is the caller's, checked before the caller is known, and an RSA verification costs
# an exponentiation as long as the key's exponent: a larger modulus or exponent would make
# each refused proof as costly as the caller likes.
MAX_RSA_BITS: Final = 4096  # not a setting: a bound on what one check may cost
_MAX_RSA_EXPONENT_BITS: Final = 32  # not a setting: 65537 takes 17; a bound on cost
# The refusal reasons of a bound token, whose 401 names the DPoP scheme as its challenge.
PROOF_REASONS: Final = frozenset({"dpop_proof_required", "dpop_proof_invalid"})
CHALLENGE: Final = f'DPoP error="invalid_token", algs="{" ".join(ALGORITHMS)}"'

# The members an RFC 7638 thumbprint hashes, per key type.
_THUMBPRINT_MEMBERS: Final = {
    "EC": ("crv", "kty", "x", "y"),
    "RSA": ("e", "kty", "n"),
    "OKP": ("crv", "kty", "x"),
}
# The key type and curve each proof algorithm takes; RSA keys are held to MIN_RSA_BITS to
# MAX_RSA_BITS.
_KEY_SHAPE: Final = {
    "ES256": ("EC", "P-256"),
    "EdDSA": ("OKP", "Ed25519"),
    "RS256": ("RSA", None),
    "PS256": ("RSA", None),
}
# A JWK member only a private or symmetric key holds.
_SECRET_MEMBERS: Final = frozenset({"d", "p", "q", "dp", "dq", "qi", "oth", "k"})
_DEFAULT_PORTS: Final = {"http": 80, "https": 443}


class ProofError(Exception):
    """A proof that fails one of RFC 9449's checks; the message names the check."""


def thumbprint(jwk: Mapping[str, Any]) -> str:
    """The RFC 7638 SHA-256 thumbprint of a public key, base64url without padding: its
    required members as JSON with sorted keys and no whitespace."""
    members = _THUMBPRINT_MEMBERS[jwk["kty"]]
    canonical = json.dumps({m: jwk[m] for m in members}, separators=(",", ":"), sort_keys=True)
    return _b64url(hashlib.sha256(canonical.encode()).digest())


def ath_of(access_token: str) -> str:
    """The `ath` a proof sent with `access_token` carries: the SHA-256 of the token as
    sent (ASCII, as every JWT is), base64url."""
    return _b64url(hashlib.sha256(access_token.encode()).digest())


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def normalized_url(url: str) -> str | None:
    """`url` as a proof's `htu` is compared: scheme and host in lower case, the default
    port dropped, no user, query or fragment; None for one that is not an http(s) URL."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme, host = parts.scheme.lower(), parts.hostname
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    if ":" in host:  # an IPv6 address, which urlsplit gives without its brackets
        host = f"[{host}]"
    netloc = host if port in (None, _DEFAULT_PORTS[scheme]) else f"{host}:{port}"
    return f"{scheme}://{netloc}{parts.path or '/'}"


def verify_proof(
    proof: str, *, method: str, targets: Collection[str], access_token: str | None, now: float
) -> str:
    """The thumbprint of the key that signed `proof`, a DPoP proof for a `method` request
    to one of `targets` (URLs as `normalized_url` writes them), made at `now` or within
    PROOF_WINDOW_S before it (both with `jwt_leeway_seconds`), and, with `access_token`,
    sent with that token. ProofError naming the check it fails otherwise."""
    if len(proof) > MAX_PROOF_BYTES:
        raise ProofError(f"a proof is at most {MAX_PROOF_BYTES} bytes")
    try:
        header = jwt.get_unverified_header(proof)
    except jwt.PyJWTError:
        raise ProofError("the proof is not a JWT") from None
    if header.get("typ") != "dpop+jwt":
        raise ProofError("the proof's typ is not dpop+jwt")
    alg = header.get("alg")
    if alg not in _KEY_SHAPE:
        raise ProofError(f"the proof's alg is not one of {', '.join(ALGORITHMS)}")
    jwk = header.get("jwk")
    if not isinstance(jwk, dict) or _SECRET_MEMBERS & set(jwk):
        raise ProofError("the proof's jwk is not a public key")
    key = _public_key(jwk, alg)
    try:
        claims = jwt.decode(
            proof,
            key,
            algorithms=[alg],
            options={
                "verify_exp": False,
                "verify_nbf": False,
                "verify_iat": False,
                "verify_aud": False,
                "verify_iss": False,
            },
        )
    except jwt.InvalidSignatureError:
        raise ProofError("the proof's signature does not verify with its jwk") from None
    except jwt.PyJWTError:
        raise ProofError("the proof is not a signed JWT") from None
    _check_claims(claims, method=method, targets=targets, access_token=access_token, now=now)
    return thumbprint(jwk)


def _public_key(jwk: dict[str, Any], alg: str) -> Any:
    """The public key a proof's `jwk` header holds, of the type and size `alg` takes."""
    kty, curve = _KEY_SHAPE[alg]
    if jwk.get("kty") != kty or (curve is not None and jwk.get("crv") != curve):
        raise ProofError(f"the proof's jwk is not a {curve or kty} key, as {alg} takes")
    try:
        key = jwt.PyJWK(jwk, algorithm=alg).key
    except (jwt.PyJWTError, ValueError, TypeError, KeyError):
        raise ProofError("the proof's jwk is not a usable key") from None
    if kty == "RSA":
        if not MIN_RSA_BITS <= key.key_size <= MAX_RSA_BITS:
            raise ProofError(f"the proof's RSA key is not of {MIN_RSA_BITS} to {MAX_RSA_BITS} bits")
        if key.public_numbers().e.bit_length() > _MAX_RSA_EXPONENT_BITS:
            raise ProofError(
                f"the proof's RSA exponent is longer than {_MAX_RSA_EXPONENT_BITS} bits"
            )
    return key


def _check_claims(
    claims: Mapping[str, Any],
    *,
    method: str,
    targets: Collection[str],
    access_token: str | None,
    now: float,
) -> None:
    jti, htm, htu, iat = (claims.get(c) for c in ("jti", "htm", "htu", "iat"))
    if not isinstance(jti, str) or not 0 < len(jti) <= 256:
        raise ProofError("the proof's jti is not 1 to 256 characters")
    if not isinstance(htm, str) or not isinstance(htu, str):
        raise ProofError("the proof names no htm or htu")
    if isinstance(iat, bool) or not isinstance(iat, int | float):
        raise ProofError("the proof's iat is not a number")
    if htm != method:
        raise ProofError(f"the proof is for {htm!r}, not {method!r}")
    if normalized_url(htu) not in targets:
        raise ProofError("the proof's htu is not this request's URL")
    leeway = settings.jwt_leeway_seconds
    if not now - PROOF_WINDOW_S - leeway <= iat <= now + leeway:  # a NaN fails it too
        when = "in the future" if iat > now else f"more than {PROOF_WINDOW_S} seconds ago"
        raise ProofError(f"the proof was made {when}")
    if access_token is not None:
        ath = claims.get("ath")
        if not isinstance(ath, str) or not hmac.compare_digest(ath, ath_of(access_token)):
            raise ProofError("the proof's ath is not the hash of the token it is sent with")


# ---- the request -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProofRequest:
    """What an HTTP request offers to prove a bound token: its method, its scope (the host
    and scheme its URL is told by), its `Authorization` scheme in lower case ("" without
    one) and its `DPoP` headers. `proven` keeps, by token, the key thumbprint its proof was
    verified to: the tenancy gate and the route each authenticate the token, and the proof
    is checked once."""

    method: str
    scope: Scope
    scheme: str
    proofs: tuple[str, ...]
    proven: dict[str, str] = field(default_factory=dict, compare=False)


_request: contextvars.ContextVar[ProofRequest | None] = contextvars.ContextVar(
    "loom_proof_request", default=None
)


def bind_request(r: ProofRequest) -> contextvars.Token[ProofRequest | None]:
    return _request.set(r)


def unbind_request(token: contextvars.Token[ProofRequest | None]) -> None:
    _request.reset(token)


def current_request() -> ProofRequest | None:
    return _request.get()


def targets(request: Request) -> frozenset[str]:
    """The URLs a proof for `request` may name: its path at the origin this host's metadata
    advertises (`oauth.issuer`) and at this host's own origin (`public_url.own_origin`), so a
    client reaching Loom by an internal URL signs the public one. The path is the one the
    client sent (`raw_path`), still percent-encoded as the client signs it."""
    from server.auth.oauth import issuer
    from server.auth.public_url import own_origin

    raw = request.scope.get("raw_path")
    path = raw.decode("latin-1") if raw else request.url.path
    found = (normalized_url(base + path) for base in (issuer(request), own_origin(request)))
    return frozenset(url for url in found if url)


async def binding_open() -> bool:
    """Whether the token endpoint binds new tokens: the setting on, and every live process
    checks bound tokens (a fleet that cannot be read is not)."""
    if settings.auth_sender_constrained_tokens != "on":
        return False
    from server.auth import machines

    return await machines.fleet_at_cached(SENDER_CONSTRAINED_MIGRATION)


async def token_endpoint_key(request: Request) -> str:
    """The key a token from /oauth/token is bound to: the thumbprint of the request's valid
    proof, or '' when it sends none or binding is not open (the header is then ignored).
    ProofError for two proofs or one that fails."""
    proofs = request.headers.getlist("dpop")
    if not proofs or not await binding_open():
        return ""
    if len(proofs) != 1:
        raise ProofError("send one DPoP proof")
    return verify_proof(
        proofs[0],
        method=request.method,
        targets=targets(request),
        access_token=None,
        now=time.time(),
    )


def enforce(auth: AuthorizationClaims, token: str) -> None:
    """Refuse a bound token without `Authorization: DPoP` and one valid proof of its key for
    this request (`dpop_proof_required`, `dpop_proof_invalid`), and an unbound one sent
    under the DPoP scheme. Outside an HTTP request a bound token is refused."""
    r = current_request()
    if not auth.bound_key:
        if r is not None and r.scheme == "dpop":
            raise TokenError(
                "this token is not bound to a proof key: send it as `Bearer`",
                reason="dpop_proof_invalid",
            )
        return
    if r is None or r.scheme != "dpop" or not r.proofs:
        raise TokenError(
            "this token is bound to a proof key: send `Authorization: DPoP <token>` and a DPoP "
            "proof",
            reason="dpop_proof_required",
        )
    if len(r.proofs) != 1:
        raise TokenError("send one DPoP proof", reason="dpop_proof_invalid")
    key = r.proven.get(token)
    if key is None:
        try:
            key = verify_proof(
                r.proofs[0],
                method=r.method,
                targets=targets(Request(r.scope)),
                access_token=token,
                now=time.time(),
            )
        except ProofError as e:
            raise TokenError(f"the DPoP proof was refused: {e}", reason="dpop_proof_invalid") from e
        r.proven[token] = key
    if not hmac.compare_digest(key, auth.bound_key):
        raise TokenError(
            "the DPoP proof is signed by another key than the token's", reason="dpop_proof_invalid"
        )
