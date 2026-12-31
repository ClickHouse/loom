"""A collection's settings: in its directory row its archive (the date it is archived
from, the namespaces that replace it, the down-rank factor of its hits), the categories
its mined decisions take (`decision_categories`), whether decisions are mined from its
uploads (`upload_mining`), the host of the org's embedding route it consents to
(`embedding_route_opt_in`), its default answer set (`answer_defaults`), its attribution
opt-out list (`attribution_settings`), whether reads may group by its person facets
(`facet_grouping`) and its limits on the per-item content a clamped read serves
(`per_item_limits`); its label settings in their own table (`label_settings`), which the
write-label path reads by the collection's name as it does a namespace's."""

from __future__ import annotations

from contextlib import AsyncExitStack
from typing import Any

from server.auth import namespace_rows, sharing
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
    answer_defaults,
    attribution_settings,
    decision_categories,
    embedding_route_opt_in,
    facet_grouping,
    label_settings,
    namespace_lifecycle,
    per_item_limits,
    upload_mining,
)
from server.identity.domain import settings_preview
from server.identity.store import collections as collections_repo
from server.identity.store import namespaces as namespaces_repo
from server.memory.app.provenance import writer_actor


@pg_registry.landing()
async def handle_collection_settings_set(
    input: CollectionSettingsSetInput,
) -> CollectionSettingsSetOutput:
    """The transport checks ADMIN on this collection before its settings are read or
    changed. A field left out keeps the stored value. A change to the attribution opt-out
    list, the default label or the bots it works for is previewed first: a dry run, or a
    call without the dry run's `preview_sha256`, answers the previews and writes nothing."""
    org, namespace = input.org, input.namespace
    patch = {
        **namespace_lifecycle.patch_of(input),
        **decision_categories.patch_of(input),
        **upload_mining.patch_of(input),
        **embedding_route_opt_in.patch_of(input),
    }
    grouping = input.facet_person_grouping
    if (defaults := answer_defaults.sent(input)) is not None:
        patch[answer_defaults.FIELD] = defaults
    limits = {name: getattr(input, name) for name in LIMIT_NAMES}
    _refuse_unsettable(input, patch, grouping, limits)
    ch = get_client()
    await namespace_lifecycle.admit(namespace, patch, ch)
    await decision_categories.admit(patch, ch)
    await upload_mining.admit(patch, ch)
    await embedding_route_opt_in.admit(org, namespace, patch, ch)
    # `released` starts the opt-out rewrite once the lock is released, even when the label
    # write fails: a task started under the lock would keep its statement bound and
    # sequential reads.
    async with AsyncExitStack() as released, account_change(org, namespace):
        with own_write_reads():
            row = await namespaces_repo.fetch_row(org, namespace, ch=ch)
            live = await collections_repo.fetch(org, namespace, ch=ch)
        if not row or row.get("kind") != "collection" or not row.get("active") or not live:
            raise ValidationError("collection settings require an active collection")
        opt_out = await attribution_settings.plan(input, row, ch, actor=writer_actor())
        labels = await label_settings.plan(input, ch, collection=True)
        verdict = settings_preview.judge(
            input,
            attribution=opt_out.hash if opt_out is not None else "",
            labels=labels.labels_hash if labels is not None else "",
        )
        if verdict.dry_run:
            return await _answer(input, row, False, opt_out, labels, verdict)
        grouped_was = facet_grouping.policy_of(row)
        regrouped = await facet_grouping.admit(grouping, row, ch)
        await answer_defaults.admit(defaults, row, ch)
        limited = await per_item_limits.admit(limits, row, ch)
        held = {
            **namespace_lifecycle.stored(row),
            **decision_categories.stored(row),
            **upload_mining.stored(row),
            **embedding_route_opt_in.stored(row),
            answer_defaults.FIELD: answer_defaults.stored_of(row),
        }
        changed = (
            regrouped or bool(limited) or any(held[key] != value for key, value in patch.items())
        )
        if regrouped:
            patch = {**patch, "facet_person_grouping": grouping}
        patch = {**patch, **limited}  # the limits that change what the row holds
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
            embedding_route_opt_in.written(org, patch)
            if regrouped:
                await facet_grouping.record_change(
                    org, namespace, grouped_was, facet_grouping.policy_of(new), actor=writer_actor()
                )
        if opt_out is not None:
            released.callback(attribution_settings.start_rewrite, org, namespace)
            await attribution_settings.audit_change(org, namespace, opt_out, actor=writer_actor())
        if labels is not None and labels.changed:
            # Last: a label write that fails leaves the stored opt-out list audited, its
            # rewrite started once the lock is released.
            await label_settings.apply(
                org,
                namespace,
                labels,
                verdict.value if labels.labels_hash else "",
                actor=writer_actor(),
            )
            changed = True
    return await _answer(input, row, changed, opt_out, labels, verdict)


def _refuse_unsettable(
    input: CollectionSettingsSetInput,
    patch: dict[str, Any],
    grouping: Any,
    limits: dict[str, Any],
) -> None:
    """Refuse what this op cannot set: a call that sends no setting and is no dry run, and
    a namespace that is not a collection or is a personal one."""
    sent = (
        attribution_settings.changes(input)
        or bool(label_settings.sent(input))
        or any(v is not None for v in limits.values())
    )
    if not patch and grouping is None and not sent and not input.dry_run:
        raise ValidationError("supply at least one collection setting")
    if not sharing.is_collection(input.namespace) or sharing.is_personal(input.namespace):
        raise ValidationError("collection settings require a non-personal collection")


async def _answer(
    input: CollectionSettingsSetInput,
    row: dict[str, Any],
    changed: bool,
    opt_out: attribution_settings.Change | None,
    labels: label_settings.Plan | None,
    verdict: settings_preview.Verdict,
) -> CollectionSettingsSetOutput:
    served = namespace_lifecycle.stored(row)
    # A dry run answers the label settings as stored, any other call as it stored them.
    facts = None if labels is None else labels.old if verdict.dry_run else labels.new
    return CollectionSettingsSetOutput(
        namespace=input.namespace,
        changed=changed,
        archived_on=served["archived_on"],
        preferred_namespaces=await namespace_lifecycle.served_preferred(
            served["preferred_namespaces"], namespace_lifecycle.reach_of(input.org)
        ),
        archived_down_rank_factor=float32_shown(served["archived_down_rank_factor"]),
        decision_categories=decision_categories.stored(row)[decision_categories.FIELD],
        mine_uploads=upload_mining.stored(row)[upload_mining.FIELD],
        embedding_route_host=embedding_route_opt_in.stored(row)[embedding_route_opt_in.FIELD],
        attribution_preview=opt_out.preview(verdict.shown) if opt_out is not None else None,
        label_preview=labels.preview(verdict.shown) if labels is not None else None,
        label_settings=(
            await label_settings.settings_out(input.org, input.namespace, facts)
            if facts is not None
            else None
        ),
        label_person_writes=input.label_person_writes,
        recall_per_item=input.recall_per_item,
        bulk_per_item=input.bulk_per_item,
    )
