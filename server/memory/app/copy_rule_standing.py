"""Whether a copy rule may run with nobody present, and what it reads of its source.

A consent to a schedule outlives the request that gave it, and a run with nobody
present has no token. What is left of the owner's authority is the owner's grants, the
revocation list and the directory, so `standing` decides the owner's reach of both
namespaces from those alone, by the caller's own check a request takes
(`authz.claims_reach`), and `owner_scope` what the owner reads of the source's rows by
the removals they carry. Neither reads a token or request state, and neither keeps an
answer.
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import datetime
from typing import Literal

from clickhouse_connect.driver.exceptions import ClickHouseError

from server.auth import aliases, authz, login, namespace_labels, revocation
from server.auth.directory import ClassificationUnavailable, directory
from server.auth.jwt import AuthorizationClaims
from server.core.ch import own_write_reads
from server.core.datetimes import as_aware_utc
from server.core.errors import LoomServerError
from server.core.label_scope import LabelScope
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

Standing = Literal["ok", "restricted", "owner_revoked", "owner_lost_access", "unverified"]


async def standing(
    org: str, owner: str, source: str, destination: str, consented_at: datetime
) -> Standing:
    """The first of these that holds, for the rule `owner` consented to at
    `consented_at`:

    - `unverified`: sign-in is not required here, so nothing vouches for a person, or a
      read the decision needs failed or did not read every account that names the owner
      (`aliases.whole_ties`). Never a refusal that names a cause.
    - `restricted`: the source or the destination is restricted. A restricted namespace
      opens only to a token that names it or the person's own sign-in, and a run with
      nobody present has neither, so this is decided before any grant is read. A source
      with a default label stands as any other: a copy out of it carries the label.
    - `owner_revoked`: the owner, under any verified spelling, is revoked outright or
      cut off after the consent, or is deactivated in the directory.
    - `owner_lost_access`: the owner's grants, read past every cache, give less than
      viewer on the source or writer on the destination, or than viewer on a namespace
      the source's default label names: the gate admits no reader to the source without
      those, so the owner does not read it.
    - `ok`."""
    if not settings.auth_actually_required():
        return "unverified"
    try:
        return await _decided(org, owner, source, destination, consented_at)
    except (
        ClassificationUnavailable,
        login.SignInUnavailable,
        LoomServerError,
        ClickHouseError,  # a server error, which the client raises as the driver gave it
        aliases.TieCut,
    ) as e:
        log.warning(
            "copy rule standing: a read failed (%s); the owner's access is unverified",
            type(e).__name__,
        )
        return "unverified"


async def _decided(
    org: str, owner: str, source: str, destination: str, consented_at: datetime
) -> Standing:
    for namespace in (source, destination):
        if await directory().is_restricted(org, namespace):
            return "restricted"
    issued_at = int(as_aware_utc(consented_at).timestamp())
    claims = _claims(org, owner, issued_at)
    # The revocations are read under these spellings, so a read that may have left one
    # out is a failed read.
    with aliases.whole_ties():
        spellings = await aliases.account_spellings(org, owner, fresh=True)
    if await revocation.subjects_revoked(spellings, issued_at=issued_at, org=org):
        return "owner_revoked"
    try:
        await authz.check_acted_for(claims, org)
    except authz.ActedForRefused:
        return "owner_revoked"
    # Past this process's cache: the grant read asks for the owner's spellings again.
    aliases.invalidate(org, spellings)
    kept = await _kept(org, owner, claims, tied=spellings)
    # The gate's label step: no reader reads the source without every namespace its
    # default label names, whose own default labels are not applied in turn.
    labels = sorted(await namespace_labels.default_label(org, source))
    wanted = [(source, Role.VIEWER), (destination, Role.WRITER)]
    with own_write_reads():
        for namespace, role in [*wanted, *((label, Role.VIEWER) for label in labels)]:
            reaches = [await authz.claims_reach(k, org, namespace, role) for k in kept]
            if not any(reaches):
                # None of them reaches it: unverified where a read one needed failed.
                return "unverified" if None in reaches else "owner_lost_access"
    return "ok"


async def owner_scope(org: str, owner: str, source: str, consented_at: datetime) -> LabelScope:
    """What `owner`, the owner of a rule whose standing is `ok`, reads now of the rows of
    `source` itself by the removals they carry (`namespace_labels.principal_scope`), under
    the claims `standing` reads the owner's grants by: a row whose removal lapsed is read
    only where the gate admits the owner to the removed namespace, and none that carries
    one while the org's removals are unread. A run with nobody present reads its
    candidates in it, so it copies no row its owner does not read. A read that fails
    raises."""
    claims = _claims(org, owner, int(as_aware_utc(consented_at).timestamp()))
    with own_write_reads():
        return await namespace_labels.principal_scope(org, source, await _kept(org, owner, claims))


def _claims(org: str, owner: str, issued_at: int) -> AuthorizationClaims:
    """The claims the owner's grants are read by: the owner's subject and org, issued at
    `issued_at`, the consent's unix second. No namespace and no role: nothing a token
    carries admits them."""
    return AuthorizationClaims(
        subject=owner,
        org=org,
        namespaces=(),
        roles=(),
        is_service_account=False,
        issued_at=issued_at,
    )


async def _kept(
    org: str, owner: str, claims: AuthorizationClaims, *, tied: list[str] | None = None
) -> list[AuthorizationClaims]:
    """`claims` under each subject the gate reads the grants of `owner`, an account, by
    (`aliases.account_grant_subjects`, with its spellings `tied` where the caller read
    them), which leave a row under `public` to the public principal."""
    subjects = await aliases.account_grant_subjects(org, owner, tied=tied)
    return [dataclasses.replace(claims, subject=subject) for subject in subjects]
