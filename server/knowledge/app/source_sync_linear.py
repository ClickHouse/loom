"""One sync turn of a `linear` source: a project tracker's documents, read over its
GraphQL API (`server.clients.linear`). The pass, its bounds, the waits and the
state it records are `server.knowledge.app.source_sync`'s; this module lists,
fetches and retires the documents of one source of project items. A source of team
or workspace items has its own turn (`source_sync_linear_teams`).

A project's document list is small, so every turn reads each project's whole list
(ids, titles, stamps and links, every page), with no incremental listing. A
document whose stored copy has the listed revision (`updatedAt`) and address is
skipped without a fetch; a changed one is fetched (its content is Markdown
already) and written with `knowledge.upsert` like a folder's files. Its address
is the document's own link, which changes with its title, so a renamed document is
written at its new address and its old one retired.

The list is the positive evidence for removals: only when every project was read
on every page is a stored document missing from it looked up, and retired when
the tracker reports it not found, trashed, archived or in none of the source's
projects. Each project is a container of the source (`source_containers`): one the
key cannot see, or any other listing failure, is recorded failing and keeps its
synced-through time, and the turn retires nothing, while the other projects'
documents are written and their times advance. The turn fails only when every
project failed.

Trouble with one document is that document's, as for a folder's files: a refusal
or a document over the size bound is given up on its revision at once, any other
failure on it waits. A rate limit (a 429 or a GraphQL error typed `ratelimited`)
and a refused key are the turn's.
"""

from __future__ import annotations

import functools
import logging
from typing import Any

from server.clients import linear
from server.clients._checked_access import Credential
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import ChecksRequiredError, EmbeddingRouteHeld, ValidationError
from server.knowledge.app import mirror_readiness, source_covering, source_sync_linear_teams
from server.knowledge.app import source_sync as sync
from server.knowledge.domain import access_list, failures
from server.knowledge.domain.source_passes import LISTED_ITEMS
from server.knowledge.domain.sources import (
    KnowledgeSource,
    home,
    item_ids,
    item_key,
    json_object,
    reads_issues,
)
from server.knowledge.store import sources as store
from server.settings import settings

log = logging.getLogger("loom.knowledge.source_sync")


def _as_file(node: dict[str, Any]) -> dict[str, Any]:
    """A listed document under the keys the shared helpers read (`id`, `name`,
    `modifiedTime`, `webViewLink`, `createdTime`, `author`), with its address."""
    creator = node.get("creator")
    return {
        "id": str(node.get("id") or ""),
        "name": str(node.get("title") or ""),
        "modifiedTime": str(node.get("updatedAt") or ""),
        "webViewLink": str(node.get("url") or ""),
        "createdTime": str(node.get("createdAt") or ""),
        # A deleted or integration creator comes as null.
        "author": str(creator.get("displayName") or "") if isinstance(creator, dict) else "",
        # Without query or fragment, so it stays one citation token.
        "uri": str(node.get("url") or "").split("#", 1)[0].split("?", 1)[0],
    }


async def turn(src: KnowledgeSource, state: dict[str, str], run: sync.Pass) -> sync.TurnResult:
    """The turn of a source of team or workspace items (`source_sync_linear_teams`), else
    `_project_turn`."""
    if reads_issues(src):
        return await source_sync_linear_teams.turn(src, state, run)
    return await _project_turn(src, state, run)


async def _project_turn(
    src: KnowledgeSource, state: dict[str, str], run: sync.Pass
) -> sync.TurnResult:
    """List every project's documents, write the changed ones, and retire those a
    complete list no longer has."""
    detail = json_object(state.get("detail", ""))
    result = sync.TurnResult()
    # Every list is whole; `full` (the first turn, a full request, the periodic
    # one) only grants the given-up documents their retry.
    result.full = bool(detail.get("full")) or not state.get("state_value") or sync.full_due(detail)
    sync.start_waits(result, detail)
    if (key := await sync.open_credential(src, result, run)) is None:
        return result
    projects = item_ids(src.items, "project")
    result.container_ids = frozenset(projects)
    listed_at = utc_now()
    found = await _list_projects(src, key, projects, result)
    if found is None:
        return result
    files, read = found
    # Only a list read whole, every project on every page, says what is absent.
    trusted = result.complete
    result.documents_seen = len(files)
    newest = max((f["modifiedTime"] for f in files.values()), default="")
    result.newest = sync.capped(newest, listed_at)
    if trusted:
        result.waits = {k: v for k, v in result.waits.items() if k in files}
    stored = await _stored_copies(src, files, result, whole=trusted)
    # A connected turn decides which listed documents a central copy covers, a page at a time.
    await source_covering.prefetch((f["uri"] for f in files.values()), credential=key)
    handled = True
    for f in sync.newest_first(files.values()):
        fetch_and_write = functools.partial(_fetch_and_write, src, key, f, result)
        prior = stored.get(f["id"])
        if not await sync.sync_item(src, f, f["uri"], prior, run, result, fetch_and_write):
            handled = False
            break
    # A project's list is whole, so its read time is its synced-through time once every
    # listed document was handled; one still waiting keeps the project's stored time
    # (`TurnResult.waited`).
    synced = listed_at.isoformat() if handled else None
    for project_id in read:
        result.container(project_id, name=project_id, health="ok", synced_through=synced)
    if trusted and result.complete:
        # A document listed without an https link counts as absent, so its stored
        # copy is kept only if the lookup finds it still in a project.
        listed = {k: f["uri"] for k, f in files.items() if f["uri"].startswith("https://")}
        gone = functools.partial(_document_gone, key, projects=set(projects), result=result)
        await sync.retire_absent(src, listed, gone, run, result)
    return result


async def _list_projects(
    src: KnowledgeSource, key: Credential, projects: list[str], result: sync.TurnResult
) -> tuple[dict[str, dict[str, Any]], list[str]] | None:
    """Every listed document by id, and the projects whose list was read whole; None when
    the turn ended. A project the key cannot read is recorded failing and the others are
    still listed: the turn fails only when every project failed, with the first one's
    error, and a rate limit or a refused credential fails it at once."""
    files: dict[str, dict[str, Any]] = {}
    # The projects whose documents the turn listed, by id, and as item keys its listing's
    # progress.
    read: list[str] = []
    listed: list[str] = []
    result.kind_state[LISTED_ITEMS] = listed
    failed_with = ""
    for project_id in projects:
        try:
            permissions, nodes = await _project(src, key, project_id)
        except linear.RateLimited:
            result.fail("rate_limited", "rate_limited")
            return None
        except linear.CredentialRefused as e:
            result.fail("credential_invalid", sync.client_error(e))
            return None
        except linear.LinearError as e:
            # This project's documents are unknown: nothing is retired this turn, and the
            # other projects' documents are still written. The turn reads no project
            # name, so a project is named by its id.
            result.container(project_id, name=project_id, health="failing", error=e.reason)
            failed_with = failed_with or sync.client_error(e)
            continue
        read.append(project_id)
        listed.append(item_key({"type": "project", "id": project_id}))
        for node in nodes:
            f = _as_file(node)
            if src.credential_mode == "connected":
                f["uri"] = sync.bound_source_uri(src, f["uri"])
                f["access"] = permissions
            if linear.valid_id(f["id"]):
                files.setdefault(f["id"], f)
                result.listed_in.setdefault(f["id"], project_id)
    if projects and not read:
        result.fail("failed", failed_with)
        return None
    return files, read


async def _project(
    src: KnowledgeSource, key: Credential, project_id: str
) -> tuple[access_list.AccessList, list[dict[str, Any]]]:
    """A project's documents, with the access its copies take: of a connected source the
    project's members, else unread."""
    permissions = access_list.UNREAD
    if src.credential_mode == "connected":
        permissions = access_list.AccessList(
            owner=src.owner_subject,
            emails=await linear.project_member_emails(key, project_id),
        )
    return permissions, await linear.project_documents(key, project_id)


async def _fetch_and_write(
    src: KnowledgeSource, key: Credential, f: dict[str, Any], result: sync.TurnResult
) -> str:
    """Fetch and write one document: `written`, `skipped` (another writer took the
    address during the fetch), `waiting`, `given_up` or `stop`, as `sync.sync_item`
    expects."""
    max_bytes = int(settings.knowledge_source_sync_max_file_bytes)
    try:
        doc = await linear.document(key, f["id"], max_bytes=max_bytes)
    except linear.RateLimited:
        result.fail("rate_limited", "rate_limited")
        return "stop"
    except linear.CredentialRefused as e:
        result.fail("credential_invalid", sync.client_error(e))
        return "stop"
    except (linear.TooLarge, linear.NotFound) as e:
        # Over the bound, or gone since the listing: the next list says which.
        return sync.give_up(f, result, e.reason)
    except linear.LinearError as e:
        if e.refused:
            return sync.give_up(f, result, e.reason)
        # A 5xx, a timeout, an answer without the document: it may fetch next time.
        return sync.wait(f, result, _wait_reason(e), sync.client_error(e))
    await sync.require_current(src)
    content = str(doc.get("content") or "")
    try:
        written = await sync.write_document(
            src,
            f,
            f["uri"],
            content,
            ingested_format="markdown",
            permissions=f.get("access", access_list.UNREAD),
        )
    except ChecksRequiredError as e:
        return sync.hold_for_checks(f, result, e)
    except EmbeddingRouteHeld as e:
        return sync.route_held(result, e)
    except mirror_readiness.NotServing:
        raise  # a wait for mirror readiness, which the commit guard read (`sync._sync_turn`)
    except ValidationError as e:
        # The write refuses this document whatever the pass: it will not go through.
        code = e.to_detail().get("code") or "invalid"
        return sync.give_up(f, result, f"write_refused:{code}")
    except Exception as e:  # noqa: BLE001 — one document's write must not stop the others
        log.warning("knowledge_source_sync: writing %s failed: %s", f["id"], e)
        return sync.wait(f, result, failures.failed_reason("write_failed", e), type(e).__name__)
    return sync.counted(result, written)


def _wait_reason(e: linear.LinearError) -> str:
    """The wait reason of a fetch failure that may pass: `http_<status>`, or `unreachable`
    with none, when the tracker did not answer (`failure_dependency`), which
    `failures.dependency_of_reason` reads as the upstream's, as `sync.vendor_reason`
    records a store's; else the failure's own reason (`graphql_<type>` of an answer that
    is not a refusal, `no_document`), the item's."""
    if failures.dependency_of(e) == "upstream":
        return f"http_{e.status}" if e.status else "unreachable"
    return e.reason


async def _stored_copies(
    src: KnowledgeSource, files: dict[str, dict[str, Any]], result: sync.TurnResult, *, whole: bool
) -> dict[str, dict[str, str]]:
    """The searchable stored copies by file id, each one only a fetch makes whole marked
    for it (`sync.mark_refetch`), and the turn's room, from one read of every copy: the
    turn lists every document, and a connected source's permission refresh compares
    every copy's list with the listing (`whole`: it lists every document)."""
    with sequential_reads():  # a replica behind the last turn would show an older list
        copies = await store.every_copy(src.org, *home(src))
    await sync.mark_refetch(src, copies)
    stored = sync.index_with_room(result, copies)
    if src.credential_mode == "connected":
        await _refresh_permissions(src, copies, files, whole=whole)
    return stored


async def _refresh_permissions(
    src: KnowledgeSource,
    copies: list[dict[str, str]],
    files: dict[str, dict[str, Any]],
    *,
    whole: bool,
) -> None:
    """Revocation reaches unchanged copies; changed text cannot inherit a wider ACL.
    `copies` is the turn's read of every copy, with its permission list."""
    from server.knowledge.app import source_sync_mirror

    listed = {f["uri"]: f for f in files.values()}

    def list_of(copy: dict[str, str]) -> access_list.AccessList | None:
        f = listed.get(copy["source_uri"])
        if f is None:
            return access_list.UNREAD if whole else None
        access: access_list.AccessList = f["access"]
        return access

    def behind(copy: dict[str, str]) -> bool:
        f = listed.get(copy["source_uri"])
        return f is not None and copy["source_revision"] != f["modifiedTime"]

    if unwritten := await source_sync_mirror.refresh_lists(src, copies, list_of, behind):
        raise ValidationError(source_sync_mirror.unwritten_note(unwritten))


async def _document_gone(
    key: Credential, document_id: str, projects: set[str], result: sync.TurnResult
) -> bool | None:
    """Whether the tracker says the document is gone: not found, trashed, archived,
    or in none of the source's projects. A lookup that fails retires nothing; a rate
    limit or a refused key is the turn's, and None stops the retiring."""
    if not linear.valid_id(document_id):
        return False  # not an id the tracker could be asked about: no evidence
    try:
        state = await linear.document_state(key, document_id)
    except linear.NotFound:
        return True
    except linear.RateLimited:
        result.fail("rate_limited", "rate_limited")
        return None
    except linear.CredentialRefused as e:
        result.fail("credential_invalid", sync.client_error(e))
        return None
    except linear.LinearError:
        return False
    project = state.get("project")
    project_id = project.get("id") if isinstance(project, dict) else None
    return bool(state.get("trashed") or state.get("archivedAt")) or project_id not in projects


__all__ = ["turn"]
