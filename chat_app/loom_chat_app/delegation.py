"""Consented delegation in the chat store: a person's refresh grant and PKCE verifier,
kept for every replica, and the signed state a consent link carries back to the app.

The SDK's `DelegationClient` reads and writes its keys through a synchronous
`GrantStore`, while the chat store is asynchronous. `person_grants` therefore loads a
person's two keys before one SDK call and writes back what changed after it, never
calling the store from inside the protocol's methods. Each row is stored under the
platform member who asked, beside the SDK's key, which names the person by email:
`chat-app forget --person` takes the member id.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import loom
from loom.delegation import DelegationClient
from loom.errors import DelegationRequired

from loom_chat_app.store.base import Store

# How long a signed state opens the callback; a consent link lives an hour at most.
STATE_TTL = timedelta(hours=1)
# The least length of the key that signs a state.
STATE_KEY_MIN_BYTES = 32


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
) -> AsyncIterator[DelegationClient]:
    """A `DelegationClient` on the bot's `agent` whose grant store holds `person`'s keys
    as stored for `requester`, the member who asked, in `platform` and `workspace`.

    After the block, what the call changed is written back under that member, also when
    it raised: `DelegationRequired` leaves a verifier stored and may drop a grant. After
    `DelegationRequired` the verifier is written back even when unchanged, so its time
    is that of the newest consent link and the daily sweep keeps it while the link
    lives: the SDK reuses a stored verifier without writing it."""
    member = (platform, workspace, requester)
    keys = (grant_key(person), verifier_key(person))
    grants = StoreGrants(await store.grant_get(*member, keys))
    try:
        yield DelegationClient(agent, store=grants, return_url=return_url)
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
