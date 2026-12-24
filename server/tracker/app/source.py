"""The live tracker source as other packages reach it, and the gate its reads
pass through.

`tracker_source(org, namespace)` opens a namespace's source; `nearest_items`
is the vector read over loom's own index of the record. `_AppGate` is what the
store's admission and bounded read need from outside the store: the
self-service registry's refresh and the store a binding reads now, the QA client
(credential and read) or, for a binding on Loom's store, `loom_gate`, the
record-contract check, the directory's classification of a restricted namespace and the
namespace's relation registry. It is installed when this package is imported.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

from server.tracker.app import loom_gate
from server.tracker.domain import store_loom
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.relation_names import RelationNames
from server.tracker.domain.scope import ReadScope
from server.tracker.store import source as store_source
from server.tracker.store.embed import EmbedHit, TrackerEmbedRepo
from server.tracker.store.source.base import install_gate

if TYPE_CHECKING:
    from server.tracker.app.registry_sources import ActiveStore

logger = logging.getLogger(__name__)

_UNREAD = "the tracker binding could not be read"


def _moved(row: ActiveStore | None, cfg: Any) -> bool:
    """Whether the binding's live row names another store than the namespace `cfg`."""
    return row is not None and row.active and cfg is not None and row.store != cfg.store


class _AppGate:
    """Each method answers for the binding's store: Loom's own (`loom_gate`) or an
    external database read through its credential's client."""

    async def refresh_sources(self) -> None:
        from server.tracker.app import registry_sources

        await registry_sources.refresh_db_sources()

    async def active_binding(self, cfg: Any) -> Any | None:
        """`cfg` bound to the store its registry row names now (`active_store`, at most a
        second old), None for a row that is gone or retired. The operator's JSON declares
        external sources only, so its bindings read no row. When the row names another store
        than this process's snapshot, one of the two is stale: the row is read again past the
        cache, and when it still disagrees the snapshot is read again (the forced read a
        registry write makes), since the store left behind has no endpoint for the other
        store's reads. Raises `TrackerUnavailable` when the row cannot be read or the fresh
        snapshot still disagrees: a read never falls back to the store the snapshot names,
        which the binding may have just left."""
        from server.tracker.app import registry_sources
        from server.tracker.domain import sources
        from server.tracker.domain.namespaces import tracker_namespace

        if sources.source_origin(cfg.source) != "registry":
            return cfg
        org, name = cfg.org, sources.key_name(cfg.source)
        try:
            row = await registry_sources.active_store(org, name)
            if _moved(row, cfg):  # one of the two is stale: the cached row is read again
                registry_sources.forget_active(org, name)
                row = await registry_sources.active_store(org, name)
            if _moved(row, cfg):  # and then the snapshot
                await registry_sources.refresh_db_sources(force=True)
                cfg = tracker_namespace(org, cfg.namespace)
                if _moved(row, cfg):
                    raise TrackerUnavailable(_UNREAD)
        except TrackerUnavailable:
            raise
        except Exception as e:
            logger.warning("tracker: the binding's store read failed: %s", type(e).__name__)
            raise TrackerUnavailable(_UNREAD) from e
        if row is None or not row.active or cfg is None:
            return None
        spec = store_loom.parse_spec(row.store_spec_json) if row.store == "loom" else None
        return dataclasses.replace(cfg, store=row.store, store_spec=spec)

    def configured(self, cfg: Any) -> bool:
        from server.tracker.domain import sources

        if cfg.store == "loom":
            return loom_gate.configured(cfg)
        return bool(sources.credential_configured(cfg.credential))

    async def ensure_contract(self, cfg: Any) -> None:
        from server.tracker.app import contract

        if cfg.store == "loom":
            await loom_gate.ensure(cfg)
            return
        await contract.ensure(cfg)

    async def is_restricted(self, org: str, namespace: str) -> bool:
        from server.identity.app import namespace_classification

        return bool(await namespace_classification.is_restricted(org, namespace))

    async def relations(self, org: str, namespace: str) -> RelationNames:
        from server.identity.app import namespace_ontology

        return RelationNames.of(await namespace_ontology.load_relations(org, namespace))

    async def read_scope(self, cfg: Any) -> ReadScope:
        if cfg.store == "loom":
            return await loom_gate.read_scope(cfg)
        return ReadScope(digest=cfg.scope_key)

    async def edges(
        self, source: Any, refs: Sequence[str], rel_types: Sequence[str] | None
    ) -> list[dict[str, Any]]:
        from server.tracker.app import loom_reads

        return await loom_reads.edges_for(source, refs, rel_types)

    async def query_rows(
        self,
        sql: str,
        params: dict[str, Any],
        *,
        cfg: Any,
        scope: ReadScope,
        tag: str,
        max_execution_s: float | None,
        query_settings: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        from server.tracker.store.source import qa_intel

        if cfg.store == "loom":
            return await loom_gate.query_rows(
                sql,
                params,
                scope=scope,
                tag=tag,
                max_execution_s=max_execution_s,
                query_settings=query_settings,
            )
        try:
            rows: list[dict[str, Any]] = await qa_intel.query_rows(
                sql,
                params,
                credential=cfg.credential,
                max_execution_s=max_execution_s,
                query_settings=query_settings,
            )
        except qa_intel.QaIntelUnavailable as e:
            raise TrackerUnavailable(str(e)) from e
        return rows


install_gate(_AppGate())


def tracker_source(org: str, namespace: str) -> store_source.TrackerSource:
    """The live source of one tracker namespace (the caller has authorized it)."""
    return store_source.TrackerSource(org, namespace)


async def nearest_items(
    org: str,
    namespace: str,
    *,
    vector: list[float],
    dim: int,
    limit: int = 50,
    kinds: list[str] | None = None,
    before: datetime | None = None,
    exclude: tuple[str, int] | None = None,
    numbers: list[int] | None = None,
) -> list[EmbedHit]:
    """The nearest live items of a tracker namespace to `vector` in loom's own
    index of the record (`TrackerEmbedRepo.nearest`)."""
    return await TrackerEmbedRepo().nearest(
        org,
        namespace,
        vector=vector,
        dim=dim,
        limit=limit,
        kinds=kinds,
        before=before,
        exclude=exclude,
        numbers=numbers,
    )


__all__ = ["nearest_items", "tracker_source"]
