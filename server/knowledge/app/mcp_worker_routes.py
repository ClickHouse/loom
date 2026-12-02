"""Own connections to deployment provisioned source workers, never their upstreams."""

from __future__ import annotations

import ssl
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

from server.knowledge.app.mcp_worker_read import WorkerReadChannel, live_grant_seconds
from server.knowledge.domain.mcp_worker_source import WorkerMode
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping
    from uuid import UUID

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_MAX_PROFILES_PER_WORKER = 4096  # not a setting: bounds profile lookup for one worker
# not a setting: a 4,000,000-byte document at worst-case JSON escaping, plus its envelope
_MAX_WORKER_RESPONSE_BYTES = 25_000_000


@dataclass(frozen=True, repr=False)
class WorkerProfile:
    org: str
    digest: str
    modes: frozenset[WorkerMode]
    team_access: bool = False

    # The strict routes model fixes each field's shape; a profile never names every org.
    def __post_init__(self) -> None:
        if self.org == "*":
            raise ValueError("invalid source worker profile")


@dataclass(frozen=True, repr=False)
class WorkerRoute:
    worker_id: UUID
    tls_origin: str
    tls: ssl.SSLContext
    issuer: str
    grant_key: Ed25519PrivateKey
    profiles: tuple[WorkerProfile, ...]
    max_live_requests: int

    def __post_init__(self) -> None:
        if not (
            self.worker_id.int
            and self.tls.check_hostname
            and self.tls.verify_mode == ssl.CERT_REQUIRED
            and self.issuer.isascii()
            and 0 < len(self.profiles) <= _MAX_PROFILES_PER_WORKER
            and len({(profile.org, profile.digest) for profile in self.profiles})
            == len(self.profiles)
        ):
            raise ValueError("invalid source worker route")


@dataclass(frozen=True, repr=False)
class WorkerRoutes:
    _channels: Mapping[UUID, WorkerReadChannel]
    _profiles: Mapping[tuple[UUID, str, str], WorkerProfile]

    def get(self, worker_id: UUID) -> WorkerReadChannel | None:
        return self._channels.get(worker_id)

    def permits(
        self, worker_id: UUID, org: str, profile_digest: str, mode: WorkerMode, team: bool
    ) -> bool:
        profile = self._profiles.get((worker_id, org, profile_digest))
        return profile is not None and mode in profile.modes and (not team or profile.team_access)


@asynccontextmanager
async def open_worker_routes(routes: tuple[WorkerRoute, ...]) -> AsyncIterator[WorkerRoutes]:
    """Create one bounded client pool per configured worker and close them on shutdown."""
    if len({route.worker_id for route in routes}) != len(routes):
        raise ValueError("duplicate source worker id")
    async with AsyncExitStack() as stack:
        channels = {}
        profiles = {}
        for route in routes:
            channel = WorkerReadChannel(
                worker_id=route.worker_id,
                origin=route.tls_origin,
                issuer=route.issuer,
                signing_key=route.grant_key,
                grant_seconds=live_grant_seconds(settings.knowledge_source_worker_live_timeout_s),
                max_response_bytes=_MAX_WORKER_RESPONSE_BYTES,
                max_inflight=route.max_live_requests,
                tls=route.tls,
            )
            stack.push_async_callback(channel.close)
            channels[route.worker_id] = channel
            for profile in route.profiles:
                profiles[(route.worker_id, profile.org, profile.digest)] = profile
        yield WorkerRoutes(MappingProxyType(channels), MappingProxyType(profiles))
