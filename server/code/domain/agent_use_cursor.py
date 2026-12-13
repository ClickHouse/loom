"""The cursors of the agent-use reads that page: a position in the read's order, the end
of the window page 1 read, and a digest of the request's filters. Pure: no I/O.

A cursor is URL-safe base64 of JSON: `{"v": 1, ..., "until": <ms since epoch>, "f": <the
filters digest>}`. It holds a position, never a scope: the namespaces and the sessions a
page may read are worked out from the token on every page, so a forged position reads
nothing its caller could not. It carries no secret and no signature for the same reason.

`code.agent_sessions` pages by keyset: `"at"`, the last listed session's last activity in
milliseconds, and `"sid"`, its id, the two columns its statement orders by.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, TypeGuard

from server.core.datetimes import as_aware_utc
from server.core.errors import (
    CursorFiltersChangedError,
    CursorInvalidError,
    CursorVersionUnknownError,
)
from server.knowledge.domain.search_cursor import filters_digest

CURSOR_VERSION = 1
# The longest text read as a cursor: an issued one holds a session id of at most 128
# characters plus about 150; a longer text is refused before it is decoded.
MAX_CURSOR_CHARS = 4096  # not a setting: it bounds what is decoded, and tunes nothing
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MS = timedelta(milliseconds=1)
# The last millisecond a DateTime64(3) holds.
_LAST_MS = (datetime(2299, 12, 31, tzinfo=UTC) - _EPOCH) // _MS
_RESTART = "Start again without a cursor."


def _ms(at: datetime) -> int:
    return (as_aware_utc(at) - _EPOCH) // _MS


def _instant(ms: int) -> datetime:
    return _EPOCH + timedelta(milliseconds=ms)


def _whole(value: object) -> TypeGuard[int]:
    """Whether `value` is a millisecond a DateTime64(3) holds; a JSON boolean is none."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _LAST_MS


def _pack(fields: Mapping[str, Any], filters: Mapping[str, Any]) -> str:
    whole = {"v": CURSOR_VERSION, **fields, "f": filters_digest(dict(filters))}
    raw = json.dumps(whole, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _unpack(cursor: str, names: frozenset[str], filters: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of `cursor` once it is a text this op issued, of this version, holding
    exactly `names` besides `v`, `until` and `f`, made for `filters` (the digest reads
    each list as a set). Each refusal has its own code and says the fix first."""
    if len(cursor) > MAX_CURSOR_CHARS:
        raise CursorInvalidError(f"{_RESTART} The cursor is too long to be one.")
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        fields = json.loads(raw.decode())
    except (binascii.Error, ValueError):  # not base64, not UTF-8 or not JSON
        raise CursorInvalidError(f"{_RESTART} The cursor cannot be decoded.") from None
    if not isinstance(fields, dict):
        raise CursorInvalidError(f"{_RESTART} The cursor cannot be decoded.")
    version = fields.get("v")
    if isinstance(version, int) and not isinstance(version, bool) and version != CURSOR_VERSION:
        raise CursorVersionUnknownError(
            f"{_RESTART} The cursor is of version {version}, which this server does not read."
        )
    if (
        set(fields) != names | {"v", "until", "f"}
        or isinstance(version, bool)
        or version != CURSOR_VERSION
        or not _whole(fields["until"])
        or not isinstance(fields["f"], str)
    ):
        raise CursorInvalidError(f"{_RESTART} The cursor does not name a position.")
    if fields["f"] != filters_digest(dict(filters)):
        raise CursorFiltersChangedError(
            "Send the filters the cursor was made with, or start again without it. The "
            "cursor names a position in the result of other filters."
        )
    return fields


@dataclass(frozen=True, slots=True)
class Keyset:
    """A position in a list ordered by (last activity, session id), newest first, and the
    end of the window its page 1 read."""

    at: datetime
    sid: str
    until: datetime


_KEYSET = frozenset({"at", "sid"})


def encode_keyset(position: Keyset, filters: Mapping[str, Any]) -> str:
    fields = {"at": _ms(position.at), "sid": position.sid, "until": _ms(position.until)}
    return _pack(fields, filters)


def decode_keyset(cursor: str, filters: Mapping[str, Any]) -> Keyset:
    """The position `cursor` names, for a request with `filters`. A refused cursor is
    never read as page 1."""
    fields = _unpack(cursor, _KEYSET, filters)
    at, sid = fields["at"], fields["sid"]
    if not _whole(at) or not isinstance(sid, str):
        raise CursorInvalidError(
            f"{_RESTART} The cursor does not name a position: a time and a session id."
        )
    return Keyset(at=_instant(at), sid=sid, until=_instant(fields["until"]))
