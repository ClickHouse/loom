"""The person a verified credential may read mirrored document lists as, and the identity
its per-item reads are attributed to."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.auth import pg_sso_links
from server.auth.jwt import AuthInfo
from server.core import pg
from server.core.grant_sql import VERIFIED_EMAIL_SQL
from server.settings import settings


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


async def resolve_reader(org: str, subject: str, *, ch: Any = None) -> ReaderIdentity | None:
    """Resolve actual verified contact rows uncached, and the person's verified aliases
    (`server.auth.alias_rows`) as addresses of theirs that carry no domain, those that tie
    their person (`alias_rows.admitted`, a second statement only when an alias is found); a
    pending alias proves nothing. The person is the canonical subject, which an alias's
    address names too. Under Postgres from the registry's, the links' and the aliases'
    heads."""
    from server.auth import alias_rows
    from server.auth.aliases import canonical_subject
    from server.core.ch import get_client, own_write_reads

    if not org or not subject:
        return None
    ch = ch or get_client()
    with own_write_reads():
        canonical = await canonical_subject(org, subject, ch=ch)
        if pg.enabled():
            rows = await pg_sso_links.reader_rows(org, subject, canonical)
        else:
            # The outer SELECT carries the LIMIT: after a bare UNION ALL it binds its last
            # branch. A verified alias is a row of its person with no password and no link.
            rows = await ch.query_all(
                f"""
                SELECT * FROM (
                    SELECT n.namespace AS namespace, n.owner_email AS owner_email,
                           n.contact_email AS contact_email, n.password_hash AS password_hash,
                           s.hosted_domain AS hosted_domain, s.issuer AS issuer
                    FROM (
                        SELECT org, namespace, owner_email, contact_email, password_hash
                        FROM loom.namespaces FINAL
                        WHERE org = {{org:String}} AND active = 1 AND contact_email != ''
                          AND {VERIFIED_EMAIL_SQL}
                          AND (lower(owner_email) = lower({{owner:String}})
                               OR lower(contact_email) = lower({{sub:String}}))
                        LIMIT 129
                    ) AS n
                    LEFT JOIN (
                        SELECT org, namespace, email, hosted_domain, issuer
                        FROM loom.sso_links FINAL WHERE org = {{org:String}} AND linked = 1
                    ) AS s
                    ON n.org = s.org AND n.namespace = s.namespace AND n.contact_email = s.email
                    UNION ALL
                    SELECT '' AS namespace, person AS owner_email, address AS contact_email,
                           '' AS password_hash, '' AS hosted_domain, '' AS issuer
                    FROM loom.person_aliases FINAL
                    WHERE org = {{org:String}} AND state = 'verified'
                      AND person = {{person:String}}
                )
                LIMIT 129
                """,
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


# The contact rows one reader may hold; past them the reader is not resolved.
_ROWS_MAX: Final = 128
_READERS_SQL: Final = f"""
SELECT * FROM (
    SELECT n.namespace AS namespace, n.owner_email AS owner_email,
           n.contact_email AS contact_email, n.password_hash AS password_hash,
           s.hosted_domain AS hosted_domain, s.issuer AS issuer
    FROM (
        SELECT org, namespace, owner_email, contact_email, password_hash
        FROM loom.namespaces FINAL
        WHERE org = {{org:String}} AND active = 1 AND contact_email != ''
          AND {VERIFIED_EMAIL_SQL}
          AND (lower(owner_email) IN {{owners:Array(String)}}
               OR lower(contact_email) IN {{subs:Array(String)}})
        LIMIT {{cap:UInt32}}
    ) AS n
    LEFT JOIN (
        SELECT org, namespace, email, hosted_domain, issuer
        FROM loom.sso_links FINAL WHERE org = {{org:String}} AND linked = 1
    ) AS s
    ON n.org = s.org AND n.namespace = s.namespace AND n.contact_email = s.email
    UNION ALL
    SELECT '' AS namespace, person AS owner_email, address AS contact_email,
           '' AS password_hash, '' AS hosted_domain, '' AS issuer
    FROM loom.person_aliases FINAL
    WHERE org = {{org:String}} AND state = 'verified'
      AND (person IN {{owners:Array(String)}} OR address IN {{subs:Array(String)}})
)
LIMIT {{cap:UInt32}}
"""


async def resolve_readers(
    org: str, subjects: Sequence[str], *, ch: Any = None
) -> Mapping[str, ReaderIdentity | None]:
    """`resolve_reader` for many subjects in two statements whatever their number: one
    read of the contact rows and verified aliases of them all, and one of which aliases
    tie their person. A subject with an address is read as the handle of the one verified
    account or tying alias that holds it, else as itself. A subject past `_ROWS_MAX`
    rows, two accounts' rows, or a read that reached its bound answers None. Under
    Postgres from the registry's, the links' and the aliases' heads; a failed read
    raises."""
    from server.auth import alias_rows
    from server.core.ch import get_client, own_write_reads

    wanted = list(dict.fromkeys(s for s in subjects if s))
    if not org or not wanted:
        return {}
    subs = sorted({s.lower() for s in wanted})
    cap = (_ROWS_MAX + 1) * len(subs)
    ch = ch or get_client()
    with own_write_reads():
        if pg.enabled():
            rows = await pg_sso_links.reader_rows_many(org, subs, subs, cap)
        else:
            params = {"org": org, "owners": subs, "subs": subs, "cap": cap}
            rows = await ch.query_all(_READERS_SQL, params=params)
        if len(rows) >= cap:
            return dict.fromkeys(wanted)
        aliases = {(r["owner_email"], r["contact_email"]) for r in rows if not r["namespace"]}
        tying = await alias_rows.admitted(org, aliases, ch) if aliases else {}
    accounts = [r for r in rows if r["namespace"]]
    held = [
        r for r in rows if not r["namespace"] and (r["owner_email"], r["contact_email"]) in tying
    ]
    out: dict[str, ReaderIdentity | None] = {}
    for subject in wanted:
        canonical = _canonical_of(subject, accounts, held)
        person, address = canonical.lower(), subject.lower()
        mine = [
            r
            for r in accounts
            if r["owner_email"].lower() == person or r["contact_email"].lower() == address
        ]
        mine += [r for r in held if r["owner_email"].lower() == person]
        out[subject] = None if len(mine) > _ROWS_MAX else _identity(canonical, mine)
    return out


def _canonical_of(
    subject: str, accounts: Sequence[Mapping[str, Any]], held: Sequence[Mapping[str, Any]]
) -> str:
    """The handle `resolve_readers` reads `subject` as: the subject itself without an
    address; else the person of the tying alias at it, or the one handle of the verified
    accounts at it, else the subject."""
    if "@" not in subject:
        return subject
    address = subject.lower()
    holders = {str(r["owner_email"]) for r in held if r["contact_email"].lower() == address}
    holders |= {
        str(r["owner_email"])
        for r in accounts
        if r["contact_email"].lower() == address and "@" not in str(r["owner_email"])
    }
    return holders.pop() if len(holders) == 1 else subject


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
