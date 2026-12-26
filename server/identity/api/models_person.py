"""Wire models of `person.remove`: an org admin removes a person from its own org in one
call, with a receipt for each erasure."""

from __future__ import annotations

from pydantic import BaseModel, Field

from server.erasure.api.erasure import MemoriesWrittenLeft


class PersonRemoveInput(BaseModel):
    """Remove a person from the org: their org admin row, tokens, sign-in sessions, the
    tokens they made, their connected accounts and grants end, their accounts are released,
    and their own namespaces are erased."""

    org: str = Field(
        min_length=1, max_length=2048, description="The org the person leaves: the caller's own."
    )
    subject: str = Field(
        min_length=1,
        max_length=320,
        description="The person: their subject as admin.users lists it, or an email verified "
        "for their account (single sign-on, or a linked address).",
    )
    erase_rows: bool = Field(
        default=False,
        description="Also erase the rows filed under the person's user id across the org, with "
        "a receipt of its own; only when every email tied to them is verified, else 409. The "
        "erasure is erasure.request's with scope_type user_id, and a self-signup account's "
        "own email is unverified until a link verifies it (reason unverified_email).",
    )
    dry_run: bool = Field(
        default=False,
        description="Answer what the removal would revoke and erase, changing nothing: the "
        "counts are 0 and no erasure starts.",
    )


class PersonRemoveOutput(BaseModel):
    org: str = Field(description="The org.")
    subject: str = Field(description="The person, as the org stores their subject.")
    org_admin_revoked: bool = Field(
        description="Whether this call revoked an org admin row of the person, or with "
        "dry_run would; false when they held none."
    )
    subjects: list[str] = Field(
        description="The spellings of the person whose tokens, sign-in sessions and grants in "
        "the org are revoked: the subject and each one a verified email or alias ties to it."
    )
    sessions: int = Field(description="The sign-in sessions the revocation ends.")
    tokens: int = Field(
        description="The tokens the person made, directly or through their tokens, that the "
        "revocation ends, each now listed revoked."
    )
    grants_revoked: int = Field(description="The grants the person held that this call revoked.")
    released: list[str] = Field(
        description="The person's own namespaces released: owner, contact email and password "
        "cleared and the row deactivated, so the name stays taken."
    )
    erased_namespaces: list[str] = Field(
        description="The person's own namespaces the first erasure covers: the account "
        "namespace named after them, the namespace Loom provisioned for them (`personal-…`) "
        "and the one single sign-on gave them (`u-…`)."
    )
    shared_owned: list[str] = Field(
        description="The shared namespaces the person owns, which stay the org's under their "
        "name as owner until an org admin gives each another (namespace.register "
        "owner_email).",
    )
    erasure_ids: list[str] = Field(
        description="One erasure per saga, each completed, with its own receipt "
        "(erasure.status): the person's own namespaces when they held any, then, with "
        "erase_rows, the rows filed under their user id. A saga that did not complete "
        "answers 503, reason erasure_unfinished."
    )
    memories_written_left: list[MemoriesWrittenLeft] | None = Field(
        default=None,
        description="The namespaces, outside the erased ones and those the caller may not "
        "read, that hold memories the person wrote under their own account and filed under "
        "another user id, deleted ones included: the org's content, which memory.delete or a "
        "namespace erasure removes. None when they could not be read.",
    )
    memories_written_left_truncated: bool = Field(
        default=False,
        description="True when more namespaces hold such memories than are listed.",
    )
