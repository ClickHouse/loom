"""Answer a conversation for everyone in it: name who will read every answer
(`Agent.with_audience`), check a private conversation's members before answering under
a group (`MembershipCheck.check_members`), pick the audience (`choose_audience`), and
tell the asker when sources were left out for the others (`asker_note`).

A content read under an audience serves only what both the caller and the audience may
read, and echoes the audience; an answer without the echo was not narrowed, and the
transport raises `NotAppliedError` for it.
"""

from __future__ import annotations

import os
import time
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from loom.credentials import _header_text

if TYPE_CHECKING:
    from types import TracebackType

    from loom.agent import Agent

#: What a reply tells the person who asked when it left out sources they can read
#: because not everyone in the conversation can (`asker_note`).
WITHHELD_FOR_AUDIENCE = (
    "Some sources you can read were left out because not everyone here can read them. "
    "Ask me in a direct message to include them."
)
#: The longest `membership_cache_s`: someone who left the group stops counting within it.
MAX_MEMBERSHIP_CACHE_S = 600
#: The default `membership_cache_s`.
DEFAULT_MEMBERSHIP_CACHE_S = 600
# Cached answers one MembershipCheck keeps; past it the oldest goes first.
_CACHED_ANSWERS = 1024
# The coverage states of a leg that searched less than it would have.
_NARROWED_LEG_STATES = frozenset({"skipped", "partial"})

# The open scopes, innermost last: a ContextVar, so each task and each thread holds its own.
_SCOPES: ContextVar[tuple[AudienceScope, ...]] = ContextVar("loom_audience", default=())


def configured_audience(given: str | None) -> str:
    """The audience a client is built with: `given`, else `LOOM_AUDIENCE` when `given`
    is None; '' for none."""
    return (os.environ.get("LOOM_AUDIENCE", "") if given is None else given).strip()


def scoped_audience(transport: object) -> str:
    """The audience of the innermost open `AudienceScope` of `transport`; '' outside one."""
    for scope in reversed(_SCOPES.get()):
        if scope._transport is transport:
            return scope.audience
    return ""


class AudienceScope:
    """A block whose calls name who will read every answer: each request the transport
    sends inside it where the client's own audience goes (op calls, downloads and the
    assistant's chat) carries the audience as `X-Loom-Audience`, but a call that names
    that header itself. Nested scopes: the innermost wins. A `with` and an `async with`
    block alike; `Agent.with_audience` makes one. One scope may be entered by several
    tasks at once: each block opens and ends in its own task's scopes."""

    def __init__(self, transport: object, audience: str) -> None:
        # None too: `choose_audience` answers it when the asker is answered alone.
        audience = audience.strip() if isinstance(audience, str) else ""
        if not audience or not _header_text(audience):
            raise ValueError(
                "with_audience: the audience is group:<id>, everyone, public or "
                "user:<person>, in printable ASCII"
            )
        self.audience = audience
        self._transport = transport

    def __enter__(self) -> AudienceScope:
        _SCOPES.set((*_SCOPES.get(), self))
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        # Blocks end innermost first within a task, so this block's entry is the last of
        # the task's scopes; the object keeps no per-task token to reset to.
        scopes = _SCOPES.get()
        if not scopes or scopes[-1] is not self:
            raise RuntimeError("with_audience: a block ended outside the task that opened it")
        _SCOPES.set(scopes[:-1])

    async def __aenter__(self) -> AudienceScope:
        return self.__enter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.__exit__(exc_type, exc, tb)


class MembershipCheck:
    """`identity.members_in` for a bot registered with audience groups (`Agent.audience`).

    An answer is kept `membership_cache_s` seconds (0 to 600) for the exact set of
    persons asked: a newcomer to the conversation changes the set, so it is asked
    again. A refused or failed check is never kept."""

    def __init__(
        self, agent: Agent, *, membership_cache_s: float = DEFAULT_MEMBERSHIP_CACHE_S
    ) -> None:
        if not 0 <= membership_cache_s <= MAX_MEMBERSHIP_CACHE_S:
            raise ValueError(
                f"membership_cache_s is 0 to {MAX_MEMBERSHIP_CACHE_S} seconds, "
                f"got {membership_cache_s!r}"
            )
        self._agent = agent
        self.membership_cache_s = membership_cache_s
        self._answers: dict[tuple[str, frozenset[str]], tuple[float, bool]] = {}

    async def check_members(self, group: str, persons: Sequence[str]) -> bool:
        """Whether every one of `persons` (emails, Loom subjects or `user:<id>`) is a
        member of `group` (`group:<id>`, one this bot is registered for). False when one
        is not, or names no Loom identity. One check takes 1 to 1,000 persons: a larger
        conversation splits them and is all in only when every part is. Raises the SDK's
        error for a refusal (`AuthInsufficient` for a group the bot is not registered for),
        a list past the bound, a rate limit or an unavailable server; the caller falls back
        to an open audience then (`choose_audience` with `members_ok=None`)."""
        if isinstance(persons, str):
            raise TypeError("check_members: persons is a list of persons, not one string")
        key = (group, frozenset(persons))
        hit = self._answers.get(key)
        if hit is not None and time.monotonic() - hit[0] < self.membership_cache_s:
            return hit[1]
        asked_at = time.monotonic()
        answer = await self._agent.call(
            "identity.members_in", {"group": group, "persons": list(dict.fromkeys(persons))}
        )
        members = bool(answer.get("all_members"))
        if self.membership_cache_s > 0:
            self._keep(key, asked_at, members)
        return members

    def _keep(self, key: tuple[str, frozenset[str]], asked_at: float, members: bool) -> None:
        self._answers.pop(key, None)
        if len(self._answers) >= _CACHED_ANSWERS:
            fresh = asked_at - self.membership_cache_s
            self._answers = {k: v for k, v in self._answers.items() if v[0] > fresh}
        while len(self._answers) >= _CACHED_ANSWERS:
            del self._answers[next(iter(self._answers))]
        self._answers[key] = (asked_at, members)


def choose_audience(
    *,
    group: str,
    members_ok: bool | None,
    open_principal: str | None,
    conversation_public: bool,
) -> str | None:
    """The audience to answer a conversation under. A public conversation is answered
    for `open_principal` (for example `everyone` inside the org) with no membership
    check; a private one under `group` only when the check said every member is in it
    (`members_ok` True). Otherwise, when a member is not (False) or the check failed
    (None), for `open_principal` again. None: answer the asker alone, in private."""
    if conversation_public:
        return open_principal
    if members_ok is True:
        return group
    return open_principal


def asker_note(reply: Mapping[str, Any]) -> str | None:
    """`WITHHELD_FOR_AUDIENCE` when the reply left out something the caller may read
    because of its audience (its `coverage.withheld` counts `audience` or `label`
    items), or a leg of it was skipped or partial for the audience; else None."""
    coverage = reply.get("coverage") if isinstance(reply, Mapping) else None
    if not isinstance(coverage, Mapping):
        return None
    withheld = coverage.get("withheld")
    if isinstance(withheld, Mapping) and any(
        isinstance(withheld.get(k), int) and withheld[k] > 0 for k in ("audience", "label")
    ):
        return WITHHELD_FOR_AUDIENCE
    for leg in coverage.get("legs") or ():
        if (
            isinstance(leg, Mapping)
            and leg.get("state") in _NARROWED_LEG_STATES
            and leg.get("reason") == "audience"
        ):
            return WITHHELD_FOR_AUDIENCE
    return None


class AudienceCoverage:
    """What a reply's coverage tells the person who asked (`Agent.coverage`)."""

    asker_note = staticmethod(asker_note)


__all__ = [
    "DEFAULT_MEMBERSHIP_CACHE_S",
    "MAX_MEMBERSHIP_CACHE_S",
    "WITHHELD_FOR_AUDIENCE",
    "AudienceCoverage",
    "AudienceScope",
    "MembershipCheck",
    "asker_note",
    "choose_audience",
    "scoped_audience",
]
