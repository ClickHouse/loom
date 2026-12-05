"""Attest an operator-provisioned connection to Loom without exposing its credential."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal, NamedTuple, Protocol
from uuid import UUID

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .protocol import (
    ISSUER_CLOCK_LEAD_SECONDS,
    MAX_GRANT_SECONDS,
    ConnectionBinding,
    Digest,
    Generation,
    Principal,
    ReadGrantRefused,
    Wire,
    worker_audience,
)
from .read_service import ReadFailure

# Loom sends a grant of at most 8192 characters.
MAX_ENROLLMENT_TOKEN_BYTES = 8192
# Enrollment is a rare setup step; its slots are separate from read slots.
ENROLLMENT_CONCURRENT = 4
_REALM_DOMAIN = b"loom-source-worker-realm-v1\0"


class EnrollmentBinding(Wire):
    org: Principal
    requester: Principal
    worker_id: UUID
    profile_digest: Digest
    nonce: UUID
    connection_id: UUID
    generation: Generation

    def connection(self) -> ConnectionBinding:
        return ConnectionBinding(
            worker_id=self.worker_id,
            org=self.org,
            owner=self.requester,
            connection_id=self.connection_id,
            generation=self.generation,
            profile_digest=self.profile_digest,
        )


class _GrantClaims(Wire):
    iss: Principal
    aud: str
    iat: int
    exp: int
    operation: Literal["enroll"]
    binding: EnrollmentBinding


class EnrollmentGrant(NamedTuple):
    """A verified grant's binding, with its issue time and expiry as Loom stamped them."""

    binding: EnrollmentBinding
    issued_at: int
    expires_at: int


class EnrollmentBackend(Protocol):
    async def enrollment(
        self, org: str, profile_digest: str, connection_id: UUID
    ) -> tuple[ConnectionBinding, str | None]: ...


def resource_space(connection: ConnectionBinding, realm: str) -> str:
    """The digest Loom stores for a record's realm, never the realm itself. Equal realms
    match only within one organization and profile. The profile digest and the realm
    hold no NUL, so the fields split one way."""
    fields = "\0".join((connection.org, connection.profile_digest, realm))
    return hashlib.sha256(_REALM_DOMAIN + fields.encode()).hexdigest()


def enrollment_audience(worker_id: UUID) -> str:
    return f"{worker_audience(worker_id)}:enrollment"


def verify_enrollment_grant(
    token: str, *, issuer: str, worker_id: UUID, key: Ed25519PublicKey
) -> EnrollmentGrant:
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
            not 1 <= claims.exp - claims.iat <= MAX_GRANT_SECONDS
            or claims.iat > time.time() + ISSUER_CLOCK_LEAD_SECONDS
            or binding.worker_id != worker_id
            or binding.requester == "-"
            or binding.nonce.int == 0
            or binding.connection_id.int == 0
        ):
            raise ReadGrantRefused("invalid enrollment grant")
    except (jwt.PyJWTError, ValueError, OverflowError, TypeError, RecursionError):
        raise ReadGrantRefused("invalid enrollment grant") from None
    return EnrollmentGrant(binding, claims.iat, claims.exp)


class EnrollmentService:
    """Sign a statement that the grant's connection is the current credential record.

    The statement echoes the grant's binding and times, with the digest of the record's
    resource realm when it declares one; it never carries the credential, the realm, the
    upstream endpoint or any document data. Startup refuses an enrollment key that is
    the grant key.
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
        self._worker_id = worker_id
        self._issuer = issuer
        self._verifier = verifier
        self._signer = signer
        self._backend = backend
        self._active = 0

    @asynccontextmanager
    async def admitted(self, token: str) -> AsyncIterator[EnrollmentGrant]:
        """Verify the grant, then hold one enrollment slot until the caller is done."""
        try:
            grant = verify_enrollment_grant(
                token, issuer=self._issuer, worker_id=self._worker_id, key=self._verifier
            )
        except ReadGrantRefused:
            raise ReadFailure("denied") from None
        if self._active >= ENROLLMENT_CONCURRENT:
            raise ReadFailure("overloaded")
        self._active += 1
        try:
            yield grant
        finally:
            self._active -= 1

    async def statement(self, grant: EnrollmentGrant) -> str:
        binding, issued_at, expires_at = grant
        try:
            async with asyncio.timeout(expires_at - time.time()):
                current, realm = await self._backend.enrollment(
                    binding.org, binding.profile_digest, binding.connection_id
                )
        except TimeoutError:
            raise ReadFailure("timeout") from None
        if current != binding.connection():
            raise ReadFailure("denied")
        attested = binding.model_dump(mode="json")
        if realm is not None:
            attested["resource_space"] = resource_space(current, realm)
        # Loom accepts a statement issued within its challenge window and before its own
        # clock: the grant's times are both, whatever this worker's clock reads. The
        # bounded binding keeps the statement well under Loom's 8192-character limit.
        return jwt.encode(
            {
                "iss": worker_audience(self._worker_id),
                "aud": enrollment_audience(self._worker_id),
                "iat": issued_at,
                "exp": expires_at,
                "binding": attested,
            },
            self._signer,
            algorithm="EdDSA",
        )
