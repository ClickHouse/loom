"""Required downstream cleanup after canonical sign-in authority is revoked: the person's
connected accounts stop, and on a SCIM delete their grants are revoked.

HTTP and CLI composition bind the knowledge implementation of the first, and HTTP the
identity implementation of the second (`person_remove.revoke_grants`). Auth never imports a
business domain, and an uncomposed process refuses instead of skipping retirement.
"""

from __future__ import annotations

from typing import Protocol

from server.core.errors import BackendUnavailableError


class GrantRevoker(Protocol):
    async def __call__(self, org: str, subject: str, *, by: str) -> int: ...


class ConnectionStopper(Protocol):
    async def __call__(
        self,
        subjects: list[str],
        *,
        org: str | None = None,
        revoke: bool = True,
        erase_owner: bool = False,
        respect_cutoff: bool = False,
    ) -> None: ...


_stopper: ConnectionStopper | None = None
_grant_revoker: GrantRevoker | None = None


def bind(stopper: ConnectionStopper) -> None:
    """Compose the real lifecycle before accepting HTTP or executing a CLI command."""
    global _stopper
    _stopper = stopper


def bind_grants(revoker: GrantRevoker) -> None:
    """Compose the grant revocation before accepting HTTP."""
    global _grant_revoker
    _grant_revoker = revoker


async def revoke_grants(org: str, subject: str, *, by: str) -> int:
    """Revoke every grant `subject` holds in `org`, under each spelling a verified email or
    alias ties to it, in any case, and return how many."""
    if _grant_revoker is None:
        raise BackendUnavailableError("grant revocation is not initialized", operation="grants")
    return await _grant_revoker(org, subject, by=by)


async def stop_connections(
    subjects: list[str],
    *,
    revoke: bool = True,
    erase_owner: bool = False,
    respect_cutoff: bool = False,
    org: str | None = None,
) -> None:
    """Stop the connections `subjects` own, in every org, or in `org` alone when given."""
    if _stopper is None:
        raise BackendUnavailableError(
            "connected-account lifecycle is not initialized", operation="connected_accounts"
        )
    await _stopper(
        subjects, org=org, revoke=revoke, erase_owner=erase_owner, respect_cutoff=respect_cutoff
    )
