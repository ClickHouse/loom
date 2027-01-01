"""One person is one principal.

A human reaches loom under two subjects: the login token names the
account's `owner_email` (the login handle), while grants written by
operators, bootstrap scripts and invitations name the person's email — the
same row's `contact_email`. An exact-subject grant read would refuse a
person granted under one spelling when they arrive under the other, and
list the same human twice as a namespace's readers.

`subject_aliases(org, subject)` returns the subject and every spelling the
directory ties to the same account: the row whose `owner_email` is the
subject gives its `contact_email`, the row whose `contact_email` is the
subject gives its `owner_email`. Only rows whose email is verified take part
(`VERIFIED_EMAIL_SQL`): an SSO account's, or one linked to the address. A
self-signup email is unverified, so it admits nothing: a grant written under an
address before its owner signs in is not handed to whoever typed it first.
Service-account subjects (`sa:` prefix) and wildcards have no aliases. The
gate's grant map (`server.core.grant_cache`) reads the same tie in SQL, and so do
the grant folds (`server.identity.store.grants`: `grants.list`, its member count,
`grants.resolve`), which also fold an address `alias_holders` answers onto its
person but let only the rows the gate reads set the person's role. Where reaching
further fails closed, an unverified pair still ties: the grant map reads it
to cap a claim, never to admit one, and a revocation (`spellings`) reaches it.
`spellings` reads every pair that names its subject, where each other read of one
subject's tie takes `TIE_ROWS` accounts: a change keyed by exact spelling is
written under each spelling or, past `WHOLE_TIE_ROWS` pairs, the read raises
(`TooManySpellings`): a revocation then reaches the subject's verified pairs and the
handles stored in another case than it is written in (`account_handles`) alone, and
no other caller acts on a part of the spellings. A reader that matches a grant
row's subject against a subject's spellings takes them through `grant_spellings`,
which leaves the reserved subject `public` to the public principal, or through
`account_grant_spellings` where its key is always an account. A reader that asks
the gate about an account's grants names it by `account_grant_subjects`, since
the gate reads the name `public` as the public principal. A reader keyed by an
account reads the account's own spellings (`account_spellings`): the directory
ties the name `public` to an account that keeps it as its address too, which is
another account.

A person's verified aliases (`server.auth.alias_rows`: an address an org admin entered
and the person proved by signing in with it) name the person as a verified email does,
while the person's account is active with a verified email and no other account holds
the address. `verified_tie` and `canonical_subject` read them in the statement that reads
the accounts, from the store the accounts come from (`_verified_rows`), and the mirrored
reader holds them too (`server.auth.reader_identity`), so an access list naming one admits
the person, and a grant made to one is written under the person's login handle, even one
that is itself an email. The gate's grant map (`server.core.grant_cache`) holds them in its
own statement, by the rule `alias_rows.admitted` reads, so a grant stored under the address
before its proof admits the person at the gate, and the gate's uncached grant read
(`authz.grant_role_for`) takes the map's spellings; a revocation of the person
(`verified_tie`) reaches it. The reads here that tie the accounts alone (`subject_aliases`,
`aliases_of`, `verified_spellings`) hold no alias: another process drops their cache only
at its TTL, while every change of an alias moves the grants watermark, which drops the
grant maps everywhere within `acl_watermark_poll_seconds` (`alias_rows.write`).

Reads are cached per (org, subject) for `grant_cache_ttl_seconds` from the read's
start, the bound other processes see a grant change within: the auth context and
the restricted gate each ask once per request. A change to a row's spellings calls
`invalidate`, and a link or an unlink of an email or a change of an alias
`invalidate_org`; each clears this process's entries only and bumps the org's
`generation`, which other caches of the org's people key on.
`canonical_subject`, which picks the subject a grant is written under, reads
the directory itself, `alias_holders` reads the persons a list of addresses, and the
addresses granted on some namespaces, name as verified aliases, as the grant folds read
them, and `verified_ties` reads the spellings of a whole list of subjects, an alias's
person's included, in at most three statements. `account_handles` reads the active accounts
by their handle alone, as stored, whatever their email, a case read as `lowerUTF8` reads it,
and `account_handle` the first whose `str.lower()` is the name's, raising `TooManySpellings`
where that read ends at its bound with none.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any

from server.auth.fail_closed import note_unreadable
from server.core.ascii_case import (
    DOTTED_I,
    KELVIN_SIGN,
    ascii_lower,
    lower_utf8,
    sigma_settled,
    translation,
    translation_ready,
)
from server.core.grant_sql import VERIFIED_EMAIL_SQL
from server.core.logging_config import log_value
from server.core.principals import PUBLIC, account_address_refusal, has_aliases, is_public
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.settings import settings
from server.settings.catalog import alias_max_cap

log = logging.getLogger("loom.auth.aliases")

# (org, subject) -> the spellings tied to it, kept grant_cache_ttl_seconds from read start.
_CACHE: TtlCache[tuple[str, str], tuple[str, ...]] = TtlCache(
    lambda: settings.grant_cache_ttl_seconds, name="auth.aliases", maxsize=10_000
)
# Bumped by each invalidation of an org: a read in flight across one is not kept.
_GENERATION: dict[str, int] = {}
# The cache's reads running, by (org, subject, `_GENERATION`): a miss joins the read of its
# subject begun since the org's last invalidation rather than sending its own. Other
# requests may await a read, so it runs outside its starter's best-effort claim and cut.
_READS: SingleFlight[tuple[str, str, int], list[str]] = SingleFlight()


def lowered(subjects: Iterable[str]) -> list[str]:
    """`subjects` in lower case, in order and once each: a stored subject matches a
    person's spelling in any case."""
    return list(dict.fromkeys(s.lower() for s in subjects))


def grant_spellings(subject: str, tied: Iterable[str]) -> list[str]:
    """Of `tied`, the spellings a read ties to `subject`, those whose grant rows are
    `subject`'s, in order: what a reader matches a grant row's subject against where its
    key can be the public principal itself, as the caller of a request, the gate's subject
    and a grant row's stored subject can. A row under `public` is the public principal's
    alone, as the gate's grant map ranks it (`grant_cache._read`), and an account made
    before that name was reserved ties it to its person. So `public` is left out for every
    other subject, and the public principal's rows are those under its own subject, never
    the ones under that person's email: `public` as its rows store it, whatever case or
    padding `subject` spells it with. The tie itself keeps `public`: it still names the
    person's accounts, the rows they wrote and the tokens they made, and a revocation or
    an erasure reaches it."""
    if is_public(subject):
        return [PUBLIC]
    return account_grant_spellings(tied)


def account_grant_spellings(tied: Iterable[str]) -> list[str]:
    """Of `tied`, the spellings of an account (`account_spellings`), those whose grant
    rows are the account's, in order: every one but `public`, whatever the key. For a
    reader keyed by an account and never by the public principal: a connected account's or
    a source's owner, a delegated token's creator, a consent's person, an invitation
    link's maker, a copy rule's owner, a subject of `direct_roles`, the creator a service
    account inherits from, an account naming a revoked address, the person an audience or
    an access explanation names. Such a key is `public` itself for an account stored under
    that handle, and the rows under it are still the public principal's: the account's
    grants are the rows under its other spellings, and with no other spelling the list is
    empty and it holds none."""
    return [s for s in tied if not is_public(s)]


async def account_grant_subjects(
    org: str, account: str, *, tied: Iterable[str] | None = None
) -> list[str]:
    """The subjects a reader asks the gate about (`authz.subject_grant_role`,
    `authz.grant_role_for`, `authz.claims_reach`, `grant_cache.grant_map`) for the grants
    of `account`, a key that is always an account and never the public principal: an
    invitation link's maker, a source's owner, a copy rule's owner, the person an audience
    or an access explanation names by their login handle. The gate reads the name `public`
    as the public principal, so a key of that name is not passed to it. Any other account
    is asked about as itself, with no read here: the gate ties its spellings as it ties a
    caller's. The account stored under the handle `public` is asked about under each
    address of its own rows (`account_grant_spellings`), which the gate reads as that
    person, the rows under `public` left out; with no address the list is empty and the
    account holds no grant. `tied` is the account's spellings where the reader read them
    itself (`account_spellings`); else they are read here, the handle alone after a
    failed read, which is noted."""
    if not is_public(account):
        return [account]
    return account_grant_spellings(await account_spellings(org, account) if tied is None else tied)


async def account_spellings(
    org: str, account: str, *, fresh: bool = False, ch: object | None = None
) -> list[str]:
    """`account` first, then the other spellings of the account stored under that login
    handle, for a reader keyed by an account: `subject_aliases`, or with `fresh`
    `verified_spellings`, for every handle but `public`. The directory ties the name
    `public` to the accounts stored under that handle and to an account that keeps
    `public` as its address, which is another account: the spellings of the account
    under the handle are the handle and the addresses of its own rows, read past another
    process's write. With `fresh` a failed read raises; without, it is noted and leaves
    the handle alone."""
    if not is_public(account):
        read = verified_spellings if fresh else subject_aliases
        return await (read(org, account) if ch is None else read(org, account, ch=ch))
    if fresh:
        return await _own_spellings(org, account, ch)
    return await _or_alone(org, account, lambda: _own_spellings(org, account, ch))


async def _own_spellings(org: str, account: str, ch: object | None) -> list[str]:
    """`account`, the handle `public`, then the addresses of the active accounts stored
    under it, of the rows the directory ties to the name. Raises when the directory
    cannot be read."""
    rows, _ = await _verified_rows(org, account, ch, with_aliases=False)
    return _tied(account, [r for r in rows if is_public(str(r.get("owner_email") or ""))])


async def subject_aliases(org: str, subject: str, *, ch: object | None = None) -> list[str]:
    """`subject` first, then the other spelling(s) the directory ties to it;
    the subject alone when the read fails or nothing is tied to it."""
    return await _or_alone(org, subject, lambda: aliases_of(org, subject, ch=ch))


async def _or_alone(org: str, subject: str, read: Callable[[], Awaitable[list[str]]]) -> list[str]:
    """What `read` answers; `subject` alone, logged and noted, when the read fails."""
    try:
        return await read()
    except Exception:
        log.warning(
            "aliases: lookup failed for %s in %s; subject stands alone",
            log_value(repr(subject)),
            log_value(repr(org)),
            exc_info=True,
        )
        note_unreadable()
        return [subject]


async def aliases_of(org: str, subject: str, *, ch: object | None = None) -> list[str]:
    """`subject_aliases`, cached the same way, raising when the directory cannot be read:
    for a caller that must not take a failed read for a subject nothing is tied to. Misses
    of a subject at the same time share one read (`_READS`); one that fails raises for each
    of them and leaves nothing cached."""
    if not has_aliases(subject):
        return [subject] if subject else []
    hit = _CACHE.get((org, subject))
    if hit is not None:
        return list(hit)
    from server.core.ch import shared_context

    generation = _GENERATION.get(org, 0)
    out = await _READS.run(
        (org, subject, generation),
        lambda: _read_and_keep(org, subject, ch, generation),
        context=shared_context(),
    )
    return list(out)


async def _read_and_keep(org: str, subject: str, ch: object | None, generation: int) -> list[str]:
    """The read of a miss (`read_aliases`, private work inside a request), kept unless the
    org's directory changed while it ran."""
    started = time.monotonic()
    out = await read_aliases(org, subject, ch)
    if _GENERATION.get(org, 0) == generation:  # else the directory changed while it ran
        _CACHE.put((org, subject), tuple(out), started=started)
    return out


# The accounts one subject's tie reads: its handle's, and those whose verified email it is.
TIE_ROWS = 8  # not a setting: a bound on what one subject matches, not a policy
# The pairs of handle and address the whole read of one subject's tie takes (`spellings`).
WHOLE_TIE_ROWS = 1000  # not a setting: far above the accounts one subject names, not a policy
# Whether a tie read that returns `TIE_ROWS` accounts raises (`whole_ties`).
_WHOLE_TIES: ContextVar[bool] = ContextVar("aliases_whole_ties", default=False)


class TieCut(Exception):
    """A tie read inside `whole_ties` returned `TIE_ROWS` accounts: the store may hold
    more, and the read does not say which it left out."""

    def __init__(self) -> None:
        super().__init__(f"a subject's tie read returned its bound of {TIE_ROWS} accounts")


class TooManySpellings(Exception):
    """The whole read of a subject's tie (`spellings`) found more than `WHOLE_TIE_ROWS`
    pairs of handle and address: more than a change keyed by exact spelling reaches. The
    read answers no part of them, and each caller decides with none. A subject revocation
    records the subject as written, the stored handles that are the subject in another
    case (`account_handles`) and the stored spellings of the accounts that hold it as
    their handle or verified email (`subject_revocation.revoke_in_org`, which names what
    it recorded in `revoked`), and raises this too for a subject that more than
    `WHOLE_TIE_ROWS` stored handles are in another case, with the first of them in order
    recorded. These refuse with 409 `too_many_spellings`: `audit.reads`; a
    `grants.revoke` of an address that no verified account holds and that never held a
    grant of its own in the namespace; and `erasure.request` and `erasure.export` of such
    a user id, before anything is recorded (`hold_waits.require_holds_rollout`,
    `handlers._receipts_page`), a person's export to an org-wide requester alone: any
    other requester of one gets a retryable 503. A decision review on a request path
    stores the upgrade record of such a person when the erasure ledger holds no user
    erasure of the org; while it holds one, the review stores nothing and answers that
    409 to a caller with the admin role on the decision's namespace and a retryable 503
    to any other caller (`decision_review.persist_adopted`). A fence that asks whether an
    erasure names the person answers that it does (`ledger_reads.names_a_person`). The
    token cascade of a grant revoke goes on under the subject as written and the rows the
    revoke took, and the first boot's task copy leaves out the tasks under the user id
    alone (`saga_steps.names_the_users`). An erasure step and a command fail. The read of
    a name's one handle (`account_handle`) raises it where it ended at its bound with none
    that is the name: a write filed under a person's handle (`labels.person_user`) then
    stores nothing and answers 503 `BACKEND_UNAVAILABLE`, and a person's own mail upload
    (`mail_ingest`) writes no thread: its job is tried again, then fails."""

    def __init__(self) -> None:
        super().__init__(
            f"more than {WHOLE_TIE_ROWS:,} pairs of handle and address name a subject, or as"
            " many stored handles are the subject in another letter case: more than a change"
            " keyed by exact spelling reaches"
        )
        # The spellings a subject revocation recorded before it raised this.
        self.revoked: tuple[str, ...] = ()


@contextmanager
def whole_ties() -> Iterator[None]:
    """Every read of one subject's tie this block sends to the store (`_rows`) raises
    `TieCut` when it returns `TIE_ROWS` accounts, for a reader that checks a revocation
    under each spelling it reads: the statement takes any `TIE_ROWS` of the accounts that
    name the subject, so past the bound a spelling is left out and its key goes unchecked.
    A read that returns exactly the bound raises too, since it cannot tell a subject of
    that many accounts from one of more. The read of a list of keys (`verified_ties`)
    checks no bound, and the whole read (`spellings`) checks its own. A caller reads
    with `fresh=True` (`account_spellings`): a cached answer (`aliases_of`) raises
    nothing, and `subject_aliases` takes a raise for a failed read. Sign-up and sign-in
    tie a subject to an account or two, and nothing in the store holds the count under
    the bound."""
    token = _WHOLE_TIES.set(True)
    try:
        yield
    finally:
        _WHOLE_TIES.reset(token)


async def _rows(
    org: str,
    subject: str,
    ch: object | None,
    *,
    verified: bool = True,
    conn: Any = None,
    with_aliases: bool = False,
    active_only: bool = True,
    whole: bool = False,
) -> list[dict[str, Any]]:
    """The accounts tying `subject` to another spelling, matched in any case:
    by a verified email only, unless `verified` is False, and active ones only, unless
    `active_only` is False. Under Postgres from the registry's and the links' heads, on
    `conn` when a Postgres transaction passes one. With `with_aliases`, the same statement
    answers the verified aliases at `subject`'s address, of `subject`, or of a person
    those accounts are, from the store the accounts come from, each with `alias` set
    (`owner_email` its person, `contact_email` its address): an alias ties only once
    `alias_rows.admitted` keeps it. The read with `whole` is the whole one, for
    `spellings` alone: the statement answers each pair of handle and address of those
    accounts once, with no alias, more than `WHOLE_TIE_ROWS` pairs raise
    `TooManySpellings`, and `whole_ties` checks nothing.

    The read is private work inside a request (`ch.uncounted_in_request`), as the other
    reads of a subject's accounts and aliases are (`_tie_rows`, `account_handles`,
    `alias_rows.admitted`): under ClickHouse-only it takes in every account of the org,
    `loom.namespaces` being sorted by `(org, namespace)`, the org's SSO links where it
    checks a verified email (`VERIFIED_EMAIL_SQL`), and the aliases of every person,
    `loom.person_aliases` by `(org, person, address)`, and whether a cached read runs at
    all depends on other principals' changes. So the request counts none of it, whoever
    the subject is. A failure still raises."""
    from server.core import pg
    from server.core.ch import uncounted_in_request

    with uncounted_in_request():
        if pg.enabled():
            rows = await _rows_in_postgres(
                org,
                subject,
                verified=verified,
                conn=conn,
                with_aliases=with_aliases,
                active_only=active_only,
                whole=whole,
            )
        else:
            rows = await _rows_in_clickhouse(
                org,
                subject,
                ch,
                verified=verified,
                with_aliases=with_aliases,
                active_only=active_only,
                whole=whole,
            )
    # Each bound counts before the filter below: a row it drops took a place of it too.
    if whole:
        if len(rows) > WHOLE_TIE_ROWS:
            raise TooManySpellings
    elif _WHOLE_TIES.get() and sum(1 for r in rows if not r.get("alias")) >= TIE_ROWS:
        raise TieCut
    # A stored address that spells another subject ties nothing: it is that principal's name.
    return [
        r for r in rows if not account_address_refusal(str(r.get("contact_email") or "").strip())
    ]


async def _rows_in_clickhouse(
    org: str,
    subject: str,
    ch: object | None,
    *,
    verified: bool,
    with_aliases: bool = False,
    active_only: bool = True,
    whole: bool = False,
) -> list[dict[str, Any]]:
    from server.core.ch import get_client

    client = ch or get_client()
    only_verified = f"AND {VERIFIED_EMAIL_SQL}" if verified else ""
    only_active = "AND ifNull(active, true) = true" if active_only else ""
    tie = f"""
        FROM loom.namespaces FINAL
        WHERE org = {{org:String}} {only_active}
          AND contact_email != '' {only_verified}
          AND (lower({{sub:String}}) = lower(owner_email)
               OR lower({{sub:String}}) = lower(contact_email))"""
    params: dict[str, Any] = {"org": org, "sub": subject}
    if whole:
        # The whole read: one pair past its bound, so a read that reaches it says the
        # store holds more.
        sql = f"SELECT DISTINCT owner_email, contact_email {tie} LIMIT {WHOLE_TIE_ROWS + 1}"
    elif not with_aliases:
        sql = f"SELECT owner_email, contact_email {tie} LIMIT {TIE_ROWS}"
    else:
        # The alias rows keep person and address lower-cased in Python, so a person is
        # folded with lowerUTF8 to meet a handle folded so, and `_verified_rows` keeps the
        # rows of a handle the tie found. After a bare UNION ALL the LIMIT binds the alias
        # branch: each person read holds at most the setting's bound.
        sql = f"""
        SELECT owner_email, contact_email, 0 AS alias {tie} LIMIT {TIE_ROWS}
        UNION ALL
        SELECT person, address, 1 FROM loom.person_aliases FINAL
        WHERE org = {{org:String}} AND state = 'verified'
          AND (address = {{low:String}} OR person = {{low:String}}
               OR lowerUTF8(person) IN (SELECT lowerUTF8(owner_email) {tie}))
        LIMIT {{limit:UInt32}}
        """
        params |= {"low": subject.lower(), "limit": _alias_limit()}
    rows: list[dict[str, Any]] = await client.query_all(sql, params=params)  # type: ignore[attr-defined]
    return rows


async def _rows_in_postgres(
    org: str,
    subject: str,
    *,
    verified: bool,
    conn: Any = None,
    with_aliases: bool = False,
    active_only: bool = True,
    whole: bool = False,
) -> list[dict[str, Any]]:
    from server.auth import pg_alias_rows
    from server.core import mode_steps, pg, pg_grants
    from server.core.pg_registry import equals, folded

    only_verified = f"AND {pg_grants.VERIFIED_EMAIL}" if verified else ""
    only_active = "AND n.active" if active_only else ""
    # The whole read: each pair once, one past its bound, as `_rows_in_clickhouse` asks.
    select, limit = ("SELECT DISTINCT", WHOLE_TIE_ROWS + 1) if whole else ("SELECT", TIE_ROWS)
    tie = (
        f"{select} n.owner_email, n.contact_email FROM loom.namespaces AS n"
        f" WHERE n.org = $1 {only_active} AND n.contact_email <> '' {only_verified}"
        f" AND ({equals(folded('n.owner_email'), folded('$2::text'))}"
        f" OR {equals(folded('n.contact_email'), folded('$2::text'))}) LIMIT {limit}"
    )
    if pg.unstorable((org, subject)):
        return []
    fetch = conn.fetch if conn is not None else pg.fetch
    if whole or not with_aliases:
        return [dict(r) for r in await fetch(tie, org, subject)]
    await mode_steps.ready(pg_alias_rows.STEP)
    sql = (
        f"WITH tie AS ({tie}) SELECT owner_email, contact_email, false AS alias FROM tie"
        " UNION ALL (SELECT a.person, a.address, true FROM loom.person_aliases AS a"
        " WHERE a.org = $1 AND a.state = 'verified' AND (a.address = $3 OR a.person = $3"
        f" OR a.person IN (SELECT {folded('owner_email')} FROM tie)) LIMIT $4)"
    )
    rows = [dict(r) for r in await fetch(sql, org, subject, subject.lower(), _alias_limit())]
    # `folded` lowers ASCII letters alone, as the tie matches, while a row keeps its person
    # as `str.lower()` lowers the handle: a handle with a capital beyond ASCII is read so.
    wide = sorted(
        {
            str(r["owner_email"]).lower()
            for r in rows
            if not r["alias"] and any(not c.isascii() and c.lower() != c for c in r["owner_email"])
        }
    )
    if wide:
        found = await pg_alias_rows.verified_for(org, wide, len(wide) * alias_max_cap())
        rows += [
            {"owner_email": r["person"], "contact_email": r["address"], "alias": True}
            for r in found
        ]
    return rows


def _alias_limit() -> int:
    """The verified aliases one tie can read: those of each account's person, of the
    subject and at its address, each holding at most the setting's upper bound."""
    return (TIE_ROWS + 1) * alias_max_cap()


async def read_aliases(org: str, subject: str, ch: object | None) -> list[str]:
    """`subject` and the spellings a verified email ties to it, read uncached, as private
    work inside a request (`_rows`); raises when the directory cannot be read
    (`subject_aliases` caches, and answers the subject alone on a failed read)."""
    return _tied(subject, await _rows(org, subject, ch))


def _tied(subject: str, rows: list[dict[str, Any]]) -> list[str]:
    out = [subject]
    for r in rows:
        for spelling in (str(r.get("owner_email") or ""), str(r.get("contact_email") or "")):
            if spelling and spelling.lower() not in {s.lower() for s in out}:
                out.append(spelling)
    return out


def invalidate(org: str, subjects: Iterable[str]) -> None:
    """Drop the cached reads of `org` that asked about, or found, one of
    `subjects`: a row naming them changed."""
    named = {s.lower() for s in subjects if s}
    _GENERATION[org] = _GENERATION.get(org, 0) + 1
    _CACHE.pop_where(
        lambda key, spellings: (
            key[0] == org and bool(named & {s.lower() for s in (key[1], *spellings)})
        )
    )


def invalidate_org(org: str) -> None:
    """Drop every cached read of `org`: a link or an unlink changed which of
    its accounts' emails are verified, and a link's owner may not be among
    the spellings a cached read found."""
    _GENERATION[org] = _GENERATION.get(org, 0) + 1
    _CACHE.pop_where(lambda key, _: key[0] == org)


def generation(org: str) -> int:
    """How many times this process has dropped `org`'s cached reads (`invalidate`,
    `invalidate_org`): a cache keyed by it misses once this process links, unlinks or
    changes an alias of the org's accounts."""
    return _GENERATION.get(org, 0)


def written_spellings(subject: str) -> list[str]:
    """The spellings of `subject` a change keyed by exact spelling reaches with no
    directory read: itself and, for an email, its lower case, which is how the directory
    keeps an address."""
    out = [subject]
    if "@" in subject and subject.lower() != subject:
        out.append(subject.lower())
    return out


async def spellings(
    org: str,
    subject: str,
    *,
    ch: object | None = None,
    conn: Any = None,
    verified_only: bool = False,
) -> list[str]:
    """Every spelling of `subject` a change keyed by exact spelling must reach
    (a revocation): itself, an email's lower case, and each spelling the
    directory ties to it, as stored, an unverified email too: a revocation
    reaching further fails closed. The subject first, then its lower case, then the
    tied spellings sorted, so two reads of one subject agree. Read whole and uncached,
    in one decision statement: every pair of handle and address of the accounts that
    name the subject, each once (`_rows`, unverified). A subject that more than
    `WHOLE_TIE_ROWS` pairs name raises `TooManySpellings`, and a directory that cannot be
    read raises too: never a part of the spellings, never a guess. With `verified_only`
    the read takes the pairs whose email is verified alone, under the same bound: what
    a subject revocation reaches of a subject past the bound of all its pairs. Under
    Postgres a caller inside a transaction passes its connection (`conn`), so the read
    waits for no second pooled connection."""
    from server.core.ch import decision_reads, own_write_reads

    if not subject:
        return []
    out = written_spellings(subject)
    if not has_aliases(subject):
        return out
    with own_write_reads(), decision_reads():
        rows = await _rows(org, subject, ch, verified=verified_only, conn=conn, whole=True)
    tied = {
        spelling
        for r in rows
        for spelling in (str(r.get("owner_email") or ""), str(r.get("contact_email") or ""))
        if spelling and spelling not in out
    }
    return out + sorted(tied)


async def canonical_subject(org: str, subject: str, *, ch: object | None = None) -> str:
    """The login handle for a human spelling (the row's `owner_email`), so a
    new grant is written under the one subject every read folds onto; the
    spelling as given when the directory ties no verified account to it. A verified
    alias's address gives its person's handle even when that handle is itself an email:
    a grant kept under the address would admit the person only while the alias ties them,
    while one under the handle stays theirs after the alias is removed. Read uncached, so
    a link or release another process just made cannot strand the grant; a failed read
    raises rather than guess."""
    if "@" not in subject:
        return subject
    rows, held = await _verified_rows(org, subject, ch)
    return _alias_holder(subject, held) or next(
        (s for s in _tied(subject, rows + held) if "@" not in s), subject
    )


async def alias_holders(
    org: str,
    addresses: Collection[str],
    *,
    granted_on: Collection[str] = (),
    fresh: bool = True,
    ch: object | None = None,
) -> dict[str, str]:
    """Each of `addresses`, and each address ever granted on a namespace of `granted_on`,
    lower-cased, that is a verified alias tying its person (`alias_rows.admitted`), mapped
    to the person's login handle as the account stores it: the subject
    `canonical_subject` writes a grant to the address under. The grant folds
    (`server.identity.store.grants`) read a row stored under such an address as the
    person's, as a revocation of the person (`verified_tie`) reaches it. The public
    principal holds none: a row under `public` is its grant, never an account's. One
    decision statement, which reads the granted addresses itself, and one more only when it
    finds an alias; none when no address is an email and no namespace is named. An address
    Postgres cannot store names no alias. With `fresh`, read past a link, a release or a
    grant another process just made; raises when the directory cannot be read."""
    from server.auth import alias_rows
    from server.core import pg
    from server.core.ch import decision_reads, get_client, own_write_reads

    wanted = sorted(
        {a.lower() for a in addresses if "@" in a and has_aliases(a) and not pg.unstorable(a)}
    )
    if not wanted and not granted_on:
        return {}
    _, found = await _tie_rows(org, [], ch, wanted, granted_on=sorted(set(granted_on)), fresh=fresh)
    # A granted address with no aliases (a service account's, a group's) names nobody.
    found = [(person, address) for person, address in found if has_aliases(address)]
    with own_write_reads() if fresh else nullcontext(), decision_reads():
        kept = await alias_rows.admitted(org, found, ch or get_client())
    held: dict[str, str] = {}
    for person, address in found:
        handle = kept.get((person, address))
        if handle is not None and not is_public(handle):
            # An address has one holder: the claim check, under the org's alias lease,
            # refuses an address another person holds (`alias_rows.judge`).
            held.setdefault(address, handle)
    return held


async def alias_holder(org: str, address: str, *, ch: object | None = None) -> str | None:
    """The login handle, as the account stores it, of the person holding `address` as a
    verified alias that ties them (`_verified_rows`); None when nobody does. Read past
    another process's write; raises when the directory cannot be read."""
    return _alias_holder(address, (await _verified_rows(org, address, ch))[1])


def _alias_holder(address: str, held: list[dict[str, Any]]) -> str | None:
    low = address.lower()
    return next((str(r["owner_email"]) for r in held if r["contact_email"] == low), None)


async def login_handle(org: str, subject: str, *, ch: object | None = None) -> str | None:
    """The login handle (`owner_email`) of the one account a verified email ties
    `subject` to, else `subject`; None when two accounts do. Lower-cased, so one person's
    tokens count once whatever their case. Read uncached; a failed read raises."""
    if "@" not in subject:
        return subject.lower()
    from server.core.ch import own_write_reads

    # A tie just made must count: one person read as two askers weakens the threshold.
    with own_write_reads():
        rows = await _rows(org, subject, ch)
    handles = {str(r["owner_email"]).lower() for r in rows if r.get("owner_email")}
    if len(handles) > 1:
        return None
    return next(iter(handles), subject.lower())


async def verified_spellings(org: str, subject: str, *, ch: object | None = None) -> list[str]:
    """`read_aliases` read past a link or release another process just made: the
    subject alone when it has no aliases. Raises when the directory cannot be read."""
    return (await verified_tie(org, subject, ch=ch, with_aliases=False))[0]


async def verified_owner(org: str, subject: str, *, ch: object | None = None) -> str | None:
    """The login handle (`owner_email`), as stored, of the active account `subject` is by
    its handle or its verified email: one that is no email first, as `canonical_subject`
    picks, then the first in sort order; None when none is. Read past a link another
    process just made; raises when the directory cannot be read."""
    from server.core.ch import own_write_reads

    with own_write_reads():
        rows = await _rows(org, subject, ch)
    owners = (str(r["owner_email"]) for r in rows if r.get("owner_email"))
    return min(owners, key=lambda o: ("@" in o, o), default=None)


async def _handles_in_postgres(org: str, low: str) -> list[dict[str, Any]]:
    """The read of `account_handles` on the registry's head for `low`, a name as
    `lower_utf8` lowers it: each stored handle once, in byte order, one past the bound, as
    the ClickHouse statement answers them. The head folds ASCII letters alone
    (`pg_registry.folded`). Where no capital beyond ASCII but the Kelvin sign lowers into
    `low`, a handle is matched with that sign read as `k`, on its index key, then whole
    (`pg_registry.equals`): the fold of the `namespaces_owner_address` index, which for a
    `low` with no `k` is the fold of every handle `lower_utf8` lowers to it. For any other
    `low` the statement lowers the fold the rest of the way (`ascii_case.translation`,
    whose table the first read of a process builds off the event loop): `İ` to the two
    characters it lowers to, each capital beyond ASCII that lowers to a character of `low`
    to that character, a capital `str.lower()` keeps and `lowerUTF8` lowers (U+A7DC)
    included, and the sigma that ends a word to the one within it, in `low` too. So a
    handle the statement reads lowers to `low`, or to `low` with a sigma in its other
    form. The caller's fold leaves out the second where `ascii_case.sigma_settled` holds
    for the name and the handle: the only kind of handle that takes a place of the bound
    and is not answered."""
    from server.core import pg
    from server.core.pg_registry import equals, folded

    await translation_ready()
    rest = translation(low)
    if rest is None or (rest[0] == KELVIN_SIGN and DOTTED_I not in low):
        address = folded("replace(owner_email, U&'\\212A', 'k')")
        named, args = equals(address, "$2::text"), [org, low]
    else:
        source, target, spelling = rest
        dotted = f"replace({folded('owner_email')}, U&'\\0130', U&'i\\0307')"
        named = f"translate({dotted}, $3::text, $4::text) = $2::text"
        args = [org, spelling, source, target]
    return await pg.fetch_rows(
        'SELECT DISTINCT owner_email COLLATE "C" AS owner_email FROM loom.namespaces'
        f" WHERE org = $1 AND active AND {named} ORDER BY 1 LIMIT {WHOLE_TIE_ROWS + 1}",
        *args,
    )


async def account_handles(org: str, name: str) -> tuple[list[str], bool]:
    """The login handles (`owner_email`), as stored and sorted, of the active accounts
    whose handle is `name` in any case, verified or not, with or without a contact email:
    what a subject revocation reaches by handle (`subject_revocation.revoke_in_org`). A
    case is read as ClickHouse's `lowerUTF8` reads it, on both sides: `str.lower()` keeps
    a few capitals `lowerUTF8` lowers (U+A7DC), and a handle holding one, or the letter it
    lowers to, is `name` in another case too. The ClickHouse statement also answers each
    handle `lowerUTF8` lowers to `name.lower()`, and the Postgres read each handle in the
    name's other sigma form, where `ascii_case.sigma_settled` does not hold for the name
    or the handle: Python may pick the other sigma there, and reaching further fails
    closed. The first `WHOLE_TIE_ROWS` of them in that order, and whether the directory
    holds more: either store answers each handle once, in order, one past the bound. Read
    past another replica's write, in one decision statement, or under Postgres from the
    registry's head, folded as `lower_utf8` folds (`_handles_in_postgres`); raises when
    the directory cannot be read. Private work inside a request, as `_rows` says."""
    from server.core import pg
    from server.core.ch import decision_reads, get_client, own_write_reads, uncounted_in_request

    if pg.enabled():
        low = lower_utf8(name)
        with uncounted_in_request():
            rows = await _handles_in_postgres(org, low)
        # The head's statement reads the name with a sigma in its other form as the name:
        # such a handle is dropped here, and still took a place of the statement's bound.
        # Where Python may pick another sigma than `lowerUTF8` for the name or the handle,
        # it is kept: reaching further fails closed.
        settled = sigma_settled(name)
        found = {
            h
            for h in (str(r["owner_email"]) for r in rows)
            if lower_utf8(h) == low or not (settled and sigma_settled(h))
        }
    else:
        # `name.lower()` too: where Python picks the other sigma for the name than
        # `lowerUTF8` (`sigma_settled`), the handles `lowerUTF8` lowers to Python's fold are
        # reached as well. For any other name it equals the first, or holds a capital
        # `lowerUTF8` lowers and so meets no handle.
        with own_write_reads(), decision_reads(), uncounted_in_request():
            rows = await get_client().query_all(
                "SELECT DISTINCT owner_email FROM loom.namespaces FINAL"
                " WHERE org = {org:String} AND ifNull(active, true) = true"
                " AND lowerUTF8(owner_email) IN (lowerUTF8({name:String}), {low:String})"
                f" ORDER BY owner_email LIMIT {WHOLE_TIE_ROWS + 1}",
                params={"org": org, "name": name, "low": name.lower()},
            )
        found = {str(r["owner_email"]) for r in rows}
    handles = sorted(found)
    return handles[:WHOLE_TIE_ROWS], len(rows) > WHOLE_TIE_ROWS


async def account_handle(org: str, name: str) -> str | None:
    """The login handle (`owner_email`), as stored, of the active account whose handle is
    `name` in any case as `str.lower()` reads a case (the first in sort order of the
    handles `account_handles` reads whose `str.lower()` is the name's): the user id an
    erasure under that handle matches exactly. Its callers compare a person's handle with
    a name and label by `str.lower()`, so a handle that is the name in another case only
    as `lowerUTF8` reads a case (U+A7DC for U+019B) is not answered. None when no
    account's handle is `name`. Raises `TooManySpellings` where that read ended at its
    bound with no handle that is `name`: the store may hold one past the bound, so the
    read answers neither a handle nor that there is none, and its caller stores under no
    spelling of its own."""
    found, more = await account_handles(org, name)
    low = name.lower()
    handles = [h for h in found if h.lower() == low]
    if not handles and more:
        log.warning(
            "aliases: the read of the handles that are %s in %s ended at its bound of %d"
            " rows with none; no handle is answered",
            log_value(repr(name)),
            log_value(repr(org)),
            WHOLE_TIE_ROWS,
        )
        raise TooManySpellings
    return next(iter(handles), None)


async def verified_handles(org: str, subject: str, *, ch: object | None = None) -> list[str]:
    """The login handles, as the accounts store them, of the people `subject` names: the
    person holding it as a verified alias that ties them, as `canonical_subject` reads it
    first, else each active account it is by its handle or its verified email, sorted. Two
    handles mean two accounts verified the address. Read past a link or release another
    process just made; raises when the directory cannot be read."""
    rows, held = await _verified_rows(org, subject, ch)
    if (holder := _alias_holder(subject, held)) is not None:
        return [holder]
    return sorted({str(r["owner_email"]) for r in rows if r.get("owner_email")})


async def verified_tie(
    org: str,
    subject: str,
    *,
    ch: object | None = None,
    with_aliases: bool = True,
    include_inactive: bool = False,
) -> tuple[list[str], bool]:
    """`subject` and every spelling naming the same person, the verified aliases too
    (`_verified_rows`) unless `with_aliases` is False, and whether an active account is
    `subject` by its handle or its verified email (a login handle that is itself an email
    counts), or a person holds it as a verified alias. `include_inactive` reads a
    deactivated account as an active one, for a caller that keys a departed person. Read
    past a link or release another process just made; raises when the directory cannot be
    read."""
    rows, held = await _verified_rows(
        org, subject, ch, with_aliases=with_aliases, include_inactive=include_inactive
    )
    return _tied(subject, rows + held), bool(rows or held)


async def _verified_rows(
    org: str,
    subject: str,
    ch: object | None,
    *,
    with_aliases: bool = True,
    include_inactive: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The accounts a verified email ties `subject` to, and, with `with_aliases`, the
    verified aliases at its address, of it, or of a person those accounts are that tie
    their person (`alias_rows.admitted`), as account rows (`owner_email` the handle as the
    account stores it, `contact_email` the address): one statement, and a second only when
    it finds an alias. Active accounts only, unless `include_inactive`. Decision
    statements, read past a link or release another process just made; none for a subject
    with no aliases. Raises when the directory cannot be read."""
    from server.auth import alias_rows
    from server.core.ch import decision_reads, get_client, own_write_reads

    if not has_aliases(subject):
        return [], []
    low = subject.lower()
    with own_write_reads(), decision_reads():
        rows = await _rows(
            org, subject, ch, with_aliases=with_aliases, active_only=not include_inactive
        )
        accounts = [r for r in rows if not r.get("alias")]
        # The statement folds a person with lowerUTF8 to meet a handle, so it also reaches
        # another account's handle that only lowerUTF8 folds onto this one (U+A7DC and
        # U+019B); an alias ties as `alias_rows._holders` matches, by `str.lower()`.
        persons = {low, *(str(r["owner_email"]).lower() for r in accounts)}
        found = list(
            dict.fromkeys(
                (str(r["owner_email"]), str(r["contact_email"]))
                for r in rows
                if r.get("alias")
                and (
                    str(r["contact_email"]).lower() == low
                    or str(r["owner_email"]).lower() in persons
                )
            )
        )
        kept = await alias_rows.admitted(
            org, found, ch or get_client(), include_inactive=include_inactive
        )
    return accounts, [{"owner_email": kept[p], "contact_email": p[1]} for p in found if p in kept]


def tie_key(subject: str) -> str:
    """`subject` as the tie matches it: ASCII letters lower-cased alone, as ClickHouse's
    lower() and Postgres's `pg_registry.folded` lower them."""
    return ascii_lower(subject)


async def verified_ties(
    org: str,
    subjects: Collection[str],
    *,
    ch: object | None = None,
    include_inactive: bool = False,
) -> dict[str, list[str]]:
    """Each of `subjects` that names one person, mapped to the person's spellings. An
    active account by its handle or its verified email, as given, maps to itself first,
    then the account's handle and verified emails, so one verified email names the
    account's other verified emails too. Else a verified alias at its address that ties
    its person (`alias_rows.admitted`) maps to the person's handle and verified emails,
    never to the address itself: a group's member list is read by those spellings, so a
    membership stored under the address gives the person nothing. One decision statement
    for the whole list's accounts and aliases, one more only when it finds an alias, and
    one for the handles found that were not asked. A subject that two accounts or two persons
    hold is left out, as `login_handle` reads it: the person may be either, so neither
    one's spellings answer for them. A subject that names nobody, one with no aliases and
    one no store holds are left out too. `include_inactive` reads a deactivated account as
    an active one, as `verified_tie` does, for a caller that keys departed people. Read past
    a link or release another process just made; raises when the directory cannot be
    read."""
    from server.auth import alias_rows
    from server.core import pg
    from server.core.ch import decision_reads, get_client, own_write_reads

    asked: dict[str, list[str]] = {}
    for s in subjects:
        if has_aliases(s) and not pg.unstorable(s):
            asked.setdefault(tie_key(s), []).append(s)
    if not asked:
        return {}
    # An alias is an email address, kept lower-cased as `str.lower()` lowers it.
    addresses = sorted({s.lower() for spelled in asked.values() for s in spelled if "@" in s})
    tied, found = await _tie_rows(
        org, list(asked), ch, addresses, include_inactive=include_inactive
    )
    with own_write_reads(), decision_reads():
        kept = await alias_rows.admitted(
            org, found, ch or get_client(), include_inactive=include_inactive
        )
    holders: dict[str, set[str]] = {}  # an alias's address -> its persons' handles
    for (_, address), handle in kept.items():
        holders.setdefault(address, set()).add(handle)
    owners = {_owner_key(r) for rows in tied.values() for r in rows}
    owners |= {tie_key(h) for held in holders.values() for h in held}
    if unasked := sorted(o for o in owners - tied.keys() if has_aliases(o)):
        tied |= (await _tie_rows(org, unasked, ch, include_inactive=include_inactive))[0]

    def account(key: str) -> list[dict[str, Any]] | None:
        """The rows of the one account `key` ties: those that tie it, then the account's
        others; None when `key` ties two accounts or none."""
        own = tied.get(key, [])
        handles = {_owner_key(r) for r in own}
        if len(handles) != 1:
            return None
        (handle,) = handles
        if handle == key:
            return own
        # The handle's own rows alone: another account that verified it is not this one.
        return own + [r for r in tied.get(handle, ()) if _owner_key(r) == handle]

    out: dict[str, list[str]] = {}
    for key, spelled in asked.items():
        if key in tied:
            if (rows := account(key)) is not None:
                out |= {s: _tied(s, rows) for s in spelled}
            continue
        for s in spelled:
            held = holders.get(s.lower(), set())
            if len(held) != 1:
                continue
            (holder,) = held
            if (rows := account(tie_key(holder))) is not None:
                out[s] = _tied(holder, rows)
    return out


def _owner_key(row: dict[str, Any]) -> str:
    """The `tie_key` of the account a directory row is."""
    return tie_key(str(row.get("owner_email") or ""))


async def _tie_rows(
    org: str,
    keys: list[str],
    ch: object | None,
    addresses: list[str] | None = None,
    *,
    granted_on: list[str] | None = None,
    fresh: bool = True,
    include_inactive: bool = False,
) -> tuple[dict[str, list[dict[str, Any]]], list[tuple[str, str]]]:
    """The accounts tying each of `keys` (each a `tie_key`) by a verified email, as `_rows`
    reads them, in one decision statement: each key that has one mapped to its rows, at
    most `TIE_ROWS` a key, so a key that many accounts share crowds out no other. Active
    accounts only, unless `include_inactive`. With `addresses` (lower-cased), or
    `granted_on` (namespaces whose granted addresses are read in the statement), the same
    statement answers the verified aliases at each, as (person, address) pairs, which tie
    only once `alias_rows.admitted` keeps them. No statement when there is nothing to read.
    With `fresh`, read past another replica's write. Private work inside a request, as
    `_rows` says."""
    from server.core import pg
    from server.core.ch import decision_reads, own_write_reads, uncounted_in_request

    active_only = not include_inactive
    with own_write_reads() if fresh else nullcontext(), decision_reads(), uncounted_in_request():
        if pg.enabled():
            rows = await _ties_in_postgres(
                org, keys, addresses or [], granted_on or [], active_only=active_only
            )
        else:
            rows = await _ties_in_clickhouse(
                org, keys, addresses or [], ch, granted_on or [], active_only=active_only
            )
    found: dict[str, list[dict[str, Any]]] = {}
    held: list[tuple[str, str]] = []
    for r in rows:
        if account_address_refusal(str(r.get("contact_email") or "").strip()):
            continue  # a stored address that spells another subject, as `_rows` drops it
        if r.get("alias"):
            held.append((str(r["owner_email"]), str(r["contact_email"])))
        else:
            found.setdefault(str(r["tie_key"]), []).append(r)
    return found, held


async def _ties_in_clickhouse(
    org: str,
    keys: list[str],
    addresses: list[str],
    ch: object | None,
    granted_on: list[str],
    *,
    active_only: bool = True,
) -> list[dict[str, Any]]:
    """The accounts `_rows` reads for each of `keys` (each a `tie_key`), each pair once a
    key, keyed by the `tie_key` it matched, and the verified aliases at each of
    `addresses`, and at each address ever granted on a namespace of `granted_on`, keyed by
    the address, at most `TIE_ROWS` an address. A list longer than one form field is bound
    in several (`ch_params.one_of`). A branch with nothing to match is not sent."""
    from server.core import ch_params
    from server.core.ch import get_client

    client = ch or get_client()
    branches: list[str] = []
    params: dict[str, Any] = {"org": org}
    if keys:
        only_active = "AND ifNull(active, true) = true" if active_only else ""
        by_owner, by_keys = ch_params.one_of("lower(owner_email)", keys, "keys")
        by_contact, _ = ch_params.one_of("lower(contact_email)", keys, "keys")
        by_key, _ = ch_params.one_of("tie_key", keys, "keys")
        params |= by_keys
        branches.append(f"""
        SELECT DISTINCT tie_key, owner_email, contact_email, 0 AS alias FROM (
            SELECT arrayJoin([lower(owner_email), lower(contact_email)]) AS tie_key,
                   owner_email, contact_email
            FROM loom.namespaces FINAL
            WHERE org = {{org:String}} {only_active}
              AND contact_email != '' AND {VERIFIED_EMAIL_SQL}
              AND ({by_owner} OR {by_contact}))
        WHERE {by_key}
        LIMIT {TIE_ROWS} BY tie_key""")
    if addresses or granted_on:
        at_address, more = ch_params.one_of("address", addresses, "addresses")
        params |= more
        if granted_on:
            # Every grant row, revoked or replaced too (no FINAL): a superset of the live
            # subjects, read on the table's key prefix.
            params["granted_on"] = granted_on
            at_address += (
                " OR address IN (SELECT lowerUTF8(subject) FROM loom.namespace_grants"
                " WHERE org = {org:String} AND namespace IN {granted_on:Array(String)}"
                " AND position(subject, '@') > 0)"
            )
        # Each LIMIT BY binds its own branch of the UNION ALL. Named as the accounts' branch
        # names its columns: it may be the only branch.
        branches.append(f"""
        SELECT address AS tie_key, person AS owner_email, address AS contact_email, 1 AS alias
        FROM loom.person_aliases FINAL
        WHERE org = {{org:String}} AND state = 'verified' AND ({at_address})
        LIMIT {TIE_ROWS} BY address""")
    if not branches:
        return []
    rows: list[dict[str, Any]] = await client.query_all(  # type: ignore[attr-defined]
        "\n        UNION ALL".join(branches), params=params
    )
    return rows


async def _ties_in_postgres(
    org: str,
    keys: list[str],
    addresses: list[str],
    granted_on: list[str],
    *,
    active_only: bool = True,
) -> list[dict[str, Any]]:
    """`_ties_in_clickhouse` from the registry's, the links' and the aliases' heads, one
    indexed read a key and an address, and the grants' head for the addresses granted on
    `granted_on`."""
    from server.auth import pg_alias_rows
    from server.core import mode_steps, pg, pg_grants
    from server.core.pg_registry import equals, folded

    branches: list[str] = []
    args: list[Any] = [org]
    if keys:
        only_active = "AND n.active" if active_only else ""
        args.append(keys)
        branches.append(
            "SELECT k.tie_key, t.owner_email, t.contact_email, false AS alias"
            " FROM unnest($2::text[]) AS k(tie_key)"
            " CROSS JOIN LATERAL (SELECT DISTINCT n.owner_email, n.contact_email"
            " FROM loom.namespaces AS n"
            f" WHERE n.org = $1 {only_active} AND n.contact_email <> ''"
            f" AND {pg_grants.VERIFIED_EMAIL}"
            f" AND ({equals(folded('n.owner_email'), 'k.tie_key')}"
            f" OR {equals(folded('n.contact_email'), 'k.tie_key')}) LIMIT {TIE_ROWS}) AS t"
        )
    if addresses or granted_on:
        await mode_steps.ready(pg_alias_rows.STEP)
        args.append(addresses)
        source = f"unnest(${len(args)}::text[])"
        if granted_on:
            args.append(granted_on)
            source = (
                f"(SELECT {source} UNION SELECT lower(g.subject) FROM loom.namespace_grants AS g"
                f" WHERE g.org = $1 AND g.namespace = ANY(${len(args)}::text[])"
                " AND strpos(g.subject, '@') > 0)"
            )
        # Named as the accounts' branch names its columns: it may be the only branch.
        branches.append(
            "SELECT d.address AS tie_key, a.person AS owner_email,"
            " a.address AS contact_email, true AS alias"
            f" FROM {source} AS d(address)"
            " CROSS JOIN LATERAL (SELECT person, address FROM loom.person_aliases"
            " WHERE org = $1 AND state = 'verified' AND address = d.address"
            f" LIMIT {TIE_ROWS}) AS a"
        )
    if not branches:
        return []
    return await pg.fetch_rows(" UNION ALL ".join(branches), *args)


# `held_by_loom_principal`'s account branch under the ClickHouse authority.
_CH_ACCOUNT_HELD = f"""
            SELECT 1 FROM loom.namespaces FINAL
            WHERE org = {{org:String}}
              AND (lowerUTF8(owner_email) = lowerUTF8({{e:String}})
                   OR (contact_email != '' AND lowerUTF8(contact_email) = lowerUTF8({{e:String}})
                       AND {VERIFIED_EMAIL_SQL}))"""
# Its grant branch, `{within}` the namespaces asked of ('' for every one).
_CH_GRANTS_HELD = """
            SELECT 1 FROM loom.namespace_grants FINAL
            WHERE org = {{org:String}}{within} AND lowerUTF8(subject) = lowerUTF8({{e:String}})"""
# The term that binds the grant and ledger branches to the namespaces an administrator
# asks of.
_WITHIN = " AND namespace IN {ns:Array(String)}"


async def held_by_loom_principal(
    org: str,
    email: str,
    *,
    namespaces: Collection[str] | None = None,
    ch: object | None = None,
) -> bool:
    """Whether `email` names a Loom principal of `org`: an account whose login handle it is
    (verified or not, with or without a contact email, active or not), an account whose
    verified contact email it is, a grant written under it (any status, revoked
    included), or a ledger row of kind `request`, in either stream, whose subject it is
    with no `impersonated_by`: a bearer acting as itself, which an operator-minted user
    token with no grant and no account row leaves. A trusted caller acting for someone
    sets `impersonated_by` on every request row, so a person it only named never counts;
    a row of another kind (a deferred verdict) does not record it, so only request rows
    are read.

    A person erasure keeps every receipt and ledger row that names a Loom principal for a
    user erasure, so a doubt answers true: a departed user keeps a Loom user id. Each
    column and `email.lower()` are both folded with `lowerUTF8`, as the erasure
    predicates fold a stored name and the person's spellings (`ch_params.spelled`), so a
    capital Python keeps and `lowerUTF8` lowers (U+A7DC) matches as they match it. One
    statement, read uncached past other replicas' writes. Under the Postgres authority
    the grants and the accounts with their links are read from their heads first
    (`pg_grants.subject_candidates`, `_account_candidates`): a name read back that
    `str.lower()` lowers to `email.lower()` answers true, and the statement reads the
    ledger and folds the other names read back with `lowerUTF8`, as the person terms
    fold them (`_folded_heads`). Raises when any of it cannot be read, or before the
    grants' or the links' copy has passed.

    With `namespaces`, as an administrator of those namespaces alone can tell
    (`_held_within`): a grant or a request row of another namespace holds nothing.
    Without, the statement reads the org's whole ledger on a false answer, and under
    ClickHouse-only every account of the org and the org's SSO links
    (`VERIFIED_EMAIL_SQL`), so inside a request it is private work under either authority
    and the request counts none of it, the person's own rows included, as with a grant
    fold. Under the Postgres authority the head reads before it, by key, stay counted."""
    from server.core import pg, pg_grants
    from server.core.ch import get_client, uncounted_in_request

    e = email.lower()
    client = ch or get_client()
    if namespaces is not None:
        return await _held_within(org, e, sorted(set(namespaces)), client)
    heads = [_CH_ACCOUNT_HELD, _CH_GRANTS_HELD.format(within="")]
    params: dict[str, Any] = {"org": org, "e": e}
    if pg.enabled():
        # The ClickHouse grants and links stopped at their copies: a later one is the head's.
        names = await pg_grants.subject_candidates(org, e)
        if not any(n.lower() == e for n in names):
            names += await _account_candidates(org, e)
        if any(n.lower() == e for n in names):
            return True
        held, more = _folded_heads(names)
        heads, params = [f"\n            SELECT 1 WHERE {held}"], params | more
    with uncounted_in_request():
        return await _ledger_held(client, heads, "", params)


def _folded_heads(names: list[str]) -> tuple[str, dict[str, Any]]:
    """The condition that holds `{e:String}` when `lowerUTF8` folds it onto one of `names`,
    the names a Postgres head read back, and its parameters: `str.lower()` keeps a capital
    `lowerUTF8` lowers (U+A7DC), and the person terms fold with `lowerUTF8`, so a name read
    back that folds so to the address holds it. Each name is bound once."""
    from server.core import ch_params

    return ch_params.spelled_in("{e:String}", sorted(set(names)), "heads")


async def _held_within(org: str, e: str, namespaces: list[str], client: Any) -> bool:
    """`held_by_loom_principal` as an administrator of `namespaces` alone can tell: a grant
    on one of them or a request row of one of them, read on the request in one statement
    (under the Postgres authority, the grants from their head first), each table by its
    `(org, namespace)` key prefix; then, only when neither holds `e`, an account as for
    the whole org, read as private work inside a request (`ch.uncounted_in_request`): the
    registry is the org's, and its read takes in other principals' accounts. So the
    answer does not depend on another namespace's rows or another principal's account,
    and the statements the request counts read those namespaces' rows. The granule at
    each end of their key range in each part can also hold rows of the namespace next to
    it, and the read counts those rows; the Postgres grant head has no such edge. Under
    the Postgres authority the names each head reads back are folded with `lowerUTF8`
    (`_folded_heads`): the grant names of `namespaces` in the counted statement bound to
    them, beside the ledger, and the account names in a statement of their own, run as
    private work, only when the head read some back."""
    from server.core import pg, pg_grants
    from server.core.ch import own_write_reads, uncounted_in_request

    heads = [_CH_GRANTS_HELD.format(within=_WITHIN)]
    params: dict[str, Any] = {"org": org, "e": e, "ns": namespaces}
    if pg.enabled():
        names = await pg_grants.subject_candidates(org, e, namespaces=namespaces)
        if any(n.lower() == e for n in names):
            return True
        held, more = _folded_heads(names)
        heads, params = [f"\n            SELECT 1 WHERE {held}"], params | more
    if await _ledger_held(client, heads, _WITHIN, params):
        return True
    with uncounted_in_request():
        if pg.enabled():
            names = await _account_candidates(org, e)
            if any(n.lower() == e for n in names):
                return True
            if not names:
                return False
            held, more = _folded_heads(names)
            rows = await client.query_all(f"SELECT 1 AS held WHERE {held}", params={"e": e, **more})
            return bool(rows)
        with own_write_reads():
            rows = await client.query_all(
                f"{_CH_ACCOUNT_HELD}\n            LIMIT 1", params={"org": org, "e": e}
            )
    return bool(rows)


async def _ledger_held(client: Any, heads: list[str], within: str, params: dict[str, Any]) -> bool:
    """Whether a request row of the org `within` the namespaces bound (every one for ''),
    or a row one of the branches `heads` reads, holds `params["e"]`: one statement."""
    from server.core.ch import class_timeout_s, own_write_reads, statement_timeout
    from server.core.event_source import ALL_EVENTS

    ledger = f"""
            SELECT 1 FROM {ALL_EVENTS}
            WHERE org = {{org:String}}{within} AND kind = 'request'
              AND lowerUTF8(subject) = lowerUTF8({{e:String}}) AND impersonated_by = ''"""
    branches = "\n            UNION ALL".join([*heads, ledger])
    # The outer SELECT carries the LIMIT: after a bare UNION ALL it binds its last branch.
    sql = f"""
        SELECT 1 AS held FROM ({branches}
        )
        LIMIT 1
        """
    # No sort key orders the ledger by subject, so a false answer reads the whole ledger of
    # the org, or of the namespaces bound: the DDL class's deadline, as an erasure's
    # whole-org count takes.
    with own_write_reads(), statement_timeout(class_timeout_s("ddl")):
        rows = await client.query_all(sql, params=params)
    return bool(rows)


async def _account_candidates(org: str, low: str) -> list[str]:
    """`held_by_loom_principal`'s account branch on the registry's and the links' heads:
    the handles and verified contact emails of `org`'s accounts that may be `low` in some
    case, each whose ASCII letters lowered are `low` and each wider than ASCII
    (`folded_or_wide`), for the caller to fold. Refuses until the links' copy has passed:
    a command run beside a booting server would find no link."""
    from server.auth import pg_sso_links
    from server.core import mode_steps, pg, pg_grants
    from server.core.pg_registry import folded_or_wide

    await mode_steps.ready(pg_sso_links.STEP)
    rows = await pg.fetch_rows(
        f"SELECT DISTINCT n.owner_email, n.contact_email, {pg_grants.VERIFIED_EMAIL} AS verified"
        " FROM loom.namespaces AS n WHERE n.org = $1"
        f" AND ({folded_or_wide('n.owner_email', '$2')}"
        f" OR (n.contact_email <> '' AND {folded_or_wide('n.contact_email', '$2')}))",
        org,
        low,
    )
    return [
        name
        for r in rows
        for name in (str(r["owner_email"]), str(r["contact_email"]) if r["verified"] else "")
        if name
    ]


__all__ = [
    "TieCut",
    "TooManySpellings",
    "account_grant_spellings",
    "account_grant_subjects",
    "account_handle",
    "account_handles",
    "account_spellings",
    "alias_holder",
    "aliases_of",
    "canonical_subject",
    "generation",
    "grant_spellings",
    "held_by_loom_principal",
    "invalidate",
    "invalidate_org",
    "login_handle",
    "read_aliases",
    "spellings",
    "subject_aliases",
    "tie_key",
    "verified_handles",
    "verified_owner",
    "verified_spellings",
    "verified_tie",
    "verified_ties",
    "whole_ties",
    "written_spellings",
]
