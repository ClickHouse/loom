"""The checks that prove a table and its database user meet the table contract, as
`loom-source-sync table-check` prints them and as each turn of a table source runs the
cheap ones before its first read. Each check judges what a statement answered and
answers a `Finding`; nothing here sends a statement.

The checks, in the order they run:

1. `profile`: the profile loads (`spec_check`).
2. `connect`: the origin answers the session's first statement.
3. `readonly`: the session's `readonly` setting is 2.
4. `grants`: every grant of the user, its roles' included, is a reader's (`grants`).
5. `columns`: each mapped column outside OBJECT_COLUMNS exists, of a type
   ADMITTED_TYPES names for it, and each other column a field profile keeps exists,
   whatever its type.
6. `object_columns`: each column of an object row a manifest maps, the optional
   `recording_link`, `started_at` and `participants` included, exists, of a type
   ADMITTED_TYPES names for it, such as an unsigned integer for `size_bytes`.
7. `access_columns`: a namespace profile reads from a table with no access column, or
   says it reads none (`acl_columns: ignore`).
8. `clock`: no row a listing names has an `updated_at` ahead of the table server's
   clock by more than CLOCK_SKEW_S, so a listing by time names every row.
9. `unique_id`: no two current rows a listing names share an id.
10. `snapshot_count`: a snapshot listing's count is the scope's `count()`.
11. `access_freshness`: how many per-document rows are served to nobody for an access
    list that is missing or older than the profile's lag; never a failure.
12. `object_endpoint`: a manifest's objects are read at hosts that resolve to an address
    the profile allows, with a credential file that reads.
13. `object_rows`: the sampled rows of a manifest match their objects, each read whole;
    a failed row's id and reason are a detail line of the one finding.

A turn runs 2 to 8 before its first read and 9 at the start of a full listing; a failure
ends the turn with the check's code (KIT_CODES). A failure's text names a column, a type,
a grant or a host, never a row's value or a user's name; only `object_rows` names a row,
by its id.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, NamedTuple

from .._syntax import escaped_for_terminal
from ..sync_types import ReaderCode
from .grants import review_grants
from .table_contract import ACCESS_COLUMNS, OBJECT_COLUMNS, row_mime

Status = Literal["PASS", "FAIL", "INFO"]

# The types each logical column may have, once `normalised`. `FixedString(*)` admits a
# FixedString of any length, and `Enum8(*)` an enum whose labels are body formats the
# contract names.
ADMITTED_TYPES: Final[Mapping[str, tuple[str, ...]]] = {
    "id": ("String",),
    "title": ("String", "Nullable(String)"),
    "body": ("String", "Nullable(String)"),
    "link": ("String", "Nullable(String)"),
    "updated_at": ("DateTime", "DateTime64(0)", "DateTime64(1)", "DateTime64(2)", "DateTime64(3)"),
    "date": ("DateTime", "DateTime64(3)", "Nullable(DateTime)", "Nullable(DateTime64(3))"),
    "revision": ("String", "UInt32", "UInt64", "Int64", "FixedString(*)"),
    "tags": ("Array(String)",),
    "deleted": ("UInt8", "Bool"),
    "private": ("UInt8", "Bool", "Nullable(UInt8)", "Nullable(Bool)"),
    "fresh_until": ("DateTime", "DateTime64(3)"),
    "container": ("String",),
    # Read as text; a NULL names no partition.
    "partition": ("String", "Nullable(String)", "UInt32", "UInt64", "Int64"),
    "acl_emails": ("Array(String)",),
    "acl_groups": ("Array(String)",),
    "acl_domains": ("Array(String)",),
    "acl_anyone": ("Bool", "UInt8"),
    "acl_checked_at": ("Nullable(DateTime64(3))", "DateTime64(3)"),
    "author": ("String",),
    "created_at": ("Nullable(DateTime64(3))", "DateTime64(3)", "DateTime"),
    "body_format": ("String", "Enum8(*)"),
    # A JSON array of link objects, as text.
    "links": ("String",),
    "facets": ("Map(String, Array(String))",),
    # The namespaces a row was produced from, and the run it derives from.
    "labels": ("Array(String)",),
    "derived_from_run": ("String",),
    # An object row's file: its `s3://` URI, media type, size and SHA-256 as 64 hex
    # digits, which the row read takes as text, and a recording's link, start and
    # participants as JSON text.
    "object_uri": ("String", "Nullable(String)"),
    "media_type": ("String", "Nullable(String)"),
    "size_bytes": ("UInt32", "UInt64", "Nullable(UInt32)", "Nullable(UInt64)"),
    "content_sha256": ("String", "Nullable(String)", "FixedString(64)"),
    "recording_link": ("String", "Nullable(String)"),
    "started_at": ("DateTime", "DateTime64(3)", "Nullable(DateTime)", "Nullable(DateTime64(3))"),
    "participants": ("String", "Nullable(String)"),
    # An issue thread's number, state, labels and author's email, and its comments and
    # field changes as JSON text (`table._ThreadColumns`).
    "thread_number": ("String", "Nullable(String)"),
    "thread_state": ("String", "Nullable(String)"),
    "thread_labels": ("Array(String)",),
    "thread_author_email": ("String", "Nullable(String)"),
    "thread_comments": ("String", "Nullable(String)"),
    "thread_events": ("String", "Nullable(String)"),
    # An email thread's mailbox and conversation id (`table._EmailThreadColumns`).
    "thread_mailbox": ("String", "Nullable(String)"),
    "thread_conversation_id": ("String", "Nullable(String)"),
}
# Not a setting: the skew a row's time may run ahead of the table server's clock, the
# one an access list's check time may run ahead of the server's.
CLOCK_SKEW_S: Final = 300
# The longest failure text a turn reports with its last commit.
DETAIL_CHARS: Final = 200
# The code a turn ends with when a check fails.
KIT_CODES: Final[Mapping[str, ReaderCode]] = {
    "readonly": "tool_not_allowed",
    "grants": "tool_not_allowed",
    "access_columns": "tool_not_allowed",
    "columns": "mapping_changed",
    "object_columns": "mapping_changed",
    "clock": "protocol",
    "unique_id": "protocol",
}
# `system.columns` lists a column only to a user that may select it, so a column it does
# not list may exist without a column-level grant to the user.
_UNLISTED = "missing or not granted to the user"

_ZONED = re.compile(r"DateTime\('[^']*'\)")
_ZONED64 = re.compile(r"DateTime64\((\d+),\s*'[^']*'\)")
_LOW_CARDINALITY = "LowCardinality("
_FIXED = re.compile(r"FixedString\(\d+\)")
_ENUM = re.compile(r"Enum8\((.*)\)")
_ENUM_LABEL = re.compile(r"'((?:[^'\\]|\\.)*)'\s*=\s*-?\d+")


class Finding(NamedTuple):
    """One check's verdict: `text` says what was found, naming a column, a type or a
    grant and never a value. A type or a grant is the origin's text, so each place that
    shows `text` escapes it (`escaped_for_terminal`). `details` are the lines under it,
    such as each failed row of `object_rows`, which no count of the checks reads."""

    check: str
    status: Status
    text: str
    details: tuple[str, ...] = ()

    def line(self) -> str:
        """The verdict's line, then each detail on an indented line of its own, which
        starts with no status."""
        shown = [f"{self.status} {self.check}: {escaped_for_terminal(self.text)}"]
        shown += [f"    {escaped_for_terminal(detail)}" for detail in self.details]
        return "\n".join(shown)


@dataclass(frozen=True)
class KitResult:
    """What a turn's checks found: passed, or the check that failed and its text, which
    a commit can always send."""

    passed: bool
    check: str = ""
    detail: str = ""

    @staticmethod
    def failed(found: Finding) -> KitResult:
        return KitResult(False, found.check, escaped_for_terminal(found.text)[:DETAIL_CHARS])


def normalised(found: str) -> str:
    """A type as ADMITTED_TYPES names it: without `LowCardinality(...)` and without the
    time zone of a `DateTime` or `DateTime64`."""
    text = _ZONED64.sub(r"DateTime64(\1)", _ZONED.sub("DateTime", found.strip()))
    while (start := text.find(_LOW_CARDINALITY)) >= 0:
        inner = end = start + len(_LOW_CARDINALITY)
        depth = 1
        while depth and end < len(text):
            depth += {"(": 1, ")": -1}.get(text[end], 0)
            end += 1
        if depth:
            return text  # unbalanced: a type no column has, admitted nowhere
        text = text[:start] + text[inner : end - 1] + text[end:]
    return text


def admitted(logical: str, found: str) -> bool:
    """Whether a column of type `found` may be mapped as `logical`."""
    kind = normalised(found)
    for allowed in ADMITTED_TYPES[logical]:
        if allowed == kind:
            return True
        if allowed == "FixedString(*)" and _FIXED.fullmatch(kind):
            return True
        if allowed == "Enum8(*)" and (enum := _ENUM.fullmatch(kind)):
            labels = _ENUM_LABEL.findall(enum.group(1))
            if labels and all(row_mime(label) is not None for label in labels):
                return True
    return False


def answered_count(value: object) -> int | None:
    """A `count()` a statement answered: a UInt64, which JSON writes as text by default;
    None for anything else."""
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return value if type(value) is int and value >= 0 else None


def _first_values(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    """Each row's first value: `SHOW GRANTS` answers one line a row, under a column named
    after the user."""
    return [str(next(iter(row.values()))) for row in rows if row]


def judge_readonly(rows: Sequence[Mapping[str, Any]]) -> Finding:
    found = rows[0].get("readonly") if len(rows) == 1 else None
    if found == "2":
        return Finding("readonly", "PASS", "the session's readonly is 2")
    shown = found if isinstance(found, str) and found.isdigit() and len(found) < 4 else "unknown"
    return Finding(
        "readonly", "FAIL", f"the session's readonly is {shown}; the user needs readonly = 2"
    )


def judge_grants(
    direct: Sequence[Mapping[str, Any]],
    final: Sequence[Mapping[str, Any]],
    roles: Sequence[Mapping[str, Any]],
) -> Finding:
    """The direct grants name the roles, FINAL adds what those roles grant, and the
    enabled roles carry the admin options of the whole chain: a write grant held through
    a role is refused too."""
    refused = review_grants(_first_values([*direct, *final]), roles)
    if refused is None:
        return Finding("grants", "PASS", "the user and its roles hold read grants only")
    return Finding("grants", "FAIL", refused.text())


def judge_columns(
    mapped: Mapping[str, str], described: Mapping[str, str], kept: Iterable[str]
) -> list[Finding]:
    """One FAIL for each column of `mapped` (logical name -> column) that `described`
    (column -> type) does not hold, or holds as a type ADMITTED_TYPES does not name for
    it, and for each column of `kept`, those a field profile reads besides, that it does
    not hold, whatever its type; one PASS when there is none. The columns of an object
    row (OBJECT_COLUMNS) are judged the same way under a check of their own,
    `object_columns`, which passes or fails apart. A table that shows no column at all
    fails once, naming why that is likely: `system.columns` lists the columns of a table
    only to a user that may read it."""
    if not described:
        return [
            Finding(
                "columns",
                "FAIL",
                f"none of the {len(mapped)} mapped columns is visible: the table is "
                "missing, or the user holds no SELECT on it",
            )
        ]
    plain = {k: v for k, v in mapped.items() if k not in OBJECT_COLUMNS}
    objects = {k: v for k, v in mapped.items() if k in OBJECT_COLUMNS}
    failed = _type_failures("columns", plain, described)
    others = sorted(set(kept) - set(mapped.values()))
    failed += [
        Finding("columns", "FAIL", f"kept column {column} is {_UNLISTED}")
        for column in others
        if column not in described
    ]
    besides = " besides the object columns" if objects else ""
    text = f"{len(plain)} mapped columns{besides} have admitted types"
    if others:
        text += ", and every other column the field profile keeps exists"
    findings = failed or [Finding("columns", "PASS", text)]
    if objects:
        objects_text = f"{len(objects)} object columns have admitted types"
        findings += _type_failures("object_columns", objects, described) or [
            Finding("object_columns", "PASS", objects_text)
        ]
    return findings


def _type_failures(
    check: str, mapped: Mapping[str, str], described: Mapping[str, str]
) -> list[Finding]:
    """A FAIL of `check` for each column of `mapped` that `described` does not hold, or
    holds as a type ADMITTED_TYPES does not name for it."""
    failed = []
    for logical, column in mapped.items():
        found = described.get(column)
        if found is None:
            failed.append(Finding(check, "FAIL", f"{logical} ({column}) is {_UNLISTED}"))
        elif not admitted(logical, found):
            allowed = ", ".join(ADMITTED_TYPES[logical])
            failed.append(
                Finding(check, "FAIL", f"{logical} ({column}) is {found}; admitted: {allowed}")
            )
    return failed


def judge_access_columns(access: str, acl_columns: str, described: Mapping[str, str]) -> Finding:
    """A namespace profile serves every copy to every reader of its namespace, so a table
    whose rows carry access columns would be read past them, unless the profile says it
    reads none."""
    present = [name for name in ACCESS_COLUMNS if name in described]
    if access == "namespace" and acl_columns != "ignore" and present:
        return Finding(
            "access_columns",
            "FAIL",
            f"acl_columns_present: the table has {', '.join(present)} and the profile "
            "declares access namespace",
        )
    if access == "per_document":
        text = "each row carries its own access list"
    elif present:
        text = "the profile reads none of the table's access columns"
    else:
        text = "the table has no access column"
    return Finding("access_columns", "PASS", text)


def judge_clock(rows: Sequence[Mapping[str, Any]]) -> Finding:
    if len(rows) != 1:
        return Finding("clock", "FAIL", "the newest updated_at could not be read")
    if rows[0].get("ok") in (1, True):
        return Finding(
            "clock",
            "PASS",
            f"the newest updated_at is within {CLOCK_SKEW_S} s of the table server's clock",
        )
    return Finding(
        "clock",
        "FAIL",
        f"the newest updated_at is ahead of the table server's clock by more than {CLOCK_SKEW_S} s",
    )


def judge_unique(rows: Sequence[Mapping[str, Any]]) -> Finding:
    found = rows[0] if len(rows) == 1 else {}
    rows_n, ids_n = answered_count(found.get("n")), answered_count(found.get("u"))
    if rows_n is None or ids_n is None:
        return Finding("unique_id", "FAIL", "the scope's rows and ids could not be counted")
    if rows_n > ids_n:
        repeated = rows_n - ids_n
        verb = "repeats" if repeated == 1 else "repeat"
        return Finding("unique_id", "FAIL", f"{repeated} of {rows_n} current rows {verb} an id")
    return Finding("unique_id", "PASS", f"no id repeats among {_rows(rows_n)}")


def judge_snapshot(listed: int | None, counted: int | None) -> Finding:
    if listed is None or counted is None:
        unread = "the listing's count" if listed is None else "count()"
        return Finding("snapshot_count", "FAIL", f"{unread} could not be read")
    if listed == counted:
        return Finding("snapshot_count", "PASS", f"the listing's count and count() agree: {listed}")
    return Finding(
        "snapshot_count",
        "FAIL",
        f"the listing's count {listed} differs from count() {counted}",
    )


def judge_freshness(rows: Sequence[Mapping[str, Any]], lag_s: int) -> Finding:
    found = rows[0] if len(rows) == 1 else {}
    missing, stale = answered_count(found.get("missing")), answered_count(found.get("stale"))
    if missing is None or stale is None:
        return Finding("access_freshness", "INFO", "the rows' check times could not be counted")
    have = "has" if missing == 1 else "have"
    are = "is" if stale == 1 else "are"
    return Finding(
        "access_freshness",
        "INFO",
        f"{_rows(missing)} {have} no check time and {stale} {are} past {lag_s} s; they are "
        "served to nobody",
    )


def judge_endpoint(
    hosts: Sequence[str], refused: Sequence[str], *, credential_read: bool
) -> Finding:
    """`object_endpoint`: each of `hosts` resolves to an address the profile allows but
    those of `refused`, and the credential file reads when `credential_read`."""
    failed = []
    if refused:
        verb = "resolves" if len(refused) == 1 else "resolve"
        failed.append(f"{', '.join(refused)} {verb} to no allowed address")
    if not credential_read:
        failed.append("the credential file cannot be read")
    if failed:
        return Finding("object_endpoint", "FAIL", "; ".join(failed))
    named = (
        f"{hosts[0]} resolves to an allowed address"
        if len(hosts) == 1
        else f"the {len(hosts)} bucket hosts resolve to allowed addresses"
    )
    return Finding("object_endpoint", "PASS", f"{named}, and the credential file reads")


def judge_object_rows(
    matched: int,
    failed: Sequence[tuple[str, str]],
    unread: int,
    read: int,
    max_bytes: int,
    *,
    late: int = 0,
) -> Finding:
    """`object_rows`, over `matched` rows that match their objects, the `failed` rows by
    id and reason, `unread` rows whose objects `max_bytes` left unread and `late` rows
    the check's time ran out before, `read` bytes read. A failed row, which has a detail
    line, or a late one fails the check: the store or the table answered slower than a
    turn plans for, and a turn would cut such reads too. Else a row that matched passes
    it, and the byte bound alone, or a table with no current row, is an INFO, which
    counts neither way. The rows left unread or late are named in each."""
    shown = []
    if failed:
        shown.append(f"{len(failed)} of {_rows(matched + len(failed))} failed")
    elif matched:
        agree = "matches its object" if matched == 1 else "match their objects"
        shown.append(f"{_rows(matched)} {agree} ({_size(read)} read)")
    shown += [
        f"{_rows(n)} not fetched: {why}"
        for n, why in ((unread, f"past --max-bytes {_size(max_bytes)}"), (late, "out of time"))
        if n
    ]
    status: Status = "FAIL" if failed or late else "PASS" if matched else "INFO"
    details = tuple(f"{document_id}: {reason}" for document_id, reason in failed)
    text = "; ".join(shown) or "the table has no current row to check"
    return Finding("object_rows", status, text, details)


def _rows(n: int) -> str:
    """`n` with the noun that agrees with it."""
    return f"{n} row" if n == 1 else f"{n} rows"


def _size(n: int) -> str:
    """`n` bytes in the largest binary unit it reaches, to a tenth at most."""
    for unit, scale in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if n >= scale:
            return f"{n / scale:.1f}".removesuffix(".0") + f" {unit}"
    return f"{n} B"


__all__ = [
    "ADMITTED_TYPES",
    "CLOCK_SKEW_S",
    "DETAIL_CHARS",
    "KIT_CODES",
    "Finding",
    "KitResult",
    "admitted",
    "answered_count",
    "judge_access_columns",
    "judge_clock",
    "judge_columns",
    "judge_endpoint",
    "judge_freshness",
    "judge_grants",
    "judge_object_rows",
    "judge_readonly",
    "judge_snapshot",
    "judge_unique",
    "normalised",
]
