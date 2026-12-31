"""What an operator does to accounts and bots, shared by the host CLI
(`loom sso`, `loom bot`) and the platform-admin API (`/v1/admin/sso.*`,
`/v1/admin/bots.*`), so the two cannot drift."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from server.auth import (
    agents,
    authz,
    bot_flags,
    client_metadata,
    machines,
    namespace_rows,
    revocation,
    sso_links,
)
from server.auth.grant_claims import (
    account_change,
    bot_change,
    public_client_change,
    to_its_end_within_claims,
    trusts_change,
)
from server.auth.jwt import AuthInfo
from server.auth.org_view import OrgWideView
from server.core import bot_quota, label_scope, pg, pg_grants, pg_registry, principals
from server.core.background import bounded_gather, gather_or_cancel
from server.core.errors import AuthInsufficientError, GrantBusyError
from server.core.grant_sql import unended
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.core.naming import SSO_NAMESPACE_PREFIX
from server.core.principals import (
    READS_AS_LABEL,
    READS_AS_LABEL_RULE,
    READS_AS_MAX_LABELS,
    account_address_refusal,
    is_public,
)
from server.core.shielded import drain_waits_for, to_its_end
from server.identity.app import bot_view
from server.identity.store import bot_activity, bot_use
from server.knowledge.app import source_reads_as
from server.observability import audit
from server.settings import settings

log = logging.getLogger(__name__)

# The API's verdict on an org an account or bot action finds a row in, by a name its
# caller gave: False where the org refuses the caller, whose row is then answered as no
# row; what the cell refuses there raises. The host CLI passes none.
Admit = Callable[[str], Awaitable[bool]]

_BOT_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
# A person's service accounts are `sa:<name>-<6 hex>`: a bot named so would
# share their subject, and a disable would cut off their tokens.
_SERVICE_ACCOUNT_SUFFIX = re.compile(r"-[0-9a-f]{6}")
# The groups one bot may check membership of with identity.members_in.
# not a setting: the bound of a stored bot row's list and of the bot input's schema
MAX_AUDIENCE_GROUPS = 64
_NO_COMPANION = "companion_writer names no active bot of this org"


# Claims every token of an issuer carries: alone they tell no workload apart.
_STANDARD_CLAIMS = frozenset({"iss", "aud", "exp", "iat", "nbf", "jti"})


# ── carrying password accounts over to SSO ────────────────────────────────


async def adopt_plan(
    domain: str, org: str = "", skip: Iterable[str] = (), *, admit: Admit | None = None
) -> list[dict[str, Any]]:
    """Every unlinked password account at `domain`, with why it would be
    skipped ('' to adopt). `skip` names emails the operator leaves out, such
    as a bot's: no person signs in as it, and adopting it would revoke the
    tokens it runs on. Raises ValueError when a skip matches no account. The accounts of
    the orgs `admit` refuses are left out before a skip is matched or a reason read: the
    plan lists the accounts of the orgs it admits and reads its skip reasons over them
    together. The reason that an address already signs in with SSO
    (`sso_links.reached_by_sso`) is read across the deployment, since adopting it would
    land the sign-in on another subject wherever that account is, and names no org."""
    left_out = {e.strip().lower() for e in skip}
    if "" in left_out:
        raise ValueError("a skip needs an email")
    rows = await sso_links.unlinked_in_domain(domain, org)
    admitted = await _admitted((r["org"] for r in rows), admit)
    rows = [r for r in rows if r["org"] in admitted]
    by_email: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_email.setdefault(r["contact_email"], []).append(r)
    unmatched = left_out - {e.lower() for e in by_email}
    if unmatched:
        # A mistyped bot's email would leave the bot in, and adopting it revokes its tokens.
        raise ValueError(
            f"no unlinked account at {domain} has email {', '.join(sorted(unmatched))}"
        )
    idp_reaches_now = await sso_links.reached_by_sso(list(by_email))
    return [
        {
            "email": email,
            "org": r["org"],
            "namespace": r["namespace"],
            "owner": r["owner_email"],
            "created_at": str(r["created_at"])[:10],
            "skip": "left out by the operator"
            if email.lower() in left_out
            else _skip_reason(accounts, idp_reaches_now.get(email)),
        }
        for email, accounts in by_email.items()
        for r in accounts
    ]


async def _admitted(orgs: Iterable[str], admit: Admit | None) -> set[str]:
    """The orgs of `orgs` whose rows an action goes on with: each one `admit` passes,
    asked once and before anything is written; every one for the host CLI."""
    found = sorted(set(orgs))
    if admit is None:
        return set(found)
    return {org for org in found if await admit(org)}


def _skip_reason(accounts: list[dict[str, Any]], idp_reaches_now: bool | None) -> str:
    """Each of these would land an SSO sign-in on someone else's subject, or on none.
    `idp_reaches_now`: True when the deployment's own IdP reaches an SSO account or a link
    naming the address now, False when only an org's connection does, None when none names
    it (`sso_links.reached_by_sso`)."""
    if idp_reaches_now:
        return "already signs in with SSO; link by its password instead"
    if idp_reaches_now is False:
        # Only an org's own connection reaches it now. A password link through the
        # deployment's IdP would leave that IdP reaching two accounts for the address once
        # the connection is turned off, so this reason advises none.
        return "already signs in with SSO through an org's own connection"
    if len({a["org"] for a in accounts}) > 1:
        return "accounts in several orgs"
    if len({a["owner_email"] for a in accounts}) > 1:
        return "accounts of several owners"
    return ""


async def adopt(plan: list[dict[str, Any]], *, by: str, keep_tokens: bool) -> int:
    """Link the plan's adoptable accounts; returns how many. Only once SSO is
    on: before, the account's password still signs in, and whoever registered
    the address would mint a token past the cutoff."""
    if settings.oauth_login_provider != "oidc":
        raise ValueError(
            "turn SSO on first (LOOM_OAUTH_LOGIN_PROVIDER=oidc), then adopt with the "
            "servers' settings: where they run, or through /v1/admin/sso.adopt"
        )
    adoptable: dict[str, list[dict[str, Any]]] = {}
    for a in plan:
        if not a["skip"]:
            adoptable.setdefault(a["email"], []).append(a)
    linked = 0
    cutoff: datetime | None = None
    for email, accounts in adoptable.items():
        org, owner = accounts[0]["org"], accounts[0]["owner"]
        # Whoever registered the address may hold tokens from before; the person
        # signs in again through the provider. Revoked before the link lands, so
        # an adopt stopped between the two is redone whole by the next one.
        if not keep_tokens:
            # Past every token issued so far on any replica, as a bot's cutoff is.
            cutoff = revocation.from_now_on()
            await revocation.cut_off(owner, issued_before=cutoff, reason="sso adopt", revoked_by=by)
        live = await sso_links.link_live(email, [(org, a["namespace"]) for a in accounts], by)
        if not live:
            continue  # released meanwhile: nothing was linked
        linked += len(live)
        await audit.emit(
            "auth.sso_linked",
            org=org,
            namespace="-",
            actor=by,
            subject={
                "email": email,
                "by": by,
                "subject": owner,
                "namespaces": [ns for _, ns in live],
                "tokens_revoked": not keep_tokens,
            },
        )
    if cutoff is not None:  # a sign-in once adopt returns, on any replica, is past every cutoff
        await revocation.wait_out(cutoff)
    return linked


async def _verified_elsewhere(org: str, namespace: str, email: str) -> bool:
    """Whether another active account in `org` holds `email` verified (an SSO
    account's, or one linked to it), so grants under it are that account's."""
    from server.core.ch import get_client, own_write_reads
    from server.core.grant_sql import VERIFIED_EMAIL_SQL

    if pg.enabled():
        rows = await pg.fetch_rows(
            "SELECT 1 AS held FROM loom.namespaces AS n WHERE n.org = $1 AND n.namespace <> $2"
            f" AND n.active AND {pg_registry.exactly('n.contact_email', '$3')}"
            f" AND {pg_grants.VERIFIED_EMAIL} LIMIT 1",
            org,
            namespace,
            email,
        )
        return bool(rows)
    with own_write_reads():
        row = await get_client().query_one(
            f"""
            SELECT 1 AS held FROM loom.namespaces FINAL
            WHERE org = {{org:String}} AND namespace != {{ns:String}} AND active = 1
              AND contact_email = {{email:String}} AND {VERIFIED_EMAIL_SQL}
            LIMIT 1
            """,
            params={"org": org, "ns": namespace, "email": email},
        )
    return row is not None


async def _account_naming(email: str) -> dict[str, Any] | None:
    """An active account of any org whose contact email is `email`, read from the Postgres
    head under the Postgres authority."""
    from server.core.ch import get_client

    if pg.enabled():
        rows = await pg_registry.select(
            ("org", "namespace"),
            f"{pg_registry.equals('contact_email', '$1')} AND active",
            email,
            limit=1,
        )
        return rows[0] if rows else None
    return await get_client().query_one(
        "SELECT org, namespace FROM loom.namespaces FINAL "
        "WHERE contact_email = {email:String} AND active = 1 LIMIT 1",
        params={"email": email},
    )


async def link_plan(
    email: str, org: str, namespace: str, *, admit: Admit | None = None
) -> dict[str, Any]:
    """What `link_account` would change: the account row, the address it names
    now, the grants under it to carry to the subject revoked (its revoked ones,
    or all of them when it names another account or another principal,
    `elsewhere`: another account's verified email, or an address that spells
    another subject, `account_address_refusal`). A row under `public` is the public
    principal's: none is read as the grant of an account whose stored address is
    `public`, and none is carried to an account stored under that handle.
    Raises ValueError when it cannot take `email`. `admit` is awaited for the org of
    another account that names `email`: the refusal names that account where its org
    admits the caller, and the address alone where it refuses."""
    from server.auth.claim_codes import is_unclaimed
    from server.core.ch import own_write_reads
    from server.identity.store import namespaces

    if settings.oauth_login_provider != "oidc":
        # SSO on closes self-signup: nobody can register the freed address and
        # inherit what it still names.
        raise ValueError(
            "turn SSO on first (LOOM_OAUTH_LOGIN_PROVIDER=oidc), then link with the "
            "servers' settings: where they run, or through /v1/admin/sso.link"
        )
    email = email.strip().lower()
    # An account's address is a spelling of its owner, so never one that spells another subject.
    if "@" not in email or account_address_refusal(email):
        raise ValueError(f"{email!r} is not an email address")
    with own_write_reads():
        row = await namespaces.fetch_row(org, namespace)
        if row is None or not row["active"] or not row["password_hash"]:
            raise ValueError(f"{org}/{namespace} is not an active password account")
        if is_unclaimed(row):
            # An email would end the claim code's hold on the account and leave
            # the code as its password.
            raise ValueError(
                f"{org}/{namespace} is an agent's namespace nobody has claimed, and the "
                "claim page is closed under SSO: turn SSO off to claim it at "
                f"/oauth/agent-claim, or release it with `loom claim-release --org {org} "
                f"--namespace {namespace}`"
            )
        was = str(row["contact_email"])
        if was == email:
            if (org, namespace) in await sso_links.linked(email):
                raise ValueError(f"{org}/{namespace} is linked to {email} already")
            # Registered under this address, or a link stopped before linking it.
            raise ValueError(f"{org}/{namespace} already names {email}: adopt it instead")
        other = await _account_naming(email)
        if other is not None:
            # Two accounts naming the address: its sign-in would reach neither.
            if admit and not await admit(other["org"]):
                # An address is one across the deployment, so the link cannot go on as if
                # no account named it.
                raise ValueError(
                    f"{email} is already the address of an account this token may not act on"
                )
            taken = f"--org {other['org']} --namespace {other['namespace']}"
            raise ValueError(
                f"{email} is already {other['org']}/{other['namespace']}'s (an earlier SSO "
                f"sign-in made it?): `loom claim-release {taken}` first; its memories stay "
                "behind in it, and grants made to it must be made again"
            )
        # The rows under an address `public` are the public principal's, never the account's.
        grants = [] if is_public(was) else await _grants_under(org, was)
    pending = [g for g in grants if unended(g) and g["status"] == "pending"]
    live = [g for g in grants if unended(g)]
    was_linked = elsewhere = False
    if was:
        with own_write_reads():  # a link another process just made
            was_linked = (org, namespace) in await sso_links.linked(was)
        # An unlinked password account's address was never verified here: its rows
        # do not admit this account. When it is another account's verified email,
        # its rows (a pending request too) are that account's and the link leaves
        # them in place; else they admit no one. An address that spells another
        # subject, linked or not, names that principal: its rows are left the same way.
        elsewhere = bool(account_address_refusal(was.strip())) or (
            not was_linked and await _verified_elsewhere(org, namespace, was)
        )
        if elsewhere:
            live = pending = []
    if was and pending:
        named = ", ".join(g["namespace"] for g in pending)
        raise ValueError(
            f"{was} asked to join {named}: reject the request (or grant "
            f"{row['owner_email']} there and then reject it) first"
        )
    if was and live:
        named = ", ".join(f"{g['namespace']} ({g['role']})" for g in live)
        if was_linked:
            # A linked address's grants admit the person; untied, they would reach no one.
            raise ValueError(
                f"{was} holds grants of its own: {named}; grant them to "
                f"{row['owner_email']} and revoke them first"
            )
        raise ValueError(
            f"{was} holds grants of its own: {named}; they admit no one (the "
            f"address was never verified): grant them to {row['owner_email']} if "
            "they were meant for this account, and revoke them first"
        )
    # Each revoked or expired row under the old address capped this account's tokens while
    # the tie held, and when the address is another account's or another principal's
    # every row is carried: each goes to the subject revoked, so the cap outlives the tie.
    # None goes to an account stored under the handle `public`: a row written there would
    # be the public principal's. The cap the old address's rows put on that account's
    # tokens ends with the tie.
    owner = str(row["owner_email"])
    carried = [g for g in grants if elsewhere or not unended(g)]
    revoked = carried if was and not is_public(owner) else []
    if revoked:
        mine = await _namespaces_granted(org, owner)
        # Where the subject has a row of its own it caps its tokens already.
        revoked = [g for g in revoked if g["namespace"] not in mine]
    return {"row": row, "was": was, "revoked": revoked, "elsewhere": elsewhere}


async def _grants_under(org: str, address: str) -> list[dict[str, Any]]:
    """Every row stored under `address` in any case, as the gate matches a grant."""
    from server.core.ch import get_client

    if pg.enabled():
        return await pg.fetch_rows(
            "SELECT * FROM loom.namespace_grants WHERE org = $1 AND lower(subject) = $2",
            org,
            address.lower(),
        )
    return await get_client().query_all(
        "SELECT * FROM loom.namespace_grants FINAL WHERE org = {org:String} "
        "AND lower(subject) = {was:String}",
        params={"org": org, "was": address.lower()},
    )


async def _namespaces_granted(org: str, subject: str) -> set[str]:
    """The namespaces where `subject`, in any case, holds a row."""
    from server.core.ch import get_client, own_write_reads

    if pg.enabled():
        return set(await pg_grants.granted_namespaces(org, [subject]))
    with own_write_reads():
        own = await get_client().query_all(
            "SELECT DISTINCT namespace FROM loom.namespace_grants FINAL "
            "WHERE org = {org:String} AND lower(subject) = lower({owner:String})",
            params={"org": org, "owner": subject},
        )
    return {r["namespace"] for r in own}


@pg_registry.landing()
async def link_account(
    email: str, org: str, namespace: str, *, by: str, admit: Admit | None = None
) -> tuple[str, list[str], bool]:
    """Let SSO sign-ins with `email` reach the password account (org, namespace)
    registered under another address (a personal one, a `+tag`): its contact
    becomes `email` and it is linked, so the person keeps its subject, grants,
    namespaces and tokens. The operator vouches that `email` is theirs. A grant
    revoked under the old address (any, when it names another account or another
    principal) stops capping the person's tokens once the address is untied, so
    each is carried to the subject, revoked. Holds the address as JIT holds it,
    so no SSO sign-in makes a second account for it meanwhile. Returns the
    address it had, the namespaces carried, and whether that address names
    another account or another principal (`link_plan`'s `elsewhere`), as read
    under the account and email claims. `admit` is `link_plan`'s, asked before
    anything is written."""
    from server.auth import identity_index
    from server.auth.self_signup import CLAIM_TTL_S, email_claim
    from server.core import leases
    from server.core.ch import get_client

    email = email.strip().lower()
    # The claim JIT takes for this address in the org it would provision in: the linked
    # account's own org under `personal`, oidc_jit_org under `fixed`.
    jit_org = org if identity_index.personal() else settings.oidc_jit_org
    async with (
        account_change(org, namespace),
        leases.holding(email_claim(jit_org, email), ttl_s=CLAIM_TTL_S, wait_s=10.0) as held,
    ):
        if not held:
            raise GrantBusyError(f"a sign-in for {email} is running; retry shortly")
        plan = await link_plan(email, org, namespace, admit=admit)
        row, was = plan["row"], str(plan["was"])
        carried = await _carry_revoked(plan["revoked"], str(row["owner_email"]), by)
        now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        if was:  # first, so a link stopped part way leaves no link a re-run can't redo
            await sso_links.unlink(was, [(org, namespace)], by)
        old = str(row.get("contact_email") or "")
        await identity_index.account_added(email, org, role="member", verified=True)
        # Insert-as-replace carrying every other column forward.
        linked = {**row, "contact_email": email, "updated_at": max(now, row["updated_at"])}
        await namespace_rows.write(
            org,
            [linked],
            edit=lambda held: held and {**held, "contact_email": email},
            ch=get_client(),
        )
        await sso_links.link(email, [(org, namespace)], by)
    if old and old != email:
        await identity_index.account_gone(old, org)
    await audit.emit(
        "auth.sso_linked",
        org=org,
        namespace=namespace,
        actor=by,
        subject={
            "email": email,
            "was": was,
            "by": by,
            "subject": row["owner_email"],
            "carried_revoked": carried,
            "elsewhere": bool(plan["elsewhere"]),
        },
    )
    return was, carried, bool(plan["elsewhere"])


async def _carry_revoked(revoked: list[dict[str, Any]], owner: str, by: str) -> list[str]:
    """The subject's own revoked row on each namespace a row under the old address
    named (`link_plan`'s list), unless the subject has a row there already
    (checked again under the grant claims): it caps the person's tokens as the
    address's did. Returns the namespaces carried."""
    from server.auth.grant_claims import grant_change
    from server.core.ch import get_client
    from server.identity.store import grants

    if not revoked:
        return []
    org = revoked[0]["org"]
    names = sorted({g["namespace"] for g in revoked})
    async with AsyncExitStack() as held:
        for ns in names:  # sorted, as grant claims nest
            await held.enter_async_context(grant_change(org, ns, owner))
        if pg.enabled():
            has = set(await pg_grants.granted_namespaces(org, [owner])) & set(names)
        else:
            rows = await get_client().query_all(
                "SELECT namespace FROM loom.namespace_grants FINAL WHERE org = {org:String} "
                "AND namespace IN {names:Array(String)} AND lower(subject) = lower({owner:String})",
                params={"org": org, "names": names, "owner": owner},
            )
            has = {r["namespace"] for r in rows}
        now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        carried = {g["namespace"]: g for g in revoked if g["namespace"] not in has}
        await grants.insert_rows(
            [
                {
                    **g,
                    "subject": owner,
                    # Written by the link, not by whoever granted the address.
                    "granted_by": by,
                    "granted_at": now,
                    "revoked_at": now,
                    "version": time.time_ns() + n,
                }
                for n, g in enumerate(carried.values())
            ]
        )
    return sorted(carried)


async def unlink(
    email: str, org: str = "", *, by: str, admit: Admit | None = None
) -> list[tuple[str, str]]:
    """Stop new SSO sign-ins with `email` reaching its linked accounts (in `org`),
    and the grants stored under `email` admitting them. `admit` is awaited for each
    org the accounts are in, before anything is written: the accounts of an org it
    refuses are passed over, neither unlinked nor returned."""
    accounts = [a for a in await sso_links.linked(email) if org in ("", a[0])]
    admitted = await _admitted((a[0] for a in accounts), admit)
    accounts = [a for a in accounts if a[0] in admitted]
    await sso_links.unlink(email, accounts, by)
    for account_org, namespace in accounts:
        await audit.emit(
            "auth.sso_unlinked",
            org=account_org,
            namespace=namespace,
            actor=by,
            subject={"email": email.strip().lower()},
        )
    return accounts


async def password_link(
    email: str, org: str = "", *, by: str, admit: Admit | None = None
) -> tuple[str, list[str]]:
    """A one-time code that sets the password of `email`'s SSO accounts, and
    their names. Raises ValueError when there is nothing, or more than one org.
    `admit` is awaited for each org of the accounts first: the accounts of an org it
    refuses do not count, so the refusal that lists the orgs names none of them."""
    from server.identity.app import password_link as links

    accounts = await links.sso_accounts(email, org)
    admitted = await _admitted((a["org"] for a in accounts), admit)
    accounts = [a for a in accounts if a["org"] in admitted]
    if not accounts:
        raise ValueError(f"{email} has no SSO account (one without a password)")
    orgs = sorted({a["org"] for a in accounts})
    if len(orgs) > 1:
        raise ValueError(f"{email} has accounts in {orgs}; name the org")
    return await links.make_link(email, accounts, by=by), [a["namespace"] for a in accounts]


# ── bots ──────────────────────────────────────────────────────────────────


def bot_from(
    *,
    name: str,
    org: str,
    namespace_roles: list[str],
    public_key_pem: str = "",
    issuer: str = "",
    audience: str = "",
    claims: list[str] | None = None,
    agent_claim: str = "",
    jwks_uri: str = "",
    max_token_s: int = 3600,
    max_agents: int = 1000,
    max_access_token_s: int = machines.TOKEN_TTL,
    platform_admin: bool = False,
    read_only: bool = False,
    grants_only: bool = False,
    grants_only_max_role: bot_flags.MaxRole = "viewer",
    acting_for: bot_flags.ActingFor = "attribution",
    require_audience: bool = False,
    delegation: bot_flags.Delegation = "",
    redirect_uris: list[str] | None = None,
    reads_as: list[str] | None = None,
    audience_groups: list[str] | None = None,
    companion_writer: str = "",
    declares_derivation: bool = False,
    isolates_contexts: bool = False,
    public_client: bool = False,
    client_id_url: str = "",
) -> machines.Machine:
    """A bot from what an operator gave; ValueError says what is wrong. With
    `agent_claim`, a trust whose agents each get their own subject and
    namespace (server/auth/agents.py); its namespace roles are what they share.
    `max_access_token_s` caps each token, the hour-long default included. With
    `platform_admin`, every token carries that role, which spans every org: it
    names no namespace and tells no agents apart. The flags narrow the bot
    (server/auth/bot_flags.py): `read_only` holds every role at viewer, `grants_only`
    manages persons' grants up to `grants_only_max_role` and reads nothing,
    `acting_for` `strict` reads for a person only what that person may read, and
    `require_audience` refuses a call that answers content and names no audience. With
    `delegation` `consented`, the bot asks people for consent to read as them
    (server/auth/consent.py), and sends each back to one of its `redirect_uris`. Its
    `reads_as` labels are identity labels a namespace administrator maps, on a mirrored
    source, to principals that source's lists name (server/knowledge/app/source_access.py).
    Its `audience_groups` are the `group:<id>` principals whose membership its own token
    may check (identity.members_in); they never enter a token. `companion_writer` names
    the bot that writes what this one reads, so a read-only bot's reads are recorded for
    its writes; `declares_derivation` says the bot declares what each write derives
    from; `isolates_contexts` says the bot's host keeps the people and audiences it reads
    for apart, so each write is attributed to the per-item reads of its own delegating
    person and audience alone. A `public_client` is a client on a person's device that
    holds no key: it is named by its `client_id_url`, the https URL of its client ID
    metadata document (server/auth/client_metadata.py), and reads as each person who
    signs in and approves it, never as itself."""
    from server.auth.authz import GRANT_ROLES

    if not _BOT_NAME.fullmatch(name):
        raise ValueError("name: lower-case letters, digits and '-', at most 63")
    if _SERVICE_ACCOUNT_SUFFIX.fullmatch(name[-7:]):
        raise ValueError("name: may not end in '-' and six hex digits, as service accounts do")
    # One concrete org: never empty, never the `*` a token reads as every org.
    if not org.strip() or "*" in org or org != org.strip():
        raise ValueError(f"org must name one org, got {quoted_name(org)}")
    ns_roles: dict[str, str] = {}
    for item in namespace_roles:
        ns, sep, role = item.partition("=")
        ns, role = ns.strip(), role.strip().lower()
        if not sep or role not in GRANT_ROLES:
            raise ValueError(f"a namespace role is NS=viewer|writer|admin, got {item!r}")
        # One namespace, never the `*` of all of them; create_bot checks it exists.
        if not ns or "*" in ns or "," in ns or any(c.isspace() for c in ns):
            raise ValueError(f"a namespace role names one namespace, got {item!r}")
        ns_roles[ns] = role
    agent_claim = agent_claim.strip()
    wanted = _wanted_claims(claims or [])
    if platform_admin:
        _check_platform_admin(ns_roles, agent_claim, wanted)
    elif not ns_roles and not agent_claim:
        raise ValueError("a bot needs at least one namespace role")
    issuer = issuer.strip()  # compared exactly with a token's `iss`, slash and all
    trust = bool(issuer or audience or wanted)
    if trust and not (issuer.startswith("https://") and audience and wanted):
        # Any job on the platform can ask for a token with any audience: only
        # claims (which repository, which branch) tell this bot's job apart.
        raise ValueError("a CI trust needs an https issuer, an audience and at least one claim")
    exact = [c for c, v in wanted.items() if c not in _STANDARD_CLAIMS and not v.endswith("*")]
    if trust and not exact:
        # What every token of the issuer carries, or a prefix of it, takes all
        # of them: every tenant's, every job's, into one org.
        raise ValueError(
            "a CI trust needs one claim beyond the standard ones with an exact value "
            "(a repository, a tenant)"
        )
    if not 60 <= max_token_s <= 86400 or max_agents < 1:
        raise ValueError("max_token_s is 60 to 86400 seconds, max_agents at least 1")
    if not machines.MIN_TOKEN_TTL <= max_access_token_s <= machines.MAX_TOKEN_TTL:
        raise ValueError(
            f"max_access_token_s is {machines.MIN_TOKEN_TTL} to {machines.MAX_TOKEN_TTL} seconds"
        )
    _proof_checked(
        public_client,
        client_id_url,
        proof=bool(public_key_pem or trust),
        reads_as_itself=bool(agent_claim or platform_admin),
        grants_only=grants_only,
    )
    _check_flags(
        platform_admin=platform_admin,
        read_only=read_only,
        grants_only=grants_only,
        max_role=grants_only_max_role,
        acting_for=acting_for,
        require_audience=require_audience,
    )
    jwks_uri = jwks_uri.strip()
    if jwks_uri and not (trust and jwks_uri.startswith("https://")):
        raise ValueError("a jwks_uri is the https address of a CI trust's issuer keys")
    if agent_claim and (public_key_pem or not trust):
        raise ValueError("an agent claim needs a workload trust and no key: a key is one bot")
    if agent_claim and f"{name}-".startswith(SSO_NAMESPACE_PREFIX):
        raise ValueError(f"name: its agents' namespaces would take SSO's {SSO_NAMESPACE_PREFIX}")
    uris = _delegation_checked(
        delegation,
        redirect_uris or [],
        has_key=bool(public_key_pem),
        platform_admin=platform_admin,
        grants_only=grants_only,
    )
    groups = _audience_groups_checked(
        audience_groups or [],
        platform_admin=platform_admin,
        agent_claim=agent_claim,
        public_client=public_client,
    )
    companion_writer = _companion_named(name, companion_writer)
    if agent_claim:
        # Every agent's token names these and its own namespace (an agent name
        # is at most 63 characters): they must fit before anything is lent.
        used = agents.names_bytes([*ns_roles, f"{name}-" + "x" * 63])
        if used > agents.TOKEN_NAMESPACE_BYTES:
            raise ValueError(
                f"namespace roles: {used} bytes of an agent's token with a 63-character "
                f"agent's own namespace, over {agents.TOKEN_NAMESPACE_BYTES}; share fewer "
                "namespaces, or shorter ones"
            )
    return {
        "name": name,
        "org": org,
        "ns_roles": list(ns_roles.items()),
        "public_keys": machines.public_jwks(public_key_pem.encode()) if public_key_pem else "",
        "issuer": issuer,
        "audience": audience,
        "claims": wanted,
        "agent_claim": agent_claim,
        "jwks_uri": jwks_uri,
        "max_token_s": max_token_s,
        "max_agents": max_agents,
        "max_access_token_s": max_access_token_s,
        "platform_admin": platform_admin,
        **bot_flags.to_row(
            bot_flags.BotFlags(
                read_only=read_only,
                grants_only=grants_only,
                grants_only_max_role=bot_flags.max_role_of(grants_only_max_role),
                acting_for=acting_for,
                require_audience=require_audience,
                companion_writer=companion_writer,
                declares_derivation=declares_derivation,
                isolates_contexts=isolates_contexts,
                delegation=delegation,
                public_client=public_client,
                client_id_url=client_id_url,
                redirect_uris=tuple(uris),
                reads_as=tuple(labels_checked(reads_as or [])),
                audience_groups=tuple(groups),
            )
        ),
    }


def labels_checked(labels: list[str]) -> list[str]:
    """The bot's identity labels as given, when each is one (`principals.READS_AS_LABEL`)
    and named once, at most `principals.READS_AS_MAX_LABELS`; ValueError otherwise."""
    if len(labels) > READS_AS_MAX_LABELS:
        raise ValueError(f"reads_as: a bot declares at most {READS_AS_MAX_LABELS} labels")
    if any(not READS_AS_LABEL.fullmatch(label) for label in labels):
        raise ValueError(f"reads_as: {READS_AS_LABEL_RULE}")
    if len(set(labels)) != len(labels):
        raise ValueError("reads_as: each label is named once")
    return list(labels)


def _audience_groups_checked(
    groups: list[str], *, platform_admin: bool, agent_claim: str, public_client: bool
) -> list[str]:
    """The bot's audience groups when each is a `group:<id>` principal, given once, and the
    bot has a token of its own in one org; ValueError otherwise."""
    if len(groups) > MAX_AUDIENCE_GROUPS:
        raise ValueError(f"a bot has at most {MAX_AUDIENCE_GROUPS} audience groups")
    for g in groups:
        if not principals.principal_id(g, principals.GROUP):
            raise ValueError(f"an audience group is group:<id>, got {quoted_name(g)}")
    if len(set(groups)) < len(groups):
        raise ValueError("each audience group is given once")
    if groups and platform_admin:
        raise ValueError("a platform-admin bot checks no group: its tokens span every org")
    if groups and agent_claim:
        raise ValueError(
            "audience groups are checked with the bot's own token, which a trust whose "
            "agents each get their own subject does not have"
        )
    if groups and public_client:
        raise ValueError(
            "audience groups are checked with the bot's own token, which a public client "
            "does not have: it reads only as the people who approve it"
        )
    return groups


def _delegation_checked(
    delegation: str,
    redirect_uris: list[str],
    *,
    has_key: bool,
    platform_admin: bool,
    grants_only: bool,
) -> list[str]:
    """The bot's redirect URIs, once each, when `delegation` and they make a bot that may
    ask people for consent; ValueError otherwise. Each is an OAuth redirect URI
    (`oauth.valid_redirect_uri`), https with no user name, short enough for a consent link
    to carry (`consent.RETURN_URL_MAX`). A grants-only bot reads no content
    (`bot_flags.refusal`), so it never asks to read as a person."""
    from server.auth import consent, oauth

    if delegation not in ("", "consented"):
        raise ValueError(f"delegation is consented, or none; got {quoted_name(delegation)}")
    uris = list(dict.fromkeys(u.strip() for u in redirect_uris))
    if len(uris) > oauth.MAX_REDIRECT_URIS:
        raise ValueError(f"a bot has at most {oauth.MAX_REDIRECT_URIS} redirect URIs")
    for uri in uris:
        if len(uri) > consent.RETURN_URL_MAX:
            raise ValueError(
                f"a redirect URI is at most {consent.RETURN_URL_MAX} characters: a consent "
                f"link carries it, the person's address and the bot's state in "
                f"{consent.STATE_MAX}; got {quoted_name(uri)}"
            )
        parts = urlsplit(uri)
        if not oauth.valid_redirect_uri(uri) or parts.scheme != "https" or "@" in parts.netloc:
            raise ValueError(
                "a redirect URI is https, with no fragment, no user name and no white space; "
                f"got {quoted_name(uri)}"
            )
    if not delegation:
        if uris:
            raise ValueError(
                "a redirect URI is where a person who approves the bot is sent back: give it "
                "with delegation consented"
            )
        return uris
    if not uris:
        raise ValueError("delegation consented needs at least one redirect URI")
    if not has_key:
        raise ValueError("delegation consented needs a key (a generated or a given public key)")
    if platform_admin:
        raise ValueError("a platform-admin bot cannot read as a person")
    if grants_only:
        raise ValueError("a grants-only bot reads no content, so it cannot read as a person")
    return uris


def _proof_checked(
    public_client: bool,
    client_id_url: str,
    *,
    proof: bool,
    reads_as_itself: bool,
    grants_only: bool,
) -> None:
    """A bot proves itself with a key or a CI trust (`proof`), or is a public client that
    holds neither: one named by a client ID URL (`client_metadata.check_url`), with no agent
    claim or platform role either, which only a bot that reads as itself has
    (`reads_as_itself`). A client ID URL is a public client's. ValueError otherwise."""
    if not public_client:
        if client_id_url:
            raise ValueError("a client ID URL names a public client: give it with public_client")
        if not proof:
            raise ValueError("give the bot a public key or a CI trust")
        return
    if not client_id_url:
        raise ValueError("a public client needs the https URL of its metadata document")
    if client_metadata.check_url(client_id_url, issuer="") is not None:
        raise ValueError(f"client_id_url: {client_metadata.URL_RULE}")
    if proof or reads_as_itself:
        raise ValueError("a public client holds no key and no trust")
    if grants_only:
        raise ValueError("a grants-only bot reads no content, so it cannot read as a person")


def _refuse_dropping_flags(existing: machines.Machine, bot: machines.Machine) -> None:
    """Refuse a replace that would leave unset a flag or attribute the saved bot carries:
    the caller passes it again, or clears it on purpose (`clear_flags`)."""
    dropped = bot_flags.dropped(bot_flags.from_row(existing), bot_flags.from_row(bot))
    if dropped:
        raise ValueError(
            f"replacing bot {bot['name']!r} would drop {', '.join(dropped)}; "
            "pass them again, or clear_flags (--clear-flags) to drop them"
        )


def _check_flags(
    *,
    platform_admin: bool,
    read_only: bool,
    grants_only: bool,
    max_role: str,
    acting_for: str,
    require_audience: bool,
) -> None:
    """A bot narrowed one way: read-only or grants-only, and no narrowing flag beside
    platform_admin, whose reach no flag of its tokens would bound. A platform-admin bot
    takes no require-audience flag either, since the admin routes take no audience."""
    if max_role not in ("viewer", "writer") or acting_for not in ("attribution", "strict"):
        raise ValueError(
            "grants_only_max_role is viewer or writer, and acting_for attribution or strict"
        )
    if read_only and grants_only:
        raise ValueError("a bot is read-only or grants-only, not both")
    if platform_admin and (read_only or grants_only or acting_for == "strict" or require_audience):
        raise ValueError(
            "a platform-admin bot takes no read-only, grants-only, strict or require-audience flag"
        )
    if max_role == "writer" and not grants_only:
        raise ValueError("a maximum role is a grants-only bot's (--grants-only writer)")


def _reads_as_people(row: machines.Machine) -> str:
    """How the bot reads as people: `consented` (delegation), `public_client`, or ''."""
    flags = bot_flags.from_row(row)
    return flags.delegation or ("public_client" if flags.public_client else "")


async def _refuse_unended_consents(
    existing: machines.Machine | None, bot: machines.Machine, *, active: bool
) -> None:
    """Refuse a save while people's consents to the bot are not ended in an org it changes:
    the org of a bot that reads as people (`_reads_as_people`) it moves, creates again
    after a disable or saves reading as people another way or not at all, and the org it
    starts reading as people in. A save that keeps the active bot reading as people the
    same way in its org keeps them. A disable revokes them, so no consent applies to a bot
    that reads as people after it, one build N-1 cleared included."""
    from server.auth import consent

    name, org = bot["name"], bot["org"]
    reads = _reads_as_people(bot)
    was = _reads_as_people(existing) if existing is not None else ""
    left = existing["org"] if existing is not None and was else ""
    if left == org and active and reads == was:
        return
    for checked in dict.fromkeys(o for o in (left, org if reads else "") if o):
        if not await consent.unended(checked, name, limit=1):
            continue
        there = existing is not None and existing["org"] == checked
        how = "" if there else f"create it in org {checked!r} without delegation or public_client, "
        raise ValueError(
            f"people's consents to bot {name!r} in org {checked!r} are not all revoked: "
            f"{how}disable it, which revokes them, then create it"
        )


def _companion_named(name: str, companion_writer: str) -> str:
    """The bot `companion_writer` names, as stored; ValueError when it is the bot itself."""
    companion = companion_writer.strip().lower()
    if companion == name:
        raise ValueError(_NO_COMPANION)
    return companion


async def _companion_held(bot: machines.Machine) -> bool:
    """Whether the bot's `companion_writer` is none, or an active bot of its org (never
    the bot itself: `bot_from` refuses that)."""
    companion = bot["companion_writer"]
    if not companion:
        return True
    held = await machines.get(companion)
    return held is not None and held["org"] == bot["org"]


def _wanted_claims(claims: list[str]) -> dict[str, str]:
    """A trust's `NAME=VALUE` claims; ValueError for one that is not."""
    wanted: dict[str, str] = {}
    for item in claims:
        claim, sep, value = item.partition("=")
        if not sep or not claim.strip() or not value or value == "*":
            raise ValueError(f"a claim is NAME=VALUE (a bare * matches anything), got {item!r}")
        wanted[claim.strip()] = value
    return wanted


def _check_platform_admin(
    ns_roles: dict[str, str], agent_claim: str, wanted: dict[str, str]
) -> None:
    """A platform-admin bot is one identity reaching every namespace, and as a
    trust it takes only the tokens it names exactly."""
    if agent_claim:
        # One identity: an agent's token would carry the role for every agent.
        raise ValueError("a platform-admin bot is one identity: it takes no agent claim")
    if ns_roles:
        raise ValueError("a platform-admin bot reaches every namespace: give it no namespace role")
    if any(v.endswith("*") for v in wanted.values()):
        # A prefix matches tokens of workloads yet to exist: each would hold the role.
        raise ValueError("a platform-admin trust names every claim exactly, no prefix (*)")


async def admit_bot_move(name: str, org: str, admit: Admit) -> frozenset[str]:
    """Admit the org a create of bot `name` in `org` moves the bot out of: that of the bot
    saved under the name, active or disabled, when it is another org, since the create
    takes the name from there and cuts off its tokens. Returns the orgs the create may find
    the bot in, `org` (which the caller admits) and that one, for `create_bot` to check
    again under the bot's lock. AuthInsufficientError, naming the bot and no org, when
    that org refuses the caller: a bot's name is one across the deployment, so the create
    cannot answer as if the name were free."""
    found = await machines.get(name, active_only=False)
    if found is None or found["org"] == org:
        return frozenset({org})
    if not await admit(found["org"]):
        raise AuthInsufficientError(
            f"cannot register bot {name!r}: a bot this token may not replace holds the name"
        )
    return frozenset({org, found["org"]})


def unfinished_state(tokens_left: bool) -> str:
    """What a `SaveUnfinished` may leave, in Loom's words: never the failure's text."""
    return "may be saved" + (", its old tokens not yet cut off" if tokens_left else "")


class SaveUnfinished(Exception):
    """`create_bot` failed once its save had begun: the bot is saved, or may be, and with
    `tokens_left` the tokens of the bot it replaced may not be cut off yet
    (`unfinished_state`). The failure is its `__cause__`. Anything else `create_bot`
    raises came before the save, or is machines.Moved, which the save raises having
    written nothing, so nothing of the bot was written."""

    def __init__(self, name: str, cause: Exception, *, tokens_left: bool) -> None:
        self.tokens_left = tokens_left
        super().__init__(f"bot {name!r} {unfinished_state(tokens_left)}: {cause}")


async def create_bot(
    bot: machines.Machine,
    *,
    by: str,
    replace: bool,
    admitted: frozenset[str] | None = None,
    may_name: Admit | None = None,
    clear_flags: bool = False,
) -> machines.Machine | None:
    """Save `bot`, over the one of its name when `replace` (or a disabled one), and end the
    tokens the one it replaces holds; return that bot, None for a new name. A failure from
    the save on raises SaveUnfinished, which a caller tells apart by type, not by the
    failure's own, except machines.Moved, which the save raises having written nothing.
    `admitted`, the orgs `admit_bot_move` admitted (the host CLI passes none), is checked
    under the bot's lock against the org of the bot saved under the name: GrantBusyError
    (retry) when a replace moved it to another org since. `may_name` says whether a
    refusal may name a trust of an org the create does not act in (`_shown`).

    A narrowing flag is set only once every replica enforces it (`bot_flags.state`, and
    for `require_audience` every replica past `bot_flags.REQUIRE_AUDIENCE_MIGRATION`). A
    replace is the one way a flag or attribute changes: one that would leave unset a
    flag or attribute the saved bot carries is refused unless `clear_flags`, naming each
    as `loom bot create` takes it (`bot_flags.dropped`). A bot that keeps contexts apart
    (`isolates_contexts`) waits until every replica records per-item reads
    (`label_scope.PER_ITEM_MIGRATION`): 503 `rollout_incomplete` before.

    A public client is saved once its client ID metadata document is fetched and verified
    (`client_metadata.resolve`, ClientMetadataRefused otherwise), and while no other active
    bot of its org registers its client ID URL (ClientIdUrlTaken, naming that bot); another
    org may register the same URL."""
    from server.core.ch import get_client

    name = bot["name"]
    flags = bot_flags.from_row(bot)
    if bot["companion_writer"] or bot["declares_derivation"]:
        # Every replica records a run's reads, and reads both flags of a token, first.
        await machines.require_fleet(get_client(), label_scope.LABEL_MIGRATION)
        if not await _companion_held(bot):
            raise ValueError(_NO_COMPANION)
    if flags.isolates_contexts:
        # Every replica records per-item reads, and reads the flag of a token, first.
        await machines.require_fleet(get_client(), label_scope.PER_ITEM_MIGRATION)
    # Its own, later gate: an earlier replica refuses the bot's tokens 503. A fleet past
    # it is past the other flags' gate too, so the flag does not wait on that one.
    if flags.require_audience and not await machines.fleet_at(
        get_client(), bot_flags.REQUIRE_AUDIENCE_MIGRATION
    ):
        raise ValueError(
            "a bot that requires an audience waits until every replica in loom.instances "
            f"runs migration {bot_flags.REQUIRE_AUDIENCE_MIGRATION} or later"
        )
    if flags.narrowing() - {"require_audience"} and await bot_flags.state() != "enforced":
        raise ValueError(
            "read-only, grants-only and strict bots wait until every replica in loom.instances "
            f"runs migration {bot_flags.BOT_FLAGS_MIGRATION} or later (ops.capabilities "
            "reports bot_flags: pending)"
        )
    if bot["max_access_token_s"] != machines.TOKEN_TTL and not (
        await machines.access_token_maximum_ready(get_client())
    ):
        raise ValueError(
            f"a maximum token lifetime other than {machines.TOKEN_TTL} s waits until replicas"
            f" in loom.instances all run migration {machines.ACCESS_TOKEN_MIGRATION} or later"
            " (an older one issues an hour and resets the maximum when it saves the bot)"
        )
    if await revocation.revoked_outright(machines.subject(name)):
        raise ValueError(f"{machines.subject(name)} is revoked outright; it could never sign in")
    if bot["public_client"]:
        # Read before any claim is held, and refused (ClientMetadataRefused) with nothing
        # saved: a document Loom cannot fetch or verify registers no client.
        await client_metadata.resolve(
            bot["client_id_url"], issuer=client_metadata.deployment_issuer()
        )
    with drain_waits_for(f"bot-create {name}"):  # its cutoff starts once its claims are released
        existing = await _save_checked(
            bot,
            by=by,
            replace=replace,
            admitted=admitted,
            may_name=may_name,
            clear_flags=clear_flags,
        )
        try:
            cutoff = await _cut_off_and_audit(bot, existing, by=by)
        except Exception as e:  # the cutoff's: the rows went in whatever it did
            raise SaveUnfinished(name, e, tokens_left=True) from e
    if cutoff is not None:
        # Returning once every replica is past it lets the new key's first token live.
        await revocation.wait_out(cutoff)
    return existing


async def _hold_bot_namespaces(held: AsyncExitStack, bot: machines.Machine) -> None:
    """Hold each namespace from its check through the save, in grant order.
    A release in between could leave the bot naming a namespace it dropped."""
    from server.identity.store import namespaces

    org = bot["org"]
    for ns in sorted({ns for ns, _ in bot["ns_roles"]}):
        await held.enter_async_context(account_change(org, ns))
    missing = [ns for ns, _ in bot["ns_roles"] if not await namespaces.is_active(org, ns)]
    if missing:
        raise ValueError(f"no namespace {', '.join(missing)} in org {org!r}; register it first")


async def _save_checked(
    bot: machines.Machine,
    *,
    by: str,
    replace: bool,
    admitted: frozenset[str] | None,
    may_name: Admit | None,
    clear_flags: bool,
) -> machines.Machine | None:
    """Save `bot` under the claims its checks need, and return the bot of its name it
    replaces, active or disabled. SaveUnfinished for a failure once the save began, but
    machines.Moved, raised as itself, as the save wrote nothing. The save runs to its end
    within the claims, so a cancellation cannot hide that it landed, and the change's
    bound running out once it answered is no failure. A cancellation once it answered, or
    a save that raised (it may have landed), is finished here, failing closed: the old
    tokens cut off whatever the save did, the rows written for a save that answered."""
    name, org = bot["name"], bot["org"]
    saving = saved = False

    async def save(replaces: str | None) -> None:
        nonlocal saved
        await machines.save(bot, by=by, active=True, replaces=replaces)
        saved = True

    try:
        async with AsyncExitStack() as held:
            await _hold_bot_namespaces(held, bot)
            if bot["issuer"]:  # its checks against the other trusts and its save, at once
                await held.enter_async_context(trusts_change())
            if bot["public_client"]:  # one bot of the org registers a client ID URL
                await held.enter_async_context(public_client_change(org, bot["client_id_url"]))
                registered = await machines.by_client_id_url(org, bot["client_id_url"])
                if registered is not None and registered["name"] != name:
                    raise client_metadata.ClientIdUrlTaken(registered["name"])
            await held.enter_async_context(bot_change(name))
            live = await machines.get(name)
            if live is not None and not replace:
                raise ValueError(f"bot {name!r} exists; replace it to change it")
            # A disabled one too: its disable may have saved the row and stopped
            # before its cutoff, so its tokens end here as a replace's do.
            existing = live or await machines.get(name, active_only=False)
            if admitted is not None and existing is not None and existing["org"] not in admitted:
                raise machines.moved(name)
            if existing is not None and not clear_flags:
                _refuse_dropping_flags(existing, bot)
            await _refuse_unended_consents(existing, bot, active=live is not None)
            if bot["agent_claim"]:
                await _refuse_overlap(name, may_name)
            if bot["issuer"]:
                await _refuse_shared_tokens(bot, may_name)
            saving = True
            replaces = existing["org"] if existing else None
            await to_its_end_within_claims(save(replaces), name=f"bot-save {name}")
    except BaseException as e:  # a cancellation too
        if saved and isinstance(e, Exception):  # only the bound ran out once the save answered
            return existing
        if not saving or isinstance(e, machines.Moved):  # a Moved save wrote nothing
            raise
        tokens_left = False
        try:
            await _cut_off_and_audit(bot, existing, by=by, saved=saved)
        except Exception as refused:  # `e` is the one raised: this one is only logged
            log.warning("bot %s: its old tokens are not cut off", log_value(name), exc_info=refused)
            tokens_left = True
        if isinstance(e, Exception):  # a write that raised may have landed
            raise SaveUnfinished(name, e, tokens_left=tokens_left) from e
        raise
    return existing


async def _cut_off_and_audit(
    bot: machines.Machine, existing: machines.Machine | None, *, by: str, saved: bool = True
) -> datetime | None:
    """End the tokens of the bot `existing` replaced and return the cutoff, then write the
    create's rows, for a save that answered, whatever the cutoff did. Run to its end, for a
    cancelled caller too: authz asks only that an active bot hold the name, so tokens left
    uncut would live until they expire, and a CLI run stopped by Ctrl-C closes its loop,
    which cancels a task left on it. A failure is logged here only when a cancellation
    hides it from the caller."""
    name = bot["name"]

    async def run() -> datetime | None:
        try:
            try:
                if existing is None:
                    return None
                # Tokens from its old key or wider roles end now, not when they expire. The
                # cutoff is taken after the save, so a request that read the old row falls
                # under it. Another revocation of the subject running now refuses it
                # (GRANT_BUSY), which leaves the saved bot standing.
                return await end_tokens(machines.subject(name), by=by, reason="bot replaced")
            finally:
                if saved:
                    # The save returned: its rows go in whatever the cutoff did, and before the
                    # wait a stop may cut, since a resend finds the bot moved and records no
                    # move. `audit.emit` never raises.
                    await _audit_created(bot, existing, by=by)
        except asyncio.CancelledError:  # a loop closing: nobody waits for this any more
            log.warning(
                "bot %s: stopped before its cutoff and audit ended; its old tokens may be valid",
                log_value(name),
            )
            raise

    try:
        return await to_its_end(run(), name=f"bot-create-finish {name}")
    except asyncio.CancelledError as e:
        if isinstance(e.__cause__, Exception):  # the cancelled caller never hears of it
            log.warning(
                "bot %s: its old tokens are not cut off", log_value(name), exc_info=e.__cause__
            )
        raise


async def _audit_created(
    bot: machines.Machine, existing: machines.Machine | None, *, by: str
) -> None:
    """The `auth.machine_created` row in the bot's org and, when the create took the name
    from another org, `auth.machine_moved` in that one. Each org's admins read its rows, so
    neither names the other org, and the org left learns nothing of the bot it became."""
    name, org = bot["name"], bot["org"]
    subject: dict[str, Any] = {
        "name": name,
        "key": bool(bot["public_keys"]),
        "issuer": bot["issuer"],
        "max_access_token_s": bot["max_access_token_s"],
        "platform_admin": bool(bot.get("platform_admin", False)),
        "flags": bot_flags.to_claim(bot_flags.from_row(bot)) or {},
    }
    left = org if existing is None else existing["org"]
    if left != org:
        subject["moved"] = True
    await audit.emit("auth.machine_created", org=org, namespace="-", actor=by, subject=subject)
    if left != org:
        moved_subject = {"name": name, "moved": True}
        await audit.emit(
            "auth.machine_moved", org=left, namespace="-", actor=by, subject=moved_subject
        )


async def _shown(other: dict[str, Any], may_name: Admit | None, kind: str = "") -> str:
    """How a refusal names `other`, a trust of any org that a create collides with: by its
    name (after `kind`) where `may_name` passes its org, and for the host CLI, which
    passes none; else as another trust. The create is refused either way: a trust's name,
    and the tokens it takes, are one across the deployment."""
    if may_name is not None and not await may_name(str(other["org"])):
        return "another trust"
    return f"{kind}{str(other['name'])!r}"


async def _refuse_overlap(name: str, may_name: Admit | None = None) -> None:
    """Trusts `fleet` and `fleet-a` would both name their agents' namespaces
    `fleet-a-b` (agent `a-b` of one, `b` of the other)."""
    for other in await machines.listed():
        theirs = str(other["name"])
        if theirs != name and other["agent_claim"] and other["active"]:
            if f"{name}-".startswith(f"{theirs}-") or f"{theirs}-".startswith(f"{name}-"):
                whose = await _shown(other, may_name, "trust ")
                raise ValueError(f"name: its agents' namespaces could be those of {whose}")


async def _refuse_shared_tokens(bot: machines.Machine, may_name: Admit | None = None) -> None:
    """An exchange naming no client takes the one trust a token meets: two of
    one issuer that can meet one token, one of them telling agents apart, would
    leave that token to neither."""
    for other in await machines.listed():
        if other["name"] == bot["name"] or not other["active"]:
            continue
        # The issuer alone: a token may name several audiences.
        same = other["issuer"] == bot["issuer"]
        agents_either = bool(other["agent_claim"] or bot["agent_claim"])
        if same and agents_either and _could_both_take(bot["claims"], dict(other["claims"])):
            shown = await _shown(other, may_name)
            raise ValueError(f"a token this trust takes could also meet {shown}")


def _could_both_take(a: dict[str, str], b: dict[str, str]) -> bool:
    """Whether one token could meet both trusts' claims: unless a claim both
    name has values no one value matches."""
    for claim in a.keys() & b.keys():
        x, y = a[claim], b[claim]
        if x.endswith("*") and y.endswith("*"):
            fits = x[:-1].startswith(y[:-1]) or y[:-1].startswith(x[:-1])
        elif x.endswith("*") or y.endswith("*"):
            prefix, exact = (x, y) if x.endswith("*") else (y, x)
            fits = exact.startswith(prefix[:-1])
        else:
            fits = x == y
        if not fits:
            return False
    return True


async def disable_bot(name: str, *, by: str, admit: Admit | None = None) -> bool:
    """Refuse the bot's proofs and revoke the tokens it holds, and every consent people gave
    it in its org to read as them, whether or not its row delegates now; False if there is
    no such bot. Run again, it finishes a disable that stopped part way.
    `admit` is awaited for the bot's org before the bot's lock is taken, and a bot of an
    org it refuses is no such bot; raises GrantBusyError (retry) when a replace moved the
    bot to another org meanwhile."""
    from server.auth import consent

    admitted = None
    if admit:
        found = await machines.get(name, active_only=False)
        if found is None or not await admit(found["org"]):
            return False
        admitted = found["org"]
    disabled_in = None  # the org of the bot once its save answered
    consents_in = None  # the org whose consents to the bot the disable revokes

    async def save(bot: machines.Machine) -> None:
        nonlocal disabled_in
        await machines.save(bot, by=by, active=False)
        disabled_in = bot["org"]

    with drain_waits_for(f"bot-disable {name}"):  # its row goes in once its claim is released
        try:
            try:
                async with bot_change(name):  # a replace running now must not save it active
                    bot = await machines.get(name, active_only=False)
                    if bot is None:
                        return False
                    if admitted is not None and bot["org"] != admitted:
                        raise machines.moved(name)
                    # Whatever its row says now: build N-1 clears delegation and leaves
                    # the consents in force.
                    consents_in = bot["org"]
                    # To its end, so a cancellation cannot hide that it landed.
                    await to_its_end_within_claims(save(bot), name=f"bot-disable-save {name}")
            except Exception:
                if disabled_in is None:
                    raise
                # Only the bound ran out once the save answered: the disable goes on.
            cutoff = await end_tokens(machines.subject(name), by=by, reason="bot disabled")
            if consents_in is not None:  # once disabled, so no approval follows
                await consent.revoke_bot(consents_in, name, by=by, reason="bot disabled")
        finally:  # a saved disable is audited whatever its cutoff did; a stop may cut the wait
            if disabled_in is not None:
                subject = {"name": name}
                disabled = audit.emit(
                    "auth.machine_disabled",
                    org=disabled_in,
                    namespace="-",
                    actor=by,
                    subject=subject,
                )
                await to_its_end(disabled, name=f"bot-disable-audit {name}")
    # Waited out, as a replace's is, so a bot made again at once is not refused.
    await revocation.wait_out(cutoff)
    return True


async def provision_agent(
    name: str, agent: str, *, by: str, admit: Admit | None = None
) -> tuple[str, str]:
    """Make the namespace of agent `agent` of the trust `name` before its first
    exchange, as that exchange makes it (`agents.ensure_namespace`: the trust's
    tag, the agent as its one owner, the trust's `max_agents`), so grants can
    name the agent's subject first; its first exchange adopts it. Returns the
    org and the namespace. Run again, it changes nothing. Raises ValueError for
    a malformed agent name, a trust that tells no agents apart, or a namespace the
    trust refuses. `admit` is awaited for the trust's org, where the namespace is
    made, and a trust of an org it refuses is refused as a name no trust holds;
    `ensure_namespace` reads the trust again under its lock before it writes,
    and raises GrantBusyError (retry) when a replace moved it to another org since or
    changed what it takes a token by since it was read."""
    if not agents.AGENT.fullmatch(agent):
        # As its claim must give it: the name is refused, never rewritten. Its format is
        # public, so it is checked before the trust is read or its org admitted.
        raise ValueError("agent: lower-case letters, digits and '-', at most 63")
    bot = await machines.get(name)
    if bot is None or not bot["agent_claim"] or (admit and not await admit(bot["org"])):
        raise ValueError(f"no active bot {name!r} with an agent claim")
    try:
        return bot["org"], await agents.ensure_namespace(bot, agent, by=by)
    except machines.Refused as e:
        raise ValueError(e.description or e.error) from None


async def listed_bots(
    info: AuthInfo | None, rows: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The registry's bot `rows` (`machines.listed`) as `/v1/admin/bots.list` lists them to
    `info`, bound as the current caller, in their order: each bot's namespaces and roles,
    key or issuer, limits, flags, audience groups, redirect URIs, quota, mapping sources,
    use and unmapped answers, each per-namespace field cut to the reader's org-wide view;
    a platform admin's roles are the registry's as saved. A decision or a view that cannot
    be read in one org raises (503), never a partial list."""
    platform = authz.is_platform_admin(info)
    flags = {r["name"]: bot_flags.from_row(r) for r in rows}
    reads = await _org_reads(info, _by_org(rows), flags)
    return [_listed_bot(r, flags[r["name"]], reads[r["org"]], platform) for r in rows]


async def registry_bots(
    info: AuthInfo | None, rows: Sequence[dict[str, Any]], *, platform: bool
) -> list[dict[str, Any]]:
    """The registry fields alone of each bot `listed_bots` lists, cut as it cuts them: each
    org's view is the one read, and no mapping source, use or unmapped answer is. With
    `platform`, each bot's roles are the registry's, as a platform admin's listing shows
    them; else they are cut to the view. A view that cannot be read in one org raises
    (503), never a partial list."""
    by_org = _by_org(rows)
    views = await bounded_gather(
        _ORG_READS_AT_ONCE, [bot_view.view_for(info, org) for org in by_org]
    )
    view_of = dict(zip(by_org, views, strict=True))
    return [_registry_bot(r, bot_flags.from_row(r), view_of[r["org"]], platform) for r in rows]


def _by_org(rows: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """`rows` by their org, each org's in their order."""
    by_org: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_org.setdefault(r["org"], []).append(r)
    return by_org


class _OrgRead(NamedTuple):
    """What one org's bots are cut by and shown with, read for one listing."""

    view: OrgWideView | None
    mapped: source_reads_as.MappedSources
    use: dict[str, dict[str, Any]] | None  # None: the ledger was not read
    unmapped: dict[str, bool]  # each bot's `answers_unmapped`; a bot left out lists null


# Orgs whose reads one listing runs at once; each reads its view, then its mappings, its
# use and its unmapped answers together.
# not a setting: one request's fan-out; the ClickHouse pool bounds the total.
_ORG_READS_AT_ONCE = 8


async def _org_reads(
    info: AuthInfo | None,
    by_org: dict[str, list[dict[str, Any]]],
    flags: dict[str, bot_flags.BotFlags],
) -> dict[str, _OrgRead]:
    """Each org's view and what it cuts. The first read that fails raises (a view that
    cannot be read: 503) once the reads still running have stopped, so no partial list is
    answered and no read outlives the request."""

    async def read(org: str, rows: list[dict[str, Any]]) -> _OrgRead:
        view = await bot_view.view_for(info, org)
        hidden, scope, scope_params = bot_view.cut_of(view)
        bots = [r["name"] for r in rows]
        labels = sorted({label for name in bots for label in flags[name].reads_as})
        # Tasks awaited together, so each result keeps its own type.
        mapped = asyncio.ensure_future(
            source_reads_as.mapped_sources(
                org, labels, hidden=hidden, scope=scope, scope_params=scope_params
            )
        )
        use = asyncio.ensure_future(
            bot_use.use_in_view(org, bots, hidden=hidden, scope=scope, scope_params=scope_params)
        )
        unmapped = asyncio.ensure_future(_answers_unmapped(org, rows, view))
        await gather_or_cancel(mapped, use, unmapped)
        return _OrgRead(view, mapped.result(), use.result(), unmapped.result())

    done = await bounded_gather(
        _ORG_READS_AT_ONCE, [read(org, rows) for org, rows in by_org.items()]
    )
    return dict(zip(by_org, done, strict=True))


async def _answers_unmapped(
    org: str, rows: list[dict[str, Any]], view: OrgWideView | None
) -> dict[str, bool]:
    """Each bot's `answers_unmapped`, by name: whether an `assistant.ask` answer of the bot
    (the op or the chat route) in a namespace of its own roles that `view` reaches is filed
    under an unmapped person.
    Left out, so null: every bot when the ledger cannot be read, and a bot with a role on
    `*`, whose rows span the org, which no read bounds."""
    own = {
        r["name"]: {ns for ns, _ in r["ns_roles"] if bot_view.in_view(ns, view)}
        for r in rows
        if all(ns != "*" for ns, _ in r["ns_roles"])  # a `*` bot is left out
    }
    namespaces = sorted({ns for spaces in own.values() for ns in spaces})
    subjects = {name: machines.subject(name) for name in own}
    found = await bot_activity.bots_answering_unmapped(org, list(subjects.values()), namespaces)
    if found is None:
        return {}
    return {
        name: any((subjects[name], ns) in found for ns in spaces) for name, spaces in own.items()
    }


def _registry_bot(
    r: dict[str, Any], flags: bot_flags.BotFlags, view: OrgWideView | None, platform: bool
) -> dict[str, Any]:
    """One bot's registry fields, its roles cut to the reader's view, or the registry's with
    `platform` (`bot_view.roles_in_view`)."""
    roles = bot_view.roles_in_view(r["ns_roles"], view, platform=platform)
    return {
        "name": r["name"],
        "org": r["org"],
        "active": bool(r["active"]),
        "namespace_roles": [f"{ns}={role}" for ns, role in roles],
        "key": bool(r["has_key"]),
        "issuer": r["issuer"],
        "audience": r["audience"],
        "claims": dict(r["claims"]),
        "agent_claim": r["agent_claim"],
        "jwks_uri": r["jwks_uri"],
        "max_token_s": int(r["max_token_s"]),
        "max_agents": int(r["max_agents"]),
        "max_access_token_s": int(r["max_access_token_s"]),
        "platform_admin": bool(r.get("platform_admin", 0)),
        "flags": bot_flags.flags_out(flags, row=True),
        "label": bot_flags.label(flags),
        "audience_groups": list(flags.audience_groups),
        "redirect_uris": list(flags.redirect_uris),
        "public_client": flags.public_client,
        "client_id_url": flags.client_id_url,
        "quota": _quota_out(r["org"], r["name"]),
        "updated_by": r["updated_by"],
    }


def _listed_bot(
    r: dict[str, Any], flags: bot_flags.BotFlags, read: _OrgRead, platform: bool
) -> dict[str, Any]:
    """One listed bot: its registry fields, then what its org's reads show of it."""
    return {
        **_registry_bot(r, flags, read.view, platform),
        "reads_as": read.mapped.for_labels(flags.reads_as),
        "reads_as_complete": read.mapped.complete,
        # A bot with no ledger row in the reader's view over the window used nothing.
        "use": (
            None if read.use is None else read.use.get(r["name"], {"requests": 0, "cost_usd": 0.0})
        ),
        "answers_unmapped": read.unmapped.get(r["name"]),
    }


def _quota_out(org: str, name: str) -> dict[str, Any]:
    """The bot's own quota as set (`own`: one is set), the same for every reader: no use
    figure, which is bot-wide and counted apart on each replica."""
    quota = bot_quota.quota_for(org, name)
    return {
        "rate_per_s": quota.rate_per_s,
        "burst": quota.burst,
        "daily_requests": quota.daily_requests,
        "daily_cost_usd": quota.daily_cost_usd,
        "own": quota != bot_quota.DEFAULT,
    }


async def end_tokens(subject: str, *, by: str, reason: str) -> datetime:
    """Revoke existing bot or agent tokens with a permanent issue-time cutoff."""
    cutoff = revocation.from_now_on()
    await revocation.cut_off(subject, issued_before=cutoff, reason=reason, revoked_by=by)
    return cutoff
