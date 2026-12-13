"""The cursors of the agent-use reads that page: a position in the read's order and the
end of the window page 1 read, in the envelope that binds them to the request's filters
(`server.core.cursor_envelope`). Pure: no I/O.

A cursor is `{"v": 1, ..., "until": <ms since epoch>, "f": <the filters digest>}`. It
holds a position, never a scope: the namespaces and the sessions a page may read are
worked out from the token on every page, so a forged position reads nothing its caller
could not.

`code.agent_sessions` pages by keyset: `"at"`, the last listed session's last activity in
milliseconds, and `"sid"`, its id, the two columns its statement orders by.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core.cursor_envelope import filters_digest, is_text, pack, unpack, whole_to
from server.core.datetimes import as_aware_utc

# The longest text read as a cursor: an issued one holds a session id of at most 128
# characters plus about 150; a longer text is refused before it is decoded.
MAX_CURSOR_CHARS = 4096  # not a setting: it bounds what is decoded, and tunes nothing
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MS = timedelta(milliseconds=1)
# The last millisecond a DateTime64(3) holds.
_LAST_MS = (datetime(2299, 12, 31, 23, 59, 59, 999000, tzinfo=UTC) - _EPOCH) // _MS


def _ms(at: datetime) -> int:
    return (as_aware_utc(at) - _EPOCH) // _MS


def _instant(ms: int) -> datetime:
    return _EPOCH + timedelta(milliseconds=ms)


@dataclass(frozen=True, slots=True)
class Keyset:
    """A position in a list ordered by (last activity, session id), newest first, and the
    end of the window its page 1 read."""

    at: datetime
    sid: str
    until: datetime


# The fields of a keyset cursor, each with the check its value passes.
_KEYSET = {"at": whole_to(_LAST_MS), "sid": is_text, "until": whole_to(_LAST_MS)}


def encode_keyset(position: Keyset, filters: Mapping[str, Any]) -> str:
    fields = {"at": _ms(position.at), "sid": position.sid, "until": _ms(position.until)}
    return pack(fields, filters_digest(filters))


def decode_keyset(cursor: str, filters: Mapping[str, Any]) -> Keyset:
    """The position `cursor` names, for a request with `filters`. A refused cursor is
    never read as page 1."""
    fields = unpack(
        cursor,
        _KEYSET,
        filters_digest(filters),
        MAX_CURSOR_CHARS,
        position="a time, a session id and the end of its window",
    )
    return Keyset(at=_instant(fields["at"]), sid=fields["sid"], until=_instant(fields["until"]))
