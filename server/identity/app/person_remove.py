"""Removing a person from an org in one call (`person.remove`), and revoking a person's
grants, which SCIM's delete shares (`revoke_grants`).

An org admin of the org removes the person on its own token. The person is named by the
subject the org stores or by an email verified for their account, and reached under each
spelling a verified email or a verified alias ties to them (`spellings`). An address that
only an unverified email ties is no spelling of theirs: anyone may type one at sign-up, so
no step reaches another person's tokens, grants or namespaces through it. The steps run in
this order, and a retry repeats each one harmlessly:

1. the person's org admin rows are revoked, under each spelling; the org's last org admin
   is refused before anything is done;
2. their tokens and sign-in sessions in the org end under each spelling, which also stops
   their connected accounts and revokes the tokens they made there
   (`subject_revocation.revoke_spellings`);
3. every grant they hold is revoked, under each spelling in any case;
4. their own namespaces are erased in one `namespace_list` saga, and with `erase_rows` the
   rows filed under their user id in a `user_id` saga, each with its own receipt; a saga
   that did not complete answers 503 and nothing is released;
5. their own namespaces are released (`claim_release.release_claim`).

The `user_id` saga reaches every spelling the directory ties to the user, an unverified
email too (`saga_steps.folded_spellings`), so `erase_rows` is refused before any step while
an unverified email ties the person to an address: those rows may be another person's. That
covers a self-signup account's own email, unverified until a link verifies it.

The erasures run before the release: the release blanks the owner that finds the person's
own namespaces and the email that ties their spellings, which a retry and a resumed saga
read. What the person wrote into shared namespaces stays the org's content, and so do the
shared namespaces they own, under their name until an org admin gives each another owner;
the answer names both (`memories_written_left`, `shared_owned`). With `dry_run` the call
answers what it would revoke and erase and changes nothing.
"""

from __future__ import annotations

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
    PreconditionFailedError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.core.principals import SERVICE_ACCOUNT, USER, has_aliases, subject_refusal
from server.erasure.app import handlers as erasure
from server.erasure.app import namespace_purge
from server.erasure.app.saga_steps import folded_spellings
from server.identity.api.models_person import PersonRemoveInput, PersonRemoveOutput
from server.identity.app import grants, org_admin_changes
from server.identity.app.claim_release import release_claim
from server.identity.app.org_admin import one_org
from server.identity.store import grants as grants_repo
from server.identity.store import namespaces as namespaces_repo
from server.memory.app.provenance import writer_actor
from server.observability import audit
from server.settings import settings

_REASON = "person removed"


async def person_of(org: str, subject: str) -> str | None:
    """The person `subject` names in `org`, as the org stores their subject: for an email,
    the login handle of the person holding it as a verified alias or of the account it is
    verified for (`aliases.verified_handles`), else the owner of an active row or the
    subject of a live grant that is `subject` in any case (`grants.listed_subject`); None
    when nobody is. An email verified for two accounts is refused (409): either may be the
    person."""
    if "@" in subject:
        handles = await aliases.verified_handles(org, subject)
        if len(handles) > 1:
            raise PreconditionFailedError(
                f"{quoted_name(subject)} is verified for {len(handles)} accounts: send the "
                "login handle of the one to remove, as admin.users lists it",
                reason="ambiguous_email",
            )
        if handles:
            return handles[0]
    return await grants.listed_subject(org, subject)


async def spellings(org: str, person: str) -> list[str]:
    """`person` and each spelling a verified email or a verified alias ties to them
    (`aliases.verified_tie`), with an address's lower case, as a revocation keys it. Never
    one only an unverified email ties: anyone may type an address at sign-up. Raises when
    the directory cannot be read."""
    tied, _ = await aliases.verified_tie(org, person)
    return list(dict.fromkeys([*tied, *(s.lower() for s in tied if "@" in s)]))


def refuse_deployment_names(names: list[str]) -> None:
    """Refuse an org admin's revocation of a trusted caller (`LOOM_TRUSTED_CALLERS`): a
    revocation in one org also refuses the name's tokens of no one org, in every org
    (`revocation.token_scope`), and a trusted caller's token is one, acting for people of
    every org."""
    trusted = {s.lower() for s in settings.trusted_callers_set}
    for name in names:
        if name.lower() in trusted:
            raise AuthInsufficientError(
                f"{quoted_name(name)} is a trusted caller of the deployment, whose token acts "
                "in every org: only a platform admin revokes it"
            )


async def revoke_grants(org: str, subject: str, *, by: str) -> int:
    """Revoke every grant `subject` holds in `org` under each of its `spellings`, and
    return how many. SCIM's delete runs it (`account_lifecycle.bind_grants`)."""
    return await _revoke_grants(org, await spellings(org, subject), by)


async def _revoke_grants(org: str, names: list[str], by: str) -> int:
    """Revoke the grants stored under any of `names` in any case: a grant read folds a
    subject's case, while a revocation rewrites each row under the spelling it holds."""
    revoked = 0
    for stored in await grants_repo.grant_spellings_in_org(org, names):
        revoked += await grants.revoke_subject(org, stored, actor=by)
    return revoked


async def handle_remove(input: PersonRemoveInput) -> PersonRemoveOutput:
    """Remove a person from the org in one call: the org's last org admin is refused (409
    `PRECONDITION_FAILED`, `reason: "last_org_admin"`), a name nobody in the org holds
    answers 404, and an erasure that did not complete 503 with nothing released."""
    org = input.org
    actor = _remover(org)
    person = await _person(org, input.subject)
    names = await spellings(org, person)
    refuse_deployment_names(names)
    if input.erase_rows:
        await _refuse_unverified_ties(org, person, names)
    # Read before anything changes: the release blanks the owner that finds them.
    own, shared = await owned(org, names)
    await _refuse_unread(org, own)
    admin_rows = await _org_admin_rows(org, person, names)
    out = PersonRemoveOutput(
        org=org,
        subject=person,
        org_admin_revoked=bool(admin_rows),
        subjects=names,
        sessions=0,
        tokens=0,
        grants_revoked=0,
        released=[],
        erased_namespaces=own,
        shared_owned=shared,
        erasure_ids=[],
    )
    if not input.dry_run:
        out.org_admin_revoked = await _revoke_org_admin(org, admin_rows, actor)
        done = await subject_revocation.revoke_spellings(org, names, by=actor, reason=_REASON)
        out.sessions = sum(d.sessions for _, d in done)
        out.tokens = sum(d.tokens for _, d in done)
        out.grants_revoked = await _revoke_grants(org, names, actor)
        if own:
            erased = await namespace_purge.erase_namespaces(
                org, own, requester=actor, external=True
            )
            out.erasure_ids.append(_completed(erased))
        if input.erase_rows:
            erased = await namespace_purge.erase_user(org, person, requester=actor)
            out.erasure_ids.append(_completed(erased))
        out.released = [
            ns
            for ns in own
            if await release_claim(org=org, namespace=ns, reason=_REASON, actor_subject=actor)
        ]
    left = await _written_left(org, person, names, own)
    out.memories_written_left, out.memories_written_left_truncated = left
    return out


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
    """The person `subject` names in `org` (`person_of`): a subject no person spells is
    refused (422), and one nobody in the org holds answers 404."""
    if subject.startswith(SERVICE_ACCOUNT):
        raise ValidationError(
            "a service account is no person: its tokens end with the removal of the person "
            "who made it, or a platform admin revokes it by its name",
            field="subject",
        )
    if subject.lower().startswith(USER):
        raise ValidationError(
            "an end user is no member of the org: erase their rows with erasure.request, "
            "scope_type user_id",
            field="subject",
        )
    if subject_refusal(subject) or not has_aliases(subject):
        raise ValidationError(
            f"{quoted_name(subject)} names no person: send their subject, or an email "
            "verified for their account",
            field="subject",
        )
    person = await person_of(org, subject)
    if person is None:
        raise NotFoundError(f"{quoted_name(subject)} holds nothing in org {quoted_name(org)}")
    return person


async def _refuse_unverified_ties(org: str, person: str, names: list[str]) -> None:
    """Refuse `erase_rows` (409) while the directory ties `person` to a spelling outside
    `names` by an unverified email: the `user_id` saga reaches each spelling the directory
    ties (`saga_steps.folded_spellings`), and anyone may type an address at sign-up. A
    self-signup account's own email stays unverified until a link verifies it."""
    verified = {n.lower() for n in names}
    unverified = [s for s in await folded_spellings(org, person) if s not in verified]
    if unverified:
        # The dashboard shows this message as it is, so it names no wire field.
        raise PreconditionFailedError(
            f"{quoted_name(unverified[0])} is tied to {quoted_name(person)} only by an email "
            "nobody verified, and erasing the rows filed under their user id would erase "
            "those filed under it too: remove them without erasing those rows",
            reason="unverified_email",
        )


async def owned(org: str, names: list[str]) -> tuple[list[str], list[str]]:
    """The namespaces of `org`, in any state, owned under one of `names`, in two lists: the
    person's own places, which the removal erases (the account namespace named after them,
    the namespace Loom provisioned for them, `personal-…`, and the one single sign-on gave
    them, `u-…`), and the shared namespaces they own, which stay the org's."""
    own: list[str] = []
    shared: list[str] = []
    for ns, owner in await namespaces_repo.owned_by(org, names):
        # An account claimed at sign-up is the row that names itself as its owner.
        (own if is_own_namespace(ns) or owner == ns else shared).append(ns)
    return own, shared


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


async def _org_admin_rows(org: str, person: str, names: list[str]) -> list[str]:
    """The live org admin rows of `org` held under any of `names` in any case, each as
    stored; the org's last org admin is refused (`org_admins.last_admin`) when every live
    row is the person's. None where the deployment or the org keeps no org admin rows."""
    if not org_admins.kept():
        return []
    try:
        await org_admin_changes.org_here(org, asked="the removal")
    except NotFoundError:  # no directory row: the org holds no org admin rows
        return []
    held = await org_admins.admins(org)
    folded = {n.lower() for n in names}
    theirs = sorted(s for s in held if s.lower() in folded)
    if theirs and len(theirs) == len(held):
        raise org_admins.last_admin(org, person)
    return theirs


async def _revoke_org_admin(org: str, rows: list[str], actor: str) -> bool:
    """Revoke each of the person's org admin `rows`, refusing the org's last one, and
    record it as `org.admin.remove` does: whether this call revoked any."""
    revoked = False
    for subject in rows:
        try:
            if await org_admin_changes.remove(org, subject, actor, keep_one=True):
                revoked = True
        except NotFoundError:  # revoked since it was read
            continue
    return revoked


def _completed(out: Any) -> str:
    """The erasure id of a saga that completed. One that failed, or handed what was left
    to recovery near its deadline, answers 503 before anything is released: the release
    blanks the owner and the address its resumed steps read."""
    if out.status != "completed":
        raise BackendUnavailableError(
            f"erasure {out.erasure_id} is {out.status}, so nothing was released: read it with "
            "erasure.status, then send the removal again",
            reason="erasure_unfinished",
            retry_after_s=30,
        )
    return str(out.erasure_id)


async def _written_left(
    org: str, person: str, names: list[str], own: list[str]
) -> tuple[list[Any] | None, bool]:
    """The shared namespaces that hold memories the person wrote under one of `names`
    (`erasure.written_left`), without their own namespaces."""
    spelled = sorted({n.lower() for n in names})
    left, truncated = await erasure.written_left("person.remove", org, person, spellings=spelled)
    if left is not None:
        left = [w for w in left if w.namespace not in own]
    return left, truncated


def audit_subject(input: PersonRemoveInput, response: Any) -> dict[str, Any]:
    """What the `person.remove` audit row records: the call, with the person as the org
    stores their subject, the counts of each step and the erasure ids, whose receipts
    erasure.status reads. A dry run's row holds `dry_run` true and what the call would do."""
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
