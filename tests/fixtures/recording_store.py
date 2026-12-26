"""A meeting store with users and their cloud recordings, answered over an httpx mock
transport: the account token, user lookups, the active users listing, dated recording
listings in pages chained by page tokens, transcript downloads and participant pages.
Every user, topic and transcript here is invented.

    store = RecordingStore(page_size=2)
    store.add_user("u-ada", "ada@example.com")
    store.add_meeting("ada@example.com", store.meeting("m-1", "2026-11-03T14:00:00Z"))
    client = httpx.AsyncClient(transport=httpx.MockTransport(store.answer))

A meeting may have no cloud transcript file (`meeting(..., transcript=False)`): its
meeting transcript is the store's answer in `meeting_transcripts`, by uuid (a 404 when
none is named). `add_summary` gives a meeting the store's summary, listed by the dated
summaries listing of the user it is added for and read by uuid. `trash_meeting` moves a
user's meeting to their trash, which the recordings listing answers with `trash=true`.

A test makes the store refuse: `gone` users answer 404 on their listing, `expire` counts
the page tokens a user's listing refuses with 400, `rate_limited` names the (user,
first day) listings that answer 429 with `Retry-After`, `failing` the users whose every
listing answers 503, `broken` the meetings whose transcript download answers 500,
`participants_status` the status each named meeting's participants report answers, and
`token_status` the token exchange's. `participants` are every meeting's, paged as
listings are. The users listing answers `total_records` unless `answers_total` is off.
`listings` reads the request log back as (user, from, to, page token) tuples,
`trash_listings` those of the trash, and `user_listings` as the page token of each users
listing request."""

from __future__ import annotations

import asyncio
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
    "cloud_recording:read:list_recording_files:admin user:read:user:admin "
    "user:read:list_users:admin"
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
    # A user's meetings, by the name a config gives it; and those in their trash.
    meetings: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    trash: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    gone: set[str] = field(default_factory=set)
    expire: dict[str, int] = field(default_factory=dict)
    rate_limited: set[tuple[str, str]] = field(default_factory=set)
    failing: set[str] = field(default_factory=set)
    broken: set[str] = field(default_factory=set)
    participants_status: dict[str, int] = field(default_factory=dict)
    token_status: int = 200
    # A download's text by the last segment of its path; any other answers `vtt`.
    texts: dict[str, str] = field(default_factory=dict)
    # Every meeting's participants (`name`, `user_email`, `id`).
    participants: list[dict[str, str]] = field(default_factory=list)
    # The meeting transcript answer of a meeting with no cloud transcript, by uuid.
    meeting_transcripts: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The summaries listed for a user, by the name a config gives it; and each one's
    # answer, by meeting uuid.
    summary_rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    summaries: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Whether the active users listing answers how many active users there are.
    answers_total: bool = True
    # Seconds each request takes, served by `answer_slowly`.
    latency_s: float = 0.0
    # Every page token the store handed out, which no state or log may hold.
    tokens: list[str] = field(default_factory=list)
    _pages: dict[str, tuple[str, int]] = field(default_factory=dict)
    _serial: Iterator[int] = field(default_factory=itertools.count)

    # what the store holds

    def add_user(self, user_id: str, email: str, *, status: str = "active") -> None:
        record = {"id": user_id, "email": email, "status": status}
        self.users[user_id] = self.users[email] = record

    def meeting(
        self,
        uuid: str,
        start: str,
        *,
        topic: str = "",
        meeting_id: str = "85746065432",
        transcript: bool = True,
    ) -> dict[str, Any]:
        """A meeting instance as a recordings listing names it, with one completed
        transcript file that ended an hour after the start, or with its video alone."""
        ended = datetime.fromisoformat(start.replace("Z", "+00:00")).timestamp() + 3600
        end = datetime.fromtimestamp(ended, tz=UTC).isoformat()
        video = {"id": f"v-{uuid}", "file_type": "MP4", "status": "completed"}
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
            ]
            if transcript
            else [video],
        }

    def ready(self, uuid: str, created: str, *, topic: str = "") -> dict[str, Any]:
        """A meeting transcript the store made at `created`, ready to download."""
        return {
            "meeting_id": "85746065432",
            "meeting_topic": topic,
            "can_download": True,
            "download_url": f"https://files.zoom.us/rec/download/mt-{uuid}",
            "transcript_created_time": created,
        }

    def add_summary(
        self,
        user: str,
        uuid: str,
        start: str,
        markdown: str,
        *,
        modified: str = "",
        topic: str = "",
        meeting_id: str = "85746065432",
    ) -> None:
        """A meeting's summary, listed for `user` and read by `uuid`; changed at
        `modified` (default: an hour after the start)."""
        changed = modified or datetime.fromtimestamp(
            datetime.fromisoformat(start.replace("Z", "+00:00")).timestamp() + 3600, tz=UTC
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.summary_rows.setdefault(user, []).append(
            {
                "meeting_uuid": uuid,
                "meeting_id": meeting_id,
                "meeting_topic": topic or f"Planning {uuid}",
                "meeting_start_time": start,
                "start_time": start,
                "summary_last_modified_time": changed,
            }
        )
        self.summaries[uuid] = {
            "meeting_uuid": uuid,
            "summary_content": markdown,
            "summary_last_modified_time": changed,
        }

    def add_meeting(self, user: str, meeting: dict[str, Any]) -> None:
        self.meetings.setdefault(user, []).append(meeting)

    def trash_meeting(self, user: str, uuid: str) -> None:
        """Moves a user's meeting to their trash, its summary with it."""
        found = [m for m in self.meetings.get(user, []) if m["uuid"] == uuid]
        self.meetings[user] = [m for m in self.meetings.get(user, []) if m["uuid"] != uuid]
        self.trash.setdefault(user, []).extend(found)
        rows = self.summary_rows.get(user, [])
        self.summary_rows[user] = [r for r in rows if r["meeting_uuid"] != uuid]

    # what the store was asked

    def listings(self, *, trash: bool = False) -> list[tuple[str, str, str, str]]:
        """Each recordings listing request, of the trash with `trash`: (user, from, to,
        page token or '')."""
        out = []
        for r in self.requests:
            parts = r.url.path.split("/")
            if r.url.host == "api.zoom.us" and parts[-1] == "recordings" and parts[2] == "users":
                p = r.url.params
                if (p.get("trash") == "true") != trash:
                    continue
                out.append(
                    (
                        unquote(parts[3]),
                        p.get("from", ""),
                        p.get("to", ""),
                        p.get("next_page_token", ""),
                    )
                )
        return out

    def trash_listings(self) -> list[tuple[str, str, str, str]]:
        return self.listings(trash=True)

    def user_listings(self) -> list[str]:
        """Each active users listing request's page token, '' for a first page."""
        return [
            r.url.params.get("next_page_token", "")
            for r in self.requests
            if r.url.host == "api.zoom.us" and r.url.path == "/v2/users"
        ]

    def downloads(self) -> list[str]:
        return [str(r.url) for r in self.requests if r.url.host == "files.zoom.us"]

    def asked(self, last: str) -> list[str]:
        """The meeting uuids of each request whose path ends with `last` (`transcript`,
        `meeting_summary`)."""
        out = []
        for r in self.requests:
            parts = r.url.raw_path.decode().split("?")[0].split("/")
            if r.url.host == "api.zoom.us" and parts[2] == "meetings" and parts[-1] == last:
                out.append(unquote(unquote(parts[3])))
        return out

    def summary_listings(self) -> list[str]:
        """The user of each summaries listing request."""
        return [
            unquote(r.url.path.split("/")[3])
            for r in self.requests
            if r.url.host == "api.zoom.us" and r.url.path.endswith("/meeting_summaries")
        ]

    # the transport

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "zoom.us" and path.endswith("/token"):
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"reason": "refused"})
            return httpx.Response(200, json={"access_token": "account-token", "scope": self.scopes})
        if host == "files.zoom.us":
            last = path.rsplit("/", 1)[-1]
            if last in self.broken:
                return httpx.Response(500)
            return httpx.Response(200, text=self.texts.get(last, self.vtt))
        if host != "api.zoom.us":
            return httpx.Response(404)
        parts = path.removeprefix("/v2/").split("/")
        if parts == ["users"]:
            return self._users(request)
        if parts[0] == "users" and len(parts) == 2:
            found = self.users.get(unquote(parts[1]))
            return httpx.Response(200, json=found) if found else httpx.Response(404, json={})
        if parts[0] == "users" and parts[2:] == ["recordings"]:
            return self._listing(unquote(parts[1]), request)
        if parts[0] == "users" and parts[2:] == ["meeting_summaries"]:
            return self._listing(unquote(parts[1]), request, summaries=True)
        if parts[0] == "meetings" and parts[-1] in ("transcript", "meeting_summary"):
            uuid = unquote(unquote(request.url.raw_path.decode().split("/")[3]))
            held = self.meeting_transcripts if parts[-1] == "transcript" else self.summaries
            found = held.get(uuid)
            return httpx.Response(200, json=found) if found else httpx.Response(404, json={})
        if parts[0] == "past_meetings" and parts[-1] == "participants":
            return self._participants(unquote(parts[1]), request)
        return httpx.Response(404)

    async def answer_slowly(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(self.latency_s)
        return self.answer(request)

    def _users(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        token = params.get("next_page_token", "")
        if token and token not in self._pages:
            return httpx.Response(400, json={"code": 300, "message": "invalid token"})
        size = min(int(params.get("page_size", "30")), self.page_size)
        status = params.get("status", "active")
        records = {r["id"]: r for r in self.users.values()}.values()
        found = [r for r in records if r["status"] == status]
        at = self._pages[token][1] if token else 0
        more = at + size < len(found)
        body: dict[str, Any] = {
            "users": found[at : at + size],
            "page_size": size,
            "next_page_token": self._token("users", at + size) if more else "",
        }
        if self.answers_total:
            body["total_records"] = len(found)
        return httpx.Response(200, json=body)

    def _participants(self, uuid: str, request: httpx.Request) -> httpx.Response:
        if uuid in self.participants_status:
            return httpx.Response(self.participants_status[uuid], json={})
        token = request.url.params.get("next_page_token", "")
        if token and token not in self._pages:
            return httpx.Response(400, json={"code": 300, "message": "invalid token"})
        at = self._pages[token][1] if token else 0
        page = self.participants[at : at + self.page_size]
        more = at + self.page_size < len(self.participants)
        following = self._token(uuid, at + self.page_size) if more else ""
        return httpx.Response(200, json={"participants": page, "next_page_token": following})

    def _listing(
        self, user: str, request: httpx.Request, *, summaries: bool = False
    ) -> httpx.Response:
        params = request.url.params
        start, end = params.get("from", ""), params.get("to", "")
        token = params.get("next_page_token", "")
        if (user, start) in self.rate_limited:
            return httpx.Response(429, headers={"Retry-After": str(self.retry_after_s)})
        if user in self.failing:
            return httpx.Response(503, json={})
        if token:
            if self.expire.get(user, 0) > 0:
                self.expire[user] -= 1
                return httpx.Response(400, json={"code": 300, "message": "invalid token"})
            if token not in self._pages:
                return httpx.Response(400, json={"code": 300, "message": "invalid token"})
        elif user in self.gone or user not in self.users:
            return httpx.Response(404, json={"code": 1001})
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if summaries:
            held = self.summary_rows.get(user, [])
        elif params.get("trash") == "true":
            assert params.get("trash_type") == "meeting_recordings"
            held = self.trash.get(user, [])
        else:
            held = self.meetings.get(user, [])
        found = sorted(
            (m for m in held if first <= _day(m) <= last),
            key=lambda m: m["start_time"],
            reverse=True,
        )
        at = self._pages[token][1] if token else 0
        page = found[at : at + self.page_size]
        more = at + self.page_size < len(found)
        following = self._token(user, at + self.page_size) if more else ""
        key = "summaries" if summaries else "meetings"
        return httpx.Response(200, json={key: page, "next_page_token": following})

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
