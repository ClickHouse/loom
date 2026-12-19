"""Archive import rows seeded as their writers write them: a job row and a decision row
through `server.knowledge.store.archive_imports`, and a document an import wrote, the sync
worker's copy under a source's tag carrying the job in `source_import_job`. The caller
holds a connected `get_client()`."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from server.knowledge.domain.sources import SYNC_WORKER_ACTOR

SOURCE_ID = "11111111-2222-4333-8444-555555555555"
# The stamp a seeded document row is written at.
_VERSION = 10


async def seed_job(
    org: str,
    ns: str,
    source: str,
    *,
    state: str,
    parts: Sequence[str] = (),
    changed_at: datetime,
    expires_at: datetime | None = None,
    job_id: str = "",
    checkpoint: str = "{}",
) -> str:
    """Write a job row last changed at `changed_at`, holding `parts`; its job id, a new
    one unless `job_id` names it."""
    from server.knowledge.domain.archive_jobs import JobRow, new_job_id
    from server.knowledge.store import archive_imports

    job_id = job_id or new_job_id()
    await archive_imports.insert_job(
        JobRow(
            org=org,
            namespace=ns,
            source_name=source,
            source_id=SOURCE_ID,
            job_id=job_id,
            state=state,
            created_at=changed_at,
            changed_at=changed_at,
            part_sha256=tuple(parts),
            expires_at=expires_at,
            checkpoint=checkpoint,
        )
    )
    return job_id


async def seed_decision(
    org: str,
    ns: str,
    source: str,
    job_id: str,
    kind: str,
    *,
    by: str,
    created_at: datetime,
    reason: str = "",
) -> None:
    """Write a decision of `kind` on the job, made by the principal `by`."""
    from server.knowledge.domain.archive_jobs import DecisionRow
    from server.knowledge.store import archive_imports

    await archive_imports.insert_decision(
        DecisionRow(
            org=org,
            namespace=ns,
            source_name=source,
            source_id=SOURCE_ID,
            job_id=job_id,
            row_kind=kind,
            decided_by=by,
            created_at=created_at,
            reason=reason,
        )
    )


def imported_document(
    org: str,
    ns: str,
    tag: str,
    uri: str,
    job_id: str,
    *,
    actor: str = SYNC_WORKER_ACTOR,
    revision: int = 1,
    version: int = _VERSION,
    superseded_at: datetime | None = None,
) -> dict[str, Any]:
    """A document row at `uri` as an archive import's write leaves it, by `actor`."""
    content = f"archived thread at {uri}"
    return {
        "org": org,
        "namespace": ns,
        "source_uri": uri,
        "doc_id": str(uuid4()),
        "content": content,
        "title": "thread",
        "metadata": json.dumps({"source_import_job": job_id}),
        "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "tags": [tag],
        "actor": actor,
        "version": version,
        "revision": revision,
        "superseded_at": superseded_at,
        "ingested_at": datetime.now(UTC).replace(microsecond=0),
    }


async def seed_imported_document(
    org: str, ns: str, tag: str, uri: str, job_id: str, **over: Any
) -> dict[str, Any]:
    """Write `imported_document(...)`; the row."""
    from server.core.ch import get_client

    row = imported_document(org, ns, tag, uri, job_id, **over)
    await get_client().insert("loom.documents", [row])
    return row
