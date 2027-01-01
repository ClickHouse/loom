"""Wire models of the `org.*` operations: a platform admin's org administration, and an org
admin's deletion of its own org, served from the router's org directory, or with no router
under the ClickHouse authority the deployment's own (docs/architecture/cells.md, "The org
directory")."""

from __future__ import annotations

from pydantic import BaseModel, Field

from server.core.org_names import DISPLAY_NAME_MAX_BYTES, OrgOrigin, OrgState

_NAME = "The org's name."


class OrgDeletion(BaseModel):
    """Where an org's deletion is: what its receipt link answers, and org.get to a platform
    admin."""

    org: str = Field(description=_NAME)
    state: str = Field(description="`suspended` while scheduled, then `deleting`, `deleted`.")
    delete_after: str | None = Field(
        description="When the scheduled deletion starts (ISO 8601); null for one started at once."
    )
    deleting_at: str | None = Field(
        description="When the deletion started (ISO 8601); null while scheduled."
    )
    deleted_at: str | None = Field(
        description="When nothing of the org was left and it became `deleted` (ISO 8601)."
    )
    step: str | None = Field(
        description="The org_delete job's step: `wait`, then on a cell `content_keys`, `pg` "
        "and `content_shards`, then `erase`, `delete`, `count`, `close` and `done`, or "
        "`stuck`; null before it starts, and where the org's own cell is not the one "
        "answering."
    )
    wait_ends_at: str | None = Field(
        description="When the job's stop wait ends and erasing may start (ISO 8601); null "
        "before the job starts."
    )
    unreadable_at: str | None = Field(
        description="On a cell, when the org's content keys were deleted, after which no "
        "sealed byte of the org opens, in a content shard or a backup (ISO 8601); null "
        "before, for an org with no content namespace, and with no router."
    )
    backups_expire_at: str | None = Field(
        description="On a cell, when the last backup of a content shard that held the org's "
        "rows expires (ISO 8601); null before the job dropped them, for an org with no "
        "content namespace, and with no router."
    )
    counts: dict[str, int] | None = Field(
        description="Once the job counted nothing left: each store it counted "
        "(`clickhouse`, `postgres`, `pre_copy`, `objects`), each 0, since only a count that "
        "found no row is kept; null before."
    )
    final_sums: dict[str, dict[str, int]] | None = Field(
        description="Once the job counted nothing left: the org's usage meter totals per "
        "month and meter, read before its meter rows went; null before."
    )
    verified_at: str | None = Field(
        description="When the job counted nothing left of the org (ISO 8601); null before."
    )


class Org(BaseModel):
    name: str = Field(description=_NAME)
    state: str = Field(
        description="`active`, `suspended`, `deleting` or `deleted`: every state but "
        "`active`, and one a later build writes, refuses every call and worker pass "
        "(403 `ORG_SUSPENDED`)."
    )
    display_name: str = Field(description="The name shown for the org.")
    legacy_name: bool = Field(
        description="A name from before the name rule, or a reserved one: it serves, and "
        "gets no org host."
    )
    origin: str = Field(
        description="What made the row: `admin` (org.create), `self_service` (a verified "
        "sign-up), `backfill` (an org that existed before the directory) or `config` (an org "
        "the cell's configuration names)."
    )
    cell: str = Field(description="The cell the org is placed on; empty with no router.")
    version: int = Field(description="The row's version, which org.update names.")
    created_at: str = Field(description="When the row was written (ISO 8601).")
    updated_at: str = Field(description="When the row last changed (ISO 8601).")
    owner_claim_version: int = Field(
        description="How many owner claims were issued for the org; 0 for none."
    )
    owner_claim_expires_at: str | None = Field(
        description="When the unredeemed owner claim expires (ISO 8601); null when none is live."
    )
    claimed_at: str | None = Field(
        description="When the last owner claim was redeemed (ISO 8601); null while unclaimed."
    )
    suspended_at: str | None = Field(
        default=None,
        description="When the org was suspended (ISO 8601); null while it is active.",
    )
    deleting_at: str | None = Field(
        default=None,
        description="When org.delete started the org's deletion (ISO 8601); null before.",
    )
    deleted_at: str | None = Field(
        default=None,
        description="When nothing of the org was left and it became `deleted` (ISO 8601); "
        "null before.",
    )
    delete_after: str | None = Field(
        default=None,
        description="When the deletion org.delete scheduled starts (ISO 8601); null while "
        "none is scheduled, and for one started at once.",
    )
    delete_requested_by: str = Field(
        default="",
        description="Who asked for the org's deletion; empty while none is scheduled, and "
        "once the org is deleted.",
    )
    delete_reason: str = Field(
        default="",
        description="The reason the deletion was asked with; empty while none is scheduled, "
        "and once the org is deleted.",
    )


class OrgWithDeletion(Org):
    """What org.get answers: the row and where its deletion is."""

    deletion: OrgDeletion | None = Field(
        description="The deletion's receipt, as its link answers it; null while no deletion "
        "was asked."
    )


class OrgLegalHold(BaseModel):
    namespace: str = Field(description="The namespace the hold is on.")
    hold_id: str = Field(description="The hold's id, H-<number>.")


class OrgDeleted(Org):
    receipt: str = Field(
        repr=False,
        description="The deletion receipt: a secret that opens its progress at `receipt_url` "
        "with the org's name and no token, from the schedule to the count that found nothing "
        "left. Answered by the call that schedules or starts the deletion, and by "
        "`reissue_receipt`; empty for a resend and for a start of a scheduled deletion, which "
        "keep the earlier one.",
    )
    receipt_url: str = Field(description="Where the receipt is posted, with `org` and `receipt`.")
    emailed: bool = Field(
        default=False,
        description="Whether the receipt was mailed to the caller's sign-in address too.",
    )
    legal_holds: list[OrgLegalHold] | None = Field(
        description="The org's active legal holds, which go with it; null where the org's "
        "rows are on another cell than the one answering."
    )


class OrgClaimed(Org):
    owner_claim: str = Field(
        description="The owner claim to post at `claim_url` to become org admin; empty with "
        "`owner_email`, and when the call issued none or replayed a spent or expired one."
    )
    claim_url: str = Field(description="Where the owner posts the claim.")
    emailed: bool = Field(
        default=False,
        description="Whether the claim was mailed to `owner_email`: false when none was named, "
        "a resent create had no live claim, or a reissue's mail failed (reissue at `version`).",
    )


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
    owner_email: str = Field(
        default="",
        max_length=320,
        description="The org's owner address: the claim is bound to it and mailed there, "
        "never answered (409 where the server sends no mail); empty answers the claim.",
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
    display_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=DISPLAY_NAME_MAX_BYTES,
        description="The new display name; null leaves it.",
    )
    reissue_owner_claim: bool = Field(
        default=False,
        description="Issue a new owner claim, which replaces any unredeemed one; on a claimed "
        "org its redeem adds one more org admin.",
    )
    owner_email: str = Field(
        default="",
        max_length=320,
        description="With reissue_owner_claim: the email the new claim is bound to and "
        "mailed to, never answered (409 without mail); the org's owner address stays as it is.",
    )
    state: OrgState | None = Field(
        default=None,
        description="`suspended`, which a token acting in the org cannot set (422), refuses "
        "every call and worker pass in it, deleting nothing; `active` serves it again and "
        "cancels a deletion org.delete scheduled, the only way to stop one. Suspending an "
        "active org leaves it no scheduled deletion.",
    )
    add_org_admin: str = Field(
        default="",
        max_length=320,
        description="An account of this org, by its subject, to make org admin: it carries "
        "org_admin from its next sign-in. Empty makes none.",
    )
    remove_org_admin: str = Field(
        default="",
        max_length=320,
        description="An org admin's subject: revoked, the org's last one included, and its "
        "tokens that carry org_admin in this org and were issued before now end, so it signs "
        "in again as a writer. Empty removes none.",
    )


class OrgDeleteInput(BaseModel):
    name: str = Field(
        min_length=1, max_length=2048, description="The org's name: an org admin's own org."
    )
    immediate: bool = Field(
        default=False,
        description="A platform admin's alone (422 for an org admin): start the deletion now, "
        "with no grace (`LOOM_ORG_DELETE_GRACE_DAYS`, 30 days by default); needs a `reason`.",
    )
    reason: str = Field(
        default="",
        max_length=500,
        description="Why the org is deleted, kept in the directory row and the audit rows; "
        "needed with `immediate`.",
    )
    reissue_receipt: bool = Field(
        default=False,
        description="Replace the receipt of the org's deletion (scheduled, under way or "
        "ended) with a new one, which the answer carries, and change nothing else: the "
        "earlier receipt stops answering. How a platform admin gives a lost receipt back once "
        "the org's own tokens are refused; it takes no `immediate` or `reason` (422), and an "
        "org with no deletion answers 409.",
    )
    version: int | None = Field(
        default=None,
        ge=1,
        description="The version org.get or org.list answered: a call that would change a "
        "row at another version answers 409 `PRECONDITION_FAILED`, reason `version`; one "
        "that changes nothing answers the row as it is. Null checks no version.",
    )


class OrgListInput(BaseModel):
    cursor: str = Field(
        default="", max_length=2048, description="`next_cursor` of the previous page."
    )
    limit: int = Field(default=100, ge=1, le=500, description="Rows per page.")
    state: str | None = Field(default=None, max_length=32, description="Only orgs in this state.")
    cell: str | None = Field(default=None, max_length=32, description="Only orgs on this cell.")
    origin: OrgOrigin | None = Field(default=None, description="Only orgs of this origin.")
    unclaimed_before: str = Field(
        default="",
        max_length=64,
        description="Only orgs a create made whose owner claim expired unredeemed before this "
        "time (ISO 8601 with a time zone); empty filters none.",
    )


class OrgListOutput(BaseModel):
    orgs: list[Org] = Field(description="The page, in name order.")
    next_cursor: str = Field(description="Pass as `cursor` for the next page; empty at the end.")
    unregistered: list[str] = Field(
        default_factory=list,
        description="With no router: orgs that hold namespaces and have no directory row, "
        "since such an org serves as its tokens' claim. On the first page with no filter, in "
        "name order, at most 500. `org.create` of one registers it and issues its owner claim.",
    )
