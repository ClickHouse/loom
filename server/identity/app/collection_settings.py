"""A collection's settings stored in its directory row: its archive (the date it is
archived from, the namespaces that replace it, the down-rank factor of its hits), its
attribution opt-out list (`attribution_settings`), whether reads may group by its
person facets (`facet_grouping`) and its limits on the per-item content a clamped read
serves (`per_item_limits`); and in its label settings, whether people's writes into it are
labelled from their runs' reads (`namespace_labels.label_person_writes`), which the
write-label path reads by the collection's name as it does a namespace's."""

from __future__ import annotations

from typing import Any

from server.auth import namespace_labels, namespace_rows, sharing
from server.auth.grant_claims import account_change
from server.core import pg_registry
from server.core.ch import get_client, own_write_reads
from server.core.ch_writes import committed_insert_settings
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import ValidationError
from server.core.numbers import float32_shown
from server.core.per_item_scope import LIMIT_NAMES
from server.identity.api.models_collections import (
    CollectionSettingsSetInput,
    CollectionSettingsSetOutput,
)
from server.identity.app import (
    attribution_settings,
    facet_grouping,
    namespace_lifecycle,
    per_item_limits,
)
from server.identity.store import collections as collections_repo
from server.identity.store import namespaces as namespaces_repo
from server.memory.app.provenance import writer_actor


@pg_registry.landing()
async def handle_collection_settings_set(
    input: CollectionSettingsSetInput,
) -> CollectionSettingsSetOutput:
    """The transport checks ADMIN on this collection before its settings are read or
    changed. A field left out keeps the stored value. A change to the attribution opt-out
    list is previewed first: a dry run, or a call without the dry run's `preview_sha256`,
    answers the preview and writes nothing."""
    org, namespace = input.org, input.namespace
    patch = namespace_lifecycle.patch_of(input)
    grouping = input.facet_person_grouping
    limits = {name: getattr(input, name) for name in LIMIT_NAMES}
    if (
        not patch
        and grouping is None
        and input.label_person_writes is None
        and all(v is None for v in limits.values())
        and not attribution_settings.changes(input)
        and not input.dry_run
    ):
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
        opt_out = await attribution_settings.plan(input, row, ch, actor=writer_actor())
        if input.dry_run or (opt_out is not None and not opt_out.confirmed):
            return await _answer(input, row, False, opt_out)
        grouped_was = facet_grouping.policy_of(row)
        regrouped = await facet_grouping.admit(grouping, row, ch)
        limited = await per_item_limits.admit(limits, row, ch)
        relabelled = False
        if input.label_person_writes is not None:
            # Before the directory row: a failure here leaves a confirmed opt-out list
            # unstored for the same `preview_sha256`; a retry after a later failure writes nothing.
            relabelled = await namespace_labels.put_settings(
                org,
                namespace,
                set_by=writer_actor() or "",
                label_person_writes=input.label_person_writes,
            )
        held = namespace_lifecycle.stored(row)
        changed = regrouped or any(held[key] != value for key, value in patch.items())
        if regrouped:
            patch = {**patch, "facet_person_grouping": grouping}
        if limited:
            patch, changed = {**patch, **limited}, True
        if opt_out is not None:
            patch, changed = {**patch, **opt_out.column()}, True
        if changed:
            stamp = max(naive_utc_now_seconds(), row["updated_at"])
            new = {**row, **patch, "updated_at": stamp}
            # A changed opt-out list, person grouping or per-item limit is in the table
            # before the call answers: the next meeting write or read, through any
            # replica, reads it.
            committed = opt_out is not None or regrouped or bool(limited)
            written = await namespace_rows.write(
                org,
                [new],
                edit=lambda held: held and {**held, **patch},
                ch=ch,
                settings=committed_insert_settings() if committed else None,
            )
            row = written[0] if written else row
            if regrouped:
                await facet_grouping.record_change(
                    org, namespace, grouped_was, facet_grouping.policy_of(new), actor=writer_actor()
                )
    if opt_out is not None:
        await attribution_settings.after_write(org, namespace, opt_out, actor=writer_actor())
    return await _answer(input, row, changed or relabelled, opt_out)


async def _answer(
    input: CollectionSettingsSetInput,
    row: dict[str, Any],
    changed: bool,
    opt_out: attribution_settings.Change | None,
) -> CollectionSettingsSetOutput:
    served = namespace_lifecycle.stored(row)
    return CollectionSettingsSetOutput(
        namespace=input.namespace,
        changed=changed,
        archived_on=served["archived_on"],
        preferred_namespaces=await namespace_lifecycle.served_preferred(
            served["preferred_namespaces"], namespace_lifecycle.reach_of(input.org)
        ),
        archived_down_rank_factor=float32_shown(served["archived_down_rank_factor"]),
        attribution_preview=opt_out.preview() if opt_out is not None else None,
        label_person_writes=input.label_person_writes,
        recall_per_item=input.recall_per_item,
        bulk_per_item=input.bulk_per_item,
    )
