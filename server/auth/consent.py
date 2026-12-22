"""A person's consent to a bot reading as them: the consent store, the signed consent link
and the authorization code an approval answers.

1. A bot registered with `delegation: consented` asks for a person's consent link
   (`delegation.consent_link`, with its own token): a signed state binding the org, the bot,
   the person's address on the bot's platform (`hint`), one of the bot's registered redirect
   URIs, the bot's own state and its PKCE challenge, and a nonce. It lives
   `auth_delegation_link_ttl_s`.
2. The person signs in and opens the authorization page (`server.auth.delegation_page`), or
   calls `delegation.grant` from their own session. Both show and record `offered`: the
   bot's live roles on the namespaces the person reads themself, through their own grants
   and claims, each at the lower of the two roles, so a namespace the person may not read
   is never named to them, whatever an admin's role lets them see. The consent keeps each
   namespace with the role shown on it.
3. Approve runs `approve`, the one path for both: the link fresh, the person not revoked
   and the one the link was made for, then under the bot's claim
   (`grant_claims.bot_change`) the bot read again, active, consented and still registering
   the link's return URL, the namespaces shown cut to those it still holds a role on, the
   nonce spent once, the consent row (`record`), and a redirect to the bot with an
   authorization code and its state. Deny (`deny`) spends the nonce too, so a link gets
   one answer.

The link and the code are artifacts signed by the keyring for audiences of their own
(`jwt.sign_artifact`), which `verify_token` refuses as bearers. A consent is rows of
`loom.delegation_consents`, one per version, written through `governed_write`: a new
consent, or a renewal of a live one under the same `consent_id`, widens; a revoke writes the
revocation of every token whose parents name the consent first, then a tombstone version,
which restricts. A grant and a revoke hold the claim of the bot and the person
(`grant_claims.consent_change`) from their read to their write, and a disable of the bot
revokes every consent people gave it in its org (`revoke_bot`), whether or not its row
delegates then. A save that turns delegation on is refused while a consent to the bot is
not ended in that org, and an approval holds the bot's claim, so no consent applies to a
delegation turned on after it was given. Whatever reads a consent to act on it reads the
bot first (`consented_bot`): a consent left in force while the bot's row delegates no
more answers nothing. Every read is a decision statement with sequential consistency.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, NamedTuple
from urllib.parse import urlencode

from server.auth import (
    aliases,
    authz,
    bot_flags,
    fail_closed,
    keyring,
    machines,
    org_host,
    reader_identity,
    revocation,
)
from server.auth.grant_claims import bot_change, consent_change, to_its_end_within_claims
from server.auth.jwt import AuthInfo, AuthUnavailable, TokenError, open_artifact, sign_artifact
from server.core import ch, governance_journal
from server.core.background import bounded_gather
from server.core.datetimes import as_aware_utc, iso_utc_ms, naive_utc_now_ms, to_naive_utc
from server.core.errors import BackendUnavailableError, LoomServerError
from server.core.shielded import to_its_end
from server.core.versions import next_version
from server.observability import audit
from server.operations.base import GRANT_ROLES, Role
from server.settings import settings

log = logging.getLogger(__name__)

TABLE: Final = "loom.delegation_consents"
# schemas/migrations/335_delegation_consents.sql: the consent link and the authorization page
# wait until every live process runs it (`machines.fleet_at`), so no process without the
# page sees a delegation sign-in.
DELEGATION_CONSENTS_MIGRATION: Final = 335
# The authorization page a consent link opens (server/auth/delegation_page.py).
PAGE_PATH: Final = "/oauth/delegate"
CODE_TTL_S: Final = 60  # not a setting: a code is redeemed the moment the bot receives it
# The longest a token minted under a consent may outlive it: a revoked consent's entry in
# the revocation list lasts this long past the consent's own expiry.
# not a setting: the entry must outlast every delegation token, whatever lifetime one has
TOKEN_TTL_MAX_S: Final = 900
# A consent not yet ended: not revoked, and a token minted under it may still be live. The
# erasure steps read it too (`steps_principals.matched_consents`), so both count one set.
UNENDED: Final = f"revoked = 0 AND expires_at + toIntervalSecond({TOKEN_TTL_MAX_S}) > now64(3)"
# not a setting: bounds the revocation list's concurrent writes, not a workload size
_REVOKE_CONCURRENCY: Final = 8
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
_COLUMNS: Final = "bot_id, person_id, consent_id, ns_roles, granted_at, expires_at, revoked"


class ConsentUnavailable(BackendUnavailableError):
    """503: a consent read or write, a link's nonce or the person's directory rows could
    not be read or written; nothing was recorded. Resend, or ask the bot for a new link."""


class LinkExpired(ValueError):
    """The consent link is past its expiry: it records nothing."""


class LinkInvalid(ValueError):
    """Not a consent link this deployment signed."""


class LinkSpent(ValueError):
    """The consent link was used already: approved, denied, or spent by an approval whose
    consent may not have been recorded."""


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


class SignInRevoked(ValueError):
    """The signed-in person is revoked outright, or a cutoff of theirs is later than their
    sign-in."""


class BotNotTold(BackendUnavailableError):
    """503: the consent was recorded and the link spent, but no code could be signed for the
    bot, so nothing reaches it. Not retryable: the bot's new link renews the consent."""


class LinkSpentUnrecorded(BackendUnavailableError):
    """503: the link was spent, but the consent may not have been recorded: its write
    failed or was cut off, and one cut off may still land. Not retryable: a resend finds
    the link spent, so the person asks the bot for a new link, whose approval records or
    renews the consent."""


class NothingOffered(ValueError):
    """The bot holds a role on none of the namespaces the person was shown any more: the
    approval records nothing and leaves the link unspent."""


class ConsentKey(NamedTuple):
    """A consent's place in `loom.delegation_consents` within its org: the sort key's tail."""

    bot: str
    person: str
    consent_id: str


@dataclass(frozen=True)
class Consent:
    org: str
    bot: str
    person: str
    consent_id: str
    # Each namespace with the role the person approved on it, as the page showed them.
    roles: tuple[tuple[str, str], ...]
    granted_at: datetime
    expires_at: datetime
    revoked: bool

    @property
    def namespaces(self) -> tuple[str, ...]:
        return tuple(ns for ns, _ in self.roles)


@dataclass
class Seen:
    """How far a consent write got, which its caller reads even when a claim's bound or a
    cancellation cuts the change off: `sent` once its insert was sent, `landed` once
    `governed_write` returned, the row written (a widening record that fails is logged and
    counted, not raised). `record` names the `consent` it writes, and whether it `renewed`
    one."""

    sent: bool = False
    landed: bool = False
    consent: Consent | None = None
    renewed: bool = False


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
        roles=tuple((str(ns), str(role)) for ns, role in row["ns_roles"]),
        granted_at=as_aware_utc(row["granted_at"]),
        expires_at=as_aware_utc(row["expires_at"]),
        revoked=bool(row["revoked"]),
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
          AND revoked = 0 AND expires_at > now64(3)
        ORDER BY granted_at DESC
        LIMIT 1
        """,
        {"org": org, "bot": bot, "person": person},
        "delegation.consent_live",
    )
    return None if row is None else _consent(org, row)


async def _by_key(org: str, key: ConsentKey) -> Consent | None:
    """A person's consent by its whole sort key, revoked and expired ones too."""
    row = await _one(
        f"""
        SELECT {_COLUMNS}
        FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND bot_id = {{bot:String}} AND person_id = {{person:String}}
          AND consent_id = {{cid:String}}
        LIMIT 1
        """,
        {"org": org, "bot": key.bot, "person": key.person, "cid": key.consent_id},
        "delegation.consent_by_key",
    )
    return None if row is None else _consent(org, row)


async def _write(row: dict[str, Any], stored: Consent | None, *, seen: Seen) -> None:
    """One version of a consent, past the newest of its key on ClickHouse's clock, through
    the governance journal, compared with `stored`, the version a sequential read just
    returned (None: the key has none): a widening is recorded after the row commits, a
    restriction before it, and a restriction that cannot be recorded writes nothing.
    `seen` hears that the insert was sent, then that `governed_write` returned.

    The whole write runs to its end within the claims it is written under: cut off at the
    change's bound, it still lands with its records before they are let go, and `seen`
    hears it; one still running at the claims' end leaves them to expire, so no disable or
    revoke reads the consents before it lands."""
    client = ch.get_client()
    key = {k: row[k] for k in ("org", "bot_id", "person_id", "consent_id")}

    async def write() -> None:
        version = await next_version(client, TABLE, key)
        seen.sent = True
        await client.insert(TABLE, [{**row, "version": version}])

    async def governed() -> None:
        await governance_journal.governed_write(TABLE, [row], write, stored=held)
        seen.landed = True

    held = [] if stored is None else [_row(stored)]
    with _unavailable("record the consent"):
        await to_its_end_within_claims(governed(), name=f"consent {row['consent_id']}")


def _row(consent: Consent) -> dict[str, Any]:
    return {
        "org": consent.org,
        "bot_id": consent.bot,
        "person_id": consent.person,
        "consent_id": consent.consent_id,
        "ns_roles": [tuple(pair) for pair in consent.roles],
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
        "ns_roles": [list(pair) for pair in consent.roles],
        "expires_at": iso_utc_ms(consent.expires_at),
        "renewed": renewed,
    }


async def record(
    org: str,
    bot: str,
    person: str,
    *,
    roles: list[tuple[str, str]],
    days: int,
    seen: Seen,
) -> None:
    """Record the person's consent for the bot on `roles`, each namespace at the role shown
    on it, lasting `days`: a new version of the person's live consent, which keeps its id,
    or else a new consent. The person approves it, so the row names no approver of its
    own. The row, then its widening record; `announce` writes the audit row. The read and
    the write hold the pair's claim, so two approvals at once write versions of one
    consent. `seen` hears the consent, whether it renews one, and how far its write got,
    even when a claim's bound cuts the change off (`_write`)."""
    async with consent_change(org, bot, person):
        current = await live(org, bot, person)
        now = as_aware_utc(naive_utc_now_ms())  # what the DateTime64(3) column keeps
        consent = Consent(
            org=org,
            bot=bot,
            person=person,
            consent_id=current.consent_id if current else secrets.token_hex(16),
            roles=tuple(roles),
            granted_at=now,
            expires_at=now + timedelta(days=days),
            revoked=False,
        )
        seen.consent, seen.renewed = consent, current is not None
        await _write(_row(consent), current, seen=seen)


async def announce(consent: Consent, *, renewed: bool) -> None:
    """The audit row of a consent `record` wrote, whose actor is the person."""
    await audit.emit(
        "auth.delegation_granted",
        org=consent.org,
        namespace="-",
        actor=consent.person,
        subject=_audited(consent, renewed=renewed),
    )


async def revoke(org: str, key: ConsentKey, *, by: str, reason: str) -> None:
    """End the consent `key` of `org`, as a sequential read under the pair's claim finds it
    (a renewal holds that claim too, so none writes a live version over the tombstone):
    every token whose parents name it is revoked first, until the longest a delegation
    token can outlive the consent, then the tombstone version (with its restrictive record
    before it), then the audit row. A consent revoked already, or none, writes nothing. A
    tombstone that landed is the revoke done, and audited, even when the claim's bound or
    a cancellation cut the change off after it: a rerun finds the consent revoked."""
    seen = Seen()
    current: Consent | None = None
    try:
        try:
            async with consent_change(org, key.bot, key.person):
                current = await _by_key(org, key)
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
                await _write(tombstone, current, seen=seen)
        except LoomServerError as e:
            if not seen.landed:
                raise
            log.warning("delegation consent: the revoke was cut off once it landed: %s", e.code)
    finally:  # a tombstone that landed is audited, past a cancellation too
        if seen.landed and current is not None:
            revoked = audit.emit(
                "auth.delegation_revoked",
                org=org,
                namespace="-",
                actor=by,
                subject=_audited(current, renewed=False),
            )
            await to_its_end(revoked, name=f"consent-revoke-audit {current.consent_id}")


async def revoke_each(org: str, keys: Iterable[ConsentKey], *, by: str, reason: str) -> None:
    """`revoke` each of the consents `keys` of `org`, a few people at a time. One person's
    consents to one bot go one after another, in the order of `keys`: each revoke holds
    the pair's claim, and a person can hold two unended consents to a bot, an expired one
    a token may outlive and the one they approved since. A failure stops that person's
    later consents to the bot, which a rerun revokes, and no other pair: each runs to its
    end. Then the failure of the first pair that failed is raised, the pairs taken in the
    order of their first key: for keys [A1, B1, A2] whose B1 and A2 fail, A2's."""
    by_pair: dict[tuple[str, str], list[ConsentKey]] = {}
    for key in keys:
        by_pair.setdefault((key.bot, key.person), []).append(key)

    async def in_turn(pair: list[ConsentKey]) -> None:
        for key in pair:
            await revoke(org, key, by=by, reason=reason)

    ended = await bounded_gather(
        _REVOKE_CONCURRENCY, [in_turn(pair) for pair in by_pair.values()], return_exceptions=True
    )
    failed = [e for e in ended if isinstance(e, BaseException)]
    if failed:
        if len(failed) > 1:
            log.warning("delegation consent: %d revokes failed; the first is raised", len(failed))
        raise failed[0]


async def unended(org: str, bot: str, *, limit: int = 0) -> list[ConsentKey]:
    """The consents people gave `bot` in `org` that are not ended: not revoked,
    and less than `TOKEN_TTL_MAX_S` past their expiry, while a token minted under one may
    still live. At most `limit` of them when it is set, so `limit=1` tells whether there is
    one. ConsentUnavailable when they cannot be read."""
    params: dict[str, Any] = {"org": org, "bot": bot}
    if limit:
        params["limit"] = limit
    cap = "LIMIT {limit:UInt32}" if limit else ""
    with (
        _unavailable("read the bot's consents"),
        ch.query_tag("delegation.consents_of_bot"),
        ch.sequential_reads(),
    ):
        rows = await ch.get_client().query_all(
            f"""
            SELECT person_id, consent_id
            FROM {TABLE} FINAL
            WHERE org = {{org:String}} AND bot_id = {{bot:String}} AND {UNENDED}
            {cap}
            """,
            params,
            settings=ch.decision_settings(),
        )
    return [ConsentKey(bot, str(r["person_id"]), str(r["consent_id"])) for r in rows]


async def revoke_bot(org: str, bot: str, *, by: str, reason: str) -> None:
    """End every consent people gave `bot` in `org` (`revoke`), so a bot created again
    under its name reads as nobody until people approve it afresh."""
    await revoke_each(org, await unended(org, bot), by=by, reason=reason)


# ---- the link and the code -----------------------------------------------------------------


# The text claims of a link's state (`link`), each a string in a state this deployment signed.
_LINK_CLAIMS: Final = ("sub", "org", "hint", "ret", "cst", "cc", "jti")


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


def page_origin(org: str) -> str:
    """The origin of the authorization page `org`'s links open: the org's own host when
    this server serves it, so a sign-in through the org's identity provider starts there;
    else the deployment's issuer. '' where the server names no address of its own
    (`oauth_issuer`, `public_base_url`): a path alone is no link a bot can hand a person."""
    if org_host.serves(org):
        return org_host.origin(org)
    return (settings.oauth_issuer or settings.public_base_url).strip().rstrip("/")


def page_url(origin: str, state: str) -> str:
    """The link that opens the authorization page at `origin` (`page_origin`) for `state`."""
    return f"{origin}{PAGE_PATH}?{urlencode({'state': state})}"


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
    if not (
        all(isinstance(claims.get(k), str) for k in _LINK_CLAIMS)
        and claims["sub"].startswith("sa:")
    ):
        raise LinkInvalid("not a consent link")
    expires_at = datetime.fromtimestamp(claims["exp"], UTC)
    if expires_at <= now:
        raise LinkExpired("the consent link has expired")
    return LinkState(
        org=claims["org"],
        bot=claims["sub"].removeprefix("sa:"),
        hint=claims["hint"],
        return_url=claims["ret"],
        client_state=claims["cst"],
        code_challenge=claims["cc"],
        nonce=claims["jti"],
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
    from server.auth.oauth import with_query

    return with_query(state.return_url, params, state.client_state)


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
    state: LinkState,
    *,
    person: str,
    org: str,
    verified_email: str,
    signed_in_at: int,
    now: datetime,
) -> machines.Machine:
    """Check that `person` of `org`, signed in at `signed_in_at` (unix seconds), may approve
    the link now, and return its bot: the link fresh, delegation on, the person not revoked
    (`refuse_revoked`), the one the link was made for, in its org, and the bot consented
    with the link's return URL still registered. Nobody else learns what the bot's row
    says."""
    if state.expires_at <= now:
        raise LinkExpired("the consent link has expired")
    if not settings.auth_delegation_enabled:
        raise DelegationDisabled("delegation is turned off in this deployment")
    await refuse_revoked(person, org=org, signed_in_at=signed_in_at)
    if org != state.org or not await hint_matches(
        org, person, hint=state.hint, verified_email=verified_email
    ):
        raise WrongAccount("this approval link was made for another account")
    return await returning_bot(state)


async def refuse_revoked(person: str, *, org: str, signed_in_at: int) -> None:
    """SignInRevoked when `person` is revoked outright, or a cutoff of theirs in `org` is
    later than their sign-in at `signed_in_at`, as a bot's create checks its subject: read
    from the store, so a revocation another replica wrote a moment ago counts.
    ConsentUnavailable while this process's revocation list is not loaded or is stale, as
    a token's check refuses then, or the store cannot be read."""
    if not revocation.token_state_fresh(revocation.loaded(), revocation.snapshot_age_seconds()):
        raise ConsentUnavailable("the revocation list is not read yet; retry", retryable=True)
    with _unavailable("read whether your sign-in is revoked"):
        revoked = await revocation.revoked_outright(person) or await revocation.subjects_revoked(
            [person], issued_at=signed_in_at, org=org
        )
    if revoked:
        raise SignInRevoked("your sign-in is revoked; nothing was recorded")


async def offered(m: machines.Machine, person: AuthInfo) -> list[tuple[str, str]]:
    """What the authorization page shows and a consent records: each namespace the bot holds
    a live role on that the person reads themself, in the bot's order, at the highest role
    up to the bot's (viewer for a read-only bot) that the person's own grants and claims
    admit there (`authz.CachedGate.admits_without_reach`). An org or platform admin's reach
    past their grants counts for nothing: the bot reads as the person, not as their office.
    A namespace the person may not read is left out, named and counted nowhere. The gate
    reads the bound caller: bind `person` first. ConsentUnavailable when a read the answer
    needs fails."""
    gate = authz.CachedGate(person, m["org"])
    read_only = bot_flags.from_row(m).read_only
    shown: list[tuple[str, str]] = []
    with _unavailable("tell what you may read"):
        roles = await machines.live_roles(m)
        fail_closed.reset()
        for ns, role in roles:
            held = await _own_role(gate, ns, "viewer" if read_only else role)
            if held:
                shown.append((ns, held))
        if fail_closed.unreadable():  # a namespace left out may be one the person reads
            raise ConsentUnavailable("Loom could not tell what you may read; retry", retryable=True)
    return shown


async def _own_role(gate: authz.CachedGate, ns: str, ceiling: str) -> str | None:
    """The highest grant role up to `ceiling` the gate admits the person at on `ns`
    without an admin's reach; None for none."""
    for role in reversed(GRANT_ROLES[: GRANT_ROLES.index(ceiling) + 1]):
        if await gate.admits_without_reach(ns, Role[role.upper()]):
            return role
    return None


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
    signed_in_at: int,
    shown: Callable[[machines.Machine], Awaitable[list[tuple[str, str]]]],
) -> tuple[Consent, str]:
    """The one approval, for the page and `delegation.grant` alike: `opened_by`'s checks,
    then `shown(bot)`, the namespaces and roles the person was shown (`offered`, never
    empty). Then, under the bot's claim, which its save and its disable hold too: the bot
    read again (`returning_bot`), those namespaces cut to the ones it still holds a live
    role on (NothingOffered for none), the link's nonce spent once, the consent on exactly
    those, each at the role shown. Then, with the claim let go, the audit row, written
    whenever the consent landed, a cancellation's included, and the redirect to the bot
    with a code and its state.

    Nothing is spent while no code can be signed. Once the nonce is spent, a store failure
    before the consent lands, or a write still running at the claims' end, is
    LinkSpentUnrecorded; a claim's time bound (`grant_claims.CHANGE_S`) that cuts the
    change off once the consent landed changes nothing the bot gets; and a code that
    cannot be signed is BotNotTold: neither is retryable, since the link is spent."""
    now = datetime.now(UTC)
    m = await opened_by(
        state,
        person=person,
        org=org,
        verified_email=verified_email,
        signed_in_at=signed_in_at,
        now=now,
    )
    roles = await shown(m)
    spent = False
    seen = Seen()  # how far the consent's write got, a cut-off included
    try:
        try:
            async with bot_change(state.bot):
                m = await returning_bot(state)
                with _unavailable("read the bot's namespaces"):
                    held = {ns for ns, _ in await machines.live_roles(m)}
                roles = [(ns, role) for ns, role in roles if ns in held]
                if not roles:
                    raise NothingOffered(
                        f"bot {state.bot!r} holds none of the namespaces you were shown any more"
                    )
                keyring.signing_key()  # unread, stale or keyless: refused before any spend
                if not await _spend(state):
                    raise LinkSpent("this approval link was used already")
                spent = True
                await record(
                    org,
                    state.bot,
                    person,
                    roles=roles,
                    days=settings.auth_delegation_max_days,
                    seen=seen,
                )
        # The claim's bound raises at its block's end, past any handler inside it.
        except LoomServerError as e:
            if seen.landed:  # a cut-off after it landed changes nothing the bot gets
                log.warning(
                    "delegation consent: the approval was cut off once it landed: %s", e.code
                )
            elif not spent or e.status_code < 500:
                raise
            else:  # a resend only finds the link spent
                log.warning("delegation consent: not recorded after the link was spent: %s", e.code)
                raise LinkSpentUnrecorded(
                    "Loom may not have recorded your approval, and this link is used up; ask "
                    "the bot for a new link",
                    outcome_unknown=seen.sent,  # a write sent and cut off may still land
                    reason="not_recorded",
                    retryable=False,
                    retry_after_s=None,
                ) from e
    finally:  # a consent that landed is audited, past a cancellation too
        if seen.landed and seen.consent is not None:
            granted = announce(seen.consent, renewed=seen.renewed)
            await to_its_end(granted, name=f"consent-grant-audit {seen.consent.consent_id}")
    consent = seen.consent
    assert seen.landed and consent is not None  # the block records the consent or raises
    try:
        code = _code(consent, state, now)
    except Exception as e:  # the consent is recorded: any failure answers BotNotTold
        log.warning("delegation consent: the bot's code was not signed: %s", type(e).__name__)
        raise BotNotTold(
            "your approval was recorded, but Loom could not tell the bot; ask it for a new link",
            reason="bot_not_told",
            retryable=False,
            retry_after_s=None,
        ) from e
    return consent, redirect(state, {"code": code})


async def deny(state: LinkState) -> str:
    """The redirect that tells the bot the person denied the link: the bot still sends
    people to the link's return URL (`returning_bot`), and the link's nonce is spent, so no
    Approve follows the answer. The read and the spend hold the bot's claim, as an
    approval's do, so no replace drops the return URL between them. Records no consent."""
    async with bot_change(state.bot):
        await returning_bot(state)
        if not await _spend(state):
            raise LinkSpent("this approval link was used already")
    return redirect(state, {"error": "access_denied"})
