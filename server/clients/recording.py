"""Zoom transcripts for a `recording` source, and a recording's audio or video streamed to
a transcriber, never stored.

The credential is a server-to-server app's JSON (account_id, client_id and
client_secret), exchanged with the account-credentials grant. Ended meeting
instances are listed by meeting id, or a store user's recordings, trashed recordings and
meeting summaries by dated window (a page chain whose tokens live only in the call), the
account's active users are listed in pages, each instance's TRANSCRIPT WebVTT files are
downloaded, or its meeting transcript when it has no cloud transcript, and its past
participants are read when the token holds a participants scope. A meeting's summary is
read as the store's Markdown. Every source on one store account and app shares one
upstream budget (`credential_key`), and every source on one store account is one tenant
(`tenant_key`).

Tokens must report read-only scopes. API hosts are fixed, and downloads, a streamed
recording's redirects included, go only to the store's HTTPS hosts. A recording's share
link is kept as its path on a store host, never its query or fragment, where the passcode
travels. A trace span of a user's request or of a participants page records its URL with
the person and the page token left out. Errors are shared with server.clients._vendor.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from server.clients._http import get_client
from server.clients._vendor import (
    CappedStream,
    CredentialRefused,
    NotFound,
    RateLimited,
    Redirected,
    TooLarge,
    VendorError,
    bearer_get,
    body_code,
    exchange_token,
    get_capped,
    stream_capped,
)
from server.core.datetimes import parse_iso_aware
from server.core.log_every import LogEvery

log = logging.getLogger(__name__)

_ZOOM_TOKEN_URL = "https://zoom.us/oauth/token"
_ZOOM_URL = "https://api.zoom.us/v2"
# The upstream a source of this kind reads, as an evidence pack's governance file names it.
ORIGIN = _ZOOM_URL
# The URLs the trace spans of a user's and a meeting's paged requests record
# (`bearer_get`'s `span_url`): a user's path names a person as configured, and a next
# page's query carries its page token.
_USERS_URL = f"{_ZOOM_URL}/users"
_USER_SPAN = f"{_USERS_URL}/{{user}}"
_RECORDINGS_SPAN = f"{_USER_SPAN}/recordings"
_SUMMARIES_SPAN = f"{_USER_SPAN}/meeting_summaries"
_PARTICIPANTS_SPAN = f"{_ZOOM_URL}/past_meetings/{{uuid}}/participants"
# A meeting instance's uuid (base64 with `+`, `/` and `=`).
_UUID_RE = re.compile(r"[A-Za-z0-9+/=_-]{1,128}")
# Scopes that read past-meeting participants, granular and classic.
PARTICIPANT_SCOPES = frozenset(
    {
        "meeting:read:list_past_participants:admin",
        "meeting:read:list_past_participants",
        "meeting:read:admin",
        "meeting:read",
    }
)
# The participants scope docs and messages name.
PARTICIPANTS_SCOPE_NAMED = "meeting:read:list_past_participants:admin"
# Scopes that read a meeting transcript made without a cloud recording, a meeting's
# summary, and a user's list of summaries: each the admin scope first, the one a missing
# scope is named by.
MEETING_TRANSCRIPT_SCOPES = (
    "cloud_recording:read:meeting_transcript:admin",
    "cloud_recording:read:meeting_transcript",
)
SUMMARY_SCOPES = ("meeting:read:summary:admin", "meeting:read:summary")
SUMMARY_LIST_SCOPES = ("meeting:read:list_summaries:admin", "meeting:read:list_summaries")
# Scopes that list the account's users, which an account scope reads first: the granular
# scope first, the one a missing scope is named by.
USER_LIST_SCOPES = ("user:read:list_users:admin", "user:read:admin")
MAX_PARTICIPANTS = 1000  # not a setting: bounds the pages one instance's read takes
_PARTICIPANTS_PAGE = 300  # not a setting: the store's largest page
RECORDINGS_PAGE = 300  # not a setting: the store's largest page
SUMMARIES_PAGE = 300  # not a setting: the store's largest page
USERS_PAGE = 300  # not a setting: the store's largest page
# The recording files a transcriber takes, preferred first (the audio alone), with the
# format and media type each is sent as.
MEDIA_FILE_TYPES: Mapping[str, tuple[str, str]] = {
    "M4A": ("audio", "audio/mp4"),
    "MP4": ("video", "video/mp4"),
}
# The error code Zoom's API reference gives a 404 of "get meeting recordings" for a meeting
# with no recording: "There is no recording for this meeting."
NO_RECORDING = 3301
# A sweep can meet an answer that is no evidence for every transcript it asks about (a host
# Zoom no longer knows). Each source's are counted by status and code into lines of their
# own: the first at once, then at most one a minute, and what is still held when the
# source's store check or follow slice ends (`flush_no_evidence`).
_NO_EVIDENCE: defaultdict[str, LogEvery] = defaultdict(lambda: LogEvery(60.0))


@dataclass(frozen=True)
class ZoomToken:
    """An access token and the scopes the store granted it."""

    # Kept out of repr, so a logged or raised token never shows.
    token: str = field(repr=False)
    scopes: frozenset[str] = frozenset()


def lacking(scopes: frozenset[str], feature: tuple[str, ...]) -> str:
    """The scope a credential lacks for `feature` (one of the scope tuples above), named
    by its first; '' when it holds any of them."""
    return "" if scopes.intersection(feature) else feature[0]


def _credential(credential: str, fields: tuple[str, ...], what: str) -> dict[str, str]:
    """The string `fields` of a JSON credential; CredentialRefused when one is missing."""
    try:
        data = json.loads(credential)
    except (ValueError, RecursionError):
        raise CredentialRefused(f"the credential is not {what}") from None
    if not isinstance(data, dict):
        raise CredentialRefused(f"the credential is not {what}")
    values = {f: data.get(f) for f in fields}
    if not all(isinstance(v, str) and v for v in values.values()):
        raise CredentialRefused(f"the credential is not {what}: it needs {', '.join(fields)}")
    return {f: str(v) for f, v in values.items()}


def _read_only_zoom(scopes: list[str]) -> bool:
    """Every scope reads: `<resource>:read[:<detail>...]`."""
    return bool(scopes) and all(s.split(":")[1:2] == ["read"] for s in scopes)


async def _token(
    url: str, what: str, read_only: Callable[[list[str]], bool], **kw: Any
) -> tuple[str, frozenset[str]]:
    """The access token and its scopes."""
    answer = await exchange_token(get_client(), url, what, **kw)
    # Fail closed: a credential that can change the store, or that does not say what
    # it can do, is refused, so a stored credential never holds more than reads.
    scope = answer.get("scope")
    if not isinstance(scope, str) or not read_only(scope.split()):
        raise CredentialRefused(f"{what}: the credential grants more than read-only scopes")
    return str(answer["access_token"]), frozenset(scope.split())


async def zoom_token(credential: str) -> ZoomToken:
    """An access token from a server-to-server app's credential, with its scopes."""
    fields = _credential(
        credential, ("account_id", "client_id", "client_secret"), "a server-to-server app's JSON"
    )
    basic = base64.b64encode(f"{fields['client_id']}:{fields['client_secret']}".encode()).decode()
    token, scopes = await _token(
        _ZOOM_TOKEN_URL,
        "token exchange",
        _read_only_zoom,
        data={"grant_type": "account_credentials", "account_id": fields["account_id"]},
        headers={"Authorization": f"Basic {basic}"},
    )
    return ZoomToken(token, scopes)


def credential_key(credential: str) -> str:
    """The store account and app a credential belongs to, as a budget keys it: a digest of
    its account id and client id, never its secret, so a rotated secret keeps the key.
    CredentialRefused when the JSON does not read."""
    fields = _credential(credential, ("account_id", "client_id"), "a server-to-server app's JSON")
    joined = f"{fields['account_id']}\n{fields['client_id']}"
    return hashlib.sha256(joined.encode()).hexdigest()[:32]


def tenant_key(credential: str) -> str:
    """The store account a credential belongs to, as a duplicate registration is told: a
    digest of its account id alone, so every app of one account is one tenant, never its
    client id or secret. CredentialRefused when the JSON does not read."""
    fields = _credential(credential, ("account_id",), "a server-to-server app's JSON")
    return hashlib.sha256(fields["account_id"].encode()).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class RecordingUser:
    """A store user, as a lookup answers it."""

    id: str
    email: str  # lower-cased; never logged
    status: str


class PageTokenExpired(Exception):
    """The store refused a request that carried a page token (400 on a next-page
    request): the window's chain is walked again from its first page."""


class UserGone(Exception):
    """A 404 on a user's first listing page: the store no longer knows the user, removed
    from the account or never known by the id or email configured."""


@dataclass(frozen=True, slots=True)
class UserListing:
    """The account's active users, as far as a listing read them."""

    users: list[RecordingUser]
    # The first page's `total_records` when the store answers a whole number; else None.
    total: int | None
    # No page was left unread.
    complete: bool


@dataclass(frozen=True, slots=True)
class Listing:
    """A user's recordings of one window, the whole page chain."""

    meetings: list[dict[str, Any]]
    # The page bound was reached before the chain ended.
    cut: bool


async def get_user(token: str, user: str) -> RecordingUser | None:
    """A store user by id or email; None when the store does not know it."""
    try:
        data = await bearer_get(
            get_client(),
            f"{_USERS_URL}/{quote(user, safe='')}",
            token,
            "user",
            span_url=_USER_SPAN,
        )
    except NotFound:
        return None
    return _user(data)


def _user(data: dict[str, Any]) -> RecordingUser:
    return RecordingUser(
        str(data.get("id") or ""),
        str(data.get("email") or "").lower(),
        str(data.get("status") or ""),
    )


async def list_users(
    token: str,
    *,
    max_users: int,
    count_only: bool = False,
    before_page: Callable[[], Awaitable[None]] | None = None,
) -> UserListing:
    """The account's active users, USERS_PAGE a page, with the first page's total. Reads
    the first page alone when its total is `max_users` or more, or with `count_only` when
    the store answers a total; else follows the chain until it ends, a page names no one,
    or `max_users` users were read. `before_page`, when given, is awaited before each
    page's request: a caller's pacing, whose exception ends the listing. PageTokenExpired
    for a 400 on a request that carried a page token; every other answer raises as the
    vendor client does. The tokens live only in this call."""
    params: dict[str, Any] = {"status": "active", "page_size": USERS_PAGE}
    users: list[RecordingUser] = []
    total: int | None = None
    # Each page read either ends the listing or names someone, so at most `max_users` pages.
    while True:
        paged = "next_page_token" in params
        if before_page is not None:
            await before_page()
        try:
            data = await bearer_get(
                get_client(), _USERS_URL, token, "users", params=params, span_url=_USERS_URL
            )
        except VendorError as e:
            if paged and e.status == 400:
                raise PageTokenExpired() from None
            raise
        rows = [_user(u) for u in data.get("users") or [] if isinstance(u, dict)]
        users += rows
        if not paged:
            raw = data.get("total_records")
            total = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else None
        page = str(data.get("next_page_token") or "")
        if not page:
            return UserListing(users, total, complete=True)
        if (
            not rows
            or len(users) >= max_users
            or (total is not None and (count_only or total >= max_users))
        ):
            return UserListing(users, total, complete=False)
        params["next_page_token"] = page


@dataclass(frozen=True, slots=True)
class ListedSummary:
    """A meeting summary as a user's listing names it."""

    meeting_uuid: str
    meeting_id: str
    topic: str = field(repr=False)  # never logged
    start: str  # the meeting's start, as the store wrote it
    modified_at: datetime | None  # when the summary last changed


@dataclass(frozen=True, slots=True)
class SummaryListing:
    """A user's meeting summaries of one window, the whole page chain."""

    summaries: list[ListedSummary]
    # The page bound was reached before the chain ended.
    cut: bool


async def _user_pages(
    token: str,
    user: str,
    resource: str,
    *,
    key: str,
    start: date,
    end: date,
    max_pages: int,
    page_size: int,
    span_url: str,
    extra: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """A user's rows of `resource`, each page's list under `key`, for the days `start`
    to `end` (and the query fields `extra`), page after page until the chain ends or
    `max_pages` were read, and whether the bound cut it. PageTokenExpired for a 400 on a
    request that carried a page token, UserGone for a 404 on the first page; every other
    answer raises as the vendor client does. The tokens live only in this call."""
    url = f"{_ZOOM_URL}/users/{quote(user, safe='')}/{resource}"
    params: dict[str, Any] = {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "page_size": page_size,
        **(extra or {}),
    }
    rows: list[dict[str, Any]] = []
    for _ in range(max_pages):
        paged = "next_page_token" in params
        try:
            data = await bearer_get(
                get_client(), url, token, resource, params=params, span_url=span_url
            )
        except NotFound:
            if paged:
                raise
            raise UserGone() from None
        except VendorError as e:
            if paged and e.status == 400:
                raise PageTokenExpired() from None
            raise
        rows += [m for m in data.get(key) or [] if isinstance(m, dict)]
        page = str(data.get("next_page_token") or "")
        if not page:
            return rows, False
        params["next_page_token"] = page
    return rows, True


def recordings_pages(meetings: int) -> int:
    """The pages of a dated recordings listing (`user_recordings`) that hold `meetings`,
    and one more, which tells whether the listing goes on past them."""
    return -(-meetings // RECORDINGS_PAGE) + 1


async def user_recordings(
    token: str, user: str, *, start: date, end: date, max_pages: int, trash: bool = False
) -> Listing:
    """A user's recordings of the days `start` to `end` (`_user_pages`); with `trash`,
    the meetings whose recordings the user's trash holds instead."""
    meetings, cut = await _user_pages(
        token,
        user,
        "recordings",
        key="meetings",
        start=start,
        end=end,
        max_pages=max_pages,
        page_size=RECORDINGS_PAGE,
        span_url=_RECORDINGS_SPAN,
        extra={"trash": "true", "trash_type": "meeting_recordings"} if trash else None,
    )
    return Listing(meetings, cut)


async def user_summaries(
    token: str, user: str, *, start: date, end: date, max_pages: int
) -> SummaryListing:
    """A user's meeting summaries of the meetings of the days `start` to `end`
    (`_user_pages`); a row without a valid meeting uuid is left out."""
    rows, cut = await _user_pages(
        token,
        user,
        "meeting_summaries",
        key="summaries",
        start=start,
        end=end,
        max_pages=max_pages,
        page_size=SUMMARIES_PAGE,
        span_url=_SUMMARIES_SPAN,
    )
    listed = [
        ListedSummary(
            str(r.get("meeting_uuid") or ""),
            str(r.get("meeting_id") or ""),
            str(r.get("meeting_topic") or ""),
            str(r.get("meeting_start_time") or ""),
            parse_iso_aware(r.get("summary_last_modified_time")),
        )
        for r in rows
    ]
    return SummaryListing([s for s in listed if valid_uuid(s.meeting_uuid)], cut)


async def zoom_instances(token: str, meeting_id: str) -> list[dict[str, Any]]:
    """A meeting's ended instances (`uuid`, `start_time`); NotFound when the account
    has no such meeting. `meeting_id` was checked by the caller (`parse_config`,
    `sources.meeting_id_of`)."""
    data = await bearer_get(
        get_client(),
        f"{_ZOOM_URL}/past_meetings/{meeting_id}/instances",
        token,
        f"meeting {meeting_id}",
    )
    return [m for m in data.get("meetings") or [] if isinstance(m, dict)]


def valid_uuid(uuid: str) -> bool:
    return bool(_UUID_RE.fullmatch(uuid))


def uuid_path(uuid: str) -> str:
    """An instance's uuid as a path segment: encoded twice when it starts with `/` or
    holds `//`, as the store asks, once otherwise."""
    if not valid_uuid(uuid):
        raise ValueError("not a meeting instance uuid")
    once = quote(uuid, safe="")
    return quote(once, safe="") if uuid.startswith("/") or "//" in uuid else once


async def _recording(token: str, uuid: str) -> dict[str, Any]:
    """The store's "get meeting recordings" answer about one meeting instance."""
    return await bearer_get(
        get_client(), f"{_ZOOM_URL}/meetings/{uuid_path(uuid)}/recordings", token, "recording"
    )


async def zoom_recording(token: str, uuid: str) -> dict[str, Any] | None:
    """One meeting instance's recording (`share_url`, `recording_files`), or None
    when the instance was not recorded."""
    try:
        return await _recording(token, uuid)
    except NotFound:
        return None


def recording_answer(
    status: int, code: int | None, found: Mapping[str, Any] | None, *, media: bool = False
) -> str:
    """How Loom reads the store's answer to "get meeting recordings" (`status`, the body's
    integer `code`, a success's recording `found`) for a copy read from the recording's
    transcript, or with `media` from its audio or video too, by the store's API reference:

    - `present`: a success listing a completed file of those types with no `deleted_time`.
    - `deleted`: a success whose files of those types, or every file when it lists none of
      them, all carry a `deleted_time`, "the time when the recording was deleted".
    - `no_transcript`: any other success that names no code.
    - `not_found`: a 404 with code 3301, "There is no recording for this meeting".
    - `unknown`: any other answer. A 404 with code 1001 or a 400 with code 1010 says the
      user is not the account's, and a success with code 200 says "You do not have the
      right permissions": nothing of the recording. An answer the reference does not list
      says nothing either.
    """
    if status == 404 and code == NO_RECORDING:
        return "not_found"
    if found is None or code is not None or not 200 <= status < 300:
        return "unknown"
    wanted = {"TRANSCRIPT", *MEDIA_FILE_TYPES} if media else {"TRANSCRIPT"}
    files = [f for f in found.get("recording_files") or [] if isinstance(f, dict)]
    held = [f for f in files if f.get("file_type") in wanted]
    if any(not f.get("deleted_time") and f.get("status", "completed") == "completed" for f in held):
        return "present"
    marked = held or files
    if marked and all(f.get("deleted_time") for f in marked):
        return "deleted"
    return "no_transcript"


async def recording_state(token: str, uuid: str, *, source: str, media: bool = False) -> str:
    """`recording_answer` of the store's answer about one instance's recording; an answer
    it reads as `unknown` is counted for the log under `source`, the asking source's key. A
    rate limit, a refused credential (401, 403), a server error and no answer raise
    (RateLimited, CredentialRefused, VendorError)."""
    found: dict[str, Any] | None
    try:
        found = await _recording(token, uuid)
    except (RateLimited, CredentialRefused):
        raise
    except VendorError as e:
        if not e.refused:
            raise
        status, code, found = e.status, e.error_code, None
    else:
        status, code = 200, body_code(found)
    answer = recording_answer(status, code, found, media=media)
    if answer == "unknown":
        _log_no_evidence(source, _NO_EVIDENCE[source].count(f"status {status} code {code}"))
    return answer


def flush_no_evidence(source: str) -> None:
    """Log the answers about `source`'s recordings that were no evidence since its last
    line, as its store check or follow slice ends: none is held past the slice."""
    if (held := _NO_EVIDENCE.pop(source, None)) is not None:
        _log_no_evidence(source, held.flush())


def _log_no_evidence(source: str, since: Counter[str] | None) -> None:
    if since:
        log.warning(
            "zoom recording: %s: answers that are no evidence since the last line: %s",
            source,
            ", ".join(f"{kind} x{n}" for kind, n in since.items()),
        )


async def zoom_participants(token: str, uuid: str) -> list[dict[str, Any]]:
    """An ended instance's participants (`name`, `user_email`, `id`), page by page up to
    MAX_PARTICIPANTS; NotFound for an instance past the store's report window or a plan
    without the report. ValueError for an invalid uuid, before any request. A page that
    names no one ends the read, and so does the page bound, whatever the next-page token
    says."""
    url = f"{_ZOOM_URL}/past_meetings/{uuid_path(uuid)}/participants"
    found: list[dict[str, Any]] = []
    params: dict[str, Any] = {"page_size": _PARTICIPANTS_PAGE}
    # The full pages MAX_PARTICIPANTS takes, and one more for a page the store cut short.
    for _ in range(-(-MAX_PARTICIPANTS // _PARTICIPANTS_PAGE) + 1):
        data = await bearer_get(
            get_client(), url, token, "participants", params=params, span_url=_PARTICIPANTS_SPAN
        )
        rows = [p for p in data.get("participants") or [] if isinstance(p, dict)]
        found += rows
        page = str(data.get("next_page_token") or "")
        if not rows or not page or len(found) >= MAX_PARTICIPANTS:
            break
        params["next_page_token"] = page
    return found[:MAX_PARTICIPANTS]


@dataclass(frozen=True, slots=True)
class Ready:
    """A meeting transcript to download: its link, when the store made it, and the
    meeting's topic."""

    url: str
    completed_at: datetime | None
    topic: str = field(default="", repr=False)  # never logged


@dataclass(frozen=True, slots=True)
class NotReady:
    """The store is still making the meeting transcript."""


@dataclass(frozen=True, slots=True)
class NoData:
    """The store holds no meeting transcript and will make none: the meeting had no
    transcription, the store does not make one for it, or it does not know the meeting."""

    reason: Literal["no_transcript_data", "unsupported", "not_found"]


@dataclass(frozen=True, slots=True)
class Gone:
    """The meeting transcript was deleted or is in the trash."""


MeetingTranscript = Ready | NotReady | NoData | Gone
# The store's reasons a meeting transcript cannot be downloaded, other than not ready.
_NO_DATA: dict[str, Literal["no_transcript_data", "unsupported"]] = {
    "NO_TRANSCRIPT_DATA": "no_transcript_data",
    "UNSUPPORTED": "unsupported",
}


async def meeting_transcript(token: str, uuid: str) -> MeetingTranscript:
    """A meeting instance's transcript made without a cloud recording: Ready when it can be
    downloaded (its link then read with `zoom_download`), Gone when deleted or trashed,
    NoData when the store has none and will make none (a 404 included), else NotReady.
    ValueError for an invalid uuid, before any request."""
    try:
        data = await bearer_get(
            get_client(),
            f"{_ZOOM_URL}/meetings/{uuid_path(uuid)}/transcript",
            token,
            "meeting transcript",
        )
    except NotFound:
        return NoData("not_found")
    url = str(data.get("download_url") or "")
    if data.get("can_download") is True and url:
        return Ready(
            url,
            parse_iso_aware(data.get("transcript_created_time")),
            str(data.get("meeting_topic") or ""),
        )
    reason = str(data.get("download_restriction_reason") or "")
    if reason == "DELETED_OR_TRASHED":
        return Gone()
    if reason in _NO_DATA:
        return NoData(_NO_DATA[reason])
    return NotReady()


async def meeting_transcript_state(token: str, uuid: str) -> str:
    """A meeting transcript as a store check judges it: `present` when it can be
    downloaded, `deleted` when it was deleted or is in the trash, and `unknown` for any
    other answer: a 404 or no transcript data may mean the store does not know the
    meeting, and one being made or unsupported is no deletion. Every other answer raises
    as `meeting_transcript` does."""
    match await meeting_transcript(token, uuid):
        case Ready():
            return "present"
        case Gone():
            return "deleted"
        case _:
            return "unknown"


@dataclass(frozen=True, slots=True)
class Summary:
    """A meeting's summary, as the store wrote it."""

    modified_at: datetime | None  # when it last changed
    markdown: str = field(repr=False)  # never logged


async def summary(token: str, uuid: str) -> Summary | None:
    """A meeting instance's summary; None when the store answers 404 or the summary
    holds no text. ValueError for an invalid uuid, before any request."""
    try:
        data = await bearer_get(
            get_client(),
            f"{_ZOOM_URL}/meetings/{uuid_path(uuid)}/meeting_summary",
            token,
            "meeting summary",
        )
    except NotFound:
        return None
    markdown = str(data.get("summary_content") or "")
    if not markdown.strip():
        return None
    return Summary(parse_iso_aware(data.get("summary_last_modified_time")), markdown)


def zoom_share_link(url: str) -> str:
    """A recording's share link as Loom keeps it: https on the store's host, its path
    alone (no query or fragment, so no passcode); '' for any other link."""
    if not zoom_download_allowed(url):
        return ""
    parts = urlsplit(url)
    if parts.path.strip("/") == "":
        return ""
    return f"https://{(parts.hostname or '').lower()}{parts.path}"


def zoom_download_allowed(url: str) -> bool:
    """Whether a transcript's download link is on the store's own https hosts, the
    only place its token may go."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == "zoom.us" or host.endswith(".zoom.us"))


async def zoom_download(token: str, url: str, *, max_bytes: int) -> str:
    """A transcript file's text, read up to `max_bytes`; TooLarge past it. A link that
    answers a redirect to another of the store's hosts is read there once, without the
    token; a redirect off the store's hosts, and a second one to another address, is
    the VendorError."""
    if not zoom_download_allowed(url):
        raise ValueError("not a download link of the store")
    what = "transcript download"
    try:
        body = await get_capped(get_client(), url, token, what, max_bytes=max_bytes)
    except Redirected as moved:
        if not zoom_download_allowed(moved.location):
            raise
        body = await get_capped(get_client(), moved.location, None, what, max_bytes=max_bytes)
    return body.decode("utf-8", errors="replace")


@asynccontextmanager
async def stream_file(token: str, url: str, *, max_bytes: int) -> AsyncIterator[CappedStream]:
    """A recording file's bytes as chunks, never held whole (`stream_capped`), from its
    fresh download link: TooLarge past `max_bytes`. Every hop stays on the store's https
    hosts (`zoom_download_allowed`); a link off them is a ValueError, with no request."""
    if not zoom_download_allowed(url):
        raise ValueError("not a download link of the store")
    async with stream_capped(
        get_client(),
        url,
        token,
        "recording download",
        max_bytes=max_bytes,
        allowed=zoom_download_allowed,
    ) as body:
        yield body


__all__ = [
    "MAX_PARTICIPANTS",
    "MEDIA_FILE_TYPES",
    "MEETING_TRANSCRIPT_SCOPES",
    "NO_RECORDING",
    "ORIGIN",
    "PARTICIPANTS_SCOPE_NAMED",
    "PARTICIPANT_SCOPES",
    "RECORDINGS_PAGE",
    "SUMMARIES_PAGE",
    "SUMMARY_LIST_SCOPES",
    "SUMMARY_SCOPES",
    "USERS_PAGE",
    "USER_LIST_SCOPES",
    "CredentialRefused",
    "Gone",
    "ListedSummary",
    "Listing",
    "MeetingTranscript",
    "NoData",
    "NotFound",
    "NotReady",
    "PageTokenExpired",
    "RateLimited",
    "Ready",
    "RecordingUser",
    "Summary",
    "SummaryListing",
    "TooLarge",
    "UserGone",
    "UserListing",
    "VendorError",
    "ZoomToken",
    "body_code",
    "credential_key",
    "flush_no_evidence",
    "get_user",
    "lacking",
    "list_users",
    "meeting_transcript",
    "meeting_transcript_state",
    "recording_answer",
    "recording_state",
    "recordings_pages",
    "stream_file",
    "summary",
    "user_recordings",
    "user_summaries",
    "uuid_path",
    "valid_uuid",
    "zoom_download",
    "zoom_download_allowed",
    "zoom_instances",
    "zoom_participants",
    "zoom_recording",
    "zoom_share_link",
    "zoom_token",
]
