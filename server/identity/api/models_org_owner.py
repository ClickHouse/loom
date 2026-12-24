"""Wire models of `org.owner.get` and `org.owner.set`: an org admin reads and sets its own
org's owner address, kept in the org directory (docs/architecture/cells.md, "Owner
claims")."""

from __future__ import annotations

from pydantic import BaseModel, Field

_ORG = "The org: the caller's own."


class OrgOwnerGetInput(BaseModel):
    org: str = Field(min_length=1, max_length=2048, description=_ORG)


class OrgOwnerSetInput(BaseModel):
    org: str = Field(min_length=1, max_length=2048, description=_ORG)
    owner_email: str = Field(
        min_length=3,
        max_length=320,
        description="The org's new owner address, stored trimmed and lowercased.",
    )


class OrgOwner(BaseModel):
    org: str = Field(description="The org.")
    owner_email: str = Field(
        description="The org's owner address: the email org.create named or a self-service "
        "sign-up verified, which the org's owner claim was bound to, or the one an org admin "
        "set since. Empty when the org has none, as an org created without one, made by "
        "the deployment's configuration or in use with no directory row."
    )


class OrgOwnerSet(OrgOwner):
    changed: bool = Field(
        description="Whether the call changed the address: false when it was already the one "
        "set, which writes nothing."
    )
