"""Empty a private replacement of a table whose twin carries no live row (the cache, a
vector copy, whose twin the copied table's pages then fill: `provider_copy_twin`), never
the currently served table."""

from uuid import UUID

from server.core.repo_base import _CHClient, _default_client
from server.insights.domain.provider_rebuild import EMPTY_TWIN_TABLES
from server.insights.store.provider_staging import (
    SourceSchema,
    StagingNames,
    _owned_snapshot,
    completion_marker,
)
from server.insights.store.provider_target import _identity, _target, target_marker


async def _owned_empty_twin(
    names: StagingNames,
    schema: SourceSchema,
    snapshot_uuid: UUID,
    target_uuid: UUID,
    fingerprint: str,
    client: _CHClient,
) -> None:
    if names.table not in EMPTY_TWIN_TABLES:
        raise ValueError("Only a table whose twin carries no live row is emptied")
    source = await _owned_snapshot(names, schema.table_uuid, client)
    if UUID(str(source["uuid"])) != snapshot_uuid or source["comment"] != completion_marker(
        names, schema
    ):
        raise ValueError("An empty twin requires its completed snapshot")
    marker = target_marker(names, snapshot_uuid, fingerprint)
    if _identity(await _target(names, client), marker) != target_uuid:
        raise ValueError("The empty twin's target identity changed")


async def verify_empty_twin(
    names: StagingNames,
    schema: SourceSchema,
    snapshot_uuid: UUID,
    target_uuid: UUID,
    fingerprint: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """An empty owned target is the complete result, regardless of source size."""
    client = ch or _default_client()
    await _owned_empty_twin(names, schema, snapshot_uuid, target_uuid, fingerprint, client)
    count = await client.query_one(f"SELECT count() AS rows FROM loom.{names.target} FINAL")
    if count is None or type(count.get("rows")) is not int or count["rows"] != 0:
        raise ValueError(
            "The empty twin is not confirmed empty: its count is incomplete or unknown"
        )
    return 0


async def empty_staged_twin(
    names: StagingNames,
    schema: SourceSchema,
    snapshot_uuid: UUID,
    target_uuid: UUID,
    fingerprint: str,
    *,
    ch: _CHClient | None = None,
) -> None:
    """Idempotent under the coordinator's fence; the live table changes only on
    publication.

    Old model/cache keys must not survive a provider or endpoint change, even
    when the model's human-readable label remains the same, and a vector copy's
    rows are copies of the old model's vectors: its twin is emptied before the
    copied table's pages write the new ones. No text is embedded.
    """
    client = ch or _default_client()
    await _owned_empty_twin(names, schema, snapshot_uuid, target_uuid, fingerprint, client)
    await client.execute(f"TRUNCATE TABLE loom.{names.target} SYNC")
    await verify_empty_twin(names, schema, snapshot_uuid, target_uuid, fingerprint, ch=client)
