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
   revocation of the person's group-consent tokens for the bot when the link names
   audiences (`_end_group_tokens`), the nonce spent once and the consent row (`record`).
   With the claim released, a redirect to the bot with an authorization code and its
   state. Deny (`deny`) spends the nonce too, so a link gets one answer.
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

7. An org admin's group consent (`set_admin`) lets a consented bot read as any member of
   one group with no page visit: the bot presents a person assertion, a JWT signed by its
   own key that names the person's address, and exchanges it (`exchange_for_member`) while
   a live group consent covers the person and they have not opted out. Every request
   checks the person is still in the group (`verify`), through the grant cache the
   person's group grants read. A member opts out of one bot through `delegation.revoke`
   (`opt_out`), which outranks every group consent of that bot and ends their tokens at
   the revocation list's next refresh; only the org admin ends a group consent for
   everyone (`revoke_admin`). A set and a revoke of a group consent hold the claim of the
   bot and the group (`grant_claims.group_consent_change`), and a set holds the bot's
   claim too, as an approval does.

8. A public client (a bot registered with `public_client` and a client ID URL,
   `server.auth.client_metadata`) holds no key and sends no consent link: the person
   signs in at `/oauth/authorize` and is shown `offered` on the same page, and Approve
   records exactly what it showed (`approve_public`), the bot checked again as the one the
   person's org registers the URL to. The client redeems the code with its PKCE verifier
   alone (`redeem_public_code`) for an access token that reads as the person, as the
   exchange's do. Having no key to prove, it gets no refresh grant: the token endpoint
   keeps a rotating refresh token for it instead, a session of its own that a replay or a
   logout ends (`server.auth.oauth`), and each refresh mints only while that very consent
   is live (`refresh_public`), so a consent revoked and approved again needs a new
   sign-in on the device.

A consent link may name audiences (`group:<id>`, `everyone`, `public`): the consent records
them from the signed link, and every token issued under it is bound to one of them
(`aud_principal`), so each read answers only what that audience may also read. A consent
with none, a group consent's included, binds nothing: the token reads as the person, and
each request may narrow it. A renewal never changes a consent's audiences.

The link, the code and the refresh grant are artifacts signed by the keyring for audiences
of their own (`jwt.sign_artifact`), which `verify_token` refuses as bearers. A consent is rows of
`loom.delegation_consents`, one per version, written through `governed_write`: a new
consent, or a renewal of a live one under the same `consent_id`, widens; a revoke writes the
revocation of every token whose parents name the consent first, then a tombstone version,
which restricts. A grant, a renewal and a revoke hold the claim of the bot and the person
(`grant_claims.consent_change`) from their read to their write, so no renewal writes a
live version over a tombstone, and a disable of the bot revokes every consent people
gave it in its org (`revoke_bot`), whether or not its row delegates then. A save that
turns delegation on, or makes the bot a public client, is refused while a consent to the
bot is not ended in that org, and an approval holds the bot's claim, so no consent applies
to a way of reading as people the bot took up after it was given. Whatever reads a
consent to act on it reads the bot first (`consented_bot`): a consent left in force while
the bot's row delegates no more answers nothing. Every read is a decision statement with
sequential consistency.
"""

from __future__ import annotations

import functools
import hashlib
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
from typing import Any, Final, Literal, NamedTuple, TypeGuard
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
    working,
)
from server.auth.delegation import creator_account_active
from server.auth.grant_claims import TTL_S as CLAIM_TTL_S
from server.auth.grant_claims import (
    bot_change,
    consent_change,
    group_consent_change,
    to_its_end_within_claims,
)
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
from server.core import ch, ch_params, governance_journal, instances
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
# schemas/migrations/351_group_consents.sql: group consents and opt-outs are written, and a
# bot exchanges a person assertion for a group-consent token, only once every live process
# runs it: an older one reads every row as a person's own consent, and would serve the
# token without checking, on every request, that the person is still in the group.
ADMIN_CONSENT_MIGRATION: Final = 351
# schemas/migrations/357_consent_audiences.sql: a consent link that names audiences, and a
# token bound to one, wait until every live process runs it: an older one would approve the
# link for the person alone, renew the consent without its audiences, or mint an unbound
# token for a consent that binds.
CONSENT_AUDIENCES_MIGRATION: Final = 357
# A person's own consent, an org admin's consent for the members of one group, and a
# member's opt-out of one bot's group consents: rows of one table, told apart by `kind`.
PERSON: Final = "person"
ADMIN_GROUP: Final = "admin_group"
OPT_OUT: Final = "opt_out"
# An opt-out has no end of its own: it stands until the person's erasure deletes it. Its
# TTL date, a year past this, is within the DateTime range.
OPT_OUT_UNTIL: Final = datetime(2100, 1, 1, tzinfo=UTC)
# The live group consents one org may hold: it bounds every statement that reads them.
MAX_GROUP_CONSENTS_PER_ORG: Final = 1000  # not a setting: a bound on reads, not a policy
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
    "bot_id, person_id, consent_id, kind, group_name, ns_roles, audiences, granted_by, "
    "granted_at, expires_at, revoked"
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


class ClientNotTold(BackendUnavailableError):
    """503: a public client's consent was recorded, but no code could be signed for the
    client, so nothing reaches it. Retryable: the page's ticket is not spent, and the same
    choice sent again renews the consent and signs a new code."""


class ClientNotRegistered(ValueError):
    """The person's org no longer registers the public client's URL to the bot its page
    showed: the bot was disabled, the URL moved to another bot, or two bots hold it."""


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
    kind: str = PERSON
    # A group consent's group; '' for every other kind.
    group: str = ""
    # Who set a group consent, or the person who opted out; '' for a person's own consent.
    granted_by: str = ""
    # The audiences its tokens are bound to one of (`Audience.wire`); () binds none.
    audiences: tuple[str, ...] = ()

    @property
    def namespaces(self) -> tuple[str, ...]:
        return tuple(ns for ns, _ in self.roles)


@dataclass(frozen=True)
class Coverage:
    """What the group consents of one bot say about one person (`covering`)."""

    # The group consent a token for the person reads under: None once they opted out.
    consent: Consent | None
    # The person opted out of the bot's group consents.
    opted_out: bool
    # Every live group consent of the bot whose group holds the person.
    covering: tuple[Consent, ...]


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
        kind=str(row["kind"]),
        group=str(row["group_name"]),
        granted_by=str(row["granted_by"]),
    )


async def _rows(sql: str, params: dict[str, Any], tag: str) -> list[dict[str, Any]]:
    """A decision statement's rows, read with sequential consistency."""
    with unavailable("read the consent"), ch.query_tag(tag), ch.sequential_reads():
        return await ch.get_client().query_all(sql, params, settings=ch.decision_settings())


async def _one(sql: str, params: dict[str, Any], tag: str) -> dict[str, Any] | None:
    """A decision statement's first row, read with sequential consistency."""
    rows = await _rows(sql, params, tag)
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
          AND kind = '{PERSON}' AND {_LIVE}
        ORDER BY granted_at DESC
        LIMIT 1
        """,
        {"org": org, "bot": bot, "person": person},
        "delegation.consent_live",
    )
    return None if row is None else _consent(org, row)


async def delegators(org: str, bots: Sequence[str], limit: int) -> list[str]:
    """The persons who hold a live consent of their own (no group consent) for any of
    `bots`, sorted, at most `limit`. ConsentUnavailable when it cannot be read."""
    rows = await _rows(
        f"""
        SELECT DISTINCT person_id
        FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND bot_id IN {{bots:Array(String)}}
          AND kind = '{PERSON}' AND {_LIVE}
        ORDER BY person_id
        LIMIT {{limit:UInt32}}
        """,
        {"org": org, "bots": list(bots), "limit": limit},
        "delegation.delegators",
    )
    return [str(r["person_id"]) for r in rows]


async def _by_key(org: str, key: ConsentKey, *, kinds: Sequence[str] = (PERSON,)) -> Consent | None:
    """A consent of one of `kinds` (a person's by default) by its whole sort key, revoked
    and expired ones too."""
    row = await _one(
        f"""
        SELECT {_COLUMNS}
        FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND bot_id = {{bot:String}} AND person_id = {{person:String}}
          AND consent_id = {{cid:String}} AND kind IN {{kinds:Array(String)}}
        LIMIT 1
        """,
        {
            "org": org,
            "bot": key.bot,
            "person": key.person,
            "cid": key.consent_id,
            "kinds": list(kinds),
        },
        "delegation.consent_by_key",
    )
    return None if row is None else _consent(org, row)


async def by_id(org: str, consent_id: str, *, kinds: Sequence[str] = (PERSON,)) -> Consent | None:
    """A consent of `org` of one of `kinds` (a person's by default) by its id alone, revoked
    and expired ones too: what `delegation.revoke` names. None for none."""
    row = await _one(
        f"""
        SELECT {_COLUMNS}
        FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND consent_id = {{cid:String}}
          AND kind IN {{kinds:Array(String)}}
        LIMIT 1
        """,
        {"org": org, "cid": consent_id, "kinds": list(kinds)},
        "delegation.consent_by_id",
    )
    return None if row is None else _consent(org, row)


# The cut of an org-wide view (`org_view.admits_org_wide`) over a consent's namespaces,
# stated in the statement: a consent the view reaches none of is never read.
_IN_VIEW: Final = (
    "({v_all:UInt8} = 1 OR arrayExists(ns -> NOT has({v_hidden:Array(String)}, ns)"
    " AND ({v_all_col:UInt8} = 1 OR NOT startsWith(ns, {v_col_prefix:String})"
    " OR has({v_col_readable:Array(String)}, ns)), arrayMap(pair -> pair.1, ns_roles)))"
)


def _view_cut(view: org_view.OrgWideView | None) -> tuple[str, dict[str, Any]]:
    """The condition that keeps a consent `view` reaches a namespace of, and its
    parameters; `view` None cuts nothing (auth off). Every listing of consents states its
    cut through this, so a person's and an org admin's answers cut alike."""
    readable = None if view is None else view.readable
    return _IN_VIEW, {
        "v_all": int(view is None),
        "v_hidden": sorted(view.hidden) if view else [],
        "v_all_col": int(readable is None),
        "v_col_prefix": COLLECTION_PREFIX,
        "v_col_readable": sorted(readable or ()),
    }


async def listing(
    org: str,
    *,
    persons: Sequence[str] | None,
    bot: str = "",
    view: org_view.OrgWideView | None,
    after: Sequence[str] = ("", "", ""),
    limit: int,
) -> tuple[list[Consent], bool]:
    """The live person consents of `org` in key order past `after` (bot, person, consent
    id), at most `limit`, and whether more follow: of one of `persons` when given, of
    `bot` when given, and with a namespace `view` reaches (`org_view.admits_org_wide`,
    stated in the statement), so a consent the view reaches none of is never read. `view`
    None cuts nothing (auth off). ConsentUnavailable when they cannot be read."""
    in_view, view_params = _view_cut(view)
    params: dict[str, Any] = {
        "org": org,
        "by_person": int(persons is not None),
        "persons": list(persons or ()),
        "bot": bot,
        **view_params,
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
                WHERE org = {{org:String}} AND kind = '{PERSON}' AND {_LIVE}
                  AND ({{by_person:UInt8}} = 0 OR person_id IN {{persons:Array(String)}})
                  AND ({{bot:String}} = '' OR bot_id = {{bot:String}})
                  AND {in_view}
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
    """Every org holding a person's live consent, in order: the orgs a deployment-wide
    reader pages through `listing`. ConsentUnavailable when they cannot be read."""
    with unavailable("read the consents"), ch.query_tag("delegation.consent_orgs"):
        with ch.sequential_reads():
            rows = await ch.get_client().query_all(
                f"SELECT DISTINCT org FROM {TABLE} FINAL WHERE kind = '{PERSON}' AND {_LIVE} "
                "ORDER BY org",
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
        "kind": consent.kind,
        "group_name": consent.group,
        "ns_roles": [tuple(pair) for pair in consent.roles],
        "audiences": list(consent.audiences),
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
        if not _is_live(current, now):
            raise ConsentEnded("this consent has ended")
        renewed = replace(current, expires_at=now + timedelta(days=days))
        seen.consent, seen.renewed = renewed, True
        await _write(_row(renewed), current, seen=seen)


async def revoke(org: str, key: ConsentKey, *, by: str, reason: str) -> bool:
    """End the consent `key` of `org`, a person's or a group consent (`key.person` ''), as a
    sequential read under its claim finds it: the pair's for a person's (a renewal holds
    that claim too, so none writes a live version over the tombstone), the bot's and the
    group's for a group consent, which a set holds, so no set writes a live version over
    it either. Every token whose parents name it is revoked first, until `TOKEN_TTL_MAX_S`
    past the consent's expiry, then the tombstone version (with its restrictive record
    before it), then the audit row. True once the tombstone landed; False, writing
    nothing, for a consent revoked already, or none; an opt-out is no consent and is never
    ended here. A tombstone that landed is the revoke done, and audited, even when the
    claim's bound or a cancellation cut the change off after it: a rerun finds the consent
    revoked."""
    claim = consent_change(org, key.bot, key.person)
    if not key.person:  # a group consent: its claim names its group
        found = await _by_key(org, key, kinds=(ADMIN_GROUP,))
        if found is None or found.revoked:
            return False
        claim = group_consent_change(org, key.bot, found.group)
    seen = Seen()
    current: Consent | None = None
    try:
        try:
            async with claim:
                current = await _by_key(org, key, kinds=(PERSON, ADMIN_GROUP))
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
            group = current.kind == ADMIN_GROUP
            revoked = audit.emit(
                "auth.delegation_admin_consent_revoked" if group else "auth.delegation_revoked",
                org=org,
                namespace="-",
                actor=by,
                subject=_audited_group(current) if group else _audited(current, renewed=False),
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
    """The consents people or org admins gave `bot` in `org` that are not ended: not
    revoked, and less than `TOKEN_TTL_MAX_S` past their expiry, while a token minted under
    one may still live. An opt-out is none: it grants nothing, and outlives the bot. At
    most `limit` of them when it is set, so `limit=1` tells whether there is one.
    ConsentUnavailable when they cannot be read."""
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
            WHERE org = {{org:String}} AND bot_id = {{bot:String}} AND kind != '{OPT_OUT}'
              AND {UNENDED}
            {cap}
            """,
            params,
            settings=ch.decision_settings(),
        )
    return [ConsentKey(bot, str(r["person_id"]), str(r["consent_id"])) for r in rows]


async def revoke_bot(org: str, bot: str, *, by: str, reason: str) -> None:
    """End every consent people or org admins gave `bot` in `org` (`revoke`), so a bot
    created again under its name reads as nobody until people approve it afresh, or an org
    admin sets a group consent again. The people's opt-outs stay."""
    await revoke_each(org, await unended(org, bot), by=by, reason=reason)


# ---- group consents ------------------------------------------------------------------------


def opt_out_id(org: str, bot: str, person: str) -> str:
    """The id of `person`'s opt-out of `bot`'s group consents: one per (org, bot, person),
    so a second opt-out writes nothing new, and every group-consent token issued for the
    person names it among its parents, so the opt-out's revocation ends them."""
    key = f"delegation-opt-out\0{org}\0{bot}\0{person}"
    return hashlib.sha256(key.encode()).hexdigest()[:32]


async def _end_group_tokens(org: str, bot: str, person: str, *, reason: str) -> None:
    """Revoke every group-consent token of `bot` issued for `person`, the canonical subject
    an exchange names: each names `opt_out_id` among its parents. Called under the claim of
    the change it precedes. The revocation lasts past the end of every token issued before
    that change lands, including one minted by an exchange that read the store before the
    change landed: the longest lifetime, the leeway at the setting's cap (a replica whose
    leeway was raised during a roll verifies within it), the time the change takes to land
    and the replicas' clock skew (`revocation.CLOCK_SKEW_S`). Those tokens end on every
    replica within the revocation list's refresh, and while the revocation holds, the
    exchange refuses the person (`exchange_for_member`). ConsentUnavailable when it cannot
    be written."""
    from server.auth.oauth import setting_cap

    lifetime = TOKEN_TTL_MAX_S + setting_cap("jwt_leeway_seconds")
    # `_now()` is read under the claim this revocation is written under, of TTL
    # `CLAIM_TTL_S` (`grant_claims.TTL_S`): the bot's for an approval, the pair's for an
    # opt-out. The change itself is cut off `grant_claims.CHANGE_S` after its claims are
    # taken, or sooner (`grant_claims._bounded`). The consent's write runs on past that
    # (`_write`, through `to_its_end_within_claims`) until the earliest end of the claims
    # held, which `grant_claims._held` keeps: the TTL less two statement bounds past this
    # claim (`grant_claims._claimed_all`, `grant_claims._STATEMENT_S` each), since an
    # approval takes the bot's claim before the pair's. A statement sent before then may
    # still commit within one more bound: the write lands by the TTL less one bound, and the
    # bound left up to `CLAIM_TTL_S` is margin. The minting replica's clock may also run
    # ahead (`CLOCK_SKEW_S`).
    lands = CLAIM_TTL_S + revocation.CLOCK_SKEW_S
    until = _now() + timedelta(seconds=lifetime + lands)
    with unavailable("revoke the bot's tokens"):
        await revocation.revoke(
            opt_out_id(org, bot, person), expires_at=until, reason=reason, revoked_by=person
        )


async def admin_live(org: str, bot: str, group: str) -> list[Consent]:
    """The live group consents of `bot` for `group`, newest first: one, or more when two
    sets raced past their claim. ConsentUnavailable when they cannot be read."""
    with unavailable("read the group consent"), ch.query_tag("delegation.admin_live"):
        with ch.sequential_reads():
            rows = await ch.get_client().query_all(
                f"""
                SELECT {_COLUMNS}
                FROM {TABLE} FINAL
                WHERE org = {{org:String}} AND bot_id = {{bot:String}} AND person_id = ''
                  AND kind = '{ADMIN_GROUP}' AND group_name = {{group:String}} AND {_LIVE}
                ORDER BY granted_at DESC
                LIMIT 10
                """,
                {"org": org, "bot": bot, "group": group},
                settings=ch.decision_settings(),
            )
    return [_consent(org, row) for row in rows]


async def admin_count(org: str) -> int:
    """How many live group consents `org` holds. ConsentUnavailable when unread."""
    row = await _one(
        f"""
        SELECT count() AS n
        FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND person_id = '' AND kind = '{ADMIN_GROUP}' AND {_LIVE}
        """,
        {"org": org},
        "delegation.admin_count",
    )
    return int(row["n"]) if row else 0


async def _groups_of(org: str, subject: str) -> list[str]:
    """The ids of the groups that hold `subject`, as its group grants read them
    (`sharing.groups_of`, through the grant cache); a 503 when they cannot be read, never a
    shorter list."""
    with unavailable("read the person's groups"):
        held = await sharing.groups_of(org, subject)
    return [g.removeprefix("group:") for g in held]


async def binding_consent(org: str, bot: str, spellings: Sequence[str]) -> Consent | None:
    """The person's own live consent to `bot`, under any of `spellings`, that binds its
    tokens to audiences; None for none. No group consent reads for such a person
    (`exchange_for_member`): its token would read wider than the person consented to.
    ConsentUnavailable when it cannot be read."""
    row = await _one(
        f"""
        SELECT {_COLUMNS}
        FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND bot_id = {{bot:String}}
          AND person_id IN {{persons:Array(String)}} AND kind = '{PERSON}'
          AND notEmpty(audiences) AND {_LIVE}
        ORDER BY granted_at DESC
        LIMIT 1
        """,
        {"org": org, "bot": bot, "persons": list(spellings)},
        "delegation.binding_consent",
    )
    return None if row is None else _consent(org, row)


async def covering(
    org: str, subject: str, spellings: Sequence[str], *, bot: str = ""
) -> dict[str, Coverage]:
    """Per bot (`bot`, or every bot for ''), the live group consents whose group holds
    `subject` and whether the person, under any of `spellings`, opted out: the bots with
    a covering consent only. The token's consent is the covering one that ends last, then
    the greatest id; none once opted out. Membership is what the person's group grants
    read (`sharing.groups_of`), so a consent covers exactly the people its group's grants
    reach. A read that is cut short answers 503, never a partial answer, which could miss
    an opt-out; so does a failed membership read."""
    groups = await _groups_of(org, subject)
    if not groups:
        return {}
    cap = 2 * MAX_GROUP_CONSENTS_PER_ORG + 1
    with unavailable("read the group consents"), ch.query_tag("delegation.covering"):
        with ch.sequential_reads():
            rows = await ch.get_client().query_all(
                f"""
                SELECT {_COLUMNS}
                FROM {TABLE} FINAL
                WHERE org = {{org:String}}
                  AND ({{bot:String}} = '' OR bot_id = {{bot:String}})
                  AND ((kind = '{ADMIN_GROUP}' AND person_id = ''
                        AND group_name IN {{groups:Array(String)}})
                       OR (kind = '{OPT_OUT}' AND person_id IN {{persons:Array(String)}}))
                  AND {_LIVE}
                LIMIT {{cap:UInt32}}
                """,
                {
                    "org": org,
                    "bot": bot,
                    "groups": groups,
                    "persons": list(spellings),
                    "cap": cap,
                },
                settings=ch.decision_settings(),
            )
    if len(rows) >= cap:
        raise BackendUnavailableError("the group consents could not be read whole", retryable=True)
    held: dict[str, list[Consent]] = {}
    opted: set[str] = set()
    for c in (_consent(org, row) for row in rows):
        if c.kind == OPT_OUT:
            opted.add(c.bot)
        else:
            held.setdefault(c.bot, []).append(c)
    return {
        b: Coverage(
            consent=None if b in opted else max(cs, key=lambda c: (c.expires_at, c.consent_id)),
            opted_out=b in opted,
            covering=tuple(cs),
        )
        for b, cs in held.items()
    }


async def admin_listing(
    org: str,
    *,
    bot: str = "",
    view: org_view.OrgWideView | None,
    after: Sequence[str] = ("", ""),
    limit: int,
) -> tuple[list[Consent], bool]:
    """The live group consents of `org` in key order past `after` (bot, consent id), at
    most `limit`, and whether more follow: of `bot` when given, and with a namespace `view`
    reaches (`_view_cut`, as `listing` cuts). ConsentUnavailable when they cannot be
    read."""
    in_view, view_params = _view_cut(view)
    params: dict[str, Any] = {
        "org": org,
        "bot": bot,
        **view_params,
        "limit": limit + 1,
    }
    after_sql, after_params = ch_params.text_tuple(after, "c")
    params |= after_params
    with unavailable("read the group consents"), ch.query_tag("delegation.admin_listing"):
        with ch.sequential_reads():
            rows = await ch.get_client().query_all(
                f"""
                SELECT {_COLUMNS}
                FROM {TABLE} FINAL
                WHERE org = {{org:String}} AND person_id = '' AND kind = '{ADMIN_GROUP}'
                  AND {_LIVE}
                  AND ({{bot:String}} = '' OR bot_id = {{bot:String}})
                  AND {in_view}
                  AND (bot_id, consent_id) > {after_sql}
                ORDER BY bot_id, consent_id
                LIMIT {{limit:UInt32}}
                """,
                params,
                settings=ch.decision_settings(),
            )
    consents = [_consent(org, row) for row in rows]
    return consents[:limit], len(consents) > limit


def _audited_group(consent: Consent) -> dict[str, Any]:
    return {"bot": consent.bot, "group": consent.group, "consent_id": consent.consent_id}


async def set_admin(
    org: str,
    bot: str,
    group: str,
    *,
    expires_at: datetime,
    roles: list[tuple[str, str]],
    by: str,
) -> tuple[Consent, bool]:
    """Record an org admin's consent for `bot` to read as any member of `group` on `roles`,
    each namespace at the bot's role there, until `expires_at`, and whether it is new: a
    live consent of (bot, group) takes the new expiry and roles under its id, and keeps the
    admin who created it. Under the claim of the bot and the group, the row, its widening
    record after it, then the audit row. The caller holds the bot's claim from its read of
    the bot. ValidationError past `MAX_GROUP_CONSENTS_PER_ORG` live group consents in the
    org."""
    async with group_consent_change(org, bot, group):
        live = await admin_live(org, bot, group)
        current = live[0] if live else None
        if current is not None:
            consent = replace(current, expires_at=expires_at, roles=tuple(roles))
        else:
            if await admin_count(org) >= MAX_GROUP_CONSENTS_PER_ORG:
                raise ValidationError(
                    f"this org holds {MAX_GROUP_CONSENTS_PER_ORG} live group consents; revoke "
                    "one first",
                    reason="too_many_group_consents",
                )
            consent = Consent(
                org=org,
                bot=bot,
                person="",
                consent_id=secrets.token_hex(16),
                roles=tuple(roles),
                granted_at=as_aware_utc(naive_utc_now_ms()),
                expires_at=expires_at,
                revoked=False,
                kind=ADMIN_GROUP,
                group=group,
                granted_by=by,
            )
        await _write(_row(consent), current, seen=Seen())
        await audit.emit(
            "auth.delegation_admin_consent_set",
            org=org,
            namespace="-",
            actor=by,
            subject={
                **_audited_group(consent),
                "ns_roles": [list(pair) for pair in consent.roles],
                "expires_at": iso_utc_ms(consent.expires_at),
                "renewed": current is not None,
            },
        )
    return consent, current is None


async def revoke_admin(org: str, bot: str, group: str, *, by: str) -> list[str]:
    """End every live group consent of (`bot`, `group`) (`revoke`), more than one only if
    two sets raced past their claim: each one's tokens revoked first, then its tombstone and
    its audit row. The ids it ended; none when none was live, and nothing is written."""
    ended = []
    for current in await admin_live(org, bot, group):
        key = ConsentKey(bot, "", current.consent_id)
        if await revoke(org, key, by=by, reason="delegation_revoked"):
            ended.append(current.consent_id)
    return ended


async def opt_out(org: str, bot: str, person: str, *, admin_consent_id: str) -> bool:
    """Opt `person` out of every group consent of `bot`; False, writing nothing, when they
    opted out already. Under the pair's claim, the revocation of `opt_out_id` comes first,
    so every group-consent token issued for them ends at the revocation list's next
    refresh, then the opt-out row (its restrictive record before it), which refuses every
    exchange after it, then the audit row, naming the group consent they opted out
    through."""
    oid = opt_out_id(org, bot, person)
    async with consent_change(org, bot, person):
        if await by_id(org, oid, kinds=(OPT_OUT,)) is not None:
            return False
        # Past the end of every token issued before it, which the row refuses after it.
        await _end_group_tokens(org, bot, person, reason="delegation_opted_out")
        now = as_aware_utc(naive_utc_now_ms())  # what the DateTime64(3) column keeps
        row = Consent(
            org=org,
            bot=bot,
            person=person,
            consent_id=oid,
            roles=(),
            granted_at=now,
            expires_at=OPT_OUT_UNTIL,
            revoked=False,
            kind=OPT_OUT,
            granted_by=person,
        )
        await _write(_row(row), None, seen=Seen())
        await audit.emit(
            "auth.delegation_opted_out",
            org=org,
            namespace="-",
            actor=person,
            subject={"bot": bot, "consent_id": admin_consent_id, "opt_out_id": oid},
        )
    return True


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


# The audience a public client's authorization code is signed for, which no other code
# shares, so neither redemption takes the other's code.
PUBLIC_CODE: Final = "public-code"


def _public_code(
    consent: Consent, *, client_id: str, redirect_uri: str, code_challenge: str, now: datetime
) -> str:
    """The authorization code a public client's approval answers: the client redeems it,
    with the PKCE verifier, at the token endpoint once, within `CODE_TTL_S`
    (`redeem_public_code`)."""
    claims = {
        "sub": consent.person,
        "act": machines.subject(consent.bot),
        "org": consent.org,
        "cid": consent.consent_id,
        "cli": client_id,
        "ret": redirect_uri,
        "cc": code_challenge,
        "jti": secrets.token_hex(16),
    }
    return sign_artifact(
        claims, audience=_audience(PUBLIC_CODE), ttl_s=CODE_TTL_S, issued_at=int(now.timestamp())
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


async def org_bot(org: str, bot: str) -> machines.Machine | None:
    """The active bot `bot` of `org`; None for one that is missing, disabled or of another
    org, alike. ConsentUnavailable when its row cannot be read."""
    with unavailable("read the bot"):
        m = await machines.get(bot)
    return m if m is not None and m["org"] == org else None


async def consented_bot(org: str, bot: str) -> machines.Machine:
    """The active bot of `org` registered with `delegation: consented`. BotNotConsented
    otherwise; ConsentUnavailable when its row cannot be read."""
    m = await org_bot(org, bot)
    if m is None or bot_flags.from_row(m).delegation != "consented":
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
    # An unverified refusal is heard below (`fail_closed.unreadable`) and refuses the whole
    # answer with a 503, the server's on its own.
    gate = authz.CachedGate(person, m["org"], hides_answer=False)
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

    A consent that binds audiences first revokes the person's group-consent tokens for the
    bot (`_end_group_tokens`): no group consent reads for them past it
    (`exchange_for_member`), and a token issued before would read wider than they consent
    to. Nothing is spent while no code can be signed or those tokens are not revoked. Past
    the spend, failures are answered as `_approval` says, and a code that cannot be signed
    is BotNotTold, not retryable either, since the link is spent."""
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
            if state.audiences:
                with unavailable("read who the person is"):
                    member = await aliases.canonical_subject(org, person)
                await _end_group_tokens(org, state.bot, member, reason="delegation_bound")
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


async def approve_public(
    org: str,
    bot: str,
    person: str,
    *,
    client_id: str,
    roles: Sequence[tuple[str, str]],
    redirect_uri: str,
    code_challenge: str,
    signed_in_at: int,
) -> tuple[Consent, str]:
    """A person's approval of the public client `client_id` on the authorization page, which
    showed them `roles` of `bot` (`offered`): delegation on and the person not revoked since
    `signed_in_at` (`refuse_revoked`). Then, under the bot's claim, which its save and its
    disable hold too: the URL still registered in `org` to `bot` (ClientNotRegistered
    otherwise), `roles` cut to the namespaces the bot still holds a live role on
    (NothingOffered for none), and the consent on exactly those, each at the role shown,
    binding no audience. With the claim let go, the audit row, written whenever the consent
    landed, and the client's code for `redirect_uri` and its PKCE `code_challenge`
    (ClientNotTold when it cannot be signed). Nothing is spent: the page's caller spends its
    ticket once this answers, so a failure leaves the same choice to be sent again."""
    if not settings.auth_delegation_enabled:
        raise DelegationDisabled("delegation is turned off in this deployment")
    await refuse_revoked(person, org=org, signed_in_at=signed_in_at)
    now = datetime.now(UTC)
    seen = Seen()  # how far the consent's write got, a cut-off included
    async with _approval(seen), bot_change(bot):
        with unavailable("read the client's registration"):
            m = await machines.by_client_id_url(org, client_id)
        if m is None or m["name"] != bot:
            raise ClientNotRegistered(f"bot {bot!r} no longer registers this client")
        with unavailable("read the bot's namespaces"):
            held = {ns for ns, _ in await machines.live_roles(m)}
        kept = [(ns, role) for ns, role in roles if ns in held]
        if not kept:
            raise NothingOffered(
                f"bot {bot!r} holds none of the namespaces you were shown any more"
            )
        keyring.signing_key()  # unread, stale or keyless: refused before the consent
        await record(
            org, bot, person, roles=kept, days=settings.auth_delegation_max_days, seen=seen
        )
    consent = seen.consent
    assert seen.landed and consent is not None  # the block records the consent or raises
    try:
        code = _public_code(
            consent,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            now=now,
        )
    except Exception as e:  # the consent is recorded: any failure answers ClientNotTold
        log.warning("delegation consent: the client's code was not signed: %s", type(e).__name__)
        raise ClientNotTold(
            "your approval was recorded, but Loom could not send the client its code; "
            "submit your choice again",
            reason="client_not_told",
            retryable=True,
        ) from e
    return consent, code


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
    if not _is_live(consent, now):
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


def _artifact(
    token: str, kind: str, *, allow_expired: bool = False, counted: bool = True
) -> dict[str, Any]:
    """The claims of a code or refresh grant; `invalid_grant`, counted when `counted`, for
    one this deployment did not sign as one, or past its `exp` unless `allow_expired`;
    ConsentUnavailable while the keyring is not read."""
    try:
        return open_artifact(token, audience=_audience(kind), allow_expired=allow_expired)
    except AuthUnavailable as e:
        raise ConsentUnavailable("the signing keyring is not read; retry", retryable=True) from e
    except TokenError:
        description = f"not a delegation {kind} of this deployment, or it expired"
        if not counted:
            raise machines.Refused("invalid_grant", description) from None
        raise _counted_refusal(description) from None


def _code_checked(
    code_claims: Mapping[str, Any], keys: Sequence[str], *, redirect_uri: str, code_verifier: str
) -> list[str]:
    """The claims `keys` of a code this deployment signed, each a string, once
    `redirect_uri` is the one the code was issued for and `code_verifier` answers its PKCE
    challenge; `invalid_grant`, counted, otherwise."""
    from server.auth.oauth import verify_pkce_s256

    held = [code_claims.get(k) for k in ("ret", "cc", *keys)]
    if not all(isinstance(v, str) for v in held):
        raise _counted_refusal("not a delegation code")
    ret, challenge, *named = (str(v) for v in held)
    if redirect_uri != ret or not (
        code_verifier.isascii() and verify_pkce_s256(code_verifier, challenge)
    ):
        raise _counted_refusal("the redirect_uri or the code_verifier is not the code's")
    return named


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
    hint: str,
    params: LinkParams,
    *,
    origin: str,
    now: datetime,
    audiences: Sequence[str],
) -> str:
    """The page at `origin` of a consent link for the person `hint` names and bot `m`,
    signed for the exchange's refusal with the bot's `params` and the `audiences` it asks
    for; '' when the link fits without those audiences but not with them, since the bot's
    own `delegation.consent_link` names its own hint and may ask for fewer.
    Otherwise `invalid_request` when the bot's fields and the person's address make it
    longer than a sign-in carries, naming the bot's state when it sent one."""
    sign = functools.partial(
        link,
        m["org"],
        m["name"],
        hint=hint,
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
    hint: str,
    params: LinkParams | None,
    now: datetime,
    *,
    asks: Sequence[str] = (),
    outcome: str = "refused",
) -> machines.Refused:
    """The refusal of an exchange the person `hint` names must approve (again) for: their
    consent is not live or binds audiences a group consent's token would read past, or the
    refresh grant passed its own expiry. It carries `consent_link` when the bot sent what a
    consent link needs and the server names an address of its own for it to open
    (`page_origin`), asking for `asks`: the audiences of the person's own consent, the
    lapsed one's at a refresh grant's exchange and the live one's at a person assertion's,
    so a new approval binds as that one does. Without it the bot asks
    `delegation.consent_link` for a link, told so when those audiences made the link too
    long. Counted under `outcome`; '' for a refusal counted already."""
    extra = {"reason": DELEGATION_REQUIRED}
    origin = page_origin(m["org"])
    ask = "ask delegation.consent_link for a link and show it to them alone"
    if params is None or not origin:
        description = f"the person's consent for this bot is not live: {ask}"
    elif url := _link_url(m, hint, params, origin=origin, now=now, audiences=asks):
        extra["consent_link"] = url
        description = (
            "the person's consent for this bot is not live: show them consent_link, to them alone"
        )
    else:
        description = (
            "the person's consent for this bot is not live, and the audiences it bound make a "
            f"consent link with their address longer than a sign-in carries: {ask}"
        )
    if not outcome:
        return machines.Refused("invalid_grant", description, extra=extra)
    return _counted_refusal(description, extra=extra, outcome=outcome)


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
    with _counted_unavailable():
        code_claims = _artifact(code, "code")
        org, person, act, cid, jti = _code_checked(
            code_claims,
            ("org", "sub", "act", "cid", "jti"),
            redirect_uri=redirect_uri,
            code_verifier=code_verifier,
        )
        if (org, act) != (m["org"], machines.subject(m["name"])):
            raise _counted_refusal("this code was issued to another bot")
        consent = await _live_consent(m, person, cid)
        bound = await _binding(consent, audience)
        ns_roles, working_roles = await _checked_roles(m, consent, since)
        if not await _spend_once(f"delegation-code:{jti}", int(code_claims["exp"]), "code"):
            raise _counted_refusal("this code was used already")
        answer = await _mint(m, consent, ns_roles, since, jkt, bound=bound, working=working_roles)
    return {**answer, "refresh_token": refresh_grant(consent, now=_now())}


async def redeem_public_code(
    *,
    client_id: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    since: int,
    session: str,
) -> tuple[dict[str, Any], Consent]:
    """Redeem the code a person's approval sent the public client `client_id` (`approve_public`)
    for an access token that reads as the person (`_mint`), and the consent it reads under:
    the code the client's, for this redirect URI and PKCE verifier, the URL still registered
    in the code's org to the code's bot, the consent live, read strongly, the bot and the
    person standing (`_checked_roles`), and the code unspent. The code is spent last, once
    every read that decides the token has been made, so a redemption answered 503 can be
    sent again. No signed refresh grant (the client has no key to exchange one with); the
    token endpoint keeps the client's refresh token. The token ends with `session`, the
    session that refresh token rotates in (`refresh_public`; '' for none). `since` was
    taken before anything was read.

    Nothing is counted in `loom.auth.delegation` until the code's signature verifies: a
    public client proves no key, so a code it did not get from an approval would let any
    caller raise the count."""
    code_claims = _artifact(code, PUBLIC_CODE, counted=False)
    with _counted_unavailable():
        org, person, act, cid, cli, jti = _code_checked(
            code_claims,
            ("org", "sub", "act", "cid", "cli", "jti"),
            redirect_uri=redirect_uri,
            code_verifier=code_verifier,
        )
        if cli != client_id:
            raise _counted_refusal("this code was issued to another client")
        with unavailable("read the client's registration"):
            m = await machines.by_client_id_url(org, client_id)
        if m is None or machines.subject(m["name"]) != act:
            raise _counted_refusal("this client is no longer registered for the bot approved")
        consent = _still_live(await _by_key(org, ConsentKey(m["name"], person, cid)))
        ns_roles, working_roles = await _checked_roles(m, consent, since)
        if not await _spend_once(f"delegation-code:{jti}", int(code_claims["exp"]), "code"):
            raise _counted_refusal("this code was used already")
        token = await _mint(m, consent, ns_roles, since, session=session, working=working_roles)
        return token, consent


async def refresh_public(
    org: str,
    person: str,
    *,
    client_id: str,
    consent_id: str,
    issued_at: int,
    since: int,
    session: str,
) -> dict[str, Any]:
    """The next access token of the public client `client_id`, whose refresh token, issued
    at `issued_at` in the session `session`, reads as `person` under consent
    `consent_id`: the URL still registered in `org` to an active public client, and that
    very consent live, read strongly, else `delegation_required`, and the client signs in
    again, which shows the person the approval page. A newer consent of the same person
    continues no older device's session. Then the bot and the person standing since
    `issued_at` (`_checked_roles`), and the token, issued at `since`, taken before
    anything was read, which ends with the session."""
    with _counted_unavailable():
        with unavailable("read the client's registration"):
            m = await machines.by_client_id_url(org, client_id)
        if m is None:
            raise _sign_in_again("this client is no longer registered in the person's org")
        consent = await _by_key(org, ConsentKey(m["name"], person, consent_id))
        if not _is_live(consent, _now()):
            raise _sign_in_again("the person's consent for this client lapsed or was revoked")
        ns_roles, working_roles = await _checked_roles(m, consent, issued_at)
        return await _mint(m, consent, ns_roles, since, session=session, working=working_roles)


def _sign_in_again(what: str) -> machines.Refused:
    """A public client's refresh refused `delegation_required`: it signs in again, and the
    person approves it again on the page that shows."""
    return _counted_refusal(
        f"{what}: sign in through the client again", extra={"reason": DELEGATION_REQUIRED}
    )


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
            asks = consent.audiences if consent is not None else ()
            raise _required(m, grant.person, params, now, asks=asks)
        bound = await _binding(consent, audience)
        ns_roles, working_roles = await _checked_roles(m, consent, since)
        answer = await _mint(m, consent, ns_roles, since, jkt, bound=bound, working=working_roles)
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


async def exchange_for_member(
    m: machines.Machine,
    assertion: str,
    *,
    audiences: list[str],
    since: int,
    params: LinkParams | None = None,
    jkt: str = "",
    audience: str | None = None,
) -> dict[str, Any]:
    """An access token for bot `m` (its key already proved) that reads as the person its
    person assertion names, under the live group consent that covers them: the assertion
    the bot's, made for this endpoint and spent once, the person resolved by their address
    in the bot's org, in a group a live consent of the bot names, and not opted out. Every
    refusal about the person (an unknown address, no covering consent, an opt-out, or a
    check `_checked_roles` makes) is the same `delegation_required` answer, with a consent
    link from `params`: the bot cannot probe addresses for membership. Only the metric
    tells them apart. A group consent binds no audience, so an `audience` the bot asks
    (its `aud_principal`) is refused `audience_not_permitted` before the assertion is
    spent or the person read, alike for every person. A person whose own live consent to
    the bot binds audiences gets that `delegation_required` answer too, with a link that
    asks for those audiences, before their groups are read: a group consent's token would
    read wider than they consented to, and the answer says nothing of their membership.
    Once their coverage is read, a member whose opt-out id this process's revocation list
    holds gets the answer a person no group consent covers gets, since requests refuse a
    token minted then until the revocation lapses. That answer runs from the approval of a
    consent of theirs that binds audiences (`approve`) until the revocation lapses, even
    after that consent ends or binds none, and from an opt-out (`opt_out`) until its row
    lands, which the coverage read then answers as an opt-out. `since` was taken before
    anything was read; `jkt`, when given, the DPoP key the token is bound to."""
    from server.auth import login
    from server.auth.oauth_store import token_id

    org, bot = m["org"], m["name"]
    with _counted_unavailable():
        _consented(m)
        if audience:
            raise _binds_none("a group consent")
        try:
            proof = machines.verify_person_assertion(assertion, m, audiences)
        except machines.Refused:
            metrics.record_delegation(outcome="refused")
            raise
        spent = "person-assertion:" + token_id(f"{bot}:{proof.jti}")
        if not await _spend_once(spent, proof.exp, "person assertion"):
            raise _counted_refusal("this person assertion was used already")
        now = _now()

        def required(outcome: str) -> machines.Refused:
            return _required(m, proof.email, params, now, outcome=outcome)

        with unavailable("read who the person is"):
            found = await login.resolve_identity_for_email(proof.email, org=org)
            person = await aliases.canonical_subject(org, found[0]) if found else ""
            spellings = await aliases.aliases_of(org, person) if person else []
        if not person:
            raise required("person_unknown")
        if (own := await binding_consent(org, bot, spellings)) is not None:
            raise _required(
                m, proof.email, params, now, asks=own.audiences, outcome="audience_not_permitted"
            )
        coverage = (await covering(org, person, spellings, bot=bot)).get(bot)
        if coverage is None:
            raise required("not_member")
        if coverage.consent is None:
            raise required("opted_out")
        if revocation.is_revoked(opt_out_id(org, bot, person)):
            raise required("inactive")
        try:
            ns_roles, working_roles = await _checked_roles(
                m, coverage.consent, since, member=person
            )
        except machines.Refused:
            raise required("") from None  # `_checked_roles` counted it
        answer = await _mint(
            m, coverage.consent, ns_roles, since, jkt, member=person, working=working_roles
        )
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
    return _still_live(await _consent_of(m, person, consent_id))


def _is_live(consent: Consent | None, now: datetime) -> TypeGuard[Consent]:
    """Whether `consent` is in force at `now`: there, not revoked and not expired."""
    return consent is not None and not consent.revoked and consent.expires_at > now


def _still_live(consent: Consent | None) -> Consent:
    """`consent` while it is live; `invalid_grant` for none, a revoked or an expired one."""
    if _is_live(consent, _now()):
        return consent
    if consent is None or consent.revoked:
        raise _counted_refusal("the consent was revoked")
    raise _counted_refusal("the consent expired; ask the person again")


async def _checked_roles(
    m: machines.Machine, consent: Consent, since: int, *, member: str = ""
) -> tuple[dict[str, str], dict[str, str]]:
    """Check that bot `m` and `consent`'s person, or `member` under a group consent, still
    stand, then answer the namespace roles a token under the consent carries (`ns_roles`)
    and the bot's working namespaces (`ns_working`). Refused when the bot or the person was
    revoked since `since`, or the person's account is not active or not provisioned; the
    roles are the consent's namespaces within the bot's live roles, each at the lower of
    the bot's role and the role the consent records, refused when none is left. The working
    namespaces are at the bot's own role up to writer, whatever the consent records there
    (`working.exchange_roles`); ConsentUnavailable when what decides them cannot be read. A
    token also carries the bot's `read_only` flag, which `verify_token` serves at viewer."""
    from server.auth import login, scim

    bot = machines.subject(m["name"])
    person = member or consent.person
    with unavailable("read the revocations"):
        revoked = await revocation.subjects_revoked([bot, person], issued_at=since, org=consent.org)
    if revoked:
        raise _counted_refusal("the bot or the person is revoked", outcome="inactive")
    fail_closed.reset()
    if not await creator_account_active(consent.org, person):
        if fail_closed.unreadable():
            raise ConsentUnavailable("Loom could not read the person's account; retry")
        raise _counted_refusal("the person's account is not active", outcome="inactive")
    try:
        # For a delegation code's redemption and token exchange: the person's account is
        # the consent's org's, so that org is asked, as a sign-in asks the account's own,
        # with no token's org or issue time, which only `scim.refuses_auth` passes.
        unprovisioned = await scim.refuses_subject(person, org=consent.org)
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
    fail_closed.reset()
    with unavailable("read the bot's working namespaces"):
        working_roles = await working.exchange_roles(consent.org, m["name"], ceiling)
    if fail_closed.unreadable():  # a namespace left out may be a working namespace
        raise ConsentUnavailable(
            "Loom could not read the bot's working namespaces; retry", retryable=True
        )
    return ns_roles, working_roles


def _binds_none(what: str = "this consent") -> machines.Refused:
    """The refusal of an `aud_principal` under a consent that binds no audience (`what`
    names it): its token reads as the person, and each request may narrow it."""
    return _counted_refusal(
        f"{what} binds no audience: name the audience on each request instead",
        error="invalid_target",
        outcome="audience_not_permitted",
        extra={"reason": "audience_not_permitted"},
    )


def _bound_audience(consent: Consent, asked: str | None) -> str:
    """The audience a token issued under `consent` is bound to, '' for none. A consent
    with no audiences binds nothing: the token reads as the person and each request may
    narrow it, so asking for one is refused `audience_not_permitted`. A consent with one
    binds it; one with several binds the one the bot asks for (`asked`, its
    `aud_principal`), `audience_ambiguous` when it asks none, and `audience_not_permitted`
    for one the person did not consent to, in any spelling."""
    if not consent.audiences:
        if asked:
            raise _binds_none()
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
    if bound and not await instances.fleet_at_cached(CONSENT_AUDIENCES_MIGRATION):
        raise machines.Refused(
            "temporarily_unavailable",
            "tokens bound to an audience wait until every replica can bind them",
            retry_after_s=30,
        )
    return bound


def token_claims(
    person: str,
    bot: str,
    consent_id: str,
    ns_roles: dict[str, str],
    *,
    since: int,
    ttl: int,
    working: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The `mint_token` keywords of a delegation token that reads as `person` for `bot`
    (`sa:<name>`) under consent `consent_id` with `ns_roles`, issued at `since` for `ttl`
    seconds: the person's subject and creator, the bot as `act` and parent subject, the
    consent as its parent and `delegation_id`, bound by the bot's roles, and the bot's
    roles on its `working` namespaces."""
    return {
        "ns_roles": ns_roles,
        "working_roles": working,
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
    member: str = "",
    bound: str = "",
    working: Mapping[str, str] | None = None,
    session: str = "",
) -> dict[str, Any]:
    """The access token that reads as `consent`'s person, or as `member` under a group
    consent, for bot `m` with `ns_roles` and the bot's roles on its `working` namespaces
    (`_checked_roles`, `token_claims`), bound to the audience `bound` (`_binding`; '' for
    none). A member's token also names the group, which every request checks still holds
    them, and their opt-out's id among its parents, which an opt-out revokes. It lives
    `auth_delegation_token_ttl_s`, never past the consent, and is bound to the DPoP key
    `jkt` when one is given. A public client's token also names its refresh session
    `session` among its parents, so the logout or the replay that ends the session revokes
    it. Never as its `sid`: a token with one reads as the person's own sign-in session."""
    bot = machines.subject(m["name"])
    person = member or consent.person
    ttl = min(settings.auth_delegation_token_ttl_s, int(consent.expires_at.timestamp()) - since)
    jti = new_jti()
    claims = token_claims(
        person, bot, consent.consent_id, ns_roles, since=since, ttl=ttl, working=working
    )
    flags = bot_flags.from_row(m)
    if member:
        claims["parents"].append(opt_out_id(consent.org, m["name"], member))
    if session:
        claims["parents"].append(session)
    token = mint_token(
        person,
        consent.org,
        list(ns_roles),
        [],
        jti=jti,
        bot_flags=bot_flags.to_claim(flags),
        cnf_jkt=jkt,
        consent_exp=int(consent.expires_at.timestamp()),
        aud_principal=bound,
        delegation_group=consent.group if member else "",
        # A public client acts for the person it signed in; any other bot reads as them.
        credential_kind="public_client" if flags.public_client else "registered_bot",
        **claims,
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
            **({"kind": ADMIN_GROUP, "group": consent.group} if member else {}),
            **({"bound": True} if jkt else {}),
            **({"aud_principal": bound} if bound else {}),
        },
    )
    metrics.record_delegation(outcome="member_issued" if member else "issued")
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
    delegation is turned off, the bot is not active, the person's account is not, or the
    person has left the group a group-consent token reads for; AuthUnavailable (503) when
    the bot's row, the person's account or their groups cannot be read. The groups are the
    grant cache's, which a group change invalidates on every replica within the watermark
    poll. Each is counted where it is answered (`metrics.record_auth_refusal`), since a
    route may authenticate a token the tenancy middleware already did and a caller may
    swallow the error. The revocation list already refused a revoked consent, an opt-out,
    a bot or a person (its parents, parent subjects and subject), so no consent row is read
    here."""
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
        if auth.delegation_group:
            try:
                groups = await _groups_of(auth.org, auth.subject)
            except LoomServerError as e:
                raise AuthUnavailable("the person's groups cannot be read; retry") from e
            if auth.delegation_group not in groups:
                raise TokenError(
                    "the person is no longer in the group this bot reads for",
                    reason="delegation_inactive",
                )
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
