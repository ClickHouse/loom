"""A `gdrive` source's listing from its items, for the folder turn in
`source_sync`: folders (with `recursive`, every subfolder to MAX_DEPTH, and
MAX_WALK_FOLDERS subfolders per source), shared drives, single files and filters, at most
`gdrive.MAX_PARENTS` parent folders per query.

The listing also says what the items reach (`Listing.reaches`), so a file a
complete listing lacks is retired only when the store says it is outside every
item.
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from server.clients import gdrive
from server.clients._checked_access import CheckedAccess, Credential
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.sources import (
    MAX_DEPTH,
    MAX_WALK_FOLDERS,
    KnowledgeSource,
    include_media_prefixes,
    include_mime_types,
    reads_mime,
    unread_file_note,
)


async def drive_token(src: KnowledgeSource, *, deadline: float) -> Credential | None:
    """The source's Drive credential, checked out by `deadline`: a connected account's
    checkout as it is, else a token for its shared service account; None when the stored
    credential no longer opens. ValidationError (the credential mode is unavailable) and
    TimeoutError (the checkout did not answer by `deadline`) as
    `source_ops.credential_for` raises them, and the token exchange's VendorError."""
    credential = await source_ops.credential_for(src, deadline=deadline)
    if not credential:
        return None
    if isinstance(credential, CheckedAccess):
        return credential
    return await gdrive.access_token(gdrive.parse_service_account(credential))


@dataclass
class Listing:
    files: list[dict[str, Any]] = field(default_factory=list)
    # The store searched everything every query asked for.
    whole: bool = True
    # The pass ran out before every query was asked.
    ran_out: bool = False
    # An item listed nothing, which says nothing is absent (a shared drive the account left).
    lost_item: bool = False
    # Why the listing does not say what is absent (a walk cut at its bound); '' when it does.
    walk_cut: str = ""
    # Items that answered 404, are in the trash, or list nothing the source reads:
    # "item <n>: <reason>".
    notes: list[str] = field(default_factory=list)
    # What the items reach.
    folders: set[str] = field(default_factory=set)
    drives: set[str] = field(default_factory=set)
    file_ids: set[str] = field(default_factory=set)
    # Each filter with the file types it reads: `include` narrowed to its `kinds`, the
    # exact types and the media-type prefixes of its media kinds.
    filters: list[tuple[dict[str, Any], list[str], list[str]]] = field(default_factory=list)
    mime_types: list[str] = field(default_factory=list)
    prefixes: list[str] = field(default_factory=list)
    # With a cap on each query (`list_items`), the stamp a query cut at it listed every file
    # up to, the lowest of them: '' when no query was cut, so the listing is whole from its
    # `modified_after` on.
    cut_at: str = ""

    def cut(self, found: list[dict[str, Any]]) -> None:
        """Note a query cut at its cap, whose `found` came oldest change first and holds
        more than one stamp: it listed every file changed up to the stamp before its last
        file's."""
        stamps = [stamp(f) for f in found]
        listed_to = max(t for t in stamps if t < stamps[-1])
        self.cut_at = min(self.cut_at, listed_to) if self.cut_at else listed_to

    def reads_kind(self, state: dict[str, Any]) -> bool:
        """Whether `include` names the file's kind; a file whose kind the store did not
        say counts as read."""
        mime = state.get("mimeType")
        return not mime or reads_mime(str(mime), self.mime_types, self.prefixes)

    def reaches(self, file_id: str, state: dict[str, Any]) -> bool:
        """Whether a file, as `gdrive.file_state` reads it, is still one an item
        reaches. A filter is matched more broadly than the store matches it (a name
        fragment anywhere), so a doubt keeps the file. A file of a kind `include` no
        longer names is reached by none."""
        if not self.reads_kind(state):
            return False
        if file_id in self.file_ids or str(state.get("driveId") or "") in self.drives:
            return True
        parents = {str(p) for p in state.get("parents") or []}
        if parents & self.folders:
            return True
        return any(
            _matches(f, mime_types, prefixes, state) for f, mime_types, prefixes in self.filters
        )


def _matches(
    item: dict[str, Any], mime_types: list[str], prefixes: list[str], state: dict[str, Any]
) -> bool:
    if not reads_mime(str(state.get("mimeType") or ""), mime_types, prefixes):
        return False
    name = str(state.get("name") or "").lower()
    if "name_contains" in item and item["name_contains"].lower() not in name:
        return False
    modified = str(state.get("modifiedTime") or "")
    if "modified_after" in item and modified <= item["modified_after"] + "T00:00:00":
        return False
    return "in" not in item or item["in"] in {str(p) for p in state.get("parents") or []}


async def walk(
    token: Credential,
    roots: list[str],
    out: Listing,
    *,
    pace_s: float,
    out_of_time: Callable[[], bool] = lambda: False,
) -> None:
    """Add `roots` and their subfolders to `out.folders`, breadth first and level by
    level together, to MAX_DEPTH levels and at most MAX_WALK_FOLDERS subfolders, and
    record on `out` whether the store searched everything, the pass ran out, or the
    walk stopped at a bound with folders left unread."""
    seen = set(roots)
    out.folders.update(roots)
    frontier = list(roots)
    walked = 0
    for _ in range(MAX_DEPTH):
        if out_of_time():
            out.ran_out = True
            return
        # Enough ids to fill the walk's room even if every folder already seen is among
        # them; past that the walk is cut anyway.
        room = MAX_WALK_FOLDERS - walked + len(seen)
        children, complete = await gdrive.subfolders(token, frontier, limit=room, pace_s=pace_s)
        out.whole = out.whole and complete
        frontier = []
        for child in children:
            if child in seen:
                continue
            if walked >= MAX_WALK_FOLDERS:
                out.walk_cut = "more subfolders than a walk reads"
                return
            walked += 1
            seen.add(child)
            out.folders.add(child)
            frontier.append(child)
        if not frontier:
            return
    # The last level is cut only if it holds folders of its own: one page is enough to
    # tell, and an unsure answer counts as cut.
    if out_of_time():
        out.ran_out = True
    elif await gdrive.any_subfolder(token, frontier, seen):
        out.walk_cut = "more subfolders than a walk reads"


async def list_items(
    token: Credential,
    items: list[dict[str, Any]],
    include: list[str],
    *,
    modified_after: str = "",
    fields: str = gdrive.LISTED,
    pace_s: float = gdrive.PAGE_PACE_S,
    out_of_time: Callable[[], bool] = lambda: False,
    limit: int | None = None,
    cap: int | None = None,
) -> Listing:
    """Every file the items list, each once, or only those changed after
    `modified_after`. With `cap`, each query stops once more than `cap` files are in and
    they hold more than one stamp, and the listing records where it is whole to
    (`Listing.cut`), so a listing too long for one turn goes on from there: a query whose
    files past the cap share one stamp pages on until a later one comes, since no cut
    divides one stamp. A rate limit, a refused credential or a failed query raises;
    a single file or a shared drive that answers 404 is noted and the rest listed.
    The recursive folders are walked on every listing, together, so a new file in a new
    subfolder comes in with the next turn (files moved in keep their change time, so they
    come with the next full listing); once `out_of_time()`, no further walk level,
    folder listing or other item starts, and the listing records that it ran out, so
    the turn keeps its stamp and lists again. A `file` item is one metadata read on
    every listing, an incremental one too. `fields`: what is read of each file
    (`gdrive.LISTED_WITH_PERMISSIONS` adds its permissions). With `limit`, more unique
    files than it raises `gdrive.TooLarge`, and a query stopped at it leaves the listing
    not whole."""
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise ValueError("listing file bound refused")
    if cap is not None and (limit is not None or type(cap) is not int or cap <= 0):
        raise ValueError("listing cap refused")
    out = Listing(mime_types=include_mime_types(include), prefixes=include_media_prefixes(include))
    files: dict[str, dict[str, Any]] = {}

    bounded = functools.partial(_bounded, out=out, limit=limit, cap=cap)

    def add(found: list[dict[str, Any]], whole: bool = True) -> None:
        # A bounded query stops paging once its raw rows pass the bound, and a repeated
        # file can take them past it with unique files still under: then pages or
        # folders were left, and the listing is not whole.
        out.whole = out.whole and whole and (limit is None or len(found) <= limit)
        for f in found:
            files.setdefault(str(f.get("id") or ""), f)
            if limit is not None and len(files) > limit:
                raise gdrive.TooLarge("listing exceeds its file bound")

    roots = [i["id"] for i in items if i["type"] == "folder" and i.get("recursive")]
    if roots:
        await walk(token, roots, out, pace_s=pace_s, out_of_time=out_of_time)
    out.folders.update(i["id"] for i in items if i["type"] == "folder" and not i.get("recursive"))
    if out.ran_out or out_of_time():
        out.ran_out = True
        return out
    folders = sorted(out.folders)
    # Capped, the folders are listed a query at a time, each to its own cap.
    step = max(1, len(folders)) if cap is None else gdrive.MAX_PARENTS
    for start in range(0, len(folders), step):
        if start and out_of_time():
            out.ran_out = True
            return out
        chunk = folders if cap is None else folders[start : start + gdrive.MAX_PARENTS]
        found, whole = await bounded(
            functools.partial(
                gdrive.list_all,
                token,
                chunk,
                out.mime_types,
                prefixes=out.prefixes,
                modified_after=modified_after,
                fields=fields,
                pace_s=pace_s,
            )
        )
        add(found, whole)
    for n, item in enumerate(items):
        # A folder item was listed above; every other type asks the store.
        if item["type"] != "folder" and out_of_time():
            out.ran_out = True
            break
        if item["type"] == "shared_drive":
            out.drives.add(item["id"])
            try:
                found, whole = await bounded(
                    functools.partial(
                        gdrive.list_query,
                        token,
                        gdrive.drive_query(out.mime_types, out.prefixes),
                        drive_id=item["id"],
                        modified_after=modified_after,
                        fields=fields,
                        pace_s=pace_s,
                    )
                )
            except gdrive.NotFound:
                # A drive the account left lists nothing, which says nothing is absent.
                out.notes.append(f"item {n}: http_404")
                out.lost_item = True
                continue
            add(found, whole)
        elif item["type"] == "filter":
            # Add and update refuse a filter whose kinds share none with include.
            mime_types = include_mime_types(include, item.get("kinds"))
            prefixes = include_media_prefixes(include, item.get("kinds"))
            out.filters.append((item, mime_types, prefixes))
            found, whole = await bounded(
                functools.partial(
                    gdrive.list_query,
                    token,
                    gdrive.filter_query(item, mime_types, prefixes),
                    modified_after=modified_after,
                    fields=fields,
                    pace_s=pace_s,
                )
            )
            add(found, whole)
        elif item["type"] == "file":
            out.file_ids.add(item["id"])
            meta = await _file_item(token, n, item["id"], out, fields)
            if meta and not (
                modified_after and str(meta.get("modifiedTime") or "") <= modified_after
            ):
                add([meta])
    out.files = [f for k, f in files.items() if k]
    return out


async def _bounded(
    run: Callable[..., Awaitable[tuple[list[dict[str, Any]], bool]]],
    *,
    out: Listing,
    limit: int | None,
    cap: int | None,
) -> tuple[list[dict[str, Any]], bool]:
    """A `list_items` query, `run(...)`, to `limit`; or past `cap` until its files hold
    more than one stamp, a query cut there noted on `out`."""
    if cap is None:
        return await run(limit=limit)

    def cut(found: list[dict[str, Any]]) -> bool:
        # Oldest change first, so the first and last files differ once two stamps are in.
        return len(found) > cap and stamp(found[0]) != stamp(found[-1])

    found, whole = await run(until=cut)
    if cut(found):
        out.cut(found)
    return found, whole


def stamp(f: Mapping[str, Any]) -> str:
    """A listed file's change time, its `modifiedTime`; '' when it has none."""
    return str(f.get("modifiedTime") or "")


async def reach(
    token: Credential,
    items: list[dict[str, Any]],
    include: list[str],
    *,
    pace_s: float = gdrive.PAGE_PACE_S,
    out_of_time: Callable[[], bool] = lambda: False,
) -> Listing:
    """What the items reach (`Listing.reaches`), with no file listed, for a change list's
    changes: the recursive folders walked as `list_items` walks them, and the other folders,
    the shared drives, the single files and the filters recorded."""
    out = Listing(mime_types=include_mime_types(include), prefixes=include_media_prefixes(include))
    roots = [i["id"] for i in items if i["type"] == "folder" and i.get("recursive")]
    if roots:
        await walk(token, roots, out, pace_s=pace_s, out_of_time=out_of_time)
    for item in items:
        if item["type"] == "folder" and not item.get("recursive"):
            out.folders.add(item["id"])
        elif item["type"] == "shared_drive":
            out.drives.add(item["id"])
        elif item["type"] == "file":
            out.file_ids.add(item["id"])
        elif item["type"] == "filter":
            out.filters.append(
                (
                    item,
                    include_mime_types(include, item.get("kinds")),
                    include_media_prefixes(include, item.get("kinds")),
                )
            )
    return out


async def _file_item(
    token: Credential, n: int, file_id: str, out: Listing, fields: str
) -> dict[str, Any] | None:
    """The metadata of the `file` item `n`, or None with a note on `out` when it lists
    nothing (gone, trashed, or of a kind the source does not read)."""
    try:
        meta = await gdrive.file_meta(token, file_id, fields=fields)
    except gdrive.NotFound:
        out.notes.append(f"item {n}: http_404")
        return None
    if meta.get("trashed"):
        out.notes.append(f"item {n}: in the trash")
        return None
    if not reads_mime(str(meta.get("mimeType") or ""), out.mime_types, out.prefixes):
        out.notes.append(f"item {n}: {unread_file_note(str(meta.get('mimeType') or ''))}")
        return None
    return meta


__all__ = ["Listing", "drive_token", "list_items", "reach", "stamp", "walk"]
