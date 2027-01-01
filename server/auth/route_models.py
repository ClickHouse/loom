"""The answers of the auth routes no op serves whose shapes are pinned
(`server.operations.route_contracts`): `/v1/whoami`, and the token exchange of
`/oauth/token` with its OAuth error body.

Each handler builds its answer as it always has and returns it through the model, so a key
the model does not declare, or a value of another type, fails in the handler, before any
client reads it. A field the handler leaves out stays out (`exclude_unset`). The wire order
of the fields is the model's declaration order, which matches the order the handler writes
them in. A field whose values another module names takes that module's type.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from server.auth.bot_flags import ActingFor, FlagsState, MaxRole
from server.auth.namespace_labels import WriteLabelsState
from server.auth.reach import Mode


class _Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @classmethod
    def answered(cls, body: dict[str, Any]) -> dict[str, Any]:
        """`body` checked against the model, as JSON, with the keys it carries."""
        return cls.model_validate(body).model_dump(mode="json", exclude_unset=True)


class PrivateNotes(_Answer):
    available: bool
    # `no_person`, `no_reach`, `no_sign_in`, `rollout` or `absorb`; '' when available.
    why: str
    # What is missing and the step; '' when available.
    fix: str


class BotFlagsAnswer(_Answer):
    read_only: bool
    grants_only: bool
    grants_only_max_role: MaxRole
    acting_for: ActingFor
    require_audience: bool
    companion_writer: str
    declares_derivation: bool
    isolates_contexts: bool
    unknown: list[str]


class CeilingAccess(_Answer):
    namespace: str
    open: bool
    granted: bool


class NamespaceRole(_Answer):
    namespace: str
    role: str


class DelegationRegistration(_Answer):
    registered: bool
    # The deployment can issue consent links: `auth_delegation_enabled` and an address for
    # the consent page. False also leaves `registered` false, its row unread.
    deployment_enabled: bool
    # Empty unless `registered`.
    redirect_uris: list[str]
    # The bot's row could not be read; `registered` is then false.
    unread: bool


class WhoamiAnswer(_Answer):
    """`GET /v1/whoami`: what a bearer token verifies as (`server.auth.routes.whoami`).
    Only `authenticated` is always present; a default below is never sent, since a key the
    handler leaves out stays out, and a field typed with null is sent as null when the
    answer cannot tell."""

    authenticated: bool
    # Why a token sent was not accepted, on an answer with `authenticated` false.
    reason: str = ""
    subject: str = ""
    org: str = ""
    namespaces: list[str] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)
    wielded_roles: list[str] = Field(default_factory=list)
    is_service_account: bool = False
    delegated: bool = False
    reads_org: bool = False
    org_reach: bool = False
    kid: str | None = None
    # The token's claims as signed: a verified token's `exp` and `iat` are any JSON number.
    exp: int | float | None = None
    iat: int | float | None = None
    effective_subject: str = ""
    impersonated_by: str = ""
    act: str = ""
    acting_for_mode: Mode = "own"
    bot_flags: FlagsState = "pending"
    sender_constrained: bool = False
    write_labels: WriteLabelsState = "pending"
    declassifies: bool = False
    publication_requests: int = 0
    audience: str | None = None
    private_notes: PrivateNotes | None = None
    flags: BotFlagsAnswer | None = None
    holds_own_grant: bool | None = None
    acted_for_active: bool = False
    ceiling_access: list[CeilingAccess] = Field(default_factory=list)
    delegation_id: str = ""
    # On a delegation token, whether its bot is a client on the person's device that holds
    # no key (`public`), read from the bot's row.
    client_kind: Literal["public", "confidential"] = "confidential"
    # ISO 8601 in UTC with milliseconds; null for a token minted before the claim existed.
    consent_expires_at: str | None = None
    renewal_link: str = ""
    ceiling: list[NamespaceRole] = Field(default_factory=list)
    ns_roles: dict[str, str] = Field(default_factory=dict)
    saves_to: str = ""
    read_scope: Literal["own_user", "own_session"] = "own_user"
    read_user_pinned: bool = False
    delegation: DelegationRegistration | None = None


class TokenExchangeAnswer(_Answer):
    """`POST /oauth/token` with the token-exchange grant: a workload's token, or a
    delegation token that reads as a person, with `consent_expires_at` and, when they
    apply, the fields after it."""

    access_token: str
    token_type: Literal["Bearer", "DPoP"]
    expires_in: int
    consent_expires_at: str = ""
    aud_principal: str = ""
    renewal_link: str = ""
    refresh_token: str = ""
    issued_token_type: Literal["urn:ietf:params:oauth:token-type:access_token"]


class OAuthErrorBody(_Answer):
    """An OAuth error answer of the token route (RFC 6749 section 5.2) with the fields
    Loom adds: `reason` for a refusal a client acts on, and `consent_link` with
    `delegation_required` when the server signed one, for the person alone."""

    error: str
    reason: str = ""
    consent_link: str = ""
    error_description: str = ""


__all__ = [
    "BotFlagsAnswer",
    "CeilingAccess",
    "DelegationRegistration",
    "NamespaceRole",
    "OAuthErrorBody",
    "PrivateNotes",
    "TokenExchangeAnswer",
    "WhoamiAnswer",
]
