"""A person's aliases: extra addresses of the person row `server.auth.aliases` ties.

An org admin enters an alias for a person (`person.alias_add`) as `pending`: it admits
nothing until the person proves the address by signing in with it at the identity provider,
in a round trip of its own that signs nobody in (`server.auth.alias_proof`), which makes it
`verified`. A verified alias names the person as a verified email does
(`aliases.verified_tie`, `reader_identity.resolve_reader`), so an item's access list naming
the address admits the person, a grant made to it is written under the person's handle
(`aliases.canonical_subject`), and the gate's grant map holds it, so a grant stored under
the address before the proof admits the person (`grant_cache.GrantMap`). Every write moves
the org's grants watermark (`write`), so no process serves a grant map read before it past
`acl_watermark_poll_seconds`. A removal writes `removed` and keeps the row, so an address
that was a person's stays known.

The rows live in the head of the memory authority, the store `aliases._rows` reads the
accounts from: `loom.person_aliases` in Postgres under the Postgres authority
(`pg_alias_rows`), its ClickHouse twin under ClickHouse-only. A row keeps its person (the
login handle) and its address lower-cased, so a read by either matches the stored value as it
is; an admission answers the person's handle as the account stores it (`admitted`). Every
function here branches on `pg.enabled()`, so a check reads aliases and accounts in one store.
A deployment that wrote aliases under ClickHouse-only carries them into Postgres at its first
boot under the Postgres authority (`copy_step`).

Every change of an org's aliases runs under the org's one alias lease (`claim_lease`), and a
claim runs the claim check (`check`) before it writes: an address another person holds as an
alias in any state but `removed`, that is another account's login handle (in any state) or
verified email, or that two persons claim in one call is refused `alias_taken`; a claim that
would give its person more than `knowledge_identity_alias_max_per_person` addresses is
refused `limit_reached`. The write commits before the lease is released, so the next holder
reads it.

A verified alias ties its person only while that person has an active account with a
verified email and no other account holds the address (`admitted`): a person deactivated
since admits by no alias, and an account that came to hold the address after the proof (a
sign-in at a mailbox the identity provider gave someone else) is never read as the person.
With `include_inactive` a deactivated account ties its aliases too, which keys a departed
person and admits nothing.
A removal reaches the alias whatever the state of its person's account (`remove`).
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Any

from server.auth import aliases, machines, pg_alias_rows
from server.auth.oauth_store import token_id
from server.core import boot_copies, ch_params, grant_cache, leases, mode_steps, pg
from server.core.ch import (
    decision_reads,
    get_client,
    own_write_reads,
    sequential_reads,
    uncounted_in_request,
)
from server.core.ch_writes import committed_insert_settings
from server.core.datetimes import naive_utc_now_ms, to_naive_utc
from server.core.errors import GrantBusyError, PreconditionFailedError, ValidationError
from server.core.grant_sql import VERIFIED_EMAIL_SQL
from server.core.principals import account_address_refusal
from server.settings import ALIAS_MAX_SETTING, settings

# The migration whose build reads alias rows: aliases are written, and a proof starts, only
# once every live process runs it (`machines.fleet_at`); an older build admits by none.
ALIASES_MIGRATION = 314
TABLE = "loom.person_aliases"
COLUMNS = pg_alias_rows.COLUMNS
STEP = pg_alias_rows.STEP

# Who entered an alias: an org admin, or the org identity source's directory, whose
# addresses arrive verified (`directory_rows`).
ADMIN, DIRECTORY = "admin", "directory"
PENDING, VERIFIED, REMOVED = "pending", "verified", "removed"
# The refusals of a claim (`check`).
TAKEN, LIMIT = "alias_taken", "limit_reached"

# The org's alias lease: held for one change (a few statements), renewed while held.
LEASE_TTL_S = 30  # not a setting: a change of an org's aliases is a few statements
LEASE_WAIT_S = 10.0  # not a setting: a claim waits at most one other change's hold
BUSY = "another change to the org's aliases is running; retry shortly"
BUSY_RETRY_S = 5  # not a setting: about one other change's hold
# The registry rows one name may match in `_accounts_in_clickhouse`, each distinct (handle,
# email, active, verified) once: a handle's account and owned namespaces, and the accounts
# whose verified email it is.
ACCOUNTS_PER_NAME = 8  # not a setting: a bound on what one name matches, not a policy


@dataclass(frozen=True)
class AliasRow:
    org: str
    person: str
    address: str
    origin: str
    state: str
    entered_by: str
    proved_at: datetime | None
    version: int

    @classmethod
    def of(cls, row: Mapping[str, Any]) -> AliasRow:
        return cls(
            org=str(row["org"]),
            person=str(row["person"]),
            address=str(row["address"]),
            origin=str(row["origin"]),
            state=str(row["state"]),
            entered_by=str(row.get("entered_by") or ""),
            proved_at=to_naive_utc(row.get("proved_at")),
            version=int(row["version"]),
        )

    @property
    def alias_id(self) -> str:
        return alias_id(self.org, self.person, self.address)


@dataclass(frozen=True)
class AliasClaim:
    """One alias a call asks to hold: `person` the login handle and `address`, both
    lower-cased as they are stored."""

    person: str
    address: str
    origin: str
    state: str
    entered_by: str = ""


def alias_id(org: str, person: str, address: str) -> str:
    """The id of the alias row of (org, person, address): a hash of its key, so no row
    stores it and an id names no other org's or person's row. Unkeyed, so a reader who
    knows the org and the person computes it from a guessed address: no audit row holds
    it, and the ledger row of `person.alias_confirm` leaves it out (`LEDGER_HIDDEN`)."""
    key = json.dumps([org, person.lower(), address.lower()])
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def address_refusal(address: str) -> str | None:
    """Why `address` can be no alias, or None: an alias is an email address, a name and a
    domain with no space, and never a string no account address may spell
    (`account_address_refusal`)."""
    name, at, domain = address.rpartition("@")
    if not (at and name and domain) or any(c.isspace() for c in address):
        return "an alias is an email address"
    return account_address_refusal(address)


async def require_fleet() -> None:
    """503 `rollout_incomplete` until every live process reads alias rows."""
    await machines.require_fleet(get_client(), ALIASES_MIGRATION)


# -- reads ----------------------------------------------------------------------------------
#
# Each read of the alias rows and of the accounts in this module is private work inside a
# request (`ch.uncounted_in_request`), as the account registry's reads for one subject are
# (`aliases._rows`). Under ClickHouse-only the accounts that hold an address are read from
# every account of the org, `loom.namespaces` being sorted by `(org, namespace)`. A check
# of a verified email reads the org's SSO links (`VERIFIED_EMAIL_SQL`). The aliases at an
# address are read from every alias of the org, `loom.person_aliases` being sorted by
# `(org, person, address)`, and one person's aliases with the rest of their granules.
#
# So no request counts them, whoever asks; a pass counts them as its work. A failure still
# raises.


async def own(org: str, persons: Collection[str], *, ch: Any = None) -> list[AliasRow]:
    """The `pending` and `verified` aliases of `persons` (any spelling of a person: the rows
    store the login handle lower-cased), by person and address, under ClickHouse-only on `ch`
    when the caller passes its client. Read past another replica's write."""
    names = sorted({p.lower() for p in persons if p})
    if not names:
        return []
    if pg.enabled():
        with uncounted_in_request():
            rows = await pg_alias_rows.own(org, names)
    else:
        by_person, params = ch_params.one_of("person", names, "persons")
        with own_write_reads(), uncounted_in_request():
            rows = await (ch or get_client()).query_all(
                f"SELECT {', '.join(COLUMNS)} FROM {TABLE} FINAL"
                f" WHERE org = {{org:String}} AND state != 'removed' AND {by_person}"
                " ORDER BY person, address",
                params={"org": org, **params},
            )
    return [AliasRow.of(r) for r in rows]


async def admitted(
    org: str, pairs: Collection[tuple[str, str]], ch: Any, *, include_inactive: bool = False
) -> dict[tuple[str, str], str]:
    """The (person, address) pairs of verified aliases, of `pairs`, that tie their person,
    each with the person's login handle as the account stores it: those whose person has an
    active account (any account with `include_inactive`) with a verified email, and whose
    address no other account holds (`_holders`). One decision statement on the store `own`
    reads, on `ch` under ClickHouse-only, none for no pairs; raises when it cannot be
    read. Private work inside a request, as the account registry's reads for one subject
    are (`aliases._rows`)."""
    if not pairs:
        return {}
    addresses = sorted({address for _, address in pairs})
    persons = sorted({person.lower() for person, _ in pairs})
    if pg.enabled():
        with uncounted_in_request():
            accounts = await pg_alias_rows.accounts(None, org, addresses, persons)
    else:
        with decision_reads(), uncounted_in_request():
            accounts = await _accounts_in_clickhouse(ch, org, addresses, persons)
    eligible = {
        str(a["owner_email"]).lower(): str(a["owner_email"])
        for a in accounts
        if (a["active"] or include_inactive) and a["verified"]
    }
    holders = _holders(accounts, addresses)
    return {
        (person, address): eligible[person.lower()]
        for person, address in pairs
        if person.lower() in eligible and holders.get(address, set()) <= {person.lower()}
    }


async def addresses_of(org: str, names: Collection[str], ch: Any) -> list[str]:
    """The `names` (lower-cased) the claim check counts as held by a person they name: the
    login handle, in any state, and the verified email of an account whose handle is one of
    `names` (`_holders`), never an email no provider vouched for. One decision statement on
    the head of the memory authority, on `ch` under ClickHouse-only, read past another
    replica's write; raises when it cannot be read."""
    wanted = sorted(set(names))
    if not wanted:
        return []
    holders = await _account_holders(org, wanted, ch)
    return sorted(a for a, owners in holders.items() if owners & set(wanted))


async def holders_of(org: str, names: Collection[str], ch: Any) -> dict[str, set[str]]:
    """The lower-cased login handles of the accounts of `org` holding each of `names`
    (lower-cased), as the claim check counts a holder (`_holders`): the account whose login
    handle it is, in any state, and each account whose verified email it is. A name no
    account holds has no entry. One decision statement on the head of the memory authority,
    on `ch` under ClickHouse-only, read past another replica's write; raises when it cannot
    be read. Private work inside a request, as the account registry's reads for one
    subject are (`aliases._rows`): under ClickHouse-only it takes in every account of the
    org."""
    wanted = sorted(set(names))
    if not wanted:
        return {}
    with uncounted_in_request():
        return await _account_holders(org, wanted, ch)


async def held_by_accounts(org: str, forms: Collection[str]) -> set[str]:
    """Those of `forms` (lower-cased) any account of `org` holds as its login handle, in any
    state, or as its verified email (`_holders`), whoever's account it is: what the
    personal-mailbox guard of a mail source counts as a person's. One decision statement on
    the head of the memory authority, read past another replica's write; raises when it
    cannot be read."""
    wanted = sorted({f.lower() for f in forms if f})
    if not wanted:
        return set()
    return set(await _account_holders(org, wanted, get_client()))


async def released_by_accounts(org: str, forms: Collection[str]) -> set[str]:
    """Those of `forms` (lower-cased) a released account of `org` keeps from the login a
    release cleared (`released_aliases`): beside `held_by_accounts`, what the
    personal-mailbox guard of a mail source counts as a person's. A release keeps the
    handle and email of an account that has a sign-in email (`account_ties.kept_aliases`),
    and no other write changes either, so the two reads hold every address such an account
    held; a handle cleared from an account with no sign-in email is not kept. One decision
    statement on the head of the memory authority, read past another replica's write;
    raises when it cannot be read."""
    wanted = sorted({f.lower() for f in forms if f})
    if not wanted:
        return set()
    if pg.enabled():
        with uncounted_in_request():
            return await pg_alias_rows.released(org, wanted)
    # A release adds to the stored list and no write takes from it, so every version of a
    # row holds those before it: no FINAL.
    with own_write_reads(), decision_reads(), uncounted_in_request():
        rows = await get_client().query_all(
            "SELECT DISTINCT arrayJoin(arrayIntersect(released_aliases, {wanted:Array(String)}))"
            " AS address FROM loom.namespaces"
            " WHERE org = {org:String} AND hasAny(released_aliases, {wanted:Array(String)})",
            params={"org": org, "wanted": wanted},
        )
    return {str(r["address"]) for r in rows}


async def _account_holders(org: str, wanted: list[str], ch: Any) -> dict[str, set[str]]:
    """The accounts of `org` holding each of `wanted` (`_holders`): one decision statement
    on the head of the memory authority, on `ch` under ClickHouse-only, read past another
    replica's write."""
    if pg.enabled():
        with uncounted_in_request():
            accounts = await pg_alias_rows.accounts(None, org, wanted)
    else:
        with own_write_reads(), decision_reads(), uncounted_in_request():
            accounts = await _accounts_in_clickhouse(ch, org, wanted)
    return _holders(accounts, wanted)


async def addresses_named(org: str, forms: Collection[str]) -> set[str]:
    """Those of `forms` (lower-cased) an alias row of `org` holds, in any state (`pending`,
    `verified`, `removed`), whoever entered it: what the personal-mailbox guard of a mail
    source counts as a person's. One statement on the head of the memory authority, read
    past every committed write (`_stored`); raises when it cannot be read."""
    wanted = {f.lower() for f in forms if f}
    if not wanted:
        return set()
    return {row.address for row in await _stored(org, wanted, ())} & wanted


async def stored_addresses(
    org: str, persons: Collection[str], addresses: Collection[str], ch: Any
) -> set[str]:
    """The addresses of the alias rows of `org`, in any state, whose person is one of
    `persons` or whose address is one of `addresses` (both lower-cased): the rows a user
    erasure deletes, whose addresses it keeps in the address history first. One statement
    on the head of the memory authority, on `ch` under ClickHouse-only, read past every
    committed write (`_stored`); raises when it cannot be read."""
    if not persons and not addresses:
        return set()
    return {row.address for row in await _stored(org, addresses, persons, ch)}


async def verified_pairs(org: str, persons: Collection[str], ch: Any) -> list[tuple[str, str]]:
    """The (person, address) pairs of the `verified` alias rows of `org` whose person is one
    of `persons` (lower-cased): a person's own aliases, for `admitted` to judge. One
    statement on the head of the memory authority, on `ch` under ClickHouse-only, read past
    every committed write (`_stored`), none for no person; raises when it cannot be read."""
    if not persons:
        return []
    rows = await _stored(org, (), persons, ch)
    return sorted((row.person, row.address) for row in rows if row.state == VERIFIED)


async def _held_in_clickhouse(
    ch: Any, org: str, addresses: list[str], persons: list[str]
) -> list[dict[str, Any]]:
    """The org's alias rows, in every state, whose address is one of `addresses` or whose
    person is one of `persons`. One statement: a list past one form field, such as a
    directory page's addresses, is bound in as many parameters as it needs
    (`ch_params.one_of`)."""
    by_address, address_params = ch_params.one_of("address", addresses, "addresses")
    by_person, person_params = ch_params.one_of("person", persons, "persons")
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT {', '.join(COLUMNS)} FROM {TABLE} FINAL WHERE org = {{org:String}}"
        f" AND ({by_address} OR {by_person})",
        params={"org": org, **address_params, **person_params},
    )
    return rows


async def _accounts_in_clickhouse(
    ch: Any,
    org: str,
    addresses: list[str],
    persons: Collection[str] = (),
    *,
    any_email: bool = False,
) -> list[dict[str, Any]]:
    """The registry rows of `org`, in any state, whose login handle is one of `addresses`
    or `persons`, or whose verified email (any email with `any_email`) is one of
    `addresses`, each distinct row once with whether it is active and whether its email is
    verified: what holds each address (`_holders`) and which persons have an active account
    (`admitted`). At most `ACCOUNTS_PER_NAME` rows a name: a fuller answer raises, since a
    holder left out would admit wrongly. A list longer than one form field is bound in
    several (`ch_params.spelled_in`): a namespace's granted addresses can be thousands."""
    names = sorted({*addresses, *persons})
    limit = len(names) * ACCOUNTS_PER_NAME
    verified = f"contact_email != '' AND {VERIFIED_EMAIL_SQL}"
    emails = "contact_email != ''" if any_email else verified
    # Both sides folded with lowerUTF8: `names` are lowered in Python, which keeps a capital
    # lowerUTF8 lowers (U+A7DC); `_holders` keeps the rows whose `str.lower()` form is wanted.
    by_name, params = ch_params.spelled_in("owner_email", names, "names")
    by_address, more = ch_params.spelled_in("contact_email", list(addresses), "addresses")
    rows: list[dict[str, Any]] = await ch.query_all(
        f"""
        SELECT DISTINCT owner_email, contact_email, ifNull(active, true) AS active,
               {verified} AS verified
        FROM loom.namespaces FINAL
        WHERE org = {{org:String}}
          AND ({by_name} OR ({emails} AND ({by_address})))
        LIMIT {{limit:UInt32}}
        """,
        params={**params, **more, "org": org, "limit": limit + 1},
    )
    if len(rows) > limit:
        raise RuntimeError("more registry rows match the names than their holders' bound")
    return rows


async def _read_for_check(
    org: str, addresses: Collection[str], persons: Collection[str]
) -> tuple[list[AliasRow], list[dict[str, Any]]]:
    """The claim check's two statements: the alias rows of the addresses and of the persons,
    in every state, and the accounts each address is the handle or the verified email of.
    Both from the head of the memory authority, read past every write another replica
    committed."""
    addrs, names = sorted(addresses), sorted({p.lower() for p in persons})
    if pg.enabled():
        with uncounted_in_request():
            async with pg.transaction() as conn:
                stored = await pg_alias_rows.held(conn, org, addrs, names)
                accounts = await pg_alias_rows.accounts(conn, org, addrs)
    else:
        ch = get_client()
        with sequential_reads(), decision_reads(), uncounted_in_request():
            stored = await _held_in_clickhouse(ch, org, addrs, names)
            accounts = await _accounts_in_clickhouse(ch, org, addrs)
    return [AliasRow.of(r) for r in stored], accounts


async def _stored(
    org: str, addresses: Collection[str], persons: Collection[str], ch: Any = None
) -> list[AliasRow]:
    """The claim check's first statement alone: the alias rows of the addresses and of the
    persons, in every state, read past every write another replica committed, on `ch`
    (else the server's client) under ClickHouse-only."""
    addrs, names = sorted(addresses), sorted({p.lower() for p in persons})
    if pg.enabled():
        with uncounted_in_request():
            rows = await pg_alias_rows.held(None, org, addrs, names)
    else:
        with sequential_reads(), decision_reads(), uncounted_in_request():
            rows = await _held_in_clickhouse(ch or get_client(), org, addrs, names)
    return [AliasRow.of(r) for r in rows]


# -- the claim check --------------------------------------------------------------------------


def _holders(
    accounts: Sequence[Mapping[str, Any]], addresses: Collection[str]
) -> dict[str, set[str]]:
    """The lower-cased login handles of the accounts holding each of `addresses`: an account
    holds its login handle, in any state, and its verified email (the accounts
    `aliases.held_by_loom_principal` reads)."""
    wanted = set(addresses)
    out: dict[str, set[str]] = {}
    for r in accounts:
        owner = str(r.get("owner_email") or "").lower()
        if not owner:
            continue
        held = {owner, str(r.get("contact_email") or "").lower()} if r.get("verified") else {owner}
        for address in held & wanted:
            out.setdefault(address, set()).add(owner)
    return out


def judge(
    claims: Sequence[AliasClaim],
    stored: Sequence[AliasRow],
    accounts: Sequence[Mapping[str, Any]],
    removals: Collection[tuple[str, str]],
    limit: int,
) -> list[str | None]:
    """The refusal of each claim (`TAKEN`, `LIMIT`), None for one that passes. An address two
    persons claim in the call is refused for every claim of it, so the outcome never rests on
    which came first. A claim is refused `TAKEN` when another person holds its address as an
    alias not `removed`, or another account holds it (`_holders`). Then, in claim order, a
    claim new to its person is refused `LIMIT` when the person's addresses not `removed`,
    less the (person, address) pairs `removals` names, plus the claims passed before it,
    already number `limit`."""
    claimed: dict[str, set[str]] = {}
    for c in claims:
        claimed.setdefault(c.address, set()).add(c.person.lower())
    taken = _holders(accounts, claimed)
    held: dict[str, set[str]] = {}
    for r in stored:
        if r.state != REMOVED:
            taken.setdefault(r.address, set()).add(r.person.lower())
            held.setdefault(r.person.lower(), set()).add(r.address)
    for person, address in removals:
        held.get(person.lower(), set()).discard(address.lower())
    out: list[str | None] = []
    for c in claims:
        person = c.person.lower()
        if (claimed[c.address] | taken.get(c.address, set())) - {person}:
            out.append(TAKEN)
            continue
        mine = held.setdefault(person, set())
        if c.address not in mine and len(mine) >= limit:
            out.append(LIMIT)
            continue
        mine.add(c.address)
        out.append(None)
    return out


async def check(
    org: str, claims: Sequence[AliasClaim], removals: Collection[tuple[str, str]] = ()
) -> tuple[list[AliasClaim], int]:
    """The claims that pass the claim check (`judge`), in order, and the count refused, in two
    statements however many claims. The caller holds the org's alias lease (`claim_lease`)
    from this check to its write."""
    stored, accounts = await _read_for_check(
        org, {c.address for c in claims}, {c.person for c in claims}
    )
    verdicts = judge(
        claims, stored, accounts, removals, settings.knowledge_identity_alias_max_per_person
    )
    passed = [c for c, why in zip(claims, verdicts, strict=True) if why is None]
    return passed, len(claims) - len(passed)


def refusal(why: str) -> PreconditionFailedError | ValidationError:
    """The error a one-alias claim refused `why` raises; neither names another person."""
    if why == TAKEN:
        return PreconditionFailedError(
            "another person holds this address; remove the alias from the other person first",
            reason=TAKEN,
        )
    limit = settings.knowledge_identity_alias_max_per_person
    return ValidationError(
        f"a person holds at most {limit} aliases ({ALIAS_MAX_SETTING}); remove one first",
        reason=LIMIT,
        setting=ALIAS_MAX_SETTING,
    )


# -- writes ---------------------------------------------------------------------------------


def _lease_name(org: str) -> str:
    """The org's alias lease, named by a hash of the org, so no address or org name reaches a
    lease row or key."""
    return "person-alias:" + token_id(org)


@asynccontextmanager
async def claim_lease(org: str) -> AsyncIterator[None]:
    """Hold the org's one alias lease for the block. 503 `GRANT_BUSY` when another change
    holds it past `LEASE_WAIT_S`."""
    async with AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(
                leases.cluster_lease(_lease_name(org), ttl_s=LEASE_TTL_S, wait_s=LEASE_WAIT_S)
            )
        except leases.LeaseBusy as e:
            raise GrantBusyError(BUSY, retry_after_s=BUSY_RETRY_S) from e
        yield


def _next(row: AliasRow | None, **change: Any) -> dict[str, Any]:
    """`change` applied to `row` at a version above it: under the lease no other writer
    lands between the read and this write."""
    version = max(time.time_ns(), (row.version + 1) if row else 0)
    return {**change, "version": version}


async def write(rows: Sequence[AliasRow]) -> None:
    """Store `rows`, committed before this returns: a person's own access-list read
    (`reader_identity.resolve_reader`) reads the rows uncached, so the next one finds the
    change, and the person check kept under the org's alias generation
    (`reader_identity.check_persons`, `aliases.generation`) misses in this process once the
    write returns, and expires within `grant_cache_ttl_seconds` in every process. Each org's
    grants watermark moves with the write, since the cached grant maps hold a person's
    verified aliases (`grant_cache.GrantMap`): under Postgres in the write's own
    transaction, under ClickHouse-only once the insert returns or raises (a write whose
    reply was lost may have landed). This process drops the org's maps at once; every other
    one within `acl_watermark_poll_seconds`."""
    if not rows:
        return
    values = [asdict(r) for r in rows]
    orgs = sorted({r.org for r in rows})
    if pg.enabled():
        async with grant_cache.writing() as w:
            await pg_alias_rows.upsert(w.conn, values)
            for org in orgs:
                w.changing(org)
    else:
        async with AsyncExitStack() as announced:
            for org in orgs:
                await announced.enter_async_context(grant_cache.announced(org))
            await get_client().insert(TABLE, values, settings=committed_insert_settings())
    for org in orgs:
        aliases.invalidate_org(org)


def _row_of(stored: Sequence[AliasRow], person: str, address: str) -> AliasRow | None:
    person = person.lower()
    return next((r for r in stored if r.person == person and r.address == address), None)


async def claim(
    org: str, person: str, address: str, *, entered_by: str = ""
) -> tuple[AliasRow, bool]:
    """Enter `address` as a pending alias of `person` (the login handle, stored lower-cased)
    for an org admin, after the claim check, under the org's alias lease; the row as stored,
    and whether this call wrote it.
    An address the person holds already, `pending` or `verified`, is left as it is, so such
    a claim takes no lease and writes no row; only a proof verifies an alias (`prove`).
    Raises the check's refusal (`refusal`) and 503 `GRANT_BUSY`."""
    person, address = person.lower(), address.lower()
    known = _row_of(await own(org, [person]), person, address)
    if known is not None:
        return known, False
    await require_fleet()
    wanted = AliasClaim(person, address, ADMIN, PENDING, entered_by)
    async with claim_lease(org):
        stored, accounts = await _read_for_check(org, {address}, {person})
        row = _row_of(stored, person, address)
        if row is not None and row.state != REMOVED:
            return row, False  # another change entered it after the read above
        limit = settings.knowledge_identity_alias_max_per_person
        why = judge([wanted], stored, accounts, (), limit)[0]
        if why is not None:
            raise refusal(why)
        stamp = _next(row, state=PENDING, origin=ADMIN, entered_by=entered_by, proved_at=None)
        new = AliasRow(org=org, person=person, address=address, **stamp)
        await write([new])
    return new, True


async def _handles(org: str, person: str) -> set[str]:
    """`person` and the login handles of the org's accounts, in any state, whose handle or
    email it is, lower-cased: whom a removal may name. Read past another replica's write."""
    name = person.lower()
    if pg.enabled():
        with uncounted_in_request():
            accounts = await pg_alias_rows.accounts(None, org, [name], any_email=True)
    else:
        with own_write_reads(), uncounted_in_request():
            accounts = await _accounts_in_clickhouse(get_client(), org, [name], any_email=True)
    return {name} | {
        str(a["owner_email"]).lower()
        for a in accounts
        if name in (str(a["owner_email"]).lower(), str(a["contact_email"] or "").lower())
    }


def _live_of(stored: Sequence[AliasRow], persons: Collection[str], address: str) -> AliasRow | None:
    """The alias at `address` not `removed` whose person is one of `persons` (lower-cased)."""
    return next(
        (r for r in stored if r.address == address and r.state != REMOVED and r.person in persons),
        None,
    )


async def remove(org: str, person: str, address: str) -> AliasRow | None:
    """Write `removed` over the alias at `address` of `person`, their login handle or an
    email of their account, in any state: an alias of a person deactivated since, or whose
    email is no longer verified, still comes off, so its address can go to someone else. It
    runs under the org's alias lease, so a proof that read the alias pending finds it
    removed, and keeps who entered it (the op's audit row names the remover); the row as
    stored, None when the person held no such alias."""
    address = address.lower()
    persons = await _handles(org, person)
    if _live_of(await own(org, persons), persons, address) is None:
        return None
    await require_fleet()
    async with claim_lease(org):
        row = _live_of(await _stored(org, {address}, persons), persons, address)
        if row is None:
            return None
        new = replace(row, **_next(row, state=REMOVED))
        await write([new])
    return new


async def prove(org: str, person: str, wanted: str, email: str) -> AliasRow | None:
    """Verify the pending alias `wanted` (its id) of `person`, whom the identity provider just
    vouched for as `email`, after the claim check, under the org's alias lease; the row as
    stored, None when the alias is no longer pending for the person or `email` is not its
    address (compared in any case). Raises the check's refusal and 503 `GRANT_BUSY`, leaving
    it pending."""
    mine = [r for r in await own(org, [person]) if r.alias_id == wanted]
    if not mine or mine[0].state != PENDING or mine[0].address != email.strip().lower():
        return None
    address = mine[0].address
    async with claim_lease(org):
        stored, accounts = await _read_for_check(org, {address}, {person})
        row = _row_of(stored, person, address)
        if row is None or row.state != PENDING:
            return None
        claimed = AliasClaim(row.person, address, row.origin, VERIFIED)
        limit = settings.knowledge_identity_alias_max_per_person
        why = judge([claimed], stored, accounts, (), limit)[0]
        if why is not None:
            raise refusal(why)
        new = replace(row, **_next(row, state=VERIFIED, proved_at=naive_utc_now_ms()))
        await write([new])
    return new


# -- the org identity source's directory (`server.knowledge.app.org_identity`) --------------


async def persons_of(org: str, addresses: Collection[str]) -> dict[str, str]:
    """Of `addresses` (lower-cased), each that exactly one account holds (`_holders`) whose
    account is active with a verified email, with that account's login handle lower-cased:
    the person a directory record whose primary is the address is. One decision statement
    on the head of the memory authority; raises when it cannot be read."""
    wanted = sorted(set(addresses))
    if not wanted:
        return {}
    if pg.enabled():
        with uncounted_in_request():
            accounts = await pg_alias_rows.accounts(None, org, wanted)
    else:
        with sequential_reads(), decision_reads(), uncounted_in_request():
            accounts = await _accounts_in_clickhouse(get_client(), org, wanted)
    active = {str(a["owner_email"]).lower() for a in accounts if a["active"] and a["verified"]}
    out: dict[str, str] = {}
    for address, owners in _holders(accounts, wanted).items():
        if len(owners) == 1 and (person := next(iter(owners))) in active:
            out[address] = person
    return out


def directory_changes(
    held: Sequence[AliasRow], wanted: Mapping[str, Collection[str]], at: datetime
) -> tuple[list[AliasClaim], list[tuple[str, str]], list[tuple[str, str]]]:
    """What a directory page of the turn claimed at `at` changes for the persons of `wanted`
    (a person's login handle to the addresses their record lists beyond its primary), given
    their aliases not `removed` (`own`): a claim of each address the person holds no alias
    of; the (person, address) of each `directory` alias of theirs the record no longer
    lists; and of each one it lists again that no page proved since `at`, which the page
    proves again. The turn's retirement removes every `directory` alias no page proved
    since its claim, so it keeps exactly the pairs the turn's records list, whoever lists
    the address now. An alias an admin entered stays as the admin wrote it, `pending`
    included, so the directory never takes it over or later removes it. Nothing when the
    page changes no alias, so it takes no lease."""
    since = to_naive_utc(at)
    mine = {(r.person, r.address) for r in held}
    claims = [
        AliasClaim(person, address, DIRECTORY, VERIFIED)
        for person, addresses in sorted(wanted.items())
        for address in sorted(set(addresses))
        if (person, address) not in mine
    ]
    removals: list[tuple[str, str]] = []
    confirms: list[tuple[str, str]] = []
    for r in held:
        if r.person not in wanted or r.origin != DIRECTORY:
            continue
        if r.address not in wanted[r.person]:
            removals.append((r.person, r.address))
        elif r.proved_at is None or r.proved_at < since:
            confirms.append((r.person, r.address))
    return claims, removals, confirms


async def directory_rows(
    org: str,
    claims: Sequence[AliasClaim],
    removals: Collection[tuple[str, str]],
    confirms: Collection[tuple[str, str]],
    at: datetime,
) -> tuple[list[AliasRow], set[str]]:
    """The rows a directory page of the turn claimed at `at` writes, under the org's alias
    lease the caller holds until it writes them: `removed` over each of `removals` still a
    `directory` alias not `removed`; `at` as the proof time of each of `confirms` still a
    `verified` `directory` alias; then each claim that passes the claim check (`check`),
    `verified` with origin `directory`, proved at `at`; and the persons of the claims
    refused. A claim whose person holds its address by now, an admin's `pending` alias
    entered since the page read `own` included, is dropped as `directory_changes` leaves
    it. Two statements, however many claims."""
    stored, accounts = await _read_for_check(
        org,
        {c.address for c in claims} | {address for _, address in removals},
        {c.person for c in claims} | {person for person, _ in (*removals, *confirms)},
    )
    held = {(r.person, r.address) for r in stored if r.state != REMOVED}
    claims = [c for c in claims if (c.person.lower(), c.address) not in held]
    # Looked up by key: a page confirms each directory alias of its persons every turn.
    rows = {(r.person, r.address): r for r in stored}
    limit = settings.knowledge_identity_alias_max_per_person
    verdicts = judge(claims, stored, accounts, removals, limit)
    proved = to_naive_utc(at)
    out = [
        replace(row, **_next(row, state=REMOVED))
        for person, address in removals
        if (row := rows.get((person.lower(), address))) is not None
        and row.origin == DIRECTORY
        and row.state != REMOVED
    ]
    out += [
        replace(row, **_next(row, proved_at=proved))
        for person, address in confirms
        if (row := rows.get((person.lower(), address))) is not None
        and row.origin == DIRECTORY
        and row.state == VERIFIED
    ]
    refused: set[str] = set()
    for c, why in zip(claims, verdicts, strict=True):
        if why is not None:
            refused.add(c.person)
            continue
        row = rows.get((c.person.lower(), c.address))
        stamp = _next(row, origin=DIRECTORY, state=VERIFIED, entered_by="", proved_at=proved)
        out.append(AliasRow(org=org, person=c.person, address=c.address, **stamp))
    return out, refused


async def directory_aliases(org: str, *, after: tuple[str, str], limit: int) -> list[AliasRow]:
    """Up to `limit` of the org's `directory` aliases not `removed`, by (person, address)
    after `after`: what a retirement picks. Read past every write another replica
    committed."""
    if pg.enabled():
        with uncounted_in_request():
            rows = await pg_alias_rows.directory_page(org, after, limit)
    else:
        with sequential_reads(), decision_reads(), uncounted_in_request():
            rows = await get_client().query_all(
                f"SELECT {', '.join(COLUMNS)} FROM {TABLE} FINAL WHERE org = {{org:String}}"
                " AND origin = {origin:String} AND state != 'removed'"
                " AND (person, address) > ({person:String}, {address:String})"
                " ORDER BY person, address LIMIT {limit:UInt32}",
                params={
                    "org": org,
                    "origin": DIRECTORY,
                    "person": after[0],
                    "address": after[1],
                    "limit": limit,
                },
            )
    return [AliasRow.of(r) for r in rows]


async def remove_unchanged(org: str, picked: Sequence[AliasRow]) -> int:
    """Write `removed` over each of `picked` whose row still stands as it was picked (its
    origin, state and version), read again from its head right before the write: `FINAL`
    past every committed write under ClickHouse-only, `FOR UPDATE` in the write's
    transaction under the Postgres authority, so an admin's or a person's write that landed
    since stays. Under the org's alias lease, as every change of its aliases is: a user
    erasure's alias delete holds it, so no row this read finds is written back past that
    delete. The org's grants watermark moves with the write, as `write`'s does, since the
    cached grant maps hold a person's verified aliases. How many it wrote; 503
    `GRANT_BUSY` when another change holds the lease past `LEASE_WAIT_S`."""
    if not picked:
        return 0
    persons = sorted({r.person for r in picked})
    addresses = sorted({r.address for r in picked})

    def changed(rows: Sequence[AliasRow]) -> list[AliasRow]:
        now = {(r.person, r.address): (r.origin, r.state, r.version) for r in rows}
        return [
            replace(r, **_next(r, state=REMOVED))
            for r in picked
            if now.get((r.person, r.address)) == (r.origin, r.state, r.version)
        ]

    async with claim_lease(org):
        if pg.enabled():
            async with grant_cache.writing() as w:
                with uncounted_in_request():
                    stored = await pg_alias_rows.held(w.conn, org, addresses, persons, lock=True)
                out = changed([AliasRow.of(r) for r in stored])
                if out:
                    await pg_alias_rows.upsert(w.conn, [asdict(r) for r in out])
                    w.changing(org)
        else:
            with sequential_reads(), decision_reads(), uncounted_in_request():
                stored = await _held_in_clickhouse(get_client(), org, addresses, persons)
            out = changed([AliasRow.of(r) for r in stored])
            if out:
                async with grant_cache.announced(org):
                    await get_client().insert(
                        TABLE, [asdict(r) for r in out], settings=committed_insert_settings()
                    )
    if out:
        aliases.invalidate_org(org)
    return len(out)


# -- the one-time step of the upgrade's boot (`boot.MODE_STEPS`) ---------------------------


def copy_step(ch: Any) -> mode_steps.Step:
    """The one-time step that copies every alias row from ClickHouse into Postgres, a page at
    a time in key order from the last key copied (`boot_copies.walk`). It leaves out no
    erasure's scope: a saga still open runs `pg_person_aliases.delete` on the head when it
    resumes. It clears nothing: no build reads the ClickHouse rows under the Postgres
    authority."""

    async def page(after: str | None) -> mode_steps.Page:
        rows, last = await boot_copies.walk(ch, TABLE, ("org", "person", "address"), COLUMNS, after)
        return mode_steps.Page(lambda conn: pg_alias_rows.copy_rows(conn, rows), last)

    return mode_steps.Step(page)
