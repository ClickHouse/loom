"""Where a `conflicts.list` page ends within its version: the `row_cursor` it answers.

The listing is ordered by version, newest first, then by the rest of `loom.memory`'s sort
key after `org` (`ROW_ORDER`), which names one row of the table as read with `FINAL`: the
namespace the row is stored in (the namespace's own before its derived shadow), the
writer's agent, user and session, and the key. The entity pass re-emits the rows it
extracted from at one version, which can hold a person's kept version and the shared row
beside it under one id, so the version alone cannot say where a page cut inside it ends;
the next page starts after the row that the version and this position name.

The position is the last located row's, in the envelope `server.core.cursor_envelope`,
bound to the request's namespace and the version it goes with. It tells where the row is
stored only as the namespace's own or its shadow, so an answer never names a shadow, and a
position sent back can choose only between the two names the listing reads. Any
position reads only rows the caller reads: the statement applies the caller's label and
read scope beside it."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from typing import Any, Final

from server.core import cursor_envelope
from server.core.naming import shadow_of
from server.settings import settings

# The columns after the version that order a page's rows, as the statement sorts them.
ROW_ORDER = ("namespace", "agent", "user_id", "session_id", "memory_key")
# The position's fields after the one that says whether the row is stored in the shadow.
_TEXTS = ROW_ORDER[1:]
_CHECKS: Final = {
    "shadow": cursor_envelope.whole_to(1),
    **dict.fromkeys(_TEXTS, cursor_envelope.is_text),
}


def _request(namespace: str, version: int) -> str:
    """The digest a cursor is bound by: the namespace listed and the version it goes with."""
    return cursor_envelope.filters_digest({"namespace": namespace, "before_version": version})


def row_cursor(row: Mapping[str, Any], namespace: str) -> str:
    """The position of `row`, located by a listing of `namespace`, within its version."""
    position: dict[str, Any] = {"shadow": int(str(row["namespace"]) == shadow_of(namespace))}
    position |= {name: str(row[name]) for name in _TEXTS}
    return cursor_envelope.pack(position, _request(namespace, int(row["version"])))


def max_chars() -> int:
    """The longest row cursor decoded: the request-body limit (`max_request_bytes`, 0 for
    none), within which the transport has already read the body. Nothing else bounds the
    key and identity a position names."""
    return settings.max_request_bytes or sys.maxsize


def row_position(cursor: str, namespace: str, before_version: int) -> tuple[str, ...]:
    """The position `cursor` names, one value per `ROW_ORDER` column, for a listing of
    `namespace` sent with `before_version`. Refused as `cursor_envelope.unpack` refuses: a
    text that does not decode to a row position, or one made for another namespace or
    version, is the caller's error (422)."""
    fields = cursor_envelope.unpack(
        cursor,
        _CHECKS,
        _request(namespace, before_version),
        max_chars(),
        position=", ".join(_CHECKS),
    )
    stored = shadow_of(namespace) if fields["shadow"] else namespace
    return (stored, *(fields[name] for name in _TEXTS))
