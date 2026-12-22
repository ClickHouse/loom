"""delegation.consent_link / delegation.grant: wire models.

A bot registered with `delegation: consented` asks for a person's consent link, which opens
an authorization page; the person approves there, or with `delegation.grant` from their own
sign-in session. A consent lets the bot act as the person until it expires, on each
namespace at the lowest of the role the person approved, the bot's role and the person's own.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class DelegationConsentLinkInput(BaseModel):
    """Ask for a link a person opens to approve this bot reading as them. Called by the bot
    with its own token."""

    org: str | None = Field(default=None, description="The bot's org; defaults to the token's.")
    platform_user_hint: str = Field(
        min_length=1,
        max_length=320,
        description=(
            "The person's address on the bot's platform: an email or a Loom subject. The page "
            "refuses any signed-in person who does not match it."
        ),
    )
    return_url: str = Field(
        min_length=1,
        max_length=2048,
        description="Exactly one of the bot's registered redirect URIs.",
    )
    client_state: str = Field(
        default="",
        max_length=512,
        description=(
            "Returned unchanged as `state` on the redirect, for the bot to tie the answer to "
            "its user."
        ),
    )
    code_challenge: str = Field(
        min_length=43,
        max_length=128,
        pattern=r"^[A-Za-z0-9._~-]+$",
        description="The PKCE S256 challenge; the code's redemption presents the verifier.",
    )


class DelegationConsentLinkOutput(BaseModel):
    url: str = Field(description="The authorization page for the person to open.")
    expires_at: datetime = Field(description="When the link stops opening the page (UTC).")


class DelegationGrantInput(BaseModel):
    """Approve the consent a bot's link asks for, from the person's own sign-in session."""

    # The longest state a consent link carries (`server.auth.consent.STATE_MAX`).
    state: str = Field(
        min_length=1,
        max_length=2048,
        description="The `state` of the consent link the bot sent.",
    )


class DelegationGrantOutput(BaseModel):
    redirect_url: str = Field(
        description="Where to send the person: the bot's return URL with a code and its state."
    )
    consent_id: str = Field(description="The consent's id.")
    expires_at: datetime = Field(description="When the consent ends (UTC).")
    namespaces: list[str] = Field(
        description=(
            "The namespaces the consent records, each at the role the person was shown: the"
            " bot's role there, cut to what the person does there themself."
        )
    )
