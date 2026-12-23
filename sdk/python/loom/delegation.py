"""A bot that reads as a person, with the person's consent: `agent.delegation`.

The bot asks once per person. `token_for(person)` answers a short-lived access token
that reads as that person, exchanged with the bot's key for the refresh grant the
person's approval gave it. With no grant, or one whose consent ended, and `person` an
address, it exchanges a person assertion instead, which an org admin's group consent
answers for a member of the group with no approval. When neither holds it raises
`DelegationRequired` with the consent link to show that person alone. The approval
sends the bot's return URL a `code`, which `redeem(code, person=...)` turns into the
grant.

Grants and PKCE verifiers live in a `GrantStore`, by default this process's memory. A
bot on several replicas, or one that restarts, passes its own shared store once at start:

    agent.delegation = DelegationClient(agent, store=MyVaultStore(), return_url=URL)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

import httpx

from loom.errors import DELEGATION_REQUIRED, AuthInvalid, DelegationRequired
from loom.machine import ASSERTION_TYPE, TOKEN_EXCHANGE, MachineLogin, _body, _sent

if TYPE_CHECKING:
    from loom.agent import Agent

logger = logging.getLogger("loom")

JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"
REFRESH_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:refresh_token"
# A cached token with less left is exchanged again before it is handed out.
_REUSE_MIN_S = 30.0
_IN_MEMORY = (
    "delegation grants are kept in this process's memory: a restart or another replica asks "
    "every person again; pass a shared GrantStore to DelegationClient"
)


class GrantStore(Protocol):
    """The bot's secret store: per person, its refresh grant and its PKCE verifier."""

    def get(self, key: str) -> str | None: ...

    def put(self, key: str, value: str) -> None: ...

    def drop(self, key: str) -> None: ...


class MemoryGrantStore:
    """The default: grants and verifiers in this process's memory, lost on a restart and
    not seen by another replica."""

    def __init__(self) -> None:
        self._values: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self._values.get(key)

    def put(self, key: str, value: str) -> None:
        self._values[key] = value

    def drop(self, key: str) -> None:
        self._values.pop(key, None)


@dataclass(frozen=True)
class DelegatedToken:
    """An access token that reads as one person. Its repr shows neither the token nor the
    renewal link."""

    access_token: str = field(repr=False)
    #: Unix seconds.
    expires_at: float
    #: When the consent ends, ISO 8601 as the server answered it.
    consent_expires_at: str
    #: Within the renewal notice: a link that extends the consent. Show it to the person
    #: alone the next time they talk to the bot, at most once a day; every exchange in
    #: the notice answers a fresh one.
    renewal_link: str = field(default="", repr=False)


class DelegationClient:
    """Tokens that read as people for this agent's bot (its `LOOM_CLIENT_ID` and key).

    `store`: where grants and verifiers live, `MemoryGrantStore()` when None.
    `return_url`: one of the bot's registered redirect URIs, where an approval sends the
    code; `LOOM_DELEGATION_RETURN_URL` when None."""

    def __init__(
        self, agent: Agent, *, store: GrantStore | None = None, return_url: str | None = None
    ) -> None:
        self._agent = agent
        self._store: GrantStore = store if store is not None else MemoryGrantStore()
        self._return_url = (
            return_url
            if return_url is not None
            else os.environ.get("LOOM_DELEGATION_RETURN_URL", "").strip()
        )
        self._tokens: dict[str, DelegatedToken] = {}
        self._warned = False

    async def token_for(
        self, person: str, *, client_state: str = "", refused: str = ""
    ) -> DelegatedToken:
        """A token that reads as `person`, the address the bot knows them by.

        Answers the cached token while it has 30 s left, unless it is `refused`: the
        access token a call just answered 401 for. The person's own consent comes first;
        with none, a group consent of an org admin that holds them. Raises
        `DelegationRequired` with a consent link when the person must approve (again);
        `client_state` rides through the approval to the return URL."""
        cached = self._tokens.get(person)
        if cached is not None and cached.access_token == refused:
            del self._tokens[person]
        elif cached is not None and cached.expires_at - time.time() >= _REUSE_MIN_S:
            return cached
        if not self._return_url:
            raise ValueError(
                "token_for needs a return URL: pass DelegationClient(return_url=...) or set "
                "LOOM_DELEGATION_RETURN_URL"
            )
        login = self._login()
        challenge = _challenge(self._verifier(person))
        consent_fields = {
            "consent_code_challenge": challenge,
            "consent_return_url": self._return_url,
            "consent_client_state": client_state,
        }
        what = f"bot {login.profile!r}: token for {person}"
        grant = self._store.get(f"grant:{person}")
        if grant:
            r = await self._exchange(login, grant, REFRESH_TOKEN_TYPE, consent_fields)
            body = _json(r)
            if not _required(r, body):
                return self._issued(person, _body(r, what))
            self._store.drop(f"grant:{person}")
            self._tokens.pop(person, None)
            if not _is_address(person):
                raise DelegationRequired(
                    f"{person}'s consent to this bot no longer holds: show them consent_link",
                    consent_link=_link_of(body),
                )
        if _is_address(person):
            assertion = await asyncio.to_thread(login.person_assertion, person)
            r = await self._exchange(login, assertion, JWT_TOKEN_TYPE, consent_fields)
            body = _json(r)
            if _required(r, body):
                raise DelegationRequired(
                    f"{person} has not approved this bot and no group consent holds them: "
                    "show them consent_link",
                    consent_link=_link_of(body),
                )
            # A server that takes only a refresh grant answers invalid_request.
            if not (r.status_code == 400 and body.get("error") == "invalid_request"):
                return self._issued(person, _body(r, what))
        raise DelegationRequired(
            f"{person} has not approved this bot: show them consent_link",
            consent_link=await self._link(person, challenge, client_state),
        )

    async def redeem(self, code: str, *, person: str) -> None:
        """Turn the `code` an approval sent the return URL into `person`'s grant, with the
        verifier of the link that person approved."""
        verifier = self._store.get(f"verifier:{person}")
        if not verifier:
            raise AuthInvalid(
                "no consent link is pending for this person in this grant store: the PKCE "
                "verifier is kept by the GrantStore that issued the link, so a bot on several "
                "replicas, or one that restarted, needs a shared GrantStore"
            )
        login = self._login()
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self._return_url,
            "code_verifier": verifier,
            "client_id": login.profile,
            "client_assertion_type": ASSERTION_TYPE,
            "client_assertion": await asyncio.to_thread(login.client_assertion),
        }
        r = await self._post(login, form)
        self._issued(person, _body(r, f"bot {login.profile!r}: code for {person}"))
        # The next link gets a new verifier.
        self._store.drop(f"verifier:{person}")

    def _login(self) -> MachineLogin:
        login = self._agent.transport.machine_login
        if login is None or not login.has_key:
            raise AuthInvalid("token_for needs the bot's key (LOOM_CLIENT_KEY_*)")
        return login

    def _verifier(self, person: str) -> str:
        """The person's PKCE verifier, made and stored before its first link: one serves
        every link for that person until a redemption uses it."""
        verifier = self._store.get(f"verifier:{person}")
        if not verifier:
            verifier = secrets.token_urlsafe(64)
            self._store.put(f"verifier:{person}", verifier)
        return verifier

    async def _link(self, person: str, challenge: str, client_state: str) -> str:
        if isinstance(self._store, MemoryGrantStore) and not self._warned:
            self._warned = True
            logger.warning(_IN_MEMORY)
        out = await self._agent.client.delegation.consent_link(
            {
                "platform_user_hint": person,
                "return_url": self._return_url,
                "client_state": client_state,
                "code_challenge": challenge,
            }
        )
        return str(out["url"])

    async def _exchange(
        self, login: MachineLogin, subject: str, subject_type: str, fields: dict[str, str]
    ) -> httpx.Response:
        """The token exchange of `subject` (a refresh grant or a person assertion) with a
        fresh proof of the bot's key, and the fields a consent link is built from."""
        form = {
            "grant_type": TOKEN_EXCHANGE,
            "client_id": login.profile,
            "actor_token": await asyncio.to_thread(login.client_assertion),
            "actor_token_type": JWT_TOKEN_TYPE,
            "subject_token": subject,
            "subject_token_type": subject_type,
            **fields,
        }
        return await self._post(login, form)

    async def _post(self, login: MachineLogin, form: dict[str, str]) -> httpx.Response:
        url = f"{login.server}/oauth/token"
        what = f"bot {login.profile!r}: {url}"
        return await asyncio.to_thread(
            _sent, lambda: httpx.post(url, data=form, timeout=30.0), what
        )

    def _issued(self, person: str, body: dict[str, Any]) -> DelegatedToken:
        """Store a (re-signed) grant the answer carries and cache its access token."""
        token, expires_in = body.get("access_token"), body.get("expires_in")
        if not isinstance(token, str) or not token:
            raise AuthInvalid("the token endpoint answered no access_token")
        if isinstance(expires_in, bool) or not isinstance(expires_in, int | float):
            raise AuthInvalid("the token endpoint answered no expires_in")
        grant = body.get("refresh_token")
        if isinstance(grant, str) and grant:
            self._store.put(f"grant:{person}", grant)
        issued = DelegatedToken(
            access_token=token,
            expires_at=time.time() + expires_in,
            consent_expires_at=str(body.get("consent_expires_at") or ""),
            renewal_link=str(body.get("renewal_link") or ""),
        )
        self._tokens[person] = issued
        return issued


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _is_address(person: str) -> bool:
    """Whether `person` is an address a person assertion can name: one `@` between two
    non-empty parts, and no space."""
    local, at, domain = person.partition("@")
    return (
        bool(at and local and domain) and "@" not in domain and not any(c.isspace() for c in person)
    )


def _required(r: httpx.Response, body: dict[str, Any]) -> bool:
    """Whether the exchange was refused because the person must approve (again)."""
    return r.status_code == 400 and body.get("reason") == DELEGATION_REQUIRED


def _link_of(body: dict[str, Any]) -> str:
    link = body.get("consent_link")
    return link if isinstance(link, str) else ""


def _json(r: httpx.Response) -> dict[str, Any]:
    try:
        body = r.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}
