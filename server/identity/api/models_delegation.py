"""delegation.consent_link / delegation.grant / delegation.list / delegation.revoke /
delegation.admin_consent.set / .revoke / .list: wire models.

A bot registered with `delegation: consented` asks for a person's consent link, which opens
an authorization page; the person approves there, or with `delegation.grant` from their own
sign-in session. A consent records the namespaces the person approved, each at the role
the page showed, until it expires. The person lists and revokes their consents, and an org
admin every person's. An org admin's group consent lets the bot read as any member of one
group with no approval of theirs; a member opts out of it with `delegation.revoke`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Final, Literal

from pydantic import BaseModel, Field, StringConstraints

from server.core.principals import ID_PATTERN
from server.core.read_envelope import AUDIENCE_MAX_CHARS, SparseEnvelope
from server.operations.reply_shape import ReplyResume

# not a setting: the most audiences one consent binds, which a link's state carries
# within what a sign-in carries (`consent.STATE_MAX`)
CONSENT_AUDIENCES_MAX: Final = 8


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
    audiences: list[
        Annotated[str, StringConstraints(min_length=1, max_length=AUDIENCE_MAX_CHARS)]
    ] = Field(
        default_factory=list,
        max_length=CONSENT_AUDIENCES_MAX,
        description=(
            "The audiences (group:<id>, everyone, public) each token of the consent is "
            "bound to one of; default none, an unbound token."
        ),
    )


class DelegationConsentLinkOutput(BaseModel):
    url: str = Field(description="The authorization page for the person to open.")
    expires_at: datetime = Field(description="When the link stops opening the page (UTC).")
    audiences: list[str] = Field(
        default_factory=list,
        description="The audiences the link asks for, as each token will name them.",
    )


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
    ns_roles: list[tuple[str, str]] = Field(
        description=(
            "What the consent records: each namespace and the role the person approved on it,"
            " the bot's role there cut to what the person does there themself."
        )
    )


class DelegationListInput(ReplyResume):
    """List the live consents that let bots read as people, each cut to the caller's view
    of the org: the caller's own, or as an org admin every person's."""

    org: str = Field(description="The org; the token's.")
    scope: Literal["own", "org"] = Field(
        default="own",
        description=(
            "`own`: the consents you gave. `org`: every person's, for an org admin. Default `own`."
        ),
    )
    bot: str = Field(default="", max_length=64, description="With scope `org`: one bot's only.")
    person: str = Field(
        default="",
        max_length=320,
        description="With scope `org`: one person's only, by any address or handle of theirs.",
    )
    limit: int = Field(
        default=50, ge=1, le=200, description="Consents per page; 50 by default, at most 200."
    )
    # The urlsafe base64 of the last row's key: a bot's name, a person's subject, an id. No
    # length bound of its own: no rule bounds a subject, and the request body's cap bounds
    # the cursor as it does every field.
    cursor: str = Field(default="", description="The `next_cursor` of the previous page.")


class DelegationRow(BaseModel):
    consent_id: str = Field(description="The consent's id, which `delegation.revoke` takes.")
    bot: str = Field(description="The bot that reads as the person.")
    person: str = Field(description="The person it reads as.")
    kind: Literal["person", "admin_group"] = Field(
        default="person",
        description=(
            "`person`: the person approved it. `admin_group`: an org admin's group consent "
            "that holds you as a member of `group`, listed in your own scope only."
        ),
    )
    group: str = Field(default="", description="With kind `admin_group`: the group's id.")
    opted_out: bool = Field(
        default=False,
        description=(
            "With kind `admin_group`: you opted out of this bot reading as you through any "
            "group; it does not, unless you approve it yourself."
        ),
    )
    namespaces: list[str] = Field(
        description="What it may read as the person, of what your view of the org reaches."
    )
    audiences: list[str] = Field(
        default_factory=list,
        description="The audiences each token of it is bound to one of; empty: none, unbound.",
    )
    audience_names: list[str] = Field(
        default_factory=list,
        description=(
            "Each of `audiences` in words: a group by its display name, never its id, or as "
            "`a group whose name could not be read` when the group names could not be read."
        ),
    )
    granted_at: datetime = Field(description="When it was approved (UTC).")
    expires_at: datetime = Field(description="When it ends unless renewed (UTC).")
    last_used_at: datetime | None = Field(
        description=(
            "When a token was last issued under it (UTC); null for none in 30 days, for a "
            "consent cut to your view, or when the last use could not be read."
        )
    )
    renewable: bool = Field(
        description="It ends within the renewal notice: the bot asks the person again first."
    )


class DelegationListOutput(SparseEnvelope):
    org: str
    scope: Literal["own", "org"]
    delegations: list[DelegationRow]
    next_cursor: str = Field(default="", description="Pass as `cursor` for the next page.")
    last_use_unread: bool = Field(
        default=False,
        description=(
            "The last uses could not be read in time; every row answers `last_used_at` null."
        ),
    )


class DelegationRevokeInput(BaseModel):
    """End a consent: the bot no longer reads as the person under it. On a group consent
    that holds you, opt out of the bot reading as you through any group."""

    org: str = Field(description="The org; the token's.")
    consent_id: str = Field(
        pattern=r"^[0-9a-f]{32}$", description="The consent's id, as `delegation.list` answers."
    )


class DelegationRevokeOutput(BaseModel):
    consent_id: str
    revoked: bool = Field(description="False: it was revoked already, and nothing changed.")
    effective_within_s: int = Field(
        description="Seconds within which every server refuses the bot's next request with it."
    )
    opted_out: bool = Field(
        default=False,
        description=(
            "A group consent's member opted out: the consent stands for everyone else, and "
            "the bot no longer reads as you through any group."
        ),
    )


_BOT = r"^[a-z0-9][a-z0-9-]{0,62}$"  # a bot's name (`loom bot create --name`)
_GROUP = f"^{ID_PATTERN}$"  # a group's id, as a group grant names it


class AdminConsentSetInput(BaseModel):
    """Let a consented bot read as any member of one group, with no approval of theirs,
    until `expires_at`. An org admin's call; a second call for the same bot and group
    takes the new expiry."""

    org: str = Field(min_length=1, max_length=128, description="The org; the token's.")
    bot: str = Field(pattern=_BOT, description="The bot, registered with delegation consented.")
    group: str = Field(
        pattern=_GROUP, description="The group's id, as group grants name it (no `group:`)."
    )
    expires_at: datetime = Field(
        description="When the consent ends: after now, at most auth_delegation_max_days ahead."
    )


class AdminConsent(BaseModel):
    consent_id: str = Field(description="The group consent's id.")
    bot: str
    group: str
    namespaces: list[str] = Field(
        description=(
            "What the bot may read as a member: its roles when the consent was set, of what "
            "your view of the org reaches."
        )
    )
    granted_by: str = Field(description="The org admin who created it.")
    granted_at: datetime = Field(description="When it was created (UTC).")
    expires_at: datetime = Field(description="When it ends (UTC).")


class AdminConsentSetOutput(BaseModel):
    consent: AdminConsent
    created: bool = Field(
        description="False: a live consent of this bot and group took the new expiry."
    )


class AdminConsentRevokeInput(BaseModel):
    """End a bot's group consent for every member of the group."""

    org: str = Field(min_length=1, max_length=128, description="The org; the token's.")
    bot: str = Field(pattern=_BOT, description="The bot.")
    group: str = Field(pattern=_GROUP, description="The group's id (no `group:`).")


class AdminConsentRevokeOutput(BaseModel):
    bot: str
    group: str
    revoked: bool = Field(description="False: none was live, and nothing changed.")
    effective_within_s: int = Field(
        description="Seconds within which every server refuses the bot's next request with it."
    )


class AdminConsentListInput(BaseModel):
    """List the org's live group consents, each cut to your view of the org."""

    org: str = Field(min_length=1, max_length=128, description="The org; the token's.")
    bot: str = Field(
        default="", pattern=r"^(|[a-z0-9][a-z0-9-]{0,62})$", description="One bot's only."
    )
    limit: int = Field(
        default=100, ge=1, le=500, description="Consents per page; 100 by default, at most 500."
    )
    # The urlsafe base64 of the last row's key: a bot's name and a consent id.
    cursor: str = Field(
        default="", max_length=512, description="The `next_cursor` of the previous page."
    )


class AdminConsentListOutput(BaseModel):
    org: str
    consents: list[AdminConsent]
    next_cursor: str = Field(default="", description="Pass as `cursor` for the next page.")
    max_days: int = Field(
        description="The longest a group consent may last from now (auth_delegation_max_days)."
    )
