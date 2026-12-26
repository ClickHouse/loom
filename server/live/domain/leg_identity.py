"""Whom a live leg runs as, by its credential mode: the one identity rule of the live plane.

A `service` or `none` leg reads as its registration, for every caller its reach admits. A
`connected` leg reads one person's own account, so it runs only for that person: in their
own sign-in session, or under the personal agent token they minted for their own agent
with the signed `live_accounts` claim (or that token's assistant answer token, which keeps
the claim), the check every other reader of a connected account makes
(`connected_accounts.reading_subject`). Any other token is neither: one with no
sign-in session, one a person minted without that claim (a Standard token, or a personal
token minted with it off or by a server that does not sign it), a delegation, which lets a
bot read what the person reads in Loom but never drive their account, and a trusted caller
acting for them, which names a person without their consent. An `obo` leg reads as a
person through a grant signed for each call (`server.live.domain.hop_grant`), so it runs
only when a person stands behind the request with their consent: their own sign-in
session, their personal agent token with `live_accounts`, or a bot holding their
delegation.

The broker asks before a leg's credential is used, and the leg's runner reads only the
answer (`LegContext.identity`), never the request's token or reach. Pure.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

if TYPE_CHECKING:
    from server.live.domain.model import CredentialMode

# The credential modes that read as one person.
PERSON_MODES: Final = frozenset({"connected", "obo"})

# Why a person's leg does not run: `owner` for a request that carries a person but is
# neither the account owner's own session nor their personal agent token with
# `live_accounts`, `identity` for one with no person or no consent.
LegSkip = Literal["", "identity", "owner"]


@dataclass(frozen=True, slots=True)
class LegIdentity:
    """Whether a leg runs, and as whom: what its runner, and the grant an `obo` leg sends,
    name."""

    run: bool
    # Set when `run` is False.
    reason: LegSkip = ""
    # The person's login handle; '' on a `service` or `none` leg.
    person: str = ""
    # The bot reading for the person, by name (`agents.bot_of`); '' in a person's own
    # session and on a `connected` leg.
    bot: str = ""
    # Whom the answer reaches (`Audience.wire`); '' for the caller alone.
    audience: str = ""


# The identity of a `service` or `none` leg.
SERVICE: Final = LegIdentity(run=True)


@dataclass(frozen=True, slots=True)
class ReachView:
    """The request's reach (`server.auth.reach.Reach`) as `identity_for` reads it, with the
    person by login handle, the spelling a connected account's owner is stored under."""

    # own, delegated, strict or attribution; '' with no reach bound.
    mode: str = ""
    person: str = ""
    # The bot behind the call, by name (`Reach.bot`); '' for a person's own session.
    bot: str = ""
    # The consent a delegated bot reads under.
    delegation_id: str = ""
    audience: str = ""
    # The request is the person's own sign-in session (`signed_in_subject`, the line
    # `connected_accounts.own_subject` holds). A token with no sign-in session, one a
    # person minted, one reading as its creator, a bot's and one reading as another user
    # are not.
    signed_in: bool = False
    # The creator of a personal agent token that carries `live_accounts`, or of its
    # assistant answer token (`live_accounts_subject`), by login handle: the person it
    # reads live accounts as. '' for every other request, a person's own sign-in session
    # and a token whose creator gave it no `live_accounts` included.
    live_creator: str = ""


def account_owner(reach: ReachView) -> str:
    """Whose own account a request reads, by login handle: its person, or the creator of
    their personal agent token that carries `live_accounts`; '' for neither. A mapped
    operation reads each caller's own account, so its legs ask `identity_for` with this
    as the owner."""
    return reach.person or reach.live_creator


def identity_for(mode: CredentialMode, reach: ReachView, *, owner: str) -> LegIdentity:
    """How a leg of credential mode `mode` runs for `reach`; `owner` is a `connected`
    account's owner, by login handle. First match wins:

    - `service`, `none`: runs.
    - `connected`: runs in the owner's own sign-in session, and under the owner's
      personal agent token that carries `live_accounts`, with no bot either way; is
      skipped with `owner` for any other request that carries a person (another person,
      another person's personal agent token, or the owner through another token, a
      delegation or acting-for), and with `identity` for one that carries none.
    - `obo`: runs in a person's own sign-in session, with no bot; under a person's
      personal agent token that carries `live_accounts`, with that token as the bot; and
      for a bot holding a person's delegation; is skipped with `identity` otherwise (a bot
      alone, another token of the person, or acting for a person who gave no consent).
    """
    if mode not in PERSON_MODES:
        return SERVICE
    own = reach.mode == "own" and reach.signed_in and not reach.bot and bool(reach.person)
    # The token is the person's own agent's, signed to read their live accounts.
    agent = reach.mode == "own" and not reach.signed_in and bool(reach.live_creator)
    if mode == "connected":
        if own and reach.person == owner:
            return LegIdentity(run=True, person=owner, audience=reach.audience)
        if agent and reach.live_creator == owner:
            return LegIdentity(run=True, person=owner, audience=reach.audience)
        carries = reach.person or reach.live_creator
        return LegIdentity(run=False, reason="owner" if carries else "identity")
    if own:
        return LegIdentity(run=True, person=reach.person, audience=reach.audience)
    if agent:
        return LegIdentity(
            run=True, person=reach.live_creator, bot=reach.bot, audience=reach.audience
        )
    if reach.mode == "delegated" and reach.delegation_id and reach.person and reach.bot:
        return LegIdentity(
            run=True,
            person=reach.person,
            bot=reach.bot,
            audience=reach.audience,
        )
    return LegIdentity(run=False, reason="identity")
