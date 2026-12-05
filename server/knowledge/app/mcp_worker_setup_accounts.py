"""Show a collection member the worker profiles they can link an account on, and their own.

A page lists, in (worker_id, profile_digest) order after the cursor, the profiles the
routes file provisions for the org that the collection actively approves with a mode the
provision still allows, each with the caller's own account on it. A profile the
collection does not approve, and every other subject's account, stays out. The cursor is
the last key shown; a next page exists exactly when another such profile follows it."""

from uuid import UUID

from server.auth.context import current_auth
from server.core.diagnostics import private_work
from server.knowledge.api.models_worker_setup import (
    WorkerAccountChoice,
    WorkerAccountsInput,
    WorkerAccountsOutput,
    WorkerProfileCursor,
)
from server.knowledge.app.mcp_worker_approval import WorkerSetupRefused, require_worker_member
from server.knowledge.app.mcp_worker_routes import ProfileKey, WorkerProfile, WorkerRoutes
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.domain.mcp_worker_setup import MAX_WORKER_PROFILE_PAGE
from server.knowledge.store import pg_mcp_worker_approvals as approvals

type _Found = dict[ProfileKey, tuple[WorkerProfile, bool, approvals.MemberApproval]]


async def handle_worker_accounts(input: WorkerAccountsInput) -> WorkerAccountsOutput:
    with private_work():
        auth = current_auth()
        if auth is None:
            return WorkerAccountsOutput(status="denied")
        try:
            subject = await require_worker_member(auth, input.org, input.namespace)
            # Routes run only under the Postgres authority, fixed for the process, so they
            # alone say whether approvals and accounts can be read.
            routes = current_routes()
            if routes is None:
                return WorkerAccountsOutput(status="unavailable")
            found = await _read(input, routes, subject)
            # The reads may outlast a revocation or the source worker runtime stopping:
            # answer only what the caller could still read when they ended.
            if await require_worker_member(auth, input.org, input.namespace) != subject:
                return WorkerAccountsOutput(status="denied")
            if current_routes() is not routes:
                return WorkerAccountsOutput(status="unavailable")
        except WorkerSetupRefused:
            return WorkerAccountsOutput(status="denied")
    return _page(found, limit=input.limit)


async def _read(input: WorkerAccountsInput, routes: WorkerRoutes, subject: str) -> _Found:
    """Up to `limit` + 1 approved profiles after the cursor. The provision is read in
    pages, and each page's approvals in one statement, until one more than a page is found
    or the provision ends."""
    after = (input.after.worker_id, input.after.profile_digest) if input.after else None
    found: _Found = {}
    while True:
        items, more = routes.provisioned_page(input.org, after=after, limit=MAX_WORKER_PROFILE_PAGE)
        if not items:
            return found
        provision = {
            (worker, profile.digest): (profile, enrolls) for worker, profile, enrolls in items
        }
        rows = await approvals.member_page(
            input.org,
            input.namespace,
            subject,
            provisioned=tuple((*key, _bits(profile)) for key, (profile, _) in provision.items()),
            limit=input.limit + 1 - len(found),
        )
        found |= {key: (*provision[key], row) for key, row in rows.items()}
        if len(found) > input.limit or not more:
            return found
        after = (items[-1][0], items[-1][1].digest)


def _bits(profile: WorkerProfile) -> int:
    return sum(bit for mode, bit in approvals.MODE_BITS.items() if mode in profile.modes)


def _page(found: _Found, *, limit: int) -> WorkerAccountsOutput:
    keys = sorted(found)
    shown = keys[:limit]
    last = shown[-1] if len(keys) > limit else None
    return WorkerAccountsOutput(
        status="ok",
        profiles=[_choice(key, *found[key]) for key in shown],
        next_page=WorkerProfileCursor(worker_id=last[0], profile_digest=last[1]) if last else None,
    )


def _choice(
    key: tuple[UUID, str],
    profile: WorkerProfile,
    enrolls: bool,
    approval: approvals.MemberApproval,
) -> WorkerAccountChoice:
    """The approval within what the provision still allows, as the administrator's list
    shows it, and the caller's own account."""
    modes = [
        mode
        for mode, bit in approvals.MODE_BITS.items()
        if mode in profile.modes and approval.modes & bit
    ]
    account = approval.account
    return WorkerAccountChoice(
        worker_id=key[0],
        profile_digest=key[1],
        approved_modes=modes,
        approved_team_access=bool(modes and approval.team_access and profile.team_access),
        enrollment_configured=enrolls,
        account_linked=account is not None and account.active,
        connection_id=account.connection_id if account is not None else None,
        connection_generation=str(account.generation) if account is not None else "0",
    )
