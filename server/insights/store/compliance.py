"""Every statement of the evidence pack's own: the export rows of `loom.compliance_exports`
(one version per state an export reaches) and the audit section's size estimate. The rows
hold ids, the window, sizes and the manifest's digest, never pack content."""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from server.core import audit_label
from server.core.ch import own_write_reads
from server.core.datetimes import to_naive_utc_second
from server.core.repo_base import _CHClient, _default_client
from server.erasure.domain.failure_reason import CUT_EVENTS
from server.insights.domain.compliance import Window
from server.knowledge.domain.removals import ONE_DOCUMENT_EVENTS

TABLE: Final = "loom.compliance_exports"
_COLUMNS: Final = (
    "org, export_id, actor, window_start, window_end, sections, state, bytes, "
    "manifest_sha256, key_id, error, created_at, version"
)

_last_version = 0


def _version() -> int:
    """A version above every one this process wrote: one export's rows follow each other
    within the same nanosecond on a coarse clock."""
    global _last_version
    _last_version = max(time.time_ns(), _last_version + 1)
    return _last_version


def row(
    org: str,
    export_id: str,
    *,
    actor: str,
    window: Window,
    sections: Sequence[str],
    state: str,
    created_at: datetime,
    bytes_: int = 0,
    manifest_sha256: str = "",
    key_id: str = "",
    error: str = "",
) -> dict[str, Any]:
    """One version of an export's row. `created_at` is the export's start, the same in
    every version."""
    return {
        "org": org,
        "export_id": export_id,
        "actor": actor,
        "window_start": to_naive_utc_second(window.since),
        "window_end": to_naive_utc_second(window.until),
        "sections": list(sections),
        "state": state,
        "bytes": int(bytes_),
        "manifest_sha256": manifest_sha256,
        "key_id": key_id,
        "error": error,
        "created_at": created_at,
        "version": _version(),
    }


async def insert(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    ch = ch or _default_client()
    await ch.insert(TABLE, list(rows))


async def running(org: str, *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The org's exports whose last version is `running`, read past replica lag: the
    export that asks holds the org's lease, so no other export of the org is live."""
    ch = ch or _default_client()
    with own_write_reads():
        return await ch.query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL"
            " WHERE org = {org:String} AND state = 'running'"
            " ORDER BY export_id LIMIT 1000",
            params={"org": org},
        )


async def fail_running(org: str, *, reason: str, ch: _CHClient | None = None) -> int:
    """Write each `running` export of the org `failed` with `reason`; returns how many.
    Each new version is above the row's own, which another replica's clock may have put
    ahead of this one's."""
    ch = ch or _default_client()
    rows = await running(org, ch=ch)
    if rows:
        await insert(
            [
                {
                    **r,
                    "state": "failed",
                    "error": reason,
                    "version": max(_version(), int(r["version"]) + 1),
                }
                for r in rows
            ],
            ch=ch,
        )
    return len(rows)


async def audit_estimate(
    org: str,
    scope_where: str,
    scope_params: dict[str, Any],
    window: Window,
    *,
    row_bytes: int,
    ch: _CHClient | None = None,
) -> int:
    """Bytes the audit section is expected to hold: the rows `audit.list` reads over the
    window in the caller's scope that carry no labels and name no one document, each
    `row_bytes` plus the mean length of the subjects among them that every reader is
    served as stored. A row whose subject names labels (`audit_label.FIELD`, the test
    `audit_label.served` makes), and a row that names one document of its namespace
    (`removals.ONE_DOCUMENT_EVENTS`), which the caller's scope of that namespace decides
    (`removal_audit.documents_served`), can be one the caller is not served, so the
    estimate counts none of them, nor any row whose subject names
    `audit_label.PER_ITEM_REVIEW`, which a per-item decision's review sets and which,
    with no item entry, no caller is served; a row of `CUT_EVENTS` is served, but its
    subject can be cut for the caller (an erasure's counts, a copy's source), so it counts
    and its stored length adds nothing. The estimate thus depends on no row and no part of
    a subject a caller can be refused; a section of such rows the caller reads, or of cut
    subjects longer than the mean, is larger, and the stream's size cap stops it."""
    ch = ch or _default_client()
    found = await ch.query_one(
        "SELECT count() AS n,"
        " countIf(event_type NOT IN {cut:Array(String)}) AS whole,"
        " sumIf(length(subject), event_type NOT IN {cut:Array(String)}) AS whole_bytes"
        " FROM loom.audit_log"
        " WHERE org = {org:String}"
        f"{scope_where}"
        " AND ts >= {since:DateTime64(3)} AND ts < {until:DateTime64(3)}"
        " AND position(subject, {label_field:String}) = 0"
        " AND position(subject, {review_field:String}) = 0"
        " AND event_type NOT IN {one_document:Array(String)}",
        params={
            **scope_params,
            "org": org,
            "since": window.since,
            "until": window.until,
            "label_field": audit_label.FIELD,
            "review_field": audit_label.PER_ITEM_REVIEW,
            "one_document": sorted(ONE_DOCUMENT_EVENTS),
            "cut": sorted(CUT_EVENTS),
        },
    )
    found = found or {}
    n = int(found.get("n") or 0)
    whole = int(found.get("whole") or 0)
    mean = int(found.get("whole_bytes") or 0) / whole if whole else 0.0
    return int(n * (row_bytes + mean))
