"""Open decisions whose owner left: the worklist kind that lists them for reassignment and
the count the decision cascade's gauge reads (docs/architecture/decision-lineage.md, Owners
who left).

The directory's deactivated and removed people (`scim.inactive`) give their person keys
through the one place a person resolves (`decision_filters.person_keys`), RESOLVE_AT_ONCE
people at a time; one read per org at a time, kept for `runtime_overrides_refresh_seconds`
from when it started and never kept when it fails. A decision whose owner tag holds one of
those keys and that is still open (`store.decision_owners`) waits for a new owner: the
worklist lists one entry per person and namespace with the count, and `aged_open` counts
the decisions whose owner left longer than `memory_decision_owner_inactive_alert_days` ago.
A decision stops counting once its own row's newest version names another owner, or once
it is no longer open."""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final

from server.auth import scim
from server.core.background import bounded_gather
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.memory.app.decision_filters import person_keys
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_people import read_people
from server.memory.domain.decision_schema import OWNER_TAG
from server.memory.domain.worklist import DECISION_OWNER_INACTIVE, Caller, Entry
from server.memory.store import decision_owners as store
from server.memory.store.records import active_decision_records
from server.settings import settings

# not a setting: the deactivated people one directory read takes, the most recently changed
# first; past it the kind's count is a floor
INACTIVE_MAX: Final = 10_000
# not a setting: the people whose keys are resolved at once, each a directory read
RESOLVE_AT_ONCE: Final = 16
# The label of an entry whose decision names no owner it could read.
UNNAMED: Final = "Owner who left"


@dataclass(frozen=True, slots=True)
class Inactive:
    keys: tuple[str, ...]  # the person keys the account held
    since: datetime  # aware UTC: when its directory row last changed, which a deactivation does


@dataclass(frozen=True, slots=True)
class InactiveOwners:
    """The deactivated and removed people of an org who hold person keys, and whether the
    directory held more than one read takes."""

    people: tuple[Inactive, ...] = ()
    capped: bool = False
    # Each person's owner tags, to the person's number: its place in `people` from 1.
    owner_tags: Mapping[str, int] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        tags = {f"{OWNER_TAG}{k}": n for n, p in enumerate(self.people, 1) for k in p.keys}
        object.__setattr__(self, "owner_tags", tags)


_inactive: TtlCache[str, InactiveOwners] = TtlCache(
    lambda: float(settings.runtime_overrides_refresh_seconds),
    name="memory.inactive_owners",
    maxsize=1_000,
)
# The org's directory read under way, which the callers that ask meanwhile share.
_reading: SingleFlight[str, InactiveOwners] = SingleFlight()


async def inactive_keys(org: str) -> InactiveOwners:
    """The deactivated and removed people of `org` who hold person keys, read once per
    `runtime_overrides_refresh_seconds`, and once at a time. Raises when the directory
    cannot be read: no answer then claims that an owner left, or that none did."""
    found = _inactive.get(org)
    if found is not None:
        return found
    return await _reading.run(org, lambda: _read_inactive(org))


async def _read_inactive(org: str) -> InactiveOwners:
    generation, started = _inactive.generation, time.monotonic()
    users = await scim.inactive(org, INACTIVE_MAX + 1)
    kept = users[:INACTIVE_MAX]
    keys = await bounded_gather(RESOLVE_AT_ONCE, [person_keys(org, email) for email, _ in kept])
    found = InactiveOwners(
        tuple(
            Inactive(tuple(k), as_aware_utc(since))
            for (_, since), k in zip(kept, keys, strict=True)
            if k
        ),
        capped=len(users) > INACTIVE_MAX,
    )
    _inactive.put(org, found, started=started, generation=generation)
    return found


async def owners_inactive(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The worklist's `decision_owner_inactive` kind: one entry per person whose account
    left and who owns open decisions in `namespace`, the oldest said decision first, each
    with the count in `open_count`, the oldest decision's said time in `waiting_since`, its
    key, writer agent and id in `target_key`, `agent` and `ref`, and the owner's name as
    that decision's record quotes it in `label`. The count is the people's, a floor when
    the directory held more than one read takes. The decisions are read under the
    request's label condition, so the kind's read is each caller's own. A directory read
    that fails fails the kind."""
    inactive = await inactive_keys(org)
    counts = await store.count_by_owner(org, namespace, inactive.owner_tags)
    listed = counts[:limit]
    names = await _quoted_owners(org, namespace, [c.oldest_key for c in listed]) if listed else {}
    entries = [
        Entry(
            kind=DECISION_OWNER_INACTIVE,
            target_kind="memory",
            target_key=c.oldest_key,
            agent=c.oldest_agent,
            # The row decision.review takes.
            ref=c.oldest_id,
            revision=None,
            state="open",
            label=names.get(c.oldest_key) or UNNAMED,
            waiting_since=to_naive_utc(c.oldest_at),
            open_count=c.open,
        )
        for c in listed
    ]
    return len(counts), inactive.capped, entries


async def _quoted_owners(org: str, namespace: str, keys: list[str]) -> Mapping[str, str]:
    """Each key's owner name as its active record quotes it; a key with none is left out."""
    names: dict[str, str] = {}
    for record in await active_decision_records(org, namespace, sorted(set(keys))):
        people = read_people(parse_record_json(record.record_json), writer_agent=record.identity[0])
        if people.owner is not None and record.memory_key not in names:
            names[record.memory_key] = people.owner.name
    return names


async def aged_open(org: str, now: datetime) -> int:
    """The open decisions of `org`, in every namespace, whose owner's account left longer
    than `memory_decision_owner_inactive_alert_days` before `now`: one directory read and,
    with someone who left that long ago, one statement over their tags alone."""
    inactive = await inactive_keys(org)
    cutoff = now - timedelta(days=settings.memory_decision_owner_inactive_alert_days)
    aged = {n for n, p in enumerate(inactive.people, 1) if p.since <= cutoff}
    if not aged:
        return 0
    tags = {t: n for t, n in inactive.owner_tags.items() if n in aged}
    return sum(c.open for c in await store.count_by_owner(org, None, tags))
