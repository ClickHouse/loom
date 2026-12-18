"""Whom a live read answers: the caller's principal set, and whether the caller may read a
namespace or an operation's audience, checked at serve time for every leg.

`principal` is `server.auth.context.principal_of(auth)`, the one principal-set function:
no live code assembles a digest of its own, so a later cache entry or stored page bound
to it never crosses principals. A grant is never folded into it; `admits` reads the
caller's role on each namespace through `authz.row_reach`, once per namespace and role
for the request.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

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
    _verdicts: dict[tuple[str, Role], bool | None] = field(default_factory=dict, repr=False)

    async def admits(self, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        """Whether the caller holds `role` on `namespace`; None when that could not be
        verified. Each (namespace, role) is read once for the request."""
        if self.unreadable:
            return None
        key = (namespace, role)
        if key not in self._verdicts:
            from server.auth import authz

            try:
                self._verdicts[key] = await authz.row_reach(self.org, namespace, role)
            except Exception as e:  # noqa: BLE001 — an unreadable reach refuses the leg, never serves it
                log.warning("live reach unreadable: %s", type(e).__name__)
                self._verdicts[key] = None
        return self._verdicts[key]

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
            elif (role := _AUDIENCE_ROLES.get(value)) is not None and kind == "role":
                verdict = await self.admits(namespace, role)
                if verdict:
                    return True
                unverified = unverified or verdict is None
        return None if unverified else False
