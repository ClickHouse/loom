"""Where a `conflicts.list` page ends within its version: the `row_cursor` it answers.

The listing is ordered by version, newest first, then by the rest of `loom.memory`'s sort
key after `org` with the namespace last (`ROW_ORDER`), which names one row of the table as
read with `FINAL`: the writer's agent, user and session, the key, and the namespace the
row is stored in (the namespace's own before its derived shadow). So the order tells where
a row is stored only between two rows of one identity, a person's kept version beside its
shared row, which a reader of both is already served as two rows of one id. One write can
stamp several rows with one version: the entity pass re-emits the rows it extracted
entities from at the version it draws, and a speaker's erasure rewrites every writer's
live row of a decision key at one version (`decision_purge._untag`). So the version alone
cannot say where a page cut inside it ends; the next page starts after the row that the
version and this position name.

The position is the last located row's, in the envelope `server.core.cursor_envelope`,
bound to the request's namespace and the version it goes with. It tells where the row is
stored only as the namespace's own or its shadow, so an answer never names a shadow, and a
position sent back can choose only between the two names the listing reads. Whether a row
is stored in the shadow is no field an answer serves every reader, so the envelope is
sealed under the signing root (`secrets_at_rest.seal_handle`): the caller reads nothing of
it, and every replica opens it. Any position reads only rows the caller reads: the
statement applies the caller's label and read scope beside it."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from typing import Any, Final

from server.core import cursor_envelope
from server.core.errors import CursorInvalidError
from server.core.naming import shadow_of
from server.core.secrets_at_rest import open_sealed, seal_handle
from server.settings import settings

# The columns after the version that order a page's rows, as the statement sorts them.
ROW_ORDER = ("agent", "user_id", "session_id", "memory_key", "namespace")
# What a row cursor is sealed for: no other handle opens as one.
SEAL_PURPOSE: Final = "conflicts-row-cursor"
# The position's fields before the one that says whether the row is stored in the shadow.
_TEXTS = ROW_ORDER[:-1]
_CHECKS: Final = {
    "shadow": cursor_envelope.whole_to(1),
    **dict.fromkeys(_TEXTS, cursor_envelope.is_text),
}


def _digest(namespace: str, version: int) -> str:
    """The digest a cursor is bound by: the namespace listed and the version it goes with."""
    return cursor_envelope.filters_digest({"namespace": namespace, "before_version": version})


def row_cursor(row: Mapping[str, Any], namespace: str) -> str:
    """The position of `row`, located by a listing of `namespace`, within its version."""
    position: dict[str, Any] = {"shadow": int(str(row["namespace"]) == shadow_of(namespace))}
    position |= {name: str(row[name]) for name in _TEXTS}
    packed = cursor_envelope.pack(position, _digest(namespace, int(row["version"])))
    return seal_handle(SEAL_PURPOSE, packed)


def row_position(cursor: str, namespace: str, before_version: int) -> tuple[str, ...]:
    """The position `cursor` names, one value per `ROW_ORDER` column, for a listing of
    `namespace` sent with `before_version`. A text this server did not seal as a row
    cursor is the caller's error (422 `CURSOR_INVALID`), and the envelope it opens to is
    refused as `cursor_envelope.unpack` refuses: one that does not decode to a row
    position, or one made for another namespace or version. The longest cursor opened is
    the request-body limit (`max_request_bytes`, 0 for none), within which the transport
    has already read the body: nothing else bounds the key and identity a position names."""
    longest = settings.max_request_bytes or sys.maxsize
    opened = open_sealed(SEAL_PURPOSE, cursor) if len(cursor) <= longest else None
    if opened is None:
        raise CursorInvalidError(
            "Start again without a cursor. The cursor is not one this server answered."
        )
    # The sealed text bounded what was opened, so the envelope needs no bound of its own.
    fields = cursor_envelope.unpack(
        opened,
        _CHECKS,
        _digest(namespace, before_version),
        len(opened),
        position=", ".join(_CHECKS),
    )
    stored = shadow_of(namespace) if fields["shadow"] else namespace
    return (*(fields[name] for name in _TEXTS), stored)
