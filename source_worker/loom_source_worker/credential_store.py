"""Read connections from a worker-owned KV v2 secret mount."""

from __future__ import annotations

import asyncio
import math
import re
import ssl
import time
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

import httpx
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, SecretStr, ValidationError

from ._syntax import MAX_TOKEN_CHARS, https_origin, visible_ascii
from .protocol import ConnectionBinding
from .read_service import ReadFailure

_RESPONSE_BYTES = 32_768


def _realm(value: str) -> str:
    if not visible_ascii(value, 255):
        raise ValueError("invalid resource realm")
    return value


# The upstream tenant or workspace an account reads, as the operator names it.
_Realm = Annotated[str, AfterValidator(_realm)]


class CredentialRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)

    binding: ConnectionBinding
    state: Literal["active", "revoked"]
    auth: Literal["anonymous", "bearer"]
    audience: Annotated[str, Field(min_length=1, max_length=2048)] | None = None
    token: SecretStr | None = None
    expires_at: Annotated[int, Field(ge=1, le=2**63 - 1)] | None = None
    # Two records share a realm only when one resource ID names one upstream object for both.
    resource_realm: _Realm | None = None


class _Metadata(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    version: Annotated[int, Field(ge=1, le=2**63 - 1)]
    destroyed: bool
    deletion_time: str


class _Data(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    data: CredentialRecord
    metadata: _Metadata


class _Reply(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    data: _Data


def _deleted(deletion_time: str) -> bool:
    """Whether a KV v2 version's deletion time has passed. Automatic version deletion
    gives every live version a future time. A time without a zone, or one that cannot be
    read, is a malformed backend reply and answers unavailable."""
    if not deletion_time:
        return False
    try:
        when = datetime.fromisoformat(deletion_time)
    except ValueError:
        raise ReadFailure("unavailable") from None
    if when.tzinfo is None:
        raise ReadFailure("unavailable")
    return when.timestamp() <= time.time()


class VaultCredentialStore:
    def __init__(
        self,
        *,
        origin: str,
        mount: str,
        worker_id: UUID,
        token: Callable[[], SecretStr],
        timeout_seconds: float,
        tls: ssl.SSLContext | None = None,
        _transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not https_origin(origin) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", mount):
            raise ValueError("invalid credential backend origin or mount")
        target = httpx.URL(origin)
        if not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 10:
            raise ValueError("invalid credential backend deadline")
        if tls is not None and (tls.verify_mode != ssl.CERT_REQUIRED or not tls.check_hostname):
            raise ValueError("credential backend TLS verification is required")
        self._url = target.copy_with(path=f"/v1/{mount}/data/{worker_id}/")
        self._worker_id = worker_id
        self._timeout_seconds = timeout_seconds
        self._token = token
        self._client = httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            verify=tls or True,
            transport=_transport,
            timeout=httpx.Timeout(timeout_seconds),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _download(self, url: httpx.URL) -> bytearray:
        try:
            token = self._token().get_secret_value()
        except OSError:
            raise ReadFailure("unavailable") from None
        if not visible_ascii(token, MAX_TOKEN_CHARS):
            raise ReadFailure("unavailable")
        headers = {
            "X-Vault-Token": token,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        output = bytearray()
        try:
            # httpx times each phase; this bounds the whole lookup, trickled replies included.
            async with (
                asyncio.timeout(self._timeout_seconds),
                self._client.stream("GET", url, headers=headers) as response,
            ):
                if response.status_code == 404:
                    raise ReadFailure("reconnect")
                # A 401 or 403 refuses the worker's own Vault token or policy: a
                # worker-wide fault, never a decision about this connection.
                if (
                    response.status_code != 200
                    or response.headers.get("content-encoding", "identity") != "identity"
                ):
                    raise ReadFailure("unavailable")
                async for chunk in response.aiter_raw():
                    if len(output) + len(chunk) > _RESPONSE_BYTES:
                        raise ReadFailure("unavailable")
                    output.extend(chunk)
        except (httpx.TimeoutException, TimeoutError):
            raise ReadFailure("timeout") from None
        except httpx.HTTPError:
            raise ReadFailure("unavailable") from None
        return output

    async def get(self, connection_id: UUID) -> CredentialRecord:
        payload = await self._download(self._url.copy_with(path=f"{self._url.path}{connection_id}"))
        try:
            envelope = _Reply.model_validate_json(payload).data
        except ValidationError:
            raise ReadFailure("unavailable") from None
        record, metadata = envelope.data, envelope.metadata
        if (
            record.binding.worker_id != self._worker_id
            or record.binding.connection_id != connection_id
            or record.binding.generation != metadata.version
        ):
            raise ReadFailure("denied")
        if record.state != "active":
            raise ReadFailure("denied")
        # Vault answers 404 (reconnect) once a version is deleted; a clock ahead of Vault's
        # sees the same deletion first and answers the same.
        if metadata.destroyed or _deleted(metadata.deletion_time):
            raise ReadFailure("reconnect")
        if record.auth == "anonymous":
            attributes = (record.token, record.audience, record.expires_at)
            if any(value is not None for value in attributes):
                raise ReadFailure("denied")
        elif (
            record.token is None
            or not visible_ascii(record.token.get_secret_value(), MAX_TOKEN_CHARS)
            or record.audience is None
            or record.expires_at is None
            or record.expires_at <= time.time()
        ):
            raise ReadFailure("reconnect")
        return record
