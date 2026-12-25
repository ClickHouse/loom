"""Removing a person from an org in one call (`person.remove`), and ending their access
(`end_access`), whose grant step SCIM's delete shares (`revoke_grants`).

An org admin of the org removes the person on its own token. The steps run in this order,
and a retry repeats each one harmlessly:

1. the person's org admin row is revoked; the org's last org admin is refused before
   anything is done;
2. their tokens and sign-in sessions in the org end, under every spelling the directory
   pairs with them, which also stops their connected accounts and revokes the tokens they
   made there (`subject_revocation.revoke_in_org`);
3. every grant they hold is revoked, under each spelling;
4. their own namespaces are erased in one `namespace_list` saga, and with `erase_rows` the
   rows filed under their user id in a `user_id` saga, each with its own receipt;
5. their own namespaces are released (`claim_release.release_claim`).

The erasures run before the release: the release blanks the owner that finds the person's
own namespaces and the email that ties their spellings, so a retry after a failure in
between still finds both. What the person wrote into shared namespaces stays the org's
content; the answer names where (`memories_written_left`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from server.auth import aliases, authz, subject_revocation
from server.auth.context import current_auth, org_wide_read_shows
from server.auth.directory import ClassificationUnavailable
from server.auth.personal_namespace import is_own_namespace
from server.core import org_admins
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    NotFoundError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.core.principals import has_aliases, subject_refusal
from server.erasure.app import handlers as erasure
from server.erasure.app import namespace_purge
from server.identity.api.models_person import PersonRemoveInput, PersonRemoveOutput
from server.identity.app import grants, org_admin_changes
from server.identity.app.claim_release import release_claim
from server.identity.app.org_admin import one_org
from server.identity.store import namespaces as namespaces_repo
from server.memory.app.provenance import writer_actor
from server.observability import audit
from server.settings import settings

_REASON = "person removed"


@dataclass(frozen=True, slots=True)
class Ended:
    """What `end_access` ended: the spellings revoked, the sign-in sessions and the tokens
    the person made that the revocation ends, and the grants revoked."""

    subjects: list[str]
    sessions: int
    tokens: int
    grants: int


async def end_access(org: str, subject: str, *, by: str) -> Ended:
    """End `subject`'s access to `org`: revoke their tokens and sign-in sessions there under
    every spelling the directory pairs with them, which stops their connected accounts and
    revokes the tokens they made, then revoke every grant they hold. It never refuses, the
    org's last org admin included. Raises when a store fails; a retry finishes it."""
    done = await subject_revocation.revoke_in_org(org, subject, by=by, reason=_REASON)
    return Ended(
        subjects=[s for s, _ in done],
        sessions=sum(d.sessions for _, d in done),
        tokens=sum(d.tokens for _, d in done),
        grants=await revoke_grants(org, subject, by=by),
    )


async def revoke_grants(org: str, subject: str, *, by: str) -> int:
    """Revoke every grant `subject` holds in `org`, under each spelling the directory pairs
    with it (`aliases.spellings`), and return how many. A grant is keyed by the spelling it
    was written under, so each is revoked as stored."""
    revoked = 0
    for spelling in await aliases.spellings(org, subject):
        revoked += await grants.revoke_subject(org, spelling, actor=by)
    return revoked


async def handle_remove(input: PersonRemoveInput) -> PersonRemoveOutput:
    """Remove a person from the org in one call: the org's last org admin is refused (409
    `PRECONDITION_FAILED`, `reason: "last_org_admin"`) and a name nobody in the org holds
    answers 404."""
    org = input.org
    actor = _remover(org)
    person = await _person(org, input.subject)
    # Read before anything changes: the release blanks the owner that finds them.
    spellings = await aliases.spellings(org, person)
    own = await own_namespaces(org, spellings)
    await _refuse_unread(org, own)
    org_admin_revoked = await _revoke_org_admin(org, person, actor)
    ended = await end_access(org, person, by=actor)
    erasure_ids = []
    if own:
        erasure_ids.append(await _erase_namespaces(org, own, actor))
    if input.erase_rows:
        erasure_ids.append(await _erase_user(org, person, actor))
    left, truncated = await erasure.written_left("person.remove", org, person)
    if left is not None:
        left = [w for w in left if w.namespace not in own]
    released = [
        ns
        for ns in own
        if await release_claim(org=org, namespace=ns, reason=_REASON, actor_subject=actor)
    ]
    return PersonRemoveOutput(
        org=org,
        subject=person,
        org_admin_revoked=org_admin_revoked,
        subjects=ended.subjects,
        sessions=ended.sessions,
        tokens=ended.tokens,
        grants_revoked=ended.grants,
        released=released,
        erased_namespaces=own,
        erasure_ids=erasure_ids,
        memories_written_left=left,
        memories_written_left_truncated=truncated,
    )


def _remover(org: str) -> str:
    """The caller's actor, where it may remove a person from `org`: an org admin of `org`
    on a token its principal uses itself (`authz.org_reach`), never a platform admin, one
    of another org, or a scoped, delegated or impersonated token. With auth off there is no
    caller to check."""
    one_org(org)
    auth = current_auth()
    if auth is None and not settings.auth_actually_required():
        return writer_actor("admin")
    if auth is None or not authz.org_reach(auth, org):
        raise AuthInsufficientError(
            f"removing a person from org {quoted_name(org)} needs an org admin of it signed "
            "in itself"
        )
    return writer_actor()


async def _person(org: str, subject: str) -> str:
    """The person `subject` names in `org`, as the org stores their subject: the owner of an
    active row or the subject of a live grant (`grants.listed_subject`). A subject no person
    spells is refused, and one nobody in the org holds answers 404."""
    if subject_refusal(subject) or not has_aliases(subject):
        raise ValidationError(
            f"{quoted_name(subject)} is no person's subject: a service account's tokens are "
            "revoked by their name, an end user's rows erased by erasure.request with "
            "scope_type user_id",
            field="subject",
        )
    person = await grants.listed_subject(org, subject)
    if person is None:
        raise NotFoundError(f"{quoted_name(subject)} holds nothing in org {quoted_name(org)}")
    return person


async def own_namespaces(org: str, spellings: list[str]) -> list[str]:
    """The namespaces of `org`, in any state, that are the person's own place and owned
    under one of `spellings`: the account namespace named after them, the namespace Loom
    provisioned for them (`personal-…`) and the one single sign-on gave them (`u-…`). A
    shared namespace they own stays the org's."""
    rows = await namespaces_repo.owned_by(org, spellings)
    # An account claimed at sign-up is the row that names itself as its owner.
    return sorted(ns for ns, owner in rows if is_own_namespace(ns) or owner == ns)


async def _refuse_unread(org: str, namespaces: list[str]) -> None:
    """Refuse, before any step, a removal whose erasure would cover a namespace the caller's
    org-wide read does not show: a restricted namespace the org admin holds no grant on.
    The org admin opens one only through a grant of its own, and an erasure it could not
    read the receipt of would answer no receipt. With auth off nothing is hidden."""
    auth = current_auth()
    if auth is None:
        return
    gate = authz.CachedGate(auth, org)
    for ns in namespaces:
        try:
            shown = await org_wide_read_shows(gate, ns)
        except ClassificationUnavailable as e:
            raise BackendUnavailableError(
                "the repository registry could not be read", operation="code_repos"
            ) from e
        if shown is None:
            raise BackendUnavailableError(
                f"whether this caller reads {quoted_name(ns)} could not be read; retry"
            )
        if not shown:
            raise AuthInsufficientError(
                f"the person's own namespace {quoted_name(ns)} is restricted: grant yourself "
                "access to it first, then remove the person"
            )


async def _revoke_org_admin(org: str, person: str, actor: str) -> bool:
    """Revoke the person's org admin row, refusing the org's last one, and record it as
    `org.admin.remove` does; False when they held none or the deployment keeps none."""
    if not org_admins.kept():
        return False
    try:
        await org_admin_changes.org_here(org, asked="the removal")
        return await org_admin_changes.remove(org, person, actor, keep_one=True)
    except NotFoundError:  # no directory row or no org admin row: nothing to revoke
        return False


async def _erase_namespaces(org: str, namespaces: list[str], actor: str) -> str:
    """One `namespace_list` erasure of the person's own namespaces, as the org admin's
    `erasure.request` runs it, the external backends included."""
    out = await namespace_purge.erase_namespaces(org, namespaces, requester=actor, external=True)
    return out.erasure_id


async def _erase_user(org: str, person: str, actor: str) -> str:
    """Today's user erasure of the person, `erasure.request` with scope_type user_id."""
    out = await namespace_purge.erase_user(org, person, requester=actor)
    return out.erasure_id


def audit_subject(input: PersonRemoveInput, response: Any) -> dict[str, Any]:
    """What the `person.remove` audit row records: the call, with the person as the org
    stores their subject, the counts of each step and the erasure ids, whose receipts
    erasure.status reads."""
    keys = (
        "subject",
        "org_admin_revoked",
        "sessions",
        "tokens",
        "grants_revoked",
        "released",
        "erasure_ids",
    )
    return {**audit.input_subject(input), **{k: response.get(k) for k in keys}}
