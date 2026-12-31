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
from server.core import org_registry, request_work
from server.core.ch import uncounted_in_request
from server.core.datetimes import to_naive_utc
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.memory.app import decision_mirror, person_identity
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_people import read_people
from server.memory.domain.decision_schema import OWNER_TAG
from server.memory.domain.prompt_fence import WRITER_BASES
from server.memory.domain.worklist import DECISION_OWNER_INACTIVE, Caller, Entry, holds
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


class QuotedOwner(NamedTuple):
    """What an entry's label quotes of its oldest decision's record."""

    name: str  # the owner's name as the record gives it
    # The class that name is read by: the copied class its decision is read by
    # (`decision.read_class`), else `imported` for an owner a source named, whose name is
    # the source's words on a decision of any class (`prompt_fence.WRITER_BASES`); '' for
    # an owner a writer or a person signed in gave of a decision written in Loom.
    source_class: str


class _RowClass(NamedTuple):
    """The class a count's oldest decision's row stores, as `decision.read_class` takes a
    writer's row: the count statement reads the class with the row and builds no row."""

    source_class: str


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
    """The org's people who left, read in the single flight's task as the request's private
    work (`ch.uncounted_in_request`): the directory's users and their person keys are every
    caller's."""
    generation = _inactive.generation
    with uncounted_in_request():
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
    """The scope's departed users, read as the request's private work."""
    generation, started = _departed.generation, time.monotonic()
    with uncounted_in_request():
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
    that decision's record quotes it in `label`. An entry names in `source_class` the class
    that name is read by, by which the MCP fence tells the label: the copied class of a
    decision copied from outside Loom, and `imported` for an owner a source named. One
    whose label quotes an owner a writer or a person signed in gave of a decision written
    in Loom, or no owner, names none. The count is the people's, a floor when the directory
    held more than one read takes, or when the read of the per-item decisions stopped at
    its bound and counted one the caller reviews, which makes each count a floor too; a
    caller it counted none for is not told that more are open. The decisions are read under
    the request's label condition, so the kind's read is each caller's own, and no row of
    the namespace's derived shadow counts, since decision.review corrects no decision
    stored there (`store.open_owned_sql`). A writer of the namespace counts its own
    decisions; every caller counts the per-item decisions of the collection's live mirror
    they review (`decision_review_rights.inactive_owned`), so a person who took part in a
    private item's decision is listed its owner with read access, the caller's spellings
    read only when there is such a mirror. No `high` decision is counted or named: an
    entry serves its decision's owner and key, and the people of a `high` decision are
    served only with its value. A writer's count by the tags of the people who left leaves
    the statements counted and the bytes read out of its answer. A directory read that
    fails fails the kind."""
    from server.memory.app import decision_review_rights  # it imports this module
    from server.memory.app.decision_trust import caller_ids
    from server.memory.app.provenance import deciding_actor

    inactive = await inactive_keys(org)
    writes = holds(caller, "writer")
    if writes and inactive.owner_tags:
        # The tag index finds a `high` decision the count then refuses, so the bytes read
        # would tell it from no row.
        request_work.withhold_store_parts()
    counts = (
        await store.count_by_owner(org, namespace, inactive.owner_tags, with_high=False)
        if writes
        else []
    )
    mirror = await decision_mirror.item_mirror(org, namespace) if inactive.owner_tags else ""
    capped = inactive.capped
    if mirror:
        ids = await caller_ids(org, deciding_actor())
        per_item, floor = await decision_review_rights.inactive_owned(
            org,
            namespace,
            mirror,
            inactive.owner_tags,
            writes=writes,
            spellings=ids.spellings,
            keys=ids.keys,
        )
        # The mirror read's bound makes a floor only of a count it added to: a caller it
        # counted nothing for would learn of rows their item lists refuse them.
        counts, capped = _per_person([*counts, *per_item]), capped or (floor and bool(per_item))
    listed = counts[:limit]
    quoted: dict[tuple[str, tuple[str, str, str]], QuotedOwner] = {}
    for place in sorted({c.namespace for c in listed}):
        quoted |= await _quoted_owners(org, place, [c for c in listed if c.namespace == place])
    entries = [_entry(c, quoted.get((c.oldest_key, c.oldest_writer))) for c in listed]
    return len(counts), capped, entries


def _per_person(counts: Sequence[store.OwnerCount]) -> list[store.OwnerCount]:
    """One count per person of `counts` read in several places (a namespace and its
    mirror), the sum of their decisions named by the oldest, oldest first."""
    by_person: dict[int, list[store.OwnerCount]] = {}
    for c in counts:
        by_person.setdefault(c.person, []).append(c)
    merged = [
        min(held, key=lambda c: (c.oldest_at, c.oldest_key, c.oldest_id))._replace(
            open=sum(c.open for c in held)
        )
        for held in by_person.values()
    ]
    return sorted(merged, key=lambda c: (c.oldest_at, c.person, c.namespace))


def _entry(c: store.OwnerCount, quoted: QuotedOwner | None) -> Entry:
    """A person's entry, labelled with the owner their oldest decision quotes
    (`quoted`), else in Loom's own words, which name no class."""
    return Entry(
        kind=DECISION_OWNER_INACTIVE,
        target_kind="memory",
        target_key=c.oldest_key,
        agent=c.oldest_writer[0],
        # The row decision.review takes.
        ref=c.oldest_id,
        revision=None,
        state="open",
        label=quoted.name if quoted else UNNAMED,
        waiting_since=to_naive_utc(c.oldest_at),
        source_class=(quoted.source_class or None) if quoted else None,
        open_count=c.open,
    )


async def _quoted_owners(
    org: str, namespace: str, counts: Sequence[store.OwnerCount]
) -> Mapping[tuple[str, tuple[str, str, str]], QuotedOwner]:
    """The owner's name as each count's oldest decision quotes it, with the class that
    name is read by, by the decision's key and writer: the active records of its key from
    other writers may name other owners. The class is the copied class the decision is
    read by (its record's and its writer's row's), else `imported` when the owner's basis
    is no writer's (`prompt_fence.WRITER_BASES`: quoted from a source, read from a
    source's own field, or stored with none), as a read of the decision fences that owner
    whatever its class. A decision whose record quotes no owner is left out."""
    from server.memory.app.decision import read_class  # its imports reach here

    rows = {(c.oldest_key, c.oldest_writer): _RowClass(c.oldest_class) for c in counts}
    quoted: dict[tuple[str, tuple[str, str, str]], QuotedOwner] = {}
    for record in await active_decision_records(org, namespace, sorted({k for k, _ in rows})):
        row = rows.get((record.memory_key, record.identity))
        if row is None:
            continue
        people = read_people(parse_record_json(record.record_json), writer_agent=record.identity[0])
        if people.owner is None:
            continue
        read_by = read_class(record.source_class, row)
        if not read_by and people.owner_basis not in WRITER_BASES:
            read_by = "imported"
        quoted[(record.memory_key, record.identity)] = QuotedOwner(people.owner.name, read_by)
    return quoted


async def gauge_orgs(refused: Collection[str]) -> list[str]:
    """The orgs the gauge counts, in order: every org of the namespace directory, which
    holds each account a person who left had, that a pass may take now
    (`org_registry.takes_work`). One read of the directory."""
    return [o for o in await store.directory_orgs() if org_registry.takes_work(o, refused)]


async def aged_open(org: str, now: datetime) -> tuple[dict[str, int], bool]:
    """The open decisions of `org` whose owner's account left longer than
    `memory_decision_owner_inactive_alert_days` before `now`, by namespace, and whether the
    count is a floor: past the people one directory read takes, the read leaves out those
    who left longest ago. A `high` decision counts: the count names no owner and no
    decision. The reads `inactive_keys` makes when its answer is not kept (the directory,
    and a key statement for each RESOLVE_CHUNK people whose keys are not), and, with
    someone who left that long ago, one statement over their tags alone."""
    inactive = await inactive_keys(org)
    cutoff = now - timedelta(days=settings.memory_decision_owner_inactive_alert_days)
    aged = owner_tags([p for p in inactive.people if p.since <= cutoff])
    if not aged:
        return {}, inactive.capped
    found: Counter[str] = Counter()
    for c in await store.count_by_owner(org, None, aged, with_high=True):
        found[c.namespace] += c.open
    return dict(found), inactive.capped
