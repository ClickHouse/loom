"""A complete Workspace union precedes every content, ACL and membership publication."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
from datetime import UTC, datetime
from typing import Any

from server.clients import gdrive
from server.clients._vendor import VendorError
from server.core.ch import sequential_reads, set_query_tag
from server.knowledge.app import crawl_authority, mirrors, private_sync
from server.knowledge.app import source_gdrive_items as items
from server.knowledge.app import source_sync as sync
from server.knowledge.app import source_sync_mirror as mirror_sync
from server.knowledge.domain import access_list
from server.knowledge.domain.source_crawl import Expansion, File, Union
from server.knowledge.domain.sources import (
    KnowledgeSource,
    home,
    json_object,
    mirror_uri,
    mirror_uri_suffix,
)
from server.knowledge.store import crawl_publication, documents
from server.knowledge.store import mirrors as mirror_store
from server.knowledge.store import sources as store
from server.settings import settings


async def observe(
    authority: crawl_authority.Authority,
    run: sync.Pass,
    *,
    maximum_files: int,
    observations: dict[str, items.Listing] | None = None,
    result: sync.TurnResult | None = None,
) -> tuple[Expansion, tuple[File, ...]]:
    """No partial person's listing, membership or ACL reaches persistent storage."""
    source = authority.source
    expansion = await authority.prepare()
    union = Union(expansion, maximum_files)
    for person in expansion.people:
        if run.budget.exhausted():
            raise TimeoutError("crawl union exceeds the pass budget")
        token = await authority.drive(person)
        listing = await items.list_items(
            token,
            source.items,
            source.config.get("include", []),
            fields=gdrive.LISTED_WITH_PERMISSIONS + ",owners(me,emailAddress)",
            out_of_time=run.budget.exhausted,
            limit=maximum_files,
        )
        await token.check()
        visibility = result if result is not None else sync.TurnResult()
        if (
            not await sync._items_visible(token, source.items, visibility, run.budget.exhausted)
            or not visibility.complete
        ):
            raise VendorError("crawl selected items unavailable")
        if observations is not None:
            observations[person.id] = listing
        for file in listing.files:
            if "permissions" not in file:
                # Paced and budgeted; one file's failed read reads `unread` this turn, and
                # a rate limit or refusal fails the turn.
                if run.budget.exhausted():
                    raise TimeoutError("crawl union exceeds the pass budget")
                try:
                    file["permissions"] = await gdrive.file_permissions(token, str(file["id"]))
                except (gdrive.RateLimited, gdrive.CredentialRefused):
                    raise
                except gdrive.VendorError:
                    file["permissions"] = None
                await token.check()
                await asyncio.sleep(mirror_sync.PERMISSIONS_PACE_S)
        union.add(
            person,
            listing.files,
            whole=(
                listing.whole
                and not listing.ran_out
                and not listing.lost_item
                and not listing.walk_cut
            ),
        )
    await authority.validate()
    files = union.complete()
    addresses = {sync.source_uri_of(file.metadata) for file in files}
    if len(addresses) != len(files) or any(not uri.startswith("https://") for uri in addresses):
        raise ValueError("crawl file address is unavailable or ambiguous")
    return expansion, files


async def turn(
    source: KnowledgeSource,
    state: dict[str, str],
    run: sync.Pass,
    *,
    bounds: crawl_authority.Bounds | None = None,
    membership_bound: int | None = None,
    maximum_files: int | None = None,
) -> sync.TurnResult:
    """Publish only a complete observation under the exact retained registration."""
    set_query_tag("knowledge.crawl.sync")
    bounds = bounds or crawl_authority.configured_bounds()
    maximum_files = settings.knowledge_crawl_max_files if maximum_files is None else maximum_files
    # The options are read only once `resolve` has validated them.
    authority = await crawl_authority.resolve(source, deadline=run.budget.stop_after, bounds=bounds)
    if membership_bound is None:
        # A group can be reached by configured alias, primary address and provider id.
        membership_bound = 3 * bounds.directory.groups + len(source.crawl_options["subjects"])
    asked = json_object(state.get("detail", ""))
    known = await mirrors.live_mirror(source.org, source.namespace)
    detail = await mirror_sync._own_state(source, known, asked)
    result = sync.TurnResult(full=bool(detail.get("full")) or sync.full_due(detail))
    sync.start_waits(result, detail)
    observations: dict[str, items.Listing] = {}
    started = datetime.now(UTC)
    try:
        expansion, files = await observe(
            authority, run, maximum_files=maximum_files, observations=observations, result=result
        )
    except (VendorError, ValueError, TimeoutError):
        result.fail("failed", "crawl observation incomplete")
        return result
    async with authority.using(expansion.people):
        mirror = await mirrors.ensure_mirror(
            source.org,
            source.namespace,
            still_current=functools.partial(sync.require_current, source),
        )
        if mirror != known:
            detail = await mirror_sync._own_state(source, "", asked)
            result.full = bool(detail.get("full")) or sync.full_due(detail)
            sync.start_waits(result, detail)
        source = dataclasses.replace(source, mirror=mirror)
        result.mirror = mirror
        async with private_sync.mirror_costs(source.org, mirror, sync.WORKER):
            await _publish(
                source,
                authority,
                expansion,
                files,
                observations,
                started,
                run,
                result,
                membership_bound,
            )
    return result


def _changed_lists(
    copies: list[dict[str, Any]], listed: dict[str, File]
) -> dict[str, access_list.AccessList]:
    """Each copy's list this turn, only where it differs from the stored one: an unlisted
    copy reads `unread`, and a changed file keeps only the readers both revisions had."""
    by_uri = {copy["source_uri"]: copy for copy in copies}
    wanted = {uri: access_list.UNREAD for uri in by_uri}
    for uri, file in listed.items():
        permissions = file.access
        previous = by_uri.get(uri)
        if previous is not None and previous["source_revision"] != str(
            file.metadata.get("modifiedTime") or ""
        ):
            permissions = access_list.common(
                access_list.from_json(previous["access_json"]), permissions
            )
        wanted[uri] = permissions
    return {
        uri: access
        for uri, access in wanted.items()
        if uri not in by_uri or access_list.from_json(by_uri[uri]["access_json"]) != access
    }


async def _permissions(file: File) -> access_list.AccessList:
    return file.access


async def _publish(
    source: KnowledgeSource,
    authority: crawl_authority.Authority,
    expansion: Expansion,
    files: tuple[File, ...],
    observations: dict[str, items.Listing],
    started: datetime,
    run: sync.Pass,
    result: sync.TurnResult,
    membership_bound: int,
) -> None:
    result.documents_seen = len(files)
    with sequential_reads():
        copies = await store.every_copy(source.org, *home(source))
    stored = sync.index_with_room(result, [c for c in copies if c["searchable"]])
    people = {person.id: person for person in expansion.people}
    listed = {
        mirror_uri(sync.source_uri_of(file.metadata), source.source_id): file for file in files
    }
    # Narrow every old ACL before fresh content or a complete-listing proof can land.
    if not await mirror_sync._write_lists(source, _changed_lists(copies, listed)):
        result.fail("failed", "crawl permissions changed ownership")
        return
    for uri, file in listed.items():
        selected = tuple(people[id] for id in file.presenters)
        async with authority.using(selected):
            token = await authority.drive(selected[0])
            read_access = functools.partial(_permissions, file)
            if not await sync.sync_file(
                source,
                token,
                file.metadata,
                uri,
                stored.get(file.id),
                run,
                result,
                read_access=read_access,
            ):
                break
    if run.budget.exhausted():
        result.mark(sync.TurnMark.PASS_BOUND)
        return
    if not result.complete or result.status != "ok":
        return
    if await documents.publications_owed(
        source.org, source.mirror, mirror_uri_suffix(source.source_id)
    ):
        return
    for copy in copies:
        if copy["source_uri"] in listed:
            continue
        if run.spent():
            result.mark(sync.TurnMark.PASS_BOUND)
            return
        run.left -= 1
        gone = await _gone(authority, expansion, observations, copy["file_id"], result, run)
        if gone is None:
            return
        if gone:
            async with sync.publication_guard(source):
                if await sync.retire(source, copy["source_uri"]):
                    result.removed += 1
    async with crawl_authority.current(source).publication_guard(fresh=True):
        await crawl_publication.groups(source, expansion, started, maximum=membership_bound)
        await mirror_store.record_listing(
            source.org,
            source.mirror,
            source.source_id,
            source.name,
            started,
            crawl_generation=source.crawl_generation,
        )


async def _gone(
    authority: crawl_authority.Authority,
    expansion: Expansion,
    observations: dict[str, items.Listing],
    file_id: str,
    result: sync.TurnResult,
    run: sync.Pass,
) -> bool | None:
    """Page movement can omit a reached file: every eligible presenter must confirm its
    absence, within the pass's time. With no eligible presenter the copy stays, read by
    nobody (`unread`). None when the pass ran out of time first."""
    if not expansion.people:
        return False
    for person in expansion.people:
        if run.budget.exhausted():
            result.mark(sync.TurnMark.PASS_BOUND)
            return None
        token = await authority.drive(person)
        gone = await sync.file_gone(token, file_id, observations[person.id], result)
        await token.check()
        if not gone:
            return gone
    return True
