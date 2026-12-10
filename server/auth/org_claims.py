"""Owner claims (docs/architecture/cells.md, "Owner claims"): how an org created in the
router's org directory gets its first org admin.

org.create and a verified self-service sign-up answer a one-time claim. Its owner posts it
to `/org/claim` on the org's cell (the first cell in this release), which checks it against
the cell's copy of the org's row, writes nothing and answers a page with the redeem form.
The redeem spends the claim at the router first (`claimed`, a compare-and-set under the
org's name lock), and only then makes the owner's account and its `loom.org_admins` row, so
two redeems of one claim never both make one. The owner's identity comes through the
deployment's one sign-in method: the platform identity provider under
`oauth_login_provider='oidc'`, a password otherwise.
"""

from __future__ import annotations

import html
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from server.auth import tenancy
from server.auth.attempts import Attempts, address_key, client_address
from server.core import org_admins, org_names
from server.core.errors import (
    ORG_REFUSED,
    BackendUnavailableError,
    LoomServerError,
    WrongCellError,
)
from server.settings import settings

log = logging.getLogger(__name__)
router = APIRouter()

CLAIM_PATH = "/org/claim"
_REDEEM_PATH = "/org/claim/redeem"
_TITLE = "Claim your Loom org"
# Claims posted that matched no live claim, per address: each costs a Postgres read, and a
# claim is 256 bits, so this bounds the reads, not the guessing.
_failed_by_address = Attempts("org.claim", 30, 900)


def _ttl_s() -> int:
    return settings.org_owner_claim_ttl_hours * 3600


async def _router(org: str, what: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
    return await tenancy.ask_router(
        org, what, method, f"/cells/v1/cells/{settings.cell}/orgs{path}", **kw
    )


async def directory_row(org: str) -> dict[str, Any]:
    """`org`'s row in the router's org directory; NotFoundError when it has none."""
    return await _router(org, "org read", "GET", "/get", params={"name": org})


def _live(row: dict[str, Any]) -> bool:
    """Whether the directory row still holds an unredeemed, unexpired claim."""
    expires = row.get("owner_claim_expires_at")
    if row.get("claimed_at") is not None or not row.get("owner_claim_version") or not expires:
        return False
    return datetime.fromisoformat(expires) > datetime.now(UTC)


async def create(
    name: str, display_name: str, origin: org_names.OrgOrigin, actor: str, **claim_for: str
) -> tuple[dict[str, Any], str]:
    """Create org `name` in the directory with an owner claim; its row and the claim. A
    replayed request answers the same claim while it is unclaimed and unexpired, and none
    once it is claimed or expired. `claim_for` names a self-service sign-up's `email` and
    its link's `nonce`."""
    email, nonce = claim_for.get("email", ""), claim_for.get("nonce", "")
    digest = org_names.request_hash(name, display_name, origin, nonce)
    claim = org_admins.secret(name, digest, 1)
    body = {
        "name": name,
        "display_name": display_name,
        "origin": origin,
        "actor": actor,
        "nonce": nonce,
        "owner_claim_sha256": org_admins.stored_hash(claim, name, email).hex(),
        "owner_claim_ttl_s": _ttl_s(),
    }
    row = await _router(name, "org create", "POST", "/create", json=body)
    if not _live(row):
        return row, ""
    claim = org_admins.secret(name, digest, row["owner_claim_version"])
    if org_admins.stored_hash(claim, name, email).hex() == row["owner_claim_sha256"]:
        return row, claim
    # The first cell's root secret was rotated since the claim was made: a fresh one.
    return await reissue(name, row["version"], actor, row=row)


async def reissue(
    name: str, version: int, actor: str, *, row: dict[str, Any] | None = None
) -> tuple[dict[str, Any], str]:
    """A new claim for org `name` at directory `version`, with no email, which leaves the
    org unclaimed: its redeem adds an org admin. The row and the claim."""
    if row is None:
        row = await directory_row(name)
    digest = bytes.fromhex(row["request_hash"] or "")
    claim_version = row["owner_claim_version"] + 1
    claim = org_admins.secret(name, digest, claim_version)
    body = {
        "name": name,
        "version": version,
        "actor": actor,
        "owner_claim_sha256": org_admins.stored_hash(claim, name).hex(),
        "owner_claim_version": claim_version,
        "owner_claim_ttl_s": _ttl_s(),
    }
    return await _router(name, "org update", "POST", "/update", json=body), claim


# -- the landing and the redeem ------------------------------------------------------------


def _page(body: str, status: int = 200) -> Response:
    from server.auth.oauth import html_page

    return html_page(_TITLE, body, status)


def _field(name: str, value: str) -> str:
    return f'<input type="hidden" name="{name}" value="{html.escape(value)}">'


def _entry_form(error: str = "", status: int = 200) -> Response:
    message = f'<p class="error">{html.escape(error)}</p>' if error else ""
    return _page(
        f"""<h2>{_TITLE}</h2>{message}
<form method="post" action="{CLAIM_PATH}">
<input name="org" placeholder="org" required autocomplete="off">
<input name="claim" placeholder="owner claim" required autocomplete="off">
<input name="email" type="email" placeholder="email (a sign-up's claim only)">
<button type="submit">Continue</button></form>""",
        status,
    )


def _not_live() -> Response:
    return _entry_form(
        "This claim does not match an org here: it may be mistyped, spent, expired or "
        "reissued. A platform admin can reissue it.",
        404,
    )


async def _form(request: Request) -> dict[str, str]:
    from server.auth.oauth import form_body

    return await form_body(request)


async def _not_held(org: str) -> Response | None:
    """The page that refuses `org` when this cell does not hold it, else None. No
    principal: nothing is placed."""
    try:
        await tenancy.ensure_held(org, None)
    except WrongCellError:
        return _page("<h2>This org is not served here</h2><p>Claim it on its own cell.</p>", 409)
    except ORG_REFUSED as e:
        return _page(
            "<h2>This org cannot be claimed</h2><p>It is suspended or gone.</p>", e.status_code
        )
    except LoomServerError as e:
        log.warning("org claim of %r: the cell check did not answer: %s", org, e.code)
        return _page("<h2>Claiming is unavailable right now</h2><p>Try again shortly.</p>", 503)
    return None


async def _checked(form: dict[str, str], address: str) -> org_admins.Claimable | Response:
    """The org whose live claim `form` posts, or the page that refuses it."""
    if not settings.cell:
        return _page("<h2>No org claims here</h2><p>This deployment has no org directory.</p>", 404)
    if await _failed_by_address.blocked(address):
        return _page("<h2>Too many tries from here</h2><p>Try again in 15 minutes.</p>", 429)
    org, claim, email = (form.get(k, "").strip() for k in ("org", "claim", "email"))
    found = await org_admins.claimable(org) if org else None
    claim_email = email if found is not None and found.origin == "self_service" else ""
    if found is None or not found.admits(claim, claim_email):
        await _failed_by_address.record(address)
        return _not_live()
    return found


@router.get(CLAIM_PATH)
async def claim_entry(request: Request) -> Response:
    """The form a claim is typed into. A claim is posted, never put in a URL, where logs
    and the browser's history would keep it."""
    if request.query_params:
        return _entry_form("Post the claim with this form; it never goes in a link.", 400)
    return _entry_form()


@router.post(CLAIM_PATH)
async def claim_landing(request: Request) -> Response:
    """Check a posted claim and answer the redeem form. Writes nothing and sets no cookie."""
    form = await _form(request)
    found = await _checked(form, address_key(client_address(request)))
    if isinstance(found, Response):
        return found
    refused = await _not_held(found.org)
    if refused is not None:
        return refused
    email = form.get("email", "").strip() if found.origin == "self_service" else ""
    hidden = _field("org", found.org) + _field("claim", form["claim"].strip())
    hidden += _field("email", email)
    named = f"<p>Org <b>{html.escape(found.org)}</b> ({html.escape(found.display_name)})"
    named += f", claimed for {html.escape(email)}.</p>" if email else ".</p>"
    if settings.oauth_login_provider == "oidc":
        how = (
            "<p>Sign in with your identity provider to become the org's admin. Use an "
            "email that has not signed in to this Loom before: one email has one account.</p>"
            '<button type="submit">Sign in and claim</button>'
        )
    else:
        contact = (
            ""
            if email
            else '<input name="contact_email" type="email" placeholder="your email" required>'
        )
        how = (
            "<p>Choose your account name, which is also your first namespace, and a password.</p>"
            '<input name="namespace" placeholder="account name" required autocomplete="off">'
            f"{contact}"
            '<input name="password" type="password" placeholder="password" required '
            'autocomplete="new-password"><button type="submit">Claim</button>'
        )
    return _page(
        f'<h2>{_TITLE}</h2>{named}<form method="post" action="{_REDEEM_PATH}">{hidden}{how}</form>'
    )


@router.post(_REDEEM_PATH)
async def claim_redeem(request: Request) -> Response:
    """Redeem a posted claim through the deployment's sign-in method."""
    from server.auth.oauth import start_oidc_login

    form = await _form(request)
    address = client_address(request)
    found = await _checked(form, address_key(address))
    if isinstance(found, Response):
        return found
    refused = await _not_held(found.org)
    if refused is not None:
        return refused
    email = form.get("email", "").strip() if found.origin == "self_service" else ""
    if settings.oauth_login_provider == "oidc":
        if form.get("password"):
            # That account could never sign in: under SSO the identity provider is the only way.
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "PASSWORD_LOGIN_SSO",
                    "message": "this deployment uses SSO; claim the org through your identity "
                    "provider",
                },
            )
        return await start_oidc_login(
            "org_claim", address, org=found.org, claim=form["claim"].strip(), claim_email=email
        )
    return await _password_redeem(found, form, email)


async def _password_redeem(
    found: org_admins.Claimable, form: dict[str, str], email: str
) -> Response:
    from server.auth.passwords import (
        PASSWORD_MAX_LENGTH,
        PASSWORD_MIN_LENGTH,
        hash_password_off_loop,
    )
    from server.auth.self_signup import (
        _claimable_namespace,
        refuse_empowered,
        valid_signup_email,
    )
    from server.core.ch import get_client

    contact = (email or form.get("contact_email", "")).strip().lower()
    password = form.get("password", "")
    if not valid_signup_email(contact):
        return _page('<p class="error">The email is not a valid address.</p>', 400)
    if not PASSWORD_MIN_LENGTH <= len(password) <= PASSWORD_MAX_LENGTH:
        return _page(
            f'<p class="error">A password is {PASSWORD_MIN_LENGTH} to {PASSWORD_MAX_LENGTH} '
            "characters.</p>",
            400,
        )
    try:
        namespace = _claimable_namespace(form.get("namespace", ""))
        ch = get_client()
        await refuse_empowered(ch, found.org, namespace)
        if await _account_exists(found.org, namespace):
            raise HTTPException(status_code=409, detail={"message": "that name is taken"})
    except HTTPException as e:
        message = e.detail.get("message", "") if isinstance(e.detail, dict) else str(e.detail)
        return _page(f'<p class="error">{html.escape(message)}</p>', e.status_code)
    password_hash = await hash_password_off_loop(password)
    return await _redeem(found, form["claim"].strip(), email, namespace, contact, password_hash)


async def _account_exists(org: str, namespace: str) -> bool:
    from server.auth.directory import directory
    from server.core.ch import get_client, sequential_reads

    ch = get_client()
    with sequential_reads():
        row = await ch.query_one(
            "SELECT 1 AS x FROM loom.namespaces FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} LIMIT 1",
            params={"org": org, "ns": namespace},
        )
        return row is not None or await directory().in_use(org, namespace, ch=ch)


async def _redeem(
    found: org_admins.Claimable,
    claim: str,
    email: str,
    namespace: str,
    contact_email: str,
    password_hash: str,
) -> Response:
    """Spend the claim at the router, then make the owner's account and org admin row.
    Nothing is written on the cell unless the router spent the claim."""
    from server.auth.jit import JIT_TAG
    from server.auth.self_signup import provision_account
    from server.observability import audit

    org = found.org
    body = {
        "org": org,
        "owner_claim_version": found.claim_version,
        "owner_claim_sha256": org_admins.stored_hash(claim, org, email).hex(),
    }
    # Checked again: an IdP redeem reaches here from its callback, not through `_checked`.
    refused = await _not_held(org)
    if refused is not None:
        return refused
    try:
        await _router(org, "org claim", "POST", "/claimed", json=body)
    except LoomServerError as e:
        if e.code == "OWNER_CLAIM_SPENT":
            return _page(f"<h2>This claim is spent</h2><p>{html.escape(e.message)}.</p>", 409)
        log.warning("org claim of %r: the router did not spend it: %s", org, e.code)
        return _page("<h2>Claiming is unavailable right now</h2><p>Try again shortly.</p>", 503)
    try:
        # The admin row first: an account without it could not be made an admin again by a
        # reissued claim's redeem, which refuses a taken name.
        await org_admins.grant(org, namespace)
        await provision_account(
            org=org,
            namespace=namespace,
            subject=namespace,
            contact_email=contact_email,
            password_hash=password_hash,
            description="Created by the org's owner claim.",
            tags=[] if password_hash else [JIT_TAG],
        )
    except Exception as e:  # noqa: BLE001 — the claim is spent: say so, whatever failed
        log.error("org claim of %r: spent, but the account was not made: %s", org, e)
        return _page(
            "<h2>The claim is spent, but your account was not made</h2>"
            "<p>Ask a platform admin to reissue the org's claim.</p>",
            503,
        )
    await audit.emit(
        "auth.org_owner_claimed",
        org=org,
        namespace=namespace,
        actor=namespace,
        subject={"org": org, "namespace": namespace},
    )
    if password_hash:
        done = "<p>Sign in with your account name or email and your password.</p>"
    else:
        done = '<p><a href="/me?sign_in=sso">Sign in</a> with your identity provider.</p>'
    return _page(f"<h2>Org {html.escape(org)} is yours</h2>{done}")


async def finish_oidc(pending: dict[str, Any], email: str, upstream: str) -> Response:
    """The IdP vouched for `email` in a redeem the claim landing started: refuse an email
    that already reaches an account (one email signs in to one account), and otherwise
    spend the claim and make the owner's SSO account in the org. The IdP's refresh token is
    not kept."""
    from server.auth import oidc, sso_links
    from server.auth.jit import account_name
    from server.auth.login import resolve_identity_for_email

    await oidc.revoke(upstream)
    org, claim, claim_email = pending["org"], pending["claim"], pending.get("claim_email", "")
    found = await org_admins.claimable(org)
    if not email or found is None or not found.admits(claim, claim_email):
        return _not_live()
    ident = email.strip().lower()
    if claim_email and ident != claim_email.strip().lower():
        return _page(
            "<h2>This claim is for another email</h2>"
            f"<p>Sign in as {html.escape(claim_email)} to claim the org.</p>",
            403,
        )
    try:
        reached = await resolve_identity_for_email(ident) or await sso_links.reaching(ident)
    except BackendUnavailableError:
        return _page("<h2>Claiming is unavailable right now</h2><p>Try again shortly.</p>", 503)
    if reached:
        return _page(
            "<h2>This email already has a Loom account</h2><p>One email signs in to one "
            "account, so claim the org with an email that has not signed in here yet. "
            "Nothing was spent: the claim still works.</p>",
            409,
        )
    return await _redeem(found, claim, claim_email, account_name(ident), ident, "")


def attach(app: Any) -> None:
    app.include_router(router)
