"""Handlers of the `org.*` operations: a platform admin's org administration, and an org
admin's deletion of its own org. The first cell of a router serves them from the router's
org directory with its own router credential (docs/architecture/cells.md, "The org
directory"), and an org's own cell serves `org.get`, `add_org_admin`, `remove_org_admin` and
its org admin's `org.delete` for it; with the router unreachable they answer 503 and the
cell keeps serving from its loom.orgs. With no router under the ClickHouse
authority, the ClickHouse-only default, every process serves them from the deployment's own
directory in ClickHouse (`server.auth.local_orgs`). A Postgres deployment with no router has no
directory: every org op answers 503 `ORG_REGISTRY_UNAVAILABLE`.

A create or a reissue that names an `owner_email` binds the owner claim to it and mails it
there. Its answer carries no claim, so the operator never holds it, only `emailed`, whether
the mail server took it. A create keeps the address as the org's owner address
(docs/architecture/cells.md, "Owner claims")."""

from __future__ import annotations

import contextlib
import hashlib
import secrets
from datetime import datetime
from typing import Any

from server.auth import authz, local_orgs, org_claims
from server.auth.context import current_auth, current_caller
from server.auth.self_signup import valid_signup_email
from server.core import cell, org_admins, org_names
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    NotFoundError,
    OrgRegistryRequiredError,
    OrgRegistryUnavailableError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.core.principals import subject_in
from server.erasure.app import org_delete
from server.identity.api.models_org import (
    Org,
    OrgClaimed,
    OrgCreateInput,
    OrgDeleted,
    OrgDeleteInput,
    OrgGetInput,
    OrgLegalHold,
    OrgListInput,
    OrgListOutput,
    OrgUpdateInput,
    OrgWithDeletion,
)
from server.identity.app import invites, mail, org_admin_changes
from server.identity.app.org_admin import one_org
from server.identity.app.org_deletion_receipt import RECEIPT_PATH
from server.identity.store import org_replica
from server.knowledge.app import legal_holds
from server.memory.app.provenance import writer_actor
from server.observability import audit
from server.observability.budget_shape import note_budget_shape
from server.settings import settings


def _admin(*, any_cell: bool = False) -> str:
    """The calling platform admin's actor: a token that wields `platform_admin`; refused for
    anyone else, with auth off, and on a cell that is not a router's first (unless
    `any_cell`: `add_org_admin` and `remove_org_admin`, which the org's own cell serves) or a
    Postgres deployment with no router (503, retryable while this cell has not read its
    cell state)."""
    authz.require_platform_admin(
        "the org ops need a token that wields platform_admin, on a server with auth on"
    )
    if org_admins.local():
        return writer_actor()
    if not settings.cell:
        raise OrgRegistryUnavailableError(
            "this deployment has no org directory: under LOOM_STORAGE_AUTHORITY=postgres the "
            "org ops run on the first cell of a router (LOOM_CELL set); a single-cell router "
            "is enough"
        )
    first = cell.is_first()
    if first is None:
        raise BackendUnavailableError(
            "this cell has not yet read whether it is the first cell, which serves the "
            "org ops: retry"
        )
    if not first and not any_cell:
        raise _not_first()
    return writer_actor()


def _not_first() -> OrgRegistryUnavailableError:
    return OrgRegistryUnavailableError(
        f"cell {settings.cell!r} is not the first cell, which serves the org ops"
    )


def _fields(row: dict[str, Any]) -> dict[str, Any]:
    """A directory row's `Org` fields. A router of the build before suspension answers no
    `suspended_at`."""
    return {"name": row["org"], **{k: row[k] for k in Org.model_fields if k in row}}


def _at_host(row: dict[str, Any], path: str) -> str:
    """`path` at the org's cell's host, which a router's row answers, else from
    LOOM_PUBLIC_BASE_URL, never a Host; a path alone where none is set."""
    if row.get("host"):
        return f"https://{row['host']}{path}"
    return f"{settings.public_base_url.strip().rstrip('/')}{path}"


def claim_url(row: dict[str, Any]) -> str:
    """Where the org's owner claims it."""
    return _at_host(row, org_claims.CLAIM_PATH)


def receipt_url(row: dict[str, Any]) -> str:
    """Where the org's deletion receipt is opened."""
    return _at_host(row, RECEIPT_PATH)


def _with_claim(row: dict[str, Any], claim: str, *, emailed: bool = False) -> OrgClaimed:
    return OrgClaimed(**_fields(row), owner_claim=claim, claim_url=claim_url(row), emailed=emailed)


def _owner_email(given: str) -> str:
    """`given` trimmed and lowercased, once it is one plain address and this server sends
    mail; '' for none. Checked before anything is written."""
    email = given.strip().lower()
    if not email:
        return ""
    if not valid_signup_email(email):
        raise ValidationError("owner_email is one plain email address")
    if not mail.can_send():
        raise PreconditionFailedError(
            "this server sends no mail (smtp_url, mail_from and public_base_url), so it "
            "cannot mail the owner claim: leave owner_email out and hand the answered claim "
            "to the owner yourself",
            reason="no_mail",
        )
    return email


async def _mail(row: dict[str, Any], claim: str, email: str) -> bool:
    """Whether the mail server took `claim`'s mail to `email`."""
    note_budget_shape("mail")  # a mail server's round trip, priced apart from the op's
    return await mail.send_owner_claim(
        email,
        org=row["org"],
        claim=claim,
        url=claim_url(row),
        expires_at=datetime.fromisoformat(row["owner_claim_expires_at"]),
    )


async def handle_create(inp: OrgCreateInput) -> OrgClaimed:
    """Create an active org with a one-time owner claim, under a router on the open cell
    with the most room. The same name, display name and owner address answer the org created
    before, at any age, with the same claim while it is unredeemed and unexpired; anything
    else that holds the name answers 409 `ORG_EXISTS`. With `owner_email` the claim is never
    answered: it is mailed there, and a replay mails it again. With no router, an org
    already in use that has no row gets one. The placement rule is
    docs/architecture/cells.md, "Where new orgs go"."""
    actor = _admin()
    shown = inp.display_name or inp.name
    reason = org_names.chosen_refusal(inp.name, frozenset())
    if reason := reason or org_names.display_name_refusal(shown):
        raise ValidationError(reason)
    email = _owner_email(inp.owner_email)
    row, claim = await org_claims.create(inp.name, shown, "admin", actor, email=email)
    if not email:
        return _with_claim(row, claim)
    # A resent create whose claim is spent or expired has none to mail; one resent after a
    # mail not taken is a replay and mails the same claim again.
    if claim and not await _mail(row, claim, email):
        raise BackendUnavailableError(
            "the mail server did not take the owner claim's mail: resend the create",
            operation="mail",
            reason="claim_not_mailed",
        )
    return _with_claim(row, "", emailed=bool(claim))


async def handle_get(inp: OrgGetInput) -> OrgWithDeletion:
    """The org's row with its deletion's receipt. The first cell serves it for any org, and
    the org's own cell for it, which holds the deletion's record: the first cell answers
    only the schedule of a deletion on another cell. Another cell refuses it as for any
    org op, since the router reads an org placed elsewhere to it as missing."""
    _admin(any_cell=True)
    try:
        row = await org_claims.directory_row(inp.name)
    except NotFoundError:
        if org_admins.local() or cell.is_first():
            raise
        raise _not_first() from None
    return OrgWithDeletion(**_fields(row), deletion=await org_delete.receipt(row))


async def handle_update(inp: OrgUpdateInput) -> OrgClaimed:
    """At its version: rename an org's display name, reissue its owner claim, make an
    account of the org an org admin, revoke an org admin, ending its org admin tokens in the
    org, or suspend or reactivate the org. A reactivation cancels a scheduled deletion, and
    suspending an active org leaves none. One change a call."""
    admin_change = bool(inp.add_org_admin or inp.remove_org_admin)
    actor = _admin(any_cell=admin_change)
    changes = [
        inp.display_name is not None,
        inp.reissue_owner_claim,
        bool(inp.add_org_admin),
        bool(inp.remove_org_admin),
        inp.state is not None,
    ]
    if sum(changes) != 1:
        raise ValidationError(
            "an update makes one change: display_name, reissue_owner_claim, add_org_admin, "
            "remove_org_admin or state"
        )
    if inp.owner_email.strip() and not inp.reissue_owner_claim:
        raise ValidationError("owner_email goes with reissue_owner_claim")
    if inp.state is not None:
        _, token_org = current_caller()
        if inp.state == "suspended" and token_org == inp.name:
            raise ValidationError(
                f"this token acts in org {quoted_name(inp.name)}, so it could not reactivate it: "
                "suspend it with a token of another org"
            )
        changed = await org_claims.update_row(inp.name, inp.version, actor, state=inp.state)
        return _with_claim(changed, "")
    if admin_change:
        row = await org_admin_changes.org_here(inp.name)
        if row["version"] != inp.version:
            raise PreconditionFailedError(
                f"org {quoted_name(inp.name)} is at version {row['version']}, not {inp.version}: "
                "read it again",
                reason="version",
            )
        if inp.add_org_admin:
            await _refuse_unless_open(inp.name)
            await org_admin_changes.add(inp.name, inp.add_org_admin, actor)
        else:
            # Never the last row: emptied of admins, the org would open to the steps above.
            await org_admin_changes.remove(inp.name, inp.remove_org_admin, actor, keep_one=True)
        return _with_claim(row, "")
    if inp.reissue_owner_claim:
        email = _owner_email(inp.owner_email)
        row, claim = await org_claims.reissue(inp.name, inp.version, actor, email=email)
        if not email:
            return _with_claim(row, claim)
        # A resend would name the version this moved, so a mail not taken is answered with
        # the new version rather than raised.
        return _with_claim(row, "", emailed=await _mail(row, claim, email))
    shown = inp.display_name or ""
    if reason := org_names.display_name_refusal(shown):
        raise ValidationError(reason)
    answer = await org_claims.update_row(inp.name, inp.version, actor, display_name=shown)
    return _with_claim(answer, "")


async def _refuse_unless_open(org: str) -> None:
    """Refuse a platform admin's org admin in an org that is not open to the caller
    (`org_claims.open_to`): making oneself org admin is a path to content. The caller's rows
    and grants are read under who it is in the org (`principals.subject_in`), so a token of
    another org passes none off as its own that a member of the same handle holds. Such an
    org gets its first admin from the host (`loom org admin add`)."""
    auth = current_auth()
    subject = subject_in(auth, org) if auth is not None else ""
    if not await org_claims.open_to(org, subject):
        raise PreconditionFailedError(
            f"org {quoted_name(org)} has an admin, or holds rows or grants of others: its "
            "org admins add one (org.admin.add), or the host does (`loom org admin add`)",
            reason="org_not_open",
        )


def audit_subject(inp: OrgCreateInput | OrgUpdateInput, response: Any) -> dict[str, Any]:
    """The input's audit subject, with whether it named an owner address in place of the
    address: `loom.audit_log` outlives the org's erasure, whose tombstone keeps none."""
    subject = audit.input_subject(inp)
    subject["owner_email"] = bool(inp.owner_email.strip())
    return subject


# not a setting: the operator's window to cancel an org admin's deletion, whatever
# LOOM_ORG_DELETE_GRACE_DAYS says; a stolen sign-in must not lose the org at once.
ORG_ADMIN_GRACE_FLOOR_DAYS = 1


async def _deleter(inp: OrgDeleteInput) -> tuple[str, dict[str, Any], int]:
    """The caller's actor, the org's row and the grace in days, where the caller may delete
    org `inp.name`: a platform admin where the org ops are served, or the org's own org
    admin (`authz.org_reach`), which is refused `immediate` and gets at least
    ORG_ADMIN_GRACE_FLOOR_DAYS of grace. A token that is both, in the org, is its org
    admin."""
    auth = current_auth()
    grace_days = settings.org_delete_grace_days
    own = auth is not None and authz.org_reach(auth, inp.name)
    if authz.is_platform_admin(auth) and not own:
        actor = _admin()
        if current_caller()[1] == inp.name:
            raise ValidationError(
                f"this token acts in org {quoted_name(inp.name)}, so it could not cancel the "
                "deletion: delete it with a token of another org"
            )
        return actor, await org_claims.directory_row(inp.name), grace_days
    one_org(inp.name)
    if not settings.auth_actually_required() or auth is None:
        raise AuthInsufficientError("deleting an org needs a server with sign-in on")
    if not own:
        raise AuthInsufficientError(
            f"deleting org {quoted_name(inp.name)} needs a platform admin, or an org admin "
            "of it signed in itself"
        )
    if inp.immediate:
        raise ValidationError(
            "immediate is a platform admin's alone, on a token of another org: a delete from "
            "the org's own org admin takes the grace, in which the operator can cancel it"
        )
    if not org_admins.kept():
        raise OrgRegistryUnavailableError(
            "this deployment has no org directory: under LOOM_STORAGE_AUTHORITY=postgres it "
            "is kept by a router (LOOM_CELL set)"
        )
    row = await org_admin_changes.org_here(inp.name, asked="the deletion")
    return writer_actor(), row, max(grace_days, ORG_ADMIN_GRACE_FLOOR_DAYS)


async def _mail_receipt(row: dict[str, Any], receipt: str) -> bool:
    """Whether the receipt went to the caller's own sign-in address too, under the mail
    limits, where this server sends mail. No address is stored for it."""
    auth = current_auth()
    if auth is None or not mail.can_send():
        return False
    to = await invites.admins_to_mail(
        auth.org, invites.mail_maker(auth.org), [auth.subject], what="org deletion receipt mail"
    )
    if not to:
        return False
    return await mail.send_deletion_receipt(
        to[0], org=row["org"], receipt=receipt, url=receipt_url(row)
    )


async def handle_delete(inp: OrgDeleteInput) -> OrgDeleted:
    """Suspend an org and schedule its deletion `LOOM_ORG_DELETE_GRACE_DAYS` out, which
    org.update state=active cancels, or with a platform admin's `immediate` start it now.
    The answer carries a receipt that opens the deletion's progress with no token, and the
    org's active legal holds. A resend answers the deletion under way with no receipt;
    `reissue_receipt` answers a new one in place of the first (docs/architecture/cells.md,
    "Deleting an org")."""
    actor, found, grace_days = await _deleter(inp)
    reason = inp.reason.strip()
    if inp.reissue_receipt and (inp.immediate or reason):
        raise ValidationError(
            "reissue_receipt changes only the receipt: it takes no immediate or reason"
        )
    if inp.immediate and not reason:
        raise ValidationError("an immediate delete states its reason")
    # On a cell a deleted org has no live registry row, which only a required registry
    # refuses.
    if not org_admins.local() and (await org_replica.registry_state()).required_at is None:
        raise OrgRegistryRequiredError(
            f"the org registry of cell {settings.cell!r} is not required yet, so the cell would "
            "serve a deleted org: make it required first"
        )
    holds = None
    if found["cell"] == settings.cell:  # the org's rows are this deployment's
        held = await legal_holds.active_in_org(inp.name)
        holds = [OrgLegalHold(namespace=ns, hold_id=h) for ns, h in held]
    receipt = secrets.token_hex(32)
    digest = hashlib.sha256(receipt.encode()).hexdigest()
    # The directory writes the audit row with the change it makes.
    row = await org_claims.org_directory().delete(
        inp.name,
        actor,
        grace_s=grace_days * 86400,
        immediate=inp.immediate,
        reason=reason,
        receipt_sha256=digest,
        reissue=inp.reissue_receipt,
    )
    if row.get("delete_receipt_sha256") != digest:
        receipt = ""  # a resend, or a start of a scheduled deletion, keeps the first receipt
    emailed = bool(receipt) and await _mail_receipt(row, receipt)
    return OrgDeleted(
        **_fields(row),
        receipt=receipt,
        receipt_url=receipt_url(row),
        emailed=emailed,
        legal_holds=holds,
    )


async def handle_list(inp: OrgListInput) -> OrgListOutput:
    _admin()
    at = None
    if inp.unclaimed_before:
        with contextlib.suppress(ValueError):
            at = datetime.fromisoformat(inp.unclaimed_before)
        if at is None or at.tzinfo is None:
            raise ValidationError("unclaimed_before is an ISO 8601 time with a time zone")
    found = await org_claims.org_directory().list_rows(
        inp.cursor,
        inp.limit,
        state=inp.state,
        on_cell=inp.cell,
        origin=inp.origin,
        unclaimed_before=at,
    )
    rows = [Org(**_fields(r)) for r in found]
    # With a router its backfill registers every org a cell held before the directory.
    first = not (inp.cursor or inp.state or inp.cell or inp.origin or inp.unclaimed_before)
    return OrgListOutput(
        orgs=rows,
        next_cursor=rows[-1].name if len(rows) == inp.limit else "",
        unregistered=await local_orgs.unregistered() if first and org_admins.local() else [],
    )
