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
4. The bot redeems the code at the token endpoint with a proof of its key, the PKCE
   verifier and the redirect URI (`redeem_code`), for an access token and a refresh grant.
5. With the refresh grant and a fresh proof of its key each time, the bot exchanges for
   short-lived access tokens (`exchange`) that read as the person, each namespace at the
   lower of the role the consent records and the bot's role then: `sub` and `creator` the
   person, `act` the bot, `delegation_id` the consent, which is also the token's parent, so
   a revoke ends them. The consent row is read at every exchange; every request checks the
   revocation list, the bot's row and the person's account (`verify`), never the consent
   row.

6. Within `auth_delegation_renew_notice_days` of the consent's expiry, the exchange and
   `/v1/whoami` answer a renewal link (`link(..., renew_of=)`): the person approves it on
   the same page, which extends the same consent (`approve_renewal`) and sends no code, and
   the next exchange re-signs the refresh grant for the later expiry. A consent that is no
   longer live, or a refresh grant past its own expiry, answers the exchange
   `delegation_required`, with a fresh consent link when the bot sent what one needs
   (`link_params`).

A consent link may name audiences (`group:<id>`, `everyone`, `public`): the consent records
them from the signed link, and every token issued under it is bound to one of them
(`aud_principal`), so each read answers only what that audience may also read. A consent
with none binds nothing: the token reads as the person, and each request may narrow it.
A renewal never changes a consent's audiences.

The link, the code and the refresh grant are artifacts signed by the keyring for audiences
of their own (`jwt.sign_artifact`), which `verify_token` refuses as bearers. A consent is rows of
`loom.delegation_consents`, one per version, written through `governed_write`: a new
consent, or a renewal of a live one under the same `consent_id`, widens; a revoke writes the
revocation of every token whose parents name the consent first, then a tombstone version,
which restricts. A grant, a renewal and a revoke hold the claim of the bot and the person
(`grant_claims.consent_change`) from their read to their write, so no renewal writes a
live version over a tombstone, and a disable of the bot revokes every consent people
gave it in its org (`revoke_bot`), whether or not its row delegates then. A save that
turns delegation on is refused while a consent to the bot is not ended in that org, and an
approval holds the bot's claim, so no consent applies to a delegation turned on after it
was given. Whatever reads a consent to act on it reads the bot first (`consented_bot`): a
consent left in force while the bot's row delegates no more answers nothing. Every read
is a decision statement with sequential consistency.
"""

from __future__ import annotations

import functools
import logging
import re
import secrets
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, NamedTuple
from urllib.parse import urlencode

import jwt as pyjwt

from server.auth import (
    aliases,
    authz,
    bot_flags,
    fail_closed,
    keyring,
    machines,
    org_host,
    org_view,
    reach,
    reader_identity,
    revocation,
    sharing,
)
from server.auth.delegation import creator_account_active
from server.auth.grant_claims import bot_change, consent_change, to_its_end_within_claims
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
from server.core import ch, ch_params, governance_journal
from server.core.background import bounded_gather
from server.core.datetimes import as_aware_utc, iso_utc_ms, naive_utc_now_ms, to_naive_utc
from server.core.errors import BackendUnavailableError, LoomServerError, ValidationError
from server.core.principals import COLLECTION_PREFIX
from server.core.shielded import to_its_end
from server.core.versions import next_version
from server.observability import audit, metrics
from server.operations.base import GRANT_ROLES, Role, grant_rank
from server.settings import settings

log = logging.getLogger(__name__)

TABLE: Final = "loom.delegation_consents"
# schemas/migrations/335_delegation_consents.sql: the consent link and the authorization page
# wait until every live process runs it (`machines.fleet_at`), so no process without the
# page sees a delegation sign-in.
DELEGATION_CONSENTS_MIGRATION: Final = 335
# schemas/migrations/336_delegation_gate.sql: code redemption and the token exchange wait
# until every live process runs it: an older one would serve a delegation token as the
# person's own child token, without its bot and without the checks of every request.
DELEGATION_MIGRATION: Final = 336
# schemas/migrations/351_consent_audiences.sql: a consent link that names audiences, and a
# token bound to one, wait until every live process runs it: an older one would approve the
# link for the person alone, renew the consent without its audiences, or mint an unbound
# token for a consent that binds.
CONSENT_AUDIENCES_MIGRATION: Final = 351
# The authorization page a consent link opens (server/auth/delegation_page.py).
PAGE_PATH: Final = "/oauth/delegate"
CODE_TTL_S: Final = 60  # not a setting: a code is redeemed the moment the bot receives it
# The longest a delegation token lives (`auth_delegation_token_ttl_s`'s maximum): a revoked
# consent's entry in the revocation list outlasts the consent's expiry by it, and a
# rollback waits it out.
TOKEN_TTL_MAX_S: Final = 900  # not a setting: it bounds every lifetime the setting allows
# A consent not yet ended: not revoked, and a token minted under it may still be live. The
# erasure steps read it too (`steps_principals.matched_consents`), so both count one set.
UNENDED: Final = f"revoked = 0 AND expires_at + toIntervalSecond({TOKEN_TTL_MAX_S}) > now64(3)"
# A consent in force: not revoked and not expired.
_LIVE: Final = "revoked = 0 AND expires_at > now64(3)"
# not a setting: bounds the revocation list's concurrent writes, not a workload size
_REVOKE_CONCURRENCY: Final = 8
# Past the last moment a link or a code still verifies (its expiry plus the largest
# `jwt_leeway_seconds`), how long its spent nonce is kept: a clock a little behind still
# finds it spent.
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
# The longest state of its own a bot sends with a consent link.
# not a setting: it shares the link's STATE_MAX with the return URL and the hint
CLIENT_STATE_MAX: Final = 512
# A PKCE S256 challenge (RFC 7636 §4.2).
_CHALLENGE: Final = re.compile(r"[A-Za-z0-9._~-]{43,128}")
# How far back the last token issued under a consent is looked for: a listing's last use.
LAST_USE_DAYS: Final = 30  # not a setting: the listing says "not in 30 days" past it
# How long that read may run. It parses every token row of the org in LAST_USE_DAYS, so its
# cost grows with the org's exchanges, about a second of one core for three million rows;
# past this bound a listing answers `last_use_unread` and keeps the op's latency budget.
LAST_USE_READ_S: Final = 0.15  # not a setting: delegation.list's budget bounds it
# The refusal of an exchange whose consent is not live: the person must approve again.
DELEGATION_REQUIRED: Final = "delegation_required"
_COLUMNS: Final = (
    "bot_id, person_id, consent_id, ns_roles, audiences, granted_at, expires_at, revoked"
)


class ConsentUnavailable(BackendUnavailableError):
    """503: a consent read or write, a link's nonce or the person's directory rows could
    not be read or written; nothing was recorded. Resend, or ask the bot for a new link."""


class LinkExpired(ValueError):
    """The consent link is past its expiry: it records nothing. `renewal`: it was a
    renewal link, which the bot replaces with its next answer."""

    def __init__(self, message: str = "", *, renewal: bool = False) -> None:
        super().__init__(message)
        self.renewal = renewal


class LinkInvalid(ValueError):
    """Not a consent link this deployment signed."""


class LinkSpent(ValueError):
    """The consent link was used already: approved, denied, or spent by an approval whose
    consent may not have been recorded."""


class LinkTooLong(ValueError):
    """The bot's return URL, its state, the person's hint and the audiences, which share one
    link, make the link's state longer than `STATE_MAX`, which a sign-in at an identity
    provider cannot carry."""


class WrongAccount(ValueError):
    """The signed-in person is not the one the link was made for, or is of another org."""


class ConsentEnded(ValueError):
    """The consent a renewal link names is revoked or expired, or not the link's bot's
    and person's: there is nothing left to renew."""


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
    # The audiences its tokens are bound to one of (`Audience.wire`); () binds none.
    audiences: tuple[str, ...] = ()

    @property
    def namespaces(self) -> tuple[str, ...]:
        return tuple(ns for ns, _ in self.roles)


@dataclass
class Seen:
    """How far a consent write got, which its caller reads even when a claim's bound or a
    cancellation cuts the change off: `sent` once its insert was sent, `landed` once
    `governed_write` returned, the row written (a widening record that fails is logged and
    counted, not raised). `record` and `extend` name the `consent` they write, and whether
    it `renewed` one; an approval marks `spent` once its link's nonce is spent."""

    spent: bool = False
    sent: bool = False
    landed: bool = False
    consent: Consent | None = None
    renewed: bool = False


class RefreshGrant(NamedTuple):
    """What a refresh grant signs for its bot (`_read_grant`): the consent of `person`, and
    when the grant itself expires (unix seconds)."""

    person: str
    consent_id: str
    expires_at: int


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
    # The consent a renewal link extends; '' for a consent link.
    renew_of: str = ""
    # The audiences the consent binds its tokens to (`Audience.wire`); () for none.
    audiences: tuple[str, ...] = ()


@dataclass(frozen=True)
class LinkParams:
    """What a consent link the token exchange signs needs from the bot, which the server
    can make up none of: the PKCE challenge of a verifier the bot keeps for the person,
    one of its registered return URLs, and its own state."""

    code_challenge: str
    return_url: str
    client_state: str = ""


@contextmanager
def unavailable(what: str) -> Iterator[None]:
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
        audiences=tuple(str(a) for a in row["audiences"]),
    )


async def _one(sql: str, params: dict[str, Any], tag: str) -> dict[str, Any] | None:
    """A decision statement's first row, read with sequential consistency."""
    with unavailable("read the consent"), ch.query_tag(tag), ch.sequential_reads():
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
          AND {_LIVE}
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


async def by_id(org: str, consent_id: str) -> Consent | None:
    """A person's consent of `org` by its id alone, revoked and expired ones too: what
    `delegation.revoke` names. None for none."""
    row = await _one(
        f"""
        SELECT {_COLUMNS}
        FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND consent_id = {{cid:String}}
        LIMIT 1
        """,
        {"org": org, "cid": consent_id},
        "delegation.consent_by_id",
    )
    return None if row is None else _consent(org, row)


async def listing(
    org: str,
    *,
    persons: Sequence[str] | None,
    bot: str = "",
    view: org_view.OrgWideView | None,
    after: tuple[str, str, str] = ("", "", ""),
    limit: int,
) -> tuple[list[Consent], bool]:
    """The live consents of `org` in key order past `after` (bot, person, consent id), at
    most `limit`, and whether more follow: of one of `persons` when given, of `bot` when
    given, and with a namespace `view` reaches (`org_view.admits_org_wide`, stated in the
    statement), so a consent the view reaches none of is never read. `view` None cuts
    nothing (auth off). ConsentUnavailable when they cannot be read."""
    hidden = sorted(view.hidden) if view else []
    readable = None if view is None else view.readable
    params: dict[str, Any] = {
        "org": org,
        "by_person": int(persons is not None),
        "persons": list(persons or ()),
        "bot": bot,
        "v_all": int(view is None),
        "v_hidden": hidden,
        "v_all_col": int(readable is None),
        "v_col_prefix": COLLECTION_PREFIX,
        "v_col_readable": sorted(readable or ()),
        "limit": limit + 1,
    }
    after_sql, after_params = ch_params.text_tuple(after, "c")
    params |= after_params
    # FINAL moves no filter but the key's to PREWHERE: `revoked` and `expires_at` are read
    # off the merged version.
    with unavailable("read the consents"), ch.query_tag("delegation.consent_listing"):
        with ch.sequential_reads():
            rows = await ch.get_client().query_all(
                f"""
                SELECT {_COLUMNS}
                FROM {TABLE} FINAL
                WHERE org = {{org:String}} AND {_LIVE}
                  AND ({{by_person:UInt8}} = 0 OR person_id IN {{persons:Array(String)}})
                  AND ({{bot:String}} = '' OR bot_id = {{bot:String}})
                  AND ({{v_all:UInt8}} = 1 OR arrayExists(
                        ns -> NOT has({{v_hidden:Array(String)}}, ns)
                          AND ({{v_all_col:UInt8}} = 1
                               OR NOT startsWith(ns, {{v_col_prefix:String}})
                               OR has({{v_col_readable:Array(String)}}, ns)),
                        arrayMap(pair -> pair.1, ns_roles)))
                  AND (bot_id, person_id, consent_id) > {after_sql}
                ORDER BY bot_id, person_id, consent_id
                LIMIT {{limit:UInt32}}
                """,
                params,
                settings=ch.decision_settings(),
            )
    consents = [_consent(org, row) for row in rows]
    return consents[:limit], len(consents) > limit


async def live_orgs() -> list[str]:
    """Every org holding a live consent, in order: the orgs a deployment-wide reader pages
    through `listing`. ConsentUnavailable when they cannot be read."""
    with unavailable("read the consents"), ch.query_tag("delegation.consent_orgs"):
        with ch.sequential_reads():
            rows = await ch.get_client().query_all(
                f"SELECT DISTINCT org FROM {TABLE} FINAL WHERE {_LIVE} ORDER BY org",
                settings=ch.decision_settings(),
            )
    return [str(r["org"]) for r in rows]


async def last_used(org: str, consent_ids: Sequence[str]) -> dict[str, datetime] | None:
    """When a token was last issued under each consent of `consent_ids`, within
    `LAST_USE_DAYS`, from the audit rows of the exchange; a consent with none is left out.
    None when they cannot be read within `LAST_USE_READ_S`: a listing then answers no last
    use, never a refusal."""
    if not consent_ids:
        return {}
    try:
        with ch.query_tag("delegation.consent_last_used"):
            rows = await ch.get_client().query_all(
                f"""
                SELECT JSONExtractString(subject, 'consent_id') AS consent_id, max(ts) AS last
                FROM loom.audit_log
                WHERE org = {{org:String}} AND namespace = '-'
                  AND event_type = 'auth.delegation_token'
                  AND ts >= now64(3) - INTERVAL {LAST_USE_DAYS} DAY
                  AND JSONExtractString(subject, 'consent_id') IN {{ids:Array(String)}}
                GROUP BY consent_id
                LIMIT {{n:UInt32}}
                """,
                {"org": org, "ids": list(consent_ids), "n": len(consent_ids)},
                settings={"max_execution_time": LAST_USE_READ_S},
            )
    except Exception as e:  # noqa: BLE001 — a listing answers without the last use
        log.warning("delegation consent: the last use could not be read: %s", type(e).__name__)
        return None
    return {str(r["consent_id"]): as_aware_utc(r["last"]) for r in rows}


# Whom an audience other than a group names, in the words a person reads.
_AUDIENCE_WORDS: Final = {"everyone": "everyone in the org", "public": "anyone outside the org"}
# A group in the person's list when the groups' names could not be read.
UNREAD_GROUP: Final = "a group whose name could not be read"


async def audience_words(
    org: str, audiences: Iterable[str], *, listing: bool = False
) -> dict[str, str]:
    """Each of `audiences` in the words the consent page and the person's list say: a group
    by its display name, never its id, one with none as `a group with no name`, one gone
    since as `a group no longer in the org`, and `everyone` and `public` in words. One read
    of the groups' names, none without a group. When it fails, the page, which records what
    the person approves, gets ConsentUnavailable; the list (`listing`) says each group as
    `UNREAD_GROUP` and answers, so the person still sees each consent and can revoke it."""
    wanted = set(audiences)
    groups = sorted(a.removeprefix("group:") for a in wanted if a.startswith("group:"))
    names: dict[str, str] | None
    try:
        with unavailable("read the groups"):
            names = await sharing.group_names(org, groups) if groups else {}
    except LoomServerError:
        if not listing:
            raise
        names = None

    def said(audience: str) -> str:
        if words := _AUDIENCE_WORDS.get(audience):
            return words
        if names is None:
            return UNREAD_GROUP
        name = names.get(audience.removeprefix("group:"))
        if name is None:
            return "a group no longer in the org"
        return f"group {name}" if name else "a group with no name"

    return {a: said(a) for a in wanted}


def renewal_due(expires_at: datetime, now: datetime) -> bool:
    """Whether a consent ending at `expires_at` is within the renewal notice at `now`:
    `auth_delegation_renew_notice_days` (0 gives none), at most half of
    `auth_delegation_max_days`, so a consent just approved or renewed is never due."""
    days = settings.auth_delegation_renew_notice_days
    notice = min(timedelta(days=days), timedelta(days=settings.auth_delegation_max_days) / 2)
    return days > 0 and expires_at - now <= notice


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
    with unavailable("record the consent"):
        await to_its_end_within_claims(governed(), name=f"consent {row['consent_id']}")


def _row(consent: Consent) -> dict[str, Any]:
    return {
        "org": consent.org,
        "bot_id": consent.bot,
        "person_id": consent.person,
        "consent_id": consent.consent_id,
        "ns_roles": [tuple(pair) for pair in consent.roles],
        "audiences": list(consent.audiences),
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
        "audiences": list(consent.audiences),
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
    audiences: Sequence[str] = (),
) -> None:
    """Record the person's consent for the bot on `roles`, each namespace at the role shown
    on it, binding its tokens to one of `audiences` (none: unbound), lasting `days`: a new
    version of the person's live consent, which keeps its id, or else a new consent. The
    person approves it, so the row names no approver of its own. The row, then its
    widening record; `announce` writes the audit row. The read and the write hold the
    pair's claim, so two approvals at once write versions of one consent. `seen` hears the
    consent, whether it renews one, and how far its write got, even when a claim's bound
    cuts the change off (`_write`)."""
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
            audiences=tuple(audiences),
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


async def extend(org: str, key: ConsentKey, *, days: int, seen: Seen) -> None:
    """Renew the consent `key` of `org` while it is live: a version with the same id,
    namespace roles and audiences ending `days` from now, then its widening record;
    `announce` writes the audit row. The read and the write hold the pair's claim, as a
    revoke's do, so a revoke lands before the read, which then finds the consent ended
    (ConsentEnded), or after the write. `seen` hears the renewed consent and how far its
    write got (`_write`)."""
    async with consent_change(org, key.bot, key.person):
        current = await _by_key(org, key)
        now = as_aware_utc(naive_utc_now_ms())  # what the DateTime64(3) column keeps
        if current is None or current.revoked or current.expires_at <= now:
            raise ConsentEnded("this consent has ended")
        renewed = replace(current, expires_at=now + timedelta(days=days))
        seen.consent, seen.renewed = renewed, True
        await _write(_row(renewed), current, seen=seen)


async def revoke(org: str, key: ConsentKey, *, by: str, reason: str) -> bool:
    """End the consent `key` of `org`, as a sequential read under the pair's claim finds it
    (a renewal holds that claim too, so none writes a live version over the tombstone):
    every token whose parents name it is revoked first, until `TOKEN_TTL_MAX_S` past the
    consent's expiry, then the tombstone version (with its restrictive record before it),
    then the audit row. True once the tombstone landed; False, writing nothing, for a
    consent revoked already, or none. A tombstone that landed is the revoke done, and
    audited, even when the claim's bound or a cancellation cut the change off after it: a
    rerun finds the consent revoked."""
    seen = Seen()
    current: Consent | None = None
    try:
        try:
            async with consent_change(org, key.bot, key.person):
                current = await _by_key(org, key)
                if current is None or current.revoked:
                    return False
                expires_at = current.expires_at + timedelta(seconds=TOKEN_TTL_MAX_S)
                with unavailable("revoke the consent's tokens"):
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
    return seen.landed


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
        unavailable("read the bot's consents"),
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
    renew_of: str = "",
    audiences: Sequence[str] = (),
) -> tuple[str, datetime]:
    """The signed state of a consent link and when it expires; LinkTooLong past
    `STATE_MAX`. A consent link needs the bot's PKCE challenge and return URL, and may
    name the audiences its consent binds (`audiences`, each as `Audience.wire` spells it).
    A renewal link (`renew_of`, the consent's id) needs neither and names none, since its
    Approve extends that consent as it stands and sends no code; it is signed for an
    audience of its own, which a build without renewals refuses as no link. Never
    logged: it names the person's address."""
    if not renew_of and not (code_challenge and return_url):
        raise ValueError("a consent link needs the bot's code challenge and return URL")
    if renew_of and audiences:
        raise ValueError("a renewal link keeps the consent's audiences: it names none")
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
        **({"rid": renew_of} if renew_of else {}),
        **({"a": list(audiences)} if audiences else {}),
    }
    kind = "renew" if renew_of else "link"
    state = sign_artifact(claims, audience=_audience(kind), ttl_s=ttl, issued_at=issued)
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


def _link_kind(state: str) -> str:
    """`link` or `renew` by the audience `state` names, read unverified to pick the one it
    is then verified for; '' for any other."""
    try:
        audience = pyjwt.decode(state, options={"verify_signature": False}).get("aud")
    except pyjwt.PyJWTError:
        return ""
    return next((k for k in ("link", "renew") if audience == _audience(k)), "")


def read_link(state: str, *, now: datetime) -> LinkState:
    """The consent or renewal link `state` signs. LinkExpired past its expiry,
    LinkInvalid for a state this deployment did not sign as one (a code included, and a
    consent link without the bot's challenge or return URL), ConsentUnavailable while the
    keyring cannot be read."""
    kind = _link_kind(state)
    if not kind:
        raise LinkInvalid("not a consent link")
    try:
        claims = open_artifact(state, audience=_audience(kind), allow_expired=True)
    except AuthUnavailable as e:
        raise ConsentUnavailable("the signing keyring is not read; retry", retryable=True) from e
    except TokenError as e:
        raise LinkInvalid(str(e)) from e
    renew_of = claims.get("rid", "") if kind == "renew" else ""
    audiences = claims.get("a", []) if kind == "link" else []
    if not (
        all(isinstance(claims.get(k), str) for k in _LINK_CLAIMS)
        and isinstance(renew_of, str)
        and isinstance(audiences, list)
        and all(isinstance(a, str) for a in audiences)
        and claims["sub"].startswith("sa:")
        and (renew_of or (claims["ret"] and claims["cc"]))
    ):
        raise LinkInvalid("not a consent link")
    expires_at = datetime.fromtimestamp(claims["exp"], UTC)
    if expires_at <= now:
        raise LinkExpired("the consent link has expired", renewal=kind == "renew")
    return LinkState(
        org=claims["org"],
        bot=claims["sub"].removeprefix("sa:"),
        hint=claims["hint"],
        return_url=claims["ret"],
        client_state=claims["cst"],
        code_challenge=claims["cc"],
        nonce=claims["jti"],
        expires_at=expires_at,
        renew_of=renew_of,
        audiences=tuple(audiences),
    )


def renewal_link(
    org: str,
    bot: str,
    person: str,
    consent_id: str,
    *,
    now: datetime,
    return_url: str = "",
    client_state: str = "",
) -> str:
    """The page a renewal link of the consent `consent_id` of `person` for `bot` opens,
    signed from what the server holds; LinkTooLong past `STATE_MAX`, and '' where the
    server names no address of its own for it to open (`page_origin`)."""
    origin = page_origin(org)
    if not origin:
        return ""
    state, _ = link(
        org,
        bot,
        hint=person,
        return_url=return_url,
        client_state=client_state,
        code_challenge="",
        now=now,
        renew_of=consent_id,
    )
    return page_url(origin, state)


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
    with unavailable("read who you are"):
        reader = await reader_identity.resolve_reader(org, person)
        if reader is not None and wanted in reader.emails:
            return True
        named = await aliases.canonical_subject(org, hint.strip())
        return named == await aliases.canonical_subject(org, person)


async def consented_bot(org: str, bot: str) -> machines.Machine:
    """The active bot of `org` registered with `delegation: consented`. BotNotConsented
    otherwise; ConsentUnavailable when its row cannot be read."""
    with unavailable("read the bot"):
        m = await machines.get(bot)
    if m is None or m["org"] != org or bot_flags.from_row(m).delegation != "consented":
        raise BotNotConsented(f"bot {bot!r} does not read as people")
    return m


async def returning_bot(state: LinkState) -> machines.Machine:
    """The link's bot, as `consented_bot` reads it, while it still registers the link's
    return URL (a renewal link may carry none): a replace may drop a URI while links
    naming it are out, and nothing an answer carries goes there. BotNotConsented
    otherwise."""
    m = await consented_bot(state.org, state.bot)
    if state.return_url and state.return_url not in m["redirect_uris"]:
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
    with unavailable("read whether your sign-in is revoked"):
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
    with unavailable("tell what you may read"):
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


async def _spend_once(key: str, expires_at: int, what: str) -> bool:
    """Spend `key`, the nonce of a link or code (`what`) that expires at `expires_at`
    (epoch seconds), kept `_SPENT_GRACE_S` past the leeway `open_artifact` still verifies
    it in, at the setting's cap: a replica whose leeway was raised during a roll still
    finds it spent. False when it was spent already."""
    from server.auth import claims
    from server.auth.oauth import setting_cap, store

    kept_until = expires_at + setting_cap("jwt_leeway_seconds") + _SPENT_GRACE_S
    try:
        return await store.use_once(key, kept_until)
    except claims.Busy as e:
        raise ConsentUnavailable(f"Loom could not spend the {what} now", retryable=True) from e


@asynccontextmanager
async def _approval(seen: Seen) -> AsyncIterator[None]:
    """Around an approval's spend of its link and its consent's write, which `seen` follows.
    A coded error once the consent landed, a claim's time bound (`grant_claims.CHANGE_S`)
    cutting the change off, changes nothing the bot gets and is logged. One before the
    nonce was spent, or a refusal, is raised. A store failure after it, before the consent
    lands, or a write still running at the claims' end, is LinkSpentUnrecorded, not
    retryable: a resend only finds the link spent. A consent that landed is audited, past
    a cancellation too."""
    try:
        try:
            yield
        # The claim's bound raises at its block's end, past any handler inside it.
        except LoomServerError as e:
            if seen.landed:  # a cut-off after it landed changes nothing the bot gets
                log.warning(
                    "delegation consent: the approval was cut off once it landed: %s", e.code
                )
            elif not seen.spent or e.status_code < 500:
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


async def _spend_link(state: LinkState) -> None:
    """Spend the link's nonce once; LinkSpent when it was spent already."""
    if not await _spend_once(
        f"delegation-link:{state.nonce}", int(state.expires_at.timestamp()), "link"
    ):
        raise LinkSpent("this approval link was used already")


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
    those, each at the role shown, binding the audiences the signed link names, never any a
    form sends. Then, with the claim let go, the audit row, written whenever the consent
    landed, a cancellation's included, and the redirect to the bot with a code and its
    state. A renewal link is LinkInvalid here: it approves a renewal (`approve_renewal`).

    Nothing is spent while no code can be signed. Past the spend, failures are answered
    as `_approval` says, and a code that cannot be signed is BotNotTold, not retryable
    either, since the link is spent."""
    if state.renew_of:
        raise LinkInvalid("a renewal link renews a consent; it approves no new one")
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
    seen = Seen()  # how far the consent's write got, a cut-off included
    async with _approval(seen):
        async with bot_change(state.bot):
            m = await returning_bot(state)
            with unavailable("read the bot's namespaces"):
                held = {ns for ns, _ in await machines.live_roles(m)}
            roles = [(ns, role) for ns, role in roles if ns in held]
            if not roles:
                raise NothingOffered(
                    f"bot {state.bot!r} holds none of the namespaces you were shown any more"
                )
            keyring.signing_key()  # unread, stale or keyless: refused before any spend
            await _spend_link(state)
            seen.spent = True
            await record(
                org,
                state.bot,
                person,
                roles=roles,
                days=settings.auth_delegation_max_days,
                seen=seen,
                audiences=state.audiences,
            )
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
    approval's do, so no replace drops the return URL between them. Records no consent.
    '' for a renewal link that carries no return URL: nothing is sent, and the consent
    keeps its end."""
    async with bot_change(state.bot):
        await returning_bot(state)
        await _spend_link(state)
    return redirect(state, {"error": "access_denied"}) if state.return_url else ""


def _renewed_key(state: LinkState) -> ConsentKey:
    """The consent a renewal link names: its id, of the link's bot and of the person the
    link was signed for, who is the consent's person as stored (`renewal_link`)."""
    return ConsentKey(state.bot, state.hint, state.renew_of)


async def renewing(
    state: LinkState, *, person: str, org: str, verified_email: str, signed_in_at: int
) -> Consent:
    """The live consent the renewal link `state` names, after `opened_by`'s checks: the
    link fresh, delegation on, the signed-in person not revoked and the consent's, and its
    bot still consented. ConsentEnded for a consent revoked or expired, or not the link's
    bot's and person's; LinkInvalid for a consent link."""
    if not state.renew_of:
        raise LinkInvalid("not a renewal link")
    now = datetime.now(UTC)
    await opened_by(
        state,
        person=person,
        org=org,
        verified_email=verified_email,
        signed_in_at=signed_in_at,
        now=now,
    )
    consent = await _by_key(state.org, _renewed_key(state))
    if consent is None or consent.revoked or consent.expires_at <= now:
        raise ConsentEnded("this consent has ended")
    return consent


async def approve_renewal(
    state: LinkState, *, person: str, org: str, verified_email: str, signed_in_at: int
) -> Consent:
    """Approve the renewal link `state`: `renewing`'s checks, then under the bot's claim,
    as an approval holds it, the bot read again, the link's nonce spent once and `extend`,
    which ends the consent `auth_delegation_max_days` from now; then its audit row. No
    code: the bot's refresh grant still opens, and its next exchange re-signs it for the
    later expiry. Failures past the spend are answered as `_approval` says."""
    await renewing(
        state, person=person, org=org, verified_email=verified_email, signed_in_at=signed_in_at
    )
    seen = Seen()
    async with _approval(seen):
        async with bot_change(state.bot):
            await returning_bot(state)
            await _spend_link(state)
            seen.spent = True
            await extend(
                state.org, _renewed_key(state), days=settings.auth_delegation_max_days, seen=seen
            )
    assert seen.landed and seen.consent is not None  # the block extends the consent or raises
    return seen.consent


# ---- the code, the refresh grant and the token ---------------------------------------------


def _counted_refusal(
    description: str,
    *,
    error: str = "invalid_grant",
    outcome: str = "refused",
    extra: dict[str, str] | None = None,
) -> machines.Refused:
    """The token endpoint's refusal of a redemption or an exchange (`error` its OAuth
    code, `extra` the fields its answer carries beside it), counted in
    `loom.auth.delegation` under `outcome` as it is built."""
    metrics.record_delegation(outcome=outcome)
    return machines.Refused(error, description, extra=extra)


@contextmanager
def _counted_unavailable() -> Iterator[None]:
    """A redemption or an exchange that could not read what decides it, counted."""
    try:
        yield
    except LoomServerError:  # any failed read, a timeout or a shed one too, as `verify` counts
        metrics.record_delegation(outcome="unavailable")
        raise


def _artifact(token: str, kind: str, *, allow_expired: bool = False) -> dict[str, Any]:
    """The claims of a code or refresh grant; `invalid_grant` for one this deployment did
    not sign as one, or past its `exp` unless `allow_expired`; ConsentUnavailable while the
    keyring is not read."""
    try:
        return open_artifact(token, audience=_audience(kind), allow_expired=allow_expired)
    except AuthUnavailable as e:
        raise ConsentUnavailable("the signing keyring is not read; retry", retryable=True) from e
    except TokenError:
        raise _counted_refusal(
            f"not a delegation {kind} of this deployment, or it expired"
        ) from None


def _consented(m: machines.Machine) -> None:
    """Refuse a bot no longer registered with `delegation: consented`."""
    if bot_flags.from_row(m).delegation != "consented":
        raise _counted_refusal(
            f"bot {m['name']!r} does not read as people", error="unauthorized_client"
        )


def _grant_expiry(consent: Consent) -> int:
    """When a refresh grant of `consent` expires (unix seconds): `auth_delegation_max_days`
    past the consent, so a renewal never strands it."""
    return int(consent.expires_at.timestamp()) + settings.auth_delegation_max_days * 86400


def refresh_grant(consent: Consent, *, now: datetime) -> str:
    """The refresh grant a redeemed code answers, and an exchange after a renewal, with no
    row of its own: the bot exchanges it, with a fresh proof of its key each time, for
    access tokens. It outlives the consent (`_grant_expiry`), so a renewal never strands
    it: the consent row, read at every exchange, decides whether a token is minted."""
    issued = int(now.timestamp())
    ttl = _grant_expiry(consent) - issued
    claims = {
        "sub": consent.person,
        "act": machines.subject(consent.bot),
        "org": consent.org,
        "cid": consent.consent_id,
    }
    return sign_artifact(claims, audience=_audience("refresh"), ttl_s=ttl, issued_at=issued)


def _read_grant(token: str, m: machines.Machine) -> RefreshGrant:
    """The refresh grant `token` signs for bot `m`, past its `exp` too (`exchange` refuses
    that one as needing consent again); `invalid_grant` for one this deployment did not
    sign, or of another bot or org, which names no person of the bot's;
    ConsentUnavailable while the keyring is not read."""
    claims = _artifact(token, "refresh", allow_expired=True)
    fields = [claims.get(k) for k in ("org", "sub", "act", "cid")]
    if not all(isinstance(v, str) and v for v in fields):
        raise _counted_refusal("not a delegation refresh grant")
    org, person, act, cid = (str(v) for v in fields)
    if act != machines.subject(m["name"]):
        raise _counted_refusal("this refresh grant is another bot's")
    if org != m["org"]:
        raise _counted_refusal("this refresh grant is of another org than the bot's")
    return RefreshGrant(person, cid, int(claims["exp"]))


def link_params(form: Mapping[str, str], m: machines.Machine) -> LinkParams | None:
    """The exchange's optional `consent_code_challenge`, `consent_return_url` and
    `consent_client_state`, which a consent link it answers needs; None without the first
    two. `invalid_request` naming the field for a malformed challenge, a return URL bot
    `m` does not register, or a state past `CLIENT_STATE_MAX`."""
    challenge = form.get("consent_code_challenge", "")
    return_url = form.get("consent_return_url", "")
    client_state = form.get("consent_client_state", "")
    if not (challenge and return_url):
        return None
    if not _CHALLENGE.fullmatch(challenge):
        raise _invalid("consent_code_challenge: not a PKCE S256 challenge")
    if return_url not in m["redirect_uris"]:
        raise _invalid("consent_return_url: not one of the bot's registered redirect URIs")
    if len(client_state) > CLIENT_STATE_MAX:
        raise _invalid(f"consent_client_state: longer than {CLIENT_STATE_MAX} characters")
    return LinkParams(challenge, return_url, client_state)


def _invalid(description: str) -> machines.Refused:
    return _counted_refusal(description, error="invalid_request")


def _link_url(
    m: machines.Machine,
    grant: RefreshGrant,
    params: LinkParams,
    *,
    origin: str,
    now: datetime,
    audiences: Sequence[str],
) -> str:
    """The page at `origin` of a consent link for the grant's person and bot `m`, signed for
    the exchange's refusal with the bot's `params` and the `audiences` the lapsed consent
    bound; '' when the link fits without those audiences but not with them, since the bot's
    own `delegation.consent_link` names its own hint and may ask for fewer. Otherwise
    `invalid_request` when the bot's fields and the person's address make it longer than a
    sign-in carries, naming the bot's state when it sent one."""
    sign = functools.partial(
        link,
        m["org"],
        m["name"],
        hint=grant.person,
        return_url=params.return_url,
        client_state=params.client_state,
        code_challenge=params.code_challenge,
        now=now,
    )
    try:
        state, _ = sign(audiences=audiences)
    except LinkTooLong as e:
        try:
            sign(audiences=())
        except LinkTooLong:
            field = "consent_client_state" if params.client_state else "consent_return_url"
            raise _invalid(
                f"{field}: with the person's address it makes the link longer than a sign-in "
                "carries; send a shorter one"
            ) from e
        return ""  # it fits without the audiences
    return page_url(origin, state)


def _required(
    m: machines.Machine,
    grant: RefreshGrant,
    params: LinkParams | None,
    now: datetime,
    lapsed: Consent | None,
) -> machines.Refused:
    """The refusal of an exchange whose consent is not live, or whose refresh grant passed
    its own expiry: the person must approve again, through `consent_link` when the bot sent
    what a consent link needs and the server names an address of its own for it to open
    (`page_origin`), which asks for the audiences the `lapsed` consent bound, so a new
    approval binds as the last one did. Without it the bot asks `delegation.consent_link`
    for a link, told so when those audiences made the link too long. Counted as a refusal."""
    extra = {"reason": DELEGATION_REQUIRED}
    origin = page_origin(m["org"])
    audiences = lapsed.audiences if lapsed is not None else ()
    ask = "ask delegation.consent_link for a link and show it to them alone"
    if params is None or not origin:
        description = f"the person's consent for this bot is not live: {ask}"
    elif url := _link_url(m, grant, params, origin=origin, now=now, audiences=audiences):
        extra["consent_link"] = url
        description = (
            "the person's consent for this bot is not live: show them consent_link, to them alone"
        )
    else:
        description = (
            "the person's consent for this bot is not live, and the audiences it bound make a "
            f"consent link with their address longer than a sign-in carries: {ask}"
        )
    return _counted_refusal(description, extra=extra)


async def redeem_code(
    m: machines.Machine,
    *,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    since: int,
    jkt: str = "",
    audience: str | None = None,
) -> dict[str, Any]:
    """Redeem the authorization code an approval sent bot `m` (its key already proved) for
    an access token and a refresh grant: the code the bot's, for this redirect URI and
    PKCE verifier, its consent live, the token's binding one the consent allows and the
    fleet can enforce (`_binding` of `audience`, the bot's `aud_principal`), and the code
    unspent. The code is spent last, once every read that decides the token has been
    made, so a redemption answered 503, or a binding refused, can be sent again. `since`
    was taken before anything was read; `jkt`, when given, the DPoP key the access token
    is bound to."""
    from server.auth.oauth import verify_pkce_s256

    with _counted_unavailable():
        code_claims = _artifact(code, "code")
        held = [code_claims.get(k) for k in ("org", "sub", "act", "cid", "ret", "cc", "jti")]
        if not all(isinstance(v, str) for v in held):
            raise _counted_refusal("not a delegation code")
        org, person, act, cid, ret, challenge, jti = (str(v) for v in held)
        if (org, act) != (m["org"], machines.subject(m["name"])):
            raise _counted_refusal("this code was issued to another bot")
        if redirect_uri != ret or not (
            code_verifier.isascii() and verify_pkce_s256(code_verifier, challenge)
        ):
            raise _counted_refusal("the redirect_uri or the code_verifier is not the code's")
        consent = await _live_consent(m, person, cid)
        bound = await _binding(consent, audience)
        ns_roles = await _checked_roles(m, consent, since)
        if not await _spend_once(f"delegation-code:{jti}", int(code_claims["exp"]), "code"):
            raise _counted_refusal("this code was used already")
        answer = await _mint(m, consent, ns_roles, since, jkt, bound=bound)
    return {**answer, "refresh_token": refresh_grant(consent, now=_now())}


async def exchange(
    m: machines.Machine,
    subject_token: str,
    *,
    since: int,
    params: LinkParams | None = None,
    jkt: str = "",
    audience: str | None = None,
) -> dict[str, Any]:
    """An access token for bot `m` (its key already proved) under its refresh grant
    `subject_token`: the bot consented, the grant within its own expiry and the consent
    live, read strongly; else `delegation_required` (`_required`, with a consent link from
    `params`). The token is bound to `_binding` of `audience`, the bot's `aud_principal`.
    The answer carries `consent_expires_at`, a `renewal_link` within the renewal notice,
    and a re-signed `refresh_token` when the grant ends before the consent's expiry plus
    `auth_delegation_max_days` (a renewal moved it, or the setting grew). `since` was taken
    before anything was read; `jkt`, when given, the DPoP key the token is bound to."""
    with _counted_unavailable():
        grant = _read_grant(subject_token, m)
        consent = await _consent_of(m, grant.person, grant.consent_id)
        now = _now()
        if (
            consent is None
            or consent.revoked
            or consent.expires_at <= now
            or grant.expires_at <= now.timestamp()
        ):
            raise _required(m, grant, params, now, consent)
        bound = await _binding(consent, audience)
        answer = await _mint(
            m, consent, await _checked_roles(m, consent, since), since, jkt, bound=bound
        )
    if renewal_due(consent.expires_at, now):
        # The token is issued already: a link too long for a sign-in to carry is left out,
        # as whoami leaves it, and `consent_expires_at` still says when the consent ends.
        with suppress(LinkTooLong):
            if url := renewal_link(
                m["org"],
                m["name"],
                grant.person,
                consent.consent_id,
                now=now,
                return_url=params.return_url if params else "",
                client_state=params.client_state if params else "",
            ):
                answer["renewal_link"] = url
    if grant.expires_at < _grant_expiry(consent):
        answer["refresh_token"] = refresh_grant(consent, now=now)
    return {**answer, "issued_token_type": machines.ACCESS_TOKEN_TYPE}


def _now() -> datetime:
    return datetime.now(UTC)


async def _consent_of(m: machines.Machine, person: str, consent_id: str) -> Consent | None:
    """`person`'s consent `consent_id` for bot `m`, read by the table's whole key; None for
    none, so a consent of another bot or person reads as a missing one.
    `unauthorized_client` for a bot that no longer reads as people."""
    _consented(m)
    return await _by_key(m["org"], ConsentKey(m["name"], person, consent_id))


async def _live_consent(m: machines.Machine, person: str, consent_id: str) -> Consent:
    """`_consent_of`'s consent while live; `invalid_grant` otherwise."""
    consent = await _consent_of(m, person, consent_id)
    if consent is None or consent.revoked:
        raise _counted_refusal("the consent was revoked")
    if consent.expires_at <= _now():
        raise _counted_refusal("the consent expired; ask the person again")
    return consent


async def _checked_roles(m: machines.Machine, consent: Consent, since: int) -> dict[str, str]:
    """Check that bot `m` and `consent`'s person still stand, then answer the namespace
    roles a token under the consent carries. Refused when the bot or the person was revoked
    since `since`, or the person's account is not active or not provisioned; the roles are
    the consent's namespaces within the bot's live roles, each at the lower of the bot's
    role and the role the consent records, refused when none is left. A token also carries
    the bot's `read_only` flag, which `verify_token` serves at viewer."""
    from server.auth import login, scim

    bot = machines.subject(m["name"])
    with unavailable("read the revocations"):
        revoked = await revocation.subjects_revoked(
            [bot, consent.person], issued_at=since, org=consent.org
        )
    if revoked:
        raise _counted_refusal("the bot or the person is revoked", outcome="inactive")
    fail_closed.reset()
    if not await creator_account_active(consent.org, consent.person):
        if fail_closed.unreadable():
            raise ConsentUnavailable("Loom could not read the person's account; retry")
        raise _counted_refusal("the person's account is not active", outcome="inactive")
    try:
        # For a delegation code's redemption and token exchange: the person's account is
        # the consent's org's, so that org is asked, as a sign-in asks the account's own,
        # with no token's org or issue time, which only `scim.refuses_auth` passes.
        unprovisioned = await scim.refuses_subject(consent.person, org=consent.org)
    except login.SignInUnavailable as e:
        raise ConsentUnavailable("Loom could not read the person's provisioning; retry") from e
    if unprovisioned:
        raise _counted_refusal("the person is not actively provisioned", outcome="inactive")
    with unavailable("read the bot's namespaces"):
        ceiling = dict(await machines.live_roles(m))
    ns_roles = {
        ns: min(role, ceiling[ns], key=grant_rank) for ns, role in consent.roles if ns in ceiling
    }
    if not ns_roles:
        raise _counted_refusal(
            "none of the namespaces the person approved is in the bot's roles now"
        )
    return ns_roles


def _bound_audience(consent: Consent, asked: str | None) -> str:
    """The audience a token issued under `consent` is bound to, '' for none. A consent
    with no audiences binds nothing: the token reads as the person and each request may
    narrow it, so asking for one is refused `audience_not_permitted`. A consent with one
    binds it; one with several binds the one the bot asks for (`asked`, its
    `aud_principal`), `audience_ambiguous` when it asks none, and `audience_not_permitted`
    for one the person did not consent to, in any spelling."""
    if not consent.audiences:
        if asked:
            raise _counted_refusal(
                "this consent binds no audience: name the audience on each request instead",
                error="invalid_target",
                outcome="audience_not_permitted",
                extra={"reason": "audience_not_permitted"},
            )
        return ""
    if not asked:
        if len(consent.audiences) == 1:
            return consent.audiences[0]
        raise _counted_refusal(
            f"this consent binds one of {', '.join(consent.audiences)}: send aud_principal",
            error="invalid_request",
            outcome="audience_ambiguous",
            extra={"reason": "audience_ambiguous"},
        )
    try:
        wire = reach.parse_audience(asked).wire()
    except ValidationError:
        wire = ""
    if wire not in consent.audiences:
        raise _counted_refusal(
            "the person did not consent to that audience",
            error="invalid_target",
            outcome="audience_not_permitted",
            extra={"reason": "audience_not_permitted"},
        )
    return wire


async def _binding(consent: Consent, asked: str | None) -> str:
    """`_bound_audience`, and for an audience, `temporarily_unavailable` with a retry until
    every live process enforces a token's binding: a process before it would read the token
    as the person, wider than they consented. Not counted, as the token endpoint's own wait
    for the fleet is not: a rollout is no refusal."""
    bound = _bound_audience(consent, asked)
    if bound and not await machines.fleet_at_cached(CONSENT_AUDIENCES_MIGRATION):
        raise machines.Refused(
            "temporarily_unavailable",
            "tokens bound to an audience wait until every replica can bind them",
            retry_after_s=30,
        )
    return bound


def token_claims(
    person: str, bot: str, consent_id: str, ns_roles: dict[str, str], *, since: int, ttl: int
) -> dict[str, Any]:
    """The `mint_token` keywords of a delegation token that reads as `person` for `bot`
    (`sa:<name>`) under consent `consent_id` with `ns_roles`, issued at `since` for `ttl`
    seconds: the person's subject and creator, the bot as `act` and parent subject, the
    consent as its parent and `delegation_id`, bound by the bot's roles."""
    return {
        "ns_roles": ns_roles,
        "ttl_seconds": ttl,
        "is_service_account": False,
        "issued_at": since,
        "parents": [consent_id],
        "parent_subjects": [bot],
        "parent_iats": [since],
        "creator": person,
        "reads_as_creator": True,
        "ceiling_bound": True,
        "act": bot,
        "delegation_id": consent_id,
    }


async def _mint(
    m: machines.Machine,
    consent: Consent,
    ns_roles: dict[str, str],
    since: int,
    jkt: str = "",
    *,
    bound: str = "",
) -> dict[str, Any]:
    """The access token that reads as `consent`'s person for bot `m` with `ns_roles`
    (`_checked_roles`, `token_claims`), bound to the audience `bound` (`_binding`; '' for
    none). It lives `auth_delegation_token_ttl_s`, never past the consent, and is bound to
    the DPoP key `jkt` when one is given."""
    bot = machines.subject(m["name"])
    ttl = min(settings.auth_delegation_token_ttl_s, int(consent.expires_at.timestamp()) - since)
    jti = new_jti()
    token = mint_token(
        consent.person,
        consent.org,
        list(ns_roles),
        [],
        jti=jti,
        bot_flags=bot_flags.to_claim(bot_flags.from_row(m)),
        cnf_jkt=jkt,
        consent_exp=int(consent.expires_at.timestamp()),
        aud_principal=bound,
        **token_claims(consent.person, bot, consent.consent_id, ns_roles, since=since, ttl=ttl),
    )
    await audit.emit(
        "auth.delegation_token",
        org=consent.org,
        namespace="-",
        actor=bot,
        subject={
            "jti": jti,
            "consent_id": consent.consent_id,
            "ttl_s": ttl,
            **({"bound": True} if jkt else {}),
            **({"aud_principal": bound} if bound else {}),
        },
    )
    metrics.record_delegation(outcome="issued")
    answer = {
        "access_token": token,
        "token_type": "DPoP" if jkt else "Bearer",
        "expires_in": since + ttl - int(time.time()),
        "consent_expires_at": iso_utc_ms(consent.expires_at),
    }
    if bound:
        metrics.record_delegation(outcome="bound")
        log.info(
            "delegation token bound for consent %s audience=%s",
            consent.consent_id,
            bound.partition(":")[0],
        )
        answer["aud_principal"] = bound
    return answer


# ---- every request -------------------------------------------------------------------------


async def verify(auth: AuthorizationClaims) -> None:
    """Check, for this request, the delegation a token carrying `act` reads under (the
    caller calls it only for such a token). TokenError `delegation_inactive` (401) while
    delegation is turned off, the bot is not active or the person's account is not;
    AuthUnavailable (503) when the bot's row or the person's account cannot be read. Each
    is counted where it is answered (`metrics.record_auth_refusal`), since a route may
    authenticate a token the tenancy middleware already did and a caller may swallow the
    error. The revocation list already refused a revoked consent, bot or person (its
    parents, parent subjects and subject), so the consent row is never read here."""
    try:
        if not settings.auth_delegation_enabled:
            raise TokenError("delegation is turned off", reason="delegation_inactive")
        try:
            ended = await authz.bot_ended(auth.act.removeprefix("sa:"))
        except LoomServerError as e:  # any failed read, a timeout too: the 503 this counts
            raise AuthUnavailable("whether the bot is active cannot be read; retry") from e
        if ended:
            raise TokenError("the bot is not active", reason="delegation_inactive")
        fail_closed.reset()
        if not await creator_account_active(auth.org, auth.subject):
            if fail_closed.unreadable():
                raise AuthUnavailable("the person's account cannot be read; retry")
            raise TokenError("the person's account is not active", reason="delegation_inactive")
    except AuthUnavailable as e:
        e.delegation = True
        raise


async def delegation_state(
    auth: AuthInfo | None, r: reach.Reach | None
) -> Literal["absent"] | None:
    """`absent` when a bot registered to read as people with their consent reads for a
    person under that person's audience with a token of its own, no consent behind it:
    what the reply's coverage says. None for any other request, with no read for a
    person, a delegation token or any other audience. The bot's row-only `delegation` is
    read through `bot_flags.for_subject`, kept per process, never from the consent store
    or a token; an unreadable row raises BackendUnavailableError (503)."""
    if auth is None or r is None or not r.bot or r.delegation_id or r.audience.kind != "user":
        return None
    flags = await bot_flags.for_subject(auth.org, r.bot)
    return "absent" if flags.delegation == "consented" else None
