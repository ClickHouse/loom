"""The evidence pack's section readers. Each calls the read its section copies in-process,
as the current caller, so every row is scoped and masked as that read answers it; a reader
adds no filter of its own but the window. The one exception is `canaries`, which reads the
deployment's security canary rows from their store, for a platform admin alone. Each row is
projected through `ALLOWLIST`: the audit and canary rows' keys are listed by hand, so a
field `audit.list` or the canary store gains reaches no pack until it is listed here; the
receipts and erasure receipts keep their models' fields less the dropped hash fields, so a
field those models gain reaches every pack, and `tests/unit/test_compliance_allowlist.py`
refuses any name that reads as a hash, secret or content.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from datetime import datetime
from typing import Any, Final, Protocol

from server.auth.context import current_auth
from server.auth.jwt import AuthInfo
from server.core.ch import get_client
from server.core.datetimes import as_aware_utc, iso_utc_ms
from server.erasure.app import as_caller as erasures
from server.insights.api.models_reads import ReceiptRow
from server.insights.app.audit import org_wide_pages, org_wide_scope
from server.insights.app.reads import reads_scope, receipt_row, whole_second
from server.insights.domain.compliance import ROW_BYTES, PackRole, Window
from server.insights.store import compliance as store
from server.insights.store import receipts
from server.insights.store import security_canary as canary_store
from server.insights.store.receipts import ReadsScope
from server.operations.base import Role
from server.settings import settings

PAGE = 500  # not a setting: rows per receipt or erasure read, the most an erasure.list page
# not a setting: rows per audit statement. A page reads its month's rows older than its
# keyset, so a month of m rows costs about m**2 / (2 * AUDIT_PAGE) rows read.
AUDIT_PAGE = 5_000
STATUS_READS = 4  # not a setting: erasure.status reads of one page in flight at once
PAGE_CANARIES = 1000  # not a setting: canary rows per keyset read

# The receipt fields a pack leaves out: a content hash and the digest of the op's input.
READS_DROPPED: Final = frozenset({"content_sha256", "op_digest"})
_HASHED: Final = re.compile(r"sha256|digest|hash", re.IGNORECASE)
# The erasure receipt fields a pack leaves out: any hash or digest the status answers.
ERASURE_DROPPED: Final = frozenset(n for n in erasures.STATUS_FIELDS if _HASHED.search(n))

# The keys each section's rows keep, and under "<section>.<key>" those of a nested row.
ALLOWLIST: Final[dict[str, frozenset[str]]] = {
    "audit": frozenset(
        {"ts", "event_type", "org", "namespace", "actor", "subject", "request_id", "mirror"}
    ),
    "reads_summary": frozenset(
        {"day", "namespace", "operation", "bot", "leg", "person", "receipts", "requests"}
    ),
    "reads": frozenset(ReceiptRow.model_fields) - READS_DROPPED,
    "erasures": erasures.STATUS_FIELDS - ERASURE_DROPPED,
    "canaries": frozenset({"round_id", "check", "result", "detail", "started_at", "ended_at"}),
    **{
        f"erasures.{name}": fields - ERASURE_DROPPED
        for name, fields in erasures.NESTED_FIELDS.items()
    },
}
# The nested maps of a name to a count of rows, kept with their integer values only.
COUNT_MAPS: Final = frozenset(f"erasures.{name}" for name in erasures.COUNT_MAPS)


def role_of(auth: AuthInfo | None) -> PackRole:
    """The role a pack is written for: a platform admin's, or the auth-off single user's,
    or an org admin's."""
    return "platform_admin" if auth is None or auth.has_role(Role.PLATFORM_ADMIN) else "org_admin"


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

    def pages(self, org: str, window: Window) -> AsyncGenerator[list[dict[str, Any]], None]:
        """Pages of projected rows in the read's own order, at least one (empty when the
        window holds none); raises on any read failure. The first page is read before the
        stream starts, while the files before it are still to be written: a reader holds
        no statement open across it."""
        ...


class _Audit:
    """`audit.list` over the window with no namespace named: the org-wide view of every
    namespace the caller reads, newest first. Read a calendar month at a time: a month is
    the table's partition, so a page re-reads only its own month's older rows, never the
    window's."""

    name = "audit"

    async def estimate(self, org: str, window: Window) -> int:
        scope = await org_wide_scope(org)
        if scope is None:
            return 0
        where, params = scope
        return await store.audit_estimate(org, where, params, window, row_bytes=ROW_BYTES["audit"])

    async def pages(self, org: str, window: Window) -> AsyncGenerator[list[dict[str, Any]], None]:
        scope = await org_wide_scope(org)
        if scope is None:
            yield []
            return
        for lo, hi in reversed(receipts.months(window.since, window.until)):
            async for page in org_wide_pages(org, scope, since=lo, until=hi, limit=AUDIT_PAGE):
                yield [project("audit", r.model_dump(mode="json")) for r in page]


async def _reads_scope(org: str) -> ReadsScope | None:
    """The receipts the caller reads in the org, by the one rule `audit.reads` follows."""
    return await reads_scope(org, None)


class _ReadsSummary:
    """The receipts `audit.reads` answers the caller over the window, counted by day,
    namespace, operation, bot, leg and person, oldest day first. Each month is one streamed
    statement, so the first page is empty once the scope resolves: a month's statement
    opens only when its file is written, never held open while the files before it stream.
    The plan's estimate has read the same scope over the same window."""

    name = "reads_summary"

    async def estimate(self, org: str, window: Window) -> int:
        scope = await _reads_scope(org)
        if scope is None:
            return 0
        groups = await receipts.summary_estimate(
            org,
            scope,
            since=whole_second(window.since),
            until=whole_second(window.until),
            ch=get_client(),
        )
        return groups * ROW_BYTES["reads_summary"]

    async def pages(self, org: str, window: Window) -> AsyncGenerator[list[dict[str, Any]], None]:
        scope = await _reads_scope(org)
        yield []
        if scope is None:
            return
        summary = receipts.summary_page(
            org,
            scope,
            since=whole_second(window.since),
            until=whole_second(window.until),
            ch=get_client(),
        )
        # Closed with this reader, so a pack cut mid-month gives its statement back now.
        async with aclosing(summary) as pages:
            async for page in pages:
                yield [project("reads_summary", g) for g in page]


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
            since=whole_second(window.since),
            until=whole_second(window.until),
            ch=get_client(),
        )
        return n * ROW_BYTES["reads"]

    async def pages(self, org: str, window: Window) -> AsyncGenerator[list[dict[str, Any]], None]:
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
                since=whole_second(window.since),
                until=whole_second(window.until),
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

    async def _ids(self, org: str, window: Window) -> AsyncGenerator[list[str], None]:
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

    async def _batches(self, org: str, window: Window) -> AsyncGenerator[list[str], None]:
        """The ids `_ids` lists, the first `STATUS_READS` of them alone: the probe reads
        that batch, enough to prove the read, and the rest as the file is written."""
        first = True
        async for ids in self._ids(org, window):
            if first:
                first = False
                yield ids[:STATUS_READS]
                ids = ids[STATUS_READS:]
            if ids:
                yield ids

    async def pages(self, org: str, window: Window) -> AsyncGenerator[list[dict[str, Any]], None]:
        gate = asyncio.Semaphore(STATUS_READS)

        async def status(erasure_id: str) -> dict[str, Any] | None:
            async with gate:
                return await erasures.status(erasure_id)

        async for ids in self._batches(org, window):
            # Read side by side, kept in the list's order; one failure cancels the rest.
            async with asyncio.TaskGroup() as reads:
                found = [reads.create_task(status(i)) for i in ids]
            yield [project("erasures", s) for t in found if (s := t.result()) is not None]


class _Canaries:
    """The deployment's security canary rounds started in the window, those of
    `security_canary_org` whatever org the pack is of, in the table's key order, each page
    after the previous page's last key: what a platform admin reads of the canary. An org
    admin's pack holds one empty page, the same in every org admin's pack.

    The rows are read from this server's store, which holds them only on the cell that
    takes security_canary_org's work, where the rounds run: a pack exported on another
    cell holds an empty page."""

    name = "canaries"

    @staticmethod
    def _org() -> str:
        """The canary org whose rounds the caller reads, as the pack's role says: the
        platform admin's; '' for an org admin."""
        if role_of(current_auth()) != "platform_admin":
            return ""
        return settings.security_canary_org

    async def estimate(self, org: str, window: Window) -> int:
        canary_org = self._org()
        if not canary_org:
            return 0
        n = await canary_store.count_between(canary_org, window.since, window.until)
        return n * ROW_BYTES["canaries"]

    async def pages(self, org: str, window: Window) -> AsyncGenerator[list[dict[str, Any]], None]:
        canary_org = self._org()
        if not canary_org:
            yield []
            return
        after: tuple[datetime, str, str] | None = None
        while True:
            rows = await canary_store.results_between(
                canary_org, window.since, window.until, after=after, limit=PAGE_CANARIES
            )
            yield [project("canaries", _canary_row(r)) for r in rows]
            if len(rows) < PAGE_CANARIES:
                return
            last = rows[-1]
            after = (last["started_at"], str(last["round_id"]), str(last["check"]))


def _canary_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """A canary row with its times in the pack's time format, as JSON values."""
    return {
        **row,
        "started_at": iso_utc_ms(row["started_at"]),
        "ended_at": iso_utc_ms(row["ended_at"]),
    }


READERS: Final[dict[str, SectionReader]] = {
    "audit": _Audit(),
    "reads_summary": _ReadsSummary(),
    "reads": _Reads(),
    "erasures": _Erasures(),
    "canaries": _Canaries(),
}
