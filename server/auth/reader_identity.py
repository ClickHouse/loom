"""The person a verified credential may read mirrored document lists as, the bot that
reads them through the identity labels its row declares, whether an address a mapping
names is a person's, and the identity its per-item reads are attributed to."""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.auth import aliases, fail_closed, pg_sso_links
from server.auth.jwt import AuthInfo
from server.core import ch_params, pg
from server.core.background import bounded_gather
from server.core.grant_sql import VERIFIED_EMAIL_SQL, org_links_sql
from server.core.principals import SERVICE_ACCOUNT, in_org
from server.core.ttl_cache import TtlCache
from server.settings import settings

log = logging.getLogger(__name__)

# (org, address lower-cased, the org's alias generation) -> whether the address is a
# person's, kept grant_cache_ttl_seconds from the read's start.
_PERSONS: TtlCache[tuple[str, str, int], bool] = TtlCache(
    lambda: settings.grant_cache_ttl_seconds, name="auth.person_addresses", maxsize=10_000
)
# Directory reads one person check keeps in flight: each is one to three statements.
_PERSON_READS_AT_ONCE: Final = 8  # not a setting: one call's fan-out, not a policy


def reader_subject(auth: AuthInfo | None) -> str:
    """A primary session's subject or an explicit personal token's creator, else nobody.

    The caller resolves this spelling through the directory; token ownership and an
    email-shaped subject alone prove no verified email or hosted domain.
    """
    if (
        auth is None
        or not settings.auth_actually_required()
        or auth.impersonated_by
        or auth.agent_principal
        or auth.read_user_id
    ):
        return ""
    if auth.reads_as_creator:
        return auth.creator
    if auth.session_id and not auth.creator and not auth.is_service_account:
        return auth.subject
    return ""


def reader_in(auth: AuthInfo | None, org: str) -> str:
    """`reader_subject` as the token reads in `org`: an operator in another org reads as
    `platform:<subject>` (`in_org`), which no verified identity of a member who shares
    its handle resolves to, so it reads what is open to anyone."""
    return in_org(auth, org, reader_subject(auth))


def signed_in_subject(auth: AuthInfo | None) -> str:
    """The subject of a person's own sign-in session, issued at a known time in one org;
    '' for any other token, one reading as its creator included. The one token a
    person's connected account is driven from (`connected_accounts.own_subject`); a live
    read of it may also come from their personal agent token (`live_accounts_subject`).
    Wider than `sessions.is_primary_session`, which an act only the person may take
    requires: it admits a third-party client's sign-in session (`first_party` false) and a
    token made from a session (`parents`)."""
    subject = reader_subject(auth)
    if (
        auth is None
        or not subject
        or auth.org in ("", "*")
        or auth.issued_at is None
        or auth.reads_as_creator
    ):
        return ""
    return subject


def live_accounts_subject(auth: AuthInfo | None) -> str:
    """The creator of a personal agent token that carries the signed `live_accounts`
    claim, issued at a known time in one org: the person whose connected accounts it reads
    live and as whom its `obo` legs run (`connected_accounts.reading_subject`,
    `leg_identity.identity_for`); '' for any other token. The token reads as its creator
    (`reader_subject`, so no acting-for, end user or agent principal), is a service
    account's made from another token, and is no delegation token, whose bot reads under
    the person's consent instead. A person's own sign-in session is `signed_in_subject`'s,
    never this one's."""
    if (
        auth is None
        or not auth.live_accounts
        or not auth.reads_as_creator
        or not auth.is_service_account
        or not auth.creator
        or auth.act
        or auth.org in ("", "*")
        or auth.issued_at is None
    ):
        return ""
    return reader_subject(auth)


def writer_identity(auth: AuthInfo | None, *, bot_family: str) -> str:
    """Whom a request's per-item reads and writes are attributed to across its runs:
    `ses:<sid>` on a sign-in session (a dashboard, CLI or OAuth client login), else
    `bot:<bot_family>` for a request that follows the bot rules (a bot's own, delegated
    and acting-for tokens share it), else `tok:<jti>` for the token alone; '' with auth
    off. A caller passes the run family of a bot-rule request as `bot_family`, '' for any
    other."""
    if auth is None or not settings.auth_actually_required():
        return ""
    if auth.session_id:
        return f"ses:{auth.session_id}"
    if bot_family:
        return f"bot:{bot_family}"
    return f"tok:{auth.token_id}"


@dataclass(frozen=True)
class ReaderIdentity:
    subject: str
    emails: frozenset[str]
    domains: frozenset[str]


@dataclass(frozen=True)
class BotReader:
    """A registered bot reading on its own token: its subject (`sa:<name>`) and the
    identity labels its row declares, which a namespace administrator maps, on a mirrored
    source, to principals that source's lists name."""

    subject: str
    labels: tuple[str, ...]


def bot_name(auth: AuthInfo | None) -> str:
    """The name of the bot whose labels `auth` would read mirrored lists through: an
    `sa:<name>` subject (no agent's) on its own token, which acts for nobody, names no end
    user, was made from no other token and reads as no person (`reader_subject`), or the
    answer token the assistant minted from such a token (`reads_as_bot`), on a deployment
    that requires sign-in; '' for every other credential. Reads nothing: the token cannot
    tell a bot from another service account (a self-signup agent's or one minted from the
    CLI), so whether an active bot holds the name is its row's answer (`bot_reader`)."""
    if (
        auth is None
        or not settings.auth_actually_required()
        or not auth.is_service_account
        or auth.impersonated_by
        or auth.act
        or auth.agent_principal
        or auth.read_user_id
        or reader_subject(auth)
    ):
        return ""
    # Of the tokens made from another, only that answer reads as the bot: it names the bot
    # its creator, and the assistant signs the claim only into an answer of the bot's own.
    if (auth.creator or auth.parents) and not (auth.reads_as_bot and auth.creator == auth.subject):
        return ""
    name = auth.subject.removeprefix(SERVICE_ACCOUNT)
    return name if name != auth.subject and ":" not in name else ""


async def bot_reader(auth: AuthInfo | None, org: str) -> BotReader | None:
    """The bot `auth` is (`bot_name`) with the labels its row in `org` declares
    (`bot_flags.for_subject`), never the token's, so a replace that changes them reaches
    its next request. None for a credential `bot_name` names no bot for, which costs no
    row read, and for an `sa:` token no active bot holds or one whose bot declares no
    label, each after one memoised row read. BackendUnavailableError when the row cannot
    be read, for any `sa:` token `bot_name` names: the caller fails closed."""
    name = bot_name(auth)
    if not name or auth is None:
        return None
    from server.auth import bot_flags

    labels = (await bot_flags.for_subject(org, name)).reads_as
    return BotReader(auth.subject, labels) if labels else None


# The contact rows one reader may hold; past them the reader is not resolved.
# not a setting: a bound on one person's contact rows, the same on every deployment
_ROWS_MAX: Final = 128


# The statement of a reader's contact rows, filled in with `str.format`: each active
# verified account `accounts` matches, with its link's signed domain and issuer, and each
# verified alias `aliases` matches, a row of its person with no password and no link; at
# most `limit` rows. The outer SELECT carries the LIMIT: after a bare UNION ALL it binds its
# last branch. It takes in every account of the org, `loom.namespaces` being sorted by
# `(org, namespace)`, and the org's SSO links twice, in the verified-email check
# (`VERIFIED_EMAIL_SQL`) and in the join of the links (`org_links_sql`), each with the rest
# of their granules, other orgs' links. So it is private work inside a request
# (`resolve_reader`), and the request counts none of it.
_CONTACT_ROWS_SQL: Final = """
SELECT * FROM (
    SELECT n.namespace AS namespace, n.owner_email AS owner_email,
           n.contact_email AS contact_email, n.password_hash AS password_hash,
           s.hosted_domain AS hosted_domain, s.issuer AS issuer
    FROM (
        SELECT org, namespace, owner_email, contact_email, password_hash
        FROM loom.namespaces FINAL
        WHERE org = {{org:String}} AND active = 1 AND contact_email != ''
          AND {verified}
          AND ({accounts})
        LIMIT {limit}
    ) AS n
    LEFT JOIN ({links}) AS s
    ON n.org = s.org AND n.namespace = s.namespace AND n.contact_email = s.email
    UNION ALL
    SELECT '' AS namespace, person AS owner_email, address AS contact_email,
           '' AS password_hash, '' AS hosted_domain, '' AS issuer
    FROM loom.person_aliases FINAL
    WHERE org = {{org:String}} AND state = 'verified'
      AND {aliases}
)
LIMIT {limit}
"""
# The org's links, with each one's signed domain and issuer.
_LINKS: Final = org_links_sql("hosted_domain", "issuer")
# One reader's rows: the accounts its canonical handle owns or that hold its address, and
# the verified aliases of that handle, lower-cased as the alias rows keep it.
_READER_SQL: Final = _CONTACT_ROWS_SQL.format(
    verified=VERIFIED_EMAIL_SQL,
    links=_LINKS,
    accounts=(
        "lower(owner_email) = lower({owner:String}) OR lower(contact_email) = lower({sub:String})"
    ),
    aliases="person = {person:String}",
    limit=_ROWS_MAX + 1,
)
# The handles the subjects' addresses are read as: the owner of each verified account at one
# of them and the person of each verified alias at one, lower-cased. Their other accounts and
# aliases are read with the subjects' own, as `resolve_reader` reads a canonical handle's;
# `_Found.canonical` keeps a handle only when it holds the address alone.
_HANDLES_SQL: Final = f"""
            SELECT lower(owner_email) FROM loom.namespaces FINAL
            WHERE org = {{org:String}} AND active = 1 AND contact_email != ''
              AND {VERIFIED_EMAIL_SQL} AND lower(contact_email) IN {{subs:Array(String)}}
            UNION ALL
            SELECT person FROM loom.person_aliases FINAL
            WHERE org = {{org:String}} AND state = 'verified'
              AND address IN {{subs:Array(String)}}"""
# Many readers' rows: those of each subject and of each handle its address is read as.
_READERS_SQL: Final = _CONTACT_ROWS_SQL.format(
    verified=VERIFIED_EMAIL_SQL,
    links=_LINKS,
    accounts=(
        "lower(owner_email) IN {subs:Array(String)} OR lower(contact_email) IN {subs:Array(String)}"
        f" OR lower(owner_email) IN ({_HANDLES_SQL})"
    ),
    aliases=(
        "(person IN {subs:Array(String)} OR address IN {subs:Array(String)}"
        f" OR person IN ({_HANDLES_SQL}))"
    ),
    limit="{cap:UInt32}",
)


async def resolve_reader(org: str, subject: str, *, ch: Any = None) -> ReaderIdentity | None:
    """Resolve actual verified contact rows uncached, and the person's verified aliases
    (`server.auth.alias_rows`) as addresses of theirs that carry no domain, those that tie
    their person (`alias_rows.admitted`, a second statement only when an alias is found); a
    pending alias proves nothing. The person is the canonical subject, which an alias's
    address names too. Under Postgres from the registry's, the links' and the aliases'
    heads. Every read is private work inside a request, which counts none of it: the
    contact rows take in every account of the org and the org's SSO links
    (`_CONTACT_ROWS_SQL`), as the subject's canonical handle and the aliases' admission
    take in every account (`aliases._rows`)."""
    from server.auth import alias_rows
    from server.auth.aliases import canonical_subject
    from server.core.ch import get_client, own_write_reads, uncounted_in_request

    if not org or not subject:
        return None
    ch = ch or get_client()
    with own_write_reads():
        canonical = await canonical_subject(org, subject, ch=ch)
        with uncounted_in_request():  # `_CONTACT_ROWS_SQL`
            if pg.enabled():
                rows = await pg_sso_links.reader_rows(org, subject, canonical, _ROWS_MAX + 1)
            else:
                rows = await ch.query_all(
                    _READER_SQL,
                    params={
                        "org": org,
                        "sub": subject,
                        "owner": canonical,
                        "person": canonical.lower(),
                    },
                )
        if len(rows) > _ROWS_MAX:
            return None
        # An alias arm's row has no namespace: an account row always has one.
        found = {(r["owner_email"], r["contact_email"]) for r in rows if not r["namespace"]}
        if found:
            kept = await alias_rows.admitted(org, found, ch)
            rows = [
                r for r in rows if r["namespace"] or (r["owner_email"], r["contact_email"]) in kept
            ]
    return _identity(canonical, rows)


async def resolve_readers(
    org: str, subjects: Sequence[str], *, ch: Any = None
) -> Mapping[str, ReaderIdentity | None]:
    """`resolve_reader` for many subjects, never one statement per subject: one read of
    the contact rows and verified aliases of them all and of the handles their addresses
    are read as, and one of which aliases tie their person. Under ClickHouse-only that is
    two statements per form field's worth of subjects (`ch_params.chunks`), so the
    statements grow with the subjects' total size; under Postgres the subjects are one
    part, read from the registry's, the links' and the aliases' heads. Each subject
    answers as `resolve_reader` answers it: one with an address is read as the handle of
    the one verified account or tying alias that holds it, else as itself, with every
    account and tying alias of that handle. A subject past `_ROWS_MAX` rows, two accounts'
    rows, or a read that reached its bound answers None. Every read is private work inside
    a request, as `resolve_reader` says. A failed read raises."""
    from server.auth import alias_rows
    from server.core.ch import get_client, own_write_reads, uncounted_in_request

    wanted = list(dict.fromkeys(s for s in subjects if s))
    if not org or not wanted:
        return {}
    ch = ch or get_client()
    out: dict[str, ReaderIdentity | None] = {}
    with own_write_reads():
        for part in [wanted] if pg.enabled() else ch_params.chunks(wanted):
            subs = sorted({s.lower() for s in part})
            cap = (_ROWS_MAX + 1) * len(subs)
            with uncounted_in_request():  # `_CONTACT_ROWS_SQL`
                if pg.enabled():
                    rows = await pg_sso_links.reader_rows_many(org, subs, cap)
                else:
                    params = {"org": org, "subs": subs, "cap": cap}
                    rows = await ch.query_all(_READERS_SQL, params=params)
            if len(rows) >= cap:
                out.update(dict.fromkeys(part))
                continue
            aliases = {(r["owner_email"], r["contact_email"]) for r in rows if not r["namespace"]}
            tying = await alias_rows.admitted(org, aliases, ch) if aliases else {}
            out.update(_readers_of(part, rows, tying))
    return out


def _readers_of(
    subjects: Sequence[str], rows: Sequence[_Row], tying: Mapping[tuple[str, str], str]
) -> dict[str, ReaderIdentity | None]:
    """Each of `subjects` as the rows one `resolve_readers` read found show it: the
    accounts, and the aliases that tie their person (`tying`, each with its person's handle
    as the account stores it, which an alias row names in place of its lower-cased person)."""
    held: list[_Row] = []
    for r in rows:
        if not r["namespace"] and (pair := (r["owner_email"], r["contact_email"])) in tying:
            held.append({**r, "owner_email": tying[pair]})
    found = _Found.of([r for r in rows if r["namespace"]], held)
    out: dict[str, ReaderIdentity | None] = {}
    for subject in subjects:
        canonical = found.canonical(subject)
        mine = found.rows_of(canonical.lower(), subject.lower())
        out[subject] = None if len(mine) > _ROWS_MAX else _identity(canonical, mine)
    return out


_Row = Mapping[str, Any]


@dataclass(frozen=True)
class _Found:
    """The rows one `resolve_readers` read found, indexed once by the lower-cased handle and
    address each is looked up by, so each subject costs lookups, never a scan of the rows:
    the verified accounts by owner and by contact address, the tying aliases by person,
    and the handles that hold each address (a tying alias's person, an account's owner
    that is a handle)."""

    by_owner: Mapping[str, list[_Row]]
    by_address: Mapping[str, list[_Row]]
    aliases_of: Mapping[str, list[_Row]]
    holders: Mapping[str, set[str]]

    @classmethod
    def of(cls, accounts: Sequence[_Row], held: Sequence[_Row]) -> _Found:
        by_owner: defaultdict[str, list[_Row]] = defaultdict(list)
        by_address: defaultdict[str, list[_Row]] = defaultdict(list)
        aliases_of: defaultdict[str, list[_Row]] = defaultdict(list)
        holders: defaultdict[str, set[str]] = defaultdict(set)
        for r in accounts:
            owner, address = str(r["owner_email"]), r["contact_email"].lower()
            by_owner[owner.lower()].append(r)
            by_address[address].append(r)
            if "@" not in owner:
                holders[address].add(owner)
        for r in held:
            aliases_of[r["owner_email"].lower()].append(r)
            holders[r["contact_email"].lower()].add(str(r["owner_email"]))
        return cls(by_owner, by_address, aliases_of, holders)

    def canonical(self, subject: str) -> str:
        """The handle `subject` is read as: the subject itself without an address; else
        the one handle that holds the address (a tying alias's person, or a verified
        account's owner), else the subject."""
        if "@" not in subject:
            return subject
        held = {h.lower(): h for h in self.holders.get(subject.lower(), ())}
        return next(iter(held.values())) if len(held) == 1 else subject

    def rows_of(self, person: str, address: str) -> list[_Row]:
        """The rows of the reader `person` asked for at `address`: the accounts it owns or
        that hold the address, each once, and its tying aliases."""
        owned = self.by_owner.get(person, [])
        at = [r for r in self.by_address.get(address, ()) if r["owner_email"].lower() != person]
        return [*owned, *at, *self.aliases_of.get(person, ())]


def _identity(canonical: str, rows: Sequence[Mapping[str, Any]]) -> ReaderIdentity | None:
    """The reader `canonical` as its contact rows show it: every row's address its email,
    each domain an account signed in through the configured issuer proves; None when the
    rows hold another person's or one with no owner."""
    from server.auth.sso_links import hosted_domain

    if not rows:
        return ReaderIdentity(canonical, frozenset(), frozenset())
    owners = {r["owner_email"].lower() for r in rows if r["owner_email"]}
    if owners != {canonical.lower()} or any(not r["owner_email"] for r in rows):
        return None
    emails = frozenset(r["contact_email"].lower() for r in rows)
    issuer = settings.oidc_issuer.rstrip("/") if settings.oauth_login_provider == "oidc" else ""
    domains = frozenset(
        domain
        for r in rows
        if not r["password_hash"] and issuer and str(r.get("issuer") or "").rstrip("/") == issuer
        if (domain := hosted_domain(r.get("hosted_domain")))
    )
    return ReaderIdentity(canonical, emails, domains)


def names_person(identity: ReaderIdentity | None) -> bool:
    """Whether `resolve_reader`'s answer for an address is a person: an account's
    verified email or login handle, or a verified alias of one; a read that matched more
    rows than it holds, or accounts of several people (None), counts as one."""
    return identity is None or bool(identity.emails)


async def _read_and_keep(org: str, address: str, key: tuple[str, str, int]) -> bool | None:
    """Whether `address` names a person of `org` (`_reads_person`), kept under `key` for
    `grant_cache_ttl_seconds` from the read's start. None for a read that failed, which is
    not kept: the address admits nothing until it reads."""
    started = time.monotonic()
    try:
        found = await _reads_person(org, address)
    except Exception as e:  # noqa: BLE001 — an unread address must admit nothing
        log.warning("reader identity: an address could not be read: %s", type(e).__name__)
        return None
    _PERSONS.put(key, found, started=started)
    return found


async def _reads_person(org: str, address: str) -> bool:
    """`names_person` of `address`, read uncached as a decision read; a failed read raises."""
    from server.core.ch import decision_reads

    with decision_reads():
        return names_person(await resolve_reader(org, address))


@dataclass(frozen=True, slots=True)
class PersonCheck:
    """Of the addresses checked, those that name a person and those whose read failed.
    Neither admits a bot, but only the first are known as persons."""

    persons: frozenset[str]
    unread: frozenset[str]


async def check_persons(org: str, addresses: Iterable[str]) -> PersonCheck:
    """Whether each of `addresses` names a person of `org`, for a read that must not admit
    through one: answered from what this process keeps under the org's alias generation
    (`aliases.generation`), which a link, an unlink or an alias change here bumps, and the
    rest read at most `_PERSON_READS_AT_ONCE` at a time (`_read_and_keep`), a failed read
    answered in `unread` and not kept."""
    generation = aliases.generation(org)
    keys = {a: (org, a.lower(), generation) for a in addresses}
    known: dict[str, bool | None] = {
        a: hit for a, key in keys.items() if (hit := _PERSONS.get(key)) is not None
    }
    if missed := sorted(keys.keys() - known.keys()):
        found = await bounded_gather(
            _PERSON_READS_AT_ONCE, (_read_and_keep(org, a, keys[a]) for a in missed)
        )
        known.update(zip(missed, found, strict=True))
    return PersonCheck(
        persons=frozenset(a for a, person in known.items() if person),
        unread=frozenset(a for a, person in known.items() if person is None),
    )


async def persons_among(org: str, addresses: Iterable[str]) -> frozenset[str]:
    """Those of `addresses` that admit no bot, for the read path: each that names a person
    of `org` or whose read failed (`check_persons`). A failed read marks the request as
    answered unverified (`fail_closed`), so a directory outage that hides copies counts as
    the server's failure."""
    found = await check_persons(org, addresses)
    if found.unread:
        fail_closed.note_answered_unverified()
    return found.persons | found.unread


async def refused_persons(org: str, addresses: Iterable[str]) -> frozenset[str]:
    """Those of `addresses` that name a person of `org`, for a write that refuses one:
    each read uncached, at most `_PERSON_READS_AT_ONCE` at a time, and a failed read
    raises, so a directory that cannot be read refuses the write."""
    asked = sorted(set(addresses))
    named = await bounded_gather(_PERSON_READS_AT_ONCE, (_reads_person(org, a) for a in asked))
    return frozenset(a for a, person in zip(asked, named, strict=True) if person)
