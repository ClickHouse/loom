"""Consented delegation in the chat store: a person's refresh grant and PKCE verifier,
kept for every replica, and the signed state a consent link carries back to the app.

The SDK's `DelegationClient` reads and writes its keys through a synchronous
`GrantStore`, while the chat store is asynchronous. `person_grants` therefore loads a
person's two keys before one SDK call and writes back what changed after it, never
calling the store from inside the protocol's methods. Each row is stored under the
platform member who asked, beside the SDK's key, which names the person by email:
`chat-app forget --person` takes the member id.

`Delegation.token_for_turn` is what a direct-message turn asks before its answer: a token
that reads as the asker, or why the answer reads acting for them. It keeps each member's
token while it has time left, so most turns make no exchange, and it never raises: a
failed exchange or store read answers `Unavailable`, and the turn reads acting for the
person, never under a guessed token. `delegation_state` is whether the app may ask at
all, from its config and its own `/v1/whoami` at the last readiness pass.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal

import loom
from loom.delegation import DelegatedToken, DelegationClient
from loom.errors import DelegationRequired

from loom_chat_app import logs
from loom_chat_app.config import ChatAppConfig, DelegationConfig
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.store.base import Store, Turn

# How long a signed state opens the callback; a consent link lives an hour at most.
STATE_TTL = timedelta(hours=1)
# The least length of the key that signs a state.
STATE_KEY_MIN_BYTES = 32
# A kept token with less time left is exchanged again before a turn reads under it, as
# the SDK's own cache does.
TOKEN_REUSE_MIN_S: Final = 30.0
# The most tokens a replica keeps, one per member and person, the least recently used
# dropped first.
TOKENS_KEPT: Final = 1000
# The longest a turn waits for a person's token before its answer reads acting for them.
TOKEN_TIMEOUT_S: Final = 5.0
# The line kind and target of the consent line (`private_lines`), whose claim within the
# interval spares asking Loom for a link the line could not carry.
CONSENT: Final = "consent"
# Why a direct-message answer may not read as its asker, in the order readiness tells
# them: the config leaves delegation off; Loom predates the registration's answer; Loom
# could not read the registration; the deployment cannot issue consent links; the bot is
# not registered for consented delegation; or its redirect URIs lack
# `delegation.return_url`.
DelegationDetail = Literal[
    "not_configured",
    "server_too_old",
    "unread",
    "disabled",
    "not_registered",
    "return_url_not_registered",
]


def grant_key(person: str) -> str:
    return f"grant:{person}"


def verifier_key(person: str) -> str:
    return f"verifier:{person}"


class StoreGrants:
    """A `loom.GrantStore` over one person's keys, loaded before one SDK call; `changes`
    is what to write back after it."""

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = dict(values)
        self._dirty: set[str] = set()
        self._dropped: set[str] = set()

    def get(self, key: str) -> str | None:
        return self._values.get(key)

    def put(self, key: str, value: str) -> None:
        self._values[key] = value
        self._dirty.add(key)
        self._dropped.discard(key)

    def drop(self, key: str) -> None:
        self._values.pop(key, None)
        self._dirty.discard(key)
        self._dropped.add(key)

    def rewrite(self, key: str) -> None:
        """Write the key back unchanged, when it is held, so its time moves to now."""
        if key in self._values:
            self._dirty.add(key)

    def changes(self) -> tuple[dict[str, str], set[str]]:
        """The keys to write, with their values, and the keys to delete."""
        return {key: self._values[key] for key in self._dirty}, set(self._dropped)


class _Client(DelegationClient):
    """The SDK's client, which asks Loom for a consent link only while `wanted` answers
    True, and otherwise answers '' and asks nothing."""

    def __init__(
        self,
        agent: loom.Agent,
        *,
        store: StoreGrants,
        return_url: str,
        wanted: Callable[[], Awaitable[bool]],
    ) -> None:
        super().__init__(agent, store=store, return_url=return_url)
        self._wanted = wanted

    async def consent_link(
        self, person: str, *, audiences: Sequence[str] = (), client_state: str = ""
    ) -> str:
        if not await self._wanted():
            return ""
        return await super().consent_link(person, audiences=audiences, client_state=client_state)


async def _always() -> bool:
    return True


@contextlib.asynccontextmanager
async def person_grants(
    store: Store,
    agent: loom.Agent,
    person: str,
    *,
    return_url: str,
    platform: str,
    workspace: str,
    requester: str,
    links: Callable[[], Awaitable[bool]] = _always,
) -> AsyncIterator[DelegationClient]:
    """A `DelegationClient` on the bot's `agent` whose grant store holds `person`'s keys
    as stored for `requester`, the member who asked, in `platform` and `workspace`. It
    asks Loom for a consent link (`delegation.consent_link`) only when `links` answers
    True at that moment, and otherwise answers the link ''.

    After the block, what the call changed is written back under that member, also when
    it raised: `DelegationRequired` leaves a verifier stored and may drop a grant. After
    `DelegationRequired` the verifier is written back even when unchanged, so its time
    is that of the newest consent link and the daily sweep keeps it while the link
    lives: the SDK reuses a stored verifier without writing it."""
    member = (platform, workspace, requester)
    keys = (grant_key(person), verifier_key(person))
    grants = StoreGrants(await store.grant_get(*member, keys))
    try:
        yield _Client(agent, store=grants, return_url=return_url, wanted=links)
    except DelegationRequired:
        grants.rewrite(verifier_key(person))
        raise
    finally:
        values, dropped = grants.changes()
        if values or dropped:
            await store.grant_put(*member, values, dropped, datetime.now(UTC))


@dataclass(frozen=True)
class StateClaims:
    """Who a consent link was issued for: the person by verified email, and the platform
    member who asked, under whom their grant is stored."""

    person: str
    platform: str
    workspace: str
    requester: str


def state_key(path: Path) -> bytes:
    """The key that signs a state, read at use so a rotated key is picked up; `ValueError`
    when it holds fewer than `STATE_KEY_MIN_BYTES` bytes."""
    key = path.read_bytes().strip()
    if len(key) < STATE_KEY_MIN_BYTES:
        raise ValueError(f"the state key holds fewer than {STATE_KEY_MIN_BYTES} bytes")
    return key


def sign_state(
    key: bytes, person: str, platform: str, workspace: str, requester: str, now: datetime
) -> str:
    """The `client_state` of a consent link: the claims and their end, then their MAC.
    It names who the link is for and holds no secret."""
    claims = {
        "p": person,
        "pl": platform,
        "w": workspace,
        "r": requester,
        "exp": int((now + STATE_TTL).timestamp()),
    }
    payload = _b64(json.dumps(claims, separators=(",", ":")).encode())
    return f"{payload}.{_mac(key, payload)}"


def open_state(key: bytes, value: str, now: datetime) -> StateClaims | None:
    """The claims of a state this key signed and that has not ended; None for any other
    value."""
    payload, _, mac = value.partition(".")
    if not hmac.compare_digest(mac.encode(), _mac(key, payload).encode()):
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        opened = StateClaims(claims["p"], claims["pl"], claims["w"], claims["r"])
        ends = claims["exp"]
    except (ValueError, TypeError, KeyError):
        return None
    if not isinstance(ends, int) or ends <= now.timestamp():
        return None
    return opened


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _mac(key: bytes, payload: str) -> str:
    return _b64(hmac.new(key, payload.encode(), hashlib.sha256).digest())


@dataclass(frozen=True)
class DelegationState:
    """Whether a direct-message answer may read as its asker, as the last readiness pass
    found it; `detail` says why not, '' when it may."""

    ready: bool = False
    detail: DelegationDetail | Literal[""] = "not_configured"


def delegation_state(cfg: DelegationConfig, own: Mapping[str, Any] | None) -> DelegationState:
    """The state from the config and the app's own `/v1/whoami?delegation=true` (`own`,
    None when it could not be read): ready only once delegation is on in the config, the
    deployment can issue consent links, the bot is registered for consented delegation,
    and its redirect URIs hold `delegation.return_url` exactly as written."""

    def why(detail: DelegationDetail) -> DelegationState:
        return DelegationState(False, detail)

    if not cfg.enabled:
        return why("not_configured")
    if own is None:
        return why("unread")
    registration = own.get("delegation")
    if not isinstance(registration, Mapping):
        return why("server_too_old")
    if registration.get("unread") is not False:
        return why("unread")
    if registration.get("deployment_enabled") is not True:
        return why("disabled")
    if registration.get("registered") is not True:
        return why("not_registered")
    uris = registration.get("redirect_uris")
    if cfg.return_url not in (uris if isinstance(uris, list) else []):
        return why("return_url_not_registered")
    return DelegationState(True, "")


@dataclass(frozen=True)
class Token:
    """A token that reads as the person, the link that extends their consent while it
    ends soon ('' otherwise), and when the consent ends, ISO 8601 as Loom answered it.
    Its repr shows neither the token nor the link."""

    access_token: str = field(repr=False)
    renewal_link: str = field(default="", repr=False)
    consent_expires_at: str = ""


@dataclass(frozen=True)
class Required:
    """The person has not let the app read as them, or their consent ended: the link to
    show them alone, '' when Loom signed none or none was asked for because the consent
    line went out within the interval. Its repr shows no link."""

    consent_link: str = field(default="", repr=False)


@dataclass(frozen=True)
class Unavailable:
    """The exchange, the store or the state key failed, or took too long."""


TokenOutcome = Token | Required | Unavailable


class Delegation:
    """Each member's token that reads as the person they are, for their direct-message
    turns. A token is kept in this process, by platform, workspace, member and person,
    until it is within `TOKEN_REUSE_MIN_S` of its end or Loom refused it; the grant it
    came from lives in the store, which every replica shares."""

    def __init__(
        self,
        cfg: ChatAppConfig,
        store: Store,
        loom: LoomClient,
        *,
        clock: Callable[[], datetime],
    ) -> None:
        self._cfg = cfg.delegation
        self._store = store
        self._loom = loom
        self._clock = clock
        self._tokens: OrderedDict[tuple[str, str, str, str], DelegatedToken] = OrderedDict()

    async def token_for_turn(
        self, turn: Turn, person: str, *, fresh_link: bool = False, refused: str = ""
    ) -> TokenOutcome:
        """A token that reads as `person` (the asker's verified email) for the turn's
        member, the kept one while it has time left and is not `refused`, the token Loom
        just answered 401 for; else one the SDK exchanges for the stored grant or, with
        none, for a person assertion, which an org admin's group consent answers. While
        the consent line is claimed within the interval the SDK makes no
        `delegation.consent_link` call (`Required("")`): the line could not carry the
        link, and Loom records each one that call signs. A link Loom signs into its
        refusal of the exchange still comes, and the line's claim refuses it.
        `fresh_link` asks for one anyway, for an asker who asked for a link. Never
        raises: anything that fails, or a wait past `TOKEN_TIMEOUT_S`, answers
        `Unavailable`, logged by its class alone."""
        key = (turn.platform, turn.workspace, turn.requester, person)
        kept = self._tokens.pop(key, None)
        if (
            kept is not None
            and kept.access_token != refused
            and kept.expires_at - time.time() >= TOKEN_REUSE_MIN_S
        ):
            self._tokens[key] = kept
            return Token(kept.access_token, kept.renewal_link, kept.consent_expires_at)
        try:
            async with asyncio.timeout(TOKEN_TIMEOUT_S):
                issued = await self._exchange(turn, person, fresh_link=fresh_link, refused=refused)
        except DelegationRequired as e:
            return Required(e.consent_link)
        except Exception as e:  # noqa: BLE001 — a failed exchange reads acting for the person, never under a guessed token
            logs.warning("delegation_unavailable", turn_id=turn.turn_id, error=type(e).__name__)
            return Unavailable()
        self._tokens[key] = issued
        while len(self._tokens) > TOKENS_KEPT:
            self._tokens.popitem(last=False)
        return Token(issued.access_token, issued.renewal_link, issued.consent_expires_at)

    async def _exchange(
        self, turn: Turn, person: str, *, fresh_link: bool, refused: str
    ) -> DelegatedToken:
        """The SDK's token for `person`, its consent state signed for the turn's member,
        with a consent link asked for only when `fresh_link` or the consent line may go."""
        member = (turn.platform, turn.workspace, turn.requester)
        now = self._clock()
        path, return_url = self._cfg.state_key_file, self._cfg.return_url
        if path is None or return_url is None:
            raise ValueError("consented delegation needs delegation.state_key_file and return_url")
        state = sign_state(state_key(path), person, *member, now)

        async def link_wanted() -> bool:
            if fresh_link:
                return True
            interval = timedelta(days=self._cfg.prompt_interval_days)
            return not await self._store.prompt_live(*member, CONSENT, CONSENT, interval, now)

        async with person_grants(
            self._store,
            self._loom.bot_agent,
            person,
            return_url=return_url,
            platform=turn.platform,
            workspace=turn.workspace,
            requester=turn.requester,
            links=link_wanted,
        ) as client:
            return await client.token_for(person, client_state=state, refused=refused)
