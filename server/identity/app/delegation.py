"""delegation.consent_link / delegation.grant / delegation.list / delegation.revoke
handlers: a bot asks for a person's consent link, and the person approves it from their own
sign-in session (`server.auth.consent`); the person lists and revokes their consents, and an
org admin every person's.

`consent_link` answers only a bot's own token: a bot registered with `delegation:
consented`, asking for one of its registered redirect URIs, and for audiences that are
each a group of the org, everyone or public, once every live process binds them. `grant`
answers only the person's own first-party session, and approves through `consent.approve`,
the one path the authorization page takes too, with the namespaces `consent.offered` cuts:
what the person was shown is what the consent records.

`list` and `revoke` answer the person a sign-in session of theirs names (`reader_subject`),
a third-party client's session included, so an MCP client the person signed in to manages
them too; never a token that reads as them: a bot holding the person's delegation token
neither lists nor revokes their consents. Both cut every consent to the caller's org-wide view
(`org_view.admits_org_wide`): the person's own, so a namespace they can no longer read is
never named to them, or an org admin's. A consent the view reaches none of is not read, and
a revoke of one answers as for an unknown id.

An org admin's group consents (`delegation.admin_consent.*`) are set, revoked and listed by
an org admin of the org on a token they use themselves. The person's own listing shows each
group consent that holds them, and their `delegation.revoke` of one opts them out of that
bot's group consents; it never ends the consent for anyone else.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import json
import logging
import math
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from server.auth import (
    agents,
    aliases,
    authz,
    bot_flags,
    consent,
    fail_closed,
    machines,
    org_view,
    reach,
    sharing,
)
from server.auth.authz import Role
from server.auth.context import current_auth
from server.auth.grant_claims import bot_change
from server.auth.jwt import AuthInfo
from server.auth.reader_identity import reader_subject
from server.auth.sessions import is_primary_session
from server.core import admission, ch
from server.core.datetimes import as_aware_utc
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    CursorInvalidError,
    LoomServerError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.identity.api.models_delegation import (
    AdminConsent,
    AdminConsentListInput,
    AdminConsentListOutput,
    AdminConsentRevokeInput,
    AdminConsentRevokeOutput,
    AdminConsentSetInput,
    AdminConsentSetOutput,
    DelegationConsentLinkInput,
    DelegationConsentLinkOutput,
    DelegationGrantInput,
    DelegationGrantOutput,
    DelegationListInput,
    DelegationListOutput,
    DelegationRevokeInput,
    DelegationRevokeOutput,
    DelegationRow,
)
from server.identity.app import bot_view, org_admin
from server.observability import metrics
from server.settings import settings

log = logging.getLogger(__name__)

_NOT_THE_BOT = "delegation.consent_link is called by the bot with its own token"
_OTHER_ORG = "a bot asks for consent links in its own org only"
_NOT_THE_PERSON = "delegation.grant is approved by the person in their own session"
_DISABLED = "delegation is turned off in this deployment"
_NO_ADDRESS = (
    "this server names no address of its own for a consent link to open: an operator sets "
    "LOOM_PUBLIC_BASE_URL or LOOM_OAUTH_ISSUER"
)
_NOT_A_PERSON = "a personal signed-in identity is required to manage the bots that read as you"
_NOT_FOR_BOTS = "a bot that reads as a person neither lists nor revokes the person's consents"
_OWN_ORG = "the bots that read as you are listed and revoked in your own org"
# What a consent may bind its tokens to. The person alone is the default, no audience.
_CONSENT_AUDIENCE_KINDS = ("group", "everyone", "public")


def _root_bot(auth: AuthInfo | None) -> str:
    """The bot whose own token `auth` is, else '': no token a person or another bot minted
    from it, no agent of a workload trust, no call acting for anyone."""
    if (
        auth is None
        or not auth.is_service_account
        or not auth.subject.startswith("sa:")
        or auth.creator
        or auth.parents
        or auth.impersonated_by
        or agents.parse(auth.subject) is not None
    ):
        return ""
    return auth.subject.removeprefix("sa:")


def _disabled() -> AuthInsufficientError:
    return AuthInsufficientError(_DISABLED, reason="delegation_disabled")


def _nothing_to_approve() -> ValidationError:
    return ValidationError(
        "this bot reads nothing you can read, so there is nothing to approve",
        reason="nothing_to_approve",
    )


def _not_registered(e: Exception) -> AuthInsufficientError:
    return AuthInsufficientError(str(e), reason="delegation_not_registered")


async def handle_consent_link(input: DelegationConsentLinkInput) -> DelegationConsentLinkOutput:
    auth = current_auth()
    bot = _root_bot(auth)
    if not bot or auth is None:
        raise AuthInsufficientError(_NOT_THE_BOT)
    if (input.org or auth.org) != auth.org:
        raise AuthInsufficientError(_OTHER_ORG)
    if not settings.auth_delegation_enabled:
        raise _disabled()
    origin = consent.page_origin(auth.org)
    if not origin:
        raise PreconditionFailedError(_NO_ADDRESS, reason="no_public_address")
    try:
        m = await consent.consented_bot(auth.org, bot)
    except consent.BotNotConsented as e:
        raise _not_registered(e) from e
    if input.return_url not in m["redirect_uris"]:
        raise ValidationError(
            "return_url: not one of the bot's registered redirect URIs", field="return_url"
        )
    await machines.require_fleet(ch.get_client(), consent.DELEGATION_CONSENTS_MIGRATION)
    audiences = await _consent_audiences(auth.org, input.audiences)
    if audiences:
        await machines.require_fleet(ch.get_client(), consent.CONSENT_AUDIENCES_MIGRATION)
    sign = functools.partial(
        consent.link,
        auth.org,
        bot,
        hint=input.platform_user_hint,
        return_url=input.return_url,
        client_state=input.client_state,
        code_challenge=input.code_challenge,
        now=datetime.now(UTC),
    )
    try:
        state, expires_at = sign(audiences=audiences)
    except consent.LinkTooLong as e:
        field = "return_url"
        if audiences:
            with suppress(consent.LinkTooLong):
                sign(audiences=())
                field = "audiences"  # the link fits without them
        raise ValidationError(
            "return_url, client_state, platform_user_hint, audiences: they share one link, "
            "and these make it longer than a sign-in carries; send a shorter client_state "
            "or platform_user_hint or fewer audiences, or register a shorter redirect URI",
            field=field,
            reason="link_too_long",
        ) from e
    metrics.record_delegation(outcome="link_issued")
    return DelegationConsentLinkOutput(
        url=consent.page_url(origin, state), expires_at=expires_at, audiences=list(audiences)
    )


async def _consent_audiences(org: str, sent: list[str]) -> tuple[str, ...]:
    """The audiences a consent link asks for, each spelled as a token names it
    (`Audience.wire`), sorted and once each: a group of `org` with a member, which a bound
    token reads under as `reach.resolve` admits it, everyone or public. 422
    `audience_unresolved` for a spelling that names no audience or a group the org does
    not have or that has no member, `consent_audience_kind` for a person, whom a consent
    never binds: it reads for its own person unless an audience is named; and a retryable
    503 when the groups cannot be read."""
    try:
        parsed = [reach.parse_audience(a) for a in sent]
    except ValidationError as e:
        raise ValidationError(e.message, field="audiences", reason="audience_unresolved") from None
    for a in parsed:
        if a.kind not in _CONSENT_AUDIENCE_KINDS:
            raise ValidationError(
                "a consent audience is group:<id>, everyone or public; the person alone "
                "is the default",
                field="audiences",
                reason="consent_audience_kind",
            )
    groups = sorted({a.wire() for a in parsed if a.kind == "group"})
    with consent.unavailable("read the groups"):
        held = await sharing.groups_with_members(org) if groups else frozenset()
    if missing := [g for g in groups if g not in held]:
        raise ValidationError(
            f"no group {quoted_name(missing[0].removeprefix('group:'))} with a member in this org",
            field="audiences",
            reason="audience_unresolved",
        )
    return tuple(sorted({a.wire() for a in parsed}))


def consent_link_audit_subject(
    input: DelegationConsentLinkInput, output: dict[str, Any]
) -> dict[str, Any]:
    """What delegation.consent_link's audit row records: the return URL, never the person's
    address or the link."""
    return {"return_url": input.return_url}


async def handle_grant(input: DelegationGrantInput) -> DelegationGrantOutput:
    auth = current_auth()
    # A primary session carries the time it was issued; the second test narrows the type.
    if auth is None or not is_primary_session(auth) or auth.issued_at is None:
        raise AuthInsufficientError(_NOT_THE_PERSON)

    async def shown(m: machines.Machine) -> list[tuple[str, str]]:
        # The transport bound the caller, whose own reach `consent.offered` reads.
        roles = await consent.offered(m, auth)
        if not roles:
            raise _nothing_to_approve()
        return roles

    try:
        link = consent.read_link(input.state, now=datetime.now(UTC))
        await machines.require_fleet(ch.get_client(), consent.DELEGATION_CONSENTS_MIGRATION)
        approved, url = await consent.approve(
            link,
            person=auth.subject,
            org=auth.org,
            verified_email="",
            signed_in_at=auth.issued_at,
            shown=shown,
        )
    except consent.LinkInvalid as e:
        raise ValidationError("state: not a consent link", field="state") from e
    except consent.LinkExpired as e:
        raise PreconditionFailedError(
            "this approval link has expired; ask the bot for a new one", reason="link_expired"
        ) from e
    except consent.LinkSpent as e:
        raise PreconditionFailedError(
            "this approval link was used already; ask the bot for a new one",
            reason="link_spent",
        ) from e
    except consent.SignInRevoked as e:
        raise AuthInsufficientError(
            "your sign-in is revoked; nothing was recorded", reason="revoked"
        ) from e
    except consent.WrongAccount as e:
        metrics.record_delegation(outcome="hint_mismatch")
        raise AuthInsufficientError(str(e)) from e
    except consent.DelegationDisabled as e:
        raise _disabled() from e
    except consent.BotNotConsented as e:
        raise _not_registered(e) from e
    except consent.NothingOffered as e:
        raise _nothing_to_approve() from e
    metrics.record_delegation(outcome="approved")
    return DelegationGrantOutput(
        redirect_url=url,
        consent_id=approved.consent_id,
        expires_at=approved.expires_at,
        ns_roles=list(approved.roles),
    )


def grant_audit_subject(input: DelegationGrantInput, output: dict[str, Any]) -> dict[str, Any]:
    """What delegation.grant's audit row records: the consent's id, never the link."""
    return {"consent_id": output["consent_id"]}


# ---- who lists and revokes ------------------------------------------------------------------


async def _spellings(org: str, subject: str) -> list[str]:
    """`subject`, the canonical subject the directory folds it onto, and every spelling tied
    to that: what a consent's person may be stored as. 503 when the directory cannot be
    read, never a shorter list."""
    try:
        canonical = await aliases.canonical_subject(org, subject)
        tied = await aliases.aliases_of(org, canonical)
    except LoomServerError:
        raise
    except Exception as e:  # any directory failure refuses, never a shorter list
        raise BackendUnavailableError(
            "the directory of people cannot be read; retry", retryable=True
        ) from e
    return list(dict.fromkeys((canonical, subject, *tied)))


def _no_delegation_token(auth: AuthInfo | None) -> None:
    """Refuse a token a bot holds to read as a person: it never manages the consents."""
    if auth is not None and auth.act:
        raise AuthInsufficientError(_NOT_FOR_BOTS)


async def _person(auth: AuthInfo | None) -> list[str]:
    """The spellings of the person a sign-in session of theirs names, a third-party
    client's included; 403 for a token that reads as its creator (every delegation token
    does), a service account or no person."""
    subject = reader_subject(auth)
    if auth is None or not subject or auth.reads_as_creator or auth.is_service_account:
        raise AuthInsufficientError(_NOT_A_PERSON)
    return await _spellings(auth.org, subject)


def _seen(namespaces: tuple[str, ...], view: org_view.OrgWideView | None) -> list[str]:
    return [ns for ns in namespaces if bot_view.in_view(ns, view)]


def _cursor(*key: str) -> str:
    """The `next_cursor` of a page whose last row has `key`. As UTF-8, not escaped: a name
    out of ASCII takes fewer bytes."""
    raw = json.dumps(key, separators=(",", ":"), ensure_ascii=False)
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _after(cursor: str, width: int) -> tuple[str, ...]:
    """The key of `width` fields a page starts after; 422 for a cursor no page of the op
    answered, JSON nested too deeply to parse included. The body's reservation counted no
    value inside the cursor's base64, so its JSON's parsed size is reserved on top of it
    before it is parsed."""
    if not cursor:
        return ("",) * width
    try:
        body = base64.urlsafe_b64decode(cursor)
        admission.reserve_inner_json(body)
        key = admission.parse_json(body)
    except ValueError:  # not base64, not JSON in UTF-8, or nested too deeply
        key = None
    if not (isinstance(key, list) and len(key) == width and all(isinstance(k, str) for k in key)):
        raise CursorInvalidError("cursor: not a next_cursor this op answered", field="cursor")
    return tuple(key)


async def handle_delegation_list(input: DelegationListInput) -> DelegationListOutput:
    auth = current_auth()
    _no_delegation_token(auth)
    persons: list[str] | None
    if input.scope == "own":
        if input.bot or input.person:
            raise ValidationError("bot and person filter the org scope", field="scope")
        if auth is not None and auth.org != input.org:
            raise AuthInsufficientError(_OWN_ORG)
        persons = await _person(auth)
    else:
        if auth is not None and not authz.org_wide_admin(auth, input.org):
            raise AuthInsufficientError("an org admin lists every person's consents")
        wanted = input.person.strip()
        wanted = wanted.lower() if "@" in wanted else wanted
        persons = await _spellings(input.org, wanted) if wanted else None
    view = await bot_view.view_for(auth, input.org)
    # Only a caller the checks above let in has its cursor reserved and parsed.
    after = _after(input.cursor, 3)
    consents, more = await consent.listing(
        input.org,
        persons=persons,
        bot=input.bot,
        view=view,
        after=after,
        limit=input.limit,
    )
    shown = [(c, _seen(c.namespaces, view)) for c in consents]
    # A consent cut to the view answers no last use: a token issued under it can serve a
    # read in a namespace the caller does not see, and its time moves with that read.
    whole = [c.consent_id for c, seen in shown if len(seen) == len(c.namespaces)]
    used, words = await asyncio.gather(
        consent.last_used(input.org, whole),
        consent.audience_words(input.org, [a for c in consents for a in c.audiences], listing=True),
    )
    last = used or {}
    now = datetime.now(UTC)
    rows = [
        DelegationRow(
            consent_id=c.consent_id,
            bot=c.bot,
            person=c.person,
            namespaces=seen,
            audiences=list(c.audiences),
            audience_names=[words[a] for a in c.audiences],
            granted_at=c.granted_at,
            expires_at=c.expires_at,
            last_used_at=last.get(c.consent_id),
            renewable=consent.renewal_due(c.expires_at, now),
        )
        for c, seen in shown
    ]
    if input.scope == "own" and not input.cursor and persons:
        rows += await _group_rows(input.org, persons, view)
    return DelegationListOutput(
        org=input.org,
        scope=input.scope,
        delegations=rows,
        next_cursor=(
            _cursor(consents[-1].bot, consents[-1].person, consents[-1].consent_id) if more else ""
        ),
        last_use_unread=used is None,
    )


async def _group_rows(
    org: str, persons: list[str], view: org_view.OrgWideView | None
) -> list[DelegationRow]:
    """One row per group consent that holds the person (`persons`, the canonical spelling
    first), with whether they opted out of its bot, each cut to their view as their own
    consents are; one the view reaches none of is left out. Listed on the first page, whole:
    a membership or consent read that fails answers 503."""
    person = persons[0]
    held = await consent.covering(org, person, persons)
    rows = []
    for bot in sorted(held):
        coverage = held[bot]
        for c in sorted(coverage.covering, key=lambda c: c.consent_id):
            seen = _seen(c.namespaces, view)
            if not seen:
                continue
            rows.append(
                DelegationRow(
                    consent_id=c.consent_id,
                    bot=c.bot,
                    person=person,
                    kind="admin_group",
                    group=c.group,
                    opted_out=coverage.opted_out,
                    namespaces=seen,
                    granted_at=c.granted_at,
                    expires_at=c.expires_at,
                    last_used_at=None,
                    renewable=False,
                )
            )
    return rows


async def _revoker(auth: AuthInfo | None, c: consent.Consent) -> str:
    """Who the caller revokes `c` as: `person` (its own), `org_admin` (an org admin whose
    view reaches one of its namespaces) or `namespace_admin` (an admin of one); '' for a
    caller who may not, to whom the consent answers as missing. A check that could not be
    read, with none passing, marks that answer the server's."""
    if auth is None:
        return "" if settings.auth_actually_required() else "org_admin"
    unread = False
    try:
        if c.person in await _person(auth):
            return "person"
    except AuthInsufficientError:
        pass  # no person: the other checks decide
    except BackendUnavailableError:
        unread = True
    if authz.org_wide_admin(auth, c.org):
        view, cut = await org_view.org_wide_view_read(auth, c.org)
        if view is not None and _seen(c.namespaces, view):
            return "org_admin"
        unread = unread or view is None or cut
    reaches = await asyncio.gather(*(authz.row_reach(c.org, ns, Role.ADMIN) for ns in c.namespaces))
    if any(r is True for r in reaches):
        return "namespace_admin"
    if unread or any(r is None for r in reaches):
        fail_closed.note_answered_unverified()
    return ""


async def handle_delegation_revoke(input: DelegationRevokeInput) -> DelegationRevokeOutput:
    auth = current_auth()
    _no_delegation_token(auth)
    found = await consent.by_id(
        input.org, input.consent_id, kinds=(consent.PERSON, consent.ADMIN_GROUP)
    )
    if found is not None and found.kind == consent.ADMIN_GROUP:
        return await _opt_out(auth, found)
    revoker = "" if found is None else await _revoker(auth, found)
    if found is None or not revoker:
        raise NotFoundError(f"no consent {input.consent_id} here")
    revoked = not found.revoked and await consent.revoke(
        input.org,
        consent.ConsentKey(found.bot, found.person, found.consent_id),
        by=auth.subject if auth is not None else "-",
        reason="delegation_revoked",
    )
    if revoked:
        log.info(
            "delegation revoked consent=%s bot=%s by=%s",
            log_value(found.consent_id),
            log_value(found.bot),
            log_value(revoker),
        )
    return DelegationRevokeOutput(
        consent_id=found.consent_id,
        revoked=revoked,
        # The revocation list's refresh on every other replica.
        effective_within_s=math.ceil(settings.jwt_revocation_cache_ttl_seconds),
    )


async def _held_person(auth: AuthInfo | None, found: consent.Consent) -> str:
    """The person the caller signs in as when the group consent `found` holds them, '' for
    none; BackendUnavailableError when the directory, their groups or the consents cannot
    be read."""
    try:
        persons = await _person(auth)
    except AuthInsufficientError:
        return ""  # no person
    person = persons[0]
    held = (await consent.covering(found.org, person, persons, bot=found.bot)).get(found.bot)
    holds = held is not None and found.consent_id in {c.consent_id for c in held.covering}
    return person if holds else ""


async def _opt_out(auth: AuthInfo | None, found: consent.Consent) -> DelegationRevokeOutput:
    """`delegation.revoke` of a group consent: a person it holds opts out of its bot's
    group consents, which stand for everyone else, once every live process reads an
    opt-out; an org admin is sent to `delegation.admin_consent.revoke`; anyone else is
    told it is missing, as for an id of no consent. When whether it holds the caller
    cannot be read, an org admin gets the 503 and anyone else the missing answer, marked
    the server's, as `_revoker` answers."""
    try:
        person = await _held_person(auth, found)
    except BackendUnavailableError:
        if auth is not None and authz.org_wide_admin(auth, found.org):
            raise  # it may hold the admin, who opts out on a retry
        fail_closed.note_answered_unverified()
        raise NotFoundError(f"no consent {found.consent_id} here") from None
    if person:
        await machines.require_fleet(ch.get_client(), consent.ADMIN_CONSENT_MIGRATION)
        if await consent.opt_out(found.org, found.bot, person, admin_consent_id=found.consent_id):
            log.info(
                "delegation opted out bot=%s opt_out=%s",
                log_value(found.bot),
                log_value(consent.opt_out_id(found.org, found.bot, person)),
            )
        return DelegationRevokeOutput(
            consent_id=found.consent_id,
            revoked=False,
            effective_within_s=math.ceil(settings.jwt_revocation_cache_ttl_seconds),
            opted_out=True,
        )
    if auth is not None and authz.org_wide_admin(auth, found.org):
        raise ValidationError(
            "a group consent is revoked with delegation.admin_consent.revoke",
            reason="use_admin_consent_revoke",
        )
    raise NotFoundError(f"no consent {found.consent_id} here")


def revoke_audit_subject(input: DelegationRevokeInput, output: Any) -> dict[str, Any]:
    """What delegation.revoke's audit row records: ids, never the person's address."""
    if not isinstance(output, dict):
        return {"consent_id": input.consent_id, "revoked": None}
    return {
        "consent_id": input.consent_id,
        "revoked": output.get("revoked"),
        **({"opted_out": True} if output.get("opted_out") else {}),
    }


# ---- an org admin's group consents ---------------------------------------------------------

_IN_OWN_NAME = "an org admin records a group consent in their own name"
_GROUP_ADMIN = "an org admin of this org manages its group consents"


def _org_admin_person(auth: AuthInfo | None, org: str) -> str:
    """The org admin of `org` managing its group consents, on a token they use themselves:
    no bot reading as a person, no token another minted for them, no impersonation and no
    service account. 403 otherwise. With auth off there is no caller to check."""
    org_admin.one_org(org)
    if auth is None:
        if settings.auth_actually_required():
            raise AuthInsufficientError(_GROUP_ADMIN)
        return "admin"
    if auth.act or auth.creator or auth.impersonated_by or auth.is_service_account:
        raise AuthInsufficientError(_IN_OWN_NAME, reason="person_required")
    if not authz.org_wide_admin(auth, org):
        raise AuthInsufficientError(_GROUP_ADMIN)
    return auth.subject


def _admin_consent(c: consent.Consent, view: org_view.OrgWideView | None) -> AdminConsent:
    return AdminConsent(
        consent_id=c.consent_id,
        bot=c.bot,
        group=c.group,
        namespaces=_seen(c.namespaces, view),
        granted_by=c.granted_by,
        granted_at=c.granted_at,
        expires_at=c.expires_at,
    )


async def _readable_bot(org: str, bot: str) -> machines.Machine:
    """The active bot `bot` of `org`, registered to read as people with a key of its own;
    404 for a bot that is missing, disabled or of another org, alike; 422 for one that
    does not read as people; 503 when its row cannot be read."""
    m = await consent.org_bot(org, bot)
    if m is None:
        raise NotFoundError(f"no bot {bot} in this org")
    flags = bot_flags.from_row(m)
    if flags.delegation != "consented" or flags.public_client:
        raise ValidationError(
            "this bot is not registered to read as people",
            reason="not_delegation_bot",
            field="bot",
        )
    return m


async def handle_admin_consent_set(input: AdminConsentSetInput) -> AdminConsentSetOutput:
    auth = current_auth()
    by = _org_admin_person(auth, input.org)
    if not settings.auth_delegation_enabled:
        raise _disabled()
    now = datetime.now(UTC)
    asked = as_aware_utc(input.expires_at)
    # What the DateTime64(3) column keeps.
    expires_at = asked.replace(microsecond=asked.microsecond // 1000 * 1000)
    days = settings.auth_delegation_max_days
    if not now < expires_at <= now + timedelta(days=days):
        raise ValidationError(
            f"expires_at must be after now and at most {days} days ahead",
            reason="expires_at",
            field="expires_at",
        )
    if f"group:{input.group}" not in await sharing.groups_with_members(input.org):
        raise ValidationError(
            "no group with members has this id", reason="group_unknown", field="group"
        )
    view = await bot_view.view_for(auth, input.org)
    await machines.require_fleet(ch.get_client(), consent.ADMIN_CONSENT_MIGRATION)
    # The bot's claim from its read to the consent's write, as an approval holds it: no
    # disable lands between them, so none leaves a group consent to a disabled bot.
    async with bot_change(input.bot):
        m = await _readable_bot(input.org, input.bot)
        roles = await machines.live_roles(m)
        if not roles:
            raise ValidationError("the bot reads no namespace", reason="no_ceiling", field="bot")
        c, created = await consent.set_admin(
            input.org, input.bot, input.group, expires_at=expires_at, roles=roles, by=by
        )
    log.info(
        "delegation admin consent set consent=%s bot=%s group=%s created=%s",
        log_value(c.consent_id),
        log_value(c.bot),
        log_value(c.group),
        created,
    )
    return AdminConsentSetOutput(consent=_admin_consent(c, view), created=created)


async def handle_admin_consent_revoke(input: AdminConsentRevokeInput) -> AdminConsentRevokeOutput:
    # No bot read and no setting check: an admin ends the consent of a disabled or deleted
    # bot too, and may always narrow.
    by = _org_admin_person(current_auth(), input.org)
    ended = await consent.revoke_admin(input.org, input.bot, input.group, by=by)
    for consent_id in ended:
        log.info(
            "delegation admin consent revoked consent=%s bot=%s group=%s",
            log_value(consent_id),
            log_value(input.bot),
            log_value(input.group),
        )
    return AdminConsentRevokeOutput(
        bot=input.bot,
        group=input.group,
        revoked=bool(ended),
        # The revocation list's refresh on every other replica.
        effective_within_s=math.ceil(settings.jwt_revocation_cache_ttl_seconds),
    )


async def handle_admin_consent_list(input: AdminConsentListInput) -> AdminConsentListOutput:
    auth = current_auth()
    _org_admin_person(auth, input.org)
    after = _after(input.cursor, 2)
    view = await bot_view.view_for(auth, input.org)
    consents, more = await consent.admin_listing(
        input.org, bot=input.bot, view=view, after=after, limit=input.limit
    )
    return AdminConsentListOutput(
        org=input.org,
        consents=[_admin_consent(c, view) for c in consents],
        next_cursor=_cursor(consents[-1].bot, consents[-1].consent_id) if more else "",
        max_days=settings.auth_delegation_max_days,
    )
