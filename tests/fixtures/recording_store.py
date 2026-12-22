"""A meeting store with users and their cloud recordings, answered over an httpx mock
transport: the account token, user lookups, dated recording listings in pages chained by
page tokens, transcript downloads and participant pages. Every user, topic and transcript
here is invented.

    store = RecordingStore(page_size=2)
    store.add_user("u-ada", "ada@example.com")
    store.add_meeting("ada@example.com", store.meeting("m-1", "2026-11-03T14:00:00Z"))
    client = httpx.AsyncClient(transport=httpx.MockTransport(store.answer))

A test makes the store refuse: `gone` users answer 404 on their listing, `expire` counts
the page tokens a user's listing refuses with 400, `rate_limited` names the (user,
first day) listings that answer 429 with `Retry-After`, and `broken` the meetings whose
transcript download answers 500. `participants` are every meeting's, paged as listings
are. `listings` reads the request log back as (user, from, to, page token) tuples."""

from __future__ import annotations

import base64
import itertools
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import unquote

import httpx

SCOPES = (
    "cloud_recording:read:list_user_recordings:admin "
    "cloud_recording:read:list_recording_files:admin user:read:user:admin"
)
VTT = """WEBVTT

1
00:00:01.000 --> 00:00:04.000
Ada North: The rollout waits for the index rebuild.

2
00:00:05.000 --> 00:00:09.000
Grace West: Then the migration goes first.
"""


@dataclass
class RecordingStore:
    """Users, their meetings and the refusals a test asks for; `requests` logs each call."""

    page_size: int = 300
    scopes: str = SCOPES
    vtt: str = VTT
    retry_after_s: int = 120
    requests: list[httpx.Request] = field(default_factory=list)
    # A user's record, by every name a config may give it (its id and its email).
    users: dict[str, dict[str, str]] = field(default_factory=dict)
    # A user's meetings, by the name a config gives it.
    meetings: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    gone: set[str] = field(default_factory=set)
    expire: dict[str, int] = field(default_factory=dict)
    rate_limited: set[tuple[str, str]] = field(default_factory=set)
    broken: set[str] = field(default_factory=set)
    # Every meeting's participants (`name`, `user_email`, `id`).
    participants: list[dict[str, str]] = field(default_factory=list)
    # Every page token the store handed out, which no state or log may hold.
    tokens: list[str] = field(default_factory=list)
    _pages: dict[str, tuple[str, int]] = field(default_factory=dict)
    _serial: Iterator[int] = field(default_factory=itertools.count)

    # what the store holds

    def add_user(self, user_id: str, email: str) -> None:
        record = {"id": user_id, "email": email, "status": "active"}
        self.users[user_id] = self.users[email] = record

    def meeting(
        self, uuid: str, start: str, *, topic: str = "", meeting_id: str = "85746065432"
    ) -> dict[str, Any]:
        """A meeting instance as a recordings listing names it, with one completed
        transcript file that ended an hour after the start."""
        ended = datetime.fromisoformat(start.replace("Z", "+00:00")).timestamp() + 3600
        end = datetime.fromtimestamp(ended, tz=UTC).isoformat()
        return {
            "uuid": uuid,
            "id": meeting_id,
            "topic": topic or f"Planning {uuid}",
            "start_time": start,
            "share_url": f"https://zoom.us/rec/share/{uuid}",
            "recording_files": [
                {
                    "id": f"t-{uuid}",
                    "file_type": "TRANSCRIPT",
                    "file_extension": "VTT",
                    "status": "completed",
                    "recording_start": start,
                    "recording_end": end,
                    "download_url": f"https://files.zoom.us/rec/download/{uuid}",
                }
            ],
        }

    def add_meeting(self, user: str, meeting: dict[str, Any]) -> None:
        self.meetings.setdefault(user, []).append(meeting)

    # what the store was asked

    def listings(self) -> list[tuple[str, str, str, str]]:
        """Each recordings listing request: (user, from, to, page token or '')."""
        out = []
        for r in self.requests:
            parts = r.url.path.split("/")
            if r.url.host == "api.zoom.us" and parts[-1] == "recordings" and parts[2] == "users":
                p = r.url.params
                out.append(
                    (
                        unquote(parts[3]),
                        p.get("from", ""),
                        p.get("to", ""),
                        p.get("next_page_token", ""),
                    )
                )
        return out

    def downloads(self) -> list[str]:
        return [str(r.url) for r in self.requests if r.url.host == "files.zoom.us"]

    # the transport

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "zoom.us" and path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "account-token", "scope": self.scopes})
        if host == "files.zoom.us":
            if path.rsplit("/", 1)[-1] in self.broken:
                return httpx.Response(500)
            return httpx.Response(200, text=self.vtt)
        if host != "api.zoom.us":
            return httpx.Response(404)
        parts = path.removeprefix("/v2/").split("/")
        if parts[0] == "users" and len(parts) == 2:
            found = self.users.get(unquote(parts[1]))
            return httpx.Response(200, json=found) if found else httpx.Response(404, json={})
        if parts[0] == "users" and parts[2:] == ["recordings"]:
            return self._listing(unquote(parts[1]), request)
        if parts[0] == "past_meetings" and parts[-1] == "participants":
            return self._participants(unquote(parts[1]), request)
        return httpx.Response(404)

    def _participants(self, uuid: str, request: httpx.Request) -> httpx.Response:
        token = request.url.params.get("next_page_token", "")
        if token and token not in self._pages:
            return httpx.Response(400, json={"code": 300, "message": "invalid token"})
        at = self._pages[token][1] if token else 0
        page = self.participants[at : at + self.page_size]
        more = at + self.page_size < len(self.participants)
        following = self._token(uuid, at + self.page_size) if more else ""
        return httpx.Response(200, json={"participants": page, "next_page_token": following})

    def _listing(self, user: str, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        start, end = params.get("from", ""), params.get("to", "")
        token = params.get("next_page_token", "")
        if (user, start) in self.rate_limited:
            return httpx.Response(429, headers={"Retry-After": str(self.retry_after_s)})
        if token:
            if self.expire.get(user, 0) > 0:
                self.expire[user] -= 1
                return httpx.Response(400, json={"code": 300, "message": "invalid token"})
            if token not in self._pages:
                return httpx.Response(400, json={"code": 300, "message": "invalid token"})
        elif user in self.gone or user not in self.users:
            return httpx.Response(404, json={"code": 1001})
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        found = sorted(
            (m for m in self.meetings.get(user, []) if first <= _day(m) <= last),
            key=lambda m: m["start_time"],
            reverse=True,
        )
        at = self._pages[token][1] if token else 0
        page = found[at : at + self.page_size]
        more = at + self.page_size < len(found)
        following = self._token(user, at + self.page_size) if more else ""
        return httpx.Response(200, json={"meetings": page, "next_page_token": following})

    def _token(self, owner: str, at: int) -> str:
        """A page token for the page at `at` of a user's listing or a meeting's
        participants."""
        raw = f"page-{next(self._serial)}-{owner}".encode()
        token = base64.urlsafe_b64encode(raw).decode().rstrip("=")
        self._pages[token] = (owner, at)
        self.tokens.append(token)
        return token


def _day(meeting: dict[str, Any]) -> date:
    return datetime.fromisoformat(str(meeting["start_time"]).replace("Z", "+00:00")).date()
