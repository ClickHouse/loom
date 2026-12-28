"""The objects a table profile's rows name in an S3-compatible store, read with the
worker's own credential.

A profile with `body_format: object` names the store and what may be read there in its
`objects` block: the endpoint, its region, how a bucket is addressed, the buckets with the
key prefixes of each, and the credential file. The block is inside the profile's digest,
so the administrator who approves the profile approves the endpoint, the buckets, the
prefixes and the credential's path; the credential's contents stay out of it. These rules
hold for every read, and no claim, setting or variable relaxes one:

- A row's `object_uri` is parsed into a bucket and a key, and a key with an empty, `.` or
  `..` segment, a backslash or a control character is refused. A key is read only from a
  bucket the profile lists and under one of that bucket's prefixes, checked on the parsed
  key before any request, and the request's path is built from that same key.
- Only the profile's endpoint is asked: its name, or each bucket's with `virtual`
  addressing, is resolved once a turn, every request of the turn goes to that address,
  the certificate is verified for the name, no redirect is followed and no proxy setting
  is read. The address is public unless the profile allows a private one, and the
  endpoint is https unless the address is this machine's.
- The credential file is read at each turn, and again when the store refuses the
  credential the turn read, so replacing it rotates the key without a restart, even
  during a turn. Its contents enter no log line, exception or digest.
- Each read is one GET signed with Signature Version 4 over an unsigned payload, sent
  once more only when a replaced credential file signs it again, and the bytes it
  answers are checked against the row's size and SHA-256 as they stream.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Final, Literal
from urllib.parse import quote

import httpx
from pydantic import Field, StringConstraints, model_validator

from ._mcp_transport import _is_public
from ._startup import Strict, read_file
from ._syntax import (
    has_cc_control,
    https_origin,
    loads_once,
    loopback_http_origin,
    utf8_size,
    visible_ascii,
)
from .sync_types import (
    ObjectMismatch,
    ObjectMissing,
    ObjectRefused,
    OriginalRow,
    ReaderError,
    SignatureRefused,
)
from .upstream_http import REQUEST_TIMEOUT_S, Resolver, reader_errors

# The bytes one chunk of an object's body holds at most: the worker holds one at a time.
CHUNK_BYTES: Final = 1024 * 1024
# The longest key a row may name, in bytes of UTF-8.
MAX_KEY_BYTES: Final = 1024
# The bytes of a credential file read at most: room for each key at its longest value.
CREDENTIAL_BYTES: Final = 8192
# The bytes of a refusal's body read at most, for the store's error code.
ERROR_BODY_BYTES: Final = 4096
UNSIGNED_PAYLOAD: Final = "UNSIGNED-PAYLOAD"
_ALGORITHM: Final = "AWS4-HMAC-SHA256"
_SCHEME: Final = "s3://"
_BUCKET: Final = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
# Each key of a credential file, with the longest value it takes.
_CREDENTIAL_KEYS: Final = {"access_key_id": 128, "secret_access_key": 128, "session_token": 4096}
_REQUIRED_KEYS: Final = frozenset({"access_key_id", "secret_access_key"})
# The error codes a store answers to every request the credential signs, not to one
# object: a key it does not know, a signature that does not match the secret or names
# another region, a session token that expired or is not valid, a clock too far from the
# store's.
_SIGNING_REFUSED: Final = frozenset(
    {
        "AuthorizationHeaderMalformed",
        "ExpiredToken",
        "InvalidAccessKeyId",
        "InvalidToken",
        "RequestTimeTooSkewed",
        "SignatureDoesNotMatch",
        "TokenRefreshRequired",
    }
)
_ERROR_CODE: Final = re.compile(rb"<Code>([A-Za-z]{1,64})</Code>")
# A key every signer and store write as it is in a request's canonical path: a signature
# refused for it is the secret's, never the key's.
_PLAIN_KEY: Final = re.compile(r"[A-Za-z0-9._/-]+")

_Bucket = Annotated[str, StringConstraints(pattern=_BUCKET.pattern)]
# '' reads the whole bucket, and is written out to say so.
_Prefix = Annotated[str, StringConstraints(max_length=MAX_KEY_BYTES)]


def _bad_text(text: str) -> bool:
    """Whether a key or a prefix holds a backslash or a control character."""
    return "\\" in text or has_cc_control(text)


class ObjectBucket(Strict):
    """One bucket a profile may read, and the key prefixes it may read there."""

    bucket: _Bucket
    prefixes: Annotated[tuple[_Prefix, ...], Field(min_length=1, max_length=100)]


class ObjectsConfig(Strict):
    """A table profile's `objects` block."""

    # `https://host[:port]`, or `http://` at a loopback address with
    # `allow_private_address`.
    endpoint: str
    # No default region: the store's own is named.
    region: Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]{1,64}$")]
    # `path`: `https://endpoint/bucket/key`. `virtual`: `https://bucket.endpoint/key`.
    addressing: Literal["path", "virtual"] = "path"
    buckets: Annotated[tuple[ObjectBucket, ...], Field(min_length=1, max_length=64)]
    # An absolute path to a JSON file of mode 0400 or 0440, read at each turn.
    credential_file: str
    # The endpoint may resolve to a private, loopback or link-local address.
    allow_private_address: bool = False

    @model_validator(mode="after")
    def _admitted(self) -> ObjectsConfig:
        """Each refusal names a key, never a value."""
        plain = self.allow_private_address and loopback_http_origin(self.endpoint)
        if not (https_origin(self.endpoint) or plain):
            raise ValueError(
                "objects.endpoint is https, or http at a loopback address with "
                "allow_private_address"
            )
        if self.addressing == "virtual" and _literal(httpx.URL(self.endpoint).host):
            raise ValueError("objects.addressing virtual names the endpoint by a host name")
        if self.addressing == "virtual" and any("." in bucket.bucket for bucket in self.buckets):
            # `<a.b>.<endpoint host>` is two labels a wildcard certificate does not match.
            raise ValueError("objects.addressing virtual takes bucket names without a dot")
        if not Path(self.credential_file).is_absolute():
            raise ValueError("objects.credential_file is an absolute path")
        names = [bucket.bucket for bucket in self.buckets]
        if len(set(names)) != len(names):
            raise ValueError("objects.buckets names each bucket once")
        for bucket in self.buckets:
            for prefix in bucket.prefixes:
                if _bad_text(prefix) or ".." in prefix.split("/"):
                    raise ValueError(
                        "an objects prefix holds no .. segment, backslash or control character"
                    )
        return self


def _literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class ObjectRef:
    """A bucket and a key in it, parsed from a row's `object_uri`."""

    bucket: str
    key: str


def parse_object_uri(uri: str) -> ObjectRef | None:
    """The bucket and key of `s3://<bucket>/<key>`; None for any other text, and for a
    key that is empty or over MAX_KEY_BYTES, or holds an empty, `.` or `..` segment, a
    backslash or a control character, which a store might read outside its prefix."""
    if not uri.startswith(_SCHEME):
        return None
    bucket, slash, key = uri.removeprefix(_SCHEME).partition("/")
    size = utf8_size(key)
    if (
        not slash
        or not _BUCKET.fullmatch(bucket)
        or size is None
        or not 0 < size <= MAX_KEY_BYTES
        or _bad_text(key)
        or any(segment in ("", ".", "..") for segment in key.split("/"))
    ):
        return None
    return ObjectRef(bucket, key)


def allowed(config: ObjectsConfig, ref: ObjectRef) -> bool:
    """Whether the profile lists `ref`'s bucket and its key starts with one of that
    bucket's prefixes."""
    return any(
        bucket.bucket == ref.bucket and ref.key.startswith(bucket.prefixes)
        for bucket in config.buckets
    )


@dataclass(frozen=True, repr=False)
class Credential:
    """The worker's credential for the store: a key id, its secret and an optional
    session token ('' for none)."""

    key_id: str
    secret: str
    token: str = ""


def read_credential(path: Path) -> Credential:
    """The credential a secret file holds: `access_key_id` and `secret_access_key`, and
    an optional `session_token`, each visible ASCII, and no other key. `OSError`, naming
    no value, for a file that is not a secret file or holds anything else."""
    try:
        document = loads_once(read_file(path, CREDENTIAL_BYTES, secret=True))
    except (OSError, ValueError, RecursionError):
        raise OSError("invalid object credential file") from None
    if (
        not isinstance(document, dict)
        or not _REQUIRED_KEYS <= document.keys() <= _CREDENTIAL_KEYS.keys()
        or not all(
            isinstance(value, str) and visible_ascii(value, _CREDENTIAL_KEYS[key])
            for key, value in document.items()
        )
    ):
        raise OSError("invalid object credential file")
    return Credential(
        document["access_key_id"], document["secret_access_key"], document.get("session_token", "")
    )


def object_path(ref: ObjectRef, addressing: Literal["path", "virtual"]) -> str:
    """The request's path, also its canonical URI: each segment of the key
    percent-encoded but for the unreserved characters, `/` kept, after the bucket with
    `path` addressing."""
    key = quote(ref.key, safe="/")
    return f"/{key}" if addressing == "virtual" else f"/{ref.bucket}/{key}"


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode(), hashlib.sha256).digest()


def sign_get(
    *, host: str, path: str, region: str, key_id: str, secret: str, token: str, now: datetime
) -> dict[str, str]:
    """The headers of a GET of `path` at `host` signed with Signature Version 4 for the
    store's service in `region`: the time, the payload's hash `UNSIGNED-PAYLOAD`, the
    session token when given, and the authorization over those headers and `host`.
    `path` is the canonical URI (`object_path`); the request has no query."""
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    day = stamp[:8]
    headers = {"x-amz-content-sha256": UNSIGNED_PAYLOAD, "x-amz-date": stamp}
    if token:
        headers["x-amz-security-token"] = token
    signed = dict(sorted({"host": host, **headers}.items()))
    names = ";".join(signed)
    lines = "".join(f"{name}:{value}\n" for name, value in signed.items())
    canonical = "\n".join(("GET", path, "", lines, names, UNSIGNED_PAYLOAD))
    scope = f"{day}/{region}/s3/aws4_request"
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    to_sign = "\n".join((_ALGORITHM, stamp, scope, digest))
    key = _hmac(_hmac(_hmac(_hmac(f"AWS4{secret}".encode(), day), region), "s3"), "aws4_request")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (
        f"{_ALGORITHM} Credential={key_id}/{scope}, SignedHeaders={names}, Signature={signature}"
    )
    return headers


class ObjectReader:
    """One turn's reads of a profile's objects. Each host's name is resolved once, on
    the turn's first read there, and every read of the turn goes to that address through
    `transport(host)`, which reads no proxy setting and keeps the host's connections apart
    from any other host's. The credential file is read on the turn's first read: one that
    cannot be read ends the turn `reconnect_required`, as does a refusal whose error code
    names the credential or the signature rather than the object, unless the file was
    replaced since the turn read it, when the read is sent once more signed with the new
    one. A store may write a character of a key otherwise than the signer in the
    canonical path and answer `SignatureDoesNotMatch` for that key alone: once the store
    took a read the credential signed, serving it or refusing it by a code of the
    object's or of its policy's, the answer is the object's (`ObjectRefused`), and before
    that the turn decides for a key outside `_PLAIN_KEY` (`SignatureRefused`). A bucket
    the store does not hold fails the read `upstream_unavailable`, as a store that does
    not answer does. `now` is the time a request is signed at."""

    def __init__(
        self,
        config: ObjectsConfig,
        transport: Callable[[str], httpx.AsyncBaseTransport],
        resolve: Resolver,
        now: Callable[[], datetime],
    ) -> None:
        self._config, self._transport, self._resolve, self._now = config, transport, resolve, now
        self._endpoint = httpx.URL(config.endpoint)
        self._credential: Credential | None = None
        # Whether the store took a read the current credential signed (`open`).
        self._signed = False
        self._pinned: dict[str, httpx.URL] = {}

    @asynccontextmanager
    async def open(
        self, original: OriginalRow, *, deadline: float
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        """The bytes of `original`, from one signed GET, or a second one signed with the
        credential the file was replaced with since the store refused the first
        (`OriginalReader.open_original`). `deadline` is on the running loop's clock, and
        no request or read goes on past it."""
        ref = ObjectRef(original.bucket, original.key)
        response = await self._get(ref, deadline)
        try:
            code = await _error_code(response, deadline)
            if code in _SIGNING_REFUSED and self._reload_credential():
                # The file was replaced since the turn read it, as a temporary credential's
                # is before its token expires: the new one signs the read once more.
                await response.aclose()
                response = await self._get(ref, deadline)
                code = await _error_code(response, deadline)
            status, headers = response.status_code, response.headers
            # A store checks the signature before it looks up the object or applies its
            # policy: an object it served, or a refusal it named by any code but one of
            # the signing's, such as `NoSuchKey` or `AccessDenied`, shows the credential
            # signs.
            signed = status == 200 or (code != "" and code not in _SIGNING_REFUSED)
            self._signed = self._signed or signed
            if status == 404:
                if code == "NoSuchBucket":
                    # No row that names the bucket can be read, which is no answer about
                    # the object: the read fails as against a store that does not answer.
                    raise ReaderError("upstream_unavailable")
                raise ObjectMissing
            if status == 429 or (status == 503 and "retry-after" in headers):
                raise ReaderError("rate_limited")
            if 400 <= status < 500 and status != 408:
                if code == "SignatureDoesNotMatch" and self._signed:
                    # The secret signs: the store writes this key's path otherwise.
                    raise ObjectRefused
                if code == "SignatureDoesNotMatch" and not _PLAIN_KEY.fullmatch(ref.key):
                    raise SignatureRefused
                if code in _SIGNING_REFUSED:
                    # Every read of the turn would be refused so: the turn ends at the row.
                    raise ReaderError("reconnect_required")
                # The store's answer for this object, which it gives again at the next
                # read: its policy's 401 or 403, or a 400 for an object encrypted under a
                # key the request must send. It costs the row, not the turn.
                raise ObjectRefused
            length = headers.get("content-length", "")
            if (
                status != 200
                or not length.isascii()
                or not length.isdigit()
                or not isinstance(response.stream, httpx.AsyncByteStream)
            ):
                # A redirect is a refusal too: it is never followed.
                raise ReaderError("upstream_unavailable")
            if headers.get("content-encoding", "identity").strip().lower() != "identity":
                # The store keeps the object encoded, whatever the request accepts: its
                # bytes are not the file's.
                raise ObjectMismatch("encoding")
            if int(length) != original.size_bytes:
                raise ObjectMismatch("size")
            yield _checked(response.stream, original, deadline)
        finally:
            await response.aclose()

    async def _get(self, ref: ObjectRef, deadline: float) -> httpx.Response:
        """The answer's head to a signed GET of `ref`, its body still to read."""
        if asyncio.get_running_loop().time() >= deadline:
            raise ReaderError("timeout")
        config = self._config
        host = self._host(ref.bucket)
        port = f":{self._endpoint.port}" if self._endpoint.port is not None else ""
        virtual = config.addressing == "virtual"
        authority = f"{host}{port}" if virtual else self._endpoint.netloc.decode("ascii")
        path = object_path(ref, config.addressing)
        try:
            if self._credential is None:
                self._credential = read_credential(Path(config.credential_file))
        except OSError:
            raise ReaderError("reconnect_required") from None
        credential = self._credential
        with reader_errors():
            async with asyncio.timeout_at(deadline):
                pinned = self._pinned.get(host) or await self._pin(host)
                signed = sign_get(
                    host=authority,
                    path=path,
                    region=config.region,
                    key_id=credential.key_id,
                    secret=credential.secret,
                    token=credential.token,
                    now=self._now(),
                )
                request = httpx.Request(
                    "GET",
                    pinned.copy_with(raw_path=path.encode("ascii")),
                    headers={"host": authority, **signed, "accept-encoding": "identity"},
                    extensions={
                        "timeout": dict.fromkeys(
                            ("connect", "read", "write", "pool"), REQUEST_TIMEOUT_S
                        ),
                        "sni_hostname": host,
                    },
                )
                return await self._transport(host).handle_async_request(request)

    def _host(self, bucket: str) -> str:
        """The host a read of `bucket` asks: the endpoint's, or the bucket's own with
        `virtual` addressing."""
        endpoint = self._endpoint.host
        return f"{bucket}.{endpoint}" if self._config.addressing == "virtual" else endpoint

    @property
    def hosts(self) -> tuple[str, ...]:
        """The hosts the profile's reads ask, each once."""
        return tuple(dict.fromkeys(self._host(bucket.bucket) for bucket in self._config.buckets))

    async def refused_hosts(self, *, deadline: float) -> list[str]:
        """The hosts of `hosts` whose name resolves to no address a read may go to
        (`_pin`) by `deadline`. Each other host is pinned for the reads after it."""
        refused = []
        for host in self.hosts:
            try:
                with reader_errors():
                    async with asyncio.timeout_at(deadline):
                        await self._pin(host)
            except ReaderError:
                refused.append(host)
        return refused

    def load_credential(self) -> bool:
        """Read the credential file, as a turn's first read does, and answer whether it
        read; what it holds signs the reads after it."""
        try:
            self._credential = read_credential(Path(self._config.credential_file))
        except OSError:
            return False
        return True

    def _reload_credential(self) -> bool:
        """Read the credential file again and, when it now holds another credential than
        the one the turn signs with, sign the turn's reads with that one from then on;
        whether it did. False for a file that cannot be read."""
        try:
            credential = read_credential(Path(self._config.credential_file))
        except OSError:
            return False
        if credential == self._credential:
            return False
        self._credential, self._signed = credential, False
        return True

    async def _pin(self, host: str) -> httpx.URL:
        """The endpoint at the one address `host` is asked at this turn."""
        address = await self._resolve(host)
        # A name with no address, an address inside a private network the profile does
        # not allow, and a plain-text endpoint that is not this machine are no store.
        if (
            address is None
            or not (self._config.allow_private_address or _is_public(address))
            or not (self._endpoint.scheme == "https" or address.is_loopback)
        ):
            raise ReaderError("upstream_unavailable")
        pinned = self._endpoint.copy_with(host=str(address))
        self._pinned[host] = pinned
        return pinned


async def _error_code(response: httpx.Response, deadline: float) -> str:
    """The `<Code>` of a refusal's XML body, a 4xx answer's but 408's and 429's, read to
    ERROR_BODY_BYTES at most; '' for any other answer, and for a body without one or that
    does not arrive by `deadline`."""
    status, stream = response.status_code, response.stream
    refused = 400 <= status < 500 and status not in (408, 429)
    if not refused or not isinstance(stream, httpx.AsyncByteStream):
        return ""
    head = b""
    try:
        async with asyncio.timeout_at(deadline):
            async for chunk in stream:
                head += chunk[: ERROR_BODY_BYTES - len(head)]
                if len(head) == ERROR_BODY_BYTES:
                    break
    except (TimeoutError, httpx.HTTPError, OSError):
        return ""
    found = _ERROR_CODE.search(head)
    return found.group(1).decode("ascii") if found else ""


async def _checked(
    stream: httpx.AsyncByteStream, original: OriginalRow, deadline: float
) -> AsyncIterator[bytes]:
    """The chunks of `stream`, each CHUNK_BYTES at most, hashed and counted as they pass:
    `ObjectMismatch` for a byte past the row's size, and for a SHA-256 that is not the
    row's before the last chunk is given; `upstream_unavailable` for a body that ends
    short."""
    digest = hashlib.sha256()
    want, seen = original.size_bytes, 0
    chunks = aiter(stream)
    while True:
        try:
            async with asyncio.timeout_at(deadline):
                received = await anext(chunks, None)
        except (TimeoutError, httpx.TimeoutException):
            raise ReaderError("timeout") from None
        except httpx.HTTPError:
            raise ReaderError("upstream_unavailable") from None
        if received is None:
            break
        for start in range(0, len(received), CHUNK_BYTES):
            chunk = received[start : start + CHUNK_BYTES]
            seen += len(chunk)
            if seen > want:
                raise ObjectMismatch("size")
            digest.update(chunk)
            if seen == want and digest.hexdigest() != original.content_sha256:
                raise ObjectMismatch("sha256")
            yield chunk
    if seen < want:
        raise ReaderError("upstream_unavailable")
