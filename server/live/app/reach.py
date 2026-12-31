"""Whom a live read answers: the caller's principal set, and whether the caller may read a
namespace or an operation's audience, checked at serve time for every leg.

`principal` is `server.auth.context.principal_of(auth)`, the one principal-set function:
no live code assembles a digest of its own, so a later cache entry or stored page bound
to it never crosses principals. A grant is never folded into it; `admits` reads the
caller's role on each namespace through `authz.row_reach`, once per namespace and role
for the request. Under a request cut to an audience (`narrowed`), `admits` refuses a
namespace the audience does not read with no grant read, a bot's working namespace too,
which the gate admits. `cut_for_audience` asks the whole gate for the caller alone whether
the caller reads such a namespace, and a call there answers `skipped: audience` when it
does and `not_found` when it does not. Such a request also refuses an operation that names
an audience of its own (`audience_admits`), so every call, close match, handle page and
search leg of it reads only what the audience reads, which lets the gate serve
`live.query` for an audience (`read_scope.AUDIENCE_SCOPED_OPS`).

`mode`, `person`, `acting_bot` and `delegation_id` are the bound request's
(`reach.current()`): whom a `connected` or `obo` leg may run as (`view`,
`leg_identity.identity_for`), with `signed_in_subject`, which tells a person's own
sign-in session from their other tokens, and `live_creator`, which names the person whose
personal agent token carries `live_accounts`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from server.auth import authz
from server.auth import reach as auth_reach
from server.auth.fail_closed import keeping_unverified
from server.live.domain.leg_identity import ReachView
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
    # How the request reads (`Reach.mode`): own, delegated, strict or attribution; ''
    # with no reach bound.
    mode: str = ""
    # The person read as or for, as the token spells it (`Reach.person`); '' for none.
    person: str = ""
    # The bound reach's bot (`Reach.bot`), a delegated one included; `bot` is for `reads_as`.
    acting_bot: str = ""
    # The consent a delegated bot reads under (`Reach.delegation_id`).
    delegation_id: str = ""
    # The subject of the caller's own sign-in session (`signed_in_subject`); '' for any
    # other token, one reading as its creator included.
    signed_in_subject: str = ""
    # The creator of a personal agent token that carries `live_accounts`
    # (`live_accounts_subject`); '' for any other token.
    live_creator: str = ""
    # One read per (namespace, role), shared by the legs that ask while it runs.
    _reads: dict[tuple[str, Role], asyncio.Task[bool | None]] = field(
        default_factory=dict, repr=False
    )
    # One read per namespace `admits` refused, of whether the audience alone cut it.
    _cuts: dict[str, asyncio.Task[bool]] = field(default_factory=dict, repr=False)
    _view: asyncio.Task[ReachView | None] | None = field(default=None, repr=False)

    def list_reader(self) -> tuple[str, str]:
        """Who an item's current access list is checked for
        (`source_access.current_access_admits`): `reader`, and with none `bot`. A
        permission recheck's outcome holds for this pair alone."""
        return self.reader, self.bot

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
        """`admits`'s read. A grant that could not be verified leaves the leg out, listed
        `unavailable: reach_unverified`, and the gate's mark of it reaches the request
        through the private work a read with a mirror runs its legs in
        (`fail_closed.keeping_unverified`)."""
        try:
            # Outside the audience the namespace is refused with no grant read, a bot's
            # working namespace too, which the gate admits: `cut_for_audience` tells a
            # namespace the caller reads from one it does not.
            if self.narrowed and not await self._audience_reads(namespace):
                return False
            with keeping_unverified():
                return await authz.row_reach(self.org, namespace, role)
        except Exception as e:  # noqa: BLE001 — an unreadable reach refuses the leg, never serves it
            log.warning("live reach unreadable: %s", type(e).__name__)
            return None

    async def cut_for_audience(self, namespace: str) -> bool:
        """Whether the request's audience, and not the caller, keeps `namespace` from the
        read: `admits` refused it under a narrowing audience, and the whole gate
        (`authz.row_reach`) admits it for the caller alone (`reach.caller_only`). Such a
        namespace is noted withheld (`reach.note_withheld`), so the request's
        `loom.read.audience` tick reads `withheld`, not `served`. Read once per namespace
        for the request, as `admits` is; a check that raises answers False."""
        if not self.narrowed or await self.admits(namespace) is not False:
            return False
        read = self._cuts.get(namespace)
        if read is None:
            read = self._cuts[namespace] = asyncio.create_task(self._read_cut(namespace))
        return await asyncio.shield(read)

    async def _read_cut(self, namespace: str) -> bool:
        try:
            # Not kept through private work: the call reads nothing in `namespace` either
            # way, and an unverified check answers `not_found` as for one it does not read.
            with auth_reach.caller_only(auth_reach.current()):
                reads = await authz.row_reach(self.org, namespace, Role.VIEWER)
        except Exception as e:  # noqa: BLE001 — an unread cut answers as a namespace the caller cannot read
            log.warning("live reach: the audience's cut unreadable: %s", type(e).__name__)
            return False
        if not reads:
            return False
        # One the narrowed gate noted for its default label keeps that reason.
        if namespace not in auth_reach.withheld_namespaces():
            auth_reach.note_withheld(namespace)
        return True

    async def view(self) -> ReachView | None:
        """Whom the request reads as, for `identity_for`: the person, whether this is
        their own sign-in session (`signed_in_subject` is the person), and the creator of a
        personal agent token that carries `live_accounts`, compared by login handle, the
        spelling a connected account's owner is stored under. The bound request reads each
        handle once (`reach.login_handle`), for its connected-account check too. Built once
        for the request, also when legs ask at once; None when the directory could not be
        read."""
        if self._view is None:
            self._view = asyncio.create_task(self._read_view())
        return await asyncio.shield(self._view)

    async def _read_view(self) -> ReachView | None:
        try:
            person = await self._login_handle(self.person)
            session = await self._login_handle(self.signed_in_subject) if person else ""
            creator = await self._login_handle(self.live_creator)
        except Exception as e:  # noqa: BLE001 — a person who cannot be named runs no leg as them
            log.warning("live reach: the person could not be read: %s", type(e).__name__)
            return None
        return ReachView(
            mode=self.mode,
            person=person,
            bot=self.acting_bot,
            delegation_id=self.delegation_id,
            audience=self.audience,
            signed_in=bool(session) and session == person,
            live_creator=creator,
        )

    async def _login_handle(self, subject: str) -> str:
        return await auth_reach.login_handle(self.org, subject) if subject else ""

    async def _audience_reads(self, namespace: str) -> bool:
        bound = auth_reach.current()
        if bound is None:
            return False
        return bool(await auth_reach.audience_allows(self.org, [namespace], bound.audience))

    async def audience_admits(self, namespace: str, audience: Sequence[str]) -> bool | None:
        """Whether the caller is in an operation's `audience` on `namespace`: an empty
        audience admits; `role:<writer|admin>` admits a caller holding that role there;
        `subject:<s>` admits the caller whose subject is `s`. None when no entry admits
        and a role could not be verified. Under an audience that narrows the request only
        an empty audience admits: the audience reads as a viewer and is no subject, so the
        caller's own role or subject never opens an operation to it."""
        if not audience:
            return True
        if self.narrowed:
            return False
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
