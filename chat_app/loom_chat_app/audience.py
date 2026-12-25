"""Whom an answer in a conversation is read for, and where it goes.

`resolve` picks the audience and the delivery by the first rule that holds:

1. a direct conversation is answered in its thread under the asker's own reach;
2. one with a guest goes to the asker alone, in a direct message;
3. a public conversation is read under `audience.workspace`;
4. a private conversation `audience.map` lists is read under its group, once
   `MembershipCheck` found every member in it;
5. any other private conversation follows `audience.private`: the asker alone, or the
   principal it names.

A map entry that is not used, because the conversation is public or its check failed,
falls back to the rule after it and never to its group. A group with full members of the
workspace outside it (`GroupCheck`) is not used for a private conversation, and a public
one is read under `everyone` instead unless `audience.public_while_incomplete` keeps it.
Each fallback narrows what an answer may reach, or sends it to the asker alone.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal

from loom_chat_app import logs
from loom_chat_app.adapters.base import Adapter, ConversationRef, Person, PlatformError
from loom_chat_app.admission import ConversationFacts
from loom_chat_app.config import ASKER, AudienceConfig, LoomConfig, is_group
from loom_chat_app.loom_client import AnswerResult, LoomClient, LoomFailure
from loom_chat_app.store.base import Delivery, Store
from loom_chat_app.ttl_cache import TtlCache

# Persons per `identity.members_in` call, within its bound.
MEMBERS_IN_CHUNK: Final = 500
# Loom answers one boolean per call, so the group count halves a list with someone
# outside until each such person stands alone: about 2 * log2(500), 18 calls, per
# outside person. The count stops at this many of them.
OUTSIDE_CAP: Final = 50
# After its first `COUNT_BURST` calls, the group count makes one every `COUNT_PACE_S`,
# 20 a minute: a third of Loom's default limit of membership checks per caller, so the
# turns' membership checks keep the rest of the bot's budget while a count runs.
COUNT_BURST: Final = 20
COUNT_PACE_S: Final = 3.0
# How long the turns' path waits after a directory read it started before the next.
DIRECTORY_RETRY_S: Final = 60.0
# How many persons the directory does not hold are looked up at once.
LOOKUPS_AT_ONCE: Final = 8
_CACHE_MAX: Final = 10_000

Rule = Literal["direct", "guests", "workspace", "map", "private", "asker", "group_incomplete"]


@dataclass(frozen=True)
class Resolution:
    audience: str | None  # None: the asker's own reach, no audience sent
    delivery: Delivery
    fallback: bool  # `audience.map` lists the conversation, and the entry was not used
    rule: Rule


@dataclass(frozen=True)
class MemberResult:
    ok: bool
    reason: Literal["ok", "became_public", "outside_member", "unmapped_member", "lookup_failed"]


@dataclass(frozen=True)
class GroupState:
    """How many full members of the workspace are outside a group."""

    outside: int
    capped: bool = False  # the count stopped at `OUTSIDE_CAP`
    checked: bool = True  # False until a count was read: the group counts as incomplete

    @property
    def count(self) -> str:
        return f"{OUTSIDE_CAP} or more" if self.capped else str(self.outside)


UNCHECKED: Final = GroupState(1, checked=False)


def _incomplete(group: str, groups: Mapping[str, GroupState]) -> bool:
    return groups.get(group, UNCHECKED).outside > 0


def resolve(
    facts: ConversationFacts,
    conversation: str,
    *,
    cfg: AudienceConfig,
    member: MemberResult | None,
    groups: Mapping[str, GroupState],
) -> Resolution:
    """The rules above, for an admitted conversation: `member` is the membership check of
    a mapped private conversation (None when none ran), `groups` each group's count."""
    if facts.kind == "direct":
        return Resolution(None, "thread", False, "direct")
    if facts.has_guests:
        return Resolution(None, "asker", False, "guests")
    mapped = conversation in cfg.map
    if facts.kind == "public":
        audience = cfg.workspace
        if (
            is_group(audience)
            and _incomplete(audience, groups)
            and cfg.public_while_incomplete == "everyone"
        ):
            audience = "everyone"
        return Resolution(audience, "thread", mapped, "workspace")
    if mapped and member is not None and member.ok:
        return Resolution(cfg.map[conversation], "thread", False, "map")
    if cfg.private == ASKER:
        return Resolution(None, "asker", mapped, "asker")
    if is_group(cfg.private) and _incomplete(cfg.private, groups):
        return Resolution(None, "asker", mapped, "group_incomplete")
    return Resolution(cfg.private, "thread", mapped, "private")


def echo_ok(answer: AnswerResult, res: Resolution, loom: LoomConfig) -> bool:
    """Whether the answer was read for the audience asked for, as Loom echoes it, and
    read no namespace outside the answer set. An answer that names no namespace read
    its home one alone."""
    if res.audience is not None and answer.audience != res.audience:
        return False
    read = answer.namespaces_read or (loom.namespace,)
    return set(read) <= {loom.namespace, *loom.namespaces}


def withheld_note_due(answer: AnswerResult, res: Resolution) -> bool:
    """Whether Loom left out something the asker may read and the audience may not: its
    coverage counts items withheld for the audience or a label, or a source it skipped
    for the audience. The coverage counts only what the asker may read, so an asker with
    nothing more never gets the note; and a direct conversation has no other reader."""
    if res.rule == "direct":
        return False
    coverage = answer.coverage or {}
    withheld = coverage.get("withheld")
    counts = withheld if isinstance(withheld, Mapping) else {}
    if any(_as_count(counts.get(reason)) > 0 for reason in ("audience", "label")):
        return True
    legs = coverage.get("legs")
    return any(
        isinstance(leg, Mapping)
        and leg.get("state") == "skipped"
        and leg.get("reason") == "audience"
        for leg in (legs if isinstance(legs, list) else ())
    )


def _as_count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


class Directory:
    """The workspace's people and the conversations' members, per process.

    The people come from the platform's directory, read every `audience.group_check_s`.
    On the turns' path the read runs in the background, so no turn waits for the whole
    directory: a person is served as the last read found them while it is under two
    periods old, and one it does not hold, or every one before a read succeeded, is
    looked up alone, `LOOKUPS_AT_ONCE` at a time, and kept `membership_cache_s`. A
    conversation's members are kept `membership_cache_s`."""

    def __init__(
        self,
        adapter: Adapter,
        cfg: AudienceConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._adapter = adapter
        self._refresh_s = float(cfg.group_check_s)
        self._clock = clock
        self._people: dict[str, Person] = {}
        self._read_at = -math.inf  # when the last read succeeded
        self._next_at = 0.0  # when the turns' path may start the next read
        self._reading: asyncio.Task[None] | None = None
        self._persons: TtlCache[str, Person] = TtlCache(
            cfg.membership_cache_s, _CACHE_MAX, clock=clock
        )
        self._members: TtlCache[ConversationRef, tuple[str, ...]] = TtlCache(
            cfg.membership_cache_s, _CACHE_MAX, clock=clock
        )

    async def everyone(self) -> list[Person]:
        """Every person of the workspace, the directory read again when it is due;
        `PlatformError` when that read fails, whichever caller started it."""
        if self._clock() - self._read_at >= self._refresh_s:
            await asyncio.shield(self._read())
        return list(self._people.values())

    async def members(self, ref: ConversationRef, *, fresh: bool = False) -> list[Person]:
        """The conversation's members, as kept or, when `fresh`, as the platform answers
        now; `PlatformError` when a lookup fails."""
        ids = None if fresh else self._members.get(ref)
        if ids is None:
            ids = tuple(await self._adapter.members(ref))
            self._members.put(ref, ids)
        found = {user_id: held for user_id in ids if (held := self._held(user_id)) is not None}
        missing = [user_id for user_id in ids if user_id not in found]
        for i in range(0, len(missing), LOOKUPS_AT_ONCE):
            batch = missing[i : i + LOOKUPS_AT_ONCE]
            looked_up = await asyncio.gather(*map(self._look_up, batch), return_exceptions=True)
            for user_id, person in zip(batch, looked_up, strict=True):
                if isinstance(person, BaseException):
                    raise person
                found[user_id] = person
        return [found[user_id] for user_id in ids]

    def _held(self, user_id: str) -> Person | None:
        """The person as the last read found them, starting the next read in the
        background once one is due, else as a lookup kept them."""
        age = self._clock() - self._read_at
        if age >= self._refresh_s and self._clock() >= self._next_at:
            self._read()
        held = self._people.get(user_id) if age < 2 * self._refresh_s else None
        return held or self._persons.get(user_id)

    async def _look_up(self, user_id: str) -> Person:
        found = await self._adapter.person(user_id)
        self._persons.put(user_id, found)
        return found

    def _read(self) -> asyncio.Task[None]:
        """The read in flight, or a new one. A failed read is logged however it started,
        and raised to whoever awaits it."""
        if self._reading is None or self._reading.done():
            self._next_at = self._clock() + DIRECTORY_RETRY_S
            self._reading = asyncio.create_task(self._fill())
            self._reading.add_done_callback(_log_failed_read)
        return self._reading

    async def _fill(self) -> None:
        people = await self._adapter.everyone()
        self._people = {p.user_id: p for p in people}
        self._read_at = self._clock()


def _log_failed_read(read: asyncio.Task[None]) -> None:
    if read.cancelled() or (e := read.exception()) is None:
        return
    logs.warning(
        "directory_read_failed", error=e.code if isinstance(e, PlatformError) else type(e).__name__
    )


_LOOKUP_FAILED: Final = MemberResult(False, "lookup_failed")


def _verified(person: Person) -> str:
    """The person's email when the platform confirmed it, else ''."""
    return person.email.strip() if person.email_verified else ""


class MembershipCheck:
    """Whether every person in a mapped private conversation is a member of its group,
    kept `audience.membership_cache_s` per conversation and group. A check reads the
    members afresh, so what it keeps is never older than that; a failed check is never
    kept."""

    def __init__(
        self,
        adapter: Adapter,
        directory: Directory,
        loom: LoomClient,
        cfg: AudienceConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._adapter = adapter
        self._directory = directory
        self._loom = loom
        self._results: TtlCache[tuple[ConversationRef, str], MemberResult] = TtlCache(
            cfg.membership_cache_s, _CACHE_MAX, clock=clock
        )

    async def check(self, ref: ConversationRef, group: str, *, request_id: str) -> MemberResult:
        """`ok`; `became_public` for a conversation now public; `unmapped_member` when a
        person has no verified email; `outside_member` when Loom finds one outside the
        group or names none; `lookup_failed` when the platform or Loom did not answer."""
        if (kept := self._results.get((ref, group))) is not None:
            return kept
        try:
            result = await self._check(ref, group, request_id)
        except (PlatformError, LoomFailure) as e:
            logs.warning("membership_check_failed", error=e.code, request_id=request_id)
            return _LOOKUP_FAILED
        self._results.put((ref, group), result)
        return result

    async def _check(self, ref: ConversationRef, group: str, request_id: str) -> MemberResult:
        if (await self._adapter.conversation(ref)).kind == "public":
            return MemberResult(False, "became_public")
        members = await self._directory.members(ref, fresh=True)
        people = [p for p in members if not (p.is_bot or p.deactivated)]
        emails = [_verified(p) for p in people]
        if not all(emails):
            return MemberResult(False, "unmapped_member")
        for chunk in _chunks(emails):
            if not await self._loom.members_in(group, chunk, request_id=request_id):
                return MemberResult(False, "outside_member")
        return MemberResult(True, "ok")


def _chunks(emails: Sequence[str]) -> list[Sequence[str]]:
    return [emails[i : i + MEMBERS_IN_CHUNK] for i in range(0, len(emails), MEMBERS_IN_CHUNK)]


def _result_key(group: str) -> str:
    return f"group_check:{group}"


class GroupCheck:
    """How many full members of the workspace, neither guests, bots nor deactivated, are
    outside each group `audience.workspace` or `audience.private` names: one without a
    verified email counts as outside. One replica counts each group per
    `audience.group_check_s` and stores the count; every replica reads it."""

    def __init__(
        self,
        cfg: AudienceConfig,
        store: Store,
        directory: Directory,
        loom: LoomClient,
        *,
        holder: str,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self._cfg = cfg
        self._store = store
        self._directory = directory
        self._loom = loom
        self._holder = holder
        self._sleep = sleep

    async def run(self, *, request_id: str) -> None:
        """Count each group this replica holds the period's lease for, and store it. A
        count that fails is logged and its lease dropped, so the next pass of any
        replica counts it again."""
        for group in self._cfg.groups():
            lease = f"group_check_lease:{group}"
            if not await self._store.meta_lease(lease, self._holder, self._cfg.group_check_s):
                continue
            try:
                state = await self._count(group, lease, request_id)
            except (PlatformError, LoomFailure) as e:
                logs.warning("group_check_failed", error=e.code, request_id=request_id)
                await self._store.meta_delete(lease)
                continue
            if state is None:
                continue
            checked_at = datetime.now(UTC).isoformat()
            row = {"outside": state.outside, "capped": state.capped, "checked_at": checked_at}
            await self._store.meta_put(_result_key(group), json.dumps(row))

    async def states(self) -> dict[str, GroupState]:
        """Each group's last stored count; `UNCHECKED` for one never counted or unread."""
        return {group: await self._state(group) for group in self._cfg.groups()}

    async def _state(self, group: str) -> GroupState:
        stored = await self._store.meta_get(_result_key(group))
        try:
            row = json.loads(stored) if stored is not None else None
        except ValueError:
            row = None
        if not isinstance(row, dict) or not isinstance(row.get("outside"), int):
            return UNCHECKED
        return GroupState(row["outside"], row.get("capped") is True)

    async def _count(self, group: str, lease: str, request_id: str) -> GroupState | None:
        """The group's count; None when another replica took the period's lease. A paced
        call first renews the lease, so no replica starts a second count of the group
        while this one runs."""
        full = [
            p
            for p in await self._directory.everyone()
            if not (p.is_guest or p.is_bot or p.deactivated or p.external)
        ]
        emails = [_verified(p) for p in full]
        outside = emails.count("")
        pending = _chunks([email for email in emails if email])
        calls = 0
        while pending and outside < OUTSIDE_CAP:
            if calls >= COUNT_BURST:
                await self._sleep(COUNT_PACE_S)
                if not await self._store.meta_renew(lease, self._holder):
                    return None
            calls += 1
            chunk = pending.pop()
            if await self._loom.members_in(group, chunk, request_id=request_id):
                continue
            if len(chunk) == 1:
                outside += 1
                continue
            half = len(chunk) // 2
            pending += [chunk[half:], chunk[:half]]
        return GroupState(min(outside, OUTSIDE_CAP), capped=outside >= OUTSIDE_CAP)


# The public conversations the map lists, as JSON, and the lease of the period that reads them.
_MAP_KEY: Final = "map_check"
_MAP_LEASE: Final = "map_check_lease"


class MapCheck:
    """Which conversations `audience.map` lists are public: the map is never used for
    one, and readiness warns of each and alerts the owner. One replica per
    `audience.group_check_s` reads every listed conversation and stores the set, a
    conversation it cannot read kept as it was last found. Every replica reads the set,
    so each warns and settles the owner's alerts from the same fact."""

    def __init__(self, cfg: AudienceConfig, store: Store, adapter: Adapter, *, holder: str) -> None:
        self._cfg = cfg
        self._store = store
        self._adapter = adapter
        self._holder = holder

    async def run(self) -> None:
        """Read the map's conversations and store the public ones, when this replica
        takes the period's lease."""
        if not await self._store.meta_lease(_MAP_LEASE, self._holder, self._cfg.group_check_s):
            return
        public = set(await self.public())
        for conversation in self._cfg.map:
            try:
                info = await self._adapter.conversation(ConversationRef("", conversation))
            except PlatformError as e:
                logs.warning("audience_map_read_failed", error=e.code)
                continue
            if info.kind == "public":
                public.add(conversation)
            else:
                public.discard(conversation)
        await self._store.meta_put(_MAP_KEY, json.dumps(sorted(public & self._cfg.map.keys())))

    async def public(self) -> list[str]:
        """The listed conversations last found public, as stored."""
        stored = await self._store.meta_get(_MAP_KEY)
        try:
            found = json.loads(stored) if stored is not None else []
        except ValueError:
            found = []
        return [c for c in found if isinstance(c, str)] if isinstance(found, list) else []
