"""A bot that reads as a person, with the person's consent: `agent.delegation`.

The bot asks once per person. `token_for(person)` answers a short-lived access token
that reads as that person, exchanged with the bot's key for the refresh grant the
person's approval gave it. With no grant, or one whose consent ended, and `person` an
address, it exchanges a person assertion instead, which an org admin's group consent
answers for a member of the group with no approval. When neither holds it raises
`DelegationRequired` with the consent link to show that person alone. The approval
sends the bot's return URL a `code`, which `redeem(code, person=...)` turns into the
grant.

A consent that names audiences (`consent_link(person, audiences=[...])`) binds every
token to one of them: `token_for(person, audience=...)` picks it, and every read with
that token answers only what the audience may also read. A consent with none binds
nothing, and each request names its audience instead.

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
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

import httpx

from loom.errors import DELEGATION_REQUIRED, AuthInvalid, DelegationRequired, NotAppliedError
from loom.machine import ASSERTION_TYPE, TOKEN_EXCHANGE, MachineLogin, _body, _sent

if TYPE_CHECKING:
    from loom.agent import Agent
    from loom.ops import DelegationConsentLinkBody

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
    #: The audience every read with the token answers for, as the server bound it; ""
    #: for a token of a consent that binds none.
    aud_principal: str = ""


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
        # One cached token per person and audience.
        self._tokens: dict[tuple[str, str], DelegatedToken] = {}
        self._warned = False

    async def token_for(
        self,
        person: str,
        *,
        audience: str | None = None,
        client_state: str = "",
        refused: str = "",
    ) -> DelegatedToken:
        """A token that reads as `person`, the address the bot knows them by.

        `audience`: one of the audiences the person's consent names, which the token is
        bound to; needed when it names several, and refused for a consent that names
        none. Answers the cached token for the person and audience while it has 30 s
        left, unless it is `refused`: the access token a call just answered 401 for. The
        person's own consent comes first; with none, and no `audience` asked, a group
        consent of an org admin that holds them, which binds no audience. Raises
        `DelegationRequired` with a consent link when the person must approve (again),
        one asking for `audience` when they have not approved yet; `client_state` rides
        through the approval to the return URL. Raises `NotAppliedError` when the server
        answers a token not bound to `audience`, as one a release behind does."""
        audience = _normal_audience(audience)
        key = (person, audience)
        cached = self._tokens.get(key)
        if cached is not None and cached.access_token == refused:
            del self._tokens[key]
        elif cached is not None and cached.expires_at - time.time() >= _REUSE_MIN_S:
            return cached
        if not self._return_url:
            raise ValueError(
                "token_for needs a return URL: pass DelegationClient(return_url=...) or set "
                "LOOM_DELEGATION_RETURN_URL"
            )
        login = self._login()
        consent_fields = {
            "consent_code_challenge": _challenge(self._verifier(person)),
            "consent_return_url": self._return_url,
            "consent_client_state": client_state,
        }
        what = f"bot {login.profile!r}: token for {person}"
        grant = self._store.get(f"grant:{person}")
        if grant:
            bind = {"aud_principal": audience} if audience else {}
            r = await self._exchange(login, grant, REFRESH_TOKEN_TYPE, consent_fields | bind)
            body = _json(r)
            if not _required(r, body):
                return self._issued(key, _body(r, what))
            self._store.drop(f"grant:{person}")
            for held in [k for k in self._tokens if k[0] == person]:
                del self._tokens[held]
            if audience or not _is_address(person):
                # The refusal carries no link when the lapsed consent's audiences make it too
                # long for a sign-in: ask for the one audience this token needs.
                link = _link_of(body)
                if not link and audience:
                    link = await self.consent_link(
                        person, audiences=[audience], client_state=client_state
                    )
                raise DelegationRequired(
                    f"{person}'s consent to this bot no longer holds: show them consent_link",
                    consent_link=link,
                )
        # A group consent binds no audience: it answers only a token asked for none.
        if not audience and _is_address(person):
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
                return self._issued(key, _body(r, what))
        raise DelegationRequired(
            f"{person} has not approved this bot: show them consent_link",
            consent_link=await self.consent_link(
                person, audiences=[audience] if audience else [], client_state=client_state
            ),
        )

    async def consent_link(
        self, person: str, *, audiences: Sequence[str] = (), client_state: str = ""
    ) -> str:
        """The page that asks `person` to approve this bot, to show them alone.

        `audiences`: who the bot's answers for them may reach besides them (`group:<id>`,
        `everyone` or `public`); every token is then bound to one of them, and a server
        that does not sign them raises `NotAppliedError`. Default none: tokens read as the
        person, and each request may name an audience. `client_state` rides through the
        approval to the return URL."""
        if not self._return_url:
            raise ValueError(
                "consent_link needs a return URL: pass DelegationClient(return_url=...) or set "
                "LOOM_DELEGATION_RETURN_URL"
            )
        if isinstance(self._store, MemoryGrantStore) and not self._warned:
            self._warned = True
            logger.warning(_IN_MEMORY)
        body: DelegationConsentLinkBody = {
            "platform_user_hint": person,
            "return_url": self._return_url,
            "client_state": client_state,
            "code_challenge": _challenge(self._verifier(person)),
        }
        if audiences:
            body["audiences"] = list(audiences)
        out = await self._agent.client.delegation.consent_link(body)
        return str(out["url"])

    async def redeem(self, code: str, *, person: str, audience: str | None = None) -> None:
        """Turn the `code` an approval sent the return URL into `person`'s grant, with the
        verifier of the link that person approved. `audience`: the one to bind the first
        token to, needed when the consent names several; `NotAppliedError` when the server
        does not bind it."""
        audience = _normal_audience(audience)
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
            **({"aud_principal": audience} if audience else {}),
        }
        r = await self._post(login, form)
        self._issued((person, audience), _body(r, f"bot {login.profile!r}: code for {person}"))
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

    def _issued(self, key: tuple[str, str], body: dict[str, Any]) -> DelegatedToken:
        """Store a (re-signed) grant the answer carries and cache its access token under
        `key`, the person and the audience asked (`_normal_audience`). NotAppliedError,
        caching nothing, when an audience was asked and the token is not bound to it: a
        server a release behind ignores `aud_principal` and mints a token that reads as the
        person for any audience."""
        person, audience = key
        token, expires_in = body.get("access_token"), body.get("expires_in")
        if not isinstance(token, str) or not token:
            raise AuthInvalid("the token endpoint answered no access_token")
        if isinstance(expires_in, bool) or not isinstance(expires_in, int | float):
            raise AuthInvalid("the token endpoint answered no expires_in")
        grant = body.get("refresh_token")
        if isinstance(grant, str) and grant:
            self._store.put(f"grant:{person}", grant)
        bound = str(body.get("aud_principal") or "")
        if audience and bound != audience:
            raise NotAppliedError(
                f"oauth/token: this server does not support aud_principal; it answered a "
                f"token bound to {bound or 'no audience'}, not {audience}",
                ("aud_principal",),
            )
        issued = DelegatedToken(
            access_token=token,
            expires_at=time.time() + expires_in,
            consent_expires_at=str(body.get("consent_expires_at") or ""),
            renewal_link=str(body.get("renewal_link") or ""),
            aud_principal=bound,
        )
        self._tokens[key] = issued
        return issued


def _normal_audience(audience: str | None) -> str:
    """`audience` in the spelling the server parses and binds, stripped and lower-cased, so
    each spelling of one audience shares its cached token; '' for none."""
    return (audience or "").strip().lower()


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
