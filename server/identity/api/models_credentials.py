"""credentials.list: wire models.

Every credential Loom seals, each read-service connection and sync-worker profile by
reference, every bot key and every delegation, listed to the admins who answer for it,
cut to the reader's view, and never with its value (docs/features/credentials.md).
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from server.core.input_bounds import ClosedModel
from server.core.sealed_columns import USES_NOTE, CredentialKind, OwnerScope
from server.identity.domain.credentials import (
    SCOPE_SHOWN,
    USES_SHOWN,
    HeldBy,
    HolderKind,
    UseKind,
)


class CredentialUse(BaseModel):
    kind: UseKind = Field(
        description=(
            "source, repository, registration, query_history_registration, "
            "tracker_namespace, bot_role, bot, or what a deployment value serves (sign_in, "
            "analysis, model_provider, token_signing, audit_journal)."
        )
    )
    namespace: str = Field("", description="Its namespace; empty for a use of the org.")
    name: str = Field(description="The holder's name: a source, repository, registration or bot.")
    role: str = Field("", description="A bot's role on the namespace; empty for any other use.")


class WorkerReference(BaseModel):
    """A credential the operator's secret store keeps, named by reference."""

    worker_subject: str = Field("", description="A sync-worker profile's worker subject.")
    profile_digest: str = Field("", description="The reader profile digest it pins.")
    worker_id: str = Field("", description="A read-service connection's worker.")
    connection_id: str = Field("", description="A read-service connection's id.")
    generation: int = Field(0, description="A read-service connection's generation.")


class FeedReference(BaseModel):
    """What a contract-mode tracker source says of its feed's credentials, which Loom never
    reads."""

    reference: str = Field(description="Who keeps the feed's credentials, and where.")
    provider: str = Field("", description="The provider of the feed's last run.")
    last_run_at: datetime | None = Field(None, description="When the feed last ran.")
    ok: bool | None = Field(None, description="Whether that run ended without an error.")
    error: str = Field("", description="The error code that run ended with; empty for none.")
    last_run: str = Field("", description="Set when no feed run was recorded.")


class CredentialHolder(ClosedModel):
    kind: HolderKind = Field(
        description="source, repository, registration, query_history_registration or "
        "tracker_source."
    )
    namespace: str = Field("", max_length=256, description="Its namespace; empty for a tracker.")
    name: str = Field(min_length=1, max_length=256, description="The holder's name.")


class CredentialEntry(BaseModel):
    credential_id: str = Field(description="The row's stable id; never derived from the value.")
    kind: CredentialKind = Field(description="What the credential is.")
    org: str = Field(description="Its org; empty for a deployment-wide value.")
    owner_scope: OwnerScope = Field(description="The scope it was created in.")
    namespace: str = Field("", description="The owning namespace, for a namespace-owned row.")
    holder: CredentialHolder | None = Field(None, description="What it was created with.")
    owner: str = Field(
        "",
        description="The subject its row names, or the bot it belongs to; for a repository, a "
        "push source or a live registration, the last subject to write that row.",
    )
    held_by: HeldBy = Field(
        description="loom (sealed here), operator_secret_store (kept by the operator, "
        "listed by reference) or bot (Loom keeps only its public half)."
    )
    reference: WorkerReference | None = Field(
        None, description="A read-service connection, or a source's sync-worker profile."
    )
    feed: FeedReference | None = Field(None, description="A contract-mode tracker's feed.")
    scope: list[str] = Field(
        default_factory=list,
        max_length=SCOPE_SHOWN,
        description="What it reaches, within the caller's view.",
    )
    proof: str = Field(default="", description="A recorded read-only proof; empty while none is.")
    verified_at: datetime | None = Field(
        None, description="Its last verification through a use within the caller's view."
    )
    sealed_at: datetime | None = Field(
        None, description="When its rotation age starts; a reseal keeps it. Null with no age."
    )
    age_days: int | None = Field(None, description="Whole days since sealed_at.")
    overdue: bool = Field(False, description="Older than credential_max_age_days.")
    root: Literal["sealing", "sealing_previous", "jwt", "jwt_previous", "none"] | None = Field(
        None,
        description=(
            "The root its value opens under: none when no root opens it, null with no value "
            "or while it waits for the key manager."
        ),
    )
    uses: list[CredentialUse] = Field(
        default_factory=list,
        max_length=USES_SHOWN,
        description="What uses it, within the caller's view.",
    )
    uses_total: int = Field(0, description="Its uses within the caller's view.")


class CredentialsListInput(BaseModel):
    """List the credentials the caller answers for, cut to its view, with each one's age and
    uses and never its value."""

    org: str | None = Field(None, description="The org to list; default the caller's own.")
    scope: Literal["org", "deployment"] = Field(
        "org",
        description="org: the org's credentials; deployment: the deployment's own credentials "
        "alone, sent by /v1/admin/credentials.list alone, for a platform admin.",
    )
    kinds: list[CredentialKind] = Field(
        default_factory=list, max_length=15, description="Only these kinds; default every one."
    )
    holders: list[CredentialHolder] = Field(
        default_factory=list,
        max_length=100,
        description="Only the rows created with, or used by, one of these holders.",
    )
    overdue_only: bool = Field(False, description="Only the credentials past their age.")
    limit: int = Field(
        100, ge=1, le=500, description="At most this many rows, 1 to 500; default 100."
    )
    # No length bound of its own: a cursor holds its row's key, and a key can name a subject,
    # which no rule bounds; the request body's cap bounds it as it does every field.
    cursor: str | None = Field(None, description="The previous page's next_cursor.")


class CredentialsListOutput(BaseModel):
    credentials: list[CredentialEntry] = Field(description="The page of credentials.")
    next_cursor: str | None = Field(None, description="Send as cursor for the next page.")
    max_age_days: int = Field(description="credential_max_age_days in force; 0 marks none.")
    uses_note: str = Field(description=f"The line every view prints: “{USES_NOTE}”")
    as_of: datetime = Field(description="When the list was read.")
