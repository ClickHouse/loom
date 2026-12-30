"""Whether a copy rule may run with nobody present, and what it reads of its source.

A consent to a schedule outlives the request that gave it, and a run with nobody
present has no token. What is left of the owner's authority is the owner's grants, the
revocation list and the directory, so `standing` decides the owner's reach of both
namespaces from those alone, by the caller's own check a request takes
(`authz.claims_reach`), and `owner_scope` what the owner reads of the source's rows by
the removals they carry, by the gate's checks of the same claims. Neither reads a token
or keeps an answer. In a run a service account requests, the gate's checks also apply
that request's audience, which can only narrow what the owner is found to read, and an
unverified read marks that request's answer as one.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Literal, NamedTuple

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

# A read whose failure leaves the owner's standing, or what the owner reads, unverified.
_UNREAD = (
    ClassificationUnavailable,
    login.SignInUnavailable,
    LoomServerError,
    ClickHouseError,  # a server error, which the client raises as the driver gave it
    aliases.TieCut,
)


class OwnerStanding(NamedTuple):
    """The owner's standing (`standing`), and where it is `ok` the claims the owner's
    grants were read under, one for each subject the gate reads them by, which
    `owner_scope` reads the source by."""

    verdict: Standing
    claims: tuple[AuthorizationClaims, ...] = ()


async def standing(
    org: str, owner: str, source: str, destination: str, consented_at: datetime
) -> Standing:
    """The first of these that holds, for the rule `owner` consented to at
    `consented_at`:

    - `unverified`: sign-in is not required here, so nothing vouches for a person, or a
      read the decision needs failed or did not read every account that names the owner
      (`aliases.whole_ties`). Never a refusal that names a cause.
    - `restricted`: the source or the destination, or a namespace the default label of
      either names, is restricted. A restricted namespace opens only to a token that
      names it or the person's own sign-in, and a run with nobody present has neither, so
      this is decided before any grant is read.
    - `owner_revoked`: the owner, under any verified spelling, is revoked outright or
      cut off after the consent, or is deactivated in the directory.
    - `owner_lost_access`: the owner's grants, read past every cache, give less than
      viewer on the source or writer on the destination, or than viewer on a namespace
      the default label of either names. The gate takes that label step on every role's
      check, so an owner without one does not read the source, or is not admitted to
      write the destination.
    - `ok`."""
    return (await owner_standing(org, owner, source, destination, consented_at)).verdict


async def owner_standing(
    org: str, owner: str, source: str, destination: str, consented_at: datetime
) -> OwnerStanding:
    """`standing`, with the claims the owner's grants were read under where it is `ok`,
    for a run to read its source by (`owner_scope`)."""
    if not settings.auth_actually_required():
        return OwnerStanding("unverified")
    try:
        return await _decided(org, owner, source, destination, consented_at)
    except _UNREAD as e:
        log.warning(
            "copy rule standing: a read failed (%s); the owner's access is unverified",
            type(e).__name__,
        )
        return OwnerStanding("unverified")


async def _decided(
    org: str, owner: str, source: str, destination: str, consented_at: datetime
) -> OwnerStanding:
    for namespace in (source, destination):
        if await directory().is_restricted(org, namespace):
            return OwnerStanding("restricted")
    # The gate's label step, which every role's check takes: no reader is admitted to a
    # namespace without every namespace its default label names, whose own default
    # labels are not applied in turn.
    labels = sorted(
        await namespace_labels.default_label(org, source)
        | await namespace_labels.default_label(org, destination)
    )
    for namespace in labels:
        if await directory().is_restricted(org, namespace):
            return OwnerStanding("restricted")
    issued_at = int(as_aware_utc(consented_at).timestamp())
    # No namespace and no role: nothing a token carries admits these claims.
    claims = AuthorizationClaims(
        subject=owner,
        org=org,
        namespaces=(),
        roles=(),
        is_service_account=False,
        issued_at=issued_at,
    )
    # The revocations are read under these spellings, so a read that may have left one
    # out is a failed read.
    with aliases.whole_ties():
        spellings = await aliases.account_spellings(org, owner, fresh=True)
    if await revocation.subjects_revoked(spellings, issued_at=issued_at, org=org):
        return OwnerStanding("owner_revoked")
    try:
        await authz.check_acted_for(claims, org)
    except authz.ActedForRefused:
        return OwnerStanding("owner_revoked")
    # Past this process's cache: the grant read asks for the owner's spellings again.
    aliases.invalidate(org, spellings)
    # The owner is an account: its grants are read under the subjects the gate reads an
    # account's by, which leave a row under `public` to the public principal.
    kept = [
        dataclasses.replace(claims, subject=subject)
        for subject in await aliases.account_grant_subjects(org, owner, tied=spellings)
    ]
    wanted = [(source, Role.VIEWER), (destination, Role.WRITER)]
    with own_write_reads():
        for namespace, role in [*wanted, *((label, Role.VIEWER) for label in labels)]:
            reaches = [await authz.claims_reach(k, org, namespace, role) for k in kept]
            if not any(reaches):
                # None of them reaches it: unverified where a read one needed failed.
                return OwnerStanding("unverified" if None in reaches else "owner_lost_access")
    return OwnerStanding("ok", tuple(kept))


async def owner_scope(
    org: str, source: str, claims: Sequence[AuthorizationClaims]
) -> LabelScope | None:
    """What the owner of a rule whose standing is `ok` reads now of the rows of `source`
    itself by the removals they carry (`namespace_labels.principal_scope`), under
    `claims`, those its standing read the owner's grants by (`OwnerStanding.claims`): a
    row whose removal lapsed is read only where the gate admits the owner to the removed
    namespace, and none that carries one while the org's removals are unread or past
    their bound. A run with nobody present reads its candidates in it, so it copies no
    row its owner does not read. None where a read failed; a scope whose removals or gate
    checks went unread is `removals_unverified`."""
    try:
        with own_write_reads():
            return await namespace_labels.principal_scope(org, source, claims)
    except _UNREAD as e:
        log.warning(
            "copy rule run: a read failed (%s); what the owner reads is unverified",
            type(e).__name__,
        )
        return None
