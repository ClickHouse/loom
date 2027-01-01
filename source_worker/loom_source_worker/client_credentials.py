"""OAuth client credentials a profile's upstream is read with, minted inside the worker
(RFC 6749 section 4.4): with a client secret read from a file, or with a JWT assertion
signed by a private key read from a file (`private_key_jwt`, RFC 7523). A GitHub App's
installation token is minted the same way (`github_app`): its assertion, signed by the
app's private key, is the bearer token of the request to the installation's token URL,
and a grant that could write is refused.

The profile's `credential` block names files and identifiers only, never a secret, so the
profile's digest, which is printed and stored, holds none. Both files are read again at
each mint, so a rotated one is used from the next mint on with no restart.

A token lives only in its `TokenSource`, in this process's memory, and is minted again
`REFRESH_MARGIN_S` before it expires, or a fifth of its life before then when that is
shorter. While a token is held that outlives half the call's time left, a mint has that
half, and one the token endpoint fails for now (a rate limit, an outage, a timeout)
leaves that token in use, the next mint tried halfway to its expiry; a token that expires
sooner leaves the mint the whole call. One mint runs at a time, so concurrent turns share
it. The token endpoint is an https URL asked as any origin is (`upstream_http`): its name
is resolved at each mint to a public address, no redirect is followed, and its answer is
read to a bound. A refusal carries a code alone: no answer body, form field or token
reaches an error, a log line or the server.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Final, Literal

import httpx
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from ._mcp_transport import resolve_public_address
from ._startup import read_file
from ._syntax import basic_authorization, https_origin, visible_ascii
from .sync_types import ReaderError
from .upstream_http import Answer, PinnedOrigin, Resolver, is_path, loop_time

# The bytes of a client secret file and of a private key file read at most.
SECRET_FILE_MAX: Final = 8_192
KEY_FILE_MAX: Final = 65_536
# The bytes of a token endpoint's answer read at most.
TOKEN_BODY_MAX: Final = 65_536
# not a setting: a token is minted again this long before it expires, or at a fifth of
# a shorter life, so no request goes out with one about to lapse.
REFRESH_MARGIN_S: Final = 300
# not a setting: the life of a token whose answer names none.
DEFAULT_LIFETIME_S: Final = 300
# not a setting: the life of a signed client assertion, the token endpoint's to check.
ASSERTION_LIFETIME_S: Final = 300
_ASSERTION_TYPE: Final = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
# The answers that end a mint by their status, besides a wait asked for.
_REFUSED: Final = frozenset({400, 401})
# The codes of a mint that failed for now, which leave a token that has not expired in use.
_FOR_NOW: Final = frozenset({"rate_limited", "upstream_unavailable", "timeout"})
# The digits of a life a token endpoint writes as a decimal string, at most.
_LIFE_DIGITS: Final = 10
_JSON: Final = frozenset({"application/json"})
# not a setting: the life of a GitHub App's assertion, stamped a minute early for a clock
# that runs ahead; GitHub takes one that lives at most ten minutes.
APP_ASSERTION_LIFETIME_S: Final = 540
# The answers of an installation's token URL that refuse the app or its installation: an
# assertion it does not take (401), a suspended installation (403) and one that is gone
# or another app's (404).
_APP_REFUSED: Final = frozenset({401, 403, 404})
# The path of an installation's token URL, after the API's own prefix.
_APP_TOKEN_PATH: Final = re.compile(
    r"(?:/[^/?]+)*/app/installations/[1-9][0-9]{0,18}/access_tokens"
)
_APP_JSON: Final = "application/vnd.github+json"


def _absolute(path: str) -> str:
    if not Path(path).is_absolute():
        raise ValueError("a credential file is an absolute path")
    return path


def _token_url(url: str) -> str:
    if _split_url(url) is None:
        raise ValueError("token_url is an https URL with a host and a path, and no user name")
    return url


_File = Annotated[str, Field(min_length=1, max_length=4096), AfterValidator(_absolute)]


class ClientCredentials(BaseModel):
    """A profile's `credential` block: how the worker mints the token its upstream takes.
    It names files and identifiers only; a key named after a secret is refused, as any
    key the block does not name."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    kind: Literal["client_secret", "private_key_jwt", "github_app"]
    # The URL a mint is sent to: for `github_app`, the installation's token URL.
    token_url: Annotated[str, Field(max_length=2048), AfterValidator(_token_url)]
    # The client's id; for `github_app`, the app's client id or app id, the assertion's
    # issuer.
    client_id: str = Field(min_length=1, max_length=256)
    # The file that holds the client secret: `client_secret` only.
    secret_file: _File | None = None
    # The PEM file that holds the private key the assertion is signed with:
    # `private_key_jwt` and `github_app` only.
    key_file: _File | None = None
    key_id: str = Field("", max_length=128)
    alg: Literal["RS256", "ES256", "EdDSA"] = "RS256"
    scope: str = Field("", max_length=1024)
    # The assertion's audience; '' for the token URL.
    audience: str = Field("", max_length=2048)

    @model_validator(mode="after")
    def _kind_keys(self) -> ClientCredentials:
        secret = self.kind == "client_secret"
        if (self.secret_file is not None) != secret or (self.key_file is not None) == secret:
            raise ValueError(
                "a client_secret block names its secret_file, a private_key_jwt or "
                "github_app block its key_file, and neither names the other"
            )
        signs = self.key_id or self.audience or "alg" in self.model_fields_set
        if signs and self.kind != "private_key_jwt":
            raise ValueError(
                "key_id, alg and audience sign a client assertion: private_key_jwt only"
            )
        if self.kind == "github_app":
            split = _split_url(self.token_url)
            if split is None or not _APP_TOKEN_PATH.fullmatch(split[1]):
                raise ValueError(
                    "a github_app block's token_url ends /app/installations/<id>/access_tokens"
                )
            if self.scope:
                raise ValueError("a github_app block asks for no scope")
        return self


def _split_url(url: str) -> tuple[str, str] | None:
    """The origin and the path with its query of an https URL with a host and no user
    name or fragment; None for any other."""
    if not visible_ascii(url, 2048) or "#" in url or "\\" in url:
        return None
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return None
    origin = str(parsed.copy_with(raw_path=b"/")).removesuffix("/")
    path = parsed.raw_path.decode("ascii")
    if parsed.userinfo or not https_origin(origin) or not is_path(path):
        return None
    return origin, path


def _secret(path: str, maximum: int) -> bytes:
    """A credential file's bytes; `reconnect_required` for one that cannot be read, which
    a person fixes."""
    try:
        return read_file(Path(path), maximum, secret=True)
    except OSError:
        raise ReaderError("reconnect_required") from None


class TokenSource:
    """The bearer token of one profile's client credentials, for every turn of this
    process. `transport` and `resolve` are what a mint's one request is sent with and
    the token endpoint's name resolved with; `now` is the clock a token's life is
    measured on, and `wall` the time an assertion is stamped with."""

    def __init__(
        self,
        credentials: ClientCredentials,
        *,
        transport: httpx.AsyncBaseTransport,
        resolve: Resolver = resolve_public_address,
        now: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        split = _split_url(credentials.token_url)
        assert split is not None  # checked by the model
        self._credentials = credentials
        self._origin, self._path = split
        self._transport, self._resolve = transport, resolve
        self._now, self._wall = now, wall
        self._token = ""
        self._refresh_at = self._expires_at = 0.0
        self._one = asyncio.Lock()

    async def __call__(self, deadline: float, refused: str = "", /) -> str:
        """The token for a call that ends by `deadline`: the one held until its refresh
        time, else a new one. A `refused` token that is the one held is dropped first. A
        caller queued behind another's mint waits until its own deadline, then ends
        `timeout`."""
        try:
            async with asyncio.timeout_at(deadline), self._one:
                if refused and refused == self._token:
                    self._token = ""
                if not self._token or self._now() >= self._refresh_at:
                    await self._refresh(deadline)
                return self._token
        except TimeoutError:
            raise ReaderError("timeout") from None

    async def _refresh(self, deadline: float) -> None:
        """Mint a token. While the token held outlives half the time to `deadline`, the
        mint ends at that half; one that fails for now (`_FOR_NOW`, a timeout at that half
        included) keeps a token that has not expired, the next mint tried halfway to its
        expiry: the refresh margin is there so that a short outage of the token endpoint
        costs no turn, and one that does not answer leaves the call the other half. A
        token that expires before the half leaves the mint the whole call: a mint cut at
        the half would fail after the token expired, with no token left to keep."""
        held = bool(self._token) and self._now() < self._expires_at
        half = (deadline - loop_time()) / 2
        if held and self._expires_at - self._now() > half:
            deadline -= half
        try:
            await self._mint(deadline)
        except ReaderError as e:
            now = self._now()
            if not held or e.code not in _FOR_NOW or now >= self._expires_at:
                raise
            self._refresh_at = now + (self._expires_at - now) / 2

    def _form(self) -> tuple[dict[str, str] | None, dict[str, str]]:
        """The token request's form fields and headers, with the secret or the signed
        assertion read from its file now. A GitHub App's request sends no form: its
        assertion is the request's bearer token."""
        credentials = self._credentials
        if credentials.kind == "github_app":
            assert credentials.key_file is not None  # checked by the model
            assertion = self._assertion(_secret(credentials.key_file, KEY_FILE_MAX))
            return None, {"accept": _APP_JSON, "authorization": f"Bearer {assertion}"}
        form = {"grant_type": "client_credentials"}
        if credentials.scope:
            form["scope"] = credentials.scope
        headers = {"accept": "application/json"}
        if credentials.secret_file is not None:
            raw = _secret(credentials.secret_file, SECRET_FILE_MAX)
            try:
                secret = raw.decode("utf-8").strip()
            except UnicodeDecodeError:
                raise ReaderError("reconnect_required") from None
            if not secret:
                raise ReaderError("reconnect_required")
            headers["authorization"] = basic_authorization(credentials.client_id, secret)
            return form, headers
        assert credentials.key_file is not None  # checked by the model
        form |= {
            "client_id": credentials.client_id,
            "client_assertion_type": _ASSERTION_TYPE,
            "client_assertion": self._assertion(_secret(credentials.key_file, KEY_FILE_MAX)),
        }
        return form, headers

    def _assertion(self, pem: bytes) -> str:
        """The client's signed assertion (RFC 7523 section 3), valid for
        ASSERTION_LIFETIME_S, or a GitHub App's, valid for APP_ASSERTION_LIFETIME_S;
        `reconnect_required` for a key that cannot sign it."""
        credentials = self._credentials
        issued = int(self._wall())
        claims: dict[str, Any]
        if credentials.kind == "github_app":
            claims = {
                "iss": credentials.client_id,
                "iat": issued - 60,
                "exp": issued + APP_ASSERTION_LIFETIME_S,
            }
        else:
            claims = {
                "iss": credentials.client_id,
                "sub": credentials.client_id,
                "aud": credentials.audience or credentials.token_url,
                "jti": uuid.uuid4().hex,
                "iat": issued,
                "exp": issued + ASSERTION_LIFETIME_S,
            }
        headers = {"kid": credentials.key_id} if credentials.key_id else None
        try:
            key = load_pem_private_key(pem, None)
            return jwt.encode(claims, key, algorithm=credentials.alg, headers=headers)  # type: ignore[arg-type]
        except (ValueError, TypeError, UnsupportedAlgorithm, jwt.PyJWTError):
            raise ReaderError("reconnect_required") from None

    async def _mint(self, deadline: float) -> None:
        """Mint a token and hold it until its refresh time. A GitHub App's token URL
        answers its grant with a 201."""
        form, headers = self._form()
        app = self._credentials.kind == "github_app"
        started = self._now()
        origin = PinnedOrigin(self._origin, self._transport, self._resolve, asyncio.sleep)
        answer = await origin.request(
            "POST",
            self._path,
            limit=TOKEN_BODY_MAX,
            deadline=deadline,
            headers=headers,
            form=form,
            media_types=_JSON,
            every_status=app,
        )
        # The token endpoint's own limits are not the upstream's budget: a wait it asks
        # for ends the turn, and the source's back-off decides the next.
        if _asks_wait(answer, app):
            raise ReaderError("rate_limited")
        if answer.status in (_APP_REFUSED if app else _REFUSED):
            raise ReaderError("reconnect_required")
        if answer.status >= 500:
            raise ReaderError("upstream_unavailable")
        if answer.status != (201 if app else 200) or answer.cut:
            raise ReaderError("protocol")
        token, life = (
            _installation_grant(answer.body, self._wall()) if app else _granted(answer.body)
        )
        self._token = token
        self._expires_at = started + life
        self._refresh_at = self._expires_at - min(REFRESH_MARGIN_S, life / 5)


def _asks_wait(answer: Answer, app: bool) -> bool:
    """Whether a token endpoint's answer asks for a wait. GitHub answers a rate limit
    with a 403 as well, one that names a wait or no request left."""
    if answer.status == 429 or (answer.status == 503 and "retry-after" in answer.headers):
        return True
    headers = answer.headers
    return (
        app
        and answer.status == 403
        and ("retry-after" in headers or headers.get("x-ratelimit-remaining") == "0")
    )


def _answer_object(body: bytes) -> dict[str, Any]:
    """A token endpoint's answer as a JSON object; `protocol` for one that is none."""
    try:
        answer = json.loads(body)
    except (ValueError, RecursionError):
        raise ReaderError("protocol") from None
    if not isinstance(answer, dict):
        raise ReaderError("protocol")
    return answer


def _granted(body: bytes) -> tuple[str, int]:
    """The bearer token and its life in seconds a token endpoint's answer grants, a life
    written as a JSON integer or, as some endpoints write it, as a decimal string;
    `protocol` for an answer that grants none."""
    answer = _answer_object(body)
    token, kind, life = (answer.get(k) for k in ("access_token", "token_type", "expires_in"))
    if not isinstance(token, str) or not visible_ascii(token, 8192):
        raise ReaderError("protocol")
    if not isinstance(kind, str) or kind.lower() != "bearer":
        raise ReaderError("protocol")
    if life is None:
        return token, DEFAULT_LIFETIME_S
    if isinstance(life, str) and life.isascii() and life.isdigit() and len(life) <= _LIFE_DIGITS:
        life = int(life)
    if type(life) is not int or life <= 0:
        raise ReaderError("protocol")
    return token, life


def _installation_grant(body: bytes, now: float) -> tuple[str, int]:
    """The token a GitHub App installation's answer grants and its life in seconds from
    `now`, a wall-clock time, to its `expires_at`. `protocol` for an answer that grants
    none, and `reconnect_required` for a grant whose `permissions` hold any level but
    `read`: a reader holds no token that could write, and the app's owner narrows its
    permissions."""
    answer = _answer_object(body)
    token, expires, permissions = (answer.get(k) for k in ("token", "expires_at", "permissions"))
    if not isinstance(token, str) or not visible_ascii(token, 8192):
        raise ReaderError("protocol")
    if not isinstance(permissions, dict):
        raise ReaderError("protocol")
    if any(level != "read" for level in permissions.values()):
        raise ReaderError("reconnect_required")
    if not isinstance(expires, str) or not visible_ascii(expires, 64):
        raise ReaderError("protocol")
    try:
        at = datetime.fromisoformat(expires)
    except ValueError:
        raise ReaderError("protocol") from None
    life = int(at.timestamp() - now) if at.tzinfo is not None else 0
    if life <= 0:
        raise ReaderError("protocol")
    return token, life
