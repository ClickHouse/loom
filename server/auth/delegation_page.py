"""The authorization page a bot's consent link opens (`server.auth.consent`): the person signs
in, sees the bot, the namespaces it asks for with a role on each and the expiry, and
approves or denies.

1. `GET /oauth/delegate?state=` reads the link and starts a sign-in of its own kind,
   `delegation`, at the identity provider, or shows the password form, which posts to
   `POST /oauth/delegate`. The sign-in names the link's org, so only that org's accounts
   are read. Every page that reads a link, and the identity provider's callback before it
   reads the account (`link_refusal`), checks that this cell holds the link's org and
   that the org is active (`tenancy.ensure_held`, with no principal, so nothing is
   placed), as the op gate checks it for `delegation.grant`.
2. `consent_page` runs once the person is signed in (`oauth._signed_in_as`, or after the
   password post): the link again, the person not revoked and the one it was made for, the
   bot consented, and `consent.offered`, the bot's roles on what the person reads themself.
   It says in words whom the bot reads for the person: what they read, or only what each
   audience the link names may also read, a group by its display name. What it shows is
   saved in a single-use ticket, which the page's form posts back, with the org connection
   the sign-in came through and its version then.
3. `POST /oauth/delegate/decide` approves through `consent.approve`, with the namespaces
   and roles the ticket holds less any namespace the bot no longer holds a role on, and
   sends the browser to the bot with a code and its state; or denies through
   `consent.deny`, recording no consent, with `error=access_denied`. Either spends the
   link, so it gets one answer. An approval of a sign-in through an org connection that
   no longer serves at the version the sign-in started at records nothing, as a connect
   approval mints nothing then (`oauth.pending_connection`).

A renewal link (`consent.LinkState.renew_of`) opens the same page for the consent it names:
while that consent is live and the signed-in person's, the page shows its namespaces and
roles the person's view reaches and the later expiry, and Approve extends it
(`consent.approve_renewal`) and sends the browser back with `renewed=1` and no code, or says
so when the link carries no return URL; Deny changes nothing. Either spends the link. A
consent that ended records nothing.

A public client (`server.auth.client_metadata`) sends no link: after either sign-in at
`/oauth/authorize` (`oauth._connect_consent`), `public_client_page` shows the same page for
the bot the person's own org registers the client's URL to, never another org's, with the
client's host, and keeps what it shows in a single-use ticket of kind `PUBLIC_CLIENT`.
Approve and Deny post it to `/oauth/authorize/approve`, which `decide_public_client`
answers: Approve records exactly what the page showed (`consent.approve_public`) and sends
the browser to the client with a code; Deny records nothing.

Every page after the sign-in says who is signed in. A page that refuses records nothing. The
link's state is never logged: it names the person's address.
"""

from __future__ import annotations

import html
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

from server.auth import (
    claims,
    consent,
    machines,
    oauth,
    org_connections,
    org_view,
    scim,
    sign_in_client,
    tenancy,
)
from server.auth.attempts import client_address
from server.auth.authz import Role
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.auth.oauth_store import token_id
from server.core import instances, write_deadline
from server.core.errors import LoomServerError, OrgNotFoundError, OrgSuspendedError, WrongCellError
from server.core.request_ids import bind_request, request_id_from
from server.observability import audit, metrics
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from server.auth.login import Identity

log = logging.getLogger(__name__)

router = APIRouter()

KIND = "delegation"
# The ticket a public client's page keeps, which `oauth._decide_connect` hands to
# `decide_public_client`; a build that reads only `connect` tickets answers it as expired.
PUBLIC_CLIENT = "public_client"
PATH = consent.PAGE_PATH
_TITLE = "Approve a bot"
_UNRECORDED = "Loom could not record this now. Ask the bot for a new link and approve again."


def _page(body: str, status: int = 200, *, shown: str = "") -> Response:
    signed_in = f"<p>Signed in as <b>{html.escape(shown)}</b>.</p>" if shown else ""
    return oauth.html_page(_TITLE, signed_in + body, status)


def _said(heading: str, text: str, status: int, *, shown: str = "") -> Response:
    return _page(f"<h2>{html.escape(heading)}</h2><p>{html.escape(text)}</p>", status, shown=shown)


def _expired(shown: str = "", *, renewal: bool = False) -> Response:
    if renewal:
        return _said(
            "This renewal link has expired",
            "Ask the bot again; it gives a new link with its next answer.",
            410,
            shown=shown,
        )
    return _said("This link has expired", "Ask the bot for a new one.", 410, shown=shown)


def _ended(shown: str) -> Response:
    return _said("This consent has ended", "Ask the bot for a new link.", 410, shown=shown)


def _not_a_link(shown: str = "") -> Response:
    return _said("This is not an approval link", "Ask the bot for a new one.", 400, shown=shown)


def _turned_off(shown: str = "") -> Response:
    return _said(
        "Bots cannot use Loom as people on this server",
        "Ask your Loom administrator to turn it on.",
        403,
        shown=shown,
    )


def _not_yet(shown: str = "") -> Response:
    return _said("Not available yet", machines.ROLLOUT_INCOMPLETE + ".", 503, shown=shown)


def _unrecorded(request_id: str, shown: str = "") -> Response:
    return _page(
        f"<h2>Not recorded</h2><p>{html.escape(_UNRECORDED)}</p>"
        f"<p>Request id: <code>{html.escape(request_id)}</code></p>",
        503,
        shown=shown,
    )


def _untold(request_id: str, shown: str) -> Response:
    return _page(
        "<h2>Approved, but the bot was not told</h2><p>Loom recorded your approval but could "
        "not send the bot its answer. Ask the bot for a new link: approving it renews this "
        "approval.</p>"
        f"<p>Request id: <code>{html.escape(request_id)}</code></p>",
        503,
        shown=shown,
    )


def _maybe_unrecorded(request_id: str, shown: str) -> Response:
    return _page(
        "<h2>Your approval may not be recorded</h2><p>Loom may not have recorded your "
        "approval, and this link is used up. Ask the bot for a new link and approve again.</p>"
        f"<p>Request id: <code>{html.escape(request_id)}</code></p>",
        503,
        shown=shown,
    )


def _not_sent(request_id: str, shown: str = "") -> Response:
    return _page(
        "<h2>Your answer was not sent</h2><p>Loom could not tell the bot that you denied it. "
        "Nothing was approved through this link.</p>"
        f"<p>Request id: <code>{html.escape(request_id)}</code></p>",
        503,
        shown=shown,
    )


def _not_now(request_id: str, shown: str = "") -> Response:
    """A store failure before the person answered: the link is not spent, so it opens
    again."""
    return _page(
        "<h2>Not available right now</h2><p>Loom could not show this approval now. Open the "
        "link again in a minute.</p>"
        f"<p>Request id: <code>{html.escape(request_id)}</code></p>",
        503,
        shown=shown,
    )


def _failed(
    e: LoomServerError, request_id: str, shown: str, page: Callable[[str, str], Response]
) -> Response:
    """`page` for a coded error a step past the checks raised: a store that failed, stayed
    busy or ran out of time (5xx) records nothing, and the browser is told so in a page,
    never answered the error's JSON: `_not_now` before the person answered, `_not_sent`
    for a Deny, `_unrecorded` for an Approve. Any other is raised."""
    if e.status_code < 500:
        raise e
    return page(request_id, shown)


def _used(shown: str) -> Response:
    return _said("This link was used already", "Ask the bot for a new one.", 409, shown=shown)


def _wrong_account(shown: str) -> Response:
    return _said(
        "This link is for someone else",
        "This approval link was made for another account. Sign in as that account, or ask "
        "the bot for a new link.",
        403,
        shown=shown,
    )


def _bot_gone(shown: str) -> Response:
    return _said(
        "This bot cannot use Loom as you from this link",
        "It is no longer registered to ask for consent here, or no longer at the address "
        "this link returns to. Ask the bot for a new link.",
        403,
        shown=shown,
    )


def _revoked(shown: str) -> Response:
    return _said(
        "Your sign-in is revoked",
        "Loom has revoked this account's sign-in, so it approves nothing for a bot.",
        403,
        shown=shown,
    )


def _not_registered(shown: str) -> Response:
    """A public client no bot of the person's org registers: the page names no other org, and
    whether one registered the client."""
    return _said(
        "This client is not registered in your org",
        "Ask an org admin to register it with loom bot create --public-client.",
        403,
        shown=shown,
    )


def _client_not_now(request_id: str, shown: str = "") -> Response:
    """A store failure before the person answered a public client's page: nothing was kept."""
    return _page(
        "<h2>Not available right now</h2><p>Loom could not show this approval now. Start "
        "again from the client in a minute.</p>"
        f"<p>Request id: <code>{html.escape(request_id)}</code></p>",
        503,
        shown=shown,
    )


def _client_unrecorded(request_id: str, shown: str = "") -> Response:
    """A store failure on a public client's Approve: its ticket is not spent."""
    return _page(
        "<h2>Not recorded</h2><p>Loom could not record this now. Go back and submit your "
        "choice again.</p>"
        f"<p>Request id: <code>{html.escape(request_id)}</code></p>",
        503,
        shown=shown,
    )


def _client_untold(request_id: str, shown: str) -> Response:
    """A public client's consent recorded, but no code signed for it: its ticket is not
    spent, so the same choice sent again renews the consent and sends a code."""
    return _page(
        "<h2>Approved, but the client was not told</h2><p>Loom recorded your approval but "
        "could not send the client its answer. Go back and submit your choice again.</p>"
        f"<p>Request id: <code>{html.escape(request_id)}</code></p>",
        503,
        shown=shown,
    )


def _client_expired(shown: str = "") -> Response:
    return _said("This approval has expired", "Start again from the client.", 400, shown=shown)


def _nothing(shown: str) -> Response:
    return _said(
        "Nothing to approve",
        "This bot reads nothing you can read here, so there is nothing to approve.",
        200,
        shown=shown,
    )


async def _audience_lines(org: str, audiences: Sequence[str]) -> str:
    """The page's lines on whom the bot reads for the person: with no audiences, what the
    person reads within the bot's access; with some, only what one of them may also read,
    each in words (`consent.audience_words`), within what the person reads.
    ConsentUnavailable when the groups cannot be read."""
    if not audiences:
        return "<p>Reads what you can read, within the bot's own access</p>"
    words = await consent.audience_words(org, audiences)
    said = [words[a] for a in audiences]
    who = said[0] if len(said) == 1 else f"{', '.join(said[:-1])} or {said[-1]}"
    return (
        f"<p>Reads for you only what {html.escape(who)} may also read</p>\n"
        "<p>It reads for you only what you can read yourself.</p>"
    )


def _bound(request: Request) -> str:
    """Bind the request's id to its log lines and queries, and return it."""
    rid = request_id_from(request.headers.get("x-request-id"))
    bind_request("delegation.page", rid)
    return rid


def _request_id(request_id: str = "") -> str:
    """`request_id`, else the one bound to this request, else a new one bound here: the
    identity provider's callback binds none."""
    from server.core.logging_config import request_id_var

    rid = request_id or request_id_var.get() or ""
    if not rid:
        rid = request_id_from(None)
        bind_request("delegation.page", rid)
    return rid


def _org_refused(e: LoomServerError, shown: str, *, client: bool = False) -> Response | None:
    """The page for the link's org, or with `client` a public client's, that the cell check
    refused: held by another cell, which the page never names, suspended, or with no
    registry row here; None for another error."""
    if isinstance(e, WrongCellError):
        if client:
            text = "Start again from the client."
            return _said("This approval is not served here", text, 409, shown=shown)
        return _said("This link is not served here", "Ask the bot for a new one.", 409, shown=shown)
    if isinstance(e, OrgSuspendedError):
        text = "Loom approves nothing for its bots while it is suspended."
        return _said("This organization is suspended", text, e.status_code, shown=shown)
    if isinstance(e, OrgNotFoundError):
        text = "Loom approves nothing for an organization it does not serve here."
        return _said("This organization is not on this server", text, e.status_code, shown=shown)
    return None


async def _open(state: str, request_id: str, shown: str = "") -> consent.LinkState | Response:
    """The link `state` signs, in an org this cell holds active, or the page that answers
    instead. A link names the org of a bot this cell holds, but `delegation.consent_link`
    signs it behind the op gate's cell check and the token endpoint (a `delegation_required`
    answer's link, a renewal link) behind none, so the org is checked here, as the gate
    checks it for `delegation.grant`: nothing is read or recorded for an org that is
    suspended, has no registry row or is held elsewhere."""
    try:
        link = consent.read_link(state, now=datetime.now(UTC))
    except consent.LinkExpired as e:
        return _expired(shown, renewal=e.renewal)
    except consent.LinkInvalid:
        return _not_a_link(shown)
    except consent.ConsentUnavailable:
        return _not_now(request_id, shown)
    if not settings.auth_delegation_enabled:
        return _turned_off(shown)
    if not await instances.fleet_at_cached(consent.DELEGATION_CONSENTS_MIGRATION):
        return _not_yet(shown)
    write_deadline.start()  # before the check that admits the org
    try:
        await tenancy.ensure_held(link.org, None)  # no principal: nothing is placed
    except LoomServerError as e:
        return _org_refused(e, shown) or _failed(e, request_id, shown, _not_now)
    return link


async def link_refusal(pending: Mapping[str, Any]) -> Response | None:
    """For an identity provider sign-in of this kind, before its account is read or
    attested: the page `_open` answers instead of the link it carries, or None to carry on
    to `consent_page`, which opens the link again."""
    opened = await _open(str(pending.get("link", "")), _request_id())
    return opened if isinstance(opened, Response) else None


@router.get(PATH)
async def delegate(request: Request, state: str = "") -> Response:
    """Start the person's sign-in for the link `state`: at the identity provider when this
    host has one, else the password form. Writes nothing."""
    rid = _bound(request)
    link = await _open(state, rid)
    if isinstance(link, Response):
        return link
    connection = await oauth.host_connection()
    if connection is not None or settings.oauth_login_provider == "oidc":
        return await oauth.start_oidc_login(
            KIND, client_address(request), connection=connection, link=state, org=link.org
        )
    return oauth.html_page(
        _TITLE,
        f"""<h2>Sign in to answer <b>{html.escape(link.bot)}</b></h2>
<p>The bot asks to use Loom as you. Sign in to see what it asks for.</p>
<form method="post" action="{PATH}">
<input type="hidden" name="state" value="{html.escape(state)}">
<input name="identifier" placeholder="email or namespace" autocomplete="username" required>
<input name="password" type="password" placeholder="password"
       autocomplete="current-password" required>
<button type="submit">Sign in</button>
</form>""",
    )


@router.post(PATH)
async def delegate_password(request: Request) -> Response:
    """The password form's post: sign the person in to the org the signed link names,
    then the authorization page."""
    from server.auth.login import (
        LoginThrottled,
        SignInUnavailable,
        handle_refusal,
        password_org,
        resolve_user_credentials,
        sso_only_refusal,
    )

    rid = _bound(request)
    f = await oauth.form_body(request)
    state = f.get("state", "")
    link = await _open(state, rid)
    if isinstance(link, Response):
        return link
    org = password_org(link.org)
    if refusal := await sso_only_refusal(org):
        return _said("Sign in with SSO", refusal + ".", 404)
    try:
        identity = await resolve_user_credentials(
            f.get("identifier", ""), f.get("password", ""), address=client_address(request), org=org
        )
    except LoginThrottled:
        return _said("Too many sign-ins", "Try again in 15 minutes.", 429)
    if identity is None:
        return _said("Not signed in", "The email or password is wrong. Go back and retry.", 401)
    if refused := handle_refusal(identity[0]):  # as every other sign-in refuses it
        return _said("Sign-in denied", refused + ".", 403)
    try:
        if await scim.refuses_subject(identity[0], org=identity[1]):
            return _said("Sign-in denied", "This account is not allowed to sign in.", 403)
    except SignInUnavailable:
        return _not_now(rid)
    return await consent_page({"kind": KIND, "link": state}, identity, "", request_id=rid)


def _person(identity: Identity, now: datetime) -> AuthInfo:
    """The person's claims for the page they signed in to, which mints no token: bound as
    the caller, so `consent.offered` reads what the person reads themself and the consent's
    journal records name them. They carry the mark of a dashboard sign-in, so the
    restricted gate reads them as the person's own (`AuthInfo.own_sign_in`)."""
    subject, org, namespaces, roles = identity
    return AuthInfo(
        subject=subject,
        org=org,
        namespaces=tuple(namespaces),
        roles=tuple(Role[r.upper()] for r in roles if r.upper() in Role.__members__),
        is_service_account=False,
        first_party=True,
        sign_in_client=sign_in_client.DASHBOARD,
        issued_at=int(now.timestamp()),
    )


async def consent_page(
    pending: dict[str, Any], identity: Identity, email: str, *, request_id: str = ""
) -> Response:
    """The authorization page for the person `identity` signed in as (with the verified
    `email` of an identity provider sign-in, '' for a password one): the namespaces the bot
    asks for with a role on each, and a single-use ticket for Approve and Deny. Records
    nothing."""
    rid = _request_id(request_id)
    subject, org = identity[0], identity[1]
    shown = email or subject
    link = await _open(str(pending.get("link", "")), rid, shown)
    if isinstance(link, Response):
        return link
    if link.renew_of:
        return await _renewal_page(pending, identity, email, link, rid)
    now = datetime.now(UTC)
    signed_in_at = int(now.timestamp())  # the sign-in that brought the person here
    try:
        m = await consent.opened_by(
            link,
            person=subject,
            org=org,
            verified_email=email,
            signed_in_at=signed_in_at,
            now=now,
        )
        person = _person(identity, now)
        set_current_auth(person)  # the page is no registry op: no transport binds the caller
        roles = await consent.offered(m, person)
        audiences = await _audience_lines(link.org, link.audiences)
    except consent.LinkExpired:
        return _expired(shown)
    except consent.DelegationDisabled:
        return _turned_off(shown)
    except consent.SignInRevoked:
        return _revoked(shown)
    except consent.WrongAccount:
        metrics.record_delegation(outcome="hint_mismatch")
        return _wrong_account(shown)
    except consent.BotNotConsented:
        return _bot_gone(shown)
    except LoomServerError as e:
        return _failed(e, rid, shown, _not_now)
    if not roles:
        return _nothing(shown)
    ticket = secrets.token_urlsafe(32)
    try:
        await oauth.store.save_pending(
            token_id(ticket),
            {
                "kind": KIND,
                "identity": list(identity),
                "email": email,
                "link": str(pending.get("link", "")),
                "roles": [list(pair) for pair in roles],
                "signed_in_at": signed_in_at,
                # The connection the sign-in came through, at its version then; {} for none.
                "sign_in": org_connections.Via.from_pending(pending).pending_fields(),
            },
        )
    except claims.Busy:
        return _not_now(rid, shown)
    form = _consent_form(
        link.bot,
        link.org,
        roles,
        audiences=audiences,
        until=now + timedelta(days=settings.auth_delegation_max_days),
        sent_to=oauth.destination(link.return_url),
        action=f"{PATH}/decide",
        ticket=ticket,
    )
    return _page(form, shown=shown)


def _consent_form(
    bot: str,
    org: str,
    roles: Sequence[tuple[str, str]],
    *,
    audiences: str,
    until: datetime,
    sent_to: str,
    action: str,
    ticket: str,
    client_host: str = "",
) -> str:
    """The body of the authorization page: bot `bot` of `org` asks to read or act as the
    person with `roles`, whom for (`audiences`, `_audience_lines`), until when, through the
    public client at `client_host` when there is one, and where the answer goes; Approve and
    Deny post `ticket` to `action`."""
    rows = "".join(
        f"<tr><td>{html.escape(ns)}</td><td>{html.escape(role)}</td></tr>" for ns, role in roles
    )
    name = html.escape(bot)
    # Read, while every role it lists is viewer; a writer or admin role acts.
    verb = "read" if all(role == "viewer" for _, role in roles) else "act"
    client = f"<p>Through the client at <b>{html.escape(client_host)}</b>.</p>\n" * bool(
        client_host
    )
    return f"""<h2>Let <b>{name}</b> {verb} as you?</h2>
<p><b>{name}</b> of {html.escape(org)} asks to {verb} as you in Loom, with these roles:</p>
<table><tr><th>Namespace</th><th>Role</th></tr>{rows}</table>
{audiences}
<p>Until: {until.strftime("%Y-%m-%d")}</p>
{client}<p>Loom sends your answer to <b>{html.escape(sent_to)}</b>.</p>
<form method="post" action="{action}">
<input type="hidden" name="ticket" value="{ticket}">
<button type="submit" name="decision" value="approve">Approve</button>
<button type="submit" name="decision" value="deny" class="secondary">Deny</button>
</form>"""


async def _renewal_page(
    pending: dict[str, Any], identity: Identity, email: str, link: consent.LinkState, rid: str
) -> Response:
    """The page of a renewal link for the person `identity` signed in as: the consent's
    bot, its namespaces and roles the person's view reaches, whom it reads for them (its
    audiences, which a renewal keeps) and the later expiry, and a single-use ticket for
    Approve and Deny. Records nothing."""
    subject, org = identity[0], identity[1]
    shown = email or subject
    now = datetime.now(UTC)
    signed_in_at = int(now.timestamp())  # the sign-in that brought the person here
    try:
        c = await consent.renewing(
            link, person=subject, org=org, verified_email=email, signed_in_at=signed_in_at
        )
        person = _person(identity, now)
        set_current_auth(person)  # the page is no registry op: no transport binds the caller
        view, cut = await org_view.org_wide_view_read(person, org)
        audiences = await _audience_lines(org, c.audiences)
    except consent.LinkExpired:
        return _expired(shown, renewal=True)
    except consent.ConsentEnded:
        return _ended(shown)
    except consent.DelegationDisabled:
        return _turned_off(shown)
    except consent.SignInRevoked:
        return _revoked(shown)
    except consent.WrongAccount:
        metrics.record_delegation(outcome="hint_mismatch")
        return _wrong_account(shown)
    except consent.BotNotConsented:
        return _bot_gone(shown)
    except LoomServerError as e:
        return _failed(e, rid, shown, _not_now)
    if view is None or cut:  # a namespace it leaves out may be one the person still reads
        return _not_now(rid, shown)
    ticket = secrets.token_urlsafe(32)
    try:
        await oauth.store.save_pending(
            token_id(ticket),
            {
                "kind": KIND,
                "identity": list(identity),
                "email": email,
                "link": str(pending.get("link", "")),
                "signed_in_at": signed_in_at,
                # The connection the sign-in came through, at its version then; {} for none.
                "sign_in": org_connections.Via.from_pending(pending).pending_fields(),
            },
        )
    except claims.Busy:
        return _not_now(rid, shown)
    # A renewal changes no namespace: one the person can no longer read is not named, and
    # gives the bot nothing through them.
    roles = [(ns, role) for ns, role in c.roles if org_view.admits_org_wide(ns, view)]
    rows = "".join(
        f"<tr><td>{html.escape(ns)}</td><td>{html.escape(role)}</td></tr>" for ns, role in roles
    )
    verb = "read" if all(role == "viewer" for _, role in roles) else "act"
    until = now + timedelta(days=settings.auth_delegation_max_days)
    bot = html.escape(c.bot)
    to = html.escape(oauth.destination(link.return_url)) if link.return_url else ""
    sent = f"<p>Loom sends your answer to <b>{to}</b>.</p>\n" if to else ""
    return _page(
        f"""<h2>Keep letting <b>{bot}</b> {verb} as you?</h2>
<p><b>{bot}</b> of {html.escape(org)} {verb}s as you in Loom until
{c.expires_at.strftime("%Y-%m-%d")}, with these roles:</p>
<table><tr><th>Namespace</th><th>Role</th></tr>{rows}</table>
{audiences}
<p>Until: {until.strftime("%Y-%m-%d")}</p>
{sent}<form method="post" action="{PATH}/decide">
<input type="hidden" name="ticket" value="{ticket}">
<button type="submit" name="decision" value="approve">Approve</button>
<button type="submit" name="decision" value="deny" class="secondary">Deny</button>
</form>""",
        shown=shown,
    )


async def _take(tid: str) -> None:
    """Take the answered ticket. A busy store leaves it to expire: the link it names is
    spent, so it answers nothing again."""
    try:
        await oauth.store.take_pending(tid)
    except claims.Busy:
        log.info("delegation page: the answered ticket is left to expire")


async def _approve_renewal(
    tid: str, ticket: dict[str, Any], link: consent.LinkState, rid: str
) -> Response:
    """Approve the renewal the ticket's page showed (`consent.approve_renewal`), then send
    the browser back with `renewed=1` and no code, or say so when the link carries no
    return URL."""
    identity = ticket["identity"]
    shown = str(ticket.get("email") or identity[0])
    # The renewal's journal record names the writing principal: the person.
    set_current_auth(_person(identity, datetime.now(UTC)))
    try:
        renewed = await consent.approve_renewal(
            link,
            person=str(identity[0]),
            org=str(identity[1]),
            verified_email=str(ticket.get("email") or ""),
            signed_in_at=int(ticket["signed_in_at"]),
        )
    except consent.LinkExpired:
        return _expired(shown, renewal=True)
    except consent.LinkSpent:
        return _used(shown)
    except consent.ConsentEnded:
        await _take(tid)
        return _ended(shown)
    except consent.DelegationDisabled:
        return _turned_off(shown)
    except consent.SignInRevoked:
        return _revoked(shown)
    except consent.WrongAccount:
        metrics.record_delegation(outcome="hint_mismatch")
        return _wrong_account(shown)
    except consent.BotNotConsented:
        return _bot_gone(shown)
    except consent.LinkSpentUnrecorded:
        await _take(tid)
        return _maybe_unrecorded(rid, shown)
    except LoomServerError as e:
        return _failed(e, rid, shown, _unrecorded)
    await _take(tid)
    metrics.record_delegation(outcome="renewed")
    if link.return_url:
        return RedirectResponse(consent.redirect(link, {"renewed": "1"}), 303)
    return _said(
        f"Renewed until {renewed.expires_at.strftime('%Y-%m-%d')}",
        "You can close this page.",
        200,
        shown=shown,
    )


async def _deny(tid: str, link: consent.LinkState, rid: str, shown: str) -> Response:
    """Deny what the ticket's page showed (`consent.deny`), which records nothing, then
    send the browser back with `access_denied`, or say nothing changed when a renewal link
    carries no return URL."""
    try:
        denied = await consent.deny(link)
    except consent.LinkSpent:
        return _used(shown)
    except consent.BotNotConsented:
        return _bot_gone(shown)
    except LoomServerError as e:
        return _failed(e, rid, shown, _not_sent)
    await _take(tid)
    metrics.record_delegation(outcome="denied")
    if not denied:  # a renewal link that carries no return URL
        return _said(
            "Nothing changed", "The bot keeps its consent until it ends.", 200, shown=shown
        )
    return RedirectResponse(denied, 303)


@router.post(f"{PATH}/decide")
async def decide(request: Request) -> Response:
    """Approve or deny what the ticket's page showed. Approve records the consent through
    `consent.approve` with the ticket's namespaces and roles, or, for a renewal link,
    extends the consent it names (`_approve_renewal`); Deny records none (`consent.deny`).
    Both spend the link, and then the ticket."""
    rid = _bound(request)
    f = await oauth.form_body(request)
    tid = token_id(f.get("ticket", ""))
    expired = _said("This approval has expired", "Open the bot's link again.", 400)
    try:
        ticket = await oauth.store.pending(tid)
    except claims.Busy:
        return _unrecorded(rid) if f.get("decision") == "approve" else _not_sent(rid)
    if ticket is None or ticket.get("kind") != KIND:
        return expired
    identity = ticket["identity"]
    shown = str(ticket.get("email") or identity[0])
    link = await _open(str(ticket["link"]), rid, shown)
    if isinstance(link, Response):
        return link
    if f.get("decision") != "approve":
        return await _deny(tid, link, rid, shown)
    sign_in = ticket.get("sign_in") or {}
    try:
        changed = bool(org_connections.Via.from_pending(sign_in).connection_id) and (
            await oauth.pending_connection(sign_in) is None
        )
    except LoomServerError as e:
        return _failed(e, rid, shown, _unrecorded)
    if changed:  # the org connection changed since the sign-in: nothing is recorded through it
        await _take(tid)
        return expired
    if link.renew_of:
        return await _approve_renewal(tid, ticket, link, rid)
    held = [(str(ns), str(role)) for ns, role in ticket["roles"]]

    async def on_the_page(_: machines.Machine) -> list[tuple[str, str]]:
        return held  # what the page showed; approve drops what the bot no longer holds

    # The consent's journal records name the writing principal: the person.
    set_current_auth(_person(identity, datetime.now(UTC)))
    try:
        _, url = await consent.approve(
            link,
            person=str(identity[0]),
            org=str(identity[1]),
            verified_email=str(ticket.get("email") or ""),
            signed_in_at=int(ticket["signed_in_at"]),
            shown=on_the_page,
        )
    except consent.LinkExpired:
        return _expired(shown)
    except consent.LinkSpent:
        return _used(shown)
    except consent.DelegationDisabled:
        return _turned_off(shown)
    except consent.SignInRevoked:
        return _revoked(shown)
    except consent.WrongAccount:
        metrics.record_delegation(outcome="hint_mismatch")
        return _wrong_account(shown)
    except consent.BotNotConsented:
        return _bot_gone(shown)
    except consent.NothingOffered:
        return _nothing(shown)
    except consent.BotNotTold:
        await _take(tid)
        return _untold(rid, shown)
    except consent.LinkSpentUnrecorded:
        await _take(tid)
        return _maybe_unrecorded(rid, shown)
    except LoomServerError as e:
        return _failed(e, rid, shown, _unrecorded)
    await _take(tid)
    metrics.record_delegation(outcome="approved")
    return RedirectResponse(url, 303)


async def public_client_page(
    pending: Mapping[str, Any], identity: Identity, email: str
) -> Response:
    """The authorization page of the public client `pending` names, for the person
    `identity` signed in as (with the verified `email` of an identity provider sign-in, ''
    for a password one): the bot the person's own org registers the client's URL to
    (`_not_registered` for none), and the namespaces it would read as them with a role on
    each (`consent.offered`), with the client's host and where the answer goes. What it
    shows is kept in a single-use ticket of kind `PUBLIC_CLIENT` for Approve and Deny.
    Records nothing."""
    rid = _request_id()
    subject, org = identity[0], identity[1]
    shown = email or subject
    client_id = str(pending["client_id"])
    now = datetime.now(UTC)
    signed_in_at = int(now.timestamp())  # the sign-in that brought the person here
    if not settings.auth_delegation_enabled:
        return _turned_off(shown)
    try:
        with consent.unavailable("read the client's registration"):
            bot = await machines.by_client_id_url(org, client_id)
        if bot is None:
            return _not_registered(shown)
        await consent.refuse_revoked(subject, org=org, signed_in_at=signed_in_at)
        person = _person(identity, now)
        set_current_auth(person)  # the page is no registry op: no transport binds the caller
        roles = await consent.offered(bot, person)
    except consent.SignInRevoked:
        return _revoked(shown)
    except LoomServerError as e:
        return _failed(e, rid, shown, _client_not_now)
    if not roles:
        return _nothing(shown)
    ticket = secrets.token_urlsafe(32)
    try:
        await oauth.store.save_pending(
            token_id(ticket),
            {
                "kind": PUBLIC_CLIENT,
                "client_id": client_id,
                "redirect_uri": pending["redirect_uri"],
                "code_challenge": pending["code_challenge"],
                "mcp_state": pending["mcp_state"],
                "identity": list(identity),
                "email": email,
                "bot": bot["name"],
                "roles": [list(pair) for pair in roles],
                "signed_in_at": signed_in_at,
                # The connection the sign-in came through, at its version then; {} for none.
                "sign_in": org_connections.Via.from_pending(pending).pending_fields(),
            },
        )
    except claims.Busy:
        return _client_not_now(rid, shown)
    form = _consent_form(
        bot["name"],
        org,
        roles,
        audiences=await _audience_lines(org, ()),
        until=now + timedelta(days=settings.auth_delegation_max_days),
        sent_to=oauth.destination(str(pending["redirect_uri"])),
        action="/oauth/authorize/approve",
        ticket=ticket,
        client_host=urlsplit(client_id).hostname or client_id,
    )
    return _page(form, shown=shown)


async def decide_public_client(
    tid: str, ticket: Mapping[str, Any], decision: str, *, iss: str
) -> Response:
    """Approve or deny the public client the ticket's page showed, in an org this cell still
    holds active (`_client_org_refusal`). Approve records the consent on the ticket's
    namespaces and roles, less any the bot no longer holds, while the person's org still
    registers the client's URL to the ticket's bot (`_approve_public`; else the expired page
    and nothing recorded), then spends the ticket and sends the browser to the client with a
    code and `iss`. Deny spends it and sends the browser back with `access_denied`,
    recording nothing. A failure before the ticket is spent leaves the same choice to be sent
    again. Of two submits, the one that spends the ticket answers the client: an Approve that
    loses to a Deny has recorded its consent, which stays live, listed in the person's
    `delegation.list`, until they revoke it, though the client was sent no code."""
    rid = _request_id()
    identity = ticket["identity"]
    subject, org = str(identity[0]), str(identity[1])
    shown = str(ticket.get("email") or subject)
    if refused := await _client_org_refusal(org, rid, shown):
        return refused
    approved = decision == "approve"
    code = ""  # what an Approve sends the client
    recorded: list[list[str]] = []  # and the namespace roles it recorded
    if approved:
        done = await _approve_public(tid, ticket, rid, shown)
        if isinstance(done, Response):
            return done
        code, recorded = done
    if await oauth.store.take_pending(tid) is None:
        return _client_expired(shown)  # the other submit answered
    client_id, redirect_uri = str(ticket["client_id"]), str(ticket["redirect_uri"])
    await audit.emit(
        "auth.connect_approved" if approved else "auth.connect_denied",
        org=org,
        namespace="-",
        actor=subject,
        subject={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "bot": str(ticket["bot"]),
            # What the consent recorded, named as `auth.delegation_granted` names it.
            **({"ns_roles": recorded} if approved else {}),
        },
    )
    metrics.record_delegation(outcome="approved" if approved else "denied")
    answer = {"code": code} if approved else {"error": "access_denied"}
    return oauth.back_to_client(redirect_uri, answer, str(ticket["mcp_state"]), iss=iss)


async def _client_org_refusal(org: str, rid: str, shown: str) -> Response | None:
    """The page that answers a public client's Approve or Deny instead, for an org this cell
    no longer holds active since the page (suspended, with no registry row, or held
    elsewhere), as `_open` checks a link's org; None to carry on. The answer's writes are
    bounded by the deadline drawn here."""
    write_deadline.start()  # before the check that admits the org
    try:
        await tenancy.ensure_held(org, None)  # no principal: nothing is placed
    except LoomServerError as e:
        return _org_refused(e, shown, client=True) or _failed(e, rid, shown, _client_unrecorded)
    return None


async def _approve_public(
    tid: str, ticket: Mapping[str, Any], rid: str, shown: str
) -> tuple[str, list[list[str]]] | Response:
    """Record the consent the ticket's page showed (`consent.approve_public`): the client's
    code and the namespace roles recorded, or the page that answers instead. The ticket is
    spent here only when nothing it holds can be approved any more."""
    identity = ticket["identity"]
    sign_in = ticket.get("sign_in") or {}
    try:
        changed = bool(org_connections.Via.from_pending(sign_in).connection_id) and (
            await oauth.pending_connection(sign_in) is None
        )
    except LoomServerError as e:
        return _failed(e, rid, shown, _client_unrecorded)
    if changed:  # the org connection changed since the sign-in: nothing is recorded
        await _take(tid)
        return _client_expired(shown)
    # The consent's journal records name the writing principal: the person.
    set_current_auth(_person(identity, datetime.now(UTC)))
    try:
        granted, code = await consent.approve_public(
            str(identity[1]),
            str(ticket["bot"]),
            str(identity[0]),
            client_id=str(ticket["client_id"]),
            roles=[(str(ns), str(role)) for ns, role in ticket["roles"]],
            redirect_uri=str(ticket["redirect_uri"]),
            code_challenge=str(ticket["code_challenge"]),
            signed_in_at=int(ticket["signed_in_at"]),
        )
    except consent.ClientNotRegistered:
        await _take(tid)
        return _client_expired(shown)
    except consent.NothingOffered:
        await _take(tid)
        return _nothing(shown)
    except consent.DelegationDisabled:
        return _turned_off(shown)
    except consent.SignInRevoked:
        return _revoked(shown)
    except consent.ClientNotTold:
        return _client_untold(rid, shown)
    except LoomServerError as e:
        return _failed(e, rid, shown, _client_unrecorded)
    return code, [list(pair) for pair in granted.roles]
