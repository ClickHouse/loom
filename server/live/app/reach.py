"""Whom a live read answers: the caller's principal set, and whether the caller may read a
namespace or an operation's audience, checked at serve time for every leg.

`principal` is `server.auth.context.principal_of(auth)`, the one principal-set function:
no live code assembles a digest of its own, so a later cache entry or stored page bound
to it never crosses principals. A grant is never folded into it; `admits` reads the
caller's role on each namespace through `authz.row_reach`, once per namespace and role
for the request. Under a request cut to an audience (`narrowed`), a namespace the audience
does not read is refused as one the caller cannot read; `row_reach` applies the same rule
in the gate, and the audience's set is read first only to skip the grant read.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from server.auth import authz
from server.auth import reach as auth_reach
from server.operations.base import Role

log = logging.getLogger(__name__)

# The roles an operation's audience may name.
_AUDIENCE_ROLES = {"writer": Role.WRITER, "admin": Role.ADMIN}


@dataclass(eq=False)
class LiveReach:
    org: str
    subject: str
    # The caller's principal-set digest (`principal_of`).
    principal: str
    # A bot with no person behind it.
    headless: bool
    # The caller's token could not be read: every `admits` answers None.
    unreadable: bool = False
    # Whom a mirrored item's current access list is checked for (`reader_subject`); ""
    # is a caller who reads no mirrored item.
    reader: str = ""
    # With no reader, the bot whose own token this is (`bot_name`), checked as the
    # principals a source's `reads_as` maps its labels to; "" for every other caller.
    bot: str = ""
    # The bound request's audience (`Audience.wire`, "" for none), and whether it narrows
    # the read: a leg then runs only where the audience reads too.
    audience: str = ""
    narrowed: bool = False
    # One read per (namespace, role), shared by the legs that ask while it runs.
    _reads: dict[tuple[str, Role], asyncio.Task[bool | None]] = field(
        default_factory=dict, repr=False
    )

    async def admits(self, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        """Whether the caller holds `role` on `namespace`; None when that could not be
        verified. Each (namespace, role) is read once for the request, also when legs ask
        at once; a caller's cancellation leaves the read to the others."""
        if self.unreadable:
            return None
        key = (namespace, role)
        read = self._reads.get(key)
        if read is None:
            read = self._reads[key] = asyncio.create_task(self._read(namespace, role))
        return await asyncio.shield(read)

    async def _read(self, namespace: str, role: Role) -> bool | None:
        try:
            # Outside the audience `row_reach` answers False too; read from the request's
            # set of the audience's namespaces, that answer costs no grant read.
            if self.narrowed and not await self._audience_reads(namespace):
                return False
            return await authz.row_reach(self.org, namespace, role)
        except Exception as e:  # noqa: BLE001 — an unreadable reach refuses the leg, never serves it
            log.warning("live reach unreadable: %s", type(e).__name__)
            return None

    async def _audience_reads(self, namespace: str) -> bool:
        bound = auth_reach.current()
        if bound is None:
            return False
        return bool(await auth_reach.audience_allows(self.org, [namespace], bound.audience))

    async def audience_admits(self, namespace: str, audience: Sequence[str]) -> bool | None:
        """Whether the caller is in an operation's `audience` on `namespace`: an empty
        audience admits; `role:<writer|admin>` admits a caller holding that role there;
        `subject:<s>` admits the caller whose subject is `s`. None when no entry admits
        and a role could not be verified."""
        if not audience:
            return True
        unverified = False
        for entry in audience:
            kind, _, value = entry.partition(":")
            if kind == "subject":
                if value and value == self.subject:
                    return True
            elif kind == "role" and (role := _AUDIENCE_ROLES.get(value)) is not None:
                verdict = await self.admits(namespace, role)
                if verdict:
                    return True
                unverified = unverified or verdict is None
        return None if unverified else False
