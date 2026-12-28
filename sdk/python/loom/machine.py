"""Tokens for a bot or a CI job registered with `loom bot create`: no `loom
login` and no long-lived secret. With LOOM_CLIENT_ID set, the SDK proves
either

- a key: it signs a short client assertion (private_key_jwt; needs
  `pip install clickhouse-loom[machine]`). The key is a PEM file
  (LOOM_CLIENT_KEY_FILE), the PEM itself (LOOM_CLIENT_KEY, as a secret
  manager injects it), or an AWS Secrets Manager secret holding it
  (LOOM_CLIENT_KEY_SECRET, an id or ARN; needs `clickhouse-loom[aws]`), read
  again for each token so a rotated key is picked up; or
- its CI job's own OIDC token: LOOM_WORKLOAD_TOKEN or LOOM_WORKLOAD_TOKEN_FILE,
  or asked of the CI platform when it offers one on request
  (ACTIONS_ID_TOKEN_REQUEST_URL), for LOOM_WORKLOAD_AUDIENCE,

and gets a token of an hour (less when the bot's maximum is shorter) from
/oauth/token, renewed before it runs out and kept in memory only.

With `dpop=True` (or LOOM_DPOP=1) the bot also proves a key of its own, new for each
process (`loom.dpop`), at /oauth/token. A server that binds tokens to it answers
`token_type: DPoP`; every request then sends `Authorization: DPoP <token>` and a fresh
proof, signed for the URL the server's metadata names (its `issuer` origin), so a bot
reaching it by another URL still signs the one the server checks. A `Bearer` answer (the
server binds no token) is sent as a bearer token.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Generator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from loom._address import not_sendable, sendable
from loom.credentials import _bearer, _handed_to, _origin
from loom.dpop import ProofKey
from loom.errors import (
    AuthInvalid,
    BackendUnavailable,
    LoomError,
    _busy,
    _set_sdk_class,
    delegation_required,
)

ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
# The header `typ` of a person assertion, which names the person a bot asks to read as.
PERSON_ASSERTION_TYP = "loom-person+jwt"
_RENEW_BEFORE_S = 300
_KEY_SOURCES = ("LOOM_CLIENT_KEY_FILE", "LOOM_CLIENT_KEY", "LOOM_CLIENT_KEY_SECRET")


def machine_login(server: str) -> MachineLogin | None:
    """The bot login the environment describes, or None."""
    client_id = os.environ.get("LOOM_CLIENT_ID", "").strip()
    if not client_id:
        return None
    given = [name for name in _KEY_SOURCES if os.environ.get(name, "").strip()]
    if len(given) > 1:
        raise AuthInvalid(f"bot {client_id!r}: set one of {', '.join(given)}, not several")
    return MachineLogin(
        server,
        client_id,
        key_source=(given[0], os.environ[given[0]].strip()) if given else None,
        audience=os.environ.get("LOOM_WORKLOAD_AUDIENCE", ""),
        dpop=os.environ.get("LOOM_DPOP", "").strip().lower() in ("1", "on", "true", "yes"),
    )


class MachineLogin(httpx.Auth):
    """httpx auth that sends the bot's token (an hour, or the bot's shorter maximum),
    getting a new one `renew_before_s` seconds before it expires (at most halfway
    through its life) and once more when the server answers 401.
    `dpop`: prove a key of this process's own, so a server that binds tokens binds this
    one to it (the module docstring). Refused when built, with an `input` `LoomError`, for
    a `server` no request goes to (`loom._address.sendable`): its token request and
    metadata read go to that address."""

    def __init__(
        self,
        server: str,
        client_id: str,
        *,
        key_file: str = "",
        key_source: tuple[str, str] | None = None,
        audience: str = "",
        dpop: bool = False,
        renew_before_s: int = _RENEW_BEFORE_S,
    ) -> None:
        self.server: str = server.rstrip("/")
        if not sendable(self.server):
            refused = LoomError(not_sendable("MachineLogin: server", self.server))
            _set_sdk_class(refused, "input", False)
            raise refused
        self.profile = client_id  # how the transport names the credential
        # (env var, value): where the key comes from; key_file is the file one.
        self._key_source = key_source or (("LOOM_CLIENT_KEY_FILE", key_file) if key_file else None)
        self._audience = audience
        self._renew_before_s = renew_before_s
        self._token, self._expires_at, self._renew_at, self._token_endpoint = "", 0.0, 0.0, ""
        # The proof key, the origin the server's metadata names, and whether the token in
        # hand, and the one it replaced (a request may still be sending it), are bound to the
        # key: a request signs as its own token was issued, whatever a renewal got since.
        self._proof_key = ProofKey.generate() if dpop else None
        self._proof_origin = ""
        self._bound: dict[str, bool] = {}
        self._lock = threading.Lock()

    def current_token(self) -> str:
        """The token in hand, got first if there is none: what the CLI reads
        the bot's org and namespaces from before its first request."""
        return self._token or self.token()

    def token(self, refused: str = "") -> str:
        with self._lock:
            if not self._token or self._token == refused or time.time() > self._renew_at:
                try:
                    token, self._expires_at, bound = self._fetch()
                    self._bound = {self._token: self._bound.get(self._token, False), token: bound}
                    self._token = token
                    # `renew_before_s` before it runs out, or halfway for a token
                    # a short-lived CI proof capped.
                    life = self._expires_at - time.time()
                    self._renew_at = self._expires_at - min(self._renew_before_s, life / 2)
                except (LoomError, httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
                    # The CI token ran out, Loom is unreachable or busy, a key
                    # file is mid-rotation, an answer is malformed: the token in
                    # hand is good until it runs out, and the next try waits a bit.
                    if self._token == refused or time.time() >= self._expires_at:
                        raise
                    self._renew_at = min(self._expires_at, time.time() + 30)
            return self._token

    def client_assertion(self) -> str:
        """A fresh proof of the bot's key for the token endpoint, which a delegation
        exchange and a code redemption send; AuthInvalid for a bot with no key."""
        if not self._key_source:
            raise AuthInvalid(f"bot {self.profile!r}: reading as a person needs the bot's key")
        source, value = self._key_source
        return self._assertion(self._audience_of_assertion(), _key_pem(source, value), source)

    def person_assertion(self, email: str) -> str:
        """A fresh person assertion for the token endpoint: the bot's own signed statement
        (header `typ` `loom-person+jwt`) that it asks to read as the person `email` names,
        which an exchange under an org admin's group consent sends as its subject token;
        AuthInvalid for a bot with no key."""
        if not self._key_source:
            raise AuthInvalid(f"bot {self.profile!r}: reading as a person needs the bot's key")
        source, value = self._key_source
        return self._assertion(
            self._audience_of_assertion(),
            _key_pem(source, value),
            source,
            sub=email,
            typ=PERSON_ASSERTION_TYP,
        )

    @property
    def has_key(self) -> bool:
        """Whether the bot proves a key (LOOM_CLIENT_KEY_*), not a workload token."""
        return self._key_source is not None

    def _fetch(self) -> tuple[str, float, bool]:
        endpoint = f"{self.server}/oauth/token"
        if self._key_source:
            source, value = self._key_source
            form = {
                "grant_type": "client_credentials",
                "client_id": self.profile,
                "client_assertion_type": ASSERTION_TYPE,
                "client_assertion": self._assertion(
                    self._audience_of_assertion(), _key_pem(source, value), source
                ),
            }
        else:
            form = {
                "grant_type": TOKEN_EXCHANGE,
                "client_id": self.profile,
                "subject_token": _workload_token(self._audience),
                "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
            }
        headers = {}
        if self._proof_key is not None:
            self._audience_of_assertion()  # the origin the proof is signed for
            headers["DPoP"] = self._proof_key.proof("POST", self._proof_url(endpoint))
        what = f"bot {self.profile!r}"
        body = _answer(lambda: httpx.post(endpoint, data=form, headers=headers, timeout=30.0), what)
        token, expires_in = body.get("access_token"), body.get("expires_in", 3600)
        if not isinstance(token, str) or not token:
            raise AuthInvalid(f"{what}: no access_token in the answer")
        if isinstance(expires_in, bool) or not isinstance(expires_in, int | float):
            raise AuthInvalid(f"{what}: expires_in is not a number")
        bound = str(body.get("token_type", "")).lower() == "dpop"
        if bound and self._proof_key is None:
            raise AuthInvalid(f"{what}: a DPoP token was answered to a request without a proof")
        return token, time.time() + expires_in, bound

    def _proof_url(self, url: str) -> str:
        """`url` at the origin the server's metadata names, which its proof check compares
        with; `url` itself when the metadata named none."""
        if not self._proof_origin:
            return url
        return self._proof_origin + (urlsplit(url).path or "/")

    def _audience_of_assertion(self) -> str:
        """The token endpoint the server names itself by, which a bot reaching it
        by another (internal) URL must still sign for."""
        if not self._token_endpoint:
            url = f"{self.server}/.well-known/oauth-authorization-server"
            what = f"bot {self.profile!r}: server metadata"
            r = _sent(lambda: httpx.get(url, timeout=30.0), what)
            # An org host hands sign-in to the deployment's own host, whose token endpoint
            # is the one a bot signs for; it still takes the grant itself.
            own = _handed_to(r)
            meta = {} if own else _body(r, what)
            endpoint = f"{own.rstrip('/')}/oauth/token" if own else meta.get("token_endpoint")
            if not isinstance(endpoint, str) or not endpoint:
                raise AuthInvalid(f"{what}: no token_endpoint")
            self._token_endpoint = endpoint
            # The origin this host signs its own URLs with; an org host that hands sign-in
            # elsewhere checks the URL the bot calls.
            issuer = meta.get("issuer")
            self._proof_origin = issuer.rstrip("/") if isinstance(issuer, str) else ""
        return self._token_endpoint

    def _assertion(
        self, endpoint: str, pem: bytes, source: str, *, sub: str = "", typ: str = ""
    ) -> str:
        """A JWT of the bot's key for `endpoint`, naming `sub` (the bot itself by default)
        with header `typ` when given."""
        try:
            import jwt
            from cryptography.exceptions import UnsupportedAlgorithm
            from cryptography.hazmat.primitives.asymmetric import ec, ed25519
            from cryptography.hazmat.primitives.serialization import load_pem_private_key
        except ImportError as e:
            raise AuthInvalid("a bot key needs `pip install clickhouse-loom[machine]`") from e
        if b"ENCRYPTED" in pem:
            raise AuthInvalid(f"{source}: an encrypted key is not supported")
        try:
            key = load_pem_private_key(pem, password=None)
        except (ValueError, TypeError, UnsupportedAlgorithm) as e:  # an env file's "\n"s, say
            raise AuthInvalid(f"{source}: not a PEM private key") from e
        alg = (
            "ES256"
            if isinstance(key, ec.EllipticCurvePrivateKey)
            else "EdDSA"
            if isinstance(key, ed25519.Ed25519PrivateKey)
            else "RS256"
        )
        now = int(time.time())
        claims = {
            "iss": self.profile,
            "sub": sub or self.profile,
            "aud": endpoint,
            "iat": now,
            "exp": now + 120,
            "jti": uuid.uuid4().hex,
        }
        headers = {"typ": typ} if typ else None
        return jwt.encode(claims, key, algorithm=alg, headers=headers)  # type: ignore[arg-type]

    def _request_token(self, request: httpx.Request, refused: str = "") -> str:
        if _origin(str(request.url)) != _origin(self.server):
            raise AuthInvalid(
                f"refusing to send the token of bot {self.profile!r} to {request.url.host}"
            )
        return self.token(refused)

    def authorization(self, token: str, method: str, url: str) -> dict[str, str]:
        """The headers that send `token` on a `method` request to `url`: a bearer token, or,
        bound to this login's key, the DPoP scheme and a fresh proof for that request."""
        header = _bearer(token, f"the token from bot:{self.profile}")
        if not (self._bound.get(token) and self._proof_key is not None):
            return {"Authorization": header}
        sent = header.removeprefix("Bearer ")
        proof = self._proof_key.proof(method, self._proof_url(url), sent)
        return {"Authorization": f"DPoP {sent}", "DPoP": proof}

    def _authorize(self, request: httpx.Request, token: str) -> None:
        request.headers.update(self.authorization(token, request.method, str(request.url)))

    def sync_auth_flow(
        self, request: httpx.Request
    ) -> Generator[httpx.Request, httpx.Response, None]:
        # The header takes the stripped form; a 401 hands back the token as issued.
        token = self._request_token(request)
        self._authorize(request, token)
        response = yield request
        if response.status_code == 401 and not delegation_required(response.read()):
            self._authorize(request, self._request_token(request, token))
            yield request

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        # The token request blocks; keep it off the loop.
        token = await asyncio.to_thread(self._request_token, request)
        self._authorize(request, token)
        response = yield request
        if response.status_code == 401 and not delegation_required(await response.aread()):
            token = await asyncio.to_thread(self._request_token, request, token)
            self._authorize(request, token)
            yield request


def _answer(send: Callable[[], httpx.Response], what: str) -> dict[str, Any]:
    """The JSON object `send` answers (`_sent`, `_body`)."""
    return _body(_sent(send, what), what)


def _sent(send: Callable[[], httpx.Response], what: str) -> httpx.Response:
    """`send`'s answer; an unreachable server is retryable."""
    try:
        return send()
    except httpx.RequestError as e:
        raise BackendUnavailable(f"{what}: {e}") from e


def _body(r: httpx.Response, what: str) -> dict[str, Any]:
    """The JSON object `r` holds, {} for any other body (a proxy's page). Busy or away
    (Keeper, the CI issuer) is retryable; any answer other than 200 is a refusal."""
    try:
        body = r.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if r.status_code == 429 or r.status_code >= 500:
        raise _busy(f"{what}: {r.status_code}; retry shortly", r.status_code)
    if r.status_code != 200:
        why = f"{body.get('error', r.status_code)} {body.get('error_description', '')}"
        raise AuthInvalid(f"{what}: {why.strip()}")
    return body


def _key_pem(source: str, value: str) -> bytes:
    """The bot's private key, from where LOOM_CLIENT_KEY_* says."""
    if source == "LOOM_CLIENT_KEY_FILE":
        return Path(value).read_bytes()
    if source == "LOOM_CLIENT_KEY":
        return value.encode()
    try:
        import boto3
    except ImportError as e:
        raise AuthInvalid("LOOM_CLIENT_KEY_SECRET needs `pip install clickhouse-loom[aws]`") from e
    # An ARN names its region; a bare id takes the AWS SDK's default one.
    region = value.split(":")[3] if value.startswith("arn:") else None
    try:
        secret = boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=value)
    except Exception as e:  # botocore's errors; the token in hand stays good
        raise BackendUnavailable(f"reading {value} from Secrets Manager: {e}") from e
    if "SecretString" not in secret:
        raise AuthInvalid(f"{value}: the key must be stored as text, not as binary")
    return str(secret["SecretString"]).encode()


def _workload_token(audience: str) -> str:
    """This CI job's OIDC token: given in the environment or a file (a platform
    that hands jobs one token, which must rotate it for jobs past an hour), or
    asked for anew."""
    given = os.environ.get("LOOM_WORKLOAD_TOKEN", "").strip()
    if given:
        return given
    path = os.environ.get("LOOM_WORKLOAD_TOKEN_FILE", "")
    if path:
        return Path(path).read_text().strip()
    url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
    bearer = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "").strip()
    if not (url and bearer and audience):
        raise AuthInvalid(
            "LOOM_CLIENT_ID is set but there is no key (LOOM_CLIENT_KEY_FILE, LOOM_CLIENT_KEY "
            "or LOOM_CLIENT_KEY_SECRET) or CI token "
            "(LOOM_WORKLOAD_TOKEN, LOOM_WORKLOAD_TOKEN_FILE, or a CI job with "
            "LOOM_WORKLOAD_AUDIENCE)"
        )
    # The runner's URL carries its own query (an API version): the audience joins it.
    asked = httpx.URL(url).copy_merge_params({"audience": audience})
    what = "the CI job's OIDC token"
    # Refused before the runner is asked: asking again cannot change the environment.
    headers = {"Authorization": _bearer(bearer, "ACTIONS_ID_TOKEN_REQUEST_TOKEN")}
    value = _answer(lambda: httpx.get(str(asked), headers=headers, timeout=30.0), what).get("value")
    if not isinstance(value, str) or not value:
        raise AuthInvalid(f"{what}: no value in the answer")
    return value
