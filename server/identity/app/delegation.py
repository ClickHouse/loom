"""delegation.consent_link / delegation.grant handlers: a bot asks for a person's consent
link, and the person approves it from their own sign-in session (`server.auth.consent`).

`consent_link` answers only a bot's own token: a bot registered with `delegation:
consented`, asking for one of its registered redirect URIs. `grant` answers only the
person's own first-party session, and approves through `consent.approve`, the one path the
authorization page takes too, with the namespaces `consent.offered` cuts: what the person
was shown is what the consent records.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from server.auth import agents, consent, machines
from server.auth.context import current_auth
from server.auth.jwt import AuthInfo
from server.auth.sessions import is_primary_session
from server.core import ch
from server.core.errors import (
    AuthInsufficientError,
    PreconditionFailedError,
    ValidationError,
)
from server.identity.api.models_delegation import (
    DelegationConsentLinkInput,
    DelegationConsentLinkOutput,
    DelegationGrantInput,
    DelegationGrantOutput,
)
from server.observability import metrics
from server.settings import settings

_NOT_THE_BOT = "delegation.consent_link is called by the bot with its own token"
_OTHER_ORG = "a bot asks for consent links in its own org only"
_NOT_THE_PERSON = "delegation.grant is approved by the person in their own session"
_DISABLED = "delegation is turned off in this deployment"
_NO_ADDRESS = (
    "this server names no address of its own for a consent link to open: an operator sets "
    "LOOM_PUBLIC_BASE_URL or LOOM_OAUTH_ISSUER"
)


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
    try:
        state, expires_at = consent.link(
            auth.org,
            bot,
            hint=input.platform_user_hint,
            return_url=input.return_url,
            client_state=input.client_state,
            code_challenge=input.code_challenge,
            now=datetime.now(UTC),
        )
    except consent.LinkTooLong as e:
        raise ValidationError(
            "return_url, client_state, platform_user_hint: the three share one link, and "
            "these make it longer than a sign-in carries; send a shorter client_state or "
            "platform_user_hint, or register a shorter redirect URI",
            field="return_url",
            reason="link_too_long",
        ) from e
    metrics.record_delegation(outcome="link_issued")
    return DelegationConsentLinkOutput(url=consent.page_url(origin, state), expires_at=expires_at)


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
