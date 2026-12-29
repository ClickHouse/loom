"""Concrete storage effects for the durable runner, under an external live fence."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from uuid import UUID

from server.core.error_summary import error_summary
from server.core.repo_base import _CHClient
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CHUNKS_SCOPE
from server.core.vectors.index.domain import RESET_REEMBED
from server.insights.app.provider_rebuild_batch import PASSAGE_TABLES, TEXT_COLUMNS, RebuildTarget
from server.insights.app.provider_rebuild_page import rebuild_snapshot_page
from server.insights.app.provider_rebuild_runner import BatchCheckpoint
from server.insights.app.provider_rebuild_snapshot import snapshot_rebuild_manifest
from server.insights.domain.provider_rebuild import COPY_TWINS, EMPTY_TWIN_TABLES
from server.insights.domain.provider_rebuild_manifest import RebuildManifest, RebuildTablePlan
from server.insights.domain.provider_views import RebuildView
from server.insights.store.provider_cleanup import cleanup_rebuild_copies
from server.insights.store.provider_copy_twin import verify_copy_twin
from server.insights.store.provider_empty_twins import verify_empty_twin
from server.insights.store.provider_index import reset_derived_index
from server.insights.store.provider_prefix import verify_staged_prefixes
from server.insights.store.provider_prepared import prepare_live_table
from server.insights.store.provider_publish import publication_started, publish_prepared_table
from server.insights.store.provider_staging import SourceSchema, StagingNames, source_schema
from server.insights.store.provider_verify import verify_reembedded_target
from server.insights.store.provider_views import capture_rebuild_views, rebind_rebuild_views
from server.knowledge.app import chunk_writes, shadow_copy, vector_copy_state
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import INDEX_SPECS, MEMORY_INDEX

log = logging.getLogger(__name__)

# The rows a publication empties: what names an `ivf` scope's centroid generation, its
# coded copy's count, and its upkeep's counts, split plan and recorded clusters, each of
# which names cluster ids or a model of the copy the publication replaced.
IVF_SLOTS = (
    methods.GENERATION_SLOT,
    methods.COPY_SLOT,
    methods.MAINTENANCE_SLOT,
    methods.RECENTRE_SLOT,
)

# The memory rows that name an `ivf` scope's generation: its memories' and its chunks'.
MEMORY_IVF_SLOTS = (
    methods.slot("generation", "memory"),
    methods.slot("generation", "memory", CHUNKS_SCOPE),
)

_INDEX_RESET_ACTOR = "process:embedding-rebuild"
# The longest a publication counts the new model's live chunk rows of the namespaces whose
# vectors are in the copy.
# not a setting: the count is best effort, and the daily one writes what this one left
RECOUNT_SECONDS = 120.0


def _schema(table: RebuildTablePlan) -> SourceSchema:
    return SourceSchema(table.source_uuid, table.engine, table.columns, table.schema_fingerprint)


class ClickHouseRebuildBackend:
    """One job's explicit provider and pinned client; no process-wide activation.

    The owner must hold the exclusive coordinator fence for each runner step.
    `barrier` must positively establish distributed/deferred-write quiescence;
    this class neither substitutes a local gate nor acquires a global lease.
    """

    def __init__(
        self,
        job_id: UUID,
        fingerprint: str,
        target: RebuildTarget,
        *,
        prefix_dimensions: tuple[int, ...],
        barrier: Callable[[UUID], Awaitable[bool]],
        ch: _CHClient | None = None,
        views: tuple[RebuildView, ...] = (),
    ) -> None:
        self.job_id = job_id
        self.fingerprint = fingerprint
        self.target = target
        self.prefix_dimensions = prefix_dimensions
        self.barrier = barrier
        self.ch = ch
        self.views = views

    def _require_job(self, config_id: UUID, manifest: RebuildManifest | None = None) -> None:
        if config_id != self.job_id or (
            manifest is not None
            and (
                manifest.job_id != config_id
                or manifest.embedding_fingerprint != self.fingerprint
                or manifest.prefix_dimensions != self.prefix_dimensions
            )
        ):
            raise ValueError("Rebuild backend does not own this configuration and recipe")

    async def drain(self, config_id: UUID) -> bool:
        self._require_job(config_id)
        acknowledged = await self.barrier(config_id)
        if type(acknowledged) is not bool:
            raise ValueError("Rebuild barrier acknowledgement is unknown")
        return acknowledged

    async def snapshot(self, config_id: UUID) -> RebuildManifest:
        """The manifest of the live tables, read once every retirement of a document
        version is written under the target's label (`chunk_writes.carry_retirements`):
        the steps after this one may be run by a process whose publication writes none.
        Where chunk rows already hold the target's label, a version another label retired
        reads as retired from here on, whether or not the rebuild publishes."""
        self._require_job(config_id)
        await chunk_writes.carry_retirements(self.target.model_name, ch=self.ch)
        return await snapshot_rebuild_manifest(
            config_id, self.fingerprint, prefix_dimensions=self.prefix_dimensions, ch=self.ch
        )

    async def rebuild(
        self, config_id: UUID, table: str, cursor: int, manifest: RebuildManifest
    ) -> BatchCheckpoint:
        self._require_job(config_id, manifest)
        plan = next(row for row in manifest.tables if row.table == table)
        if plan.prepared_uuid is not None:
            raise ValueError("Prepared rebuild targets cannot be regenerated")
        return await rebuild_snapshot_page(
            StagingNames(config_id, table),
            _schema(plan),
            plan.snapshot_uuid,
            plan.target_uuid,
            self.fingerprint,
            self.target,
            after=cursor,
            manifest=manifest,
            ch=self.ch,
        )

    async def _verify_table(self, manifest: RebuildManifest, table: RebuildTablePlan) -> int:
        names = StagingNames(manifest.job_id, table.table)
        args = (names, _schema(table), table.snapshot_uuid, table.target_uuid, self.fingerprint)
        if table.table in COPY_TWINS:
            return await verify_copy_twin(*args, ch=self.ch)
        if table.table in EMPTY_TWIN_TABLES:
            return await verify_empty_twin(*args, ch=self.ch)
        if table.table == "code_chunks_prefix":
            return await verify_staged_prefixes(
                manifest,
                model=self.target.model_name,
                dimensions=self.target.dim,
                prefix_dimensions=manifest.prefix_dimensions,
                ch=self.ch,
            )
        return await verify_reembedded_target(
            *args,
            model=self.target.model_name,
            dimensions=self.target.dim,
            text_column=TEXT_COLUMNS[table.table] if table.table in PASSAGE_TABLES else None,
            ch=self.ch,
        )

    async def verify(self, config_id: UUID, manifest: RebuildManifest) -> RebuildManifest:
        self._require_job(config_id, manifest)
        prepared = []
        for table in manifest.tables:
            count = await self._verify_table(manifest, table)
            identity = await prepare_live_table(
                StagingNames(config_id, table.table),
                _schema(table),
                table.snapshot_uuid,
                table.target_uuid,
                self.fingerprint,
                expected_rows=count,
                dimensions=self.target.dim,
                ch=self.ch,
            )
            prepared.append(replace(table, prepared_uuid=identity, verified_rows=count))
        return replace(manifest, tables=tuple(prepared))

    async def publish(self, config_id: UUID, manifest: RebuildManifest) -> None:
        """Rename every prepared table in, then reset what the old vectors derived.

        Before the first rename, every retirement of a document version is written again
        under the target's label (`chunk_writes.carry_retirements`), so no read finds a
        retired version live after a rename. The snapshot step sent the same rows where
        this build ran it; this send is for a snapshot taken by a build that sends none.
        No version is retired in between: the runner confirms the drain before this
        effect as before every other (`provider_rebuild_runner._advance`), and a drained
        process admits no request that writes and no worker pass. A resumed publish
        sends it again."""
        self._require_job(config_id, manifest)
        manifest.require_prepared()
        await self._require_unchanged_live(config_id, manifest)
        await chunk_writes.carry_retirements(self.target.model_name, ch=self.ch)
        for table in manifest.tables:
            assert table.prepared_uuid is not None
            await publish_prepared_table(
                StagingNames(config_id, table.table),
                table.source_uuid,
                table.prepared_uuid,
                ch=self.ch,
            )
        await reset_derived_index(self.target.dim, ch=self.ch)
        # The centroids were published empty, and the coded copy holds the new vectors in
        # its fresh tier alone: no read may route by a generation of the old model's
        # vectors. Each scope's copy is read whole until its `ivf` build trains again,
        # bounded by the count of the new model's rows.
        await index_state.clear_slots(
            DOCUMENT_INDEX, IVF_SLOTS, actor=_INDEX_RESET_ACTOR, ch=self.ch
        )
        # The coded copy holds no derived shadow's rows: each shadow is scanned until its
        # fill copies its new vectors.
        await shadow_copy.unmark(actor=_INDEX_RESET_ACTOR, ch=self.ch)
        # The memory copies were published empty: their `ivf` builds fill them again from
        # the new vectors, and no read routes by their clusters before.
        await index_state.clear_slots(
            MEMORY_INDEX, MEMORY_IVF_SLOTS, actor=_INDEX_RESET_ACTOR, ch=self.ch
        )
        # After the table is emptied: every index is built again from the new vectors,
        # and a build that overlapped the publication names an older request.
        for spec in INDEX_SPECS:
            await index_state.request_reset_every_index(
                spec, RESET_REEMBED, actor=_INDEX_RESET_ACTOR, ch=self.ch
            )
        await index_state.request_reset_every_clustered(
            MEMORY_INDEX, RESET_REEMBED, actor=_INDEX_RESET_ACTOR, ch=self.ch
        )
        await rebind_rebuild_views(self.views, ch=self.ch)
        # Last, and bounded, since writers stay drained until the rebuild ends: the
        # counts a search bounds its whole-copy reads by.
        try:
            async with asyncio.timeout(RECOUNT_SECONDS):
                await vector_copy_state.recount(self.target.model_name)
        except Exception as e:  # noqa: BLE001 — a count the index worker takes daily must not fail a published rebuild
            log.warning("copy count after the rebuild: not written whole: %s", error_summary(e))

    async def _require_unchanged_live(self, config_id: UUID, manifest: RebuildManifest) -> None:
        """Refuse publication when a live table's schema or the live views differ from
        what this rebuild recorded, as after a migration run while it sat failed at
        publish: verification checked the schemas once, and rebinding the frozen view
        plan would undo the migration, or refuse once every table was renamed. Checked
        only before the first rename, while the views still read the live tables, so a
        refusal leaves the change discardable."""
        first = manifest.tables[0]
        assert first.prepared_uuid is not None  # require_prepared establishes this.
        names = StagingNames(config_id, first.table)
        if await publication_started(names, first.source_uuid, first.prepared_uuid, ch=self.ch):
            return
        for table in manifest.tables:
            live_schema = await source_schema(StagingNames(config_id, table.table), ch=self.ch)
            if live_schema != _schema(table):
                raise ValueError("Live schema changed since this rebuild verified it")
        live = await capture_rebuild_views(ch=self.ch)
        if {(v.name, v.original, v.ddl) for v in live} != {
            (v.name, v.original, v.ddl) for v in self.views
        }:
            raise ValueError("Materialized views changed since this rebuild froze its plan")

    async def cleanup(self, config_id: UUID, manifest: RebuildManifest) -> None:
        self._require_job(config_id, manifest)
        await cleanup_rebuild_copies(manifest, ch=self.ch)
