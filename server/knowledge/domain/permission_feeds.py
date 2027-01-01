"""Permission evidence from a resumable feed (docs/architecture/document-sources.md
#permission-feeds). Pure: no I/O.

A mirrored source in a content namespace whose kind declares a permission feed
(`declares_feed`) holds evidence while its feed row says that the last complete permissions
listing started at most
`knowledge_source_feed_listing_max_age_seconds` ago (`t0`), the feed has been drained to
within `knowledge_source_acl_stale_seconds` of now, and no gap was recorded since: a cursor
the upstream refused, a reset, or a restore of the namespace. Missing or older evidence
admits nobody until a permissions listing completes. Every other source keeps the listing
rule: a complete listing within `knowledge_source_acl_stale_seconds`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.document_access import fresh
from server.knowledge.domain.sources import KnowledgeSource

# The kinds whose upstream resumes a permission feed from a cursor and refuses a cursor it
# no longer honours, each with the credential modes whose turn reads that feed: Drive's
# change list, read by the mirror turn of a shared or connected source.
FEED_KINDS: Final = {"gdrive": frozenset({"shared", "connected"})}


@dataclass(frozen=True)
class FeedRow:
    """A source's feed state, as `loom.permission_feeds` holds it: the cursor the feed
    resumes from ('' before a listing gave it one); the start of the last complete
    permissions listing; how far the feed is drained; when a gap was recorded since that
    listing (None for none); and the changes the next drain asks for in a page (0 for
    `knowledge_source_feed_changes_per_page`)."""

    cursor: str = ""
    t0: datetime | None = None
    drained_to: datetime | None = None
    gap_at: datetime | None = None
    page_size: int = 0


@dataclass(frozen=True)
class DriveReads:
    """The mirror turn's own reads that applying a Drive page uses, which the turn hands to
    its feed: a listed file's address, the list a file's permissions give (None: unread),
    the stored copies of files by id, each with its `source_uri` and `file_id`, and the
    seconds the turn waits between two files' permission reads. The sync, which most of the
    knowledge plane imports, imports no content module, so the feed takes them instead of
    importing it."""

    address_of: Callable[[dict[str, Any]], str]
    access_of: Callable[[KnowledgeSource, list[dict[str, Any]] | None], AccessList]
    copies_of: Callable[[str, str, str, Collection[str]], Awaitable[Sequence[Mapping[str, Any]]]]
    pace_s: float


def declares_feed(kind: str, credential_mode: str) -> bool:
    """Whether a source of `kind` read with `credential_mode` keeps its permission evidence
    in a feed."""
    return credential_mode in FEED_KINDS.get(kind, frozenset())


def holds(row: FeedRow, at: datetime, *, bound_s: int, max_age_s: int) -> bool:
    """Whether `row` holds evidence at `at`: a listing started within `max_age_s`, the feed
    drained to within `bound_s` and no gap recorded since the listing."""
    return (
        bool(row.cursor)
        and row.gap_at is None
        and fresh(row.t0, at, max_age_s)
        and fresh(row.drained_to, at, bound_s)
    )


__all__ = ["FEED_KINDS", "DriveReads", "FeedRow", "declares_feed", "holds"]
