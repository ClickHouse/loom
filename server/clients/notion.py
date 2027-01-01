"""Minimal client for a page store, read with an integration token.

The credential is the integration's token, sent in the `Authorization` header
only, with the API version the shapes below were written against. The host is a
constant here, and every id that goes into a request path is checked first.

Errors are the shared ones of `server.clients._vendor`: a refused token or
capability is `CredentialRefused` (a 401, or a 403 that is not a rate limit), a
page past the caller's bounds `TooLarge`. Every request draws from the upstream budget
at the store's published rate (`DOCUMENTED`) unless the source declares one.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from dataclasses import dataclass
from typing import Any, Literal

from server.clients._checked_access import CheckedAccess, Credential
from server.clients._http import get_client
from server.clients._vendor import (
    CredentialRefused,
    NotFound,
    RateLimited,
    TooLarge,
    VendorError,
    request_json,
)
from server.core.upstream_budget import Declared

_API_URL = "https://api.notion.com/v1"
# The upstream a source of this kind reads, as an evidence pack's governance file names it.
ORIGIN = _API_URL
# The API version the request and response shapes here follow.
API_VERSION = "2026-03-11"
# not a setting: the upstream's average of three requests a second per integration, one at
# a time.
DOCUMENTED = Declared(rps=1 / 0.35, burst=1)
# Results per listing page.
_PAGE_SIZE = 100  # not a setting: the most the store hands out
# A timestamp as the store reports it (RFC 3339, UTC). Kept here, not shared: it
# guards this client's own query filter, so nothing else reaches the request body.
_STAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?Z")
# An id in the store's dashed form, the form a source's config stores.
_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Block types whose children are other pages or databases, never read into a page.
_OTHER_PAGES = {"child_page", "child_database"}
# A meeting block, and the sections it points to by id (`<name>_block_id`), in order.
_MEETING = "meeting_notes"
_MEETING_SECTIONS = ("summary", "notes", "transcript")


def valid_id(value: str) -> bool:
    """Whether `value` is an id in the store's dashed form, safe in a request path."""
    return bool(_ID_RE.fullmatch(value))


def ends_turn(e: VendorError) -> bool:
    """A rate limit or a refused token: every request with the token would meet it, so it
    stops a sync turn, not one page."""
    return isinstance(e, RateLimited) or e.status == 401


def _valid_stamp(stamp: str) -> bool:
    """Whether `stamp` is a timestamp as the store reports it."""
    return bool(_STAMP_RE.fullmatch(stamp))


def valid_token(credential: Credential) -> bool:
    """Whether `credential` can be an integration token: one printable word."""
    if isinstance(credential, CheckedAccess):
        return credential.kind == "notion"
    return bool(re.fullmatch(r"[\x21-\x7e]{8,256}", credential))


async def _call(
    method: str, path: str, token: Credential, what: str, *, params: Any = None, body: Any = None
) -> dict[str, Any]:
    checked = token if isinstance(token, CheckedAccess) else None
    async with asyncio.timeout_at(checked.deadline if checked is not None else None):
        headers = {"Notion-Version": API_VERSION}
        if checked is None:
            headers["Authorization"] = f"Bearer {token}"
        return await request_json(
            get_client(),
            method,
            f"{_API_URL}{path}",
            what,
            headers=headers,
            params=params,
            json=body,
            checked=checked,
            documented=DOCUMENTED,
        )


def _checked(object_id: str) -> str:
    if not valid_id(object_id):
        raise ValueError("not an id")
    return object_id


async def page(token: Credential, page_id: str) -> dict[str, Any]:
    """A page's properties, address, last edit and trash flag."""
    return await _call("GET", f"/pages/{_checked(page_id)}", token, f"page {page_id}")


async def workspace_id(token: Credential) -> str:
    """The bot credential's workspace, for binding incoming notifications."""
    answer = await _call("GET", "/users/me", token, "push identity")
    bot = answer.get("bot")
    value = bot.get("workspace_id") if isinstance(bot, dict) else None
    if not isinstance(value, str) or not valid_id(value):
        raise VendorError("push identity unavailable")
    return value


async def block(token: Credential, block_id: str) -> dict[str, Any]:
    """A block, with its parent (a page, another block or the workspace)."""
    return await _call("GET", f"/blocks/{_checked(block_id)}", token, f"block {block_id}")


async def database(token: Credential, database_id: str) -> dict[str, Any]:
    """A database's title, trash flag and data sources."""
    return await _call(
        "GET", f"/databases/{_checked(database_id)}", token, f"database {database_id}"
    )


def data_source_ids(db: dict[str, Any]) -> list[str]:
    """The ids of a database's data sources, the tables its pages live in."""
    ids = [str(d.get("id") or "") for d in db.get("data_sources") or [] if isinstance(d, dict)]
    return [i for i in ids if valid_id(i)]


async def data_source(token: Credential, data_source_id: str) -> dict[str, Any]:
    """A data source's creation time, trash flag, its database (`parent`) and where that
    database sits (`database_parent`)."""
    return await _call(
        "GET", f"/data_sources/{_checked(data_source_id)}", token, f"data source {data_source_id}"
    )


@dataclass(frozen=True, slots=True)
class ResultPage:
    """One page of a search's or a query's results: the objects found (a page or data
    source each, a search's possibly partial), where the next page starts ('' at the end),
    and whether the store says its answer is incomplete."""

    results: list[dict[str, Any]]
    next_cursor: str
    incomplete: bool


def _result_page(data: dict[str, Any], object_type: str) -> ResultPage:
    results = [
        r
        for r in data.get("results") or []
        if isinstance(r, dict) and r.get("object") == object_type
    ]
    after = data.get("next_cursor")
    cursor = after if isinstance(after, str) and data.get("has_more") else ""
    return ResultPage(results, cursor, _incomplete(data))


async def search(
    token: Credential, *, object_type: Literal["page", "data_source"], cursor: str = ""
) -> ResultPage:
    """One page of everything of `object_type` shared with the integration, the latest
    edit first, from `cursor` ('' for the first page)."""
    body: dict[str, Any] = {
        "filter": {"property": "object", "value": object_type},
        "sort": {"timestamp": "last_edited_time", "direction": "descending"},
        "page_size": _PAGE_SIZE,
    }
    if cursor:
        body["start_cursor"] = cursor
    data = await _call("POST", "/search", token, f"search {object_type}", body=body)
    return _result_page(data, object_type)


async def users(token: Credential, *, cursor: str = "") -> ResultPage:
    """One page of the workspace's users, people and bots, from `cursor` ('' for the first
    page). A person's `person.email` is answered only to an integration that may read
    users' emails; one that may read no user information is refused."""
    params: dict[str, Any] = {"page_size": _PAGE_SIZE}
    if cursor:
        params["start_cursor"] = cursor
    data = await _call("GET", "/users", token, "users", params=params)
    return _result_page(data, "user")


def _incomplete(data: dict[str, Any]) -> bool:
    """Whether an answer says the store did not return everything it matched."""
    status = data.get("request_status")
    return isinstance(status, dict) and status.get("type") == "incomplete"


def _stamp_filter(field: str, test: str, stamp: str) -> dict[str, Any]:
    if not _valid_stamp(stamp):
        raise ValueError(f"{field} {test}: not a timestamp")
    return {"timestamp": field, field: {test: stamp}}


def _query_body(
    edited_after: str, *, created_from: str = "", created_before: str = ""
) -> dict[str, Any]:
    """A data-source query: every row, or those edited after `edited_after` and created in
    [`created_from`, `created_before`), each bound given; ordered by creation time when a
    creation bound is given, else by last edit."""
    order = "created_time" if created_from or created_before else "last_edited_time"
    body: dict[str, Any] = {
        "page_size": _PAGE_SIZE,
        "result_type": "page",
        "sorts": [{"timestamp": order, "direction": "ascending"}],
    }
    tests = [
        _stamp_filter(field, test, stamp)
        for field, test, stamp in (
            ("created_time", "on_or_after", created_from),
            ("created_time", "before", created_before),
            ("last_edited_time", "after", edited_after),
        )
        if stamp
    ]
    if len(tests) == 1:
        body["filter"] = tests[0]
    elif tests:
        body["filter"] = {"and": tests}
    return body


async def _query(token: Credential, data_source_id: str, body: dict[str, Any]) -> dict[str, Any]:
    path = f"/data_sources/{_checked(data_source_id)}/query"
    return await _call("POST", path, token, f"data source {data_source_id}", body=body)


def _pages_of(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        r for r in data.get("results") or [] if isinstance(r, dict) and r.get("object") == "page"
    ]


async def first_pages(token: Credential, data_source_id: str) -> tuple[list[dict[str, Any]], bool]:
    """The first listing page (100 at most) of a data source's pages, newest edit
    first, and whether more follow."""
    body = _query_body("")
    body["sorts"] = [{"timestamp": "last_edited_time", "direction": "descending"}]
    data = await _query(token, data_source_id, body)
    return _pages_of(data), bool(data.get("has_more"))


async def query_pages(
    token: Credential, data_source_id: str, *, edited_after: str = ""
) -> tuple[list[dict[str, Any]], bool]:
    """Every page of a database's data source, oldest edit first, or only those edited
    after `edited_after` (a stamp the store issued), and whether the store returned them all:
    False when it says its result is incomplete. A failure on any listing page
    raises, so every page was read."""
    return await _every_page(token, data_source_id, _query_body(edited_after))


async def query_window(
    token: Credential,
    data_source_id: str,
    *,
    created_from: str,
    created_before: str,
    cursor: str = "",
) -> ResultPage:
    """One page of the pages of a data source created in [`created_from`,
    `created_before`), oldest first, from `cursor` ('' for the first page)."""
    body = _query_body("", created_from=created_from, created_before=created_before)
    if cursor:
        body["start_cursor"] = cursor
    return _result_page(await _query(token, data_source_id, body), "page")


async def _every_page(
    token: Credential, data_source_id: str, body: dict[str, Any]
) -> tuple[list[dict[str, Any]], bool]:
    pages: list[dict[str, Any]] = []
    whole = True
    while True:
        data = await _query(token, data_source_id, body)
        whole = whole and not _incomplete(data)
        pages.extend(_pages_of(data))
        cursor = data.get("next_cursor")
        if not data.get("has_more") or not isinstance(cursor, str) or not cursor:
            return pages, whole
        body = {**body, "start_cursor": cursor}


async def page_blocks(
    token: Credential, page_id: str, *, max_requests: int, synced_copies: bool = True
) -> list[dict[str, Any]]:
    """A page's blocks in order, each block with children carrying them under
    `children`; child pages and databases are not read into it. A meeting block's
    sections (its summary, notes and transcript, each a block it points to by id) are
    read as containers and carried under `meeting_sections` by name; a section with no
    pointer, or one the store answers 404 for, is left out of it, and the converter counts
    it (`convert.page_markdown`). A synced copy whose
    original the integration cannot see (404, 403) is marked `unreadable` and read
    no further; without `synced_copies` every synced copy is, since its content is the
    original's, which may live on a page of its own. TooLarge once the walk would take
    more than `max_requests` requests."""
    requests = 0

    async def children(block_id: str) -> list[dict[str, Any]]:
        nonlocal requests
        out: list[dict[str, Any]] = []
        params: dict[str, Any] = {"page_size": _PAGE_SIZE}
        while True:
            if requests >= max_requests:
                raise TooLarge(f"page {page_id}: over {max_requests} requests")
            requests += 1
            data = await _call(
                "GET",
                f"/blocks/{_checked(block_id)}/children",
                token,
                f"page {page_id}",
                params=params,
            )
            out.extend(b for b in data.get("results") or [] if isinstance(b, dict))
            cursor = data.get("next_cursor")
            if not data.get("has_more") or not isinstance(cursor, str) or not cursor:
                break
            params = {**params, "start_cursor": cursor}
        for block in out:
            if block.get("type") == _MEETING:
                block["meeting_sections"] = await sections(block)
                continue
            # A synced copy's content lives under the block it was synced from.
            synced = (block.get("synced_block") or {}).get("synced_from") or {}
            if synced and not synced_copies:
                block["unreadable"] = True
                continue
            if block.get("type") in _OTHER_PAGES or not (block.get("has_children") or synced):
                continue
            nested = str(synced.get("block_id") or block.get("id") or "")
            if not valid_id(nested):
                continue
            try:
                block["children"] = await children(nested)
            except (NotFound, CredentialRefused) as e:
                # Only a copy's original lives elsewhere; any other block's is the page's.
                if not synced or e.status == 401:
                    raise
                block["unreadable"] = True
        return out

    async def sections(block: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        body = block.get(_MEETING)
        pointers = body.get("children") if isinstance(body, dict) else None
        found: dict[str, list[dict[str, Any]]] = {}
        if not isinstance(pointers, dict):
            return found
        for name in _MEETING_SECTIONS:
            pointer = str(pointers.get(f"{name}_block_id") or "")
            if not valid_id(pointer):
                continue
            with contextlib.suppress(NotFound):
                found[name] = await children(pointer)
        return found

    return await children(page_id)


def title_of(obj: dict[str, Any]) -> str:
    """A page's title (its `title` property, whatever it is named) or a database's."""
    rich = obj.get("title")
    if not isinstance(rich, list):
        rich = next(
            (
                p.get("title")
                for p in (obj.get("properties") or {}).values()
                if isinstance(p, dict) and p.get("type") == "title"
            ),
            [],
        )
    return "".join(str(t.get("plain_text") or "") for t in rich or [] if isinstance(t, dict))


__all__ = [
    "API_VERSION",
    "DOCUMENTED",
    "ORIGIN",
    "CredentialRefused",
    "NotFound",
    "RateLimited",
    "ResultPage",
    "TooLarge",
    "VendorError",
    "block",
    "data_source",
    "data_source_ids",
    "database",
    "ends_turn",
    "first_pages",
    "page",
    "page_blocks",
    "query_pages",
    "query_window",
    "search",
    "title_of",
    "users",
    "valid_id",
    "valid_token",
]
