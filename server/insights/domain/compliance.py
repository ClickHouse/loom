"""The evidence pack's pure parts: its sections and file order, the window it covers, the
manifest and the signed note over the manifest's digest. No I/O.

A pack is a zip of JSON-lines files, one per section, then `manifest.json` (each file's
sha256 and size, the role and its fixed sentence, the window, the signing key and the key
history) and `manifest.sig`, a signed note whose body names the manifest's sha256.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

from server.core.errors import ValidationError

# The table of the export rows; tests/unit/test_compliance_window.py ties it to the file.
COMPLIANCE_EXPORTS_MIGRATION: Final = 357

# The sections a caller selects. "reads" is not one: `read_rows` alone adds its file, so the
# one option is "read-audit rows (off: the summary only)".
Section = Literal["audit", "reads_summary", "erasures"]
# File order in the pack: every Section, and "reads" after "reads_summary".
SECTIONS: Final[tuple[str, ...]] = ("audit", "reads_summary", "reads", "erasures")

Role = Literal["org_admin", "platform_admin"]

FORMAT: Final = "loom-evidence-pack/1"
SCOPE: Final = "caller_reach"
# One fixed sentence per role of what that role's reads leave out: the same bytes in every
# pack of the role, whatever the org holds.
MANIFEST_SENTENCES: Final[Mapping[Role, str]] = {
    "org_admin": (
        "This pack holds what an org admin's own reads return for the window. Those reads leave "
        "out restricted namespaces without the admin's direct grant and literal claim, and "
        "collections the admin holds no grant on."
    ),
    "platform_admin": (
        "This pack holds what a platform admin's own reads return for the window. Those reads "
        "leave out restricted namespaces other than repositories without the admin's direct "
        "grant and literal claim, bot ceilings and bot keys' uses aside, which are listed to "
        "platform admins as the bot registry lists them."
    ),
}
INTEGRITY_STATEMENT: Final = (
    "The manifest signature proves the files unaltered since export. The integrity of the "
    "audit history before export is Loom's checkpoint chain, checked by the operator's "
    "loom compliance verify-chain."
)
# Every entry's timestamp: no wall clock in the archive, so two exports of the same rows
# differ only in the manifest's `created_at` and its signature.
ZIP_TIME: Final = (1980, 1, 1, 0, 0, 0)
# Estimated JSON bytes per row of each file: the estimate's constants, not settings.
ROW_BYTES: Final[Mapping[str, int]] = {
    "audit": 220,
    "reads_summary": 160,
    "reads": 420,
    "erasures": 2048,
}

_UNITS: Final = ("KiB", "MiB", "GiB", "TiB")

WINDOW_INVALID: Final = (
    "The window ends at or before it starts. Send since before until; until is clamped to now."
)
WINDOW_TOO_WIDE: Final = (
    "The window spans {days} days; one pack covers at most {max_days} days"
    " (compliance_export_max_window_days). Export it in parts."
)


def files_of(sections: Collection[str], read_rows: bool) -> tuple[str, ...]:
    """The pack's sections in SECTIONS order: those selected, plus "reads" when read_rows."""
    return tuple(s for s in SECTIONS if s in sections or (s == "reads" and read_rows))


def readable_bytes(n: int) -> str:
    """'812 B', '812 KiB', '1.4 GiB': binary units, whole numbers below a MiB and one
    decimal from MiB up, as the size limit is set."""
    if n < 1024:
        return f"{n} B"
    value = float(n)
    for i, unit in enumerate(_UNITS):
        value /= 1024
        if value < 1024 or unit == _UNITS[-1]:
            return f"{value:.0f} {unit}" if i == 0 else f"{value:.1f} {unit}"
    raise AssertionError("unreachable")


@dataclass(frozen=True, slots=True)
class Window:
    since: datetime  # aware UTC, inclusive
    until: datetime  # aware UTC, exclusive


def _utc(at: datetime) -> datetime:
    return at.astimezone(UTC) if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _ms(at: datetime) -> datetime:
    return at.replace(microsecond=at.microsecond // 1000 * 1000)


def check_window(since: datetime, until: datetime, *, now: datetime, max_days: int) -> Window:
    """[since, until) in UTC with `until` clamped to `now`, both cut to the millisecond the
    manifest and the reads carry. ValidationError reason window_invalid when the clamped
    window is empty; reason window_too_wide, naming both sizes, when it spans more than
    `max_days` days."""
    since, now = _ms(_utc(since)), _ms(_utc(now))
    until = min(_ms(_utc(until)), now)
    if until <= since:
        raise ValidationError(WINDOW_INVALID, reason="window_invalid")
    span = until - since
    if span > timedelta(days=max_days):
        # Whole days, rounded up: a window a second past the limit names the next day.
        days = span.days + (1 if span % timedelta(days=1) else 0)
        raise ValidationError(
            WINDOW_TOO_WIDE.format(days=days, max_days=max_days),
            reason="window_too_wide",
            days=days,
            max_days=max_days,
        )
    return Window(since, until)


@dataclass(frozen=True, slots=True)
class PackFile:
    name: str
    sha256: str
    bytes: int


@dataclass(frozen=True, slots=True)
class Manifest:
    org: str
    window: Window
    role: Role
    sections: tuple[str, ...]
    read_rows: bool
    files: tuple[PackFile, ...]
    key_id: str
    key_history: tuple[tuple[str, str], ...]  # (kid, vkey), oldest first
    created_at: datetime


def iso(at: datetime) -> str:
    """ISO 8601 in UTC with milliseconds and a Z."""
    return _utc(at).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def manifest_bytes(m: Manifest) -> bytes:
    """The manifest as canonical JSON: sorted keys, no spaces, UTF-8 and one trailing
    newline, so its digest is the same wherever it is computed."""
    doc = {
        "format": FORMAT,
        "org": m.org,
        "window": {"since": iso(m.window.since), "until": iso(m.window.until)},
        "role": m.role,
        "scope": SCOPE,
        "scope_statement": MANIFEST_SENTENCES[m.role],
        "integrity_statement": INTEGRITY_STATEMENT,
        "sections": list(m.sections),
        "read_rows": m.read_rows,
        "files": [{"name": f.name, "sha256": f.sha256, "bytes": f.bytes} for f in m.files],
        "key_id": m.key_id,
        "key_history": [{"kid": kid, "vkey": vkey} for kid, vkey in m.key_history],
        "created_at": iso(m.created_at),
    }
    text = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return (text + "\n").encode()


def note_body(manifest_sha256: str) -> str:
    """The signed note's body over the manifest's digest."""
    return f"{FORMAT}\nsha256:{manifest_sha256}\n"
