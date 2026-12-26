"""The one place the adapter calls the platform's Web API, and the methods it may call.

`METHODS` lists every method the adapter calls with the token it takes and the bot
scopes it needs; `scopes.scope_problems` holds the list, the code that calls them and
the app manifest to one another.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, Literal

import httpx

from loom_chat_app.adapters import base


@dataclass(frozen=True)
class Method:
    token: Literal["bot", "app"]
    scopes: frozenset[str]  # the bot scopes it needs in the conversations the app serves
    verb: Literal["GET", "POST_JSON", "POST_FORM"] = "POST_FORM"
    # Whether a rate-limited call waits the platform out here. One that does not raises
    # `PlatformRateLimited` at once: its caller drops the call or retries on its own.
    waits: bool = True


_CONVERSATIONS_READ: Final = frozenset({"channels:read", "groups:read", "im:read", "mpim:read"})
_USERS_READ: Final = frozenset({"users:read", "users:read.email"})
_HISTORY: Final = frozenset({"channels:history", "groups:history", "im:history"})

# The signals' calls, the marks, the session status and the progress message's update
# and delete, never wait: the core decides how long a signal may wait, and a clear left
# undone is retried later. The progress message's post is one too (`WebApi.call_now`).
METHODS: Final[Mapping[str, Method]] = MappingProxyType(
    {
        "agents.sessions.setStatus": Method(
            "bot", frozenset({"chat:write"}), "POST_JSON", waits=False
        ),
        "apps.connections.open": Method("app", frozenset()),
        # The suggested prompts of a new conversation in the agent view.
        "assistant.threads.setSuggestedPrompts": Method(
            "bot", frozenset({"assistant:write"}), "POST_JSON"
        ),
        "auth.test": Method("bot", frozenset()),
        "chat.delete": Method("bot", frozenset({"chat:write"}), waits=False),
        "chat.postEphemeral": Method("bot", frozenset({"chat:write"}), "POST_JSON"),
        "chat.postMessage": Method("bot", frozenset({"chat:write"}), "POST_JSON"),
        "chat.update": Method("bot", frozenset({"chat:write"}), "POST_JSON", waits=False),
        # The newest messages at the top of a direct conversation, and how many were
        # posted at the top of any conversation since a question.
        "conversations.history": Method("bot", _HISTORY, "GET"),
        "conversations.info": Method("bot", _CONVERSATIONS_READ, "GET"),
        "conversations.members": Method("bot", _CONVERSATIONS_READ, "GET"),
        "conversations.replies": Method("bot", _HISTORY, "GET"),
        "reactions.add": Method("bot", frozenset({"reactions:write"}), waits=False),
        "reactions.remove": Method("bot", frozenset({"reactions:write"}), waits=False),
        "users.info": Method("bot", _USERS_READ, "GET"),
        "users.list": Method("bot", _USERS_READ, "GET"),
        # A person's Home tab.
        "views.publish": Method("bot", frozenset(), "POST_JSON"),
    }
)

# Platform errors the same call can get past later.
_TRANSIENT: Final = frozenset(
    {"ratelimited", "unreachable", "internal_error", "fatal_error", "service_unavailable"}
)


class PlatformError(base.PlatformError):
    """A call failed. `code` is the platform's error code, such as `channel_not_found`,
    or `unreachable`; never text from the response."""

    def __init__(self, error: str, *, status: int = 200) -> None:
        super().__init__(error, retryable=error in _TRANSIENT or status >= 500)


class WebApi:
    BASE: Final = "https://slack.com/api/"
    # A rate-limited call waits the platform's Retry-After, at most this long, this
    # many times, then fails as `ratelimited`.
    RATE_WAIT_MAX_S: Final = 30.0
    RATE_RETRIES: Final = 3

    def __init__(self, bot_token: str, app_token: str, *, client: httpx.AsyncClient) -> None:
        self._tokens = {"bot": bot_token, "app": app_token}
        self._client = client

    async def call(self, method: str, **args: Any) -> dict[str, Any]:
        """The method's answer, once it is `ok`. A method missing from `METHODS` is a
        programming error (`KeyError`); every failure of the call is `PlatformError`."""
        return (await self._answer(method, args))[0]

    async def call_now(self, method: str, **args: Any) -> dict[str, Any]:
        """`call`, raising `PlatformRateLimited` at once on a rate limit whatever the
        method: a signal's call of a method whose other calls wait."""
        return (await self._answer(method, args, waits=False))[0]

    async def granted_scopes(self) -> frozenset[str]:
        """The bot token's scopes, as `auth.test` names them in its `x-oauth-scopes`
        header; `invalid_response` when the header is absent."""
        _, headers = await self._answer("auth.test", {})
        listed = headers.get("x-oauth-scopes")
        if listed is None:
            raise PlatformError("invalid_response")
        return frozenset(s.strip() for s in listed.split(",") if s.strip())

    async def _answer(
        self, method: str, args: Mapping[str, Any], *, waits: bool = True
    ) -> tuple[dict[str, Any], httpx.Headers]:
        spec = METHODS[method]
        headers = {"Authorization": f"Bearer {self._tokens[spec.token]}"}
        for retry in range(self.RATE_RETRIES + 1):
            try:
                resp = await self._send(spec, self.BASE + method, args, headers)
            except httpx.HTTPError:
                raise PlatformError("unreachable") from None
            if resp.status_code != 429:
                break
            wait = _seconds(resp.headers.get("Retry-After"))
            if not (spec.waits and waits):
                raise base.PlatformRateLimited(wait)
            if retry == self.RATE_RETRIES:
                raise PlatformError("ratelimited", status=429)
            await asyncio.sleep(min(wait, self.RATE_WAIT_MAX_S))
        if resp.status_code >= 500:
            raise PlatformError(f"http_{resp.status_code}", status=resp.status_code)
        try:
            body = resp.json()
        except ValueError:
            raise PlatformError("invalid_response", status=resp.status_code) from None
        if not isinstance(body, dict) or body.get("ok") is not True:
            error = body.get("error") if isinstance(body, dict) else None
            raise PlatformError(str(error or "invalid_response"), status=resp.status_code)
        return body, resp.headers

    async def _send(
        self, spec: Method, url: str, args: Mapping[str, Any], headers: Mapping[str, str]
    ) -> httpx.Response:
        if spec.verb == "GET":
            return await self._client.get(url, params=dict(args), headers=headers)
        if spec.verb == "POST_JSON":
            return await self._client.post(url, json=dict(args), headers=headers)
        return await self._client.post(url, data=dict(args), headers=headers)


def _seconds(retry_after: str | None) -> float:
    """A Retry-After in seconds; 1 when it is missing or unreadable."""
    try:
        return max(float(retry_after or 1), 0.0)
    except ValueError:
        return 1.0
