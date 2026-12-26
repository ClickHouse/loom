"""Global admission for clients that send session content automatically."""

from __future__ import annotations

from typing import TYPE_CHECKING

from server.auth.session_protection import protected_for
from server.core.errors import BackendUnavailableError, SessionProtectionRequiredError
from server.knowledge.store import mirror_latch, mirrors
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.core.ch import CHClient


async def reassert_local_switch(ch: CHClient) -> None:
    """A process observes its on switch only with durable protection in place."""
    if settings.knowledge_mirrored_sources_enabled:
        await mirror_latch.ensure(ch=ch)


async def latch_at_boot(ch: CHClient) -> None:
    """Before a process serves, the latch is set while its switch is on or the registry
    names a live mirror (`mirrors.any_registered`): a mirror made by a build that set none
    at its creation, or one whose latch a restore took back, is protected from this boot on.
    The documents a Postgres restore leaves in ClickHouse under a mirror the registry no
    longer names are `loom reconcile --restored postgres --apply`'s to find, which sets
    the latch for them (`latch_boot.reassert_after_restore`)."""
    if settings.knowledge_mirrored_sources_enabled or await mirrors.any_registered(ch=ch):
        await mirror_latch.ensure(ch=ch)


async def require(auth: AuthInfo | None) -> None:
    """A protection promise or a recent deployment absence admits session content."""
    declared = protected_for(auth)
    try:
        if settings.knowledge_mirrored_sources_enabled:
            await mirror_latch.ensure(reuse_kept=True)
            if declared:
                return
        elif declared or not await mirror_latch.enabled():
            return
    except mirror_latch.LatchUnreadable:
        # Refused like any failed proof, but as a 503: a 409 resent unchanged cannot pass; a
        # store that is busy or does not answer recovers. The hint is the proof's deadline,
        # since a resend runs it whole.
        raise BackendUnavailableError(
            "Session protection state could not be confirmed; retry shortly",
            operation="session_protection",
            retry_after_s=5,
        ) from None
    except mirror_latch.LatchUnavailable:
        pass
    raise SessionProtectionRequiredError() from None
