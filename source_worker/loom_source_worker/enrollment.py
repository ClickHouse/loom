"""Attest an operator-provisioned connection to Loom without exposing its credential."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal, Protocol
from uuid import UUID

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .protocol import (
    _ISSUER_CLOCK_LEAD_SECONDS,
    _MAX_GRANT_SECONDS,
    ConnectionBinding,
    ReadGrantRefused,
    _audience,
)
from .read_service import ReadFailure

_Principal = Annotated[str, StringConstraints(min_length=1, max_length=255)]
_Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
_Generation = Annotated[int, Field(ge=1, le=2**63 - 1)]
# Loom sends a grant of at most 8192 characters.
MAX_ENROLLMENT_TOKEN_BYTES = 8192
# Enrollment is a rare setup step; its slots are separate from read slots.
ENROLLMENT_CONCURRENT = 4


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)


class EnrollmentBinding(_Wire):
    org: _Principal
    requester: _Principal
    worker_id: UUID
    profile_digest: _Digest
    nonce: UUID
    connection_id: UUID
    generation: _Generation

    def connection(self) -> ConnectionBinding:
        return ConnectionBinding(
            worker_id=self.worker_id,
            org=self.org,
            owner=self.requester,
            connection_id=self.connection_id,
            generation=self.generation,
            profile_digest=self.profile_digest,
        )


class _GrantClaims(_Wire):
    iss: _Principal
    aud: str
    iat: int
    exp: int
    operation: Literal["enroll"]
    binding: EnrollmentBinding


class EnrollmentBackend(Protocol):
    async def enrollment(
        self, org: str, profile_digest: str, connection_id: UUID
    ) -> ConnectionBinding: ...


def enrollment_audience(worker_id: UUID) -> str:
    return f"{_audience(worker_id)}:enrollment"


def verify_enrollment_grant(
    token: str, *, issuer: str, worker_id: UUID, key: Ed25519PublicKey
) -> tuple[EnrollmentBinding, int, int]:
    """Return the grant's binding, issue time and expiry, as Loom stamped them."""
    if not token or not token.isascii() or len(token) > MAX_ENROLLMENT_TOKEN_BYTES:
        raise ReadGrantRefused("invalid enrollment grant")
    try:
        payload = jwt.decode(
            token,
            key,
            algorithms=["EdDSA"],
            issuer=issuer,
            audience=enrollment_audience(worker_id),
            options={
                "require": ["iss", "aud", "iat", "exp", "operation", "binding"],
                "strict_aud": True,
                "verify_iat": False,
            },
        )
        claims = _GrantClaims.model_validate_json(json.dumps(payload))
        binding = claims.binding
        if (
            not 1 <= claims.exp - claims.iat <= _MAX_GRANT_SECONDS
            or claims.iat > time.time() + _ISSUER_CLOCK_LEAD_SECONDS
            or binding.worker_id != worker_id
            or binding.requester == "-"
            or binding.nonce.int == 0
            or binding.connection_id.int == 0
        ):
            raise ReadGrantRefused("invalid enrollment grant")
    except (jwt.PyJWTError, ValueError, OverflowError, TypeError, RecursionError):
        raise ReadGrantRefused("invalid enrollment grant") from None
    return binding, claims.iat, claims.exp


class EnrollmentService:
    """Sign a statement that the grant's connection is the current credential record.

    The statement echoes the grant's binding and times; it never carries the
    credential, the upstream endpoint or any document data.
    """

    def __init__(
        self,
        *,
        worker_id: UUID,
        issuer: str,
        verifier: Ed25519PublicKey,
        signer: Ed25519PrivateKey,
        backend: EnrollmentBackend,
    ) -> None:
        if signer.public_key().public_bytes_raw() == verifier.public_bytes_raw():
            raise ValueError("the enrollment key must not be the grant key")
        self._worker_id = worker_id
        self._issuer = issuer
        self._verifier = verifier
        self._signer = signer
        self._backend = backend
        self._active = 0

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        if self._active >= ENROLLMENT_CONCURRENT:
            raise ReadFailure("overloaded")
        self._active += 1
        try:
            yield
        finally:
            self._active -= 1

    async def statement(self, token: str) -> str:
        try:
            binding, issued_at, expires_at = verify_enrollment_grant(
                token, issuer=self._issuer, worker_id=self._worker_id, key=self._verifier
            )
        except ReadGrantRefused:
            raise ReadFailure("denied") from None
        try:
            async with asyncio.timeout(expires_at - time.time()):
                current = await self._backend.enrollment(
                    binding.org, binding.profile_digest, binding.connection_id
                )
        except TimeoutError:
            raise ReadFailure("timeout") from None
        if current != binding.connection():
            raise ReadFailure("denied")
        # Loom accepts a statement issued within its challenge window and before its own
        # clock: the grant's times are both, whatever this worker's clock reads. The
        # bounded binding keeps the statement well under Loom's 8192-character limit.
        return jwt.encode(
            {
                "iss": _audience(self._worker_id),
                "aud": enrollment_audience(self._worker_id),
                "iat": issued_at,
                "exp": expires_at,
                "binding": binding.model_dump(mode="json"),
            },
            self._signer,
            algorithm="EdDSA",
        )
