"""The live tracker source as other packages reach it, and the gate its reads
pass through.

`tracker_source(org, namespace)` opens a namespace's source; `nearest_items`
is the vector read over loom's own index of the record. `_AppGate` is what the
store's admission and bounded read need from outside the store: the
self-service registry's refresh, the QA client (credential and read) or, for a
binding on Loom's store, `loom_gate`, the record-contract check, the directory's
classification of a restricted namespace and the namespace's relation registry. It
is installed when this package is imported.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.tracker.app import loom_gate
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.relation_names import RelationNames
from server.tracker.domain.scope import ReadScope
from server.tracker.store import source as store_source
from server.tracker.store.embed import EmbedHit, TrackerEmbedRepo
from server.tracker.store.source.base import install_gate


class _AppGate:
    """Each method answers for the binding's store: Loom's own (`loom_gate`) or an
    external database read through its credential's client."""

    async def refresh_sources(self) -> None:
        from server.tracker.app import registry_sources

        await registry_sources.refresh_db_sources()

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


async def reads_loom(org: str, namespace: str) -> bool:
    """Whether a tracker namespace is a binding on Loom's store, as its reads' admission
    sees it (`TrackerSource.reads_loom`): a binding another process registered counts once
    the refresh admission makes holds it. Reads no row."""
    return await store_source.TrackerSource(org, namespace).reads_loom()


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


__all__ = ["nearest_items", "reads_loom", "tracker_source"]
