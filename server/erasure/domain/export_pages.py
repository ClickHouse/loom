"""The pages of `erasure.export`: which sections a scope holds, and the cursor that reads
one section's next page. Pure.

A first page answers every section of its scope; each section with more rows names the
call for its next page in its `next`, whose cursor carries the section, its position (the
key of the last row it served, opaque here), the instant the first page answered as of,
when the page that issued it was served and, for a person's export, the Loom user ids
its first page resolved. The cursor is bound under the root secret's MAC to the op, the
caller, the org and every argument that decides the rows, so a cursor of another caller,
another scope or another argument, or an edited one, reads as not issued.

A client walks the sections one after another, so a later section's first cursor, issued
with the first page, waits while the sections before it are walked. A call sends the
cursor of its walk's call before as `last_cursor`, and a continuation expires
`search_page_ttl_s` after the newer of the two pages that issued them: an idle walk
expires, a walk that keeps reading does not.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core.cursors import decode_bound_key, encode_bound_key, not_issued
from server.core.datetimes import as_aware_utc
from server.core.errors import ValidationError
from server.core.hashing import sha256_text

OP: Final = "erasure.export"
# The sections of a user's or namespaces' rows, in the order an answer holds them; a
# `speaker` export holds them only for an org-wide export of a Loom user.
USER_SECTIONS: Final = (
    "memory",
    "knowledge",
    "conversations",
    "conversation_threads",
    "agent_events",
    "audit_log",
)
# The writes held for a later admission and their verdicts: a per-user section after the
# others, which only the Postgres memory authority holds.
HELD: Final = "held_writes"
PER_USER_SECTIONS: Final = (*USER_SECTIONS, HELD)
# What a person erasure's preview found of the person.
PERSON_SECTIONS: Final = ("items", "derived_rows", "decisions", "added_rows")
RECEIPTS: Final = "read_receipts"
EXPORT_SECTIONS: Final = (*PERSON_SECTIONS, *PER_USER_SECTIONS, RECEIPTS)


def sections_of(scope_type: str, *, per_user: bool, held: bool) -> tuple[str, ...]:
    """The sections an export of `scope_type` holds, in answer order. `per_user`: a
    `speaker` export holds the per-user sections too; `held`: they end with `HELD`."""
    user = PER_USER_SECTIONS if held else USER_SECTIONS
    if scope_type != "speaker":
        return (*user, RECEIPTS)
    return (*PERSON_SECTIONS, *(user if per_user else ()), RECEIPTS)


@dataclass(frozen=True, slots=True)
class Cursor:
    """Where one section's walk stands."""

    section: str
    after: dict[str, Any]  # the section's position, as its reader wrote it
    as_of: datetime  # the instant the first page answered as of (aware UTC)
    issued_at: int  # Unix seconds the page that issued it was served
    # A person's export: the person's Loom user ids, as its first page resolved them.
    user_ids: tuple[str, ...] = ()


def cursor_scope(
    subject: str,
    org: str,
    scope_type: str,
    scope_value: str,
    requester: str,
    section_limit: int,
    include_tombstoned: bool,
) -> list[str]:
    """What a cursor is bound to: the op, the caller, the org and every argument that
    decides the rows, the scope by its digest."""
    return [
        OP,
        subject,
        org,
        scope_type,
        sha256_text(scope_value),
        requester,
        str(section_limit),
        "tombstoned" if include_tombstoned else "live",
    ]


def encode(scope: Sequence[str], cursor: Cursor) -> str:
    """`cursor` bound to `scope`. Its position holds the last row's whole key, written as
    UTF-8: an escaped character would take six bytes."""
    payload = {
        "section": cursor.section,
        "after": cursor.after,
        "as_of": as_aware_utc(cursor.as_of).isoformat(),
        "issued_at": cursor.issued_at,
        "user_ids": list(cursor.user_ids),
    }
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return encode_bound_key(scope, text)


def _read(text: str, scope: Sequence[str]) -> Cursor:
    """The cursor `text` carries under `scope`; not issued for one of another scope, an
    edited one, or one naming no section an export holds."""
    key = decode_bound_key(text, scope)
    try:
        raw = json.loads(key)
        cursor = Cursor(
            section=str(raw["section"]),
            after=dict(raw["after"]),
            as_of=as_aware_utc(datetime.fromisoformat(str(raw["as_of"]))),
            issued_at=int(raw["issued_at"]),
            user_ids=tuple(str(u) for u in raw["user_ids"]),
        )
    except (KeyError, TypeError, ValueError):
        raise not_issued() from None
    if cursor.section not in EXPORT_SECTIONS:
        raise not_issued()
    return cursor


def decode(text: str, scope: Sequence[str], *, now: float, ttl_s: int, last: str = "") -> Cursor:
    """The cursor `text` carries under `scope`, refused as not issued as `_read` refuses
    it. `last` is the cursor of the walk's call before (`last_cursor`), read the same way
    and refused unless it answers as of the same instant: the walk's newest page. A
    cursor sent more than `ttl_s` seconds after the newer of the pages that issued them
    is expired."""
    cursor = _read(text, scope)
    issued = cursor.issued_at
    if last:
        before = _read(last, scope)
        if before.as_of != cursor.as_of:
            raise not_issued()
        issued = max(issued, before.issued_at)
    if now - issued > ttl_s:
        raise ValidationError(
            f"This continuation expired {ttl_s} seconds after the export's last page was"
            " served (search_page_ttl_s); start the export again from its first page.",
            reason="page_expired",
        )
    return cursor


__all__ = [
    "EXPORT_SECTIONS",
    "HELD",
    "OP",
    "PERSON_SECTIONS",
    "PER_USER_SECTIONS",
    "RECEIPTS",
    "USER_SECTIONS",
    "Cursor",
    "cursor_scope",
    "decode",
    "encode",
    "sections_of",
]
