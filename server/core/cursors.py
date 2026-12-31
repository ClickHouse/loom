"""Opaque keyset pagination cursors, shared by every paginated op
(audit.list, conversation.list, knowledge.list, grants.list, …).

The cursor encodes a (DateTime, str) keyset pair. The `extra` field is
whatever stable tiebreaker the caller paginates on — request_id,
msg_id, source_uri, etc. — to break ties when multiple rows share the
same timestamp.

A bound cursor (`encode_bound_cursor`) also names the scope it was issued
for, the op and the identity it lists, under a MAC keyed by the root
secret: it reads back only in that scope, and a position nobody issued is
refused. A bound cursor is readable: a list whose cursor may stand at a row its
caller is not served seals it instead (`seal_bound`), so the caller reads
nothing of the position or the scope, not even their length.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core.datetimes import as_aware_utc
from server.core.errors import ValidationError


def encode_cursor(ts: datetime, extra: str) -> str:
    """Opaque base64 of `<iso-ts>|<extra>` for keyset pagination."""
    raw = f"{ts.isoformat()}|{extra}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    """Reverse of `encode_cursor`. Returns (ts, extra).

    A cursor this module did not issue is the caller's error, not the
    server's: raises `ValidationError` (422), never a bare decode error the
    transport would answer as a 500."""
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        ts_str, _, extra = raw.partition("|")
        return datetime.fromisoformat(ts_str), extra
    except ValueError:
        raise ValidationError("cursor is not one this op issued") from None


def encode_bound_cursor(scope: Sequence[str], ts: datetime, extra: str) -> str:
    """`encode_cursor` bound to `scope` (the op name, then the identity it
    lists): base64 of `<mac>|<iso-ts>|<extra>`."""
    raw = f"{ts.isoformat()}|{extra}"
    return base64.urlsafe_b64encode(f"{_mac(scope, raw)}|{raw}".encode()).decode("ascii")


def decode_bound_cursor(cursor: str, scope: Sequence[str]) -> tuple[datetime, str]:
    """Reverse of `encode_bound_cursor` under the same `scope`. A cursor
    issued for another scope, edited, or not issued here is the caller's
    error: `ValidationError` (422)."""
    try:
        text = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        mac, _, raw = text.partition("|")
        ts_str, _, extra = raw.partition("|")
        if hmac.compare_digest(mac.encode(), _mac(scope, raw).encode()):
            return datetime.fromisoformat(ts_str), extra
    except ValueError:
        pass
    raise not_issued()


def encode_bound_key(scope: Sequence[str], key: str) -> str:
    """A bound cursor for a list in the order of one string key (a subject, a
    namespace name): base64 of `<mac>|<key>`."""
    return base64.urlsafe_b64encode(f"{_mac(scope, key)}|{key}".encode()).decode("ascii")


def decode_bound_key(cursor: str, scope: Sequence[str]) -> str:
    """Reverse of `encode_bound_key` under the same `scope`; anything else is the
    caller's error: `ValidationError` (422)."""
    try:
        mac, _, key = (
            base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8").partition("|")
        )
    except ValueError:
        raise not_issued() from None
    if not hmac.compare_digest(mac.encode(), _mac(scope, key).encode()):
        raise not_issued()
    return key


# A sealed cursor's position is padded to this many bytes, or to a multiple of it when
# longer, so the cursor's length does not tell the length of the position it holds. It is
# above the position that can be a row its caller is not served: an audit row's key, a
# namespace name of at most 128 characters, an event type, a time and a request id. A
# deleted-documents cursor holds an address, which has no bound, so its length grows with
# an address over about 990 bytes; that cursor stands at a row its caller is served.
_POSITION_BYTES = 1024  # not a setting: a bound above that key's text


def seal_bound(purpose: str, scope: Sequence[str], position: Any, carried: Any = None) -> str:
    """`position` (any JSON value: where the next page starts) bound to `scope` (the op,
    then what decides its rows), with `carried` (JSON its caller was answered, such as the
    instant a walk answers as of), sealed for `purpose` under the signing root
    (`secrets_at_rest.seal_handle`): every replica opens it, and its caller reads nothing
    of it. The sealed text holds the digest of `scope`, not its fields, and the position
    padded to `_POSITION_BYTES`, so the cursor's length tells nothing of either: only
    `carried` sets it."""
    from server.core.secrets_at_rest import seal_handle

    # Compact JSON never holds a newline, so one splits the parts.
    at = _json(position)
    text = f"{_scope_digest(scope)}{_json(carried)}\n{at}"
    return seal_handle(purpose, text + " " * (-len(at.encode()) % _POSITION_BYTES))


def open_bound(purpose: str, scope: Sequence[str], cursor: str) -> tuple[Any, Any]:
    """The position and the carried value `seal_bound` sealed for `purpose` under `scope`.
    Any other text (sealed for another purpose or scope, edited, or not sealed here) is the
    caller's error: `ValidationError` (422)."""
    from server.core.secrets_at_rest import open_sealed

    opened = open_sealed(purpose, cursor) or ""
    carried, _, at = opened[64:].partition("\n")
    if not hmac.compare_digest(opened[:64].encode(), _scope_digest(scope).encode()):
        raise not_issued()
    try:
        return json.loads(at), json.loads(carried)
    except ValueError:
        raise not_issued() from None


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _scope_digest(scope: Sequence[str]) -> str:
    """The 64 hex characters a sealed cursor binds its scope by, whatever its length."""
    return hashlib.sha256(_json(list(scope)).encode()).hexdigest()


def not_issued() -> ValidationError:
    """The refusal of a bound cursor that does not read back under its request: the
    scope differs, or the position it carries is not one the op wrote."""
    return ValidationError("cursor is not one this op issued for this request")


def sent_instant(at: datetime | None) -> str:
    """An instant of a request as a bound cursor's scope names it: the empty string
    for one not sent, so a continuation must repeat the bounds as first sent."""
    return "" if at is None else as_aware_utc(at).isoformat()


def _mac(scope: Sequence[str], raw: str) -> str:
    """The MAC of a position in `scope`, keyed by the root secret, which every
    process of a deployment holds; rotating it retires the cursors issued
    before."""
    from server.settings import settings

    key = hashlib.sha256(b"loom.cursor:" + str(settings.jwt_secret).encode()).digest()
    msg = json.dumps([*scope, raw], separators=(",", ":")).encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]
