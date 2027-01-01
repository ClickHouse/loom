"""Making and removing org admins. A platform admin adds one with `org.update`
(`add_org_admin`) only in an org open to it (`orgs._refuse_unless_open`), and removes one in
any org (`remove_org_admin`); an org admin does both in its own org with `org.admin.add` and
`org.admin.remove`. No removal takes the org's last org admin. An org admin row
(`server.core.org_admins`) puts org_admin in the account's tokens from its next sign-in; a
removal also ends the tokens carrying org_admin in the org that were issued to it before
(docs/architecture/security.md, "Org admins")."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from server.auth import org_claims, revocation, subject_revocation
from server.auth.context import current_auth
from server.core import org_admins
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    OrgRegistryUnavailableError,
    PreconditionFailedError,
)
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.core.shielded import to_its_end
from server.identity.api.models_org_admins import OrgAdminChangeInput, OrgAdminChangeOutput
from server.identity.app.org_admin import one_org, own_authority
from server.identity.store import namespaces as namespaces_repo
from server.memory.app.provenance import writer_actor
from server.observability import audit
from server.settings import settings

log = logging.getLogger(__name__)


async def require_account(org: str, subject: str) -> None:
    """NotFoundError unless `subject` holds an account in `org`: an org admin row on a name
    nobody holds would keep the next sign-up from taking it."""
    if not await namespaces_repo.holds_account(org, subject):
        raise NotFoundError(
            f"{subject!r} holds no account in org {org!r}: make an org admin of someone who "
            "has signed in"
        )


async def add(org: str, subject: str, actor: str) -> bool:
    """Make `subject`, an account of `org`, an org admin of it, again if it was removed, and
    record who did. Whether this call made it one: False for an account that already was,
    which the record says too. A subject with no account is refused (`require_account`)."""
    await require_account(org, subject)
    changed = await org_admins.grant(org, subject)
    await audit.emit(
        "org_admin.granted",
        org=org,
        namespace="-",
        actor=actor,
        subject={"subject": subject, "changed": changed},
    )
    return changed


async def remove(org: str, subject: str, actor: str, *, keep_one: bool) -> bool:
    """Revoke `subject`'s org admin row of `org`, end the tokens carrying org_admin in it
    that were issued to the subject before, then record who did. Whether this call revoked
    the row: False when an earlier call had, which the record says too, and the tokens end
    again. A revoke that raised may have landed: its tokens end and no record is written,
    the retry writes it. `keep_one`: refuse removing the org's last org admin, which revokes
    nothing, nor does a lease refused before any read or write.

    The three run to their end though the request is cancelled part way, so no revocation
    is left without its cutoff; the cancellation is raised once they ended."""
    try:
        return await to_its_end(
            _removal(org, subject, actor, keep_one=keep_one), name="org-admin-remove"
        )
    except asyncio.CancelledError as e:
        if isinstance(e.__cause__, Exception):  # the cancelled caller never hears of it
            log.warning(
                "org admin removal of %s in org %s ended with an error after its request "
                "was cancelled; its tokens may be in force until the removal is sent again",
                log_value(subject),
                log_value(org),
                exc_info=e.__cause__,
            )
        raise


async def _removal(org: str, subject: str, actor: str, *, keep_one: bool) -> bool:
    try:
        revoked = await org_admins.revoke(org, subject, keep_one=keep_one)
    except (PreconditionFailedError, org_admins.LeaseRefused):
        raise
    except Exception:
        # The revoke may have landed though it raised, so its tokens end anyway; a row still
        # live gives org_admin back at the next sign-in. The retry revokes it.
        await end_tokens(org, subject, actor)
        raise
    if revoked is None:
        raise NotFoundError(f"{subject!r} is not an org admin of org {org!r}")
    try:
        # The cutoff comes first: the record waits on the audit store, and the revoked
        # account's tokens stay in force until the cutoff is written.
        await end_tokens(org, subject, actor)
    finally:
        # Recorded also when ending the tokens raised: the row is revoked either way.
        await audit.emit(
            "org_admin.revoked",
            org=org,
            namespace="-",
            actor=actor,
            subject={"subject": subject, "changed": revoked},
        )
    return revoked


async def end_tokens(org: str, subject: str, actor: str) -> None:
    """Write the cutoff that ends the tokens carrying org_admin in `org` that were issued to
    `subject` so far. Sign-in writes org_admin into the token, which keeps it until it
    expires. One subject name in another org is another account.

    Taken from the clock once the revoke returned, when every later read sees it: a token
    whose role was read before that was issued before it (`login.roles_at_issue`). The
    stored revocation time is earlier than that on both stores."""
    cutoff, _ = await revocation.record_cutoff(
        revocation.org_admin_key(org, subject),
        issued_before=revocation.from_now_on(),
        reason="org admin removed",
        revoked_by=actor,
    )
    await subject_revocation.audit_revocation(
        cutoff, token_id=subject, kind="org_admin", by=actor, org=org
    )


async def org_here(org: str, *, asked: str = "the change") -> dict[str, Any]:
    """Org `org`'s directory row, refused unless this cell holds the org's admins: its own
    cell, or with no router the deployment. The refusal says where to send what was
    `asked`."""
    row = await org_claims.directory_row(org)
    if row["cell"] != settings.cell:
        at = f" at {row['host']}" if row.get("host") else ""
        raise PreconditionFailedError(
            f"org {quoted_name(org)} is placed on cell {row['cell']!r}, which holds its org "
            f"admins: send {asked} to that cell{at}",
            reason="cell",
        )
    return row


def _changer(org: str) -> str:
    """The caller's actor, where it may change the org admins of `org` (`own_authority`): an
    org admin of `org` itself on a token its principal uses itself, never a platform admin,
    one of another org, a `*` token, a scoped or delegated token, or a third-party client's
    session. Refused with auth off, and on a Postgres deployment with no router, which keeps
    no org admins. Asked before `org_here`, so a refused caller learns nothing of where the
    org is placed."""
    one_org(org)
    auth = current_auth()
    if not settings.auth_actually_required() or auth is None:
        raise AuthInsufficientError("org admins need a server with sign-in on")
    own_authority(org)
    if not org_admins.kept():
        raise OrgRegistryUnavailableError(
            "this deployment keeps no org admins: under LOOM_STORAGE_AUTHORITY=postgres they "
            "are kept on a cell of a router (LOOM_CELL set)"
        )
    return writer_actor()


async def handle_add(input: OrgAdminChangeInput) -> OrgAdminChangeOutput:
    """Make an account of the org an org admin: it administers every standard namespace of
    the org and its org-wide settings from its next sign-in."""
    actor = _changer(input.org)
    await org_here(input.org)
    changed = await add(input.org, input.subject, actor)
    return OrgAdminChangeOutput(
        org=input.org, subject=input.subject, is_org_admin=True, changed=changed
    )


async def handle_remove(input: OrgAdminChangeInput) -> OrgAdminChangeOutput:
    """Remove an org admin of the org, ending its tokens that carry the role; the org's last
    org admin is refused (409 `PRECONDITION_FAILED`, `reason: "last_org_admin"`)."""
    actor = _changer(input.org)
    await org_here(input.org)
    changed = await remove(input.org, input.subject, actor, keep_one=True)
    return OrgAdminChangeOutput(
        org=input.org, subject=input.subject, is_org_admin=False, changed=changed
    )


def audit_subject(input: OrgAdminChangeInput, response: Any) -> dict[str, Any]:
    """What the audit row of org.admin.add and of org.admin.remove records: the org and the
    account as the call named them, which an add found holding an account and a removal
    holding an org admin row, and `changed`, false when the account already was, or
    already was not, an org admin of the org."""
    return {**audit.input_subject(input), "changed": response.get("changed")}
