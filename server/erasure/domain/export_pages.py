"""The pages of `erasure.export`: which sections a scope holds, and the cursor that reads
one section's next page. Pure.

A first page answers every section of its scope; each section with more rows names the
call for its next page in its `next`, whose cursor carries the section, its position (the
key of the last row it served, opaque here), the instant the first page answered as of,
and when the page that issued it was served. The cursor is bound under the root secret's
MAC to the op, the caller, the org and every argument that decides the rows, so a cursor
of another caller, another scope or another argument, or an edited one, reads as not
issued.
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
# What a person erasure's preview found of the person.
PERSON_SECTIONS: Final = ("items", "derived_rows", "decisions", "added_rows")
RECEIPTS: Final = "read_receipts"
EXPORT_SECTIONS: Final = (*PERSON_SECTIONS, *USER_SECTIONS, RECEIPTS)


def sections_of(scope_type: str, *, per_user: bool) -> tuple[str, ...]:
    """The sections an export of `scope_type` holds, in answer order. `per_user`: a
    `speaker` export holds the per-user sections too."""
    if scope_type != "speaker":
        return (*USER_SECTIONS, RECEIPTS)
    return (*PERSON_SECTIONS, *(USER_SECTIONS if per_user else ()), RECEIPTS)


@dataclass(frozen=True, slots=True)
class Cursor:
    """Where one section's walk stands."""

    section: str
    after: dict[str, Any]  # the section's position, as its reader wrote it
    as_of: datetime  # the instant the first page answered as of (aware UTC)
    issued_at: int  # Unix seconds the page that issued it was served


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
    payload = {
        "section": cursor.section,
        "after": cursor.after,
        "as_of": as_aware_utc(cursor.as_of).isoformat(),
        "issued_at": cursor.issued_at,
    }
    return encode_bound_key(scope, json.dumps(payload, sort_keys=True, separators=(",", ":")))


def decode(text: str, scope: Sequence[str], *, now: float, ttl_s: int) -> Cursor:
    """The cursor `text` carries under `scope`. One issued for another scope, edited, or
    naming no section an export holds is refused as not issued; one sent more than
    `ttl_s` seconds after its page was served as expired."""
    key = decode_bound_key(text, scope)
    try:
        raw = json.loads(key)
        cursor = Cursor(
            section=str(raw["section"]),
            after=dict(raw["after"]),
            as_of=as_aware_utc(datetime.fromisoformat(str(raw["as_of"]))),
            issued_at=int(raw["issued_at"]),
        )
    except (KeyError, TypeError, ValueError):
        raise not_issued() from None
    if cursor.section not in EXPORT_SECTIONS:
        raise not_issued()
    if now - cursor.issued_at > ttl_s:
        raise ValidationError(
            f"This continuation expired {ttl_s} seconds after its page was served"
            " (search_page_ttl_s); start the export again from its first page.",
            reason="page_expired",
        )
    return cursor


__all__ = [
    "EXPORT_SECTIONS",
    "OP",
    "PERSON_SECTIONS",
    "RECEIPTS",
    "USER_SECTIONS",
    "Cursor",
    "cursor_scope",
    "decode",
    "encode",
    "sections_of",
]
