"""The fresh-read readers of the native kinds: a slack thread, a linear issue or document,
a notion page and a gdrive file, each read through the client its sync reads with,
registered with `read_item` when this module is imported.

A reader maps only the client's typed errors: an upstream message never becomes a state,
a field or a log line, and no reader logs. `gone` stands only on the evidence the kind's
sync removes a copy on (`thread_removed`, `file_gone`, `_document_gone`, `_issue_gone`,
`_lookup`); a not-found that evidence does not confirm reads `unknown`, as does a slack
thread that may be below the oldest history Slack returns, whose copy the sync keeps. A
copy whose upstream id is no id its client could ask about reads `unknown` too: there is
no evidence either way. The text is read after the state, in a call of its own: an
error its client answers there, a text past the size bound included, drops the text and
keeps the state read. A connected account whose standing fails during that call, or
whose checkout expires, is no client error: it leaves the reader, and
`read_item.read_once` fails the read as `credential` or `deadline`.
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from typing import Any

from server.clients import gdrive, linear, notion, slack
from server.clients._checked_access import CheckedAccess
from server.core.datetimes import parse_iso_aware
from server.knowledge.app import read_item, source_sync_notion, source_sync_slack
from server.knowledge.app import source_sync as sync
from server.knowledge.app.read_item import ItemRead, ReadOptions, ReadUnavailable
from server.knowledge.domain import access_list, convert, kinds, source_fields
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.kinds import linear as linear_kind
from server.knowledge.domain.kinds.issues import EVENT_FIELDS_KEY
from server.knowledge.domain.sources import (
    GDRIVE_MIME_TYPES,
    KnowledgeSource,
    mirror_synced,
    names_teams,
)
from server.settings import settings

_GONE = ItemRead(state="gone", status="deleted")
_UNKNOWN = ItemRead(state="unknown")
_NO_ACCESS = ItemRead(state="no_access")
_CREDENTIAL = ReadUnavailable("credential")
_RATE_LIMITED = ReadUnavailable("rate_limited")
_UNAVAILABLE = ReadUnavailable("unavailable")


def _value(value: Any) -> str | None:
    """An upstream field as text; None for none."""
    return str(value or "") or None


def slack_thread(address: str) -> bool:
    """A thread's address; a channel-day has none of its own to re-read."""
    parsed = slack_domain.parse_address(address)
    return parsed is not None and bool(parsed.thread_ts)


async def slack_thread_item(
    src: KnowledgeSource, address: str, opts: ReadOptions
) -> ItemRead | ReadUnavailable:
    """A thread's newest reply time, stamped as its sync stamps the copy's revision, from
    its parent: one request, however long the thread. It reads changed whenever a turn
    would fetch it again against the copy's stored counts and read time
    (`thread_behind`), as for a parent edited or deleted since, whose replies the sync
    keeps; it is `gone` only on the evidence a turn removes its copy on
    (`thread_removed`). A thread outside the source's channels is read nothing of."""
    parsed = slack_domain.parse_address(address)
    if parsed is None or not parsed.thread_ts:
        return _UNKNOWN
    cid, ts = parsed.channel_id, parsed.thread_ts
    if cid not in {str(item.get("id") or "") for item in src.items}:
        return _NO_ACCESS
    if not isinstance(opts.credential, str):
        return _CREDENTIAL
    try:
        token = slack.parse_credential(opts.credential)
        try:
            page = await slack.replies(token, cid, ts, limit=1)
        except (slack.ThreadNotFound, slack.ChannelNotFound):
            return _GONE if await source_sync_slack.thread_removed(token, cid, ts) else _UNKNOWN
    except slack.Throttled as e:
        return ReadUnavailable("rate_limited", float(e.retry_after_s))
    except (slack.CredentialRefused, slack.NotInChannel):
        return _CREDENTIAL
    except slack.TooLarge:
        return _UNKNOWN
    except slack.VendorError:
        return _UNAVAILABLE
    if not page.messages:
        return _UNKNOWN
    parent = page.messages[0]
    at = slack_domain.parse_ts(
        max(ts, str(parent.get("latest_reply") or ts), key=slack_domain.ts_key)
    )
    return ItemRead(
        state="present",
        revision=sync.stamp_of(at) if at is not None else None,
        source_modified_at=at,
        changed=bool(source_sync_slack.thread_behind(parent, opts.stored)),
    )


def linear_document(address: str) -> bool:
    return "/document/" in address


def linear_issue(address: str) -> bool:
    """An issue's `linear://` address, a source's own copy's (`#<source id>`) too."""
    found = linear_kind.parse_address(address.partition("#")[0])
    return found is not None and found.kind == "issue"


def linear_issue_or_document(address: str) -> bool:
    """An issue's address or a project document's link; a project, a project update and a
    customer request have none of their own to re-read."""
    return linear_issue(address) or linear_document(address)


async def linear_item(
    src: KnowledgeSource, address: str, opts: ReadOptions
) -> ItemRead | ReadUnavailable:
    """The issue at a `linear://` address, else the project document at its link."""
    read = linear_issue_item if linear_issue(address) else linear_document_item
    return await read(src, address, opts)


def linear_stored(metadata: Mapping[str, Any]) -> dict[str, str]:
    """The newest comment change an issue's copy recorded when it was written
    (`commented_at`, '' for an issue with none); nothing for a copy that recorded none,
    whose fresh read compares the issue's own time alone."""
    at = metadata.get(source_fields.SOURCE_COMMENTED_AT)
    return {} if at is None else {"commented_at": str(at)}


async def linear_issue_item(
    src: KnowledgeSource, address: str, opts: ReadOptions
) -> ItemRead | ReadUnavailable:
    """An issue's last change and link, read with its state in one request, while it is in
    a team whose issues the source reads for its readers (`reads_team`); in any other
    team, a private one the source withholds included, it reads `moved` and nothing else,
    and its sync judges the copy. Its revision is the one a turn would stamp the copy with
    (`issue_revision`): it moves when the issue's own change is later than the copy's
    revision, or a comment's is later than the one the copy recorded (`linear_stored`),
    or the source's history fields changed since the copy was written.
    An archived issue reads `gone` on a source that retires archived issues and
    `present`, status `archived`, on one that keeps them. Its text is never read: every
    issue copy holds a revision."""
    issue_id, key = opts.upstream_id, opts.credential
    if not linear.valid_id(issue_id):
        return _UNKNOWN
    if not key:
        return _CREDENTIAL
    try:
        state = await linear.issue_state(key, issue_id)
    except linear.NotFound:
        # Deleted, or moved into a team the key cannot open: its sync removes the copy.
        return _GONE
    except linear.RateLimited:
        return _RATE_LIMITED
    except linear.CredentialRefused:
        return _CREDENTIAL
    except linear.LinearError as e:
        return _NO_ACCESS if e.refused else _UNAVAILABLE
    if state.get("trashed"):
        return _GONE
    if not linear_kind.reads_team(src, state.get("team")):
        return ItemRead(state="moved")
    archived = bool(state.get("archivedAt"))
    if archived and linear_kind.retires_archived(src):
        return ItemRead(state="gone", status="archived")
    commented_at = opts.stored.get("commented_at")
    digest = linear_kind.history_digest(kinds.option(src, EVENT_FIELDS_KEY))
    revision = _value(linear_kind.issue_revision(state, opts.stored_revision, commented_at, digest))
    return ItemRead(
        state="present",
        revision=revision,
        source_modified_at=parse_iso_aware(linear_kind.revision_time(revision or "")),
        status="archived" if archived else None,
        permalink=_value(state.get("url")),
    )


async def linear_document_item(
    src: KnowledgeSource, address: str, opts: ReadOptions
) -> ItemRead | ReadUnavailable:
    """A document's state and, while the source reads its project's documents, its last
    update and link; its text only when asked and its revision differs from the copy's,
    so an unchanged document costs one request. The source reads a project's documents
    as its turn does (`reads_project`): a project item's own; on a team or workspace
    source, those of a project that a team it reads documents through reaches. A
    document moved to a project out of that reach reads `moved`, and its sync judges its
    retirement. If its project has more teams than the request reads, it reads `unknown`
    when none of those read is such a team. An archived document reads as its turn
    treats the copy: `gone` on a source of project items, which retires it, and on a team
    or workspace source, which keeps it marked archived, `present` with status
    `archived`."""
    document_id, key = opts.upstream_id, opts.credential
    if not linear.valid_id(document_id):
        return _UNKNOWN
    if not key:
        return _CREDENTIAL
    try:
        state = await linear.document_reach(key, document_id)
    except linear.NotFound:
        return _GONE
    except linear.RateLimited:
        return _RATE_LIMITED
    except linear.CredentialRefused:
        return _CREDENTIAL
    except linear.LinearError as e:
        return _NO_ACCESS if e.refused else _UNAVAILABLE
    if state.get("trashed"):
        return _GONE
    archived = bool(state.get("archivedAt"))
    if archived and not names_teams(src.items):
        return ItemRead(state="gone", status="archived")
    reached = linear_kind.reads_project(src, state.get("project"))
    if reached is None:
        return _UNKNOWN
    if not reached:
        return ItemRead(state="moved")
    revision = _value(state.get("updatedAt"))
    text = None
    if opts.text and revision != opts.stored_revision:
        with contextlib.suppress(linear.LinearError):
            doc = await linear.document(
                key, document_id, max_bytes=settings.knowledge_source_sync_max_file_bytes
            )
            text = str(doc.get("content") or "")
    return ItemRead(
        state="present",
        revision=revision,
        source_modified_at=parse_iso_aware(revision),
        status="archived" if archived else None,
        permalink=_value(state.get("url")),
        text=text,
    )


async def notion_page_item(
    src: KnowledgeSource, address: str, opts: ReadOptions
) -> ItemRead | ReadUnavailable:
    """A page's last edit, title and link; its text only when asked and its revision
    differs from the copy's, so an unchanged page costs one request."""
    page_id, token = opts.upstream_id, opts.credential
    if not notion.valid_id(page_id):
        return _UNKNOWN
    if not token:
        return _CREDENTIAL
    try:
        page = await notion.page(token, page_id)
    except notion.NotFound:
        return _GONE
    except notion.RateLimited:
        return _RATE_LIMITED
    except notion.CredentialRefused as e:
        return _NO_ACCESS if e.status == 403 else _CREDENTIAL
    except notion.VendorError:
        return _UNAVAILABLE
    if page.get("in_trash"):
        return _GONE
    revision = _value(page.get("last_edited_time"))
    text = None
    if opts.text and revision != opts.stored_revision:
        with contextlib.suppress(notion.VendorError):
            blocks = await notion.page_blocks(
                token, page_id, max_requests=source_sync_notion.MAX_BLOCK_REQUESTS
            )
            text = convert.page_markdown(blocks)[0]
    return ItemRead(
        state="present",
        revision=revision,
        source_modified_at=parse_iso_aware(revision),
        title=notion.title_of(page) or None,
        permalink=_value(page.get("url")),
        text=text,
    )


async def gdrive_file_item(
    src: KnowledgeSource, address: str, opts: ReadOptions
) -> ItemRead | ReadUnavailable:
    """A file's last change, name and link, and for a source whose copies sit in a mirror
    its current permission list (`unread` when the store will not say). A native
    document's text only when asked and its revision differs from the copy's."""
    file_id, credential = opts.upstream_id, opts.credential
    if not gdrive.valid_file_id(file_id):
        return _UNKNOWN
    if not credential:
        return _CREDENTIAL
    try:
        token = (
            credential
            if isinstance(credential, CheckedAccess)
            else await gdrive.access_token(gdrive.parse_service_account(credential))
        )
        meta = await gdrive.file_meta(token, file_id)
        if meta.get("trashed"):
            return _GONE
        access = None
        if mirror_synced(src):
            permissions = await gdrive.file_permissions(token, file_id)
            access = access_list.from_drive_permissions(permissions)
    except gdrive.NotFound:
        return _GONE
    except gdrive.RateLimited:
        return _RATE_LIMITED
    except gdrive.CredentialRefused as e:
        # A 403 is this file refused to the account; a 401, or a key the token endpoint
        # refuses, is the credential itself.
        return _NO_ACCESS if e.status == 403 else _CREDENTIAL
    except gdrive.VendorError:
        return _UNAVAILABLE
    revision = _value(meta.get("modifiedTime"))
    text = None
    if (
        opts.text
        and revision != opts.stored_revision
        and meta.get("mimeType") == GDRIVE_MIME_TYPES["docs"]
    ):
        with contextlib.suppress(gdrive.VendorError):
            text = await gdrive.export_markdown(
                token, file_id, max_bytes=settings.knowledge_source_sync_max_file_bytes
            )
    return ItemRead(
        state="present",
        revision=revision,
        source_modified_at=parse_iso_aware(revision),
        title=_value(meta.get("name")),
        permalink=sync.source_uri_of(meta) or None,
        text=text,
        access=access,
    )


read_item.register(
    "slack", slack_thread_item, binds=slack_thread, stored=source_sync_slack.stored_of
)
read_item.register("linear", linear_item, binds=linear_issue_or_document, stored=linear_stored)
read_item.register("notion", notion_page_item)
read_item.register("gdrive", gdrive_file_item, reads_access=True)
