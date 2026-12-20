"""A collection's settings stored in its directory row: its archive (the date it is
archived from, the namespaces that replace it, the down-rank factor of its hits)."""

from __future__ import annotations

from server.auth import namespace_rows, sharing
from server.auth.grant_claims import account_change
from server.core import pg_registry
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import ValidationError
from server.core.numbers import float32_shown
from server.identity.api.models_collections import (
    CollectionSettingsSetInput,
    CollectionSettingsSetOutput,
)
from server.identity.app import namespace_lifecycle
from server.identity.store import collections as collections_repo
from server.identity.store import namespaces as namespaces_repo


@pg_registry.landing()
async def handle_collection_settings_set(
    input: CollectionSettingsSetInput,
) -> CollectionSettingsSetOutput:
    """The transport checks ADMIN on this collection before its settings are read or
    changed. A field left out keeps the stored value."""
    org, namespace = input.org, input.namespace
    patch = namespace_lifecycle.patch_of(input)
    if not patch:
        raise ValidationError("supply at least one collection setting")
    if not sharing.is_collection(namespace) or sharing.is_personal(namespace):
        raise ValidationError("collection settings require a non-personal collection")
    ch = get_client()
    await namespace_lifecycle.admit(namespace, patch, ch)
    async with account_change(org, namespace):
        with own_write_reads():
            row = await namespaces_repo.fetch_row(org, namespace, ch=ch)
            live = await collections_repo.fetch(org, namespace, ch=ch)
        if not row or row.get("kind") != "collection" or not row.get("active") or not live:
            raise ValidationError("collection settings require an active collection")
        held = namespace_lifecycle.stored(row)
        changed = any(held[key] != value for key, value in patch.items())
        if changed:
            stamp = max(naive_utc_now_seconds(), row["updated_at"])
            new = {**row, **patch, "updated_at": stamp}
            written = await namespace_rows.write(
                org, [new], edit=lambda held: held and {**held, **patch}, ch=ch
            )
            row = written[0] if written else row
    served = namespace_lifecycle.stored(row)
    return CollectionSettingsSetOutput(
        namespace=namespace,
        changed=changed,
        archived_on=served["archived_on"],
        preferred_namespaces=await namespace_lifecycle.served_preferred(
            served["preferred_namespaces"], namespace_lifecycle.reach_of(org)
        ),
        archived_down_rank_factor=float32_shown(served["archived_down_rank_factor"]),
    )
