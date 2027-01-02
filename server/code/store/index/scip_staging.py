"""SCIP staging: uploaded index parts and the batches that group them,
until the apply worker picks a complete batch up.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, NamedTuple, NotRequired, TypedDict, cast

from server.code.domain.index.blame_range import sha_text
from server.code.store.index.base import CodeRepoBase
from server.core import org_registry
from server.core.ch import own_write_reads
from server.core.datetimes import naive_utc_now as _now
from server.core.versions import next_version


class ScipBatch(TypedDict):
    """One loom.code_scip_batches row. The FixedString shas may come back as bytes."""

    org: str
    namespace: str
    batch_id: uuid.UUID
    commit_sha: str | bytes
    base_sha: str | bytes
    total_parts: int
    status: str
    error: str
    producer: str
    applied_at: datetime | None
    created_at: datetime
    version: int


class PendingScipBatch(ScipBatch):
    """A pending batch with how many distinct parts have arrived."""

    received_parts: int


class ScipPart(TypedDict):
    """The newest upload of one part of a batch, and when it was stored (absent for a part
    a job recorded)."""

    seq: int
    payload: str
    payload_hash: str | bytes
    stored_at: NotRequired[datetime]


class StoredPart(NamedTuple):
    """The copies of one part stored: the content hashes among them, and the newest one's
    stamp; none and the epoch for a part not stored."""

    hashes: frozenset[str]
    stored_at: datetime


class ScipStagingMixin(CodeRepoBase):
    """Staged SCIP uploads."""

    async def stored_scip_part(self, org: str, ns: str, batch_id: str, seq: int) -> StoredPart:
        """The copies of the batch's part at `seq`, one another replica stored a moment ago
        included; no payload is read."""
        with own_write_reads():
            row = await self._ch.query_one(
                """
                SELECT groupUniqArray(toString(payload_hash)) AS hashes,
                       max(created_at) AS stored_at
                FROM loom.code_scip_parts
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND batch_id = {bid:UUID} AND seq = {seq:UInt32}
                """,
                {"org": org, "ns": ns, "bid": batch_id, "seq": seq},
            )
        assert row is not None  # an aggregate over no row is a row
        return StoredPart(frozenset(map(sha_text, row["hashes"])), row["stored_at"])

    async def insert_scip_part(
        self,
        org: str,
        ns: str,
        batch_id: str,
        seq: int,
        payload: str,
        payload_hash: str,
    ) -> None:
        """Store one part, stamped past every copy of it stored: the stamp is in whole
        seconds of the writer's clock, and a part sent again is the newest (`scip_parts`)
        in the second of the one it replaces, and from a host whose clock is behind."""
        newest = (await self.stored_scip_part(org, ns, batch_id, seq)).stored_at
        await self._ch.insert(
            "loom.code_scip_parts",
            [
                {
                    "org": org,
                    "namespace": ns,
                    "batch_id": batch_id,
                    "seq": seq,
                    "payload": payload,
                    "payload_hash": payload_hash,
                    "created_at": max(_now(), newest + timedelta(seconds=1)),
                }
            ],
        )

    async def upsert_scip_batch(
        self,
        org: str,
        ns: str,
        batch_id: str,
        *,
        commit_sha: str = "",
        base_sha: str = "",
        total_parts: int = 0,
        status: str = "pending",
        error: str = "",
        producer: str = "",
        applied_at: datetime | None = None,
        created_at: datetime | None = None,
        past: int | None = None,
    ) -> None:
        """Write the batch's record: one version past `past`, the version of the record the
        caller read, so one an upload wrote since stays the newest, or for none, one past
        `next_version`, as `set_state` writes: two past the newest record, so past the one
        an apply that read that record writes, whatever the two hosts' clocks."""
        if past:
            version = past + 1
        else:
            key = {"org": org, "namespace": ns, "batch_id": batch_id}
            version = 1 + await next_version(self._ch, "loom.code_scip_batches", key)
        await self._ch.insert(
            "loom.code_scip_batches",
            [
                {
                    "org": org,
                    "namespace": ns,
                    "batch_id": batch_id,
                    "commit_sha": commit_sha,
                    "base_sha": base_sha,
                    "total_parts": total_parts,
                    "status": status,
                    "error": error,
                    "producer": producer,
                    "applied_at": applied_at,
                    "created_at": created_at or _now(),
                    "version": version,
                }
            ],
        )

    async def get_scip_batch(self, org: str, ns: str, batch_id: str) -> ScipBatch | None:
        row = await self._ch.query_one(
            """
            SELECT * FROM loom.code_scip_batches FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND batch_id = {bid:UUID}
            """,
            {"org": org, "ns": ns, "bid": batch_id},
        )
        return cast(ScipBatch, row) if row is not None else None

    async def pending_scip_batches(
        self, *, per_namespace: int = 3, namespaces: int = 50, refused: Sequence[str]
    ) -> list[PendingScipBatch]:
        """Pending batches whose every part has arrived (`scip_parts_received`), oldest
        first, at most `per_namespace` per (org, namespace) and `namespaces` namespaces'
        worth in one statement — every namespace that holds one, whether or not the
        registry lists it (a namespace indexed by the CLI alone, an evaluation
        namespace, a repository registered after its first upload). The `refused`
        orgs' batches wait and take no slot."""
        params: dict[str, Any] = {
            "per_ns": int(per_namespace),
            "lim": int(per_namespace) * int(namespaces),
        }
        left_out = org_registry.ch_refused_sql("b.org", refused, params)
        rows = await self._ch.query_all(
            """
            SELECT b.*, toUInt32(arrayCount(s -> s < b.total_parts, parts.seqs)) AS received_parts
            FROM loom.code_scip_batches AS b FINAL
            INNER JOIN (
                SELECT org, namespace, batch_id, groupUniqArray(seq) AS seqs
                FROM loom.code_scip_parts
                GROUP BY org, namespace, batch_id
            ) AS parts ON parts.batch_id = b.batch_id
                AND parts.org = b.org AND parts.namespace = b.namespace
            WHERE b.status = 'pending' AND received_parts >= b.total_parts"""
            + left_out
            + """
            ORDER BY b.created_at
            LIMIT {per_ns:UInt32} BY b.org, b.namespace
            LIMIT {lim:UInt32}
            """,
            params,
        )
        return cast(list[PendingScipBatch], rows)

    async def pending_scip_producers(self, org: str, ns: str) -> set[str]:
        """The producers of the namespace's pending batches whose every part has arrived:
        each may have applied its delta already and wait for its move
        (`scip_apply._publish`)."""
        rows = await self._ch.query_all(
            """
            SELECT DISTINCT b.producer AS producer
            FROM loom.code_scip_batches AS b FINAL
            INNER JOIN (
                SELECT batch_id, groupUniqArray(seq) AS seqs
                FROM loom.code_scip_parts
                WHERE org = {org:String} AND namespace = {ns:String}
                GROUP BY batch_id
            ) AS parts ON parts.batch_id = b.batch_id
            WHERE b.org = {org:String} AND b.namespace = {ns:String}
              AND b.status = 'pending'
              AND arrayCount(s -> s < b.total_parts, parts.seqs) >= b.total_parts
            """,
            {"org": org, "ns": ns},
        )
        return {str(r["producer"]) for r in rows}

    async def scip_parts(self, org: str, ns: str, batch_id: str, total: int) -> list[ScipPart]:
        """The newest payload of each of the batch's `total` parts stored (re-uploads
        supersede by created_at): a part past them is one of an earlier upload under the ID,
        of more parts, as only an ingest pod of the release before takes."""
        rows = await self._ch.query_all(
            """
            SELECT seq, argMax(payload, created_at) AS payload,
                   argMax(payload_hash, created_at) AS payload_hash,
                   max(created_at) AS stored_at
            FROM loom.code_scip_parts
            WHERE org = {org:String} AND namespace = {ns:String}
              AND batch_id = {bid:UUID} AND seq < {total:UInt32}
            GROUP BY seq ORDER BY seq
            """,
            {"org": org, "ns": ns, "bid": batch_id, "total": int(total)},
        )
        return cast(list[ScipPart], rows)

    async def scip_parts_named(
        self, org: str, ns: str, batch_id: str, hashes: Sequence[str]
    ) -> list[ScipPart]:
        """The batch's stored parts whose content hash is among `hashes`, once per seq and
        hash, read as every replica has them: a part another replica stored a moment ago is
        found (`select_sequential_consistency`)."""
        rows = await self._ch.query_all(
            """
            SELECT seq, payload, payload_hash FROM loom.code_scip_parts
            WHERE org = {org:String} AND namespace = {ns:String}
              AND batch_id = {bid:UUID} AND payload_hash IN {hashes:Array(String)}
            LIMIT 1 BY seq, payload_hash
            SETTINGS select_sequential_consistency = 1
            """,
            {"org": org, "ns": ns, "bid": batch_id, "hashes": sorted(set(hashes))},
        )
        return cast(list[ScipPart], rows)

    async def scip_parts_bytes(
        self, org: str, ns: str, batch_id: str, parts: dict[int, str]
    ) -> int:
        """The bytes of the batch's stored parts named by (seq, content hash), each counted
        once; only their size is sent back."""
        row = await self._ch.query_one(
            """
            SELECT sum(n) AS bytes FROM (
                SELECT seq, payload_hash, length(payload) AS n FROM loom.code_scip_parts
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND batch_id = {bid:UUID}
                  AND (seq, payload_hash) IN {parts:Array(Tuple(UInt32, String))}
                LIMIT 1 BY seq, payload_hash)
            SETTINGS select_sequential_consistency = 1
            """,
            {"org": org, "ns": ns, "bid": batch_id, "parts": sorted(parts.items())},
        )
        return int(row["bytes"] or 0) if row else 0

    async def scip_batches_to_carry(
        self, after: Sequence[str] | None, limit: int
    ) -> list[dict[str, Any]]:
        """The next `limit` pending or failed batches past the key `after` (org, namespace,
        batch_id) in key order: the work the first boot under the Postgres authority carries
        into its jobs."""
        params: dict[str, Any] = {"lim": int(limit)}
        past = ""
        if after is not None:
            # Spelled out rather than as a tuple comparison, which the primary key's index
            # analysis does not use: each page then reads from its cursor.
            past = """
              AND (org > {org:String}
                   OR (org = {org:String}
                       AND (namespace > {ns:String}
                            OR (namespace = {ns:String} AND batch_id > {bid:UUID}))))"""
            params |= {"org": after[0], "ns": after[1], "bid": after[2]}
        return await self._ch.query_all(
            f"""
            SELECT org, namespace, batch_id, commit_sha, base_sha, total_parts, status,
                   error, producer, created_at
            FROM loom.code_scip_batches FINAL
            WHERE status IN ('pending', 'failed'){past}
            ORDER BY org, namespace, batch_id
            LIMIT {{lim:UInt32}}
            """,
            params,
        )

    async def scip_part_hashes(
        self, batches: Sequence[tuple[str, str, str]]
    ) -> list[dict[str, Any]]:
        """The newest content hash of each stored part of `batches` (org, namespace,
        batch_id), by seq; reads no payload."""
        if not batches:
            return []
        return await self._ch.query_all(
            """
            SELECT org, namespace, batch_id, seq,
                   argMax(payload_hash, created_at) AS payload_hash
            FROM loom.code_scip_parts
            WHERE (org, namespace, batch_id) IN {keys:Array(Tuple(String, String, UUID))}
            GROUP BY org, namespace, batch_id, seq
            """,
            {"keys": list(batches)},
        )

    async def scip_part_replaced(self, org: str, ns: str, batch_id: str, total: int) -> bool:
        """Whether the stored copies of one of the batch's `total` parts hold different bytes,
        which has `code.scip_ingest` write the batch's record pending again; reads no
        payload."""
        row = await self._ch.query_one(
            """
            SELECT count() AS n FROM (
                SELECT seq FROM loom.code_scip_parts
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND batch_id = {bid:UUID} AND seq < {total:UInt32}
                GROUP BY seq HAVING uniqExact(payload_hash) > 1
            )
            """,
            {"org": org, "ns": ns, "bid": batch_id, "total": int(total)},
        )
        return bool(row and row["n"])

    async def scip_parts_received(self, org: str, ns: str, batch_id: str, total: int) -> int:
        """How many of the batch's `total` parts are stored, those `scip_parts` reads."""
        row = await self._ch.query_one(
            """
            SELECT toUInt32(countDistinct(seq)) AS n FROM loom.code_scip_parts
            WHERE org = {org:String} AND namespace = {ns:String}
              AND batch_id = {bid:UUID} AND seq < {total:UInt32}
            """,
            {"org": org, "ns": ns, "bid": batch_id, "total": int(total)},
        )
        return int(row["n"]) if row else 0
