"""A person's consent to a bot reading as them: the consent store, the signed consent link
and the authorization code an approval answers.

1. A bot registered with `delegation: consented` asks for a person's consent link
   (`delegation.consent_link`, with its own token): a signed state binding the org, the bot,
   the person's address on the bot's platform (`hint`), one of the bot's registered redirect
   URIs, the bot's own state and its PKCE challenge, and a nonce. It lives
   `auth_delegation_link_ttl_s`.
2. The person signs in and opens the authorization page (`server.auth.delegation_page`), or
   calls `delegation.grant` from their own session. Both show and record `offered`: the
   bot's live roles cut to the person's org-wide view, so a namespace the person may not
   read is never named to them.
3. Approve runs `approve`, the one path for both: the link fresh, the bot active and
   consented, the person the link was made for, the nonce spent once, then the consent row
   (`grant`) and a redirect to the bot with an authorization code and its state.

4. The bot redeems the code at the token endpoint with a proof of its key, the PKCE
   verifier and the redirect URI (`redeem_code`), for an access token and a refresh grant.
5. With the refresh grant and a fresh proof of its key each time, the bot exchanges for
   short-lived access tokens (`exchange`) that read as the person within the bot's roles:
   `sub` and `creator` the person, `act` the bot, `delegation_id` the consent, which is
   also the token's parent, so a revoke ends them. The consent row is read at every
   exchange; every request checks the revocation list, the bot's row and the person's
   account (`verify`), never the consent row.

The link, the code and the refresh grant are artifacts signed by the keyring for audiences
of their own (`jwt.sign_artifact`), which `verify_token` refuses as bearers. A consent is rows of
`loom.delegation_consents`, one per version, written through `governed_write`: a new
consent, or a renewal of a live one under the same `consent_id`, widens; a revoke writes the
revocation of every token whose parents name the consent first, then a tombstone version,
which restricts. Every read is a decision statement with sequential consistency.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from urllib.parse import urlencode

from server.auth import (
    aliases,
    authz,
    bot_flags,
    fail_closed,
    machines,
    org_host,
    org_view,
    reader_identity,
    revocation,
)
from server.auth.delegation import creator_account_active
from server.auth.jwt import (
    AuthInfo,
    AuthorizationClaims,
    AuthUnavailable,
    TokenError,
    mint_token,
    new_jti,
    open_artifact,
    sign_artifact,
)
from server.core import ch, governance_journal
from server.core.datetimes import as_aware_utc, iso_utc_ms, naive_utc_now_ms, to_naive_utc
from server.core.errors import BackendUnavailableError, LoomServerError
from server.core.versions import next_version
from server.observability import audit, metrics
from server.settings import settings

log = logging.getLogger(__name__)

TABLE: Final = "loom.delegation_consents"
# schemas/migrations/320_delegation_consents.sql: the consent link and the authorization page
# wait until every live process runs it (`machines.fleet_at`), so no process without the
# page sees a delegation sign-in.
DELEGATION_CONSENTS_MIGRATION: Final = 320
# schemas/migrations/321_delegation_gate.sql: code redemption and the token exchange wait
# until every live process runs it: an older one would serve a delegation token as the
# person's own child token, without its bot and without the checks of every request.
DELEGATION_MIGRATION: Final = 321
# RFC 8693 token types of the exchange: the bot's key proof, its refresh grant, the answer.
JWT_TOKEN_TYPE: Final = "urn:ietf:params:oauth:token-type:jwt"
REFRESH_TOKEN_TYPE: Final = "urn:ietf:params:oauth:token-type:refresh_token"
ACCESS_TOKEN_TYPE: Final = "urn:ietf:params:oauth:token-type:access_token"
PERSON: Final = "person"
# The authorization page a consent link opens (server/auth/delegation_page.py).
PAGE_PATH: Final = "/oauth/delegate"
CODE_TTL_S: Final = 60  # not a setting: a code is redeemed the moment the bot receives it
# The longest a token minted under a consent may outlive it: a revoked consent's entry in
# the revocation list lasts this long past the consent's own expiry.
# not a setting: the entry must outlast every delegation token, whatever lifetime one has
TOKEN_TTL_MAX_S: Final = 900
# Past a link's own expiry, how long its spent nonce is kept: a clock a little behind
# still finds it spent.
_SPENT_GRACE_S: Final = 60  # not a setting: a margin for clock skew, not a policy
# The longest link state issued; the bot's return URL, its state and the person's hint
# share it. A sign-in at an identity provider carries it in its sealed cookie
# (`oauth.COOKIE_MAX`) beside the sign-in's own fields, and `delegation.grant` takes a
# state up to this long.
STATE_MAX: Final = 2048  # not a setting: the sealed cookie's size bounds it
# The longest redirect URI a delegating bot registers: a quarter of a link's state. Beside
# it, a link signed with an RSA key of 2048 bits has room for a hint and a state of a few
# hundred characters, and one of 4096 bits with long org and bot names for a short hint,
# so every registered URI fits a link.
RETURN_URL_MAX: Final = STATE_MAX // 4
_COLUMNS: Final = (
    "bot_id, person_id, consent_id, kind, group_name, namespaces, audiences, client_kind, "
    "granted_by, granted_at, expires_at, revoked"
)


class ConsentUnavailable(BackendUnavailableError):
    """503: a consent read or write, a link's nonce or the person's directory rows could
    not be read or written; nothing was recorded. Resend, or ask the bot for a new link."""


class LinkExpired(ValueError):
    """The consent link is past its expiry: it records nothing."""


class LinkInvalid(ValueError):
    """Not a consent link this deployment signed."""


class LinkSpent(ValueError):
    """The consent link was approved already."""


class LinkTooLong(ValueError):
    """The bot's return URL, its state and the person's hint, which share one link, make
    the link's state longer than `STATE_MAX`, which a sign-in at an identity provider
    cannot carry."""


class WrongAccount(ValueError):
    """The signed-in person is not the one the link was made for, or is of another org."""


class DelegationDisabled(ValueError):
    """`auth_delegation_enabled` is off: no bot reads as a person here."""


class BotNotConsented(ValueError):
    """The link's bot is gone, disabled, no longer registered with `delegation:
    consented`, or no longer registers the link's return URL."""


@dataclass(frozen=True)
class Consent:
    org: str
    bot: str
    person: str
    consent_id: str
    kind: str
    group: str
    namespaces: tuple[str, ...]
    audiences: tuple[str, ...]
    client_kind: str
    granted_at: datetime
    expires_at: datetime
    revoked: bool
    # Who approved it: the person, or an admin on their behalf.
    granted_by: str = ""


@dataclass(frozen=True)
class Delegation:
    """The consent a request's delegation token reads under (`verify`)."""

    consent_id: str
    bot: str
    person: str
    audience: str
    client_kind: str


@dataclass(frozen=True)
class RefreshGrant:
    """What a refresh grant signs (`read_grant`): the consent of `person` for `bot` in
    `org`."""

    org: str
    bot: str
    person: str
    consent_id: str


@dataclass(frozen=True)
class LinkState:
    org: str
    bot: str
    hint: str
    return_url: str
    client_state: str
    code_challenge: str
    nonce: str
    expires_at: datetime


@contextmanager
def _unavailable(what: str) -> Iterator[None]:
    """A store failure inside the block as ConsentUnavailable; a coded error as raised."""
    try:
        yield
    except LoomServerError:
        raise
    except Exception as e:  # any store failure answers a retryable 503, never a 500
        log.warning("delegation consent: %s failed: %s", what, type(e).__name__)
        raise ConsentUnavailable(f"Loom could not {what} now; retry", retryable=True) from e


def _consent(org: str, row: Mapping[str, Any]) -> Consent:
    return Consent(
        org=org,
        bot=str(row["bot_id"]),
        person=str(row["person_id"]),
        consent_id=str(row["consent_id"]),
        kind=str(row["kind"]),
        group=str(row["group_name"]),
        namespaces=tuple(str(ns) for ns in row["namespaces"]),
        audiences=tuple(str(a) for a in row["audiences"]),
        client_kind=str(row["client_kind"]),
        granted_at=as_aware_utc(row["granted_at"]),
        expires_at=as_aware_utc(row["expires_at"]),
        revoked=bool(row["revoked"]),
        granted_by=str(row["granted_by"]),
    )


async def _one(sql: str, params: dict[str, Any], tag: str) -> dict[str, Any] | None:
    """A decision statement's first row, read with sequential consistency."""
    with _unavailable("read the consent"), ch.query_tag(tag), ch.sequential_reads():
        rows = await ch.get_client().query_all(sql, params, settings=ch.decision_settings())
    return rows[0] if rows else None


# ---- the store -----------------------------------------------------------------------------


async def live(org: str, bot: str, person: str) -> Consent | None:
    """The person's live consent for the bot: not revoked and not expired. None for none;
    ConsentUnavailable when it cannot be read."""
    row = await _one(
        f"""
        SELECT {_COLUMNS}
        FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND bot_id = {{bot:String}} AND person_id = {{person:String}}
          AND kind = '{PERSON}' AND revoked = 0 AND expires_at > now64(3)
        ORDER BY granted_at DESC
        LIMIT 1
        """,
        {"org": org, "bot": bot, "person": person},
        "delegation.consent_live",
    )
    return None if row is None else _consent(org, row)


async def by_id(org: str, consent_id: str) -> Consent | None:
    """A person's consent by its id, revoked and expired ones too, whatever its bot and
    person: the caller compares them with what it holds."""
    row = await _one(
        f"""
        SELECT {_COLUMNS}
        FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND consent_id = {{cid:String}} AND kind = '{PERSON}'
        LIMIT 1
        """,
        {"org": org, "cid": consent_id},
        "delegation.consent_by_id",
    )
    return None if row is None else _consent(org, row)


async def _write(row: dict[str, Any], stored: Consent | None) -> None:
    """One version of a consent, past the newest of its key on ClickHouse's clock, through
    the governance journal, compared with `stored`, the version a sequential read just
    returned (None: the key has none): a widening is recorded after the row commits, a
    restriction before it, and a restriction that cannot be recorded writes nothing."""
    client = ch.get_client()
    key = {k: row[k] for k in ("org", "bot_id", "person_id", "consent_id")}

    async def write() -> None:
        version = await next_version(client, TABLE, key)
        await client.insert(TABLE, [{**row, "version": version}])

    held = [] if stored is None else [_row(stored)]
    with _unavailable("record the consent"):
        await governance_journal.governed_write(TABLE, [row], write, stored=held)


def _row(consent: Consent) -> dict[str, Any]:
    return {
        "org": consent.org,
        "bot_id": consent.bot,
        "person_id": consent.person,
        "consent_id": consent.consent_id,
        "kind": consent.kind,
        "group_name": consent.group,
        "namespaces": list(consent.namespaces),
        "audiences": list(consent.audiences),
        "client_kind": consent.client_kind,
        "granted_by": consent.granted_by,
        "granted_at": to_naive_utc(consent.granted_at),
        "expires_at": to_naive_utc(consent.expires_at),
        "revoked": int(consent.revoked),
        "revoked_by": "",
        "revoked_at": None,
    }


def _audited(consent: Consent, *, renewed: bool) -> dict[str, Any]:
    return {
        "bot": consent.bot,
        "person": consent.person,
        "consent_id": consent.consent_id,
        "namespaces": list(consent.namespaces),
        "expires_at": iso_utc_ms(consent.expires_at),
        "renewed": renewed,
    }


async def grant(
    org: str,
    bot: str,
    person: str,
    *,
    namespaces: list[str],
    audiences: list[str],
    days: int,
    by: str,
) -> Consent:
    """Record the person's consent for the bot on `namespaces`, lasting `days`: a new
    version of their live consent, which keeps its id, or else a new consent. The row, its
    widening record, then the audit row."""
    current = await live(org, bot, person)
    now = as_aware_utc(naive_utc_now_ms())  # what the DateTime64(3) column keeps
    consent = Consent(
        org=org,
        bot=bot,
        person=person,
        consent_id=current.consent_id if current else secrets.token_hex(16),
        kind=PERSON,
        group="",
        namespaces=tuple(namespaces),
        audiences=tuple(audiences),
        client_kind="confidential",
        granted_at=now,
        expires_at=now + timedelta(days=days),
        revoked=False,
        granted_by=by,
    )
    await _write(_row(consent), current)
    await audit.emit(
        "auth.delegation_granted",
        org=org,
        namespace="-",
        actor=by,
        subject=_audited(consent, renewed=current is not None),
    )
    return consent


async def revoke(org: str, consent_id: str, *, by: str, reason: str) -> None:
    """End the consent `consent_id` of `org`, as a sequential read finds it: every token
    whose parents name it is revoked first, until the longest a delegation token can
    outlive the consent, then the tombstone version (with its restrictive record before
    it). A consent revoked already, or none, writes nothing."""
    current = await by_id(org, consent_id)
    if current is None or current.revoked:
        return
    expires_at = current.expires_at + timedelta(seconds=TOKEN_TTL_MAX_S)
    with _unavailable("revoke the consent's tokens"):
        await revocation.revoke(
            current.consent_id, expires_at=expires_at, reason=reason, revoked_by=by
        )
    tombstone = {
        **_row(current),
        "revoked": 1,
        "revoked_by": by,
        "revoked_at": naive_utc_now_ms(),
    }
    await _write(tombstone, current)
    await audit.emit(
        "auth.delegation_revoked",
        org=org,
        namespace="-",
        actor=by,
        subject=_audited(current, renewed=False),
    )


# ---- the link and the code -----------------------------------------------------------------


def _audience(artifact: str) -> str:
    return f"{settings.jwt_audience}#delegation-{artifact}"


def link(
    org: str,
    bot: str,
    *,
    hint: str,
    return_url: str,
    client_state: str,
    code_challenge: str,
    now: datetime,
) -> tuple[str, datetime]:
    """The signed state of a consent link and when it expires; LinkTooLong past
    `STATE_MAX`. Never logged: it names the person's address."""
    issued = int(now.timestamp())
    ttl = settings.auth_delegation_link_ttl_s
    claims = {
        "sub": machines.subject(bot),
        "org": org,
        "hint": hint,
        "ret": return_url,
        "cst": client_state,
        "cc": code_challenge,
        "jti": secrets.token_hex(16),
    }
    state = sign_artifact(claims, audience=_audience("link"), ttl_s=ttl, issued_at=issued)
    if len(state) > STATE_MAX:
        raise LinkTooLong(f"the link would be {len(state)} characters, past {STATE_MAX}")
    return state, datetime.fromtimestamp(issued + ttl, UTC)


def page_url(org: str, state: str) -> str:
    """Where the link opens the authorization page: the org's own host when this server
    serves it, so a sign-in through the org's identity provider starts there; else the
    deployment's issuer."""
    base = (
        org_host.origin(org)
        if org_host.serves(org)
        else (settings.oauth_issuer or settings.public_base_url).rstrip("/")
    )
    return f"{base}{PAGE_PATH}?{urlencode({'state': state})}"


def read_link(state: str, *, now: datetime) -> LinkState:
    """The link `state` signs. LinkExpired past its expiry, LinkInvalid for a state this
    deployment did not sign as a link (a code included), ConsentUnavailable while the
    keyring cannot be read."""
    try:
        claims = open_artifact(state, audience=_audience("link"))
    except AuthUnavailable as e:
        raise ConsentUnavailable("the signing keyring is not read; retry", retryable=True) from e
    except TokenError as e:
        raise (LinkExpired if e.reason == "expired" else LinkInvalid)(str(e)) from e
    subject = claims.get("sub")
    fields = (claims.get(k) for k in ("org", "hint", "ret", "cst", "cc", "jti"))
    org, hint, ret, cst, cc, nonce = fields
    texts = (subject, org, hint, ret, cst, cc, nonce)
    if not all(isinstance(v, str) for v in texts) or not str(subject).startswith("sa:"):
        raise LinkInvalid("not a consent link")
    expires_at = datetime.fromtimestamp(claims["exp"], UTC)
    if expires_at <= now:
        raise LinkExpired("the consent link has expired")
    return LinkState(
        org=str(org),
        bot=str(subject).removeprefix("sa:"),
        hint=str(hint),
        return_url=str(ret),
        client_state=str(cst),
        code_challenge=str(cc),
        nonce=str(nonce),
        expires_at=expires_at,
    )


def _code(consent: Consent, state: LinkState, now: datetime) -> str:
    """The authorization code an approval answers: the bot redeems it, with the PKCE
    verifier, at the token endpoint once, within `CODE_TTL_S`."""
    claims = {
        "sub": consent.person,
        "act": machines.subject(consent.bot),
        "org": consent.org,
        "cid": consent.consent_id,
        "ret": state.return_url,
        "cc": state.code_challenge,
        "jti": secrets.token_hex(16),
    }
    return sign_artifact(
        claims, audience=_audience("code"), ttl_s=CODE_TTL_S, issued_at=int(now.timestamp())
    )


def redirect(state: LinkState, params: dict[str, str]) -> str:
    """The bot's return URL with `params` and the bot's own state."""
    query = {**params, **({"state": state.client_state} if state.client_state else {})}
    sep = "&" if "?" in state.return_url else "?"
    return f"{state.return_url}{sep}{urlencode(query)}"


# ---- who approves, what they are shown, and the approval -----------------------------------


async def hint_matches(org: str, person: str, *, hint: str, verified_email: str = "") -> bool:
    """Whether `person` is who the link was made for: the hint, in lower case, is the
    sign-in's verified email or one of the person's verified emails, or it names the same
    person as `person` does. ConsentUnavailable when the directory cannot be read."""
    wanted = hint.strip().lower()
    if not wanted:
        return False
    if verified_email and wanted == verified_email.strip().lower():
        return True
    with _unavailable("read who you are"):
        reader = await reader_identity.resolve_reader(org, person)
        if reader is not None and wanted in reader.emails:
            return True
        named = await aliases.canonical_subject(org, hint.strip())
        return named == await aliases.canonical_subject(org, person)


async def consented_bot(org: str, bot: str) -> machines.Machine:
    """The active bot of `org` registered with `delegation: consented`. BotNotConsented
    otherwise; ConsentUnavailable when its row cannot be read."""
    with _unavailable("read the bot"):
        m = await machines.get(bot)
    if m is None or m["org"] != org or bot_flags.from_row(m).delegation != "consented":
        raise BotNotConsented(f"bot {bot!r} does not read as people")
    return m


async def returning_bot(state: LinkState) -> machines.Machine:
    """The link's bot, as `consented_bot` reads it, while it still registers the link's
    return URL: a replace may drop a URI while links naming it are out, and nothing an
    answer carries goes there. BotNotConsented otherwise."""
    m = await consented_bot(state.org, state.bot)
    if state.return_url not in m["redirect_uris"]:
        raise BotNotConsented(
            f"bot {state.bot!r} no longer sends people back to this link's return URL"
        )
    return m


async def opened_by(
    state: LinkState, *, person: str, org: str, verified_email: str, now: datetime
) -> machines.Machine:
    """Check that `person` of `org` may approve the link now, and return its bot: the link
    fresh, delegation on, the person the one it was made for, in its org, and the bot
    consented with the link's return URL still registered. Nobody else learns what the
    bot's row says."""
    if state.expires_at <= now:
        raise LinkExpired("the consent link has expired")
    if not settings.auth_delegation_enabled:
        raise DelegationDisabled("delegation is turned off in this deployment")
    if org != state.org or not await hint_matches(
        org, person, hint=state.hint, verified_email=verified_email
    ):
        raise WrongAccount("this approval link was made for another account")
    return await returning_bot(state)


async def offered(m: machines.Machine, person: AuthInfo) -> list[tuple[str, str]]:
    """What the authorization page shows and a consent records: the bot's live roles (at
    most viewer for a read-only bot), in its ceiling's order, on the namespaces the person's
    org-wide view reaches. A restricted namespace the person holds no direct grant on, or a
    collection they may not read, is left out, named and counted nowhere. The view reads the
    bound caller: bind `person` first. ConsentUnavailable when the view cannot be told."""
    with _unavailable("read the bot's namespaces"):
        roles, view = await asyncio.gather(
            machines.live_roles(m), org_view.org_wide_view(person, m["org"])
        )
    if view is None:
        raise ConsentUnavailable("Loom could not tell what you may read; retry", retryable=True)
    read_only = bot_flags.from_row(m).read_only
    return [
        (ns, "viewer" if read_only else role)
        for ns, role in roles
        if org_view.admits_org_wide(ns, view)
    ]


async def _spend(state: LinkState) -> bool:
    """Spend the link's nonce; False when it was spent already."""
    from server.auth import claims
    from server.auth.oauth import store

    until = int(state.expires_at.timestamp()) + _SPENT_GRACE_S
    try:
        return await store.use_once(f"delegation-link:{state.nonce}", until)
    except claims.Busy as e:
        raise ConsentUnavailable("Loom could not spend the link now", retryable=True) from e


async def approve(
    state: LinkState,
    *,
    person: str,
    org: str,
    verified_email: str,
    shown: Callable[[machines.Machine], Awaitable[list[str]]],
) -> tuple[Consent, str]:
    """The one approval, for the page and `delegation.grant` alike: `opened_by`'s checks,
    then `shown(bot)`, the namespaces the person was shown (`offered`, never empty), the
    link's nonce spent once, the consent on exactly those, and the redirect to the bot with
    a code and its state. A failure after the nonce is spent needs a new link."""
    now = datetime.now(UTC)
    m = await opened_by(state, person=person, org=org, verified_email=verified_email, now=now)
    namespaces = await shown(m)
    if not await _spend(state):
        raise LinkSpent("this approval link was used already")
    consent = await grant(
        org,
        state.bot,
        person,
        namespaces=namespaces,
        audiences=[],
        days=settings.auth_delegation_max_days,
        by=person,
    )
    return consent, redirect(state, {"code": _code(consent, state, now)})


# ---- the code, the refresh grant and the token ---------------------------------------------


def _refused(
    description: str, *, error: str = "invalid_grant", outcome: str = "refused"
) -> machines.Refused:
    """The token endpoint's refusal of a redemption or an exchange (`error` its OAuth
    code), counted under `outcome`."""
    metrics.record_delegation(outcome=outcome)
    return machines.Refused(error, description)


@contextmanager
def _counted_unavailable() -> Iterator[None]:
    """A redemption or an exchange that could not read what decides it, counted."""
    try:
        yield
    except BackendUnavailableError:
        metrics.record_delegation(outcome="unavailable")
        raise


def _artifact(token: str, kind: str) -> dict[str, Any]:
    """The claims of a code or refresh grant; `invalid_grant` for one this deployment did
    not sign as one, or past its `exp`; ConsentUnavailable while the keyring is not read."""
    try:
        return open_artifact(token, audience=_audience(kind))
    except AuthUnavailable as e:
        raise ConsentUnavailable("the signing keyring is not read; retry", retryable=True) from e
    except TokenError:
        raise _refused(f"not a delegation {kind} of this deployment, or it expired") from None


def _consented(m: machines.Machine) -> None:
    """Refuse a bot no longer registered with `delegation: consented`."""
    if bot_flags.from_row(m).delegation != "consented":
        raise _refused(f"bot {m['name']!r} does not read as people", error="unauthorized_client")


def refresh_grant(consent: Consent, *, client_id: str, now: datetime) -> str:
    """The refresh grant a redeemed code answers, with no row of its own: the bot
    exchanges it, with a fresh proof of its key each time, for access tokens. It outlives
    the consent by `auth_delegation_max_days`, so a renewal never strands it: the consent
    row, read at every exchange, decides whether a token is minted."""
    issued = int(now.timestamp())
    ttl = int(consent.expires_at.timestamp()) - issued + settings.auth_delegation_max_days * 86400
    claims = {
        "sub": consent.person,
        "act": machines.subject(consent.bot),
        "org": consent.org,
        "cid": consent.consent_id,
        "client_id": client_id,
    }
    return sign_artifact(claims, audience=_audience("refresh"), ttl_s=ttl, issued_at=issued)


def read_grant(token: str, *, bot: str) -> RefreshGrant:
    """The refresh grant `token` signs for `bot`; `invalid_grant` for one this deployment
    did not sign, past its `exp`, or another bot's; ConsentUnavailable while the keyring is
    not read."""
    claims = _artifact(token, "refresh")
    fields = [claims.get(k) for k in ("org", "sub", "act", "cid")]
    if not all(isinstance(v, str) and v for v in fields):
        raise _refused("not a delegation refresh grant")
    org, person, act, cid = (str(v) for v in fields)
    if act != machines.subject(bot):
        raise _refused("this refresh grant is another bot's")
    return RefreshGrant(org=org, bot=bot, person=person, consent_id=cid)


async def redeem_code(
    m: machines.Machine, *, code: str, redirect_uri: str, code_verifier: str, since: int
) -> dict[str, Any]:
    """Redeem the authorization code an approval sent bot `m` (its key already proved) for
    an access token and a refresh grant: the code the bot's, for this redirect URI and
    PKCE verifier, unspent, and its consent live. `since` was taken before anything was
    read."""
    from server.auth import claims as keeper
    from server.auth.oauth import store, verify_pkce_s256

    with _counted_unavailable():
        code_claims = _artifact(code, "code")
        held = [code_claims.get(k) for k in ("org", "sub", "act", "cid", "ret", "cc", "jti")]
        if not all(isinstance(v, str) for v in held):
            raise _refused("not a delegation code")
        org, person, act, cid, ret, challenge, jti = (str(v) for v in held)
        if (org, act) != (m["org"], machines.subject(m["name"])):
            raise _refused("this code was issued to another bot")
        if redirect_uri != ret or not (
            code_verifier.isascii() and verify_pkce_s256(code_verifier, challenge)
        ):
            raise _refused("the redirect_uri or the code_verifier is not the code's")
        try:
            fresh = await store.use_once(f"delegation-code:{jti}", int(code_claims["exp"]) + 60)
        except keeper.Busy as e:
            raise ConsentUnavailable("Loom could not spend the code now", retryable=True) from e
        if not fresh:
            raise _refused("this code was used already")
        consent = await _live_consent(m, RefreshGrant(org, m["name"], person, cid))
        answer = await _issue(m, consent, since)
    return {**answer, "refresh_token": refresh_grant(consent, client_id=m["name"], now=_now())}


async def exchange(m: machines.Machine, grant: RefreshGrant, *, since: int) -> dict[str, Any]:
    """An access token for bot `m` (its key already proved) under `grant`, its refresh
    grant: the bot consented and the consent live, read strongly. `since` was taken before
    anything was read."""
    with _counted_unavailable():
        consent = await _live_consent(m, grant)
        answer = await _issue(m, consent, since)
    return {**answer, "issued_token_type": ACCESS_TOKEN_TYPE}


def _now() -> datetime:
    return datetime.now(UTC)


async def _live_consent(m: machines.Machine, grant: RefreshGrant) -> Consent:
    """The consent `grant` names, of bot `m` in its org and still live; `invalid_grant`
    otherwise, `unauthorized_client` for a bot that no longer reads as people. A consent
    of another bot or person reads as a missing one."""
    _consented(m)
    if grant.org != m["org"]:
        raise _refused("this refresh grant is of another org than the bot's")
    consent = await by_id(grant.org, grant.consent_id)
    if consent is not None and (consent.bot, consent.person) != (grant.bot, grant.person):
        consent = None
    if consent is None or consent.revoked:
        raise _refused("the consent was revoked")
    if consent.expires_at <= _now():
        raise _refused("the consent expired; ask the person again")
    return consent


async def _issue(m: machines.Machine, consent: Consent, since: int) -> dict[str, Any]:
    """The access token that reads as `consent`'s person for bot `m`: the person's
    subject and creator, the bot as `act`, the consent as its parent, and as namespace
    roles the consent's namespaces within the bot's live roles (viewer for a read-only
    bot). It lives `auth_delegation_token_ttl_s`, never past the consent. The bot and the
    person not revoked since `since`, and the person's account active and provisioned."""
    from server.auth import login, scim

    bot = machines.subject(m["name"])
    with _unavailable("read the revocations"):
        revoked = await revocation.subjects_revoked(
            [bot, consent.person], issued_at=since, org=consent.org
        )
    if revoked:
        raise _refused("the bot or the person is revoked", outcome="inactive")
    fail_closed.reset()
    if not await creator_account_active(consent.org, consent.person):
        if fail_closed.unreadable():
            raise ConsentUnavailable("Loom could not read the person's account; retry")
        raise _refused("the person's account is not active", outcome="inactive")
    try:
        unprovisioned = await scim.refuses_subject(
            consent.person, org=consent.org, home=consent.org, issued_at=since
        )
    except login.SignInUnavailable as e:
        raise ConsentUnavailable("Loom could not read the person's provisioning; retry") from e
    if unprovisioned:
        raise _refused("the person is not actively provisioned", outcome="inactive")
    flags = bot_flags.from_row(m)
    with _unavailable("read the bot's namespaces"):
        ceiling = dict(await machines.live_roles(m))
    ns_roles = {
        ns: "viewer" if flags.read_only else ceiling[ns]
        for ns in consent.namespaces
        if ns in ceiling
    }
    if not ns_roles:
        raise _refused("none of the namespaces the person approved is in the bot's roles now")
    ttl = min(settings.auth_delegation_token_ttl_s, int(consent.expires_at.timestamp()) - since)
    jti = new_jti()
    token = mint_token(
        consent.person,
        consent.org,
        list(ns_roles),
        [],
        ns_roles=ns_roles,
        ttl_seconds=ttl,
        is_service_account=False,
        jti=jti,
        issued_at=since,
        parents=[consent.consent_id],
        parent_subjects=[bot],
        parent_iats=[since],
        creator=consent.person,
        reads_as_creator=True,
        ceiling_bound=True,
        act=bot,
        delegation_id=consent.consent_id,
        bot_flags=bot_flags.to_claim(flags),
        # A public client acts for the person it signed in; any other bot reads as them.
        credential_kind="public_client" if flags.public_client else "registered_bot",
    )
    await audit.emit(
        "auth.delegation_token",
        org=consent.org,
        namespace="-",
        actor=bot,
        subject={"jti": jti, "consent_id": consent.consent_id, "ttl_s": ttl},
    )
    metrics.record_delegation(outcome="issued")
    expires_in = since + ttl - int(time.time())
    return {"access_token": token, "token_type": "Bearer", "expires_in": expires_in}


# ---- every request -------------------------------------------------------------------------


async def verify(auth: AuthorizationClaims) -> Delegation | None:
    """The delegation `auth` reads under, checked for this request; None for a token that
    carries none. TokenError `delegation_inactive` (401) while delegation is turned off,
    the bot is not active or the person's account is not; AuthUnavailable (503) when the
    bot's row or the person's account cannot be read. The revocation list already
    refused a revoked consent, bot or person (its parents, parent subjects and subject),
    so the consent row is never read here."""
    if not auth.act:
        return None
    try:
        if not settings.auth_delegation_enabled:
            raise TokenError("delegation is turned off", reason="delegation_inactive")
        bot = auth.act.removeprefix("sa:")
        try:
            ended = await authz.bot_ended(bot)
        except LoomServerError as e:
            raise AuthUnavailable("whether the bot is active cannot be read; retry") from e
        if ended:
            raise TokenError("the bot is not active", reason="delegation_inactive")
        fail_closed.reset()
        if not await creator_account_active(auth.org, auth.subject):
            if fail_closed.unreadable():
                raise AuthUnavailable("the person's account cannot be read; retry")
            raise TokenError("the person's account is not active", reason="delegation_inactive")
    except AuthUnavailable:
        metrics.record_delegation(outcome="unavailable")
        raise
    except TokenError:
        metrics.record_delegation(outcome="inactive")
        raise
    return Delegation(auth.delegation_id, bot, auth.subject, "", "confidential")
