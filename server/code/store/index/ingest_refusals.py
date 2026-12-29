"""Statements over loom.code_ingest_refusals: the files a reconciliation's backfill read at
the head and ingest refused, one row a path naming the blob it refused. The reconciliation
reads them to leave those paths out of its missing paths, and retires a row once its path is
gone from the head, out of scope or indexed (`ingest_pass._maybe_reconcile`)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from itertools import batched

from server.code.store.index.base import CodeRepoBase
from server.code.store.index.sql import _hex
from server.core.datetimes import naive_utc_now

INGEST_REFUSALS_TABLE = "loom.code_ingest_refusals"
# Every column a writer sends; `version` is the DDL's.
INGEST_REFUSAL_COLUMNS: tuple[str, ...] = ("org", "namespace", "path", "blob_sha", "tombstoned_at")


class IngestRefusalsMixin(CodeRepoBase):
    """The reconciliation's record of refused files."""

    async def ingest_refusals(self, org: str, ns: str) -> dict[str, str]:
        """{path: blob} of the namespace's live refusals."""
        rows = await self._ch.query_all(
            f"SELECT path, blob_sha FROM {INGEST_REFUSALS_TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL",
            {"org": org, "ns": ns},
        )
        return {str(r["path"]): _hex(r.get("blob_sha")) for r in rows}

    async def record_ingest_refusals(self, org: str, ns: str, refused: Mapping[str, str]) -> None:
        """A live row for each {path: blob} of `refused`, over any older row of the path."""
        await self._write_ingest_refusals(org, ns, refused, None)

    async def retire_ingest_refusals(self, org: str, ns: str, retired: Mapping[str, str]) -> None:
        """Tombstone each {path: blob} of `retired`, rows `ingest_refusals` returned."""
        await self._write_ingest_refusals(org, ns, retired, naive_utc_now())

    async def _write_ingest_refusals(
        self, org: str, ns: str, rows: Mapping[str, str], tombstoned_at: datetime | None
    ) -> None:
        for group in batched(sorted(rows.items()), 1000):
            await self._fenced_insert(
                INGEST_REFUSALS_TABLE,
                [
                    dict(zip(INGEST_REFUSAL_COLUMNS, (org, ns, p, b, tombstoned_at), strict=True))
                    for p, b in group
                ],
            )
