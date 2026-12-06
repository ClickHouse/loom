"""A worker backend for operator-approved direct MCP accounts."""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Protocol
from uuid import UUID

import httpx

from ._syntax import MAX_METADATA_BYTES, https_origin, visible_ascii
from .credential_store import CredentialRecord
from .mcp_client import ErrorCode, MCPBearer, MCPSourceClient, MCPSourceConfig, MCPSourceError
from .protocol import ConnectionBinding, ReadBinding
from .read_service import BoundReader, CurrentAccess, Document, FailureCode, ReadFailure

# The MCP client codes a caller can act on; every other code reads as unsupported.
_FAILURES: dict[ErrorCode, FailureCode] = {
    "denied": "denied",
    "reconnect": "reconnect",
    "session_ended": "unavailable",
    "unavailable": "unavailable",
    "timeout": "timeout",
}
# A credential check's refusal, carried through the client unchanged.
_CHECK_CODES: dict[FailureCode, ErrorCode] = {
    "denied": "denied",
    "reconnect": "reconnect",
    "timeout": "timeout",
    "unavailable": "unavailable",
}


@dataclass(frozen=True, repr=False)
class ApprovedProfile:
    config: MCPSourceConfig
    organizations: tuple[str, ...]
    link_origins: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        organizations, origins = self.organizations, self.link_origins
        if (
            not 1 <= len(organizations) <= 256
            or len(set(organizations)) != len(organizations)
            or not all(visible_ascii(org, 255) for org in organizations)
        ):
            raise ValueError("invalid approved organizations")
        if (
            len(origins) > 32
            or len(set(origins)) != len(origins)
            or not all(https_origin(origin) for origin in origins)
        ):
            raise ValueError("invalid approved link origin")

    @property
    def digest(self) -> str:
        payload = json.dumps(
            asdict(self), allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        return hashlib.sha256(payload).hexdigest()


def _link_origin(value: str) -> str | None:
    if not visible_ascii(value, MAX_METADATA_BYTES):
        return None
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        return None
    if url.scheme != "https" or not url.host or url.userinfo:
        return None
    return str(url.copy_with(path="/", query=None, fragment=None)).removesuffix("/")


class CredentialStore(Protocol):
    async def get(self, connection_id: UUID) -> CredentialRecord: ...


def _bearer(record: CredentialRecord, profile: ApprovedProfile) -> MCPBearer | None:
    """The record's credential for this profile, refused unless the two agree."""
    if record.auth == "anonymous":
        if profile.config.bearer_audience is not None:
            raise ReadFailure("denied")
        return None
    audience = record.audience
    # A bearer record needs a token and the profile's own, present audience.
    if record.token is None or audience is None or audience != profile.config.bearer_audience:
        raise ReadFailure("denied")
    return MCPBearer(record.token.get_secret_value(), audience)


@dataclass(frozen=True, repr=False)
class _MCPReader:
    record: CredentialRecord
    profile: ApprovedProfile

    @property
    def binding(self) -> ConnectionBinding:
        return self.record.binding

    async def read_exact(
        self, resource_id: str, *, authorize: CurrentAccess, deadline: float
    ) -> Document:
        bearer = _bearer(self.record, self.profile)
        if bearer is not None and bearer.token in resource_id:
            raise ReadFailure("denied")

        async def require_current() -> None:
            try:
                await authorize()
            except ReadFailure as failure:
                # Keep the check's own code: a backend outage is not a revocation.
                raise MCPSourceError(_CHECK_CODES.get(failure.code, "denied")) from None

        try:
            async with MCPSourceClient(
                self.profile.config, bearer, validate_access=require_current, deadline=deadline
            ) as client:
                item = await client.read(resource_id)
        except MCPSourceError as error:
            if error.code == "forbidden":
                raise ReadFailure("denied", upstream_access=True) from None
            raise ReadFailure(_FAILURES.get(error.code, "unsupported")) from None
        returned = (item.text, item.title, item.uri, item.mime_type, item.revision or "")
        if bearer is not None and any(bearer.token in value for value in returned):
            raise ReadFailure("unsupported")
        link = item.uri if _link_origin(item.uri) in self.profile.link_origins else None
        return Document(
            resource_id=item.resource_id,
            title=item.title,
            text=item.text,
            revision=item.revision,
            source_link=link,
            mime_type=item.mime_type,
        )


class DirectBackend:
    def __init__(self, store: CredentialStore, profiles: tuple[ApprovedProfile, ...]) -> None:
        # Startup refuses an empty, oversized or duplicated profile list.
        self._store = store
        self._profiles = {profile.digest: profile for profile in copy.deepcopy(profiles)}

    async def _resolve(
        self, org: str, profile_digest: str, connection_id: UUID
    ) -> tuple[CredentialRecord, ApprovedProfile]:
        profile = self._profiles.get(profile_digest)
        if profile is None or org not in profile.organizations:
            raise ReadFailure("denied")
        record = await self._store.get(connection_id)
        return record, profile

    async def resolve(self, binding: ReadBinding) -> BoundReader:
        record, profile = await self._resolve(
            binding.org, binding.profile_digest, binding.connection_id
        )
        return _MCPReader(record, profile)

    async def current(self, binding: ReadBinding) -> ConnectionBinding:
        record, _ = await self._resolve(binding.org, binding.profile_digest, binding.connection_id)
        return record.binding

    async def enrollment(
        self, org: str, profile_digest: str, connection_id: UUID
    ) -> tuple[ConnectionBinding, str | None]:
        """The current record's binding and resource realm, once its credential suits the
        profile a read uses."""
        record, profile = await self._resolve(org, profile_digest, connection_id)
        _bearer(record, profile)
        return record.binding, record.resource_realm
