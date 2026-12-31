"""person.alias_add / person.alias_remove / person.alias_confirm: wire models.

An alias is an extra email address of a person. An org admin enters it, and it admits
nothing until the person proves it by signing in with it at the identity provider; then a
grant or an item's access list that names the address admits the person.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, PrivateAttr

from server.operations.base import LEDGER_HIDDEN

_ORG = "The org of the person: the caller's own."
_PERSON = "The person: their login name, or an email address their account verified."
_HOLDER = (
    "The person: their login name, or an email address of their account, whatever the "
    "account's state."
)
_ADDRESS = "The alias, an email address; stored in lower case."
# The ledger keeps nothing of a person or an address an alias's audit rows hold as a keyed
# hash (`person_aliases.person_hmac`, `person_aliases.address_hmac`).
_KEYED = Annotated[str, LEDGER_HIDDEN]


class PersonAlias(BaseModel):
    alias_id: str = Field(description="The alias's id: what person.alias_confirm names.")
    address: str = Field(description="The alias, in lower case.")
    state: Literal["pending", "verified", "removed"] = Field(
        description=(
            "pending: entered, admits nothing until the person proves it; verified: proved, "
            "a list naming it admits the person; removed: admits nothing."
        )
    )
    origin: Literal["admin", "directory"] = Field(
        description="admin: an org admin entered it; directory: the org's directory lists it."
    )
    proved_at: datetime | None = Field(
        default=None,
        description=(
            "When the person proved it, or for a directory alias when the directory last "
            "listed it; None while pending."
        ),
    )


class AliasAddInput(BaseModel):
    """Enter an email alias for a person, pending until the person proves it by signing in
    with it at the identity provider."""

    org: str = Field(description=_ORG)
    person: _KEYED = Field(min_length=1, max_length=320, description=_PERSON)
    address: _KEYED = Field(min_length=3, max_length=320, description=_ADDRESS)


class AliasAddOutput(BaseModel):
    person: str = Field(description="The person's login name.")
    alias: PersonAlias
    changed: bool = Field(
        description="False when the person already held the alias: it keeps its state."
    )


class AliasRemoveInput(BaseModel):
    """Remove a person's email alias; a list naming the address admits them no longer."""

    org: str = Field(description=_ORG)
    person: _KEYED = Field(min_length=1, max_length=320, description=_HOLDER)
    address: _KEYED = Field(min_length=3, max_length=320, description=_ADDRESS)
    # The login handle of the person whose alias the handler removed, '' when it removed
    # none: what the audit row keys (`person_aliases.remove_audit_subject`).
    _holder: str = PrivateAttr()


class AliasRemoveOutput(BaseModel):
    removed: bool = Field(description="False when the person held no such alias.")


class AliasConfirmInput(BaseModel):
    """Start the proof of one of the caller's own pending aliases: the dashboard posts the
    answered ticket to the server's alias confirmation page, which asks the identity
    provider to sign in with the alias."""

    org: str = Field(description="The caller's org.")
    # The ledger keeps nothing of it: the id is an unkeyed hash of the org, the caller and the
    # address (`alias_rows.alias_id`), which a reader of the row would test a guess against.
    alias_id: Annotated[str, LEDGER_HIDDEN] = Field(
        min_length=1, max_length=64, description="The pending alias's id."
    )


class AliasConfirmOutput(BaseModel):
    ticket: str = Field(
        description="The sealed start of the proof, posted as the form field `ticket`."
    )
    expires_in_s: int = Field(description="Seconds the ticket starts a proof for.")
