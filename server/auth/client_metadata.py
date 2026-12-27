"""A public client's client ID metadata document: the JSON document at the https URL a
public client presents as its `client_id`, which names the client and its redirect URIs.
A bot registered with `public_client` and that URL (`loom bot create --public-client
--client-id-url`) holds no key: Loom reads the document when the bot is registered and
again at each authorization (`server.auth.oauth`).

`resolve` answers the document, or refuses it with a reason (`ClientMetadataRefused`):

1. The URL (`check_url`): https with a host, no user name, query or fragment, a path other
   than `/` with no dot segment, at most `URL_MAX` characters, and not the issuer's own.
   It is compared as given and never normalized: a trailing slash names another client.
2. Its host is listed in `outbound_hosts_allowlist`, whatever `outbound_hosts_mode` says.
   Off the list it is refused before any lookup, connection or request.
3. A document this process read within the lifetime it was kept for answers.
4. The host resolves, once, to public addresses only (`webhooks.pinned_target`), and the one
   GET goes to the address vetted there, with the name as `Host` and TLS server name: a
   second lookup could reach an address that was never vetted. A host the operator lists in
   `oauth_client_metadata_private_hosts` may resolve to a private address, and is reached by
   its name. No redirect is followed, the whole call, the lookup included, ends at
   `oauth_client_metadata_fetch_timeout_s`, and the answer is read uncompressed up to
   `MAX_DOCUMENT_BYTES`.
5. A 200 whose body is a JSON object naming exactly this URL as `client_id`, holding no
   client secret, authenticating at the token endpoint with `none`, and a valid document
   (`ClientMetadataDocument`): at least one redirect URI, the authorization code grant and
   the `code` response type.
6. The document is kept for its `Cache-Control` `max-age`, at least `MIN_CACHE_S` and at
   most `oauth_client_metadata_max_age_s`; `no-store`, `no-cache` or no `max-age` keeps it
   `MIN_CACHE_S`. A refusal is never kept.

The cache holds public documents only. Whether a registration stands is read from the bot's
row at each authorization, never from here.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Final, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from server.clients._http import new_client
from server.core import hosts, webhooks
from server.core.capped_body import read_capped
from server.core.errors import LoomServerError
from server.core.ttl_cache import TtlCache
from server.settings import settings
from server.settings.catalog import outbound_entries

# not a setting: the bound the client ID metadata document specification recommends
MAX_DOCUMENT_BYTES: Final = 5 * 1024
# not a setting: the shortest a document is kept, whatever its answer said
MIN_CACHE_S: Final = 60
# not a setting: a client ID URL registered under it must pass it at every authorization
URL_MAX: Final = 2048
_CACHE_MAX: Final = 256  # not a setting: the public clients one process reads at once

Refusal = Literal[
    "not_https_url",
    "own_issuer",
    "host_not_allowlisted",
    "host_not_public",
    "fetch_failed",
    "too_large",
    "not_json",
    "client_id_mismatch",
    "invalid_document",
    "not_public_client",
]
_SECRET_KEYS: Final = ("client_secret", "client_secret_expires_at")
_MAX_AGE = re.compile(r"max-age\s*=\s*\"?(\d+)\"?")


class ClientMetadataRefused(LoomServerError):
    """422 — a public client's metadata document was refused, and a registration saves
    nothing: `reason` names why and the message how to fix it. The reasons:
    `not_https_url`, `own_issuer`, `host_not_allowlisted`, `host_not_public`,
    `fetch_failed`, `too_large`, `not_json`, `client_id_mismatch`, `invalid_document` and
    `not_public_client`."""

    code = "CLIENT_METADATA_REFUSED"
    status_code = 422

    def __init__(self, reason: Refusal, message: str) -> None:
        super().__init__(message, reason=reason, field="client_id_url")
        self.reason: Refusal = reason


class ClientIdUrlTaken(LoomServerError):
    """409 — another active bot of the org registers the public client's client ID URL: the
    message names that bot, and nothing was saved. Each org registers a client once; another
    org's registration of the same URL is neither refused nor named."""

    code = "CLIENT_ID_URL_TAKEN"
    status_code = 409

    def __init__(self, holder: str) -> None:
        super().__init__(f"bot {holder} of this org already registers this client", bot=holder)


class ClientMetadataDocument(BaseModel):
    """The fields of a client ID metadata document Loom reads; any other is ignored."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    client_id: str = Field(max_length=URL_MAX)
    # Untrusted: shown escaped, cut as a dynamically registered client's name is.
    client_name: str = ""
    # As many as a dynamically registered client names, each one it may name.
    redirect_uris: tuple[str, ...]
    grant_types: tuple[str, ...] = ("authorization_code",)
    response_types: tuple[str, ...] = ("code",)
    token_endpoint_auth_method: str = "none"
    jwks: dict[str, Any] | None = None
    jwks_uri: str = Field("", max_length=URL_MAX)

    @field_validator("client_name")
    @classmethod
    def _shown_name(cls, name: str) -> str:
        from server.auth.oauth import shown_client_name

        return shown_client_name(name)

    @field_validator("redirect_uris")
    @classmethod
    def _redirects(cls, uris: tuple[str, ...]) -> tuple[str, ...]:
        from server.auth.oauth import MAX_REDIRECT_URIS, valid_redirect_uri

        if not 0 < len(uris) <= MAX_REDIRECT_URIS:
            raise ValueError(f"name 1 to {MAX_REDIRECT_URIS}")
        if not all(valid_redirect_uri(u) for u in uris):
            raise ValueError("each is absolute, with no fragment: https, loopback http or an app")
        return uris

    @model_validator(mode="after")
    def _code_flow(self) -> ClientMetadataDocument:
        if self.jwks is not None and self.jwks_uri:
            raise ValueError("jwks and jwks_uri: name one")
        if "authorization_code" not in self.grant_types:
            raise ValueError("grant_types: authorization_code is required")
        if "code" not in self.response_types:
            raise ValueError("response_types: code is required")
        return self


# What a client ID URL is, as a refusal of one that is not says it.
URL_RULE: Final = (
    "a client ID URL is https, with a host and a path, no user name, query, fragment or dot "
    f"segment, at most {URL_MAX} characters"
)
_SAID: Final[dict[Refusal, str]] = {
    "not_https_url": URL_RULE,
    "own_issuer": "a client ID URL is never this server's own issuer",
    "too_large": f"the client's metadata document is larger than {MAX_DOCUMENT_BYTES} bytes",
    "not_json": "the client's metadata document is not a JSON object",
    "client_id_mismatch": "the client's metadata document names another client_id than its URL",
    "not_public_client": (
        "the client's metadata document is not a public client's: it names a client secret or "
        "a token_endpoint_auth_method other than none"
    ),
}


def is_url_client(client_id: str) -> bool:
    """Whether `client_id` is a public client's client ID URL rather than an id Loom issued:
    an https URL (`check_url` says whether it is a valid one)."""
    return client_id.startswith("https://")


def deployment_issuer() -> str:
    """This deployment's issuer as its settings name it, '' where they name none: a client
    ID URL is never it."""
    return (settings.oauth_issuer or settings.public_base_url).strip().rstrip("/")


def check_url(url: str, *, issuer: str) -> Refusal | None:
    """Why `url` is no client ID URL, or None for one: https, a host, no user name, query or
    fragment, a path other than `/` with no `.` or `..` segment, at most `URL_MAX`
    characters, and not `issuer`. Read as given, never normalized."""
    if len(url) > URL_MAX or not url.isascii() or not url.isprintable() or " " in url:
        return "not_https_url"
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 — a port that is no number raises here
    except ValueError:
        return "not_https_url"
    segments = parts.path.split("/")[1:]
    if (
        not url.startswith("https://")
        or not parts.hostname
        or "@" in parts.netloc
        or "?" in url
        or "#" in url
        or parts.path in ("", "/")
        or any(s in (".", "..") for s in segments)
    ):
        return "not_https_url"
    if issuer and url == issuer:
        return "own_issuer"
    return None


# Kept per process for the lifetime each answer gives (`_lifetime`); the TTL here only bounds
# an entry put without one.
_documents: TtlCache[str, ClientMetadataDocument] = TtlCache(
    lambda: settings.oauth_client_metadata_max_age_s,
    name="auth.client_metadata",
    maxsize=_CACHE_MAX,
)


async def resolve(url: str, *, issuer: str) -> ClientMetadataDocument:
    """The client ID metadata document at `url`, as the module docstring says; raises
    ClientMetadataRefused with its reason. Nothing is looked up, connected or sent for a URL
    refused before the fetch."""
    if refusal := check_url(url, issuer=issuer):
        raise ClientMetadataRefused(refusal, _SAID[refusal])
    host = urlsplit(url).hostname or ""
    if not hosts.egress_listed(host, outbound_entries(settings.outbound_hosts_allowlist)):
        raise ClientMetadataRefused(
            "host_not_allowlisted",
            f"{host} is not in outbound_hosts_allowlist; add it before registering this client",
        )
    if (cached := _documents.get(url)) is not None:
        return cached
    started = time.monotonic()
    raw, cache_control = await _fetch(url, host)
    document = _document(url, raw)
    _documents.put(url, document, ttl_s=_lifetime(cache_control), started=started)
    return document


async def _fetch(url: str, host: str) -> tuple[object, str]:
    """The parsed JSON body of the one GET of `url` and its `Cache-Control`, sent to the
    address its host was vetted at, the lookup and the GET within one deadline."""
    timeout = settings.oauth_client_metadata_fetch_timeout_s
    try:
        async with asyncio.timeout(timeout):
            target, headers, extensions = await _pinned(url, host)
            async with (
                new_client(timeout=timeout, follow_redirects=False) as client,
                client.stream("GET", target, headers=headers, extensions=extensions) as response,
            ):
                status = response.status_code
                encoding = response.headers.get("content-encoding", "").strip().lower()
                cache_control = response.headers.get("cache-control", "")
                # Read only uncompressed: a compressed body would be inflated past the
                # bound's bytes before it is counted.
                readable = status == 200 and encoding in ("", "identity")
                body = await read_capped(response, MAX_DOCUMENT_BYTES) if readable else b""
    except TimeoutError:
        raise _fetch_failed(f"{host} did not answer within {timeout:g} s") from None
    except httpx.HTTPError as e:
        raise _fetch_failed(f"{host} could not be read ({type(e).__name__})") from None
    if status != 200:  # a redirect too: none is followed
        raise _fetch_failed(f"{host} answered HTTP {status}")
    if encoding not in ("", "identity"):
        raise _fetch_failed(f"{host} answered compressed")
    if body is None:
        raise ClientMetadataRefused("too_large", _SAID["too_large"])
    try:
        return json.loads(body), cache_control
    except ValueError:
        raise ClientMetadataRefused("not_json", _SAID["not_json"]) from None


async def _pinned(url: str, host: str) -> tuple[str, dict[str, str], dict[str, Any]]:
    """(request URL, headers, extensions) of the GET of `url`: to the public address its
    host resolves to, once, with the name as `Host` and TLS server name; to the name itself
    for a host the operator lists in `oauth_client_metadata_private_hosts`, which may
    resolve to a private address."""
    refusal, target, host_header, server_name = await webhooks.pinned_target(
        url,
        schemes=("https",),
        private_hosts=settings.oauth_client_metadata_private_host_set(),
    )
    if refusal:
        raise ClientMetadataRefused("host_not_public", f"{host}: {refusal}")
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    extensions: dict[str, Any] = {}
    if host_header:
        headers["Host"] = host_header
    if server_name:
        extensions["sni_hostname"] = server_name
    return target, headers, extensions


def _fetch_failed(why: str) -> ClientMetadataRefused:
    return ClientMetadataRefused(
        "fetch_failed", f"the client's metadata document could not be fetched: {why}"
    )


def _document(url: str, raw: object) -> ClientMetadataDocument:
    """The document `raw` holds for `url`, or its refusal: an object, naming `url` exactly as
    its client_id, a public client's, then valid, the failing field named and its value
    never shown."""
    if not isinstance(raw, dict):
        raise ClientMetadataRefused("not_json", _SAID["not_json"])
    if raw.get("client_id") != url:
        raise ClientMetadataRefused("client_id_mismatch", _SAID["client_id_mismatch"])
    holds_secret = any(k in raw for k in _SECRET_KEYS)
    auth_method = raw.get("token_endpoint_auth_method", "none")
    if holds_secret or auth_method != "none":
        raise ClientMetadataRefused("not_public_client", _SAID["not_public_client"])
    try:
        return ClientMetadataDocument.model_validate(raw)
    except ValidationError as e:
        first = e.errors()[0]
        field = ".".join(str(p) for p in first["loc"] if isinstance(p, str)) or "the document"
        raise ClientMetadataRefused(
            "invalid_document", f"the client's metadata document is not valid at {field}"
        ) from None


def _lifetime(cache_control: str) -> float:
    """Seconds a document is kept by its answer's `Cache-Control`: its `max-age` between
    `MIN_CACHE_S` and `oauth_client_metadata_max_age_s`; `MIN_CACHE_S` for `no-store`,
    `no-cache` or none."""
    said = cache_control.lower()
    found = _MAX_AGE.search(said)
    if found is None or "no-store" in said or "no-cache" in said:
        return MIN_CACHE_S
    # Ten digits or more is past any bound: never converted whole.
    asked = (
        int(found.group(1))
        if len(found.group(1)) < 10
        else settings.oauth_client_metadata_max_age_s
    )
    return min(max(asked, MIN_CACHE_S), settings.oauth_client_metadata_max_age_s)


def redirect_allowed(document: ClientMetadataDocument, redirect_uri: str) -> bool:
    """Whether a client may send people back to `redirect_uri`: one of the document's,
    exactly, or a loopback http one that differs from one of them only by its port, which a
    native client picks at each run (RFC 8252 7.3)."""
    if redirect_uri in document.redirect_uris:
        return True
    asked = _loopback_parts(redirect_uri)
    return asked is not None and any(_loopback_parts(u) == asked for u in document.redirect_uris)


def _loopback_parts(uri: str) -> tuple[str, str, str] | None:
    """(host, path, query) of a loopback http URI, its port aside; None for any other."""
    from server.auth.oauth import LOOPBACK_HOSTS

    try:
        parts = urlsplit(uri)
        parts.port  # noqa: B018 — a port that is no number raises here
    except ValueError:
        return None
    if parts.scheme != "http" or parts.hostname not in LOOPBACK_HOSTS or parts.username:
        return None
    return parts.hostname, parts.path, parts.query


def forget() -> None:
    """Test seam: drop every kept document."""
    _documents.clear()
