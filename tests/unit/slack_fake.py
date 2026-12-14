"""A Slack Web API held in process memory, for unit tests of `server.clients.slack` and
the `slack` source: `FakeSlack.install(monkeypatch)` answers every request the client
sends through an `httpx.MockTransport`, records each one, and runs the client's pacing
and hold-back on a clock the test moves (`now`, `slept`).

A channel is public, unshared and holds the app unless `channel(...)` says otherwise; a
private one answers `missing_scope` (`groups:read`), as Slack does for a token without a
private-channel scope. `queue(method, response)` answers the next request of `method`
with `response` instead."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from server.clients import slack

TOKEN = "xoxb-test-fake-bot-token-one"
OTHER_TOKEN = "xoxb-test-fake-bot-token-two"
TEAM = "T0123ABCD"
SCOPES = "channels:history,channels:read,users:read,users:read.email"


@dataclass
class FakeSlack:
    scopes: str | None = SCOPES
    team: str = TEAM
    user: str = "loom"
    enterprise: bool = False
    # Per token, the scopes and team auth.test answers, when they differ from the above.
    tokens: dict[str, tuple[str, str]] = field(default_factory=dict)
    channels: dict[str, dict[str, Any]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    answers: dict[str, list[httpx.Response]] = field(default_factory=dict)
    # users.conversations: channels a page holds.
    page_size: int = 1000
    now: float = 1000.0
    slept: list[float] = field(default_factory=list)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeSlack:
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))
        monkeypatch.setattr(slack, "get_client", lambda: client)
        monkeypatch.setattr(slack, "_clock", lambda: self.now)
        monkeypatch.setattr(slack, "_sleep", self._sleep)
        monkeypatch.setattr(slack, "_NEXT_AT", {})
        monkeypatch.setattr(slack, "_NOT_BEFORE", {})
        return self

    async def _sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def channel(
        self,
        cid: str,
        name: str,
        *,
        member: bool = True,
        private: bool = False,
        archived: bool = False,
        external: bool = False,
    ) -> None:
        self.channels[cid] = {
            "id": cid,
            "name": name,
            "is_member": member,
            "is_private": private,
            "is_archived": archived,
            "is_ext_shared": external,
        }

    def queue(self, method: str, response: httpx.Response) -> None:
        self.answers.setdefault(method, []).append(response)

    def methods(self) -> list[str]:
        """The method of each request, in order."""
        return [r.url.path.removeprefix("/api/") for r in self.requests]

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        method = request.url.path.removeprefix("/api/")
        if self.answers.get(method):
            return self.answers[method].pop(0)
        params = request.url.params
        if method == "auth.test":
            return self._auth(request)
        if method == "conversations.info":
            return self._info(params["channel"])
        if method == "users.conversations":
            return self._app_channels(params.get("cursor", ""))
        if method == "conversations.history":
            found = self.channels.get(params["channel"])
            if found is None:
                return _refused("channel_not_found")
            if found["is_private"]:
                return _refused("missing_scope", needed="groups:history")
            return httpx.Response(200, json={"ok": True, "messages": []})
        return _refused("unknown_method")

    def _auth(self, request: httpx.Request) -> httpx.Response:
        token = request.headers["authorization"].removeprefix("Bearer ")
        scopes, team = self.tokens.get(token, (self.scopes, self.team))
        body = {
            "ok": True,
            "team_id": team,
            "url": "https://acme.slack.com/",
            "user": self.user,
            "bot_id": "B0123ABCD",
            "is_enterprise_install": self.enterprise,
        }
        headers = {"x-oauth-scopes": scopes} if scopes is not None else {}
        return httpx.Response(200, json=body, headers=headers)

    def _info(self, cid: str) -> httpx.Response:
        found = self.channels.get(cid)
        if found is None:
            return _refused("channel_not_found")
        if found["is_private"]:
            return _refused("missing_scope", needed="groups:read")
        return httpx.Response(200, json={"ok": True, "channel": found})

    def _app_channels(self, cursor: str) -> httpx.Response:
        held = [c for c in self.channels.values() if c["is_member"] and not c["is_private"]]
        start = int(cursor or 0)
        page = held[start : start + self.page_size]
        more = start + self.page_size < len(held)
        meta = {"next_cursor": str(start + self.page_size) if more else ""}
        return httpx.Response(200, json={"ok": True, "channels": page, "response_metadata": meta})


def _refused(error: str, **extra: Any) -> httpx.Response:
    return httpx.Response(200, json={"ok": False, "error": error, **extra})


def refused(error: str, **extra: Any) -> httpx.Response:
    """Slack's `ok: false` answer with `error`."""
    return _refused(error, **extra)


__all__ = ["OTHER_TOKEN", "SCOPES", "TEAM", "TOKEN", "FakeSlack", "refused"]
