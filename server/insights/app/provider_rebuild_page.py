"""One bounded re-embedding page under the coordinator's live drain lease."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from server.core.repo_base import _CHClient
from server.insights.app.provider_rebuild_batch import RebuildTarget, rebuild_batch
from server.insights.app.provider_rebuild_runner import BatchCheckpoint
from server.insights.app.provider_tracker_text import reconcile_tracker_page
from server.insights.domain.provider_rebuild import COPY_TWINS, EMPTY_TWIN_TABLES
from server.insights.domain.provider_rebuild_manifest import RebuildManifest
from server.insights.store.provider_copy_twin import write_copy_page
from server.insights.store.provider_empty_twins import empty_staged_twin
from server.insights.store.provider_prefix import derive_staged_prefixes
from server.insights.store.provider_staging import SourceSchema, StagingNames, snapshot_page
from server.insights.store.provider_target import write_target_page
from server.knowledge.app import chunk_writes
from server.knowledge.domain import vector_copy
from server.settings import settings

PAGE_SIZE = 64


async def rebuild_snapshot_page(
    names: StagingNames,
    schema: SourceSchema,
    snapshot_uuid: UUID,
    target_uuid: UUID,
    embedding_fingerprint: str,
    embedder: RebuildTarget,
    *,
    after: int,
    source_texts: Mapping[int, str] | None = None,
    manifest: RebuildManifest | None = None,
    prefix_dimensions: tuple[int, ...] | None = None,
    ch: _CHClient | None = None,
) -> BatchCheckpoint:
    """Return a checkpoint only after validated vectors reach the staging table.

    Both table identities come from the coordinator's durable plan. Tracker
    hydration uses the namespace's source gate unless supplied by the caller;
    derived prefixes require the durable manifest and frozen projection policy.
    Cache invalidation, and a vector copy's twin, clear only their owned staging
    target; a page of a table a copy copies (`COPY_TWINS`) then writes the copy rows of
    its new vectors into the copy's, which needs the durable manifest too, and writes
    its rows again without the vectors the copy holds once a live write stores none
    (`_vectors_in_copy`). No global provider is changed and no live table is written.
    """
    if names.table == "code_chunks_prefix":
        if manifest is None or type(after) is not int or after != 0:
            raise ValueError(
                "Prefix rebuild requires a manifest, projection policy and zero cursor"
            )
        if prefix_dimensions is None:
            prefix_dimensions = manifest.prefix_dimensions
        twin = next(table for table in manifest.tables if table.table == names.table)
        if (
            manifest.job_id != names.job_id
            or manifest.embedding_fingerprint != embedding_fingerprint
            or (twin.source_uuid, twin.snapshot_uuid, twin.target_uuid)
            != (schema.table_uuid, snapshot_uuid, target_uuid)
            or (twin.engine, twin.columns, twin.schema_fingerprint)
            != (schema.engine, schema.columns, schema.fingerprint)
        ):
            raise ValueError("Prefix page differs from its durable manifest")
        count = await derive_staged_prefixes(
            manifest,
            model=embedder.model_name,
            dimensions=embedder.dim,
            prefix_dimensions=prefix_dimensions,
            ch=ch,
        )
        return BatchCheckpoint(cursor=0, rows_written=count, done=True)
    if names.table in EMPTY_TWIN_TABLES:
        if type(after) is not int or after != 0:
            raise ValueError("An empty twin has no row cursor")
        await empty_staged_twin(
            names, schema, snapshot_uuid, target_uuid, embedding_fingerprint, ch=ch
        )
        return BatchCheckpoint(cursor=0, rows_written=0, done=True)
    rows = await snapshot_page(names, schema, snapshot_uuid, after=after, limit=PAGE_SIZE, ch=ch)
    if not rows:
        return BatchCheckpoint(cursor=after, rows_written=0, done=True)
    if names.table == "qa_item_embeddings" and source_texts is None:
        rows, source_texts = await reconcile_tracker_page(
            rows, body_chars=settings.tracker_embed_body_chars
        )
    rebuilt = await rebuild_batch(names.table, rows, embedder, source_texts=source_texts, ch=ch)
    await write_target_page(
        names,
        schema,
        snapshot_uuid,
        target_uuid,
        embedding_fingerprint,
        rebuilt.rows,
        after=after,
        ch=ch,
    )
    for copy, table in COPY_TWINS.items():
        if table == names.table:
            await _write_copy(names, schema, copy, manifest, after, len(rows), ch)
            if emptied := await _vectors_in_copy(rebuilt.rows):
                await write_target_page(
                    names,
                    schema,
                    snapshot_uuid,
                    target_uuid,
                    embedding_fingerprint,
                    emptied,
                    after=after,
                    ch=ch,
                )
    return BatchCheckpoint(
        cursor=after + len(rows),
        rows_written=len(rows),
        done=len(rows) < PAGE_SIZE,
        rows_waiting=rebuilt.rows_waiting,
        retry_after_s=rebuilt.retry_after_s,
    )


async def _vectors_in_copy(rows: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """The page's chunk rows as a live write stores them once every live replica runs
    the migration from which a chunk stores no vector of its own
    (`chunk_writes.vectors_dropped`): the vector emptied beside its width wherever the copy
    row the page just wrote holds it (`vector_copy.drops_vector`). None while the fleet
    is older, or when no row of the page has such a vector."""
    if not any(_in_copy(r) for r in rows) or not await chunk_writes.vectors_dropped():
        return None
    return [{**r, "embedding": []} if _in_copy(r) else r for r in rows]


def _in_copy(row: dict[str, Any]) -> bool:
    return bool(row["embedding"]) and vector_copy.drops_vector(str(row["namespace"]))


async def _write_copy(
    names: StagingNames,
    schema: SourceSchema,
    copy: str,
    manifest: RebuildManifest | None,
    after: int,
    rows: int,
    ch: _CHClient | None,
) -> None:
    """Write the copy rows of a page of `names.table` into the twin of `copy`."""
    plan = next((t for t in manifest.tables if t.table == copy), None) if manifest else None
    if manifest is None or manifest.job_id != names.job_id or plan is None:
        raise ValueError("A page of a copied table requires the manifest of its copy's twin")
    await write_copy_page(
        StagingNames(names.job_id, copy),
        SourceSchema(plan.source_uuid, plan.engine, plan.columns, plan.schema_fingerprint),
        plan.snapshot_uuid,
        plan.target_uuid,
        manifest.embedding_fingerprint,
        schema.columns,
        after=after,
        rows=rows,
        ch=ch,
    )
