"""Removing a person from an org in one call (`person.remove`), and revoking a person's
grants, which SCIM's delete shares (`revoke_grants`). A person is reached under the
spellings a verified email or alias ties to them, never one only an unverified email ties,
which anyone may type at sign-up. The steps, their order and why the erasures come before
the release: docs/features/memory/retention-and-erasure.md#removing-a-person."""

from __future__ import annotations

import logging
from typing import Any

from server.auth import aliases, authz, revocation, subject_revocation
from server.auth.context import current_auth, org_wide_read_shows
from server.auth.directory import ClassificationUnavailable
from server.auth.personal_namespace import is_own_namespace
from server.core import org_admins
from server.core.errors import (
    BACKEND_NOT_NOW,
    AuthInsufficientError,
    BackendUnavailableError,
    LoomServerError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.core.principals import SERVICE_ACCOUNT, USER, has_aliases, subject_refusal
from server.erasure.app import handlers as erasure
from server.erasure.app import namespace_purge
from server.identity.api.models_person import PersonRemoveInput, PersonRemoveOutput
from server.identity.app import grants, org_admin_changes
from server.identity.app.claim_release import release_claim
from server.identity.app.org_admin import one_org, own_authority
from server.identity.app.restricted_access import note_restricted_access
from server.identity.store import grants as grants_repo
from server.identity.store import namespaces as namespaces_repo
from server.memory.app.provenance import writer_actor
from server.observability import audit
from server.settings import settings

log = logging.getLogger(__name__)

_REASON = "person removed"
# What a refusal before the releases asks for: a removal sent again finds what it left.
_AGAIN = "send the removal again"


async def _person_of(org: str, subject: str) -> str | None:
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


async def _spellings(org: str, person: str) -> list[str]:
    """`person` and each spelling a verified email or a verified alias ties to them
    (`aliases.verified_tie`), with an address's lower case, as a revocation keys it. Never
    one only an unverified email ties: anyone may type an address at sign-up. Raises when
    the directory cannot be read."""
    tied, _ = await aliases.verified_tie(org, person)
    return list(dict.fromkeys([*tied, *(s.lower() for s in tied if "@" in s)]))


async def member(org: str, subject: str) -> tuple[str, list[str]]:
    """The person `subject` names in `org` (`_person_of`) and their spellings
    (`_spellings`): whom an org admin's removal and revocation reach. A subject no person
    spells is refused (422), and so is one that resolves to such a spelling: a revocation of
    an `sa:` name holds in every org. A trusted caller is refused (403), and a name nobody
    in the org holds answers 404."""
    _refuse_non_person(subject)
    _refuse_trusted_callers([subject])
    person = await _person_of(org, subject)
    if person is None:
        raise NotFoundError(f"{quoted_name(subject)} holds nothing in org {quoted_name(org)}")
    names = await _spellings(org, person)
    # Checked as resolved too: the reads match a name in any case, and what they return is
    # what gets revoked.
    for name in names:
        if not has_aliases(name.lower()):
            raise ValidationError(
                f"{quoted_name(subject)} names {quoted_name(name)}, which is no person: a "
                "platform admin revokes a service account by its name",
                field="subject",
            )
    _refuse_trusted_callers(names)
    return person, names


def _refuse_non_person(subject: str) -> None:
    """Refuse (422) a subject no person spells, in any case."""
    lowered = subject.lower()
    if lowered.startswith(SERVICE_ACCOUNT):
        raise ValidationError(
            "a service account is no person: its tokens end with the removal of the person "
            "who made it, or a platform admin revokes it by its name",
            field="subject",
        )
    if lowered.startswith(USER):
        raise ValidationError(
            "an end user is no member of the org: erase their rows with erasure.request, "
            "scope_type user_id",
            field="subject",
        )
    if subject_refusal(subject) or not has_aliases(lowered):
        raise ValidationError(
            f"{quoted_name(subject)} names no person: send their subject, or an email "
            "verified for their account",
            field="subject",
        )


def _refuse_trusted_callers(names: list[str]) -> None:
    """Refuse a trusted caller (`LOOM_TRUSTED_CALLERS`): its token is of no one org, and a
    revocation in one org refuses such a token in every org (`revocation.token_scope`)."""
    trusted = {s.lower() for s in settings.trusted_callers_set}
    for name in names:
        if name.lower() in trusted:
            raise AuthInsufficientError(
                f"{quoted_name(name)} is a trusted caller of the deployment, whose token acts "
                "in every org: only a platform admin revokes it"
            )


async def revoke_grants(org: str, subject: str, *, by: str) -> int:
    """Revoke every grant `subject` holds in `org` under each spelling a verified email or
    alias ties to it (`_spellings`), and return how many. SCIM's delete runs it
    (`account_lifecycle.bind_grants`)."""
    return await _revoke_grants(org, await _spellings(org, subject), by)


async def _revoke_grants(org: str, names: list[str], by: str) -> int:
    """Revoke the grants stored under any of `names` in any case: a grant read folds a
    subject's case, while a revocation rewrites each row under the spelling it holds."""
    revoked = 0
    for stored in await grants_repo.grant_spellings_in_org(org, names):
        revoked += await grants.revoke_subject(org, stored, actor=by)
    return revoked


async def handle_remove(input: PersonRemoveInput) -> PersonRemoveOutput:
    """Remove a person from the org in one call. Only an org admin of the org on a token
    its principal uses itself removes one (`own_authority`). The org's last org admin is
    refused (409 `PRECONDITION_FAILED`, `reason: "last_org_admin"`), and an erasure that did
    not complete answers 503 before the release after it runs. A refusal once the removal
    started carries the `erasure_ids` and `released` it finished."""
    org = input.org
    one_org(org)
    own_authority(org)
    actor = writer_actor("admin")
    person, names = await member(org, input.subject)
    # Read before anything changes: the release blanks the owner that finds them.
    own, shared = await _owned(org, names)
    # A dry run sends nothing, so its refusal asks for no removal.
    await _refuse_unread(org, own, None if input.dry_run else _AGAIN)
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
        try:
            await _run_steps(org, person, names, own, admin_rows, actor, out, input.erase_rows)
        except LoomServerError as e:
            # What finished before it stopped, which the receipts and the audit hold too.
            e.extra.update(erasure_ids=list(out.erasure_ids), released=list(out.released))
            raise
    # The shared namespaces that keep what they wrote: their own go with the removal.
    left, out.memories_written_left_truncated = await erasure.written_left(
        "person.remove", org, person, spellings=sorted({n.lower() for n in names})
    )
    if left is not None:
        left = [w for w in left if w.namespace not in out.erased_namespaces]
    out.memories_written_left = left
    return out


async def _run_steps(
    org: str,
    person: str,
    names: list[str],
    own: list[str],
    admin_rows: list[str],
    actor: str,
    out: PersonRemoveOutput,
    erase_rows: bool,
) -> None:
    """Run the removal's steps in order, filling `out` as each one finishes, so that a
    refusal part way leaves in `out` what completed before it."""
    out.org_admin_revoked = await _revoke_org_admin(org, admin_rows, actor)
    done = await _revoke_up_to_now(org, names, actor)
    out.grants_revoked = await _revoke_grants(org, names, actor)
    if own:
        out.erasure_ids.append(await _erase_own(org, own, actor, _AGAIN))
    if erase_rows:
        out.erasure_ids.append(await _erase_rows(org, person, actor))
    # The account's release unties the person's email from them once it rewrote the row,
    # even if it then fails, so from the releases on a 503, and the 403 of a hidden
    # namespace, asks for a removal of each spelling.
    again = _resend(names)
    if own:
        done = await _release_own(org, own, names, actor, out, again)
    # A token the person got after the first cutoff (a sign-in before the release, or one an
    # upstream minter issued) may have registered a namespace, been given a personal one or
    # been granted one since the reads above: revoke and read again. Once, without waiting:
    # another replica applies the last revocation at its next successful refresh, so what
    # such a token makes there after this read is left to a repeat of the removal
    # (docs/architecture/security.md#removing-a-person).
    try:
        out.grants_revoked += await _revoke_grants(org, names, actor)
        found, out.shared_owned = await _owned(org, names)
    except Exception as e:  # re-raised as 503 naming the removals that finish it
        log.exception("person.remove: the second read in org %s failed", log_value(org))
        # The dashboard shows this message as it is, so it names no wire field.
        raise BackendUnavailableError(
            "the second revocation of the person's grants or the second read of their "
            f"namespaces did not finish: {again}",
            reason="removal_unfinished",
        ) from e
    new = [ns for ns in found if ns not in own]
    if new:
        await _refuse_unread(org, new, again)
        out.erasure_ids.append(await _erase_own(org, new, actor, again))
        out.erased_namespaces = [*own, *new]
        done = await _release_own(org, new, names, actor, out, again)
    # The last revocation counts what the first one ended too.
    out.sessions = sum(d.sessions for _, d in done)
    out.tokens = sum(d.tokens for _, d in done)


def _resend(names: list[str]) -> str:
    """A removal to send again for each of `names`, naming an address once whatever its
    case, since a removal finds its subject in any case. Once the person's account is
    released, a removal of one spelling no longer reaches what another holds."""
    first: dict[str, str] = {}
    for name in names:
        first.setdefault(name.lower(), name)
    each = "each of " if len(first) > 1 else ""
    return f"{_AGAIN} for {each}" + ", ".join(map(quoted_name, first.values()))


async def _erase_own(org: str, own: list[str], actor: str, again: str) -> str:
    """Erase the person's own namespaces `own` in one erasure: its id, once it completed
    (`_completed`). Any failure before the erasure answered answers the 503 of
    `_erasure_failed`, a refusal too: its authorization reads what `_refuse_unread` just
    read, so it refuses only when that read changed, and a resend reads it again."""
    try:
        erased = await namespace_purge.erase_namespaces(
            org, own, requester=actor, external=True, answers_its_id=True
        )
    except Exception as e:  # re-raised as 503 naming the removal that finishes it
        raise _erasure_failed(org, ", ".join(map(quoted_name, own)), again, e) from e
    return _completed(erased.erasure_id, erased.status, again)


async def _erase_rows(org: str, person: str, actor: str) -> str:
    """Erase what was filed under `person` as an end user (`erase_user`): its id, once it
    completed (`_completed`). Its refusals (4xx) go out as they are, since each names its
    own remedy (a 409 `too_many_spellings` asks for a release first); any other failure, a
    store's 503 too, answers the 503 of `_erasure_failed`."""
    try:
        erased = await erasure.erase_user(org, person, requester=actor)
    except Exception as e:  # a refusal goes out as it is, the rest as a 503
        if isinstance(e, LoomServerError) and e.status_code < 500:
            raise
        what = f"what was filed under {quoted_name(person)} as an end user"
        raise _erasure_failed(org, what, _AGAIN, e) from e
    return _completed(erased.erasure_id, erased.status, _AGAIN)


def _erasure_failed(org: str, what: str, again: str, cause: Exception) -> BackendUnavailableError:
    """The 503 of the erasure of `what`, which failed before it answered: it ends with
    `again` and keeps the cause's wait (or 1 s), `operation` and `outcome_unknown`. Called
    while `cause` is handled, so the log keeps its words and reason."""
    extra = cause.extra if isinstance(cause, LoomServerError) else {}
    log.exception(
        "person.remove: the erasure of %s in org %s failed, reason %s",
        log_value(what),
        log_value(org),
        log_value(extra.get("reason") or "none"),
    )
    # The dashboard shows this message as it is, so it names no wire field; the cause's
    # own text, which can ask for some other step, and its reason stay in the log above.
    return BackendUnavailableError(
        f"the erasure of {what} failed before it answered, so the release after it did not "
        f"run: {again}",
        operation=extra.get("operation") or "",
        outcome_unknown=bool(extra.get("outcome_unknown")),
        reason="removal_unfinished",
        retry_after_s=extra.get("retry_after_s") or 1,
    )


async def _release_own(
    org: str,
    own: list[str],
    names: list[str],
    actor: str,
    out: PersonRemoveOutput,
    again: str,
) -> list[tuple[str, subject_revocation.Revoked]]:
    """Release each of the person's own namespaces `own`, adding each that had a row to
    `out.released`, then revoke `names` again: that revocation. A failed release's 503
    names `again`, the resend that finds the namespaces left."""
    auth = current_auth()
    unreleased: str | None = None  # the namespace whose release is under way
    try:
        for ns in own:
            # Releasing revokes every grant on it: an act that administers its access.
            await note_restricted_access(
                auth, op="person.remove", org=org, namespace=ns, transport="op"
            )
            unreleased = ns
            if await _release(org, ns, actor, again):
                out.released.append(ns)
            unreleased = None
    finally:
        # Until the release their password and single sign-on link still signed them in
        # after the first cutoff: a cutoff taken now ends those tokens too. Taken when a
        # release fails as well, since a retry may find no one.
        revoked = await _revoke_after_release(org, names, actor, unreleased)
    return revoked


async def _release(org: str, namespace: str, actor: str, again: str) -> bool:
    """Release `namespace` (`release_claim`): whether it had a row. Any failure answers 503
    naming `again` and `/v1/admin/claim_release`: a release cut off after it rewrote the
    row has not ended the tokens of the bots registered on the namespace, and no repeat of
    the removal finds the namespace again, only a release of it."""
    try:
        released = await release_claim(
            org=org, namespace=namespace, reason=_REASON, actor_subject=actor
        )
    except Exception as e:  # re-raised as 503 naming how to finish the release
        # The 503 drops the cause, so the log keeps it.
        log.exception(
            "person.remove: the release of %s/%s failed", log_value(org), log_value(namespace)
        )
        name = quoted_name(namespace)
        # The dashboard shows this message as it is, so it names no wire field.
        raise BackendUnavailableError(
            f"the release of {name} in org {quoted_name(org)} did not finish: {again}, and "
            f"unless a removal's answer names {name} among the namespaces it released, "
            f"release {name} with /v1/admin/claim_release (the dashboard's Release a "
            "namespace claim, on the Users page), or the tokens of its bots keep it until "
            "they expire",
            reason="removal_unfinished",
        ) from e
    return released is not None


async def _revoke_up_to_now(
    org: str, names: list[str], actor: str
) -> list[tuple[str, subject_revocation.Revoked]]:
    """Revoke `names` in `org` up to the current time, never outright, as the org admin's
    revoke_subject: no request lifts a revocation, so an outright one would bar their
    spellings from the org for good."""
    return await subject_revocation.revoke_spellings(
        org, names, by=actor, reason=_REASON, at=revocation.from_now_on()
    )


async def _revoke_after_release(
    org: str, names: list[str], actor: str, unreleased: str | None
) -> list[tuple[str, subject_revocation.Revoked]]:
    """Revoke again after the releases. If this fails, answer one 503 that names a removal
    for each of `names`, the revocation a platform admin runs and, when `unreleased` is
    set, the release the org admin finishes."""
    try:
        return await _revoke_up_to_now(org, names, actor)
    except Exception as e:  # re-raised as 503 naming who ends the tokens
        log.exception(
            "person.remove: the revocation after the release in org %s failed", log_value(org)
        )
        where = quoted_name(org)
        resend = _resend(names)
        # Keyed to the answers, not to a 404: a removal of the handle that still finds the
        # email revokes it too, and its release can leave the email's own removal a 404.
        # Up to now, as the removal revokes: the host command revokes outright without a
        # cutoff, and with one it leaves their service and connected accounts working.
        by_platform_admin = (
            f"a platform admin revokes in org {where}, up to the current time with "
            "/v1/admin/revoke_subject as the removal's revocation does, each spelling that no "
            "removal's answer names among those it revoked (Deprovisioning without SCIM, in "
            "the single sign-on guide)"
        )
        # The dashboard shows these messages as they are, so they name no wire field.
        if unreleased is None:
            message = (
                "the revocation after the release did not finish, so a token the person "
                f"got by signing in after the first revocation may still work: {resend}, "
                f"and {by_platform_admin}"
            )
        else:
            name = quoted_name(unreleased)
            message = (
                f"the release of {name} in org {where} did not finish, nor did the "
                "revocation after it, so a token the person got by signing in after the "
                f"first revocation may still work: {resend}; unless a removal's answer names "
                f"{name} among the namespaces it released, release {name} with "
                "/v1/admin/claim_release (the dashboard's Release a namespace claim, on the "
                "Users page), or the tokens of its bots keep it until they expire; and "
                f"{by_platform_admin}"
            )
        raise BackendUnavailableError(message, reason="removal_unfinished") from e


async def _owned(org: str, names: list[str]) -> tuple[list[str], list[str]]:
    """The namespaces of `org`, in any state, owned under one of `names`, in two lists: the
    person's own places, which the removal erases (the namespace Loom provisioned for them,
    `personal-…`, the one single sign-on gave them, `u-…`, and the account namespace named
    after them), and the shared namespaces they own, which stay the org's."""
    own: list[str] = []
    accounts: list[str] = []
    shared: list[str] = []
    for ns, owner in await namespaces_repo.owned_by(org, names):
        if owner == ns:  # an account claimed at sign-up names itself as its owner
            accounts.append(ns)
        elif is_own_namespace(ns):
            own.append(ns)
        else:
            shared.append(ns)
    # Accounts are released last: the release clears the contact email that ties the
    # person's other spellings, which a retry reads to find their other namespaces.
    return own + accounts, shared


async def _refuse_unread(org: str, namespaces: list[str], again: str | None) -> None:
    """Refuse a removal whose erasure would cover a namespace the caller's org-wide read
    does not show: a restricted namespace the org admin holds no grant on. Checked before
    any step, and for an own namespace the second read finds, before its erasure; each
    refusal ends with `again`, the resend that finds it. The org admin opens one only
    through a grant of its own, and an erasure it could not read the receipt of would
    answer no receipt. A check that could not be read answers 503 with the cause's wait, or
    1 s, and `reason: "removal_unfinished"`, whose words the dashboard shows as they are, so
    they name no wire field. A dry run passes no `again`: it changed nothing, so its 503 has
    no reason and may be resent, and its refusals ask for no removal. With auth off nothing
    is hidden."""
    auth = current_auth()
    if auth is None:
        return
    gate = authz.CachedGate(auth, org)
    # What a removal's refusals ask for; a dry run's are a read's, which a client resends.
    resend = f"; {again}" if again else ""
    then = f", then {again}" if again else ""
    reason = "removal_unfinished" if again else ""
    retryable = None if again else True
    for ns in namespaces:
        wait = 1
        try:
            shown = await org_wide_read_shows(gate, ns)
        except ClassificationUnavailable as e:
            raise BackendUnavailableError(
                f"the repository registry could not be read{resend}",
                operation="code_repos",
                reason=reason,
                retryable=retryable,
            ) from e
        except BACKEND_NOT_NOW as e:  # a grant map or the label state, down, busy or slow
            # The 503 below keeps only the cause's wait, so the log keeps the cause.
            log.exception(
                "person.remove: the read check of %s/%s failed", log_value(org), log_value(ns)
            )
            shown = None
            wait = e.extra.get("retry_after_s") or 1
        if shown is None:
            raise BackendUnavailableError(
                f"whether this caller reads {quoted_name(ns)} could not be read{resend}",
                reason=reason,
                retry_after_s=wait,
                retryable=retryable,
            )
        if not shown:
            raise AuthInsufficientError(
                f"the person's own namespace {quoted_name(ns)} is restricted: grant yourself "
                f"access to it first{then}"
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


def _completed(erasure_id: str, status: str, again: str) -> str:
    """`erasure_id`, once its saga completed. One that failed, handed what was left to
    recovery near its deadline, or could not write its row, answers 503, ending with
    `again`, before the release after it runs: the release blanks the owner and the
    address its resumed steps read."""
    if status != "completed":
        raise BackendUnavailableError(
            f"erasure {erasure_id} is {status}, so the release after it did not run: read it "
            f"with erasure.status, then {again}",
            reason="erasure_unfinished",
            retry_after_s=30,
        )
    return erasure_id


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
