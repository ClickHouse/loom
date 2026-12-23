"""The read receipts a data export holds: those its caller reads (`reads.reads_scope`),
narrowed to the export's scope and kept within the receipt retention, a page at a time in
each receipt table's key order (`receipts.read_export_page`). A private receipt is served
as codes and ids, as `audit.reads` serves it."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, cast

from server.core import ch
from server.core.ch_params import one_of
from server.core.datetimes import UNIX_EPOCH
from server.insights.app.reads import reads_scope, receipt_row, whole_second
from server.insights.store import receipts
from server.settings import settings


def _position(raw: Mapping[str, Any] | None) -> receipts.ExportPosition | None:
    """A position as a cursor carried it (`_carried`), typed as its store's key binds."""
    if raw is None:
        return None
    store = cast(receipts.Store, raw["s"])
    key = tuple(
        datetime.fromisoformat(str(v)) if kind == "DateTime" else str(v)
        for (_, kind), v in zip(receipts.EXPORT_KEYS[store], raw["k"], strict=True)
    )
    return receipts.ExportPosition(store, key)


def _carried(position: receipts.ExportPosition) -> dict[str, Any]:
    key = [v.isoformat() if isinstance(v, datetime) else v for v in position.key]
    return {"s": position.store, "k": key}


async def export_page(
    org: str,
    *,
    namespace: str | None = None,
    namespaces: Sequence[str] | None = None,
    people: Sequence[str] | None = None,
    as_of: datetime,
    after: Mapping[str, Any] | None,
    limit: int,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """A page of the receipts before `as_of` that the caller reads in `namespace` (None:
    in every namespace it reads), of those only the ones in `namespaces` and the ones
    `people` (lower-cased spellings) read, were read for or were shown to, when given.
    Returns the rows and the position after the last one, None after the last page."""
    scope = await reads_scope(org, namespace)
    if scope is None:
        return [], None
    where = ""
    params: dict[str, Any] = {}
    if namespaces is not None:
        term, bound = one_of("namespace", list(namespaces), "export_ns")
        where, params = f" AND {term}", dict(bound)
    if people is not None:
        sql, bound = receipts.filter_where(person=list(people))
        where, params = where + sql, {**params, **bound}
    until = whole_second(as_of)
    since = max(until - timedelta(days=settings.retention_read_receipts_days), UNIX_EPOCH)
    rows, last = await receipts.read_export_page(
        org,
        scope,
        where,
        params,
        since=since,
        until=until,
        after=_position(after),
        limit=limit,
        ch=ch.get_client(),
    )
    served = [receipt_row(r).model_dump(mode="json") for r in rows]
    return served, None if last is None else _carried(last)


__all__ = ["export_page"]
