"""A write held to the head its caller resolved.

memory.apply resolves its rows, then writes them one at a time. Each write lands only over
the version the call resolved: a write built from that head and laid over a newer one
would put the old value back, and a delete would remove a row nobody looked at. A head
that moved, or a key that holds no live row any more, is refused with one message,
whichever write noticed it.
"""

from __future__ import annotations

from typing import Any

from server.core.errors import PreconditionFailedError

ROW_CHANGED = "the row changed during the call"
# The refusal as a row's `detail` shows it (`errors.caller_text` of the 409).
ROW_CHANGED_DETAIL = f"{PreconditionFailedError.code}: {ROW_CHANGED}"
# A row of memory.apply's `target.rows` whose head carries another version than the
# one the caller named.
ROW_CHANGED_SINCE_PREVIEW_DETAIL = (
    f"{PreconditionFailedError.code}: the row changed since the preview"
)
# A row of `target.rows` whose key holds no live head under the call's identity: one
# text for a key never written, erased, tombstoned or held by another identity.
NO_LIVE_HEAD_DETAIL = "NOT_FOUND: no live memory of this key under this identity"


def assert_head_at(head: Any, version: int) -> None:
    """Raise the 409 unless `head`, the key's live head as a write read it, is `version`."""
    if head is None or head.version != version:
        raise PreconditionFailedError(ROW_CHANGED)
