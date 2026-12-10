"""The cursor of a `knowledge.search` ordered by date: a position in the order and a
digest of the request's filters, and where a page ends. Pure: no I/O.

The cursor is URL-safe base64 of `{"v": 1, "at": <the document's date, in seconds>,
"ns": <namespace>, "uri": <source_uri>, "dv": <doc_version>, "f": <SHA-256 of the
canonical filters>}`. It holds a position and a digest, never a scope: the namespaces a
page reads come from the token, so a position in a namespace the caller cannot read
bounds a statement that reads none of its rows. It carries no secret and no signature
for the same reason.

A position is one row of the order statement, named by the four columns the statement
sorts by first and keeps one row of: the date, the namespace, the address and the
document version. A document can hold several live versions of one date and a page can
stop between two of them, so a position without the version would stand for rows the
page did not read. A mirrored copy is the one hit with no such row: its position is its
date and the address it is served under, with the largest version
(`search_order.copy_position`).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, TypeGuard

from server.core.errors import (
    CursorFiltersChangedError,
    CursorInvalidError,
    CursorNeedsOrderRecentError,
    CursorVersionUnknownError,
)
from server.knowledge.domain.search_order import LAST_VERSION

CURSOR_VERSION = 1
# The longest text read as a cursor. An issued one is its document's address and
# namespace plus about 150 characters; a longer text is refused before it is decoded.
MAX_CURSOR_CHARS = 16384  # not a setting: it bounds what is decoded, and tunes nothing
# The seconds a `DateTime` column holds.
_LAST_SECOND = 2**32 - 1
_FIELDS = {"v", "at", "ns", "uri", "dv", "f"}

# A row's place in the order: its document's date (naive UTC, a whole second), namespace
# and address, and its document version, compared as the statement's first four sort
# keys.
Position = tuple[datetime, str, str, int]


def filters_digest(filters: dict[str, Any]) -> str:
    """The SHA-256 of `filters` in a canonical form: sorted keys, each list as a sorted
    set (every list filter is a set to the statement), each time in UTC. A relative
    filter (`since_seconds`) is digested as sent, not as a time, so a later page of the
    same request matches."""

    def canon(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.astimezone(UTC).isoformat() if value.tzinfo else value.isoformat()
        if isinstance(value, list | tuple | set | frozenset):
            return sorted({json.dumps(canon(item), sort_keys=True) for item in value})
        if isinstance(value, dict):
            return {str(key): canon(item) for key, item in value.items()}
        return value

    text = json.dumps(canon(filters), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def encode(position: Position, digest: str) -> str:
    at, namespace, uri, doc_version = position
    fields = {
        "v": CURSOR_VERSION,
        "at": max(0, int(at.replace(tzinfo=UTC).timestamp())),
        "ns": namespace,
        "uri": uri,
        "dv": doc_version,
        "f": digest,
    }
    raw = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode(cursor: str, digest: str) -> Position:
    """The position `cursor` names, for a request whose filters digest to `digest`.
    Refused, each with its own code and the fix first: a text that is too long or is not
    a cursor this op issued, one of another version, and one made for other filters. A
    refused cursor is never read as a first page."""
    restart = "Start again without a cursor."
    if not cursor or len(cursor) > MAX_CURSOR_CHARS:
        raise CursorInvalidError(f"{restart} The cursor is empty or too long to be one.")
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        fields = json.loads(raw.decode())
    except (binascii.Error, ValueError):  # not base64, not UTF-8 or not JSON
        raise CursorInvalidError(f"{restart} The cursor cannot be decoded.") from None
    if not isinstance(fields, dict):
        raise CursorInvalidError(f"{restart} The cursor cannot be decoded.")
    version = fields.get("v")
    if isinstance(version, int) and not isinstance(version, bool) and version != CURSOR_VERSION:
        raise CursorVersionUnknownError(
            f"{restart} The cursor is of version {version}, which this server does not read."
        )
    at, namespace, uri, doc_version, made_for = (
        fields.get(name) for name in ("at", "ns", "uri", "dv", "f")
    )
    if (
        set(fields) != _FIELDS
        or version != CURSOR_VERSION
        or not _whole(at, _LAST_SECOND)
        or not isinstance(namespace, str)
        or not isinstance(uri, str)
        or not _whole(doc_version, LAST_VERSION)
        or not isinstance(made_for, str)
    ):
        raise CursorInvalidError(
            f"{restart} The cursor does not name a position: a date, a namespace, an "
            "address and a document version."
        )
    if made_for != digest:
        raise CursorFiltersChangedError(
            "Send the filters the cursor was made with, or start again without it. The "
            "cursor names a position in the result of another query or other filters."
        )
    return (datetime.fromtimestamp(at, UTC).replace(tzinfo=None), namespace, uri, doc_version)


def _whole(value: object, last: int) -> TypeGuard[int]:
    """Whether `value` is an integer from 0 to `last`; a JSON boolean is none."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= last


def check_order(order: str) -> None:
    """Refuse a cursor on a search that is not ordered by date: a ranked result has no
    stable position to continue from."""
    if order != "recent":
        raise CursorNeedsOrderRecentError(
            'Set order to "recent" to page a search. A search ranked by relevance has no '
            "stable position to continue from."
        )


@dataclass(frozen=True)
class PageEdge:
    """Where the reads of one page stopped. `more`: a read ended at its limit, so
    documents may follow what it returned. `resume`: the position to continue from when
    the page serves no hit, at or before every row not yet read. It is the last row the
    order statement returned, version included, so the rows not yet read hold that
    row's document at its older versions of the same date. `mirrored_through`: the date
    of the last copy the pass over mirrored sources admitted before its pool filled;
    that pass reads in the mirror's own namespace and address order, so its copies of
    that second are not yet all read."""

    more: bool = False
    resume: Position | None = None
    mirrored_through: datetime | None = None

    def with_mirrored(self, through: datetime | None, *, cut: bool) -> PageEdge:
        """This edge of the ordinary pass joined with the pass over mirrored sources:
        `through` is where that pass's pool filled (None when it read to its end), and
        `cut` says the list fused from both was cut at its width. The position to
        resume from is the newer of the two passes' own, so neither skips a row."""
        if through is None:
            return PageEdge(self.more or cut, self.resume)
        mirrored = _before_copies_of(through)
        return PageEdge(True, max(self.resume or mirrored, mirrored), through)


def _before_copies_of(through: datetime) -> Position:
    """The position before every copy dated `through` or earlier, whatever its
    namespace, address and version."""
    return (through + timedelta(seconds=1), "", "", 0)


def cut_page[H](
    hits: Sequence[H], top_k: int, edge: PageEdge, position: Callable[[H], Position]
) -> tuple[list[H], Position | None]:
    """The page of `hits` (one per document, newest first) and the position its next
    page continues from; None when no document follows.

    The page is the first `top_k` hits that no unread row can precede: every hit when
    no read stopped short, else the ones at or after `edge.resume`, the newer of the two
    passes' stops. An older hit, a mirrored copy the ordinary pass did not read down to
    among them, waits for the page that reads the documents before it. Where the
    mirrored pass alone holds every hit back, as when more copies than its pool holds
    share one second, every hit is served so that paging moves on. The next position is
    the last served hit's, so a row the head check dropped after it is read again, and
    the edge's own when nothing is served. Either names one row, version included: the
    next page reads the older versions of that row's document, and its caller leaves
    the document out only when a version at or before the position is served."""
    settled = list(hits)
    if edge.resume is not None:
        settled = [hit for hit in hits if position(hit) >= edge.resume]
        through = edge.mirrored_through
        if not settled and through is not None and edge.resume == _before_copies_of(through):
            settled = list(hits)
    page = settled[:top_k]
    if not edge.more and len(page) == len(hits):
        return page, None
    return page, position(page[-1]) if page else edge.resume


__all__ = [
    "CURSOR_VERSION",
    "MAX_CURSOR_CHARS",
    "PageEdge",
    "Position",
    "check_order",
    "cut_page",
    "decode",
    "encode",
    "filters_digest",
]
