"""Revoking a subject: what `loom revoke-token` and `POST /v1/admin/revoke_subject`
share, so the two cannot drift.

A subject is revoked in one org (`revocation.subject_key`), since a subject name is unique
only within an org. Outright, its row refuses that org's tokens whose `sub` is the subject,
the tokens it made there or that descend from one of its tokens (their `creator` and
`parent_subjects`), and every refresh of its sign-in sessions there. Up to an instant, a
cutoff does the same for what was issued before it, so a later sign-in works; it is written
beside that row (`revocation.record_cutoff`), so whatever that row says stays in force.
Every mint and refresh reads revocations from their store, so neither makes the subject a
token it refuses. The tokens it ends are then marked revoked in their token lists, freeing
their names, as a SCIM deactivation does (`service_accounts.revoke_created_by`).

`record` writes the revocation (or finds one that already covers it) and
`finish` counts and marks what it ends and audits it: a failure in `record`
wrote nothing unless its error says `outcome_unknown`, one in `finish` left the
revocation in force.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from server.auth import revocation
from server.core.datetimes import as_aware_utc
from server.core.errors import BackendUnavailableError, LoomServerError
from server.core.listed_names import quoted_name
from server.core.principals import has_aliases, org_of_end_user_revocation
from server.observability import audit

log = logging.getLogger(__name__)


def cutoff(issued_before: datetime) -> datetime:
    """The cutoff that ends every token issued before `issued_before` on any
    replica: its second, and a clock running ahead of the one that read it. An
    instant ahead of this one counts as now: a cutoff later than the replicas'
    clocks would refuse sign-ins still to come."""
    at = revocation.past_every_token_before(as_aware_utc(issued_before))
    return min(at, revocation.from_now_on())


async def unknown_org_refusal(org: str, subject: str) -> str:
    """'' when a revocation of `subject` in `org` can end tokens, else why it cannot, so
    that it is refused rather than answered as done. An `sa:` name and an end user's key
    keep their own key in any org (`revocation.keeps_own_key`), so they get ''. A blank,
    `-` or `*` org names no one org, and an org this deployment does not know holds no
    account. An org is known when the configuration names it, a namespace of it is
    registered (on a cell too), or the org directory of a deployment with no router holds
    it in any state (`org_admins.local`), since a deleted org's erasure took its
    namespaces but not its tokens. Raises 503 when the org cannot be looked up."""
    from server.auth import identity_index, local_orgs
    from server.core import cell, org_admins

    if revocation.keeps_own_key(subject):
        return ""
    if org in cell.ORG_FREE:
        return f"org {quoted_name(org)} names no one org: pass the subject's org"
    try:
        if (
            org in cell.configured_orgs_here()
            or await identity_index.holds_registry_rows(org)
            or (org_admins.local() and await local_orgs.recorded(org))
        ):
            return ""
    except LoomServerError:
        raise
    except Exception as e:  # re-raised as 503: an org not looked up revokes nothing
        raise BackendUnavailableError(f"org {quoted_name(org)} could not be looked up") from e
    return (
        f"this deployment knows no org {quoted_name(org)}, so a revocation there would refuse "
        "no token: check the name (a token of an org that holds nothing yet is revoked by its "
        "jti)"
    )


async def audit_revocation(
    row: dict[str, Any],
    *,
    token_id: str,
    kind: str,
    by: str,
    org: str,
    scim: bool = False,
    **extra: Any,
) -> None:
    """The durable record of a revocation: identifiers only, never token
    material. `org` is where it is recorded: the org a subject's revocation holds in, '-'
    for the deployment, an end user's own org for theirs."""
    await audit.emit(
        "token.revoked",
        org=org,
        namespace="-",
        actor=by,
        subject={
            "matched_claim": kind,
            "token_id": token_id,
            "scim": scim,
            "issued_before": row["issued_before"],
            "expires_at": row["expires_at"],
            "reason": row["reason"],
            **extra,
        },
    )


@dataclass(frozen=True, slots=True)
class Revoked:
    """A subject revoked for good: the row in force for the request (written
    now, or `kept`, an earlier one that already covered it), whether the subject
    is now revoked `outright` (by that row, or one beside it) or else the
    `cutoff` in force across its revocations, how many of its sign-in sessions
    it ends, and how many tokens it made (directly or through its tokens) it
    ends, each now listed revoked."""

    row: dict[str, Any]
    kept: bool
    outright: bool
    cutoff: datetime | None
    sessions: int
    tokens: int


async def record(
    subject: str, *, org: str, by: str, reason: str = "", at: datetime | None = None
) -> tuple[dict[str, Any], bool]:
    """Revoke `subject` in `org` for good ('' for every org): outright (`at` None), on its
    key there (`revocation.subject_key`), unless that key already revokes it outright for
    good; or up to the cutoff `at` (from `cutoff`), on the cutoff key beside it, unless that
    key already holds a later cutoff. The subject's row is never touched by a cutoff, so an
    outright revocation stays, a time-boxed one until it lapses. Returns the row in force
    for the request and whether it was there already. Raises when the revocation cannot be
    written: nothing was written, unless the error says `outcome_unknown` (a commit whose
    answer was lost), and then a second call finds the row or writes it."""
    subject = subject.strip()  # as `revocation.revoke` keys it
    if at is not None:
        return await revocation.record_cutoff(
            subject, org=org, issued_before=at, reason=reason, revoked_by=by
        )
    key = revocation.subject_key(org, subject)
    async with revocation.subject_change(key):
        current = await revocation.stored(key)
        if (
            current is not None
            and current["issued_before"] is None
            and revocation.never_lapses(current)
        ):
            revocation.remember_row(current)
            return current, True
        return await revocation.revoke(subject, org=org, reason=reason, revoked_by=by), False


async def finish(subject: str, row: dict[str, Any], kept: bool, *, by: str, org: str) -> Revoked:
    """After `record`: stop the connected accounts the subject's revocations end, count
    the sign-in sessions they end (a logout or a refusal ended some already; one refreshed
    since a cutoff lives on), mark revoked the tokens they end, and audit it in `org`. All
    of them in the org `row` holds in alone (an end user's connections in the org its key
    names), else in every org. Raises, the revocation in force all the same, when marking
    the tokens did not finish; run again, it finishes and answers the same counts."""
    from server.auth import oauth_store, service_accounts
    from server.auth.account_lifecycle import stop_connections

    subject = subject.strip()
    held_in = revocation.in_org_of(str(row["jti"]))
    outright, in_force, sessions, tokens = False, None, 0, 0
    try:
        # Its own row, the cutoff's and SCIM's, and with an org its rows there.
        revoked = await revocation.cutoffs([subject], org=held_in)
        # A revocation in one org reaches the connections there alone, an end user's key
        # those of the org it names: the same name in another org is another account. One
        # for every org reaches each org's, each judged by the revocations in its own org.
        within = held_in or org_of_end_user_revocation(subject) or None
        await stop_connections([subject], respect_cutoff=True, org=within)
        if subject in revoked:
            at = revoked[subject]
            outright = at is None
            in_force = None if at is None else datetime.fromtimestamp(at, UTC)
            families = await oauth_store.session_families(subject, org=held_in)
            killed = [
                family
                for family, newest in families.items()
                if revocation.kills(at, newest) and not revocation.is_revoked(family)
            ]
            sessions = len(killed) - len(await _ended_before(killed))
        made = await service_accounts.revoke_created_by([subject], revoked_by=by, org=held_in)
        tokens = len(made)
    finally:  # a revocation that landed is recorded, even if the marking did not finish
        end_user_org = org_of_end_user_revocation(subject)
        await audit_revocation(
            row,
            token_id=subject,
            kind="subject",
            by=by,
            org=end_user_org or org,
            sessions=sessions,
            tokens=tokens,
            kept=kept,
        )
    return Revoked(
        row=row, kept=kept, outright=outright, cutoff=in_force, sessions=sessions, tokens=tokens
    )


async def _ended_before(families: list[str]) -> set[str]:
    """Those of `families` a logout, a replay or a refusal ended earlier, whose
    revocation rows lapsed: an ended key outlives every refresh-token grant
    `session_families` reads (oauth._ended_key_until). An unreadable read counts
    none, so an outage can only raise the count, never stop the revocation."""
    from server.auth import claims, oauth

    try:
        return await oauth.store.ended_families(families)
    except claims.Busy as e:
        log.warning("revocation: could not read whether %d sessions ended: %s", len(families), e)
        return set()


async def revoke_subject(
    subject: str, *, by: str, org: str, reason: str = "", at: datetime | None = None
) -> Revoked:
    """`record` in `org` then `finish`. The caller has checked
    `principals.revocation_refusal`."""
    row, kept = await record(subject, org=org, by=by, reason=reason, at=at)
    return await finish(subject, row, kept, by=by, org=org)


async def revoke_in_org(
    org: str, subject: str, *, by: str, reason: str = "", at: datetime | None = None
) -> list[tuple[str, Revoked]]:
    """`revoke_subject` in `org` for `subject`, every spelling `org`'s directory
    pairs with it, its email verified or not (`aliases.spellings`), and each stored
    handle that is the subject in another case, both folded as `lowerUTF8` folds them,
    with or without an address (`aliases.account_handles`, a second directory read): an
    email (and its lower case) reaches the login handle of the account naming it, a
    handle its email, and a token carries its handle as stored, which the token check
    reads by exact subject. Raises, revoking nothing, when the directory cannot be
    read. A subject that more pairs name than that read takes is revoked as written,
    an email under its lower case too, under each spelling, as stored, of the accounts
    that hold it as their handle or verified email (the same read of the verified pairs
    alone; past its bound too, under none of them) and under those handles, and under
    no other spelling the directory pairs with it; a subject that more stored handles
    than `aliases.WHOLE_TIE_ROWS` are in another case is revoked under its spellings
    and the first of those handles in order. Either call then raises
    `aliases.TooManySpellings`, which names what it revoked."""
    from server.auth.aliases import (
        TooManySpellings,
        account_handles,
        spellings,
        written_spellings,
    )

    subject = subject.strip()
    over: TooManySpellings | None = None
    try:
        reached = await spellings(org, subject)
    except TooManySpellings as e:
        over = e
        try:
            reached = await spellings(org, subject, verified_only=True)
        except TooManySpellings:
            reached = written_spellings(subject)
    if has_aliases(subject):
        # A handle that stores no address is in no pair, the read of the pairs folds ASCII
        # letters alone, and the verified pairs leave out a handle whose every pair is
        # unverified.
        handles, more = await account_handles(org, subject)
        reached += [h for h in handles if h not in reached]
        if more and over is None:
            over = TooManySpellings()
    completed = await revoke_spellings(org, reached, by=by, reason=reason, at=at)
    if over is not None:
        over.revoked = tuple(s for s, _ in completed)
        raise over
    return completed


async def revoke_spellings(
    org: str, subjects: list[str], *, by: str, reason: str = "", at: datetime | None = None
) -> list[tuple[str, Revoked]]:
    """`revoke_subject` in `org` for each of `subjects`: every revocation is recorded
    before any is finished, and the first error is raised once each was tried."""
    recorded = []
    errors = []
    for s in subjects:
        try:
            recorded.append((s, await record(s, org=org, by=by, reason=reason, at=at)))
        except Exception as e:  # noqa: BLE001 — finish every revocation that was recorded
            errors.append(e)
    completed = []
    for s, (row, kept) in recorded:
        try:
            completed.append((s, await finish(s, row, kept, by=by, org=org)))
        except Exception as e:  # noqa: BLE001 — audit every recorded spelling before raising
            errors.append(e)
    if errors:
        raise errors[0]
    return completed
