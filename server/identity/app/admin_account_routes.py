"""The platform-admin API for accounts and bots: what `loom sso` and `loom bot` do on the
host, for an admin signed in from anywhere (`loom call`, the SDK), with the deployment's
credentials and an org's model-call lock. The bots listing and a subject's revocation also
answer an org admin, for its own org."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from datetime import datetime
from typing import Annotated, Any, NamedTuple

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import Field

from server.auth import (
    agents,
    aliases,
    authz,
    bot_flags,
    machines,
    oauth,
    revocation,
    subject_revocation,
)
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.auth.org_view import OrgWideView
from server.core import bot_quota, principals
from server.core.background import bounded_gather, gather_or_cancel
from server.core.ch import set_query_tag
from server.core.input_bounds import ClosedModel
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.core.principals import (
    READS_AS_MAX_LABELS,
    SERVICE_ACCOUNT,
    org_of_end_user_revocation,
    revocation_refusal,
)
from server.identity.api.models_credentials import CredentialsListInput
from server.identity.api.models_model_calls import ModelCallsLockInput, OrgModelCallsOutput
from server.identity.app import account_admin, bot_view, model_calls
from server.identity.app.credentials import handle_credentials_list
from server.identity.store import bot_activity, bot_use
from server.insights.app.admin_routes import (
    admit_org,
    admits_found_row,
    admitted_orgs,
    every_org_admits,
    refuse_unsendable_namespace,
    require_admin,
    require_org_or_platform_admin,
)
from server.knowledge.app import source_reads_as
from server.observability import audit
from server.operations.base import Role

log = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_admin)])
# The routes an org admin reaches too, each keeping it to its own org.
org_router = APIRouter(dependencies=[Depends(require_org_or_platform_admin)])
# The verified admin (None with auth off); FastAPI runs the gate once per request.
Admin = Annotated[AuthInfo | None, Depends(require_admin)]
OrgAdmin = Annotated[AuthInfo | None, Depends(require_org_or_platform_admin)]


def _by(info: AuthInfo | None) -> str:
    return f"admin:{info.subject}" if info else "admin:local"


def _admit(info: AuthInfo | None) -> account_admin.Admit:
    """`admits_found_row` for each org an action finds its rows in, which its body does
    not name: an SSO account action naming no org spans every org, and a bot action acts
    in the bot's org. A row in an org that refuses the caller is answered as no row."""

    async def admit(org: str) -> bool:
        return await admits_found_row(info, org)

    return admit


def _may_name(info: AuthInfo | None) -> account_admin.Admit:
    """Whether a refusal may name a row of an org the route does not act in: the decision
    on the subject the token acts for there (`admitted_orgs`). What the cell refuses in
    that org is not asked, since nothing is done in it."""

    async def may_name(org: str) -> bool:
        return bool(await admitted_orgs(info, [org]))

    return may_name


def _only_a_person(info: AuthInfo | None, done: str, on_host: str) -> None:
    """Only a human admin may create lasting credentials or change human sign-in. A
    third-party client's session never gets here: it does not wield platform_admin
    (`AuthorizationClaims.wielded_roles`), so `require_admin` refuses it."""
    if info is None:
        return
    if info.is_service_account or info.subject.startswith("sa:"):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "AUTH_INSUFFICIENT",
                "message": f"{done} by a person signed in to Loom as a platform admin, or on "
                f"the host (`{on_host}`), never with a service account's token",
            },
        )


# What a route that writes for every org answers a caller an org refuses. Each is one
# text for every body of its route and names no org, so it tells nothing of where a
# subject, an account or a bot has rows.
_ADOPT_CUTS_IN_EVERY_ORG = (
    "an adopt cuts off the tokens of the accounts' owners in every org, and an org refuses "
    "the subject this token acts for: send it with `keep_tokens`, as a caller every org "
    "admits, or run `loom sso adopt` on the host"
)
_BOT_ACTS_IN_EVERY_ORG = (
    "a platform-admin bot acts in every org, and an org refuses the subject this token acts "
    "for: register it as a person every org admits, or run `loom bot create --platform-admin` "
    "on the host"
)
_REVOKING_ASKS_EVERY_ORG = (
    "a subject's revocation also refuses its tokens that act in every org, so every org must "
    "admit the caller, and an org refuses the subject this token acts for: send it as a "
    "caller every org admits, or run `loom revoke-token --subject --org` on the host"
)


async def _in_every_org(info: AuthInfo | None, message: str) -> None:
    """What holds in every org is written only for a caller every org admits
    (`every_org_admits`, which asks nothing with auth off and raises the 503 of orgs or a
    decision that cannot be read). Any other caller is answered `message`."""
    if not await every_org_admits(info):
        raise HTTPException(
            status_code=403, detail={"code": "AUTH_INSUFFICIENT", "message": message}
        )


def _invalid(e: ValueError) -> HTTPException:
    return HTTPException(status_code=422, detail={"code": "VALIDATION_FAILED", "message": str(e)})


class _Input(ClosedModel):
    """A misspelled field is refused, not dropped: a lost `skip` adopts the bot
    it meant to leave out, a lost `org` unlinks an email in every org."""


class AdoptInput(_Input):
    domain: str
    org: str = ""
    skip: list[str] = Field([], fail_fast=True)  # emails left out, e.g. bots'
    apply: bool = False
    keep_tokens: bool = False


@router.post("/v1/admin/sso.adopt")
async def sso_adopt(input: AdoptInput, info: Admin) -> dict[str, Any]:
    """The password accounts at a domain and why any is skipped; with `apply`,
    links the rest (see `loom sso adopt`).

    With no `org` the plan lists the accounts of every org that admits the subject the
    token acts for and reads its skip reasons over them together, so an address with
    accounts in two of those orgs is skipped. An account in an org that refuses the
    subject is not listed, and a `skip` email only such an org holds matches no account.
    The reason that an address already signs in with SSO is read across the deployment
    and names no org.

    An `apply` without `keep_tokens` cuts off the tokens of each owner it links, by a
    cutoff that names no org, so it is applied with auth off, or for a person every org
    admits (`every_org_admits`), since the route refuses a service account's token every
    `apply`; any other caller answers 403 `AUTH_INSUFFICIENT`, the same for every body
    whose org is active here and admits the caller, before the plan is read, and the
    orgs or a decision that cannot be read answer 503. The plan, and an `apply` with
    `keep_tokens`, write no cutoff."""
    set_query_tag("admin.sso_adopt")  # this route is not under the transports
    await admit_org(info, input.org, "adopt accounts in", platform=True)
    if input.apply:
        _only_a_person(info, "accounts are adopted", "loom sso adopt")
        if not input.keep_tokens:
            await _in_every_org(info, _ADOPT_CUTS_IN_EVERY_ORG)
    try:
        plan = await account_admin.adopt_plan(
            input.domain, input.org, input.skip, admit=_admit(info)
        )
        linked = (
            await account_admin.adopt(plan, by=_by(info), keep_tokens=input.keep_tokens)
            if input.apply
            else 0
        )
    except ValueError as e:
        raise _invalid(e) from None
    return {
        "accounts": plan,
        "applied": input.apply,
        "linked": linked,
        # Also their service-account and MCP tokens: the CI that uses one breaks.
        "revokes_tokens": not input.keep_tokens,
    }


class EmailInput(_Input):
    email: str
    org: str = ""


class LinkInput(_Input):
    email: str
    org: str
    namespace: str


@router.post("/v1/admin/sso.link")
async def sso_link(input: LinkInput, info: Admin) -> dict[str, Any]:
    """Point one password account at the address its owner signs in with (see `loom sso link`).

    An address another account names is refused with a 422. It names that account where
    the account's org admits the subject the token acts for, and the address alone where
    it refuses."""
    await admit_org(info, input.org, "link an account in", platform=True)
    refuse_unsendable_namespace(input.namespace)  # before the account is looked up by it
    _only_a_person(info, "an account is linked to an SSO address", "loom sso link")
    try:
        was, carried, elsewhere = await account_admin.link_account(
            input.email, input.org, input.namespace, by=_by(info), admit=_may_name(info)
        )
    except ValueError as e:
        raise _invalid(e) from None
    return {
        "linked": {"org": input.org, "namespace": input.namespace},
        "was": was,
        "carried_revoked": carried,
        # `was` names another account (its verified email) or another principal: its
        # grants stay theirs, and `carried_revoked` names the ones capped for this one.
        "elsewhere": elsewhere,
    }


@router.post("/v1/admin/sso.unlink")
async def sso_unlink(input: EmailInput, info: Admin) -> dict[str, Any]:
    """Detach the email's accounts from their SSO sign-in (see `loom sso unlink`).

    With no `org` the accounts of every org that admits the subject the token acts for
    are unlinked and listed; an account in an org that refuses it is passed over, as if
    the email had none there."""
    await admit_org(info, input.org, "unlink accounts in", platform=True)
    _only_a_person(info, "an SSO link is undone", "loom sso unlink")
    accounts = await account_admin.unlink(input.email, input.org, by=_by(info), admit=_admit(info))
    return {"unlinked": [{"org": org, "namespace": ns} for org, ns in accounts]}


@router.post("/v1/admin/sso.password_link")
async def sso_password_link(input: EmailInput, info: Admin, request: Request) -> dict[str, Any]:
    """A one-time link (valid for `password_link_ttl_seconds`) that gives the email's SSO
    accounts a password.

    With no `org` only the accounts of the orgs that admit the subject the token acts for
    count: none answers as an email with no SSO account, and several orgs answer the 422
    that lists them."""
    await admit_org(info, input.org, "give accounts a password in", platform=True)
    _only_a_person(info, "an SSO account is given a password", "loom sso password-link")
    try:
        code, namespaces = await account_admin.password_link(
            input.email, input.org, by=_by(info), admit=_admit(info)
        )
    except ValueError as e:
        raise _invalid(e) from None
    url = f"{oauth.issuer(request)}/oauth/set-password?code={code}"
    return {"url": url, "namespaces": namespaces}


class BotInput(_Input):
    name: str
    org: str
    namespace_roles: list[str] = Field(fail_fast=True)
    public_key_pem: str = ""
    generate_key: bool = False
    issuer: str = ""
    audience: str = ""
    claims: list[str] = Field([], fail_fast=True)
    agent_claim: str = ""
    jwks_uri: str = ""
    max_token_s: int = 3600
    max_agents: int = 1000
    max_access_token_s: int = machines.TOKEN_TTL
    # Its tokens carry platform_admin, which spans every org.
    platform_admin: bool = False
    # Every namespace role held at viewer.
    read_only: bool = False
    # Manages persons' grants up to grants_only_max_role and reads nothing.
    grants_only: bool = False
    grants_only_max_role: bot_flags.MaxRole = "viewer"
    # strict: acting for a person reads only what that person may read, within its roles.
    acting_for: bot_flags.ActingFor = "attribution"
    # Every call that answers content names who will read it (its audience), or is refused.
    require_audience: bool = False
    # `consented`: it may ask people for consent to read as them (server/auth/consent.py).
    delegation: bot_flags.Delegation = ""
    # Where a person who answers its consent link is sent back; https, matched exactly.
    redirect_uris: list[str] = Field([], max_length=oauth.MAX_REDIRECT_URIS)
    # Identity labels a namespace admin may map, on a mirrored source, to principals its
    # lists name; read from the bot's row, never its token.
    reads_as: list[str] = Field([], max_length=READS_AS_MAX_LABELS)
    # The groups whose membership it may check with identity.members_in, as `group:<id>`.
    audience_groups: list[str] = Field([], max_length=account_admin.MAX_AUDIENCE_GROUPS)
    # Save nothing: answer what `reads_as` would read as (`_reads_as_dry_run`).
    dry_run: bool = False
    # The bot that writes what this one reads: a read-only bot's reads are then recorded.
    companion_writer: str = Field("", max_length=128)
    # The bot declares what each of its writes derives from.
    declares_derivation: bool = False
    replace: bool = False
    # Over a saved bot (replace, or a disabled one of the name): drop the flags and
    # attributes it carries that this body leaves out, which a save over it otherwise
    # refuses.
    clear_flags: bool = False


@router.post("/v1/admin/bots.create")
async def bots_create(input: BotInput, info: Admin) -> dict[str, Any]:
    """Register a bot. With `generate_key` the answer carries its private key,
    once: Loom keeps only the public half. The org of the bot saved under the name,
    when another, is admitted too: the create moves the bot out of it.

    A name held by a bot of an org that refuses the subject the token acts for answers
    403 `AUTH_INSUFFICIENT`, with or without `replace`: the message names the bot and no
    org, and nothing is saved. The 422 of a name, or of a token, that another trust could
    take names that trust where its org admits the subject, and no trust where it
    refuses.

    The tokens of a bot with `platform_admin` act in every org, so it is registered with
    auth off, or for a caller every org admits (`every_org_admits`); any other caller
    answers 403 `AUTH_INSUFFICIENT`, the same for every body whose org admits the caller,
    before a key is generated or anything is saved, and the orgs or a decision that
    cannot be read answer 503. A bot without the role is decided in the org its body
    names and the org of a bot that holds its name.

    A read-only, grants-only or strict bot is registered once every replica enforces
    those flags (`ops.capabilities.bot_flags` reads `enforced`), and one that requires an
    audience once every replica runs the migration that enforces it; each answers 422
    before.
    A replace is the one way to change a bot's flags: it ends the bot's earlier tokens,
    and one that leaves out a flag or attribute the bot carries answers 422 naming each
    unless it sends `clear_flags`. The answer carries the bot's `flags` and their
    wording (`label`), as `bots.list` shows them.

    `delegation: consented` with `redirect_uris` registers a bot that asks people for
    consent to read as them; it needs a key, and a platform-admin or grants-only bot
    answers 422. A save answers 422 while people's consents to the bot are not ended in
    an org it changes: the org of a delegating bot it moves, creates again after a
    disable or saves without delegation, and the org it turns delegation on in. A
    disable there revokes them.

    A bot with `companion_writer` or `declares_derivation` is registered once every
    replica records a run's reads, and answers 503 `OVERLOADED`, reason
    `rollout_incomplete`, before; a `companion_writer` that names no other active bot of
    the org answers 422.

    With `dry_run` nothing is saved and no other field is checked: the answer is what the
    `reads_as` labels would read as (`_reads_as_dry_run`)."""
    set_query_tag("admin.bots_create")  # this route is not under the transports
    await admit_org(info, input.org, "register a bot in", platform=True)
    if input.dry_run:
        return await _reads_as_dry_run(info, input)
    if input.platform_admin:
        # A token that carries platform_admin must not mint itself a lasting
        # successor: a leaked token would become a permanent one.
        _only_a_person(info, "a platform-admin bot is registered", "loom bot create")
        await _in_every_org(info, _BOT_ACTS_IN_EVERY_ORG)
    if input.generate_key and input.public_key_pem:
        raise _invalid(ValueError("give a public key or ask for one to be generated, not both"))
    private, public = machines.generate_key() if input.generate_key else (b"", b"")
    try:
        bot = account_admin.bot_from(
            name=input.name,
            org=input.org,
            namespace_roles=input.namespace_roles,
            public_key_pem=public.decode() or input.public_key_pem,
            issuer=input.issuer,
            audience=input.audience,
            claims=input.claims,
            agent_claim=input.agent_claim,
            jwks_uri=input.jwks_uri,
            max_token_s=input.max_token_s,
            max_agents=input.max_agents,
            max_access_token_s=input.max_access_token_s,
            platform_admin=input.platform_admin,
            read_only=input.read_only,
            grants_only=input.grants_only,
            grants_only_max_role=input.grants_only_max_role,
            acting_for=input.acting_for,
            require_audience=input.require_audience,
            delegation=input.delegation,
            redirect_uris=input.redirect_uris,
            reads_as=input.reads_as,
            audience_groups=input.audience_groups,
            companion_writer=input.companion_writer,
            declares_derivation=input.declares_derivation,
        )
    except ValueError as e:
        raise _invalid(e) from None
    # Before anything is written and outside the `try` below: a refusal saves nothing.
    admitted = await account_admin.admit_bot_move(input.name, input.org, _admit(info))
    flags = bot_flags.from_row(bot)
    answer: dict[str, Any] = {
        "client_id": input.name,
        "subject": machines.subject(input.name),
        "flags": bot_flags.flags_out(flags, row=True),
        "label": bot_flags.label(flags),
    }
    if private:
        answer["private_key_pem"] = private.decode()
    try:
        await account_admin.create_bot(
            bot,
            by=_by(info),
            replace=input.replace,
            admitted=admitted,
            may_name=_may_name(info),
            clear_flags=input.clear_flags,
        )
    except ValueError as e:
        raise _invalid(e) from None
    except account_admin.SaveUnfinished as e:  # it may be saved: its only key must not be lost
        log.exception("bots.create %s may be half done", log_value(input.name))
        state = account_admin.unfinished_state(e.tokens_left)
        if not private:
            # Sent again as it was, a create without replace that did save finds its bot
            # and answers 422, so only a replace is retryable unchanged; no wait to name.
            detail = {
                "code": "BACKEND_UNAVAILABLE",
                "message": f"bot {input.name!r} {state}: send it again with replace",
                "outcome_unknown": True,
                "retryable": input.replace,
            }
            raise HTTPException(status_code=503, detail=detail) from e
        answer["warning"] = (
            f"the bot {state}: send this again with replace, or use the key it carries"
        )
    return answer


async def _reads_as_dry_run(info: AuthInfo | None, input: BotInput) -> dict[str, Any]:
    """Each of the bot's `reads_as` labels, in its order, with each source within the
    caller's org-wide view that maps it, and there each principal it maps to with how many
    of the source's copies hold an access list naming it (`source_reads_as.preview`); a
    principal Loom knows as a person, or could not look up, is marked `refused`, as it
    admits nothing. `reads_as_complete` is false when more sources map the labels than the
    answer lists, as `bots.list` tells it.
    Labels that are no identity labels answer 422, and nothing is saved either way."""
    try:
        labels = account_admin.labels_checked(input.reads_as)
    except ValueError as e:
        raise _invalid(e) from None
    set_current_auth(info)  # the org-wide view reads the bound caller
    view = await bot_view.view_for(info, input.org)
    hidden, scope, scope_params = bot_view.cut_of(view)
    mapped, complete = await source_reads_as.preview(
        input.org, labels, hidden=hidden, scope=scope, scope_params=scope_params
    )
    return {
        "client_id": input.name,
        "dry_run": True,
        "reads_as": mapped,
        "reads_as_complete": complete,
    }


class BotsListInput(_Input):
    # The org whose bots are listed: "" lists every org the caller may read, which for an
    # org admin is its own.
    org: str = ""


@org_router.post("/v1/admin/bots.list")
async def bots_list(
    input: Annotated[BotsListInput, Body(default_factory=BotsListInput)], info: OrgAdmin
) -> dict[str, Any]:
    """The registered bots of the orgs the caller may read: each bot's namespaces and
    roles, key or issuer, limits, flags (`flags`, worded once in `label`), audience
    groups, redirect URIs, quota, the sources that map its identity labels (`reads_as`),
    its use over the last day (`use`) and whether it answered people it could not match to
    a Loom account over the last 30 days (`answers_unmapped`).

    Org admins list their own org's bots, platform admins every org they are admitted
    in, or the one org the body names (403 `AUTH_INSUFFICIENT` for an org admin naming
    another). Each per-namespace field keeps to the reader's org-wide view, with no mark
    of what it leaves out: the roles, the mapping sources, the use and the unmapped
    answers, counted only in the namespaces the view reaches; the unmapped answers only in
    those of the org's bots' roles, for every reader. A platform admin's roles are the
    registry's as it is saved: a role on a restricted namespace admits no bot without a
    live direct grant on its token's own subject, so listing it opens nothing. The quota
    is bot-wide, as set. `use` is null, and `use_unread` true, when the ledger cannot be
    read; `answers_unmapped` is null when it cannot be read, and for a bot with a role on
    `*`, whose rows no bounded read covers.

    A platform admin's listing naming no org leaves out an org in which the subject the
    token acts for is refused, as if it held no bot; a named org that refuses it answers
    403. A decision or a view that cannot be read in one org answers 503, never a partial
    list. Each org's view is read first, then its mappings, its use and its unmapped
    answers together, for eight orgs at a time."""
    set_query_tag("admin.bots_list")  # this route is not under the transports
    org = input.org
    if info is not None and not info.has_role(Role.PLATFORM_ADMIN):
        org = org or info.org  # an org admin reads its own org
    if org:
        await admit_org(info, org, "list the bots of", platform=True)
    set_current_auth(info)  # the org-wide view reads the bound caller
    rows = [r for r in await machines.listed() if not org or r["org"] == org]
    if not org:
        # The registry read has no limit, so no page is cut before the orgs are decided.
        readable = set(await admitted_orgs(info, (r["org"] for r in rows)))
        rows = [r for r in rows if r["org"] in readable]
    flags = {r["name"]: bot_flags.from_row(r) for r in rows}
    by_org: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_org.setdefault(r["org"], []).append(r)
    reads = await _org_reads(info, by_org, flags)
    return {
        "bot_flags": await bot_flags.state(),
        "use_window_s": bot_use.WINDOW_S,
        "use_unread": any(read.use is None for read in reads.values()),
        "bots": [_listed(info, r, flags[r["name"]], reads[r["org"]]) for r in rows],
    }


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


def _listed(
    info: AuthInfo | None, r: dict[str, Any], flags: bot_flags.BotFlags, read: _OrgRead
) -> dict[str, Any]:
    """One listed bot, its per-namespace fields cut to the reader's view."""
    roles = bot_view.roles_in_view(info, r["ns_roles"], read.view)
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
        "reads_as": read.mapped.for_labels(flags.reads_as),
        "reads_as_complete": read.mapped.complete,
        "quota": _quota_out(r["org"], r["name"]),
        # A bot with no ledger row in the reader's view over the window used nothing.
        "use": (
            None if read.use is None else read.use.get(r["name"], {"requests": 0, "cost_usd": 0.0})
        ),
        "answers_unmapped": read.unmapped.get(r["name"]),
        "updated_by": r["updated_by"],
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


@router.post("/v1/admin/model_calls.set")
async def model_calls_set(input: ModelCallsLockInput, info: Admin) -> OrgModelCallsOutput:
    """`org.set_model_calls` as the operator sends it, a cost and abuse switch: a platform
    admin also locks or unlocks the setting (`locked`), and switches a locked org back on.
    Under the lock the org's own admins may still switch its calls off, never on. The change
    writes the `org.set_model_calls` audit row in the org, which its admins read."""
    set_query_tag("admin.model_calls_set")  # this route is not under the transports
    await admit_org(info, input.org, "set the model calls of", platform=True)
    by = info.subject if info is not None else "admin"
    out = await model_calls.set_locked(input, by)
    await audit.emit(
        "org.set_model_calls",
        org=input.org,
        namespace="-",
        actor=by,
        subject=audit.input_subject(input),
    )
    return out


@router.post("/v1/admin/credentials.list")
async def credentials_list(input: CredentialsListInput, info: Admin) -> dict[str, Any]:
    """`credentials.list` of the deployment (`scope` deployment), for a platform admin: the
    deployment's own credentials, never an org's, which its org admins list with the op.
    Answered as a plain object: the op's models are the op's schema components already."""
    set_query_tag("admin.credentials_list")  # this route is not under the transports
    set_current_auth(info)
    listed = await handle_credentials_list(
        input.model_copy(update={"scope": "deployment"}), platform=True
    )
    return listed.model_dump(mode="json")


class NameInput(_Input):
    name: str


@router.post("/v1/admin/bots.disable")
async def bots_disable(input: NameInput, info: Admin) -> dict[str, Any]:
    """Disable a bot: its proofs are refused, and the tokens it holds and every consent
    people gave it in its org revoked, whether or not it delegates now.

    `disabled` is false for a name no bot holds, and for a bot of an org that refuses
    the subject the token acts for, which is left as it is."""
    try:
        disabled = await account_admin.disable_bot(input.name, by=_by(info), admit=_admit(info))
    except ValueError as e:
        raise _invalid(e) from None
    return {"disabled": disabled}


class ProvisionAgentInput(_Input):
    name: str
    agent: str


@router.post("/v1/admin/bots.provision_agent")
async def bots_provision_agent(input: ProvisionAgentInput, info: Admin) -> dict[str, Any]:
    """Make the namespace of a trust's agent before its first exchange, as that
    exchange would, so grants can name the agent first.

    `name` is a bot registered with an agent claim, `agent` the value its
    workloads' claim will carry. The namespace counts against the trust's
    `max_agents`; a repeat changes nothing. A trust of an org that refuses the subject
    the token acts for answers the 422 of a name no trust holds.
    """
    set_query_tag("admin.bots_provision_agent")  # this route is not under the transports
    try:
        org, namespace = await account_admin.provision_agent(
            input.name, input.agent, by=_by(info), admit=_admit(info)
        )
    except ValueError as e:
        raise _invalid(e) from None
    return {"org": org, "namespace": namespace, "subject": agents.subject(input.name, input.agent)}


class RevokeSubjectInput(_Input):
    org: str
    subject: str
    reason: str = ""
    # Only the tokens issued before this instant (RFC 3339, with its offset); omitted: all.
    issued_before: datetime | None = None


@org_router.post("/v1/admin/revoke_subject")
async def revoke_subject(input: RevokeSubjectInput, info: OrgAdmin) -> dict[str, Any]:
    """Revoke every token and sign-in session of a subject in `org`, for good, and list the
    tokens it made there revoked (see `loom revoke-token --subject`). A subject name is
    unique only within an org, so the same name's account in another org keeps working:
    revoking a person in every org is one request per org. A token of no one org (`*`) is
    refused by its subject's revocation in any org. An `sa:` subject (a bot, its agents, a
    token's own) is unique in the deployment and is revoked by its name alone. An `org` of
    `-` or one this deployment does not know answers 422, since a revocation there would
    refuse no token (`subject_revocation.unknown_org_refusal`).

    Outright by default; with `issued_before`, only those issued before it on any
    replica (to its next second, plus the clock skew replicas may have; an
    instant ahead of the server counts as now), so a later sign-in works. A
    revocation already there is never weakened: a cutoff is recorded beside the
    subject's own revocation and only ever moves later. On a platform admin's request
    the spellings `org`'s directory pairs with the subject, its email verified or not,
    are revoked with it: a person's email and the login handle of each account naming
    it. `org` is also where the audit rows land; an end user's subject,
    `<org>/user:<id>`, must name it. `sessions` and `tokens` count the sign-in sessions
    and the tokens made by those subjects that the revocation ends, so a repeat answers
    the same.

    A platform admin revokes a subject with auth off, or as a caller every org admits
    (`every_org_admits`); any other platform admin answers 403 `AUTH_INSUFFICIENT`, the same
    for every subject and `issued_before` that are valid (422 otherwise), in a body whose
    org is active here and admits the caller, and the orgs or a decision that cannot be read
    answer 503. An end user's key names its org, so it is decided in that org alone and
    revoked alone, with no spelling of the directory.

    An org admin revokes a member's tokens and sessions in its own org, on a token its
    principal uses itself (`authz.org_reach`), for example after a leaked token, without
    removing the person (`person.remove`). It takes this path though the token also wields
    platform_admin. It reaches the person the subject names (`person_remove.person_of`: an
    email names the person holding it as a verified alias, or the account it is verified
    for) and the spellings a verified email or alias ties to them
    (`person_remove.spellings`), never one only an unverified email ties, and the
    revocation's author is the actor the org admin writes as in its org (`human:<subject>`
    on a sign-in). Another org, a scoped or delegated token, an `sa:` subject and a trusted
    caller, whose revocations hold in every org, answer 403, a name that holds no account
    or grant in the org 404, and an email verified for two accounts 409
    `PRECONDITION_FAILED` (`reason: "ambiguous_email"`), since either may be the person.
    """
    set_query_tag("admin.revoke_subject")  # this route is not under the transports
    org, subject = input.org, input.subject.strip()
    if not org.strip() or "*" in org or org != org.strip():
        # Asked before the org is measured: the name is written as a refusal writes one.
        raise _invalid(ValueError(f"org must name one org, got {quoted_name(org)}"))
    # A tenant decision counts the token as it would without platform_admin.
    org_admin = info is not None and authz.org_reach(info, org)
    platform = info is None or (info.has_role(Role.PLATFORM_ADMIN) and not org_admin)
    await admit_org(info, org, "revoke a subject in", platform=platform)
    if not platform:
        _org_admin_revokes(org_admin, subject)
    problem = revocation_refusal(subject)
    if input.issued_before is not None and input.issued_before.tzinfo is None:
        problem = "issued_before needs its UTC offset (RFC 3339), e.g. 2026-01-31T12:00:00Z"
    end_user_org = org_of_end_user_revocation(subject)
    if problem is None and end_user_org and end_user_org != org:
        problem = f"an end user's revocation is their org's: send org {quoted_name(end_user_org)}"
    if problem:
        raise _invalid(ValueError(problem))
    if not end_user_org:
        if platform:
            await _in_every_org(info, _REVOKING_ASKS_EVERY_ORG)
        if problem := await subject_revocation.unknown_org_refusal(org, subject):
            raise _invalid(ValueError(problem))
    # Taken once: an instant ahead of the server is clamped to its clock.
    at = None if input.issued_before is None else subject_revocation.cutoff(input.issued_before)
    # An org admin is recorded as it is everywhere in its org, never as an operator.
    by = _by(info) if platform else principals.actor_in(info, org)
    if end_user_org:
        # An end user's key is revoked alone: a subject the directory pairs with it names no org.
        revoked = await subject_revocation.revoke_subject(
            subject, by=by, org=org, reason=input.reason, at=at
        )
        done = [(subject, revoked)]
    else:
        if platform:
            names = await aliases.spellings(org, subject)
        else:
            names = await _member_spellings(org, subject)
        done = await subject_revocation.revoke_spellings(
            org, names, by=by, reason=input.reason, at=at
        )
    return {
        "subjects": [s for s, _ in done],
        "org": org,
        "revoked_at": max(d.row["revoked_at"] for _, d in done),
        "reason": input.reason,
        # The cutoff in force for the subjects not revoked outright, the earliest
        # when theirs differ: the one asked for, or a later one set before.
        "issued_before": None if at is None else _earliest(d.cutoff for _, d in done),
        # The subjects revoked outright now: all of them after an outright
        # request, and after a cutoff those an outright revocation still holds.
        "outright": [s for s, d in done if d.outright],
        "sessions": sum(d.sessions for _, d in done),
        "tokens": sum(d.tokens for _, d in done),
    }


def _org_admin_revokes(org_admin: bool, subject: str) -> None:
    """Refuse an org admin's revocation it may not make: one on a token that is no org
    admin's of the org its principal uses itself (`authz.org_reach`), or of an `sa:`
    subject, which is unique in the deployment and revoked in every org
    (`revocation.subject_key`)."""
    if not org_admin:
        reason = (
            "an org admin revokes a subject of its own org on its own token, never a scoped "
            "or delegated one"
        )
    elif subject.startswith(SERVICE_ACCOUNT):
        reason = (
            "an sa: subject is revoked in every org, so only a platform admin revokes it; a "
            "member's tokens end with the member's revocation"
        )
    else:
        return
    raise HTTPException(status_code=403, detail={"code": "AUTH_INSUFFICIENT", "message": reason})


async def _member_spellings(org: str, subject: str) -> list[str]:
    """The spellings an org admin's revocation of `subject` reaches: the person of `org` it
    names (`person_remove.person_of`) and each spelling a verified email or alias ties to
    them, never one an unverified email alone ties, which anyone may type at sign-up. A name
    no person of the org holds answers 404, an email verified for two accounts 409, and a
    trusted caller 403: a revocation in one org also refuses the name's tokens of no one
    org, in every org."""
    from server.identity.app import person_remove

    person = await person_remove.person_of(org, subject)
    if person is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "RESOURCE_NOT_FOUND",
                "message": f"{quoted_name(subject)} holds nothing in org {quoted_name(org)}",
            },
        )
    names = await person_remove.spellings(org, person)
    person_remove.refuse_deployment_names(names)
    return names


def _earliest(cutoffs: Iterable[datetime | None]) -> datetime | None:
    """The earliest of the cutoffs in force; None when every subject is revoked outright."""
    return min((c for c in cutoffs if c is not None), default=None)


@router.get("/v1/admin/revocations")
async def revocations(
    info: Admin,
    subject: str | None = None,
    since: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=10000)] = 1000,
) -> dict[str, Any]:
    """The unexpired revocations the caller may read, newest first, at most `limit`
    (1000 by default); `?subject=` narrows them to one subject's own row, an operator
    cutoff's, SCIM's, and its revocations and cutoffs in one org, org admin removals and
    org SCIM revocations, `?since=` to those written since (see `loom revoke-token --list`).

    A row that names an org (a revocation or cutoff in that org alone, an org admin removal
    there, an org's own SCIM revocation, or a revocation of one of its end users,
    `<org>/user:<id>`) is left out when the subject
    the token acts for is refused in that org, before `limit` is applied. So is a row of a
    registered bot (`sa:<name>`) or of one of its agents (`sa:<name>:<agent>`), under its
    own key, an operator cutoff's or SCIM's, and a row such a bot or agent revoked (its
    `revoked_by`): a row is the org's whose bot its key or its revoker names, the org the
    bot is registered in. A row that names no org and no registered bot is always listed,
    an `sa:` subject that is no registered bot's among them (a person's own token, a
    subject minted by hand). A decision that cannot be read in one org answers 503."""
    if since is not None and since.tzinfo is None:
        raise _invalid(ValueError("since needs its UTC offset (RFC 3339)"))
    narrowed = None if subject is None else subject.strip()
    orgs = None  # auth off: no subject to decide for
    if info is not None:
        orgs = await admitted_orgs(info, await revocation.named_orgs(narrowed, since=since))
    rows = await revocation.list_active(narrowed, since=since, limit=limit, orgs=orgs)
    return {"revocations": rows}
