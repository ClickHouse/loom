"""Wire models of the `org.*` operations: a platform admin's org administration, served from
the router's org directory (docs/architecture/cells.md, "The org directory")."""

from __future__ import annotations

from pydantic import BaseModel, Field

from server.core.org_names import DISPLAY_NAME_MAX_BYTES, OrgOrigin

_NAME = "The org's name."


class Org(BaseModel):
    name: str = Field(description=_NAME)
    state: str = Field(
        description="`active`. A state a later build writes is refused by the org's cell "
        "like a suspended org (403 `ORG_SUSPENDED`)."
    )
    display_name: str = Field(description="The name shown for the org.")
    legacy_name: bool = Field(
        description="A name from before the name rule, or a reserved one: it serves, and "
        "gets no org host."
    )
    origin: str = Field(
        description="What made the row: `admin` (org.create), `backfill` (an org that "
        "existed before the directory) or `config` (an org the cell's configuration names)."
    )
    cell: str = Field(description="The cell the org is placed on.")
    version: int = Field(description="The row's version, which org.update names.")
    created_at: str = Field(description="When the row was written (ISO 8601).")
    updated_at: str = Field(description="When the row last changed (ISO 8601).")


class OrgCreateInput(BaseModel):
    name: str = Field(
        min_length=1,
        max_length=63,
        description="The new org's name: a DNS label, 1 to 63 of a-z, 0-9 and '-', starting "
        "and ending with a letter or digit, not starting with 'xn--'.",
    )
    # The limit is in bytes, which the handler checks; as characters it is an upper bound
    # the schema can state.
    display_name: str = Field(
        default="",
        max_length=DISPLAY_NAME_MAX_BYTES,
        description="The name shown for the org; empty shows `name`.",
    )


class OrgGetInput(BaseModel):
    name: str = Field(min_length=1, max_length=2048, description=_NAME)


class OrgUpdateInput(BaseModel):
    name: str = Field(min_length=1, max_length=2048, description=_NAME)
    version: int = Field(
        ge=1,
        description="The version org.get or org.list answered: a row changed since answers "
        "409 `PRECONDITION_FAILED`.",
    )
    display_name: str = Field(
        min_length=1, max_length=DISPLAY_NAME_MAX_BYTES, description="The new display name."
    )


class OrgListInput(BaseModel):
    cursor: str = Field(
        default="", max_length=2048, description="`next_cursor` of the previous page."
    )
    limit: int = Field(default=100, ge=1, le=500, description="Rows per page.")
    state: str | None = Field(default=None, max_length=32, description="Only orgs in this state.")
    cell: str | None = Field(default=None, max_length=32, description="Only orgs on this cell.")
    origin: OrgOrigin | None = Field(default=None, description="Only orgs of this origin.")


class OrgListOutput(BaseModel):
    orgs: list[Org] = Field(description="The page, in name order.")
    next_cursor: str = Field(description="Pass as `cursor` for the next page; empty at the end.")
