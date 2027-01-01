"""Handlers for context.offload / context.fetch (models: memory/api/models_context_offload.py).

ClickHouse-only, an offload is one `loom.context_blobs` row under its key, read back with
FINAL. Under the Postgres authority it is a Postgres head whose bytes are an object or a
row of their own (`offload_heads`)."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from server.core import pg
from server.core.caller_regex import compile_caller_regex
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now as _now
from server.core.datetimes import to_naive_utc
from server.core.errors import ValidationError
from server.core.read_envelope import NextCall
from server.memory.api.models_context_offload import (
    ContextFetchInput,
    ContextFetchOutput,
    ContextOffloadInput,
    ContextOffloadOutput,
)
from server.memory.app import offload_heads
from server.memory.app.search_pages import PAGE_PREFIX
from server.memory.store import refusals
from server.memory.store.rows import next_version, version_over
from server.settings import settings

_SUMMARY_CHARS = 200
# The public offload key grammar excludes `~` on both sides of a rolling upgrade.
_ARCHIVE_PREFIX = "wma~/"
# A match line of `grep_content`'s answer, `lineno: text`; a context line is `lineno- text`.
_MATCH_LINE = re.compile(r"^\d+:", re.MULTILINE)


def content_key(content: str, *, archive_user: str | None = None) -> tuple[str, str]:
    """(sha256 hex, content-addressed blob key)."""
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    if archive_user is None:
        return digest, f"blob/{digest[:20]}"
    # Erasure follows the user who owns the archive. Only that user may reuse its key.
    owned = hashlib.sha256((digest + archive_user).encode("utf-8")).hexdigest()
    return digest, f"{_ARCHIVE_PREFIX}{owned[:20]}"


def default_summary(content: str, *, chars: int = _SUMMARY_CHARS) -> str:
    flat = " ".join(content.split())
    return flat if len(flat) <= chars else flat[: chars - 1].rstrip() + "…"


def render_pointer(blob_key: str, content_bytes: int, lines: int, summary: str) -> str:
    """The line that replaces the content in the transcript: what it is, how
    big, and exactly how to get it back."""
    return (
        f"[offloaded {content_bytes:,} bytes / {lines:,} lines → context.fetch "
        f"blob_key={blob_key} (offset/limit, or pattern=<regex>)] {summary}"
    ).rstrip()


def slice_content(content: str, offset: int, limit: int) -> tuple[str, int]:
    """(slice, next_offset) — next_offset is -1 at the end."""
    piece = content[offset : offset + limit]
    nxt = offset + len(piece)
    return piece, (nxt if nxt < len(content) else -1)


def grep_content(
    content: str, rx: Any, *, offset: int, limit: int, context_lines: int = 0
) -> tuple[str, int, int]:
    """Lines matching the compiled pattern `rx` as `lineno: text` (1-based), with
    `context_lines` of surrounding context; `offset` skips that many matches. Returns
    (text, matched_lines_total, next_match_offset or -1). Scans at most
    LOOM_CONTEXT_OFFLOAD_MAX_BYTES bytes (the most a blob may hold)."""
    capped = content.encode("utf-8")[: int(settings.context_offload_max_bytes)]
    lines = capped.decode("utf-8", "ignore").splitlines()
    matches = [i for i, ln in enumerate(lines) if rx.search(ln)]
    out: list[str] = []
    used = 0
    emitted: set[int] = set()
    consumed = offset
    for i in matches[offset:]:
        lo, hi = max(0, i - context_lines), min(len(lines), i + context_lines + 1)
        chunk = [
            f"{j + 1}{':' if j == i else '-'} {lines[j]}" for j in range(lo, hi) if j not in emitted
        ]
        text = "\n".join(chunk)
        if out and used + len(text) + 1 > limit:
            break
        emitted.update(range(lo, hi))
        out.append(text)
        used += len(text) + 1
        consumed += 1
    nxt = consumed if consumed < len(matches) else -1
    return "\n".join(out), len(matches), nxt


def fetch_resume(args: Mapping[str, Any], out: ContextFetchOutput, kept: int) -> NextCall | None:
    """The `context.fetch` call that reads on after the first `kept` characters of
    `out.content` (at least one), for a reply cut to its budget. By characters it starts
    where the kept text ends; with `pattern` it skips the matches whose line was kept
    whole, or the one match cut short when no line was, so each page reads on."""
    if not out.found:
        return None
    if not args.get("pattern"):
        return NextCall(op="context.fetch", arguments={**args, "offset": out.offset + kept})
    text = out.content[:kept]
    whole = text.rpartition("\n")[0] if kept < len(out.content) else text
    matches = max(len(_MATCH_LINE.findall(whole)), 1)
    return NextCall(op="context.fetch", arguments={**args, "offset": out.offset + matches})


def _identity_row(input: Any) -> dict[str, Any]:
    return {
        "org": input.org,
        "namespace": input.namespace,
        "agent": input.agent,
        "user_id": input.user_id,
        "session_id": input.session_id,
        "run_id": input.run_id,
    }


async def handle_context_offload(input: ContextOffloadInput) -> ContextOffloadOutput:
    return await _write_offload(input, archive=False)


class _Parked(NamedTuple):
    """What an offload stores for its input (`parked`)."""

    raw: bytes
    sha256: str
    blob_key: str
    summary: str


def parked(input: ContextOffloadInput, *, archive: bool) -> _Parked:
    """The bytes, digest, key and summary an offload of `input` stores, decided with no
    I/O. Raises each refusal the offload makes before it writes: 413 for content over
    `context_offload_max_bytes`, 422 `RESERVED_BLOB_KEY` for a key under the prefix of
    memory.search's parked pages and, under the Postgres authority, 422 for a summary, a
    content type or an identity Postgres cannot store. A caller that plans an archive
    reads the refusals here (`working_memory._archive_request`)."""
    from fastapi import HTTPException

    raw = input.content.encode("utf-8")
    max_bytes = int(settings.context_offload_max_bytes)
    if len(raw) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=(
                f"content is {len(raw):,} bytes; LOOM_CONTEXT_OFFLOAD_MAX_BYTES is {max_bytes:,}"
            ),
        )
    sha, auto_key = content_key(input.content, archive_user=input.user_id if archive else None)
    blob_key = auto_key if archive else (input.blob_key.strip("/") or auto_key)
    if blob_key.startswith(PAGE_PREFIX):
        raise ValidationError(
            f"blob keys under {PAGE_PREFIX!r} are memory.search's parked pages",
            code="RESERVED_BLOB_KEY",
        )
    summary = input.summary.strip() or default_summary(input.content)
    if pg.enabled():
        if not input.summary.strip():
            # A preview, not the caller's text: Postgres stores no NUL.
            summary = summary.replace("\x00", "")
        offload_heads.refuse_unstorable(
            **_identity_row(input), content_type=input.content_type, summary=summary
        )
    return _Parked(raw, sha, blob_key, summary)


async def _write_offload(
    input: ContextOffloadInput,
    *,
    archive: bool,
    previous_version: int | None = None,
    uncertain: Callable[[bool], None] | None = None,
) -> ContextOffloadOutput:
    raw, sha, blob_key, summary = parked(input, archive=archive)
    # The offload holds the text: an unfinished erasure that may reach its namespace
    # refuses it before anything is sent, as it does a working-memory block.
    await refusals.hold_stored(input.org, input.namespace, what="A context offload")
    now = _now()
    expires = now + timedelta(seconds=int(input.ttl_seconds))
    if uncertain is not None:
        # Every refusal is behind: the write may land from here.
        uncertain(True)
    if pg.enabled():
        await offload_heads.offload(
            _identity_row(input),
            blob_key=blob_key,
            text=input.content,
            raw=raw,
            sha256=sha,
            content_type=input.content_type,
            summary=summary,
            created_at=now,
            expires_at=expires,
        )
    else:
        await _insert_row(input, blob_key, raw, sha, summary, now, expires, previous_version)
    lines = input.content.count("\n") + (0 if input.content.endswith("\n") else 1)
    return ContextOffloadOutput(
        blob_key=blob_key,
        content_bytes=len(raw),
        content_chars=len(input.content),
        sha256=sha,
        summary=summary,
        expires_at=expires,
        pointer=render_pointer(blob_key, len(raw), lines, summary),
    )


async def _insert_row(
    input: ContextOffloadInput,
    blob_key: str,
    raw: bytes,
    sha: str,
    summary: str,
    now: datetime,
    expires: datetime,
    previous_version: int | None,
) -> None:
    """ClickHouse-only: the offload is one `loom.context_blobs` row under its key."""
    await get_client().insert(
        "loom.context_blobs",
        [
            {
                **_identity_row(input),
                "blob_key": blob_key,
                "content": input.content,
                "content_bytes": len(raw),
                "content_type": input.content_type,
                "summary": summary,
                "sha256": sha,
                "created_at": now,
                "expires_at": expires,
                "tombstoned_at": None,
                "version": next_version()
                if previous_version is None
                else version_over(previous_version),
            }
        ],
    )


async def handle_context_fetch(input: ContextFetchInput) -> ContextFetchOutput:
    if input.blob_key.startswith(PAGE_PREFIX):
        # A parked page holds hits from every namespace its search fanned out
        # over; memory.search(page=...) serves it, re-checking each of them.
        return ContextFetchOutput(found=False, blob_key=input.blob_key)
    rx = None
    if input.pattern:
        try:
            rx = compile_caller_regex(input.pattern, case_sensitive=False)
        except ValidationError as e:
            raise ValidationError(e.message, code="BAD_PATTERN", **e.extra) from None
    stored = await _stored(input)
    if stored is None:
        return ContextFetchOutput(found=False, blob_key=input.blob_key)
    content = stored.content
    base = ContextFetchOutput(
        found=True,
        blob_key=input.blob_key,
        content_type=stored.content_type,
        summary=stored.summary,
        total_chars=len(content),
        total_lines=len(content.splitlines()),
        offset=input.offset,
        expires_at=stored.expires_at,
    )
    if rx is not None:
        # off the event loop: a scan of a blob of megabytes must not stall the worker
        text, matched, nxt = await asyncio.to_thread(
            grep_content,
            content,
            rx,
            offset=input.offset,
            limit=input.limit,
            context_lines=input.context_lines,
        )
        return base.model_copy(
            update={"content": text, "matched_lines": matched, "next_offset": nxt}
        )
    piece, nxt = slice_content(content, input.offset, input.limit)
    return base.model_copy(update={"content": piece, "next_offset": nxt})


class _Stored(NamedTuple):
    content: str
    content_type: str
    summary: str
    expires_at: datetime | None
    version: int | None = None


async def _stored(input: ContextFetchInput) -> _Stored | None:
    """The content, type, summary and expiry of the key's live offload; None for none."""
    if pg.enabled():
        found = await offload_heads.fetch(input.org, input.namespace, input.blob_key)
        if found is None:
            return None
        head, content = found
        return _Stored(content, head.content_type, head.summary, to_naive_utc(head.expires_at))
    # expires_at > now(): the TTL merge is retention, not visibility.
    row = await get_client().query_one(
        """
        SELECT content, content_type, summary, expires_at, version
        FROM loom.context_blobs FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND blob_key = {key:String}
          AND tombstoned_at IS NULL AND expires_at > now()
        LIMIT 1
        """,
        params={"org": input.org, "ns": input.namespace, "key": input.blob_key},
    )
    if row is None:
        return None
    return _Stored(
        str(row.get("content") or ""),
        str(row.get("content_type") or ""),
        str(row.get("summary") or ""),
        row.get("expires_at"),
        row.get("version"),
    )
