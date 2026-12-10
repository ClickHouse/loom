"""Call an approved worker without resolving an upstream connection in Loom."""

from __future__ import annotations

import asyncio
import hashlib
import math
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass
from typing import Annotated, Literal, Protocol
from uuid import UUID, uuid4

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from server.core.diagnostics import private_work
from server.knowledge.domain.mcp_worker_setup import SELECTION_PARALLELISM
from server.knowledge.domain.mcp_worker_source import ReaderConnection, WorkerFailure

WorkerOperation = Literal["live", "check_access"]
_PATHS: dict[WorkerOperation, str] = {"live": "/v1/live", "check_access": "/v1/check-access"}
_ENROLLMENT_PATH = "/v1/enroll"
# not a setting: bounds the signed enrollment response and its JSON envelope
_MAX_ENROLLMENT_BODY = 8192 + 64
# A person's authorization, in the enrollment share. A start answers an address of at most
# 8,192 characters and a key id; a finish answers a status and a generation.
AuthorizationOperation = Literal["authorize_start", "authorize_finish"]
_AUTHORIZATION: dict[AuthorizationOperation, tuple[str, int]] = {
    "authorize_start": ("/v1/authorize/start", 8192 + 256),
    "authorize_finish": ("/v1/authorize/finish", 256),
}
# not a setting: enrollment is a rare setup step; two in flight per worker bound its pool share
_ENROLLMENT_CAPACITY = 2
# Access checks have slots apart from live reads, so neither refuses the other here: one
# selection proof reserves its share for its whole run. The sync share holds every copy and
# check of the sync turns running at once (`copy_slots`: the copy concurrency times the turn
# concurrency) and never takes a live read's.
_PROOF_SLOTS = SELECTION_PARALLELISM  # not a setting: the checks one proof runs at once
# The request slots each share holds on one channel.
type _Share = Literal["live", "proof", "sync", "enroll"]
# not a setting: the fixed check-access answer (ids, a digest, a time), with margin
_MAX_CHECK_BODY = 1024
# not a setting: worker and Loom clocks count whole seconds and may differ by one.
_CLOCK_SKEW_S = 1
# not a setting: the live text limit, the worker's own `content_bytes` ceiling.
MAX_LIVE_TEXT_BYTES = 4_000_000


def live_grant_seconds(live_timeout_s: float) -> int:
    """A grant lifetime that outlasts a live read of `live_timeout_s`: the grant is
    stamped in whole seconds, which can cost up to one, and the worker's clock may be
    `_CLOCK_SKEW_S` ahead."""
    return math.ceil(live_timeout_s) + 1 + _CLOCK_SKEW_S


# Worker statuses with their own outcome; any other 5xx is unavailable, and any other
# status denied.
_STATUSES: dict[int, WorkerFailure] = {
    409: "reconnect",
    422: "unsupported",
    429: "overloaded",
    504: "timeout",
}


class WorkerReadRefused(Exception):
    def __init__(self, reason: WorkerFailure, *, upstream_access: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        # The worker said the upstream refused the account's access to the resource; any
        # other `denied`, the worker's refusal of the grant or Loom's own, says nothing of it.
        self.upstream_access = upstream_access


class _UpstreamDenial(BaseModel):
    """The worker's 403 body when the upstream refused the account's access."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    status: Literal["denied"]
    reason: Literal["upstream_access"]


# not a setting: the worker's fixed upstream-denial body, with margin
_MAX_DENIAL_BODY = 256


@dataclass(frozen=True, repr=False)
class WorkerReadScope:
    worker_id: UUID
    org: str
    namespace: str
    source_id: UUID
    selection_generation: int
    requester: str
    connection_id: UUID
    connection_generation: int
    profile_digest: str
    approval_generation: int
    resource_id: str
    source_owner: ReaderConnection
    enrollment_generation: int = 0


@dataclass(frozen=True, repr=False)
class _Issued:
    token: str
    request_id: UUID
    issued_at: int
    expires_at: int


def _issue(
    scope: WorkerReadScope,
    operation: WorkerOperation,
    *,
    issuer: str,
    signing_key: Ed25519PrivateKey,
    lifetime_seconds: int,
) -> _Issued:
    request_id = uuid4()
    issued_at = int(time.time())
    expires_at = issued_at + lifetime_seconds
    binding = asdict(scope)
    # Loom rechecks these local authority generations before delivery.
    del binding["approval_generation"], binding["enrollment_generation"], binding["source_owner"]
    for field in ("worker_id", "source_id", "connection_id"):
        binding[field] = str(binding[field])
    token = jwt.encode(
        {
            "iss": issuer,
            "aud": f"urn:loom:source-worker:{scope.worker_id}",
            "iat": issued_at,
            "exp": expires_at,
            "grant": {
                "version": 1,
                "operation": operation,
                "request_id": str(request_id),
                "binding": binding,
            },
        },
        signing_key,
        algorithm="EdDSA",
    )
    return _Issued(token, request_id, issued_at, expires_at)


class WorkerDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    resource_id: Annotated[str, StringConstraints(min_length=1, max_length=2048)] = Field(
        repr=False
    )
    title: Annotated[str, StringConstraints(max_length=4096)] = Field(repr=False)
    text: str = Field(repr=False)
    revision: Annotated[str, StringConstraints(max_length=2048)] | None = Field(repr=False)
    source_link: Annotated[str, StringConstraints(max_length=2048)] | None = Field(repr=False)
    mime_type: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class WorkerReading(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    status: Literal["ok"]
    request_id: UUID
    fetched_at: int
    content_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] = Field(repr=False)
    document: WorkerDocument = Field(repr=False)


class WorkerAccess(BaseModel):
    """A check-access answer: the digest of the bytes the worker read, never the bytes."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    status: Literal["ok"]
    request_id: UUID
    fetched_at: int
    content_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] = Field(repr=False)
    document: None


class ProofCheck(Protocol):
    """A selection proof's access check, as `WorkerReadChannel.selection_proof` yields it."""

    async def __call__(
        self, scope: WorkerReadScope, *, require_current: Callable[[], Awaitable[WorkerReadScope]]
    ) -> WorkerAccess: ...


async def _upstream_denial(response: httpx.Response) -> bool:
    """Whether a 403 carries the worker's upstream-denial body, read whole and bounded; a
    worker that sends none, or anything else, answers a plain denial."""
    if (
        response.headers.get("content-encoding", "identity") != "identity"
        or response.headers.get("content-type", "").partition(";")[0] != "application/json"
    ):
        return False
    data = bytearray()
    async for chunk in response.aiter_raw():
        if len(data) + len(chunk) > _MAX_DENIAL_BODY:
            return False
        data.extend(chunk)
    try:
        _UpstreamDenial.model_validate_json(data)
    except ValidationError:
        return False
    return True


def _answers(reading: WorkerReading | WorkerAccess, issued: _Issued) -> None:
    if reading.request_id != issued.request_id or not (
        issued.issued_at - _CLOCK_SKEW_S <= reading.fetched_at < issued.expires_at
    ):
        raise WorkerReadRefused("denied")


def _validate_access(payload: bytearray, issued: _Issued) -> WorkerAccess:
    try:
        access = WorkerAccess.model_validate_json(payload)
    except ValidationError:
        raise WorkerReadRefused("denied") from None
    _answers(access, issued)
    return access


def _validate_reading(payload: bytearray, scope: WorkerReadScope, issued: _Issued) -> WorkerReading:
    try:
        reading = WorkerReading.model_validate_json(payload)
        _answers(reading, issued)
        if reading.document.resource_id != scope.resource_id:
            raise WorkerReadRefused("denied")
        content = reading.document.text.encode("utf-8")
        digest = hashlib.sha256(content).hexdigest()
        if digest != reading.content_sha256:
            raise WorkerReadRefused("denied")
        # The worker answers an empty document as unsupported; one that arrives is too.
        if not content or len(content) > MAX_LIVE_TEXT_BYTES:
            raise WorkerReadRefused("unsupported")
        return reading
    except (ValidationError, UnicodeError):
        raise WorkerReadRefused("denied") from None


class WorkerReadChannel:
    def __init__(
        self,
        *,
        worker_id: UUID,
        origin: str,
        tls: ssl.SSLContext,
        issuer: str,
        signing_key: Ed25519PrivateKey,
        grant_seconds: int,
        max_response_bytes: int,
        max_inflight: int = 8,
        copy_slots: int = 1,
        _transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        url = httpx.URL(origin)
        if (
            not origin.isascii()
            or url.scheme != "https"
            or not url.host
            or url.userinfo
            or url.raw_path != b"/"
            or url.fragment
        ):
            raise ValueError("worker must have an approved TLS origin")
        if tls.verify_mode != ssl.CERT_REQUIRED or not tls.check_hostname:
            raise ValueError("worker channel TLS verification is required")
        self._worker_id = worker_id
        self._origin = url
        self._issuer = issuer
        self._key = signing_key
        self._seconds = grant_seconds
        self._maximum = max_response_bytes
        self._slots: dict[_Share, int] = {
            "live": max_inflight,
            "proof": _PROOF_SLOTS,
            "sync": copy_slots,
            "enroll": _ENROLLMENT_CAPACITY,
        }
        self._busy: dict[_Share, int] = dict.fromkeys(self._slots, 0)
        self._proving = False
        self._client = httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            transport=_transport,
            timeout=grant_seconds,
            verify=tls,
            limits=httpx.Limits(
                max_connections=sum(self._slots.values()),
                max_keepalive_connections=max_inflight,
            ),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _post(
        self, path: str, token: str, *, maximum: int, json_object: bool = False
    ) -> bytearray:
        url = self._origin.copy_with(path=path)
        headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}
        body = b"{}" if json_object else None
        if json_object:
            headers["Content-Type"] = "application/json"
        data = bytearray()
        async with self._client.stream("POST", url, headers=headers, content=body) as response:
            if response.status_code == 403:
                raise WorkerReadRefused("denied", upstream_access=await _upstream_denial(response))
            if response.status_code != 200:
                # A server error is the worker or its proxy failing, not a refusal.
                other: WorkerFailure = "unavailable" if response.status_code >= 500 else "denied"
                raise WorkerReadRefused(_STATUSES.get(response.status_code, other))
            if (
                response.headers.get("content-encoding", "identity") != "identity"
                or response.headers.get("content-type", "").partition(";")[0] != "application/json"
            ):
                raise WorkerReadRefused("denied")
            async for chunk in response.aiter_raw():
                if len(data) + len(chunk) > maximum:
                    raise WorkerReadRefused("unsupported")
                data.extend(chunk)
        return data

    async def request_enrollment(self, worker_id: UUID, token: str) -> bytearray:
        """Send an enrollment grant; its own small pool share keeps live reads unblocked."""
        if worker_id != self._worker_id or not token.isascii() or not 1 <= len(token) <= 8192:
            raise WorkerReadRefused("denied")
        try:
            with self._slot("enroll"), private_work():
                async with asyncio.timeout(self._seconds):
                    return await self._post(
                        _ENROLLMENT_PATH, token, maximum=_MAX_ENROLLMENT_BODY, json_object=True
                    )
        except (TimeoutError, httpx.TimeoutException):
            raise WorkerReadRefused("timeout") from None
        except httpx.HTTPError:
            raise WorkerReadRefused("unavailable") from None

    async def request_authorization(
        self, worker_id: UUID, operation: AuthorizationOperation, token: str
    ) -> bytearray:
        """Send a grant that starts or finishes a person's authorization. The grant holds
        everything the worker needs, so the request has no body; it takes an enrollment
        slot, the same rare setup step."""
        if worker_id != self._worker_id or not token.isascii() or not 1 <= len(token) <= 8192:
            raise WorkerReadRefused("denied")
        path, maximum = _AUTHORIZATION[operation]
        try:
            with self._slot("enroll"), private_work():
                async with asyncio.timeout(self._seconds):
                    return await self._post(path, token, maximum=maximum)
        except (TimeoutError, httpx.TimeoutException):
            raise WorkerReadRefused("timeout") from None
        except httpx.HTTPError:
            raise WorkerReadRefused("unavailable") from None

    @contextmanager
    def _slot(self, share: _Share) -> Iterator[None]:
        """Hold one of `share`'s slots, or refuse `overloaded` when they are all taken."""
        if self._busy[share] >= self._slots[share]:
            raise WorkerReadRefused("overloaded")
        self._busy[share] += 1
        try:
            yield
        finally:
            self._busy[share] -= 1

    async def run(
        self, scope: WorkerReadScope, *, require_current: Callable[[], Awaitable[WorkerReadScope]]
    ) -> WorkerReading:
        """Read `scope`'s resource live. The caller resolved `scope` just before this call;
        `require_current` checks it again after the worker's reply."""
        return await self._exchange(
            scope,
            "live",
            "live",
            require_current,
            lambda payload, issued: _validate_reading(payload, scope, issued),
        )

    async def copy(
        self, scope: WorkerReadScope, *, require_current: Callable[[], Awaitable[WorkerReadScope]]
    ) -> WorkerReading:
        """Read `scope`'s resource for its stored copy, in the sync share. The caller resolved
        `scope` just before this call; `require_current` checks it again after the reply."""
        return await self._exchange(
            scope,
            "live",
            "sync",
            require_current,
            lambda payload, issued: _validate_reading(payload, scope, issued),
        )

    async def check_access(
        self, scope: WorkerReadScope, *, require_current: Callable[[], Awaitable[WorkerReadScope]]
    ) -> WorkerAccess:
        """Confirm the requester's current upstream access to `scope`'s stored copy, without
        its content. `require_current` checks `scope` before the request and after the reply."""
        return await self._exchange(
            scope, "check_access", "sync", require_current, _validate_access, check_first=True
        )

    @asynccontextmanager
    async def selection_proof(self) -> AsyncIterator[ProofCheck]:
        """Reserve the proof share for one selection proof's whole run, or refuse it before
        any check is sent, so a proof never fails partway for capacity. The yielded check
        works as `check_access` does, in that share."""
        if self._proving:
            raise WorkerReadRefused("overloaded")
        self._proving = True
        try:
            yield self._proof_check
        finally:
            self._proving = False

    async def _proof_check(
        self, scope: WorkerReadScope, *, require_current: Callable[[], Awaitable[WorkerReadScope]]
    ) -> WorkerAccess:
        return await self._exchange(
            scope, "check_access", "proof", require_current, _validate_access, check_first=True
        )

    async def _exchange[T](
        self,
        scope: WorkerReadScope,
        operation: WorkerOperation,
        share: _Share,
        require_current: Callable[[], Awaitable[WorkerReadScope]],
        validate: Callable[[bytearray, _Issued], T],
        *,
        check_first: bool = False,
    ) -> T:
        try:
            with self._slot(share), private_work():
                async with asyncio.timeout(self._seconds):
                    if scope.worker_id != self._worker_id or (
                        check_first and await require_current() != scope
                    ):
                        raise WorkerReadRefused("denied")
                    issued = _issue(
                        scope,
                        operation,
                        issuer=self._issuer,
                        signing_key=self._key,
                        lifetime_seconds=self._seconds,
                    )
                    maximum = self._maximum if operation == "live" else _MAX_CHECK_BODY
                    payload = await self._post(_PATHS[operation], issued.token, maximum=maximum)
                    reading = validate(payload, issued)
                    if await require_current() != scope:
                        raise WorkerReadRefused("denied")
                    if time.time() >= issued.expires_at:
                        raise WorkerReadRefused("timeout")
                    return reading
        except (TimeoutError, httpx.TimeoutException):
            raise WorkerReadRefused("timeout") from None
        except httpx.HTTPError:
            raise WorkerReadRefused("unavailable") from None
