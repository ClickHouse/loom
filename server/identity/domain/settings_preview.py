"""The one `preview_sha256` of a `namespace.register` or `collection.settings_set` call
that changes a previewed setting (the attribution opt-out list, the default label or the
bots a namespace works for): the dry run answers it, and the call that sends it back
confirms every previewed change of the call at once. Both parts are planned before the
call answers or writes, and compared here once. Pure."""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Protocol

from server.core.errors import PreconditionFailedError
from server.core.hashing import sha256_value

_STALE = "The namespace changed since the dry run; run it again and confirm the new counts."


class _Fields(Protocol):
    dry_run: bool
    preview_sha256: str | None


@dataclass(frozen=True, slots=True)
class Verdict:
    """The call's value, and whether the call answers its previews and writes nothing."""

    value: str
    dry_run: bool

    @property
    def shown(self) -> str:
        """What each preview of the answer carries: the value to confirm, '' once written."""
        return self.value if self.dry_run else ""


def sha256(*, attribution: str = "", labels: str = "") -> str:
    """The call's `preview_sha256` over the hash of each previewed part ('' for a part the
    call does not change)."""
    return sha256_value({"attribution": attribution, "labels": labels})


def judge(input: _Fields, *, attribution: str = "", labels: str = "") -> Verdict:
    """The call's verdict over the hash of each part it changes: a dry run, or a change
    sent without `preview_sha256`, answers the previews; a value other than the one the
    parts hash to now refuses the call whole, 409 `preview_changed`."""
    value = sha256(attribution=attribution, labels=labels)
    needed = bool(attribution or labels)
    if input.dry_run or (needed and input.preview_sha256 is None):
        return Verdict(value, dry_run=True)
    if needed and not hmac.compare_digest(str(input.preview_sha256), value):
        raise PreconditionFailedError(_STALE, reason="preview_changed")
    return Verdict(value, dry_run=False)


__all__ = ["Verdict", "judge", "sha256"]
