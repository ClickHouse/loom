"""Mirrored page and tracker sources reuse their native turn inside the checked mirror
boundary: a person's connected page or project source, and a tracker source holding its
own credential whose private teams are read for their members. Only a complete full
listing with current authority vouches for a page or project source's copies; a tracker
source of teams reads its teams' members in a cycle, and its turn writes the listing row
itself (`source_sync_linear_teams`)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from server.knowledge.app import (
    connected_accounts,
    source_covering,
    source_sync_linear,
    source_sync_mirror,
    source_sync_notion,
)
from server.knowledge.app import source_sync as sync
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.sources import (
    KnowledgeSource,
    mirror_uri_suffix,
    reads_issues,
)
from server.knowledge.store import connected_accounts as account_store
from server.knowledge.store import documents
from server.knowledge.store import mirrors as mirror_store
from server.knowledge.store import sources as source_store
from server.workers import pass_context


async def ensure_current(src: KnowledgeSource) -> None:
    """Repair a missed lifecycle hook without stopping another namespace's source."""
    try:
        await sync.require_current(src)
        return
    except connected_accounts.OwnerUnavailable:
        pass
    async with connected_accounts.account_lease(src.org, src.owner_subject, src.kind):
        async with source_ops.sources_lease(src.org, src.namespace):
            current = await source_store.latest_source(src.org, src.namespace, src.name)
            if (
                current is None
                or not current.active
                or current.source_id != src.source_id
                or current.connection_id != src.connection_id
                or current.owner_subject != src.owner_subject
                or current.credential_mode != "connected"
                or current.kind != src.kind
                or current.items != src.items
                or current.config != src.config
            ):
                raise sync.SourceGone(sync._cursor_of(src))
            account = await account_store.get(src.org, src.owner_subject, src.kind)
            if account is None:
                raise connected_accounts.unavailable()
            try:
                await connected_accounts._source_standing(current, account)
                return
            except connected_accounts.OwnerUnavailable:
                pass
            await source_ops.retire_owner_inactive(current)
    raise sync.SourceGone(sync._cursor_of(src))


async def turn(src: KnowledgeSource, state: dict[str, str], run: sync.Pass) -> sync.TurnResult:
    """The native turn in the namespace's mirror, then, after a complete full listing
    with no publication owed, the listing row as of the turn's start; a tracker source
    of teams, whose full listing vouches for no list, writes its own. The native turn
    starts from no stamp: it lists every item, so the one under the mirror is not read.
    A person's source stores no item a central copy of the same upstream covers for its
    owner (`source_covering`): it records its tenant once known (`TENANT_STATE`) and, once
    a turn handled every listed item, how many it skipped (`COVERED_KEY`), so a turn that
    fails or stops short keeps the count before it; and it retires the copies it stored
    of them last, within the pass bound."""
    async with source_sync_mirror.in_mirror(src, state) as (src, detail, _stamp):
        started = datetime.now(UTC)
        # A personal mirror always lists all items. Linear refreshes project and team
        # lists even for unchanged text, and a source of teams goes to its team turn;
        # Notion's owner entry is fixed by its source generation.
        native_turn = source_sync_notion.turn if src.kind == "notion" else source_sync_linear.turn
        cover = await source_covering.cover_for(src, detail)
        with source_covering.bound(cover):
            result = await native_turn(src, {"detail": json.dumps(detail), "state_value": ""}, run)
        if cover is not None:
            if result.complete:
                result.kind_state[source_covering.COVERED_KEY] = cover.covered
            if cover.tenant:
                result.kind_state[source_covering.TENANT_STATE] = cover.tenant
            result.registrations = cover.registrations
        result.mirror = src.mirror
        if (
            result.complete
            and result.status == "ok"
            and result.full
            and not reads_issues(src)
            and not run.budget.exhausted()
            and not await documents.publications_owed(
                src.org, src.mirror, mirror_uri_suffix(src.source_id)
            )
        ):
            pass_context.check_stop()
            async with sync.publication_guard(src):
                await mirror_store.record_listing(
                    src.org, src.mirror, src.source_id, src.name, started
                )
        if cover is not None:
            # After the listing row, which a retirement's publication would hold back: the
            # copies of the items left to a central copy.
            await sync.retire_left(src, cover.left, run, result, mechanism="scope_change")
    return result
