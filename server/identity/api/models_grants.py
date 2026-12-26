"""Per-namespace RBAC grants — wire models.

The auth path consults `loom.namespace_grants` as a fallback when a
JWT's blanket role can't satisfy an op's `required_role`. This module
models the wire ops that manage the grants themselves and the invitations
that lead to one; `ops_grants.py` declares each op and the role it needs.
"""

from __future__ import annotations

from datetime import datetime
from typing import Final, Literal

from pydantic import BaseModel, Field

from server.operations.base import GrantRoleStr
from server.operations.read_projection import ProjectedRow
from server.operations.reply_shape import ReplyChars

GrantStatusStr = Literal["active", "pending"]
# The feeding sources a public grant's dry run lists, at most.
# not a setting: a reply page bound
FEEDING_SOURCES_MAX: Final = 200


class GrantsCreateInput(BaseModel):
    org: str
    namespace: str
    # A login handle, an email (it admits an account once that email is verified: an SSO
    # account's or a linked one's), or a service-account `sub` claim.
    subject: str
    # `viewer`, `writer` or `admin`; a code namespace takes only `viewer` (reader) and
    # `admin` (maintainer).
    role: GrantRoleStr
    # Ignored under auth: the server stamps the authenticated caller. Honoured
    # only with auth off (dev), where no caller exists.
    granted_by: str = "admin"
    # The table replaces on (org, namespace, subject), so a
    # create below the subject's current active role would lower it silently.
    # Default refuses that with 409 GRANT_WOULD_DOWNGRADE; `replace=true` is
    # the explicit "yes, lower it". Same-role re-creates and upgrades never
    # need it.
    replace: bool = False
    # For the subject `public`: answer what the grant would open (`preview`) and grant
    # nothing. A grant to `public` sent without `preview_sha256` answers the same. Any
    # other subject refuses it, 422 `nothing_to_preview`.
    dry_run: bool = False
    # For the subject `public`: the `preview.preview_sha256` of the caller's own dry run
    # within the last 24 hours, which grants once the collection's grants, label settings
    # and lapsing removals are still what that dry run saw. Any other subject refuses it,
    # 422 `nothing_to_preview`.
    preview_sha256: str = Field(default="", max_length=64)


class WithheldTarget(BaseModel):
    # A place whose rows were written from a namespace the change narrows.
    namespace: str = Field(max_length=256)
    # The rows there that only readers of that namespace would still be served, as the
    # removal summary estimates them as of each entry's last count: head rows, each with
    # its chunks, embeddings and fields, over the place and its derived shadow, which can
    # count shadow rows the caller cannot read.
    rows: int = Field(ge=0)
    # False while one of the place's entries has not been counted yet: `rows` is then a
    # lower bound.
    counted: bool = True
    # `rows` by the rule each removal rested on (`everyone`, `public`, `org_readable`,
    # `default_label`).
    by_rule: dict[str, int] = Field(default_factory=dict)


class FeedingSource(BaseModel):
    """A document source that writes into the collection."""

    name: str = Field(max_length=256)
    # The source's kind, as `knowledge.source.list` names it.
    kind: str = Field(max_length=64)
    # How its last sync pass ended, as `knowledge.source.list` shows it to every reader of
    # the collection; '' when it never ran or its state is its owner's alone.
    sync_status: str = Field(max_length=64)
    # When that pass finished (UTC); None when none did.
    last_synced_at: datetime | None = None


class PublicGrantOpened(BaseModel):
    """What a grant of a collection to `public` opens, as any reader of it may be told.

    The collection's own documents and the sources that write into it: what the dry run's
    record and the op's audit row keep, which every reader of the collection reads, on any
    build. A document carries no read scope, so no count here rests on the caller's. None
    names a place outside the collection; a reader that holds fewer removal entries than
    the caller is told how many more documents the caller reads there, as a lapse preview
    tells a reader of a place the rows its removal entries hold, unread ones included."""

    # The collection's own current documents, whoever wrote them: a document's end user
    # records who wrote it and narrows no read.
    items_readable: int = Field(ge=0)
    # The sources that write into it, by name, at most 200.
    feeding_sources: list[FeedingSource] = Field(
        default_factory=list, max_length=FEEDING_SOURCES_MAX
    )
    # True when `feeding_sources` was cut at 200.
    feeding_sources_truncated: bool = False


class PublicGrantCounts(PublicGrantOpened):
    """What a grant of a collection to `public` opens, and what stays withheld from it.

    Each count is taken over what the caller reads. The rows it opens are counted inside
    the caller's read scope, and what stays withheld names places, and counts sets, that
    the caller's reach decides, so these are answered to the caller alone and never
    stored."""

    # Its own live memory rows inside the caller's read scope, and its active records. A
    # row of its derived shadow is not counted here: `shadow_rows_withheld` counts those
    # that stay withheld.
    rows_readable: int = Field(ge=0)
    # Each place the caller reads whose rows the grant's lapsing removals withhold from
    # readers outside the collection, with their estimated count by removal rule.
    lapsed_withheld: list[WithheldTarget] = Field(default_factory=list)
    # True when `lapsed_withheld` was cut at its first 200 places.
    lapsed_withheld_truncated: bool = False
    # Rows of the collection's derived shadow the caller reads that stay withheld from
    # `public`: each was written from a namespace the public does not reach. A lower bound
    # for a shadow of more than 50,000 label sets, past which the rest are not counted.
    shadow_rows_withheld: int = Field(ge=0)


class PublicGrantPreview(PublicGrantCounts):
    # Send it back as `preview_sha256` to grant.
    preview_sha256: str


class GrantsCreateOutput(BaseModel):
    org: str
    namespace: str
    # The subject as the request spelled it (the row is stored under the login handle
    # of the account whose verified email it is, else as spelled); `public` for a grant
    # to the public, however spelled.
    subject: str
    # The role now active for the subject, or on a dry run the role it would get.
    role: GrantRoleStr
    # False for a dry run's answer: nothing was granted.
    granted: bool = True
    # When the grant row was written (UTC); None on a dry run.
    granted_at: datetime | None = None
    # A dry run of a grant to `public`: what it would open, and its hash.
    preview: PublicGrantPreview | None = None
    # A confirmed grant to `public`: what the dry run it confirmed counted as opened, as
    # its record keeps it.
    previewed: PublicGrantOpened | None = None
    # A confirmed grant to `public`: the counts taken again as it was granted.
    applied: PublicGrantCounts | None = None


class GrantsListInput(ReplyChars):
    org: str
    namespace: str
    # Rows per page, one per person, newest grant first; 1 to 500.
    limit: int = Field(default=100, ge=1, le=500)
    # Resume after the previous page on the same namespace; unset for the first page.
    cursor: str | None = None
    # The output fields the caller reads (a whitelist
    # resolved against the row model; an unknown name is a 422); unset, every
    # field. Every list operation is projectable.
    fields: list[str] | None = Field(default=None, fail_fast=True)


class _GrantEntry(ProjectedRow):
    subject: str
    role: GrantRoleStr
    status: GrantStatusStr = "active"
    # When the user has requested elevation (writer/admin) on a gated
    # namespace, `pending_role` carries what they're queued for. Their
    # base `role` (typically viewer) is what they can do TODAY. UI
    # renders both: "alice (viewer · requesting writer)".
    pending_role: GrantRoleStr | None = None
    pending_since: datetime | None = None
    granted_at: datetime
    granted_by: str
    # The person's other spellings whose rows folded onto
    # this one (a login handle's verified email, or the reverse).
    also: list[str] = Field(default_factory=list)


class GrantsListOutput(BaseModel):
    # Live grants on the namespace, active and pending (revoked ones excluded), newest
    # first; one row per person, their other spellings in `also`.
    rows: list[_GrantEntry]
    # Pass as `cursor` for the next page; None when this page is the last.
    next_cursor: str | None = None
    # True when more people follow this page (`next_cursor` is set).
    truncated: bool = False


class GrantsPendingForMeInput(ReplyChars):
    org: str
    # At most this many requests, newest first; 1 to 2,000.
    limit: int = Field(default=500, ge=1, le=2000)


class _PendingForMeEntry(BaseModel):
    namespace: str
    kind: str = "memory"
    subject: str
    current_role: GrantRoleStr
    requested_role: GrantRoleStr
    pending_since: datetime | None = None
    # False when the namespace has no admin, so the request waits on the org's admins.
    has_admin: bool = True


class GrantsPendingForMeOutput(BaseModel):
    """The approvals a caller can act on, org-wide, in one call.

    The newest pending requests, up to `limit`, in the namespaces they administer and,
    for an org admin, in the namespaces nobody administers that the gate admits them to
    as an admin."""

    # Pending join or elevation requests the caller can decide, newest first; empty for an
    # anonymous caller.
    rows: list[_PendingForMeEntry]


class GrantsRevokeInput(BaseModel):
    org: str
    namespace: str
    # Whose grant to revoke: a login handle, an email or a service-account `sub`; the
    # person's row under each verified spelling goes, and a pending request is rejected.
    # An address no verified account holds that never held a row here takes the rows of
    # the unverified accounts naming it.
    subject: str
    # Report the rows the revoke would hide from readers outside the namespace's remaining
    # grants, per place the caller reads, and change nothing. Refused wherever the revoke
    # would be.
    dry_run: bool = False


class GrantsRevokeOutput(BaseModel):
    # True when any of the subject's grant rows was found and revoked; false when it had none.
    revoked: bool
    # When the revoke was written (UTC); None when nothing was revoked.
    revoked_at: datetime | None = None
    # True for a dry run's answer: nothing was revoked.
    dry_run: bool = False
    # A dry run of a revoke of `everyone` or `public`: each place the caller reads whose
    # rows would be withheld, with their estimated count; empty for another subject.
    withheld: list[WithheldTarget] = Field(default_factory=list)
    # True when `withheld` was cut at its first 200 places.
    withheld_truncated: bool = False


class GrantsApproveInput(BaseModel):
    """Approve (or reject) a pending grant request.

    A pending grant arrives from a self-join the namespace takes but does not grant at
    once (`server.identity.domain.join_policy`): a writer or admin join above the role
    the caller holds, and a viewer join where the rule resolves to approval (`approval`,
    or `inherit` on a private row or with `requires_approval=true`) or on a restricted
    row. An admin grants the role asked for with `decision="approve"`; `decision="reject"`
    drops the request, removing the row of a requester with no base access (as
    grants.revoke does) and keeping a member's role.
    """

    org: str
    namespace: str
    # Whose pending request to decide: an email or a service-account `sub` claim.
    subject: str
    # `approve` makes the requested (or overriding) role active; `reject` drops the request,
    # keeping any base role, or removes the row when the subject had no base access.
    decision: Literal["approve", "reject"] = "approve"
    # Approve with a different role than was asked for
    # (a maintainer request answered as reader). None = as asked.
    role: GrantRoleStr | None = None


class GrantsApproveOutput(BaseModel):
    # The subject as the request spelled it.
    subject: str
    namespace: str
    # The decision applied (echoes the request).
    decision: Literal["approve", "reject"]
    # The role approved (for `reject`, the role the request would have had); None when
    # no grant row existed for the subject.
    role: GrantRoleStr | None = None
    # When the decision was written (UTC).
    decided_at: datetime


class GrantsShareAgentInput(BaseModel):
    org: str
    # The calling agent's own namespace, the only one it may share.
    namespace: str
    # The agent of the same trust to share it with, as its control plane names it.
    # Not `agent`: clients fill that identity field from the caller.
    grantee: str
    # What that agent may do there: `viewer` reads, `writer` also writes.
    role: Literal["viewer", "writer"] = "viewer"


class GrantsShareAgentOutput(BaseModel):
    namespace: str
    # The subject the grant is stored under, `sa:<trust>:<agent>`.
    subject: str
    # The role now active for that agent.
    role: Literal["viewer", "writer"]
    # When the grant row was written (UTC).
    granted_at: datetime


class GrantsUnshareAgentInput(BaseModel):
    org: str
    # The calling agent's own namespace.
    namespace: str
    # The agent of the same trust whose grant there to revoke.
    grantee: str


class GrantsUnshareAgentOutput(BaseModel):
    # True when the agent held a grant and it was revoked.
    revoked: bool
    # When the revoke was written (UTC); None when nothing was revoked.
    revoked_at: datetime | None = None


class GrantsInviteInput(BaseModel):
    """Give a person a role on a namespace by login handle or email."""

    org: str
    namespace: str
    # The person to give `role`: a handle that owns an active namespace or holds a live grant,
    # or a verified email, is granted; any other email gets a link, or a grant under single
    # sign-on only; with no token, anyone else is granted as typed.
    to: str = Field(min_length=1, max_length=320)
    # `viewer`, `writer` or `admin`; a code namespace takes only `viewer` and `admin`.
    role: GrantRoleStr


class GrantsInviteOutput(BaseModel):
    # "granted": the grant is written under `subject`; "invited": no account holds the
    # email, and `link_path` opens the invitation.
    outcome: Literal["granted", "invited"]
    # The role given, as asked.
    role: GrantRoleStr
    # On "granted", the subject the grant is written under: the person's handle as stored
    # (a namespace's owner, or a grant's), or, when none holds it and sign-in is single sign-on
    # only or the request has no token, `to` as typed.
    subject: str = ""
    # On "invited": the invitation, for grants.cancel_invite.
    invite_id: str = ""
    # On "invited": the dashboard path that accepts it, its secret in the fragment. Returned
    # this once; Loom keeps only the secret's hash.
    link_path: str = Field(default="", repr=False)
    # On "invited": `link_path` on the server's public_base_url; "" when that is unset.
    url: str = Field(default="", repr=False)
    # On "invited": when the link stops working (UTC), `invite_ttl_seconds` after it was made.
    expires_at: datetime | None = None
    # True when the mail server took an email to `to`: the link, on "invited", or a notice
    # of the grant, on "granted" by a verified email. False when no one in the org holds the
    # address, the request has no token, the server sends no mail, a mail limit was reached
    # or the send failed.
    emailed: bool = False


class GrantsListInvitesInput(BaseModel):
    """List a namespace's open invitations."""

    org: str
    namespace: str
    # Links per page, newest first; 1 to 200.
    limit: int = Field(default=200, ge=1, le=200)
    # Resume after the previous page on the same namespace; unset for the first page.
    cursor: str | None = None


class _InviteEntry(BaseModel):
    invite_id: str
    # The address the invitation was made for.
    email: str
    role: GrantRoleStr
    created_by: str
    created_at: datetime
    expires_at: datetime
    # True when its maker does not stand behind the link now, so it admits nobody: their
    # grants no longer make them admin there, their account is disabled, or their subject
    # or tokens as old as the link are revoked. It stays listed until it is cancelled or
    # expires.
    stopped: bool = False


class GrantsListInvitesOutput(BaseModel):
    # The namespace's open links (not accepted, cancelled or expired), newest first.
    rows: list[_InviteEntry]
    # Pass as `cursor` for the next page; None when this page is the last.
    next_cursor: str | None = None
    # True when more open links follow this page (`next_cursor` is set).
    truncated: bool = False


class GrantsCancelInviteInput(BaseModel):
    """Cancel an open invitation, so its link admits nobody."""

    org: str
    namespace: str
    # The invitation, as grants.invite and grants.list_invites return it.
    invite_id: str = Field(min_length=1, max_length=64)


class GrantsCancelInviteOutput(BaseModel):
    # True when an open invitation was cancelled; false when none was open under the id.
    cancelled: bool


class GrantsAcceptInviteInput(BaseModel):
    """Accept an invitation link as the signed-in person."""

    org: str
    # The namespace the link names.
    namespace: str
    # The secret from the link's fragment.
    secret: str = Field(min_length=1, max_length=128, repr=False)


class GrantsAcceptInviteOutput(BaseModel):
    namespace: str
    # The caller's role on the namespace now: the invitation's or a higher one they held;
    # to its accepter opening the link again, the role they hold.
    role: GrantRoleStr
    # The namespace's kind (`memory`, `code`, `collection`, `tracker` or `qa` for a tracker
    # namespace, ...), so a client opens it where it is shown: a repository among
    # repositories, a tracker on its board.
    kind: str
