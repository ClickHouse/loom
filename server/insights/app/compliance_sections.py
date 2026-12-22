"""The evidence pack's section readers. Each calls the read its section copies in-process,
as the current caller, so every row is scoped and masked as that read answers it; a reader
adds no filter of its own but the window. Each row is projected through `ALLOWLIST`, so a
field a read gains reaches no pack until it is listed here.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Mapping
from datetime import datetime, timedelta
from typing import Any, Final, Protocol

from server.auth.context import current_auth
from server.core.ch import get_client
from server.core.datetimes import as_aware_utc
from server.erasure.app import as_caller as erasures
from server.insights.api.models_audit import AuditListInput
from server.insights.api.models_reads import ReceiptRow
from server.insights.app.audit import handle_audit_list, org_wide_scope
from server.insights.app.reads import reads_scope, receipt_row
from server.insights.domain.compliance import ROW_BYTES, Window
from server.insights.store import compliance as store
from server.insights.store import receipts
from server.insights.store.receipts import ReadsScope

PAGE = 500  # not a setting: rows per read, the most audit.list and erasure.list page

# The receipt fields a pack leaves out: a content hash and the digest of the op's input.
READS_DROPPED: Final = frozenset({"content_sha256", "op_digest"})
_HASHED: Final = re.compile(r"sha256|digest|hash", re.IGNORECASE)
# The erasure receipt fields a pack leaves out: any hash or digest the status answers.
ERASURE_DROPPED: Final = frozenset(n for n in erasures.STATUS_FIELDS if _HASHED.search(n))

# The keys each section's rows keep, and under "<section>.<key>" those of a nested row.
ALLOWLIST: Final[dict[str, frozenset[str]]] = {
    "audit": frozenset({"ts", "event_type", "org", "namespace", "actor", "subject", "request_id"}),
    "reads_summary": frozenset(
        {"day", "namespace", "operation", "bot", "leg", "person", "receipts", "requests"}
    ),
    "reads": frozenset(ReceiptRow.model_fields) - READS_DROPPED,
    "erasures": erasures.STATUS_FIELDS - ERASURE_DROPPED,
    **{
        f"erasures.{name}": fields - ERASURE_DROPPED
        for name, fields in erasures.NESTED_FIELDS.items()
    },
}
# The nested maps of a name to a count of rows, kept with their integer values only.
COUNT_MAPS: Final = frozenset(f"erasures.{name}" for name in erasures.COUNT_MAPS)


def _nested(value: Any) -> bool:
    return isinstance(value, Mapping) or (
        isinstance(value, list) and any(isinstance(v, Mapping | list) for v in value)
    )


def project(section: str, row: Mapping[str, Any]) -> dict[str, Any]:
    """`row` with only the keys `ALLOWLIST[section]` names; a key outside it is dropped,
    never renamed. A nested object, or a list of them, under key k is projected through
    `ALLOWLIST[f"{section}.{k}"]`, recursively, and dropped when none is listed; a count
    map keeps its integer values. A list of plain values is kept as it is."""
    allowed = ALLOWLIST[section]
    out: dict[str, Any] = {}
    for key, value in row.items():
        if key not in allowed:
            continue
        path = f"{section}.{key}"
        if path in COUNT_MAPS:
            if isinstance(value, Mapping):
                out[key] = {
                    str(k): v
                    for k, v in value.items()
                    if isinstance(v, int) and not isinstance(v, bool)
                }
            elif value is None:
                out[key] = None
        elif not _nested(value):
            out[key] = value
        elif path in ALLOWLIST:
            if isinstance(value, Mapping):
                out[key] = project(path, value)
            else:
                out[key] = [project(path, v) for v in value if isinstance(v, Mapping)]
    return out


class SectionReader(Protocol):
    name: str

    async def estimate(self, org: str, window: Window) -> int:
        """Bytes the section's file is expected to hold."""
        ...

    def pages(self, org: str, window: Window) -> AsyncIterator[list[dict[str, Any]]]:
        """Pages of projected rows in the read's own order, at least one (empty when the
        window holds none); raises on any read failure."""
        ...


def _second_up(at: datetime) -> datetime:
    """`at` rounded up to a whole second: a receipt's `ts` holds whole seconds, so the
    rounded bound keeps exactly the rows the exact one keeps."""
    return at.replace(microsecond=0) + timedelta(seconds=1) if at.microsecond else at


class _Audit:
    """`audit.list` over the window with no namespace named: the org-wide view of every
    namespace the caller reads, newest first."""

    name = "audit"

    async def estimate(self, org: str, window: Window) -> int:
        scope = await org_wide_scope(org)
        if scope is None:
            return 0
        where, params = scope
        return await store.audit_estimate(org, where, params, window, row_bytes=ROW_BYTES["audit"])

    async def pages(self, org: str, window: Window) -> AsyncIterator[list[dict[str, Any]]]:
        cursor: str | None = None
        while True:
            sent = {
                "org": org,
                "since": window.since,
                "until": window.until,
                "limit": PAGE,
                "cursor": cursor,
            }
            out = await handle_audit_list(AuditListInput.model_validate(sent))
            yield [project("audit", r.model_dump(mode="json")) for r in out.rows]
            cursor = out.next_cursor
            if cursor is None:
                return


async def _reads_scope(org: str) -> ReadsScope | None:
    """The receipts the caller reads in the org, by the one rule `audit.reads` follows."""
    return await reads_scope(org, None, current_auth())


class _ReadsSummary:
    """The receipts `audit.reads` answers the caller over the window, counted by day,
    namespace, operation, bot, leg and person, oldest day first."""

    name = "reads_summary"

    async def estimate(self, org: str, window: Window) -> int:
        scope = await _reads_scope(org)
        if scope is None:
            return 0
        groups = await receipts.summary_estimate(
            org,
            scope,
            since=_second_up(window.since),
            until=_second_up(window.until),
            ch=get_client(),
        )
        return groups * ROW_BYTES["reads_summary"]

    async def pages(self, org: str, window: Window) -> AsyncIterator[list[dict[str, Any]]]:
        scope = await _reads_scope(org)
        if scope is None:
            yield []
            return
        any_page = False
        async for page in receipts.summary_page(
            org,
            scope,
            since=_second_up(window.since),
            until=_second_up(window.until),
            ch=get_client(),
        ):
            any_page = True
            yield [project("reads_summary", g) for g in page]
        if not any_page:
            yield []


class _Reads:
    """The receipts `audit.reads` answers the caller over the window, in each receipt
    table's key order, each page starting at the previous page's key."""

    name = "reads"

    async def estimate(self, org: str, window: Window) -> int:
        scope = await _reads_scope(org)
        if scope is None:
            return 0
        n = await receipts.count_window(
            org,
            scope,
            since=_second_up(window.since),
            until=_second_up(window.until),
            ch=get_client(),
        )
        return n * ROW_BYTES["reads"]

    async def pages(self, org: str, window: Window) -> AsyncIterator[list[dict[str, Any]]]:
        scope = await _reads_scope(org)
        if scope is None:
            yield []
            return
        after: receipts.ExportPosition | None = None
        while True:
            rows, after = await receipts.read_export_page(
                org,
                scope,
                "",
                {},
                since=_second_up(window.since),
                until=_second_up(window.until),
                after=after,
                limit=PAGE,
                ch=get_client(),
            )
            yield [project("reads", receipt_row(r).model_dump(mode="json")) for r in rows]
            if after is None:
                return


class _Erasures:
    """Each erasure `erasure.list` shows the caller, requested in the window, as
    `erasure.status` answers it: newest first."""

    name = "erasures"

    async def _ids(self, org: str, window: Window) -> AsyncIterator[list[str]]:
        cursor: str | None = None
        while True:
            rows, cursor = await erasures.requested_page(org, cursor=cursor, limit=PAGE)
            times = [(eid, as_aware_utc(at)) for eid, at in rows]
            yield [eid for eid, at in times if window.since <= at < window.until]
            # Newest first: a page that reached before the window ends the walk.
            if cursor is None or any(at < window.since for _, at in times):
                return

    async def estimate(self, org: str, window: Window) -> int:
        n = 0
        async for ids in self._ids(org, window):
            n += len(ids)
        return n * ROW_BYTES["erasures"]

    async def pages(self, org: str, window: Window) -> AsyncIterator[list[dict[str, Any]]]:
        async for ids in self._ids(org, window):
            page: list[dict[str, Any]] = []
            for erasure_id in ids:
                status = await erasures.status(erasure_id)
                if status is not None:
                    page.append(project("erasures", status))
            yield page


READERS: Final[dict[str, SectionReader]] = {
    "audit": _Audit(),
    "reads_summary": _ReadsSummary(),
    "reads": _Reads(),
    "erasures": _Erasures(),
}
