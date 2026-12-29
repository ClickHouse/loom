"""The evidence pack's pure parts: its sections and file order, the window it covers, the
manifest and the signed note over the manifest's digest. No I/O.

A pack is a zip of JSON-lines files, one per section, then `manifest.json` (each file's
sha256 and size, the role and its fixed sentence, the window, the signing key and the key
history) and `manifest.sig`, a signed note whose body names the manifest's sha256.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Literal, NamedTuple

from server.core.datetimes import iso_utc_ms, to_whole_ms
from server.core.errors import ValidationError
from server.insights.domain.sql_surface_pg import dsn_parts
from server.settings.catalog import url_host

# The table of the export rows; tests/unit/test_compliance_window.py ties it to the file.
COMPLIANCE_EXPORTS_MIGRATION: Final = 358

# The sections a caller selects. "reads" is not one: `read_rows` alone adds its file, so the
# one option is "read-audit rows (off: the summary only)".
Section = Literal[
    "audit",
    "reads_summary",
    "erasures",
    "grants",
    "bots",
    "credentials",
    "governance",
    "residency",
    "canaries",
]
# File order in the pack: every Section, and "reads" after "reads_summary".
SECTIONS: Final[tuple[str, ...]] = (
    "audit",
    "reads_summary",
    "reads",
    "erasures",
    "grants",
    "bots",
    "credentials",
    "governance",
    "residency",
    "canaries",
)

# The role a pack is written for, as its manifest names it.
PackRole = Literal["org_admin", "platform_admin"]

FORMAT: Final = "loom-evidence-pack/1"
SCOPE: Final = "caller_reach"
# One fixed sentence per role of what that role's reads leave out: the same bytes in every
# pack of the role, whatever the org holds.
MANIFEST_SENTENCES: Final[Mapping[PackRole, str]] = {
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
    "audit": 235,
    "reads_summary": 160,
    "reads": 420,
    "erasures": 2048,
    "grants": 200,
    "bots": 300,
    "credentials": 400,
    "governance": 1024,  # a namespace in scope: its estimate reads no listing
    "residency": 8192,  # the whole file, whatever it holds: a statement and a few hosts
    "canaries": 300,
}


class Place(NamedTuple):
    """A place the deployment keeps or sends tenant data, as a residency row names it."""

    kind: str  # the row's kind: "provider", "store" or "telemetry"
    setting: str  # the setting, environment variable or dashboard page that places it
    key: Literal["host", "region"]
    value: str  # its host or region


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


def host_of(value: str) -> str:
    """The host a URL or a bare host names, as httpx sends to it (`url_host`): ASCII,
    lower-case, no trailing dot; '' for an unset or unreadable value. A bare IPv6 address
    is read whole, not as a host and a port. Never its user, password, port, path or
    query."""
    value = value.strip()
    if not value:
        return ""
    if "://" in value:
        return url_host(value)
    # Only brackets tell an IPv6 address from a host and its port.
    return url_host(f"//[{value}]" if value.count(":") > 1 and "[" not in value else f"//{value}")


def dsn_host(dsn: str) -> str:
    """The first host a libpq DSN (keywords or a URL) names, by `host`, else `hostaddr`, as
    `host_of` spells it; '' for none, an unreadable DSN and a Unix socket directory. A
    service file and PGHOST are not read. Never its user or password."""
    try:
        parts = dsn_parts(dsn)
    except ValueError:  # a URL's port that is no number
        return ""
    host = parts["host"] or parts.get("hostaddr", "").split(",")[0]
    return "" if host.startswith("/") else host_of(host)


def residency_rows(statement: str, places: Iterable[Place]) -> list[dict[str, str]]:
    """The residency file: the deployment's statement, then a row per place, sorted by
    kind, setting and value. A host that names nothing gives no row; a region is listed
    even empty, the region the provider SDK's own configuration then chooses."""
    found = {place for place in places if place.key == "region" or place.value}
    rows = [{"kind": p.kind, "setting": p.setting, p.key: p.value} for p in sorted(found)]
    return [{"kind": "statement", "statement": statement}, *rows]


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


# The unit the audit file's estimate is rounded up to. The estimate counts the rows the
# caller is not served too, so it is coarse: one MiB holds thousands of rows, and is small
# beside `compliance_export_max_bytes` (64 MiB at least).
AUDIT_ESTIMATE_UNIT: Final = 1 << 20


def whole_days(window: Window) -> Window:
    """`window` widened outward to whole UTC days: what the audit file's estimate counts
    over, so moving an end within a day tells nothing of a row's time."""
    day = timedelta(days=1)
    since = window.since.replace(hour=0, minute=0, second=0, microsecond=0)
    until = window.until.replace(hour=0, minute=0, second=0, microsecond=0)
    return Window(since, until if until == window.until else until + day)


def coarse_bytes(n: int) -> int:
    """`n` bytes rounded up to whole `AUDIT_ESTIMATE_UNIT`s, one at least: neither a row's
    size nor whether the window holds a row shows below a unit."""
    return max(1, -(-n // AUDIT_ESTIMATE_UNIT)) * AUDIT_ESTIMATE_UNIT


def _utc(at: datetime) -> datetime:
    return at.astimezone(UTC) if at.tzinfo is not None else at.replace(tzinfo=UTC)


def check_window(since: datetime, until: datetime, *, now: datetime, max_days: int) -> Window:
    """[since, until) in UTC with `until` clamped to `now`, both cut to the millisecond the
    manifest and the reads carry. ValidationError reason window_invalid when the clamped
    window is empty; reason window_too_wide, naming both sizes, when it spans more than
    `max_days` days."""
    since, now = to_whole_ms(_utc(since)), to_whole_ms(_utc(now))
    until = min(to_whole_ms(_utc(until)), now)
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
    role: PackRole
    sections: tuple[str, ...]
    read_rows: bool
    files: tuple[PackFile, ...]
    key_id: str
    key_history: tuple[tuple[str, str], ...]  # (kid, vkey), oldest first
    created_at: datetime


def manifest_bytes(m: Manifest) -> bytes:
    """The manifest as canonical JSON: sorted keys, no spaces, UTF-8 and one trailing
    newline, so its digest is the same wherever it is computed."""
    doc = {
        "format": FORMAT,
        "org": m.org,
        "window": {"since": iso_utc_ms(m.window.since), "until": iso_utc_ms(m.window.until)},
        "role": m.role,
        "scope": SCOPE,
        "scope_statement": MANIFEST_SENTENCES[m.role],
        "integrity_statement": INTEGRITY_STATEMENT,
        "sections": list(m.sections),
        "read_rows": m.read_rows,
        "files": [{"name": f.name, "sha256": f.sha256, "bytes": f.bytes} for f in m.files],
        "key_id": m.key_id,
        "key_history": [{"kid": kid, "vkey": vkey} for kid, vkey in m.key_history],
        "created_at": iso_utc_ms(m.created_at),
    }
    text = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return (text + "\n").encode()


def note_body(manifest_sha256: str) -> str:
    """The signed note's body over the manifest's digest."""
    return f"{FORMAT}\nsha256:{manifest_sha256}\n"
