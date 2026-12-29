"""grants.{create,list,resolve,revoke,approve} handlers."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from server.auth import aliases, bot_flags, field_access, namespace_labels
from server.auth.context import current_auth
from server.auth.grant_claims import admins_change, grant_change, group_change
from server.core import grant_cache, label_scope, pg, pg_grants, pg_registry
from server.core.cursors import decode_bound_cursor, encode_bound_cursor
from server.core.datetimes import to_naive_utc_second
from server.core.errors import (
    BackendUnavailableError,
    GrantBusyError,
    LoomServerError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.field_classes import check_defined, defined
from server.core.listed_names import quoted_name
from server.core.principals import (
    EVERYONE,
    PLATFORM,
    PUBLIC,
    is_platform,
    is_public,
    subject_in,
    subject_refusal,
)
from server.identity.api.models_grants import (
    GrantsApproveInput,
    GrantsApproveOutput,
    GrantsCreateInput,
    GrantsCreateOutput,
    GrantsListInput,
    GrantsListOutput,
    GrantsPendingForMeInput,
    GrantsPendingForMeOutput,
    GrantsResolveInput,
    GrantsResolveOutput,
    GrantsRevokeInput,
    GrantsRevokeOutput,
    PublicGrantOpened,
    WithheldTarget,
    _GrantEntry,
    _PendingForMeEntry,
    _ResolvedGrant,
)
from server.identity.app.namespace_autoregister import refuse_new_name
from server.identity.domain.grants import GrantCover, GrantState, PendingGrant
from server.identity.store import grants as grants_repo
from server.identity.store import namespaces as namespaces_repo
from server.identity.store import public_previews
from server.observability import audit
from server.operations.base import Role, grant_rank
from server.operations.read_projection import project_rows

if TYPE_CHECKING:
    from server.auth.authz import CachedGate
    from server.auth.jwt import AuthInfo

log = logging.getLogger(__name__)


# A revoke that finds the grant made admin under it starts over this many times.
_REVOKE_TRIES = 3
# What every refusal of the reserved subject `public` (`principals.is_public`) starts with.
_PUBLIC_IS_RESERVED = "public is a reserved subject"
# The refusal of a grant written under `public` by any path but a collection's confirmed
# public grant.
PUBLIC_RESERVED = (
    f"{_PUBLIC_IS_RESERVED}: no grant is written under it but a collection's confirmed "
    "public grant (grants.create with its dry run's preview_sha256)"
)


def public_reserved(message: str = PUBLIC_RESERVED) -> ValidationError:
    """The 422 `public_reserved` of every write the reserved subject refuses."""
    return ValidationError(message, reason="public_reserved")


def _version() -> int:
    return time.time_ns()


class Granted(NamedTuple):
    """A grant `store_grant` wrote: when, under which subject, the field classes it
    lists and when it ends (None: never)."""

    at: datetime
    subject: str
    field_classes: list[str]
    expires_at: datetime | None


async def adopt_namespace(
    org: str, namespace: str, new_admin: str, *, actor: str
) -> datetime | None:
    """Install `new_admin` as admin on a namespace with no active admin grant
    (the recovery path for an orphaned namespace). Returns the grant time, or
    None, writing nothing, when the namespace still has an active admin. A
    collection is never adopted: only grants open one, and an org admin gives them
    with `grants.create`. `public` adopts nothing: it is a reserved subject."""
    from server.auth.sharing import is_collection
    from server.core.ch import get_client
    from server.knowledge.app import collection_wide_ack  # it reads the source registry

    if is_public(new_admin):
        raise public_reserved(f"{_PUBLIC_IS_RESERVED}: name the person who adopts the namespace")
    if is_collection(namespace):
        raise ValidationError(
            "a collection is not adopted; an org admin of the org grants on it with grants.create"
        )
    ch = get_client()
    if await grants_repo.count_active_admins(org, namespace, ch=ch) > 0:
        return None
    # Before the write and after it: a source read by every reader that the new admin
    # widens is stamped due, as for every grant no renewal confirmed.
    found = await collection_wide_ack.stamp_widened(org, namespace, [new_admin])
    now = datetime.now(UTC).replace(tzinfo=None)
    await grants_repo.insert_rows(
        [
            {
                "org": org,
                "namespace": namespace,
                "subject": new_admin,
                "role": "admin",
                "granted_at": now,
                "granted_by": actor,
                "revoked_at": None,
                "expires_at": None,
                "reason": "",
                "version": time.time_ns(),
            }
        ],
        ch=ch,
    )
    await collection_wide_ack.stamp_written(org, found)
    return now


async def _enforce_code_ceiling(org: str, namespace: str, role: str) -> None:
    """On a code namespace `writer` does not exist; a reader (viewer) or maintainer (admin)
    may be granted or approved by anyone the transport's ADMIN gate let through: an org
    admin or a current maintainer of that repository."""
    from server.core.ch import get_client
    from server.identity.domain import join_policy as _jp

    if role == _jp.CODE_MEMBER_ROLE:
        return
    if pg.enabled():
        rows = await pg_registry.select(("kind",), "org = $1 AND namespace = $2", org, namespace)
        row = rows[0] if rows else None
    else:
        row = await get_client().query_one(
            """
            SELECT ifNull(kind, 'memory') AS kind FROM loom.namespaces FINAL
            WHERE org = {org:String} AND namespace = {ns:String} LIMIT 1
            """,
            params={"org": org, "ns": namespace},
        )
    kind = str((row or {}).get("kind") or "memory")
    ceiling = _jp.code_role_ceiling_violation(kind, role)
    if ceiling:
        raise ValidationError(ceiling, code="ROLE_CEILING")


async def _refuse_accidental_downgrade(
    input: GrantsCreateInput,
    subject: str,
    may_replace: Callable[[GrantState], None] | None = None,
) -> GrantState | None:
    """The grants table replaces on (org, namespace, subject), so a `viewer` create for a
    current `admin` would lower them silently; this guard refuses that. Returns the
    subject's current active row (or None) so the write can carry
    its pending request forward; raises 409 when the requested role is below
    the current one and the caller did not say `replace=true`. `may_replace`
    runs on that row first, so its refusal is the one a caller sees."""
    existing = await grants_repo.find_active_grant(input.org, input.namespace, subject)
    if existing is None:
        return None
    if may_replace is not None:
        may_replace(existing)
    current = existing.role
    if grant_rank(current) > grant_rank(input.role) and not input.replace:
        from server.core.errors import GrantWouldDowngradeError

        raise GrantWouldDowngradeError(
            f"{input.subject!r} is currently {current} on {input.namespace!r}; "
            f"a {input.role} grant would lower them. Repeat grants.create with "
            f"replace=true to lower the role on purpose, or grants.revoke to "
            f"remove them.",
            current_role=current,
            requested_role=input.role,
        )
    return existing


def _refuse_approval_below(current: str, target: str, input: GrantsApproveInput) -> None:
    """Approving an elevation never lowers the base grant: lowering is
    `grants.create replace=true`, done on purpose, never on the side."""
    if grant_rank(target) >= grant_rank(current):
        return
    from server.core.errors import GrantWouldDowngradeError

    raise GrantWouldDowngradeError(
        f"{input.subject!r} is currently {current} on {input.namespace!r}; approving their "
        f"request as {target} would lower them. Approve at {current} or above, or lower "
        f"them with grants.create replace=true.",
        current_role=current,
        requested_role=target,
    )


def enforce_principal_target(namespace: str, subject: str, *, public_grant: bool = False) -> None:
    """No grant is written under `public`, a reserved subject, but where the caller writes
    a public grant (`public_grant`), which a shared collection alone holds; a personal
    collection keeps its one grant; a group, an agent or `everyone` holds grants only on
    collections; a `user:`/`group:`/`agent:` subject needs a well-formed id."""
    from server.auth import sharing
    from server.core.principals import AGENT, EVERYONE, GROUP, is_principal, is_reserved_subject

    # Before the principal check, which would refuse it in its own words.
    if is_public(subject):
        if not public_grant:
            raise public_reserved()
        if not sharing.is_collection(namespace) or sharing.is_personal(namespace):
            raise ValidationError("public holds grants on shared collections only")
        return
    if sharing.is_personal(namespace):
        raise ValidationError("a personal collection is shared by copying an item out of it")
    if is_platform(subject):
        _check_platform_subject(namespace, subject)
        return
    if is_reserved_subject(subject) and not is_principal(subject):
        raise ValidationError(f"{subject!r} is not a well-formed principal (prefix:id, lowercase)")
    collection_only = subject.startswith((GROUP, AGENT)) or subject == EVERYONE
    if collection_only and not sharing.is_collection(namespace):
        raise ValidationError("groups, agents and everyone hold grants on collections only")


async def _refuse_outside_org_rule(org: str, namespace: str, subject: str) -> None:
    """A branch that shares its repository's chunk content is read by the org's own principals
    and nobody else (`authz._standard_code_read`: a service's end user is no member of the
    org's code): a grant for one is refused until the branch is pinned, and while the route of a
    configuration entry is not decided."""
    from server.code.app.index.grants import grant_route
    from server.core.ch import sequential_reads
    from server.core.principals import USER, principal_id

    if not principal_id(subject, USER):
        return
    with sequential_reads():  # a branch added a moment ago on another server counts
        shared = await grant_route(org, namespace)
    if shared is None:
        raise ValidationError(
            f"where {quoted_name(namespace)} reads its chunk content is not decided yet; retry "
            "shortly",
            code="BUSY",
        )
    if shared:
        raise ValidationError(
            f"{quoted_name(namespace)} shares its repository's chunk content with its other "
            "branches: pin it first (code.repo.pin) to grant it to a service's end user",
            code="PIN_FIRST",
        )


def _check_platform_subject(namespace: str, subject: str) -> None:
    """A platform grant names `platform:<the operator's token subject>` on a namespace that
    is not a collection: the shape `grants.create` checks the rest of (`_check_platform`)."""
    from server.auth import sharing

    if not subject.startswith(PLATFORM) or subject_refusal(subject[len(PLATFORM) :]):
        raise ValidationError(
            f"{quoted_name(subject)} is no platform grant's subject: platform:<the "
            "operator's token subject>, the prefix in lowercase"
        )
    if sharing.is_collection(namespace):
        raise ValidationError(
            "a platform grant opens a namespace or a repository, never a collection"
        )


async def _check_platform(input: GrantsCreateInput, expiry: datetime | None) -> None:
    """A grant to an operator (`platform:<subject>`, a platform grant) is the org's consent to
    support access, so only an org admin of the org gives it, on its own token with
    org_admin itself among its roles (`authz.holds_org_admin`: never a platform admin's
    token of the org); at viewer or writer; never on a restricted namespace, which the org
    keeps from support too; with a reason and an expiry at most `PLATFORM_GRANT_DAYS` out.
    The subject's form and the namespace's kind are the grant target's rule
    (`enforce_principal_target`). `expiry`: the sent `expires_at` as the row stores it."""
    from server.auth import authz
    from server.auth.directory import ClassificationUnavailable, directory
    from server.core.errors import AuthInsufficientError
    from server.core.grant_sql import PLATFORM_GRANT_DAYS, PLATFORM_GRANT_ROLES

    auth = current_auth()
    if auth is None or not authz.holds_org_admin(auth, input.org):
        raise AuthInsufficientError(
            f"only an org admin of {quoted_name(input.org)} gives a platform grant, on its own "
            "token"
        )
    if input.role not in PLATFORM_GRANT_ROLES:
        raise ValidationError("a platform grant gives viewer or writer")
    if expiry is None or expiry > _now() + timedelta(days=PLATFORM_GRANT_DAYS):
        raise ValidationError(
            f"a platform grant needs expires_at at most {PLATFORM_GRANT_DAYS} days out"
        )
    if not input.reason.strip():
        raise ValidationError("a platform grant needs a reason")
    try:
        restricted = await directory().is_restricted(input.org, input.namespace)
    except ClassificationUnavailable as e:
        raise BackendUnavailableError(
            "the namespace's classification could not be read", operation="grants.create"
        ) from e
    if restricted:
        raise ValidationError("a platform grant never opens a restricted namespace")
    # A repeat of the call's key is served its answer only while the caller is still an
    # org admin there.
    authz.note_admitted(auth, input.org, input.namespace, Role.ORG_ADMIN)


async def listed_subject(org: str, person: str) -> str | None:
    """The owner of an active row of `org`, or the subject of a live grant there, that is
    `person` in any case, as stored and as `admin.users` lists it; None when neither is."""
    handle = await namespaces_repo.account_handle(org, person)
    return handle or await grants_repo.granted_spelling(org, person)


@asynccontextmanager
async def _group_held(org: str, subject: str) -> AsyncIterator[None]:
    """For a grant to a group, the group's claim from the check that it exists
    to the grant's write, so a SCIM delete cannot pass between them and leave
    the grant to a group made later under its id. Nothing for anyone else."""
    from server.core.principals import GROUP, principal_id
    from server.identity.app.scim_groups import fetch_group

    group_id = principal_id(subject, GROUP)
    if not group_id:
        yield
        return
    async with group_change(org, group_id):
        if await fetch_group(org, group_id) is None:
            raise ValidationError(f"no group {group_id!r} in {quoted_name(org)}")
        yield


async def handle_grants_create(input: GrantsCreateInput) -> GrantsCreateOutput:
    """Insert or raise a grant; lower one only on `replace=true`. Admin-issued grants are
    always active (the admin is the approver),
    so no approval step. A pending elevation the new role does not satisfy
    is carried forward; one it satisfies is answered by the grant. A grants-only bot
    grants a person at most its maximum role, and never writes over a wider grant
    (`bot_flags.check_grant_change`). Field classes are checked before anything is
    written (`_classes`); [] clears them at any time. An expiry must be in the future.
    A grant to `platform:<subject>` is a platform grant, which only an org admin gives
    (`_check_platform`). A grant to `public` takes its own path: a dry run, then a confirm
    with its hash (`public_grant`). Any other grant that adds readers to a source read by
    every reader of its collection renews its acknowledgement first (`collection_wide_ack.
    renew_for_grant`), after the checks that hold no claim (`check_grant`): its dry run
    grants nothing and lists the sources, and the confirm sends the dry run's hash; a dry
    run where none needs it lists none."""
    expiry = refuse_past(input.expires_at)
    if is_platform(input.subject):
        await _check_platform(input, expiry)
    check = bot_flags.check_grant_change(current_auth(), subject=input.subject, role=input.role)
    if is_public(input.subject):
        from server.identity.app.public_grant import handle_public_grant  # it imports this

        return await handle_public_grant(input)
    from server.knowledge.app import collection_wide_ack  # it reads the source registry

    await check_grant(input)
    renewal = await collection_wide_ack.renew_for_grant(
        input.org,
        input.namespace,
        input.subject,
        input.role,
        op="grants.create",
        dry_run=input.dry_run,
        preview_sha256=input.preview_sha256,
    )
    if input.dry_run:
        return GrantsCreateOutput(
            org=input.org,
            namespace=input.namespace,
            subject=input.subject,
            role=input.role,
            granted=False,
            field_classes=list(input.field_classes or []),
            expires_at=input.expires_at,
            **renewal.answer(),
        )
    out = await create_grant(input, check, checked=True)
    return out.model_copy(update=renewal.answer())


def grants_create_audit_subject(
    input: GrantsCreateInput, response: dict[str, Any]
) -> dict[str, Any]:
    """What `grants.create`'s audit row records: the input, as any op's
    (`audit.input_subject`); for `public` also whether it granted, the hash keyed as the
    dry run's record holds it (`public_previews.keyed`), and on a confirm what the dry run
    and the grant counted as opened (`PublicGrantOpened`), which every reader of the
    collection is told as stored."""
    subject = audit.input_subject(input)
    if not is_public(input.subject):
        return subject
    preview = response.get("preview") or {}
    # The row is written for a served call alone: a dry run answers its hash, and a
    # confirm is served only with one.
    answered = preview.get("preview_sha256") or input.preview_sha256
    return {
        **subject,
        "subject": PUBLIC,
        "dry_run": not response.get("granted"),
        "preview_hmac": public_previews.keyed(answered),
        "previewed": _opened(response.get("previewed")),
        "applied": _opened(response.get("applied")),
    }


def _opened(counts: dict[str, Any] | None) -> dict[str, Any] | None:
    """What `counts` holds of what a public grant opens that every reader may be told: the
    counts the caller's reach, read scope or removal entries decide are left out."""
    if counts is None:
        return None
    return PublicGrantOpened.model_validate(counts).model_dump(mode="json")


async def create_grant(
    input: GrantsCreateInput,
    may_replace: Callable[[GrantState], None] | None = None,
    *,
    checked: bool = False,
) -> GrantsCreateOutput:
    """`grants.create`; `may_replace` raises for a live row this caller must
    not write over, checked on the row read under the grant's claim. `checked`: the
    caller ran `check_grant`."""
    granted = await store_grant(input, may_replace, checked=checked)
    return GrantsCreateOutput(
        org=input.org,
        namespace=input.namespace,
        subject=input.subject,
        role=input.role,
        granted_at=granted.at,
        field_classes=granted.field_classes,
        expires_at=granted.expires_at,
    )


async def store_grant(
    input: GrantsCreateInput,
    may_replace: Callable[[GrantState], None] | None = None,
    *,
    issuer: str | None = None,
    public_grant: bool = False,
    checked: bool = False,
) -> Granted:
    """`grants.create`'s checks and write: those that hold no claim (`check_grant`, unless
    the caller ran them, `checked`) and a group's claim, then the row under the subject's
    canonical spelling.
    Returns when it was granted, the subject the row is stored under, which
    `grants.create` does not answer, the field classes it lists and its expiry. `issuer`
    is stamped as `granted_by` in place of the caller: the maker of an invitation the
    caller accepts. `public_grant`: the caller writes a grant to `public`
    (`enforce_principal_target`). A row stored under an email, which no account of the
    org verified, gets its invited row in the router's email-to-org index after it (best
    effort)."""
    from server.auth import identity_index
    from server.knowledge.app import collection_wide_ack  # it reads the source registry

    if not checked:
        await check_grant(input, public_grant=public_grant)
    # Before the write and after it, outside every claim: a source read by every reader
    # that the grant widens past its acknowledgement is stamped due, the subject counted as
    # the handle its row is written under. After a renewal the first lists nothing; the
    # second, over the people the first found the grant adds, catches a grant that landed
    # in between.
    found = await collection_wide_ack.stamp_widened(input.org, input.namespace, [input.subject])
    async with _group_held(input.org, input.subject):
        granted = await _create_grant(input, may_replace, issuer)
    await collection_wide_ack.stamp_written(input.org, found)
    if input.role == "admin":
        # Admin flows to the repository's other branches: from an operator entry to all of
        # them, from a page-added branch to standard page-added ones. After the group's
        # claim: the fan-out stamps the sources its copies widen under their sources
        # leases, which come before every other claim.
        from server.code.app.index import maintainers

        await maintainers.sync_quietly(input.org, input.namespace)
    if "@" in granted.subject:
        await identity_index.invited(granted.subject, input.org)
    return granted


async def check_grant(input: GrantsCreateInput, *, public_grant: bool = False) -> None:
    """The checks of a grant that hold no claim: the code-namespace role ceiling, the
    principal target, a new name of another alphabet (`refuse_new_name`) and each field
    class sent, defined unless the subject's live grant lists it (`_classes`, which the
    write runs again on the row it reads under its claim). A grant that renews
    acknowledgements runs them before its renewal, so a grant they refuse renews nothing.
    `public_grant`: the caller writes a grant to `public` (`enforce_principal_target`)."""
    await _enforce_code_ceiling(input.org, input.namespace, input.role)
    enforce_principal_target(input.namespace, input.subject, public_grant=public_grant)
    await _refuse_outside_org_rule(input.org, input.namespace, input.subject)
    # A grant names a namespace without storing anything in it, so it never starts one of
    # another alphabet than the rule's.
    await refuse_new_name(input.org, input.namespace)
    if input.field_classes:
        subject = await aliases.canonical_subject(input.org, input.subject)
        held = await grants_repo.find_any_grant(input.org, input.namespace, subject)
        _classes(input.field_classes, held.field_classes if held is not None else ())


async def _create_grant(
    input: GrantsCreateInput,
    may_replace: Callable[[GrantState], None] | None,
    issuer: str | None = None,
) -> Granted:
    """`grants.create`'s write and what follows it."""
    # A grant to a verified email is written under its account's login handle, so the
    # person keeps one row; any other spelling is written as typed. The downgrade
    # guard reads that same row.
    from server.auth.aliases import canonical_subject

    subject = await canonical_subject(input.org, input.subject)
    if "@" in input.subject and is_public(subject):
        # An account made before `public` was reserved may hold it as its login handle.
        raise public_reserved(
            f"the account of {quoted_name(input.subject)} signs in under the reserved name "
            "public, so no grant is written for it"
        )
    return await _write_or_lower(input, subject, may_replace, issuer)


async def _write_or_lower(
    input: GrantsCreateInput,
    subject: str,
    may_replace: Callable[[GrantState], None] | None,
    issuer: str | None = None,
) -> Granted:
    """Write the grant under its own claim, unless it lowers an active admin or gives an
    expiry to an admin who had none. Only `replace=true` lowers a grant (else 409), and
    that goes through `_taking_admin`, once `may_replace`, the field classes (`_classes`)
    and the fleet passed the admin's row: before the admin is taken off the repository's
    other branches, on this process's cached answer of the fleet, and again as the write
    reads it. An expiry for an admin is written under the admins' claim too, so the last
    admin with no expiry is counted true."""

    async def _write(_row: GrantState | None) -> Granted:
        return await _write_grant(input, subject, may_replace, issuer)

    org, namespace = input.org, input.namespace
    ending = input.role == "admin" and input.expires_at is not None
    async with grant_change(org, namespace, subject):
        row = None
        if (input.replace and input.role != "admin") or ending:
            row = await grants_repo.find_any_grant(org, namespace, subject)
        if row is None or not _active_admin(row) or (ending and row.expires_at is not None):
            return await _write_grant(input, subject, may_replace, issuer)
        if may_replace is not None:
            may_replace(row)
    if ending:
        async with admins_change(org, namespace), grant_change(org, namespace, subject):
            return await _write(None)
    # An undefined class, then one not every replica reads yet, is refused before the admin
    # is taken off the repository's other branches; the write resolves the classes again
    # against the row it replaces, and asks the fleet again.
    _classes(input.field_classes, row.field_classes)
    if input.field_classes:
        await field_access.require_rollout(cached=True)
    return await _taking_admin(input, subject, _write, lowered_to=input.role)


async def _write_grant(
    input: GrantsCreateInput,
    subject: str,
    may_replace: Callable[[GrantState], None] | None = None,
    issuer: str | None = None,
) -> Granted:
    """`grants.create`'s read of the current grant and its write, under the grant's claim.
    Over a live grant, a create that sends no expiry or no reason keeps the grant's (not
    with `replace=true`), so a re-create never makes a grant that ends last. The row lists
    the field classes `_classes` resolves; one sent with classes waits for every live
    replica to read them (`field_access.require_rollout`) once they are defined, so an
    undefined class is refused 422 and never asked to retry."""
    existing = await _refuse_accidental_downgrade(input, subject, may_replace)
    expires_at, reason = _expiry(input.expires_at), input.reason
    if existing is not None and not input.replace:
        expires_at = expires_at or _expiry(existing.expires_at)
        reason = reason or existing.reason
    if existing is not None and _active_admin(existing):
        if input.role != "admin" or (expires_at is not None and existing.expires_at is None):
            await _refuse_last_admin(input, [existing])
    pending_role = existing.pending_role if existing is not None else None
    pending_since = existing.pending_since if existing is not None else None
    if pending_role is not None and grant_rank(input.role) >= grant_rank(str(pending_role)):
        pending_role, pending_since = None, None
    classes = _classes(input.field_classes, existing.field_classes if existing else ())
    if input.field_classes:
        await field_access.require_rollout()
    now = datetime.now(UTC).replace(tzinfo=None)
    # granted_by is who issued the grant: the maker of an invitation being accepted
    # (`issuer`), else the authenticated caller, as grants.approve records the
    # approver. The body's value is honoured only with auth off, where there is no
    # caller to stamp.
    auth = current_auth()
    granted_by = issuer or (
        subject_in(auth, input.org)
        if auth is not None and auth.subject
        else input.granted_by or "admin"
    )
    await grants_repo.insert_row(
        {
            "org": input.org,
            "namespace": input.namespace,
            "subject": subject,
            "role": input.role,
            "status": "active",
            "pending_role": pending_role,
            "pending_since": pending_since,
            "granted_at": now,
            "granted_by": granted_by,
            "revoked_at": None,
            "field_classes": classes,
            "expires_at": expires_at,
            "reason": reason,
            "version": _version(),
        }
    )
    return Granted(now, subject, classes, expires_at)


def _classes(sent: list[str] | None, stored: Collection[str]) -> list[str]:
    """The field classes a grant row lists: those `sent`, else `stored`, the classes of
    the grant it replaces, as the row is written whole. A class sent that `stored` does
    not list must be defined (422 `field_class_undefined`), so one removed from
    `field_classes_custom` refuses new uses only."""
    if sent is None:
        return list(stored)
    check_defined((c for c in sent if c not in stored), field="field_classes")
    return sorted(set(sent))


async def handle_grants_list(input: GrantsListInput) -> GrantsListOutput:
    """Page through live grants after folding each person's spellings."""
    scope = ("grants.list", input.org, input.namespace)
    after = decode_bound_cursor(input.cursor, scope) if input.cursor else None
    people = await grants_repo.people_page(
        input.org,
        input.namespace,
        after=after,
        limit=input.limit + 1,
        # A listing waits for no other replica's write: it decides no grant.
        held=await aliases.alias_holders(input.org, (), granted_on=[input.namespace], fresh=False),
    )
    page, truncated = people[: input.limit], len(people) > input.limit
    entries = [
        _GrantEntry(
            subject=p.subject,
            also=list(p.also),
            role=p.role,
            status=p.status,
            pending_role=p.pending_role,
            pending_since=p.pending_since,
            granted_at=p.granted_at,
            granted_by=p.granted_by,
            field_classes=list(p.field_classes),
            expires_at=p.expires_at,
            reason=p.reason,
        )
        for p in page
    ]
    project_rows(entries, _GrantEntry, input.fields, always=frozenset({"subject"}))
    next_cursor = None
    if truncated:
        next_cursor = encode_bound_cursor(scope, page[-1].granted_at, page[-1].subject)
    return GrantsListOutput(
        rows=entries,
        next_cursor=next_cursor,
        truncated=truncated,
        defined_field_classes=sorted(defined()),
    )


async def handle_grants_resolve(input: GrantsResolveInput) -> GrantsResolveOutput:
    """Each spelling sent, in order, with the person's live grant on the namespace, as
    grants.list lists the person, or none. A spelling folds as grants.list folds a stored
    subject, by the one map every grant fold reads (`aliases.alias_holders`): onto the
    person whose login handle, verified email or verified alias it is, the person
    grants.create writes a grant to it for, else onto itself. Only the rows the gate reads
    answer for the person: a row stored under an address beyond ASCII that only a verified
    alias ties admits nobody (`grant_cache.GrantMap`), so it covers no one. The answer
    names no spelling but those sent and the stored subjects grants.list names, and none
    for a person with no such row there. Every read sees a grant or an alias another
    replica just wrote, as the caller's next grant write follows the answer. A read that
    fails refuses the call (503), never answering a spelling as ungranted."""
    spellings = list(dict.fromkeys(input.subjects))
    try:
        held = await aliases.alias_holders(input.org, spellings, granted_on=[input.namespace])
        covers = await grants_repo.covering(input.org, input.namespace, spellings, held=held)
    except LoomServerError:
        raise
    except Exception as e:  # an unread directory is never answered as no grant
        log.warning("grants.resolve: the grants or the directory were not read", exc_info=True)
        raise BackendUnavailableError(
            "The namespace's grants or the account directory could not be read, so nothing "
            "was answered; resend the call.",
            reason="grant_directory_unread",
            retryable=True,
        ) from e
    return GrantsResolveOutput(rows=[_resolved(s, covers.get(s)) for s in input.subjects])


def _resolved(asked: str, cover: GrantCover | None) -> _ResolvedGrant:
    if cover is None:
        return _ResolvedGrant(asked=asked)
    return _ResolvedGrant(
        asked=asked,
        subject=cover.subject,
        role=cover.role,
        status=cover.status,
        granted_at=cover.granted_at,
        granted_by=cover.granted_by,
    )


# The label of the keyed hash a grants.resolve audit row holds a spelling as (`audit.keyed`):
# a protocol constant, since another label gives every stored spelling another digest.
RESOLVE_AUDIT_LABEL = b"grants-resolve-audit"


def resolve_spelling_hmac(org: str, namespace: str, spelling: str) -> str:
    """The keyed hash a grants.resolve audit row holds `spelling` as: `audit.keyed` of the
    compact JSON `[org, namespace, spelling]`, the org and the namespace as the gate read
    them, case kept, the spelling lower-cased. The scope is in the hashed value because
    only an admin of that namespace can make the server hash a chosen spelling there.
    That admin, matching the values of guesses in their own row, tells which of the
    spellings they guess were asked about there, by whom and when, and each call that
    tests guesses writes a row of its own; an admin of another namespace, who reads this
    one's rows as a viewer, gets other values from their own calls."""
    scoped = json.dumps(
        [org, namespace, spelling.lower()], separators=(",", ":"), ensure_ascii=False
    )
    return audit.keyed(RESOLVE_AUDIT_LABEL, scoped)


def resolve_audit_subject(input: GrantsResolveInput, response: Any) -> dict[str, Any]:
    """What a grants.resolve audit row records: how many spellings the call sent and each
    distinct one as a hash keyed by the root secret and bound to the org and namespace
    (`resolve_spelling_hmac`), so a reader of the row who cannot call grants.resolve
    there cannot confirm a guessed address. Nothing of the answer: a viewer reads the row
    (`audit.list`), and a count of spellings answered would say, for a call of one
    spelling, whether that address is a member's. `loom.audit_log` outlives an erasure, so
    no spelling is kept in clear."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "asked": len(input.subjects),
        "spelling_hmac": sorted(
            {resolve_spelling_hmac(input.org, input.namespace, s) for s in input.subjects}
        ),
    }


# At most _MAX_WINDOWS windows of at least _WINDOW rows a poll: past them, a request behind a
# longer run the gate refuses is not listed until it shrinks. The one read after the cap takes
# only the room left from the caller's own namespaces, through the gate too, so a request
# there can wait behind refused rows as well.
_WINDOW = 500  # not a setting: one poll's statement size; the request's limit raises it
_MAX_WINDOWS = 4  # not a setting: one poll's statement count, a cost bound per request


async def handle_grants_pending_for_me(
    input: GrantsPendingForMeInput,
) -> GrantsPendingForMeOutput:
    """The pending requests the caller can decide, newest first.

    Up to `limit` of them, each on a namespace where the gate admits the caller as its
    admin, the check `grants.approve` makes there. They are read from the namespaces the
    caller's subject administers and, for a token with no per-namespace roles holding
    admin or above (a flat admin token, an org admin), from the namespaces with no admin
    its claim reaches. `grants_repo.pending_to_decide` reads both, a window at a time
    (`_decidable`). The caller is the request's principal (all spellings); their
    own requests are not approvals. For a token with a role map, a delegation token
    included, the statement reads only the namespaces its map names at admin, the only
    ones the gate admits it to as their admin. A row under the reserved subject `public`
    is the public principal's: neither the caller's admin grant nor their own request
    (`aliases.grant_spellings`)."""
    from server.auth.aliases import grant_spellings, subject_aliases

    auth = current_auth()
    if auth is None or not auth.subject:
        return GrantsPendingForMeOutput(rows=[])
    # A token with a role map decides only where the map names admin, never on the rest
    # of its subject's namespaces, so the statement reads those alone.
    within = (
        [ns for ns, _ in auth.ns_roles if auth.effective_role(input.org, ns) == Role.ADMIN]
        if auth.act or auth.has_ns_roles()
        else None
    )
    if within == []:
        return GrantsPendingForMeOutput(rows=[])
    # In another org a platform admin is `platform:<subject>`, so it never decides the
    # requests a member who shares its name could.
    caller = subject_in(auth, input.org)
    subjects = grant_spellings(caller, await subject_aliases(input.org, caller))
    flat_admin = auth.has_role(Role.ADMIN) and not auth.has_ns_roles()
    claim = _claim_names(auth, input.org) if flat_admin else []
    rows = await _decidable(
        auth, input.org, subjects, claim=claim, within=within, limit=input.limit
    )
    return GrantsPendingForMeOutput(rows=[_pending_entry(r) for r in rows])


def _pending_entry(r: PendingGrant) -> _PendingForMeEntry:
    return _PendingForMeEntry(
        namespace=r.namespace,
        kind=r.kind,
        subject=r.subject,
        current_role=r.role,
        requested_role=r.pending_role or r.role,
        pending_since=r.pending_since or r.granted_at,
        has_admin=r.has_admin,
    )


def _claim_names(auth: AuthInfo, org: str) -> list[str] | None:
    """The namespaces of `org` with no admin a flat token's claim reaches at admin, as the
    gate's `can_write` reads it (`write_namespaces`, else `namespaces`): None (every one)
    for a claim of `*` in the token's own org, and for a token whose platform or org admin
    authority reaches past its claim (`authz.own_reach`) unless it names
    `write_namespaces`, which hold even that authority; [] for a claim of no namespace, or
    a token of another org that no such authority carries, which admit nothing. The
    statement then reads no namespace the gate would refuse for the claim alone."""
    from server.auth import authz

    platform = not auth.write_namespaces and authz.own_reach(auth, org)
    if not auth.claims_org(org) and not platform:
        return []
    names = list(auth.write_namespaces or auth.namespaces)
    return None if "*" in names or platform else names


async def _decidable(
    auth: AuthInfo,
    org: str,
    subjects: list[str],
    *,
    claim: list[str] | None,
    within: list[str] | None,
    limit: int,
) -> list[PendingGrant]:
    """The requests the caller decides, read in the namespaces of `within` alone (None:
    every one): those in the namespaces its subject administers, and those on the
    namespaces with no admin that `claim` reaches (`_claim_names`). Each is kept only
    where the gate admits the caller as the namespace's admin, the check `grants.approve`
    makes (`_admitted`, with `Operation.administers_access`). The subject's admin grant
    does not stand for the token, which may hold less: a delegated token holds no more
    than its creator holds now, and a role map no more than it names. On a restricted
    namespace the gate also needs the token's own role at admin, which a `writer` sign-in
    lacks, and it refuses a namespace whose default label the request does not hold
    (`namespace_labels.filter_reach`): a request there that `grants.approve` would refuse
    the caller is not listed to it. A request on a namespace with no admin waits on
    whoever the gate admits as its admin (the org's admins, whom `namespace.adopt` also
    admits, and a flat admin token whose claim covers it), so one on a restricted
    namespace is listed to an org admin of the org alone. The gate runs after the read,
    so windows are read until `limit` rows pass, the rows run out or `_MAX_WINDOWS` were
    read; then one more read takes the requests in the subject's own namespaces from
    where the windows stopped, through the gate too."""
    from server.auth import authz

    gate = authz.CachedGate(auth, org)
    verdicts: dict[str, bool] = {}
    kept: list[PendingGrant] = []
    after: grants_repo.PendingCursor | None = None
    for _ in range(_MAX_WINDOWS):
        rows, after = await grants_repo.pending_to_decide(
            org, subjects, claim=claim, within=within, after=after, limit=max(limit, _WINDOW)
        )
        kept += await _admitted(gate, verdicts, rows, limit - len(kept))
        if len(kept) >= limit or after is None:
            return kept
    own, _ = await grants_repo.pending_to_decide(
        org, subjects, claim=[], within=within, after=after, limit=limit - len(kept)
    )
    return kept + await _admitted(gate, verdicts, own, limit - len(kept))


async def _admitted(
    gate: CachedGate, verdicts: dict[str, bool], rows: list[PendingGrant], room: int
) -> list[PendingGrant]:
    """The first `room` of `rows` on a namespace where `gate` admits the caller as its
    admin the way `grants.approve` asks it (`Operation.administers_access`), each
    namespace asked once a poll (`verdicts` keeps the answers). The gate hands
    every check the caller's grants, and a delegated token's creator's, from the cached
    grant maps, and one registry read answers the rows' platform admin checks of whether
    a namespace is a repository."""
    from server.auth.directory import repositories_read_once

    kept: list[PendingGrant] = []
    with repositories_read_once(sorted({r.namespace for r in rows} - verdicts.keys())):
        for r in rows:
            if r.namespace not in verdicts:
                # A refusal for want of a read marks the request the server's (the gate's).
                verdicts[r.namespace] = await gate.admits(
                    r.namespace, Role.ADMIN, administers_access=True
                )
            if verdicts[r.namespace]:
                kept.append(r)
                if len(kept) >= room:
                    break
    return kept


async def _live_grant_rows(
    org: str, namespace: str, subject: str
) -> tuple[list[tuple[str, GrantState]], bool]:
    """The (stored subject, row) pairs a revoke of `subject` takes: the live row
    under each spelling the gate admits the person by, matched in any case. An
    address no verified account holds (`unheld`, returned beside the rows) and
    that never held a row here also takes the live rows of the unverified
    accounts naming it (`aliases.spellings`), and is refused with 409 when more pairs
    name it than that read takes: no row is taken on a part of them. The public
    principal's rows are its own: a revoke of `public` takes them alone, and a revoke of
    a person tied to the spelling `public` leaves them."""
    from server.auth.aliases import (
        WHOLE_TIE_ROWS,
        TooManySpellings,
        grant_spellings,
        spellings,
        verified_tie,
    )

    if is_public(subject):
        return await _rows_under(org, namespace, [PUBLIC]), False
    verified, held = await verified_tie(org, subject)
    verified = grant_spellings(subject, verified)
    # A verified account holding the address is the person (by its verified email,
    # or a handle that is the address): an unverified account naming it too is
    # someone else, whose rows and tokens stay.
    unheld = "@" in subject and not held
    found = await _rows_under(org, namespace, verified)
    if found or not unheld:
        return found, unheld
    if await grants_repo.stored_spellings(org, namespace, verified, rows="all"):
        return [], unheld  # revoked already: a retry takes nothing more
    seen = {s.lower() for s in verified}
    try:
        reached = grant_spellings(subject, await spellings(org, subject))
    except TooManySpellings as e:
        raise PreconditionFailedError(
            f"more than {WHOLE_TIE_ROWS:,} pairs of handle and address name this address, "
            "more than the revoke reads, and it holds no grant of its own here: no grant is "
            "revoked; revoke each account's grant by the subject `grants.list` shows",
            reason="too_many_spellings",
        ) from e
    others = [s for s in reached if s.lower() not in seen]
    return await _rows_under(org, namespace, others), unheld


async def _rows_under(
    org: str, namespace: str, spellings: list[str]
) -> list[tuple[str, GrantState]]:
    """Each live row on (org, namespace) stored under one of `spellings`, in any case,
    with the subject it is stored under."""
    found: list[tuple[str, GrantState]] = []
    for stored in await grants_repo.stored_spellings(org, namespace, spellings):
        row = await grants_repo.find_any_grant(org, namespace, stored)
        if row is not None:
            found.append((stored, row))
    return found


async def handle_grants_revoke(input: GrantsRevokeInput) -> GrantsRevokeOutput:
    """Mark a grant revoked (revoking a pending request = reject). Idempotent.

    Refuses to revoke a namespace's last active admin — that would leave it
    ownerless; promote a replacement first. A grants-only bot revokes a person's grant
    at most its maximum role (`bot_flags.check_grant_change`).
    """
    check = bot_flags.check_grant_change(current_auth(), subject=input.subject, role=None)
    return await revoke_grant(input, check)


async def revoke_grant(
    input: GrantsRevokeInput, may_take: Callable[[GrantState], None] | None = None
) -> GrantsRevokeOutput:
    """`grants.revoke`; `may_take` raises for a row this caller must not
    revoke, checked before any change and again on the row read under the
    grant's claim. Every live row of the person's (`_live_grant_rows`) goes. The
    rows and the admin count are read before any claim, past a write another
    replica just made, as the reads under the claims are. With `dry_run` the same
    refusals run, then `_revoke_preview` answers and nothing is written."""
    from server.core.ch import own_write_reads

    with own_write_reads():
        rows, unheld = await _live_grant_rows(input.org, input.namespace, input.subject)
        if may_take is not None:
            for _, row in rows:
                may_take(row)
        # Refused before any write when the person holds every admin row there. Each
        # row's write checks again under the admins claim, so an admin revoked
        # meanwhile can still stop a later row: the earlier ones stay revoked, and
        # the namespace keeps an admin.
        admins = [row for _, row in rows if _active_admin(row)]
        if admins:
            await _refuse_last_admin(input, admins)
    if input.dry_run:
        return await _revoke_preview(input, held=bool(rows))
    revoked_at = None
    taken: list[str] = []
    try:
        for subject, row in rows:
            # A row under another spelling, or one of several, is audited as its
            # write lands: a later row refused fails the call, and the op's own
            # audit row is written only for a call that succeeds.
            audited = subject != input.subject or len(rows) > 1
            now = await _revoke_row(input, subject, row, may_take, audited=audited)
            if now is not None:
                revoked_at = now
                taken.append(subject)
    finally:
        if taken:  # the rows that went, even when a later one refused
            await _cascade(input, tuple(taken), unheld=unheld)
    for subject in sorted({s for s in taken if "@" in s}):
        await _invitation_gone(input.org, subject)
    if revoked_at is None:
        return GrantsRevokeOutput(revoked=False)
    return GrantsRevokeOutput(revoked=True, revoked_at=revoked_at)


async def _revoke_preview(input: GrantsRevokeInput, *, held: bool) -> GrantsRevokeOutput:
    """A dry run's answer, after every refusal the revoke itself makes: the rows a revoke
    of `everyone` or `public` would withhold, per place the caller reads; nothing for
    another subject, whose grant no removal rests on, or for a grant not `held`."""
    subject = input.subject.strip().lower()
    if subject not in (EVERYONE, PUBLIC) or not held:
        return GrantsRevokeOutput(revoked=False, dry_run=True)
    change = label_scope.GrantChange("revoke", input.namespace, subject=subject)
    withheld, cut = await namespace_labels.lapse_preview(input.org, change)
    return GrantsRevokeOutput(
        revoked=False,
        dry_run=True,
        withheld=[WithheldTarget.of(w) for w in withheld],
        withheld_truncated=cut,
    )


async def _invitation_gone(org: str, email: str) -> None:
    """After a grant stored under `email` was revoked: its row of the router's
    email-to-org index goes, unless an active account of the org names the email or another
    live grant of the org is stored under it (best effort)."""
    from server.auth import identity_index
    from server.core.ch import get_client, own_write_reads
    from server.core.grant_sql import LIVE_GRANT

    if not identity_index.on():
        return
    try:
        if pg.enabled():
            granted = await pg_grants.exists(
                f"org = $1 AND lower(subject) = $2 AND {LIVE_GRANT}", org, email.strip().lower()
            )
        else:
            with own_write_reads():
                grant = await get_client().query_one(
                    "SELECT 1 AS x FROM loom.namespace_grants FINAL WHERE org = {org:String} "
                    f"AND lower(subject) = {{email:String}} AND {LIVE_GRANT} LIMIT 1",
                    params={"org": org, "email": email.strip().lower()},
                )
            granted = grant is not None
        if not granted:
            await identity_index.account_gone(email, org)
    except Exception as e:  # noqa: BLE001 — the revoke stands; the reconcile repairs
        log.warning("grants: the index row of a revoked email grant was left: %s", e)


async def audit_stored_row(
    op: str, org: str, namespace: str, subject: str, *, named: str, unconfirmed: bool = False
) -> None:
    """The op's own audit row names the subject asked for (`named`); a row an op
    takes under another spelling, or one of several, gets one of its own as its
    write lands, so the log shows whose grant went. `unconfirmed`: its insert
    raised, and it may not have landed."""
    from server.core.logging_config import request_id_var

    auth = current_auth()
    taken = {"namespace": namespace, "subject": subject, "named": named}
    if unconfirmed:
        taken["landed"] = "unknown"
    await audit.emit(
        op,
        org=org,
        namespace=namespace,
        actor=subject_in(auth, org) if auth is not None and auth.subject else "anonymous",
        subject=taken,
        request_id=request_id_var.get() or "",
    )


async def _revoke_row(
    input: GrantsRevokeInput,
    subject: str,
    row: GrantState,
    may_take: Callable[[GrantState], None] | None,
    *,
    audited: bool,
) -> datetime | None:
    """Revoke the row stored under `subject`, under its claim; when it was
    revoked, or None when nothing was."""

    async def _write(row: GrantState | None) -> tuple[GrantState, datetime] | None:
        if row is None:
            return None
        if may_take is not None:
            may_take(row)
        return row, await _write_revoke(input, subject, row, audited=audited)

    done = None
    latest: GrantState | None = row
    if not _active_admin(row):
        # A reader's grant, or a request: only its own claim, unless it became admin.
        async with grant_change(input.org, input.namespace, subject):
            latest = await grants_repo.find_any_grant(input.org, input.namespace, subject)
            if latest is None or not _active_admin(latest):
                done = await _write(latest)
            elif may_take is not None:
                # Made admin since the first read: checked before `_taking_admin` takes
                # the admin off the repository's other branches.
                may_take(latest)
    if done is None and latest is not None and _active_admin(latest):
        done = await _taking_admin(input, subject, _write)
    if done is None:
        return None
    return done[1]


async def _cascade(input: GrantsRevokeInput, taken: tuple[str, ...], *, unheld: bool) -> None:
    """The tokens the person minted lose their own grants on the namespace, once
    for all the rows taken: under each stored subject that went and the spellings
    of the subject asked for. Best-effort: the person's revoke has landed; a
    failed cascade is logged, never a 500."""
    from server.identity.app import token_grants

    try:
        await token_grants.cascade_revoke_to_created_tokens(
            input.org, input.namespace, input.subject, unheld=unheld, taken=taken
        )
    except Exception as e:  # noqa: BLE001 - the revoke itself succeeded
        log.warning(
            "token grant cascade failed for %s/%s %s: %s",
            input.org,
            input.namespace,
            input.subject,
            e,
        )


async def _taking_admin[T](
    input: GrantsRevokeInput | GrantsCreateInput,
    subject: str,
    write: Callable[[GrantState | None], Awaitable[T]],
    *,
    lowered_to: str | None = None,
) -> T:
    """A change that may take admin from `subject` (a revoke, or a lowering to
    `lowered_to`), under the repository's and the namespace's admins claims: a
    maintainer is first taken off the other branches, so when one fails the
    grant is still live and a retry redoes it all; then `write` runs under the
    grant's own claim with the grant as read there."""
    from server.code.app.index import maintainers

    org, namespace = input.org, input.namespace
    repo = await maintainers.read_repo(org, namespace)
    async with (
        maintainers.repo_admin_claims(org, repo, subject),
        admins_change(org, namespace),
    ):
        fanned_out = False
        for _ in range(_REVOKE_TRIES):
            row = await grants_repo.find_any_grant(org, namespace, subject)
            if row is not None and _active_admin(row) and not fanned_out:
                await _refuse_last_admin(input, [row])
                await maintainers.revoke_repo_maintainer(
                    org, namespace, subject, repo=repo, lowered_to=lowered_to
                )
                fanned_out = True
            async with grant_change(org, namespace, subject):
                # Read again under the claim: what was read before it may have changed.
                row = await grants_repo.find_any_grant(org, namespace, subject)
                if row is not None and _active_admin(row) and not fanned_out:
                    continue  # made admin since the first read: fan out first
                return await write(row)
    raise GrantBusyError(f"{input.subject!r} on {org}/{namespace} keeps changing; retry shortly")


def _active_admin(row: GrantState) -> bool:
    # Only an active admin row is load-bearing for ownership.
    return row.role == "admin" and (row.status or "active") == "active"


async def last_admin_taken(
    org: str, namespace: str, going: Sequence[GrantState]
) -> Literal["admin", "lasting"] | None:
    """Which last admin of (org, namespace) a change that takes `going`, admin rows of one
    person, would take: "lasting" when one of them has no expiry and no other admin
    without one stays, since an admin with an expiry ends with no further write; "admin"
    when they all have one and no admin stays; None when neither."""
    lasting = sum(row.expires_at is None for row in going)
    if lasting:
        stays = await grants_repo.count_active_admins(org, namespace, lasting=True) > lasting
        return None if stays else "lasting"
    stays = await grants_repo.count_active_admins(org, namespace) > len(going)
    return None if stays else "admin"


async def _refuse_last_admin(
    input: GrantsRevokeInput | GrantsCreateInput, going: Sequence[GrantState]
) -> None:
    """Refuse a change that takes the namespace's last admin, or its last admin whose grant
    does not expire (`last_admin_taken`), with `going` the admin rows the change takes or
    gives an expiry. The count is authoritative under `admins_change`; `revoke_grant` also
    calls it before any write, without the claim, to refuse early."""
    taken = await last_admin_taken(input.org, input.namespace, going)
    who, where = quoted_name(input.subject), quoted_name(input.namespace)
    if taken == "admin":
        raise PreconditionFailedError(
            f"{who} is the only admin of {where}; promote another member to admin first "
            "(grants.create role=admin)"
        )
    if taken == "lasting":
        raise PreconditionFailedError(
            f"{who} is the last admin of {where} whose grant does not expire; first make "
            "another member an admin with no expiry (grants.create role=admin replace=true, "
            "with no expires_at)"
        )


async def _write_revoke(
    input: GrantsRevokeInput, subject: str, row: GrantState, *, audited: bool
) -> datetime:
    """`grants.revoke`'s write, under the grant's claim. Refuses to revoke a
    namespace's last active admin. An `audited` row gets its own audit row even
    when the insert raises (marked unconfirmed): the row may have landed with
    its reply lost, and a retry would find nothing."""
    if _active_admin(row):
        await _refuse_last_admin(input, [row])
    now = datetime.now(UTC).replace(tzinfo=None)
    landed = False
    try:
        await grants_repo.insert_row(
            {
                "org": input.org,
                "namespace": input.namespace,
                "subject": subject,
                "role": row.role,
                "status": row.status or "active",
                "granted_at": now,
                "granted_by": row.granted_by,
                "revoked_at": now,
                "expires_at": row.expires_at,
                "reason": row.reason,
                "version": _version(),
            }
        )
        landed = True
    finally:
        if audited:
            await audit_stored_row(
                "grants.revoke",
                input.org,
                input.namespace,
                subject,
                named=input.subject,
                unconfirmed=not landed,
            )
    return now


# Why a grant op other than grants.create refuses an operator's subject.
PLATFORM_BY_CREATE = (
    "a grant to platform:<subject> is a platform grant, given only with grants.create, "
    "with an expiry and a reason"
)


async def handle_grants_approve(input: GrantsApproveInput) -> GrantsApproveOutput:
    """Approve or reject a pending grant. No-op if it doesn't exist. A platform grant is
    never a request (`PLATFORM_BY_CREATE`). An approval that adds a reader to a source
    read by every reader of its collection renews its acknowledgement first, read before
    the grant's claim (`collection_wide_ack.renew_for_grant`); a reject adds none. A dry
    run decides nothing."""
    from server.knowledge.app import collection_wide_ack  # it reads the source registry

    if is_platform(input.subject):
        raise ValidationError(PLATFORM_BY_CREATE)
    if input.decision == "approve" or not is_public(input.subject):
        # A reject writes no grant, so it clears a pending request under `public` too.
        enforce_principal_target(input.namespace, input.subject)
    if input.decision == "approve":
        # Before the acknowledgement's renewal: an approval refused here renews nothing.
        await _refuse_outside_org_rule(input.org, input.namespace, input.subject)
    renewal = collection_wide_ack.GrantRenewal()
    # Before every live process keeps acknowledgements an approval is neither renewed nor
    # stamped, so it reads the request only under its claim; nor is one of a subject whose
    # grant adds no person who reads, which reads no fleet.
    renewing = (
        not input.dry_run
        and input.decision == "approve"
        and collection_wide_ack.countable(input.subject)
        and await collection_wide_ack.keeping()
    )
    if input.dry_run or renewing:
        row = await grants_repo.find_any_grant(input.org, input.namespace, input.subject)
        role = None
        if row is not None and (row.status == "pending" or row.pending_role):
            role = input.role or row.pending_role or row.role
        if input.decision == "approve" and role is not None:
            # The checks that hold no claim, before the renewal: an approval they refuse
            # renews nothing. The decision runs them again under its claim.
            if row is not None and row.status != "pending":
                _refuse_approval_below(row.role, str(role), input)
            await _enforce_code_ceiling(input.org, input.namespace, str(role))
            renewal = await collection_wide_ack.renew_for_grant(
                input.org,
                input.namespace,
                input.subject,
                str(role),
                op="grants.approve",
                dry_run=input.dry_run,
                preview_sha256=input.preview_sha256,
            )
        if input.dry_run:
            return GrantsApproveOutput(
                subject=input.subject,
                namespace=input.namespace,
                decision=input.decision,
                role=role,
                decided_at=datetime.now(UTC).replace(tzinfo=None),
                **renewal.answer(),
            )
    async with grant_change(input.org, input.namespace, input.subject):
        out = await _decide_request(input)
    if renewing and out.role is not None:
        # After the approve row: a grant that landed since the renewal stamps the source,
        # and a request that appeared after the read counts every acknowledged source.
        found = renewal.found or collection_wide_ack.Widening.unread(input.namespace)
        await collection_wide_ack.stamp_written(input.org, found)
        out = out.model_copy(update=renewal.answer())
    if out.decision == "approve" and out.role == "admin":
        # Admin flows to the repository's other branches: from an operator entry to
        # all of them, from a page-added branch to standard page-added ones.
        from server.code.app.index import maintainers

        await maintainers.sync_quietly(input.org, input.namespace)
    return out


async def _decide_request(input: GrantsApproveInput) -> GrantsApproveOutput:
    """`grants.approve`'s read of the request and its write, under the grant's
    claim: a promotion or revoke landing after the read would otherwise be
    written over."""
    row = await grants_repo.find_any_grant(
        input.org,
        input.namespace,
        input.subject,
    )
    # Only a request is decided: an active grant with no pending elevation has nothing to
    # approve, and approving it with `role` would rewrite a live grant past the downgrade and
    # last-admin guards grants.create / grants.revoke apply.
    if row is None or (row.status != "pending" and not row.pending_role):
        # Raced with a concurrent revoke/approve, or nothing pending — no-op, no role.
        return GrantsApproveOutput(
            subject=input.subject,
            namespace=input.namespace,
            decision=input.decision,
            role=None,
            decided_at=datetime.now(UTC).replace(tzinfo=None),
        )

    now = datetime.now(UTC).replace(tzinfo=None)
    # Two pending shapes from namespace.join:
    #   no base access: status=pending, role IS the request.
    #   has base access: status=active, pending_role carries the elevation.
    pending_role = row.pending_role
    no_base_access = row.status == "pending"
    # The approver may answer a request with a different role ("asked for maintainer,
    # approved as reader"): `input.role` overrides what was asked; absent, the request is
    # approved as asked.
    target_role = input.role or pending_role or row.role
    if input.decision == "approve" and not no_base_access:
        _refuse_approval_below(row.role, str(target_role), input)
    await _enforce_code_ceiling(input.org, input.namespace, str(target_role))
    # granted_by on the new row is the approver, not the requester — the
    # audit trail and the "approved by …" notification need the right person.
    auth = current_auth()
    approver = (
        subject_in(auth, input.org)
        if auth is not None and auth.subject
        else row.granted_by or "admin"
    )
    if input.decision == "approve":
        await grants_repo.insert_row(
            {
                "org": input.org,
                "namespace": input.namespace,
                "subject": input.subject,
                "role": target_role,
                "status": "active",
                "pending_role": None,
                "pending_since": None,
                "granted_at": now,
                "granted_by": approver,
                "revoked_at": None,
                # An approval raises the role within the grant's expiry.
                "expires_at": row.expires_at,
                "reason": row.reason,
                "version": _version(),
            }
        )
    else:
        if no_base_access:
            # No base access → reject tombstones the whole row.
            await grants_repo.insert_row(
                {
                    "org": input.org,
                    "namespace": input.namespace,
                    "subject": input.subject,
                    "role": row.role,
                    "status": row.status or "pending",
                    "pending_role": None,
                    "pending_since": None,
                    "granted_at": now,
                    "granted_by": row.granted_by,
                    "revoked_at": now,
                    "expires_at": row.expires_at,
                    "reason": row.reason,
                    "version": _version(),
                }
            )
        else:
            # Has base access → reject clears only the request, leaving the
            # base role intact so the user isn't silently demoted.
            await grants_repo.insert_row(
                {
                    "org": input.org,
                    "namespace": input.namespace,
                    "subject": input.subject,
                    "role": row.role,
                    "status": "active",
                    "pending_role": None,
                    "pending_since": None,
                    "granted_at": now,
                    "granted_by": row.granted_by,
                    "revoked_at": None,
                    "expires_at": row.expires_at,
                    "reason": row.reason,
                    "version": _version(),
                }
            )
    return GrantsApproveOutput(
        subject=input.subject,
        namespace=input.namespace,
        decision=input.decision,
        role=target_role,
        decided_at=now,
    )


async def revoke_subject(org: str, subject: str, *, actor: str, erasure: bool = False) -> int:
    """Revoke every live grant naming `subject` in `org` (a deleted group, an
    erased user), each under its grant's claim and audited as `grants.revoke`,
    from the row read under that claim and versioned above it whatever this
    host's clock says. With `erasure` (a user erasure's revoke) the Postgres
    head keeps each row's date: one version above the row, never the clock; a
    deleted group's revoke is a writer's and is dated by the clock. Reads
    again until none is live: a grant written meanwhile is revoked too, and
    one that still stands fails the call (503) for its caller to retry. Under
    ClickHouse-only it moves the watermark once; under Postgres each revoke
    is its own transaction, with its own generation and policy bump (the lock
    every memory commit of the org waits on) and notice. Returns how many."""
    from server.core.errors import BackendUnavailableError

    revoked = 0
    attempted = False  # a write that landed but whose reply was lost still announces
    try:
        for _ in range(_REVOKE_TRIES):
            listed = await grants_repo.live_rows_of(org, subject)
            if not listed:
                return revoked
            for namespace in sorted({str(r["namespace"]) for r in listed}):
                async with grant_change(org, namespace, subject):
                    row = await grants_repo.newest_row(org, namespace, subject)
                    if row is None or row["revoked_at"] is not None:
                        continue  # revoked meanwhile
                    attempted = True
                    # An erasure blanks the reason, free text that may name the person.
                    kept = {"reason": ""} if erasure else {}
                    try:
                        await grants_repo.insert_row(
                            {**row, **kept, "revoked_at": _now(), "version": _above(row)},
                            announce=False,
                            keep_date=erasure,
                        )
                    finally:
                        # Audited even when the reply is lost: the row may have
                        # landed, and the retry would find nothing to audit.
                        await audit.emit(
                            "grants.revoke",
                            org=org,
                            namespace=namespace,
                            actor=actor,
                            subject={"subject": subject},
                        )
                revoked += 1
        if not await grants_repo.live_rows_of(org, subject):
            return revoked  # the last pass revoked the last of them
        raise BackendUnavailableError(
            f"grants of {subject!r} are still live after their revoke; retry",
            operation="grants.revoke",
        )
    finally:
        # Under Postgres each revoke moved it in its own transaction.
        if attempted and not pg.enabled():
            await grant_cache.changed(org, [subject])


async def forget_granter(org: str, granter: str) -> int:
    """Blank `granter` as the issuer of the grants it gave others (an erased
    user), each under its grant's claim from the row read there (a revoke or a
    downgrade that landed meanwhile is kept) and versioned above it: in the
    Postgres head one version above the row, never the clock, so the row keeps
    the date of its last writer. The grants themselves stay: they are the
    grantees'. Under ClickHouse-only it moves the watermark once; under
    Postgres each rewrite is its own transaction, with its own generation and
    policy bump and notice. Returns how many rows it rewrote."""
    rewritten = 0
    attempted: set[str] = set()  # announced even when a write's reply was lost
    try:
        for listed in await grants_repo.rows_granted_by(org, granter):
            namespace, subject = str(listed["namespace"]), str(listed["subject"])
            async with grant_change(org, namespace, subject):
                row = await grants_repo.newest_row(org, namespace, subject)
                if row is None or row["granted_by"] != granter:
                    continue  # rewritten meanwhile by someone else's grant
                attempted.add(subject)
                # The granter's reason goes with their name: free text that may name them.
                await grants_repo.insert_row(
                    {**row, "granted_by": "", "reason": "", "version": _above(row)},
                    announce=False,
                    keep_date=True,
                )
            rewritten += 1
    finally:
        if attempted and not pg.enabled():
            await grant_cache.changed(org, sorted(attempted))
    return rewritten


async def collections_without_reader(org: str, lineages: dict[str, list[str]]) -> set[str]:
    """The collections of `lineages` (each with its ancestors) on which no person, group,
    agent or everyone holds a live, active grant: a service account's alone opens a
    collection to no reader. One store call for every name."""
    names = sorted({name for lineage in lineages.values() for name in lineage})
    counts = await grants_repo.reader_counts(org, names)
    return {
        collection
        for collection, lineage in lineages.items()
        if not any(counts.get(name) for name in lineage)
    }


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def refuse_past(at: datetime | None) -> datetime | None:
    """A sent expiry as the row stores it (`_expiry`), refused (422) when not in the
    future."""
    expiry = _expiry(at)
    if expiry is not None and expiry <= _now():
        raise ValidationError("expires_at must be in the future")
    return expiry


def _expiry(at: datetime | None) -> datetime | None:
    """A sent expiry as the row stores it: naive UTC in whole seconds."""
    return None if at is None else to_naive_utc_second(at)


def _above(row: dict[str, Any]) -> int:
    """A version above `row`'s whatever this host's clock says."""
    return max(_version(), int(row["version"]) + 1)
