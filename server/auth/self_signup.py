"""Browser-driven namespace self-signup endpoint.

Gated by `LOOM_SELF_SIGNUP=open`, except for a sign-up through an org admin's invitation
link (`invite`), which needs no setting. When enabled, any caller reaching
`POST /v1/auth/self-signup` can claim a namespace they choose, as a password
account, and gets the sign-in session a password sign-in starts
(`oauth.password_session`). Its token carries:
    sub        = the namespace name (caller's identity going forward)
    org        = settings.self_signup_org (a request naming another is refused), or
                 with `invite` the link's org
    namespaces = [<the namespace>]
    roles      = ['writer']: a name a setting or a grant empowers cannot
                 be claimed (`refuse_empowered`)
    sid        = the session, which the dashboard refreshes and ends at sign-out

For trusted-network deployments where reachability is the access
boundary. Hardened deployments should front this with a federated
upstream that mints short-lived Loom JWTs from verified identity claims.

With `invite`, the account is made under the email the invitation was made for, and takes
the invitation's role in the same request (`SignupInvites`). Single sign-on closes this way
in too.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Protocol, Self
from urllib.parse import urlencode

import idna
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, model_validator

from server.auth import namespace_rows, oauth, org_host, pg_service_accounts, tenancy
from server.auth.attempts import Attempts, client_address, known_over
from server.auth.claim_codes import hash_claim_code_off_loop
from server.auth.directory import directory
from server.auth.grant_claims import account_change
from server.auth.jwt import mint_token
from server.auth.login import session_refused
from server.auth.passwords import (
    PASSWORD_MAX_LENGTH,
    PASSWORD_MIN_LENGTH,
    hash_password_off_loop,
)
from server.core import (
    absorbs_here,
    governance_journal,
    grant_cache,
    leases,
    mode_steps,
    pg,
    pg_grants,
    pg_registry,
    write_deadline,
)
from server.core.ch import decision_reads, get_client, sequential_reads, set_query_tag
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import BackendUnavailableError, GrantBusyError, SelfSignupDisabledError
from server.core.grant_sql import refuse_undecided
from server.core.listed_names import quoted_name
from server.core.principals import is_public
from server.settings import settings

router = APIRouter()

_EMAIL_ATOM = r"(?:[a-z0-9!#$%&'*+/=?^_`{|}~-]|[^\x00-\x7f])+"
_SIGNUP_EMAIL_LOCAL = re.compile(rf"{_EMAIL_ATOM}(?:\.{_EMAIL_ATOM})*")


@pg_registry.landing()
async def provision_account(
    *,
    org: str,
    namespace: str,
    subject: str,
    contact_email: str,
    password_hash: str = "",
    description: str = "",
    tags: list[str] | None = None,
    ch: Any = None,
    index_role: str = "member",
    owner_grant: bool = True,
) -> None:
    """Create a loom.namespaces row + the owner's admin self-grant.

    Shared by self-signup (password), OIDC JIT provisioning (no password),
    agent self-signup (the claim code's hash, which only the claim takes), the auth-off default
    namespace and the personal-namespace auto-claim, so the account shape
    can't drift. password_hash="" = no password sign-in. `ch` defaults to
    the server's client. An account with a contact email gets its row in the router's
    email-to-org index first (`identity_index.account_added`), as `index_role`: `owner`
    for an org's first owner, '' for a caller that posted it already. Under Postgres the
    registry write waits for its mirror row after the grant, or at the end of the caller's
    `pg_registry.landing()`. `owner_grant=False` writes the row alone: a namespace no
    subject administers (the security canary's).
    """
    from server.auth import identity_index

    ch = ch or get_client()
    now = naive_utc_now_seconds()
    async with identity_index.bounded():
        if index_role:
            await identity_index.account_added(
                contact_email, org, role=index_role, verified=not password_hash
            )
        row = {
            "org": org,
            "namespace": namespace,
            "owner_email": subject,
            "contact_email": contact_email,
            "password_hash": password_hash,
            "description": description,
            "tags": list(tags or []),
            "active": True,
            "conflict_threshold": None,
            "retention_days": 0,
            "warm_days": 0,
            "visibility": "private",
            "classification": "standard",
            "join_policy": "inherit",
            "created_at": now,
            "updated_at": now,
        }
        await namespace_rows.write(org, [row], ch=ch)
    if owner_grant:
        await insert_owner_grant(org, namespace, subject, ch=ch)


async def insert_owner_grant(org: str, namespace: str, subject: str, *, ch: Any = None) -> None:
    """The owner's admin self-grant a provisioned account starts with."""
    row = {
        "org": org,
        "namespace": namespace,
        "subject": subject,
        "role": "admin",
        "granted_at": naive_utc_now_seconds(),
        "granted_by": subject,
        "revoked_at": None,
        "expires_at": None,
        "reason": "",
        "version": time.time_ns(),
    }
    await _write_grant(row, ch or get_client())


async def _write_grant(row: dict[str, Any], ch: Any, subjects: list[str] | None = None) -> None:
    if pg.enabled():
        pg_grants.refuse([row])  # refuses an undecided row too
    else:
        refuse_undecided([row])

    async def write() -> None:
        if pg.enabled():
            await pg_grants.write([row])
            return
        await ch.insert(
            "loom.namespace_grants",
            [row],
            settings={"async_insert": 0, "wait_for_async_insert": 1},
        )
        await grant_cache.changed(row["org"], subjects)

    await governance_journal.governed_write("loom.namespace_grants", [row], write)


class SelfSignupInput(BaseModel):
    namespace: Annotated[str, Field(min_length=1, max_length=128)]
    # settings.self_signup_org, the only org a sign-up without `invite` may name; with
    # `invite`, the link's org, sent with it. Bounded as a sign-in's org.
    org: Annotated[str, Field(max_length=2048)] | None = None
    # Needed without `invite`; with it the account takes the invitation's email, and one
    # sent must be that one.
    email: Annotated[str, Field(max_length=320)] = ""
    # argon2id-hashed before storage; repr=False keeps it out of logs and tracebacks
    password: Annotated[
        str, Field(min_length=PASSWORD_MIN_LENGTH, max_length=PASSWORD_MAX_LENGTH, repr=False)
    ]
    # Served and ignored, and named in the answer's `ignored_args`: the sign-up's token is a
    # session's, which lasts `oauth_access_token_ttl_seconds` and refreshes.
    ttl_days: int | None = None
    # An invitation link's secret and the namespace it names
    # (`/spaces#invite=<secret>&org=<org>&namespace=<namespace>`), sent together.
    invite: Annotated[str, Field(max_length=128, repr=False)] = ""
    invite_namespace: Annotated[str, Field(max_length=128)] = ""

    @model_validator(mode="after")
    def _link_or_email(self) -> Self:
        # Refused before any claim: an empty email would key every such sign-up's email
        # claim alike. Its shape is checked with the account (`valid_signup_email`).
        if self.invite or self.invite_namespace:
            if not (self.invite and self.invite_namespace and self.org):
                raise ValueError("an invitation link's secret, namespace and org are sent together")
        elif not self.email.strip():
            raise ValueError("an email is needed without an invitation link")
        return self


class SelfSignupOutput(BaseModel):
    # The session's access token, and the refresh token that replaces it at `/oauth/token`
    # (client `loom-dashboard`) and ends the session at `/oauth/revoke`, as a sign-in's.
    token: str = Field(repr=False)
    refresh_token: str = Field(repr=False)
    namespace: str
    org: str
    subject: str
    namespaces: list[str] = []
    # When the access token ends (UTC); the refresh token outlives it.
    expires_at: datetime | None = None
    ignored_args: list[str] = []
    # With `invite`: whether the server saw the account hold at least the invitation's role.
    # False: the account was made but is not known to hold it; keep the link and accept it
    # signed in, and the server answers the role or that the link admits nobody now.
    invite_accepted: bool = False


class SignupInvites(Protocol):
    """The invitations a sign-up through a link reads and spends
    (`server.identity.app.invites.LinkSignups`), handed in by the composition root
    (`server.wiring`)."""

    async def email(self, org: str, namespace: str, secret: str) -> str:
        """The email the invitation `secret` to `namespace` was made for; 404 when there is
        none."""
        ...

    async def sign_up(self, input: SelfSignupInput, org: str, handle: str) -> tuple[int, bool]:
        """Spend the link for the account `handle`, make the account (`make_account`), then
        give it the invitation's role: `make_account`'s answer, and whether the account took
        the role."""
        ...


_invites: SignupInvites | None = None


def use_invites(invites: SignupInvites) -> None:
    global _invites
    _invites = invites


def _wired_invites() -> SignupInvites:
    if _invites is None:
        raise BackendUnavailableError("invitations are not wired in this process")
    return _invites


def admits(org: str) -> bool:
    """Whether self-signup itself makes accounts in `org`."""
    return settings.self_signup_served() and org == settings.self_signup_org


def _signup_gate(*, invited: bool = False) -> None:
    """The two doors self-signup checks before doing anything (shared by the
    human and the agent routes); with an invitation link, `invites.LinkSignups`
    decides the second by the link's maker."""
    # One way in: when the deployment is configured for SSO, identity comes from
    # the IdP (JIT-provisioned on first login). Leaving password self-signup open
    # would be an SSO bypass — so the single oidc toggle closes it.
    if settings.oauth_login_provider == "oidc":
        raise HTTPException(
            status_code=404,
            detail={
                "code": "SELF_SIGNUP_SSO",
                "message": "this deployment uses SSO; sign in via your identity provider",
            },
        )
    if not invited and not settings.self_signup_served():
        raise SelfSignupDisabledError(
            "self-signup is off; ask the operator to set "
            "LOOM_SELF_SIGNUP=open or to mint you a token via the CLI"
        )


async def _org_signup_gate(org: str) -> None:
    """An org whose people sign in through its own identity provider takes no sign-up
    (`login.sso_only_refusal`)."""
    from server.auth.login import sso_only_refusal

    if refusal := await sso_only_refusal(org):
        raise HTTPException(status_code=404, detail={"code": "SELF_SIGNUP_SSO", "message": refusal})


async def _wait_for_absorb(org: str, limit: Attempts, address: str) -> None:
    """With no router under the ClickHouse authority (`org_admins.local`), a sign-up with no
    invitation link waits (503) while an absorb begun here brings `org` and has not landed
    it: each of the absorb's passes deletes the org's rows here as its own copies
    (`absorbs_here`). Read before the per-address limit, so a resend after the wait spends
    none of it, and skipped for an address this process saw over the limit, which `limit`
    then refuses with no store read. Under the Postgres authority a pass refuses the rows of
    its orgs it finds rather than deleting them, and a cell runs no pass. A link reads no
    claim, so a made-up one learns nothing of its org: a live invitation is a row of its org
    here, which an absorb's checks refuse."""
    from server.core import org_admins

    if not org_admins.local() or known_over(limit, address):
        return
    if await absorbs_here.unlanded(get_client(), [org]):
        raise BackendUnavailableError(
            f"an absorb from another deployment brings org {quoted_name(org)} here and has "
            "not landed it: sign up once it lands",
            operation="org_directory",
            retry_after_s=60,
            retryable=True,  # nothing was written
        )


@router.post("/v1/auth/self-signup", response_model=SelfSignupOutput)
async def self_signup(input: SelfSignupInput, request: Request) -> SelfSignupOutput:
    set_query_tag("auth.self_signup")  # these routes are not under the transports
    _signup_gate(invited=bool(input.invite))
    org = _link_org(input.org or "") if input.invite else signup_org(input.org)
    await _org_signup_gate(org)
    namespace = claimable_namespace(input.namespace)
    address = client_address(request)
    if not input.invite:
        await _wait_for_absorb(org, human_signups, address)
    if not await human_signups.allow(address):
        raise _rate_limited(f"at most {HUMAN_SIGNUPS_PER_HOUR} sign-ups per address per hour")
    if input.invite:
        await _check_link(input, org)
    # A cell signs up only into an org it holds (no principal yet: nothing places one),
    # checked after the per-address limit so a refused sign-up costs a counted attempt.
    write_deadline.start()  # before the check that admits the org
    await tenancy.ensure_held(org, None)
    accepted = False
    if input.invite:
        since, accepted = await _wired_invites().sign_up(input, org, namespace)
    else:
        since = await make_account(input, org, namespace)
    out = await _signed_in(input, org, namespace, since, client_address(request))
    out.invite_accepted = accepted
    return out


def _link_org(named: str) -> str:
    """The org a sign-up through an invitation link makes its account in: the link's, which
    the request names. On an org host only the host's org, as a password sign-in there
    reads only its accounts (`login.password_org`)."""
    host = org_host.current()
    if host and named != host:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "SIGNUP_ORG_FIXED",
                "message": f"this address signs up accounts in org {quoted_name(host)} only: "
                "open the invitation link at its own org's address",
            },
        )
    return named


async def _check_link(input: SelfSignupInput, org: str) -> None:
    """Refuse a link no invitation holds (404) and an email sent that is not the
    invitation's (400). Read before the org is held, so a made-up link neither records an
    org on a cell nor learns where one is placed."""
    email = await _wired_invites().email(org, input.invite_namespace, input.invite)
    sent = input.email.strip().lower()
    if sent and sent != email:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVITE_EMAIL_MISMATCH",
                "message": "this invitation was made for another email: leave the email "
                "out, and the account takes the invitation's",
            },
        )


async def make_account(input: SelfSignupInput, org: str, namespace: str) -> int:
    """Write the account `namespace` with `input`'s email and password; the time just before
    it was written, which its session's issue reads revocations since (`_signed_in`). The
    name's claim, then the email's: each check-then-insert runs under its deployment-wide
    claim, so a second sign-up on any replica is refused. The account claim too, which
    namespace.register holds (order: `grant_claims`)."""
    async with signup_claims(org, namespace, input.email):
        return await _claim_account(input, org, namespace)


async def _claim_account(input: SelfSignupInput, org: str, namespace: str) -> int:
    """Write the account; the time just before it was written, which its session's issue
    reads revocations since."""
    subject = namespace

    # First-claim-wins. If the namespace already exists, refuse — without
    # this, a second caller typing the same name receives a JWT with the
    # same `sub`, effectively impersonating the original claimer. A name in
    # use without a registry row is refused the same way (`directory().in_use`).
    ch = get_client()
    with sequential_reads():  # an account another replica just provisioned
        return await _claim_checked(input, org, namespace, subject, ch)


def valid_signup_email(email: str) -> bool:
    """One plain address: a dot-atom local part of at most 64 bytes and a domain IDNA encodes,
    with a dot and a top-level label of two letters or more (or `xn--`), 254 bytes in all."""
    local, _, domain = email.rpartition("@")
    if not local.isprintable() or not domain.isprintable():
        return False
    if not _SIGNUP_EMAIL_LOCAL.fullmatch(local):
        return False
    local_bytes = len(local.encode("utf-8"))
    if local_bytes > 64:
        return False
    # The stored spelling is the sign-in identifier, so refuse compatibility mappings.
    try:
        ascii_domain = idna.encode(domain, strict=True).decode("ascii")
    except idna.IDNAError:
        return False
    _, dot, suffix = ascii_domain.rpartition(".")
    return (
        bool(dot)
        and local_bytes + 1 + len(ascii_domain) <= 254
        and (suffix.startswith("xn--") or (len(suffix) >= 2 and suffix.isalpha()))
    )


async def _claim_checked(
    input: SelfSignupInput, org: str, namespace: str, subject: str, ch: Any
) -> int:
    if await namespace_rows.registered(org, namespace, ch=ch) or await directory().in_use(
        org, namespace, ch=ch
    ):
        raise _name_claimed(namespace)
    await refuse_empowered(ch, org, namespace)

    contact_email = input.email.strip().lower()
    if not valid_signup_email(contact_email):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_EMAIL",
                "message": "email must be a valid address",
            },
        )
    if await email_in_use(ch, org, contact_email):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "EMAIL_IN_USE",
                "message": (
                    f"An account already exists for {contact_email}. "
                    "Sign in with that email instead, or create the new "
                    "namespace from your existing account."
                ),
            },
        )
    since = int(time.time())
    await provision_account(
        org=org,
        namespace=namespace,
        subject=subject,
        contact_email=contact_email,
        password_hash=await hash_password_off_loop(input.password),
        description="Created via self-signup.",
    )
    return since


async def _signed_in(
    input: SelfSignupInput, org: str, namespace: str, since: int, address: str
) -> SelfSignupOutput:
    """The new account's sign-in session (`oauth.password_session`, which counts it against
    the session limits of the account and of `address`), started after its claims are
    released and any invitation's role is given. A sign-up sent again finds the name taken,
    so one whose session could not be issued sends the person to sign in."""
    # Sign-up confers no role: the email is unverified and a platform-admin
    # handle cannot be claimed here (`refuse_empowered`).
    try:
        with sequential_reads():  # the account, which a replica may not have yet
            issued = await oauth.password_session(
                (namespace, org, [namespace], ["writer"]), since, address=address
            )
    except oauth.OAuthError as e:
        # A session limit that refused it refuses a sign-in from this address now too.
        when = " later" if e.status_code == 429 else ""
        unfinished = (
            "the account was created, but its sign-in did not finish; sign in with your"
            f" email and password{when}"
        )
        raise session_refused(e, unfinished=unfinished, resend=False) from None
    return SelfSignupOutput(
        token=issued.body["access_token"],
        refresh_token=issued.body["refresh_token"],
        namespace=namespace,
        namespaces=[namespace],
        org=org,
        subject=namespace,
        expires_at=datetime.fromtimestamp(issued.expires_at, UTC).replace(tzinfo=None),
        ignored_args=["ttl_days"] if input.ttl_days is not None else [],
    )


async def email_in_use(ch: Any, org: str, contact_email: str) -> bool:
    """Whether an active password account of `org` already has `contact_email`. One email
    is one human: sharing it across accounts lets login pick one arbitrarily, an
    account-takeover surface. A decision statement: a sign-up provisions an account for an
    email it answers False for."""
    if pg.enabled():
        return await pg_registry.matches(
            f"org = $1 AND {pg_registry.equals(pg_registry.folded('contact_email'), '$2')} "
            "AND active AND password_hash <> ''",
            org,
            contact_email,
        )
    with decision_reads():
        existing = await ch.query_one(
            """
            SELECT count() AS n
            FROM loom.namespaces FINAL
            WHERE org = {org:String}
              AND lower(contact_email) = {ce:String}
              AND active = 1
              AND password_hash != ''
            """,
            params={"org": org, "ce": contact_email},
        )
    return bool(existing and int(existing.get("n") or 0) > 0)


def _name_claimed(namespace: str) -> HTTPException:
    """409 for a name that is taken; a reserved name answers the same, so the
    refusal names no setting."""
    return HTTPException(
        status_code=409,
        detail={
            "code": "NAMESPACE_CLAIMED",
            "message": f"namespace {namespace!r} is already claimed. Pick a different name.",
        },
    )


def signup_org(requested: str | None) -> str:
    """The org every signed-up account lands in: `self_signup_org`. A caller
    naming another org is refused — letting it pick would open a tenant per
    caller and dodge the per-org EMAIL_IN_USE and first-claim checks."""
    org = settings.self_signup_org
    if requested and requested != org:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "SIGNUP_ORG_FIXED",
                "message": f"self-signup creates accounts in org {org!r} only",
            },
        )
    return org


def claimable_namespace(name: str) -> str:
    """The namespace name, which is also the account's token subject, in the
    shared namespace shape — so it can never spell an email, a service-account
    `sa:` subject or a wildcard that grants under that subject would honour.
    `personal-*` is reserved for per-subject auto-provisioning and a collection name for
    `collection.create`, as `namespace.register` refuses it, and `public` is a reserved
    subject no token carries. (SSO's `u-` names need no check here: self-signup is closed
    whenever SSO is on.)"""
    from server.auth.sharing import is_collection
    from server.core.naming import validate_namespace_name

    try:
        namespace = validate_namespace_name(name)
    except ValueError as e:
        raise HTTPException(
            status_code=422, detail={"code": "VALIDATION_FAILED", "message": str(e)}
        ) from e
    if is_collection(namespace):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "VALIDATION_FAILED",
                "message": "collection names are made with collection.create",
            },
        )
    if namespace.startswith("personal-"):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "VALIDATION_FAILED",
                "message": "'personal-' names are reserved for auto-provisioned namespaces",
            },
        )
    if is_public(namespace):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "VALIDATION_FAILED",
                "reason": "public_reserved",
                "message": "'public' is a reserved name: pick a different one",
            },
        )
    return namespace


# The legs of the name-in-use read (`refuse_empowered`): an unrevoked grant or a namespace
# and an unrevoked token (read in Postgres under the Postgres authority, where their heads
# live), and the task plane's names. The account and token legs end with UNION ALL, so that
# under the Postgres authority the task legs open the read.
_HELD_ACCOUNTS = """
        SELECT 1 AS held
        FROM loom.namespace_grants FINAL
        WHERE org = {org:String} AND lower(subject) = {name:String} AND revoked_at IS NULL
        LIMIT 1
        UNION ALL
        SELECT 1 AS held
        FROM loom.namespaces FINAL
        WHERE org = {org:String} AND lower(owner_email) = {name:String}
        LIMIT 1
        UNION ALL
"""
_HELD_TOKENS = """
        SELECT 1 AS held
        FROM loom.service_accounts FINAL
        WHERE org = {org:String} AND lower(created_by) = {name:String} AND revoked_at IS NULL
        LIMIT 1
        UNION ALL
"""
_HELD_TASKS = """
        SELECT 1 AS held
        FROM loom.task_inboxes FINAL
        WHERE org = {org:String} AND is_deleted = 0
          AND (has(arrayMap(p -> lower(p), posters), {name:String})
               OR lower(created_by) IN ('human:' || {name:String}, 'process:' || {name:String}))
        LIMIT 1
        UNION ALL
        SELECT 1 AS held
        FROM loom.task_poster_policies FINAL
        WHERE org = {org:String} AND is_deleted = 0 AND lower(poster) = {name:String}
        LIMIT 1
"""

# A task the name posted, under ClickHouse-only: the task row, which no retention deletes,
# so it outlives every event a poster cursor serves.
_CH_TASK_POSTED = """        UNION ALL
        SELECT 1 AS held
        FROM loom.tasks
        WHERE org = {org:String} AND lower(from_subject) = {name:String}
        LIMIT 1
        """
# Under the Postgres authority, an event of a task the name posted: the retention of ended
# tasks deletes the Postgres row, and its events stay in ClickHouse, where a poster cursor
# serves them to whoever holds the subject.
_CH_TASK_EVENT_POSTED = """        UNION ALL
        SELECT 1 AS held
        FROM loom.task_events
        WHERE org = {org:String} AND lower(from_subject) = {name:String}
        LIMIT 1
        """
# Under the Postgres authority, the legs whose rows are Postgres heads: an unrevoked grant,
# a namespace the name owns, an unrevoked token it made, and a task it posted, found
# through tasks_poster's prefix (its created event may not have reached ClickHouse yet).
_HEADS_HELD = (
    "SELECT EXISTS (SELECT 1 FROM loom.namespace_grants WHERE org = $1"
    " AND lower(subject) = $2 AND revoked_at IS NULL)"
    " OR EXISTS (SELECT 1 FROM loom.namespaces WHERE org = $1"
    f" AND {pg_registry.equals(pg_registry.folded('owner_email'), '$2')})"
    " OR EXISTS (SELECT 1 FROM loom.service_accounts WHERE org = $1"
    f" AND {pg_registry.folded('created_by')} = $2 AND revoked_at IS NULL)"
    " OR EXISTS (SELECT 1 FROM loom.tasks WHERE org = $1 AND lower(from_subject) = $2)"
)

_LIVE_ORG_ADMIN = """
        UNION ALL
        SELECT 1 AS held
        FROM loom.org_admins FINAL
        WHERE org = {org:String} AND lower(subject) = {name:String} AND revoked_at IS NULL
        LIMIT 1
"""


async def refuse_empowered(ch: Any, org: str, name: str) -> None:
    """Refuse, as a taken name, a name a setting empowers, or one holding an unrevoked
    grant, a namespace, an unrevoked token, a task inbox's owner or poster, a poster
    rule or a task it posted in the org (under the Postgres authority, or an event of
    one), read case-folded as grants are; docs/architecture/security.md has why."""
    from server.core import org_admins

    trusted = {s.lower() for s in settings.trusted_callers_set}
    if name in trusted or name in settings.platform_admins_set:
        raise _name_claimed(name)
    # A live org admin row with no account left: on a cell a Postgres read, and with no
    # router one more branch of the read below.
    if settings.cell and await org_admins.is_admin(org, name):
        raise _name_claimed(name)
    admins = _LIVE_ORG_ADMIN if org_admins.local() else ""
    if pg.enabled():
        # The grants, namespaces, tokens and tasks are Postgres rows; a posted task's events
        # stay in ClickHouse.
        await mode_steps.ready(pg_service_accounts.STEP)
        if not pg.unstorable([org, name]) and await pg.fetchval(_HEADS_HELD, org, name):
            raise _name_claimed(name)
        sql = _HELD_TASKS + _CH_TASK_EVENT_POSTED
    else:
        sql = _HELD_ACCOUNTS + _HELD_TOKENS + _HELD_TASKS + _CH_TASK_POSTED
    # A decision statement: a claim takes a name it finds nothing held under.
    with decision_reads():
        held = await ch.query_one(sql + admins, params={"org": org, "name": name})
    if held is not None:
        raise _name_claimed(name)


# ============================================================
# Agent self-signup: a bot mints its own scoped token; a
# human claims the namespace later with a code that works once.
# ============================================================

AGENT_NAMESPACE_PREFIX = "agent-"
# The description when an agent's sign-up names no purpose.
AGENT_DESCRIPTION = "Created via agent self-signup."
# The default of rows signed up before the claim page; a claim replaces it.
AGENT_DESCRIPTION_UNCLAIMED = "Created via agent self-signup; unclaimed."
# An agent's own token row (`loom.service_accounts`) is named this plus the
# agent's name; a person's token cannot take such a name.
AGENT_NAME_PREFIX = "agent · "
AGENT_CLIENT = "agent-signup"  # the `client` of that row
AGENT_SIGNUPS_PER_HOUR = 5
# Humans behind one office NAT share an address; agents rarely do.
HUMAN_SIGNUPS_PER_HOUR = 20
_AGENT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,55}$")
# Sign-ups per address per hour; the trust boundary is reachability, and a
# hardened deployment fronts this with a gateway, as the module docstring says.
_agent_signups = Attempts("signup.agent", AGENT_SIGNUPS_PER_HOUR, 3600)
human_signups = Attempts("signup.human", HUMAN_SIGNUPS_PER_HOUR, 3600)
# A claim outlives the check, the password hash and the inserts with room to spare;
# a holder that dies is taken over after it.
CLAIM_TTL_S = 60
# The account claim's wait inside the name claim; another change answers SIGNUP_IN_PROGRESS.
ACCOUNT_WAIT_S = 2.0  # not a setting: kept well under the name claim's work share


def agent_namespace(name: str) -> str | None:
    """`agent-<slug>` for a display name, or None when nothing usable is left
    after slugging (a name of punctuation)."""
    slug = re.sub(r"[^a-z0-9-]+", "-", str(name or "").strip().lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:56].strip("-")
    if not slug or not _AGENT_SLUG_RE.match(slug):
        return None
    return f"{AGENT_NAMESPACE_PREFIX}{slug}"


def name_claim(org: str, namespace: str) -> str:
    return f"signup:{org}:{namespace}"


def email_claim(org: str, email: str) -> str:
    # Hashed: the claim store is no place for an address.
    digest = hashlib.sha256((email or "").strip().lower().encode()).hexdigest()[:32]
    return f"signup-email:{org}:{digest}"


def _in_progress() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "code": "SIGNUP_IN_PROGRESS",
            "message": "another sign-up for this name or email is running; retry in a moment",
        },
    )


@asynccontextmanager
async def _claimed(name: str) -> AsyncIterator[None]:
    """Hold the deployment-wide claim `name` from the existence check to the insert;
    409 SIGNUP_IN_PROGRESS while another sign-up holds it, 503 when the work ran
    past its bound (`leases.holding`)."""
    try:
        async with leases.holding(name, ttl_s=CLAIM_TTL_S) as held:
            if not held:
                raise _in_progress()
            yield
    except leases.ClaimExpired as e:
        raise HTTPException(
            status_code=503,
            detail={"code": "SIGNUP_UNAVAILABLE", "message": "sign-up timed out; retry"},
            headers={"Retry-After": "5"},
        ) from e


@asynccontextmanager
async def signup_claims(org: str, namespace: str, email: str) -> AsyncIterator[None]:
    """The claims a new account holds from its existence checks to its insert, so a second
    sign-up of the name or the email on any replica is refused: the name's, the account's
    (which namespace.register holds; order: `grant_claims`), then the email's."""
    async with (
        _claimed(name_claim(org, namespace)),
        _account_claimed(org, namespace),
        _claimed(email_claim(org, email)),
    ):
        yield


@asynccontextmanager
async def _account_claimed(org: str, namespace: str) -> AsyncIterator[None]:
    """`account_change`, with a busy claim answered as another sign-up's (409
    SIGNUP_IN_PROGRESS)."""
    async with AsyncExitStack() as stack:
        try:
            # A short wait, statements bounded as the name claim's are; a slow change
            # ends in a 503 from this claim's bound or the name claim's.
            claim = account_change(
                org,
                namespace,
                wait_s=ACCOUNT_WAIT_S,
                statement_s=leases.statement_bound(CLAIM_TTL_S),
            )
            await stack.enter_async_context(claim)
        except GrantBusyError:
            raise _in_progress() from None
        yield


def _rate_limited(message: str) -> HTTPException:
    return HTTPException(status_code=429, detail={"code": "RATE_LIMITED", "message": message})


class AgentSignupInput(BaseModel):
    name: Annotated[str, Field(min_length=1, max_length=64)]
    # Defaults to settings.self_signup_org. Bounded as a sign-in's org.
    org: Annotated[str, Field(max_length=2048)] | None = None
    purpose: Annotated[str, Field(max_length=500)] = ""
    ttl_days: Annotated[int, Field(ge=1, le=3650)] | None = 365


class AgentSignupOutput(BaseModel):
    token: str = Field(repr=False)
    namespace: str
    org: str
    subject: str
    claim_code: str = Field(repr=False)
    claim_url: str
    expires_at: datetime | None = None


def claim_url(base_url: str, namespace: str) -> str:
    """The page where a person claims `namespace` with its code."""
    return f"{base_url}/oauth/agent-claim?{urlencode({'namespace': namespace})}"


def _base_url(request: Request) -> str:
    # One resolver for every address the server hands out.
    from server.auth.public_url import public_base_url

    return public_base_url(request)


@router.post("/v1/auth/agent-signup", response_model=AgentSignupOutput)
async def agent_signup(input: AgentSignupInput, request: Request) -> AgentSignupOutput:
    """A bot signs itself up: one call, no human, no operator.

    Provisions `agent-<slug>` with the human self-signup's account shape —
    the namespace's owner identity is the namespace name, and it stores a claim
    code that no sign-in takes — grants a service-account subject `writer` on
    it, and returns that subject's token plus the claim code. A person claims
    the namespace once at `claim_url` with the code and a password of their
    own, which replaces the code (`server.identity.app.agent_claim`); they
    then sign in as the namespace, its admin, and the agent's token keeps
    working. First-claim-wins on the name, like the human route.
    """
    set_query_tag("auth.agent_signup")
    if settings.effective_identity_provider() == "single-user":
        # Creates nothing, so the per-address limit does not apply.
        return await _single_user_agent(input, request)
    _signup_gate()
    namespace = agent_namespace(input.name)
    if namespace is None:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "VALIDATION_FAILED",
                "message": "name must contain a letter or digit; it becomes agent-<slug>",
            },
        )
    if pg.enabled() and pg.unstorable(input.name):
        # Its token row names it as given, and Postgres cannot store a NUL or a lone
        # surrogate: refused before anything is written.
        raise HTTPException(
            status_code=422,
            detail={
                "code": "VALIDATION_FAILED",
                "message": "name cannot hold a NUL character or a lone surrogate",
            },
        )
    org = signup_org(input.org)
    address = client_address(request)
    await _wait_for_absorb(org, _agent_signups, address)
    if not await _agent_signups.allow(address):
        raise _rate_limited(f"at most {AGENT_SIGNUPS_PER_HOUR} agent sign-ups per address per hour")
    await _org_signup_gate(org)
    # A cell signs up only into an org it holds (no principal yet: nothing places one).
    write_deadline.start()  # before the check that admits the org
    await tenancy.ensure_held(org, None)
    async with _claimed(name_claim(org, namespace)), _account_claimed(org, namespace):
        with sequential_reads():
            return await _provision_agent(input, request, org, namespace)


async def _single_user_agent(input: AgentSignupInput, request: Request) -> AgentSignupOutput:
    """Single-user mode has one identity and nothing to claim: hand the agent a
    writer token for the default namespace, so it keeps working if auth is
    turned on later. Reaching this server already makes the caller its admin."""
    from server.auth.default_namespace import _SINGLE_USER_SUBJECT

    org, namespace = settings.self_signup_org, settings.default_namespace
    ttl_seconds = int(input.ttl_days) * 86400 if input.ttl_days is not None else None
    token = mint_token(
        subject=_SINGLE_USER_SUBJECT,
        org=org,
        namespaces=[namespace],
        roles=["writer"],
        ttl_seconds=ttl_seconds,
        is_service_account=False,
        credential_kind="agent",
    )
    return AgentSignupOutput(
        token=token,
        namespace=namespace,
        org=org,
        subject=_SINGLE_USER_SUBJECT,
        claim_code="",
        claim_url=f"{_base_url(request)}/",
        expires_at=naive_utc_now_seconds() + timedelta(seconds=ttl_seconds)
        if ttl_seconds is not None
        else None,
    )


@pg_registry.landing()
async def _provision_agent(
    input: AgentSignupInput, request: Request, org: str, namespace: str
) -> AgentSignupOutput:
    from server.auth.authz import identity_write

    ch = get_client()
    if await namespace_rows.registered(org, namespace, ch=ch) or await directory().in_use(
        org, namespace, ch=ch
    ):
        raise _name_claimed(namespace)
    # A person claims the account later under the name, as its subject.
    await refuse_empowered(ch, org, namespace)

    claim_code = secrets.token_urlsafe(18)
    sa_hash = hashlib.sha256(f"agent:{org}:{namespace}:{time.time_ns()}".encode()).hexdigest()[:6]
    sa_subject = f"sa:{namespace}-{sa_hash}"
    ttl_seconds = int(input.ttl_days) * 86400 if input.ttl_days is not None else None
    now = naive_utc_now_seconds()
    expires_at = now + timedelta(seconds=ttl_seconds) if ttl_seconds is not None else None

    token = mint_token(
        subject=sa_subject,
        org=org,
        namespaces=[namespace],
        roles=["writer"],
        ttl_seconds=ttl_seconds,
        is_service_account=True,
        credential_kind="agent",
    )
    await provision_account(
        org=org,
        namespace=namespace,
        subject=namespace,
        contact_email="",
        password_hash=await hash_claim_code_off_loop(claim_code),
        description=input.purpose.strip() or AGENT_DESCRIPTION,
        tags=["agent"],
    )
    grant = {
        "org": org,
        "namespace": namespace,
        "subject": sa_subject,
        "role": "writer",
        "granted_at": now,
        "granted_by": namespace,
        "revoked_at": None,
        # The token's own expiry ends what it reaches.
        "expires_at": None,
        "reason": "",
        "version": time.time_ns(),
    }
    await _write_grant(grant, ch, [sa_subject])
    token_row = {
        "org": org,
        "name": f"{AGENT_NAME_PREFIX}{input.name.strip()}",
        "sa_subject": sa_subject,
        "namespaces": [namespace],
        "roles": ["writer"],
        "ttl_days": int(input.ttl_days or 0),
        "created_by": namespace,
        "created_at": now,
        "expires_at": expires_at,
        "revoked_at": None,
        "revoked_by": "",
        "kind": "agent",
        "client": AGENT_CLIENT,
        "inherit_creator_grants": False,
        "ns_roles": json.dumps({namespace: "writer"}),
    }

    async def write_token() -> None:
        with identity_write(org):
            if pg.enabled():
                await pg_service_accounts.upsert(token_row)
            else:
                await ch.insert("loom.service_accounts", [{**token_row, "version": time.time_ns()}])

    await governance_journal.governed_write("loom.service_accounts", [token_row], write_token)
    return AgentSignupOutput(
        token=token,
        namespace=namespace,
        org=org,
        subject=sa_subject,
        claim_code=claim_code,
        claim_url=claim_url(_base_url(request), namespace),
        expires_at=expires_at,
    )


def attach(app: Any) -> None:
    app.include_router(router)
