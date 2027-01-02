"""Under the Postgres authority a compiler-tier upload (`code.scip_ingest`'s batch) is a job
(`loom.jobs`) of kind `code_scip`, with a hash row per recorded part
(`loom.job_part_hashes`). Its store, the apply worker and the retention sweep name both.
Pure."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple
from uuid import UUID, uuid5

from server.code.domain.index.blame_range import sha_text
from server.code.domain.index.compiler_tiers import watermark_key_for

KIND = "code_scip"
# The TTL of loom.code_scip_batches under the ClickHouse authority: a job is deleted this
# long after its enqueue, whatever its state.
RETENTION_DAYS = 30  # not a setting: ClickHouse-only keeps the same TTL
# A job's state as `code.scip_status` names its batch's status.
BATCH_STATUS = {"ready": "pending", "running": "pending", "done": "applied", "failed": "failed"}


class Upload(NamedTuple):
    """What tells one upload from another under a batch's ID (`upload_of`)."""

    commit: str
    base: str
    total_parts: int
    watermark: str  # of the tier its producer applies for


def upload_of(batch: Mapping[str, Any]) -> Upload:
    """The upload a batch's fields name, from its record, its job's payload or a part as it
    was sent. A batch is one upload's: its parts name none of these, so a part of another
    under its ID would complete with what the first one left."""
    return Upload(
        commit=sha_text(batch.get("commit_sha")),
        base=sha_text(batch.get("base_sha")),
        total_parts=int(batch.get("total_parts") or 0),
        watermark=watermark_key_for(str(batch.get("producer") or "")),
    )


def parts_digest(hashes: Iterable[str]) -> str:
    """The digest of a batch's parts from the hash of each, in seq order: the parts an
    attempt of the batch read, which an upload may replace under the same ID while the
    batch is pending (`compiler_tiers.named_detail`)."""
    return hashlib.sha256(" ".join(hashes).encode()).hexdigest()


def job_id(kind: str, batch_id: str, namespace: str) -> UUID:
    """The job of an upload batch: `loom.jobs` is keyed by (org, id) with no kind, so the
    kind and the namespace are in the id, and one client UUID sent by two upload ops, or
    by two namespaces of an org, names two jobs."""
    return uuid5(UUID(batch_id), f"{kind}/{namespace}")
