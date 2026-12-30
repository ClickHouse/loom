"""Per-namespace RBAC grants — wire models.

The auth path consults `loom.namespace_grants` as a fallback when a
JWT's blanket role can't satisfy an op's `required_role`. This module
models the wire ops that manage the grants themselves and the invitations
that lead to one; `ops_grants.py` declares each op and the role it needs.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Final, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from server.core.field_classes import CLASS_PATTERN, MAX_GRANT_CLASSES
from server.identity.domain.grants import kept_expiry, kept_reason
from server.operations.base import LEDGER_HIDDEN, GrantRoleStr
from server.operations.read_projection import ProjectedRow
from server.operations.reply_shape import ReplyResume

if TYPE_CHECKING:
    from server.core.label_scope import Withheld

GrantStatusStr = Literal["active", "pending"]
FieldClassName = Annotated[str, Field(pattern=CLASS_PATTERN, max_length=64)]

# not a setting: the op's wire bound, stated in its input schema, the SDKs and the guide
RESOLVE_MAX_SUBJECTS: Final = 500
# not a setting: the longest reason a grant keeps, stated in grants.create's input schema
GRANT_REASON_MAX: Final = 500
# A grant's expiry and reason as a request sends them: what both stores keep.
GrantExpiry = Annotated[datetime | None, AfterValidator(kept_expiry)]
GrantReason = Annotated[str, Field(max_length=GRANT_REASON_MAX), AfterValidator(kept_reason)]

# The feeding sources a public grant's dry run lists, at most.
# not a setting: a reply page bound
FEEDING_SOURCES_MAX: Final = 200
# The acknowledged sources a grant's renewal lists, at most.
# not a setting: a reply page bound
RENEWALS_MAX: Final = 200

_DRY_RUN = (
    "Grant nothing and answer what the call would do. For a grant to `public`, `preview` "
    "names what it would open. For any other subject, `renewal` lists the sources read "
    "by every reader of the collection whose acknowledged reader count the grant would "
    "exceed, and its preview_sha256 renews them with the grant."
)
_PREVIEW = (
    "The preview_sha256 of the caller's own dry run. For `public`, within the last 24 "
    "hours, it grants once the collection's grants, label settings and lapsing removals "
    "are still what that dry run saw. For any other subject, it renews the "
    "acknowledgement of each source `renewal` listed at the count the grant leaves, and "
    "grants; a call whose list is not empty is refused without it (409 "
    "acknowledgement_stale) and with another hash (409 preview_changed)."
)


class GrantsCreateInput(BaseModel):
    org: str
    namespace: str
    # A login handle, an email (it admits an account once that email is verified: an SSO
    # account's or a linked one's), a service-account `sub` claim, or `platform:<subject>`
    # for an operator of the deployment: a platform grant, which an org admin gives on its
    # own token, at viewer or writer, on a namespace that is neither restricted nor a
    # collection, with `expires_at` at most 30 days out and a `reason`.
    subject: str
    # `viewer`, `writer` or `admin`; a code namespace takes only `viewer` (reader) and
    # `admin` (maintainer).
    role: GrantRoleStr
    # Ignored under auth: the server stamps the authenticated caller. Honoured
    # only with auth off (dev), where no caller exists.
    granted_by: str = "admin"
    # The table replaces on (org, namespace, subject), so a create below the subject's
    # current active role would lower it silently. Default refuses that with 409
    # GRANT_WOULD_DOWNGRADE; `replace=true` is the explicit "yes, lower it", and writes
    # the expiry and reason as sent. Same-role re-creates and upgrades never need it.
    replace: bool = False
    # The field classes this grant lets its subject read unmasked: contact, customer_id,
    # security_posture or a class the deployment defines. Unset keeps the grant's
    # classes (none for a new grant); [] clears them. A namespace admin reads every class.
    field_classes: list[FieldClassName] | None = Field(
        default=None, max_length=MAX_GRANT_CLASSES, fail_fast=True
    )
    # When the grant ends (UTC, kept to the second), in the future and before 2100; unset,
    # it never ends, or over a live grant keeps that grant's (not with `replace`).
    expires_at: GrantExpiry = None
    # Why the grant is given, shown in grants.list: at most 500 characters, no NUL; empty
    # over a live grant, it keeps that grant's (not with `replace`).
    reason: GrantReason = ""
    dry_run: bool = Field(default=False, description=_DRY_RUN)
    # The audit rows hold a public grant's hash only keyed (`public_previews.keyed`), so
    # the call's ledger row keeps nothing of it, nor of an argument the input does not
    # declare, where it could be sent under another name.
    preview_sha256: Annotated[str, LEDGER_HIDDEN] = Field(
        default="", pattern=r"^([0-9a-f]{64})?$", description=_PREVIEW
    )


class AckRenewal(BaseModel):
    """A source read by every reader of its collection whose acknowledged reader count a
    grant exceeds. A renewal acknowledges the new count, so it names no exposure: a root's
    title is the upstream's content, which a grant answer never carries."""

    namespace: str
    name: str
    # The reader count the acknowledgement holds.
    reader_count: int
    # The reader count with the grant.
    reader_count_after: int


class GrantRenewalPreview(BaseModel):
    """What a grant's dry run would renew: send `preview_sha256` back to renew and grant."""

    renewals: list[AckRenewal] = Field(default_factory=list, max_length=RENEWALS_MAX)
    # True when more sources than the 200 listed need a renewal.
    renewals_truncated: bool = False
    # '' when `renewals` is empty: the call needs none.
    preview_sha256: str = ""


class RenewalAnswer(BaseModel):
    """The renewal fields a grant, an invitation's grant and an approval answer."""

    # A dry run: what the call would renew; None on a write.
    renewal: GrantRenewalPreview | None = None
    # A confirm: the sources it renewed, at most 200.
    renewed: list[AckRenewal] = Field(default_factory=list, max_length=RENEWALS_MAX)
    renewed_truncated: bool = False


class WithheldTarget(BaseModel):
    # A place holding rows written from a namespace whose removal the change lapses (a
    # revoke, a grant to `public`, or a change of `public` in a repository's audience
    # grants).
    namespace: str = Field(max_length=256)
    # The rows there that only readers of such a namespace would still be served, as the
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

    @classmethod
    def of(cls, place: Withheld) -> WithheldTarget:
        """The wire form of a place a lapse preview lists (`namespace_labels.lapse_preview`)."""
        return cls(
            namespace=place.target,
            rows=place.rows,
            counted=place.counted,
            by_rule=dict(place.by_rule),
        )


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

    The collection's own documents that no reader's removal entries narrow, and the
    sources that write into it: what the dry run's record and the op's audit row keep,
    which every reader of the collection reads, on any build. None names a place outside
    the collection, and no count here rests on the caller's read scope or removal entries,
    so a reader learns nothing it does not read."""

    # The collection's own current documents that carry no removal entry, whoever wrote
    # them: every reader of the collection reads each, and so does the public once
    # granted.
    items_without_removals: int = Field(ge=0)
    # The sources that write into it, by name, at most 200.
    feeding_sources: list[FeedingSource] = Field(
        default_factory=list, max_length=FEEDING_SOURCES_MAX
    )
    # True when `feeding_sources` was cut at 200.
    feeding_sources_truncated: bool = False


class PublicGrantCounts(PublicGrantOpened):
    """What a grant of a collection to `public` opens, and what stays withheld from it.

    Each count is taken over what the caller reads. The documents it opens are counted
    under the caller's removal entries and the rows inside its read scope, and what stays
    withheld names places, and counts sets, that the caller's reach decides, so these are
    answered to the caller alone and never stored."""

    # The collection's own current documents the caller reads, whoever wrote them: a
    # document's end user records who wrote it and narrows no read, while a removal entry
    # the caller does not hold does.
    items_readable: int = Field(ge=0)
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
    # `public`: each was written from a namespace the public does not reach, or derived
    # from mirrored documents, which a read for an audience never admits. A lower bound for
    # a shadow of more than 50,000 label sets, past which the rest are not counted.
    shadow_rows_withheld: int = Field(ge=0)


class PublicGrantPreview(PublicGrantCounts):
    # Send it back as `preview_sha256` to grant.
    preview_sha256: str


class GrantsCreateOutput(RenewalAnswer):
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
    # The field classes the grant now lists.
    field_classes: list[str] = Field(default_factory=list)
    # When the grant ends (UTC), as written; None when it never ends.
    expires_at: datetime | None = None
    # A dry run of a grant to `public`: what it would open, and its hash.
    preview: PublicGrantPreview | None = None
    # A confirmed grant to `public`: what the dry run it confirmed counted as opened, as
    # its record keeps it.
    previewed: PublicGrantOpened | None = None
    # A confirmed grant to `public`: the counts taken again as it was granted.
    applied: PublicGrantCounts | None = None


class GrantsListInput(ReplyResume):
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
    # When the grant ends (UTC); None when it never ends.
    expires_at: datetime | None = None
    # Why the grant was given; "" when the granter gave none.
    reason: str = ""
    # The person's other spellings whose rows folded onto
    # this one (a login handle's verified email, or the reverse).
    also: list[str] = Field(default_factory=list)
    # The field classes the person's active grants list; an admin reads every class.
    field_classes: list[str] = Field(default_factory=list)


class GrantsListOutput(BaseModel):
    # Live grants on the namespace, active and pending (revoked and expired ones excluded),
    # newest first; one row per person, their other spellings in `also`.
    rows: list[_GrantEntry]
    # Pass as `cursor` for the next page; None when this page is the last.
    next_cursor: str | None = None
    # True when more people follow this page (`next_cursor` is set).
    truncated: bool = False
    # Every field class this deployment defines, which a grant may list.
    defined_field_classes: list[str] = Field(default_factory=list)


class GrantsResolveInput(BaseModel):
    """For each spelling of a person, the live grant on the namespace it folds onto."""

    # The spellings are people's addresses: an input error repeats none of them.
    model_config = ConfigDict(hide_input_in_errors=True)

    org: str
    namespace: str
    # The people to look up, each a login handle, an email or a service-account `sub`; 1 to
    # 500, each answered in the order sent. The audit row keeps each only as a keyed hash,
    # and the ledger row nothing of them.
    subjects: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=320)]], LEDGER_HIDDEN
    ] = Field(min_length=1, max_length=RESOLVE_MAX_SUBJECTS)


class _ResolvedGrant(BaseModel):
    # The spelling as the request sent it.
    asked: str
    # The person's live grant row on the namespace that covers the spelling, named as
    # grants.list names the person; None when no live row there that the gate reads covers
    # it (a row stored under an address beyond ASCII that only a verified alias ties admits
    # nobody).
    subject: str | None = None
    # The person's highest active role there, or the role a pending request asks for.
    role: GrantRoleStr | None = None
    # `active`, or `pending` while the person holds only a request.
    status: GrantStatusStr | None = None
    # When the person's newest grant row there that the gate reads was written (UTC).
    granted_at: datetime | None = None
    # Who wrote that row.
    granted_by: str | None = None


class GrantsResolveOutput(BaseModel):
    # One entry per spelling sent, in the order sent, a repeat answered each time it is sent.
    rows: list[_ResolvedGrant]


class GrantsPendingForMeInput(ReplyResume):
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
    # List the places the revoke would hide rows in, with their estimated rows, and change
    # nothing; default false.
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
    dry_run: bool = Field(default=False, description="Decide nothing. " + _DRY_RUN)
    preview_sha256: str = Field(
        default="",
        pattern=r"^([0-9a-f]{64})?$",
        description="With `approve`: " + _PREVIEW[0].lower() + _PREVIEW[1:],
    )


class GrantsApproveOutput(RenewalAnswer):
    # The subject as the request spelled it.
    subject: str
    namespace: str
    # The decision applied (echoes the request).
    decision: Literal["approve", "reject"]
    # The role approved (for `reject`, the role the request would have had); None when
    # no grant row existed for the subject.
    role: GrantRoleStr | None = None
    # When the decision was written (UTC); on a dry run, now.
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
    # When a grant made at once ends (UTC, kept to the second), as grants.create takes it;
    # an invitation link carries none, so an email that would get one is refused (422).
    expires_at: GrantExpiry = None
    # Why a grant made at once is given, as grants.create takes it; refused with a link.
    reason: GrantReason = ""
    dry_run: bool = Field(default=False, description="Invite and email nothing. " + _DRY_RUN)
    preview_sha256: str = Field(
        default="",
        pattern=r"^([0-9a-f]{64})?$",
        description="For a grant made at once: " + _PREVIEW[0].lower() + _PREVIEW[1:],
    )


class GrantsInviteOutput(RenewalAnswer):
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
    # On "invited": when the link stops working (UTC), `invite_ttl_seconds` after it was
    # made; on "granted", when the grant ends, None when it never ends.
    expires_at: datetime | None = None
    # True when the mail server took an email to `to`: the link, on "invited", or a notice
    # of the grant, on "granted" by a verified email. False when the request has no token,
    # the server sends no mail, the link signs nobody up (`signs_up`) and no account of the
    # org signs in with the address, a mail limit was reached or the send failed.
    emailed: bool = False
    # On "invited": whether someone with no account can sign up through the link, as its
    # maker and the settings stand now: the maker is an org admin of the org, or self-signup
    # makes accounts there. Otherwise only an account accepts it. A dry run leaves it False,
    # as it leaves the link's other fields empty.
    signs_up: bool = False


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
