"""Open decisions whose owner left: the worklist kind that lists them for reassignment and
the count the decision cascade's gauge reads (docs/architecture/decision-lineage.md, Owners
who left).

The directory's deactivated and removed people (`scim.inactive`) are read once per SCIM
scope at a time, a read every org of the scope shares (under ClickHouse alone, every org),
and kept for `runtime_overrides_refresh_seconds` from when it started. Their person keys in
an org are those of the account each one's email names, deactivated or not
(`person_identity.identify_principals`), RESOLVE_CHUNK people to a directory statement, and
each chunk's are kept KEYS_KEPT_S once it is read, so a refresh resolves only the people who
left since, and a failed chunk leaves the chunks before it kept. The kept keys are bounded
(`memory.departed_keys`, five orgs' whole directory reads by default): past the bound the
least recently used are resolved again at their org's next refresh, and
`process_cache_entries` raises it. An org's people who left are kept as long as the
directory read they come from; a read that fails is never kept. A decision whose owner tag
holds one of those keys and that is still open (`store.decision_owners`) waits for a new
owner: the worklist lists one entry per person and namespace with the count, and
`aged_open` counts, by namespace, the decisions whose owner left longer than
`memory_decision_owner_inactive_alert_days` ago, over the orgs `gauge_orgs` lists. A
decision stops
counting once its own row's newest version names another owner, or once it is no longer
open."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import batched
from typing import Final, NamedTuple

from server.auth import revocation, scim
from server.core import org_registry
from server.core.datetimes import to_naive_utc
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.memory.app import person_identity
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_people import read_people
from server.memory.domain.decision_schema import OWNER_TAG
from server.memory.domain.worklist import DECISION_OWNER_INACTIVE, Caller, Entry
from server.memory.store import decision_owners as store
from server.memory.store.records import active_decision_records
from server.settings import settings

# not a setting: the deactivated people one directory read takes, the most recently changed
# first; past it the kind's count and the gauge's are floors
INACTIVE_MAX: Final = 10_000
# not a setting: the people whose keys one directory statement resolves
RESOLVE_CHUNK: Final = 1_000
# not a setting: how long a person's resolved keys are kept, so each refresh of the
# directory read resolves only the people who left since the last
KEYS_KEPT_S: Final = 3600.0
# The label of an entry whose decision names no owner it could read.
UNNAMED: Final = "Owner who left"


@dataclass(frozen=True, slots=True)
class Inactive:
    keys: tuple[str, ...]  # the person keys the account held
    # aware UTC: when its directory row last changed, which a deactivation does, and a
    # repeated deactivation or a later change of the row does again
    since: datetime


@dataclass(frozen=True, slots=True)
class InactiveOwners:
    """The deactivated and removed people of an org who hold person keys, whether the
    directory held more than one read takes, and each person's owner tags to the person's
    number (`owner_tags`)."""

    people: tuple[Inactive, ...] = ()
    capped: bool = False
    owner_tags: Mapping[str, int] = field(default_factory=dict)


class _Departed(NamedTuple):
    users: tuple[tuple[str, datetime], ...]  # (email, `Inactive.since`), most recent first
    capped: bool
    started: float  # monotonic: when the read started


def owner_tags(people: Sequence[Inactive]) -> dict[str, int]:
    """Each person's owner tags, to the person's number: its place in `people` from 1."""
    return {f"{OWNER_TAG}{k}": n for n, p in enumerate(people, 1) for k in p.keys}


def _refresh_s() -> float:
    return float(settings.runtime_overrides_refresh_seconds)


# The deactivated users of each SCIM scope (`revocation.scim_org`), and the read under way.
_departed: TtlCache[str, _Departed] = TtlCache(
    _refresh_s, name="memory.departed_users", maxsize=1_000
)
_reading_departed: SingleFlight[str, _Departed] = SingleFlight()
# Each (org, email)'s person keys: five orgs' whole directory reads by default.
_keys: TtlCache[tuple[str, str], tuple[str, ...]] = TtlCache(
    KEYS_KEPT_S, name="memory.departed_keys", maxsize=5 * INACTIVE_MAX
)
# Each org's people who left, and the org's read under way, which the callers that ask
# meanwhile share.
_inactive: TtlCache[str, InactiveOwners] = TtlCache(
    _refresh_s, name="memory.inactive_owners", maxsize=1_000
)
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
    generation = _inactive.generation
    # Every org of one SCIM scope reads the same users: under ClickHouse alone, the cell's.
    departed = await _departed_users(revocation.scim_org(org))
    keys = await _keys_of(org, [email for email, _ in departed.users])
    people = tuple(Inactive(keys[email], since) for email, since in departed.users if keys[email])
    found = InactiveOwners(people, departed.capped, owner_tags(people))
    _inactive.put(org, found, started=departed.started, generation=generation)
    return found


async def departed_people(org: str) -> tuple[dict[str, datetime], bool]:
    """The deactivated and removed people of `org`'s directory, each lower-cased email with
    when its directory row last changed (`Inactive.since`), and whether the directory held
    more than one read takes; read and kept as `inactive_keys` reads them. Raises when the
    directory cannot be read."""
    departed = await _departed_users(revocation.scim_org(org))
    people: dict[str, datetime] = {}
    for email, since in departed.users:
        people.setdefault(email.lower(), since)
    return people, departed.capped


async def _departed_users(scope: str) -> _Departed:
    found = _departed.get(scope)
    if found is not None:
        return found
    return await _reading_departed.run(scope, lambda: _read_departed(scope))


async def _read_departed(scope: str) -> _Departed:
    generation, started = _departed.generation, time.monotonic()
    users = await scim.inactive(scope, INACTIVE_MAX + 1)
    found = _Departed(tuple(users[:INACTIVE_MAX]), len(users) > INACTIVE_MAX, started)
    _departed.put(scope, found, started=started, generation=generation)
    return found


async def _keys_of(org: str, emails: Sequence[str]) -> dict[str, tuple[str, ...]]:
    """Each of `emails`' person keys in `org`: the kept ones, and the rest resolved
    RESOLVE_CHUNK to a statement, each chunk's kept as soon as it is read."""
    keys = {email: k for email in emails if (k := _keys.get((org, email))) is not None}
    missing = list(dict.fromkeys(email for email in emails if email not in keys))
    for chunk in batched(missing, RESOLVE_CHUNK):
        started = time.monotonic()
        found = await person_identity.identify_principals(org, chunk, include_inactive=True)
        for email in chunk:
            keys[email] = found[email].keys
            _keys.put((org, email), keys[email], started=started)
    return keys


async def owners_inactive(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The worklist's `decision_owner_inactive` kind: one entry per person whose account
    left and who owns open decisions in `namespace`, the oldest said decision first, each
    with the count in `open_count`, the oldest decision's said time in `waiting_since`, its
    key, writer agent and id in `target_key`, `agent` and `ref`, and the owner's name as
    that decision's record quotes it in `label`. The count is the people's, a floor when
    the directory held more than one read takes. The decisions are read under the
    request's label condition, the rows of the namespace's derived shadow it lets in
    counted with the namespace's, so the kind's read is each caller's own. A directory
    read that fails fails the kind."""
    inactive = await inactive_keys(org)
    counts = await store.count_by_owner(org, namespace, inactive.owner_tags)
    listed = counts[:limit]
    names = await _quoted_owners(org, namespace, listed) if listed else {}
    entries = [
        Entry(
            kind=DECISION_OWNER_INACTIVE,
            target_kind="memory",
            target_key=c.oldest_key,
            agent=c.oldest_writer[0],
            # The row decision.review takes.
            ref=c.oldest_id,
            revision=None,
            state="open",
            label=names.get((c.oldest_key, c.oldest_writer)) or UNNAMED,
            waiting_since=to_naive_utc(c.oldest_at),
            open_count=c.open,
        )
        for c in listed
    ]
    return len(counts), inactive.capped, entries


async def _quoted_owners(
    org: str, namespace: str, counts: Sequence[store.OwnerCount]
) -> Mapping[tuple[str, tuple[str, str, str]], str]:
    """The owner's name as each count's oldest decision quotes it, by that decision's key
    and writer: the active records of its key from other writers may name other owners. A
    decision whose record quotes none is left out."""
    oldest = {(c.oldest_key, c.oldest_writer) for c in counts}
    names: dict[tuple[str, tuple[str, str, str]], str] = {}
    for record in await active_decision_records(org, namespace, sorted({k for k, _ in oldest})):
        if (record.memory_key, record.identity) not in oldest:
            continue
        people = read_people(parse_record_json(record.record_json), writer_agent=record.identity[0])
        if people.owner is not None:
            names[(record.memory_key, record.identity)] = people.owner.name
    return names


async def gauge_orgs(refused: Collection[str]) -> list[str]:
    """The orgs the gauge counts, in order: every org of the namespace directory, which
    holds each account a person who left had, that a pass may take now
    (`org_registry.takes_work`). One read of the directory."""
    return [o for o in await store.directory_orgs() if org_registry.takes_work(o, refused)]


async def aged_open(org: str, now: datetime) -> tuple[dict[str, int], bool]:
    """The open decisions of `org` whose owner's account left longer than
    `memory_decision_owner_inactive_alert_days` before `now`, by namespace, and whether the
    count is a floor: past the people one directory read takes, the read leaves out those
    who left longest ago. The reads `inactive_keys` makes when its answer is not kept (the
    directory, and a key statement for each RESOLVE_CHUNK people whose keys are not), and,
    with someone who left that long ago, one statement over their tags alone."""
    inactive = await inactive_keys(org)
    cutoff = now - timedelta(days=settings.memory_decision_owner_inactive_alert_days)
    aged = owner_tags([p for p in inactive.people if p.since <= cutoff])
    if not aged:
        return {}, inactive.capped
    found: Counter[str] = Counter()
    for c in await store.count_by_owner(org, None, aged):
        found[c.namespace] += c.open
    return dict(found), inactive.capped
