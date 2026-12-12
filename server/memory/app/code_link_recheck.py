"""Follow a repository's code-memory links from the commit they were last checked at to
its indexed head: moves, renames, edits, removals, pending names and parse failures."""

from __future__ import annotations

import asyncio
import itertools
import math
from collections import defaultdict
from dataclasses import dataclass, replace
from functools import cache
from time import time_ns
from typing import Any

from server.code.app import memory_links as code
from server.code.domain.anchor import (
    Definition,
    Link,
    bare_name,
    local_name,
    locate,
    path_matches,
    recheck,
    resolve,
    unnumbered,
)
from server.code.domain.declaration import fingerprint_version
from server.code.domain.index.repos import derived_once, repo_for_namespace
from server.code.domain.successor import (
    Side,
    Successor,
    close_to,
    elsewhere,
    own_lines,
    retaken,
    successor,
)
from server.core import org_registry
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now
from server.core.ttl_cache import RECENT_USE_S, TtlCache
from server.memory.app import code_link_pass as link_pass
from server.memory.app import code_link_policy as policy
from server.memory.app import code_link_reads
from server.memory.app import code_link_rehash as rehash
from server.memory.app import code_links as links
from server.memory.app.code_link_reads import SERVED, memory_inputs
from server.memory.domain import fix_record
from server.memory.store import code_links as store
from server.memory.store.code_links import Former, LinkRow, PendingLink
from server.memory.store.key_write_lock import LeaseBusy
from server.settings import settings

# recheck_all passes so far: each starts one repository further on
_passes = itertools.count()


@dataclass(frozen=True)
class _Read:
    """A link as a recheck read it: the range it is followed over, its file at the head
    and what is there, and what the search in that file found."""

    row: LinkRow
    range: link_pass.Range | None
    before: Link
    now: str
    defs: list[Definition]
    renamed: Successor
    lost: bool  # not found in its file: what other files hold may be it


@dataclass
class Move:
    """A link's stored row and the link it becomes; None for a file link that is dropped
    (the memory has a finer link in that file)."""

    row: LinkRow
    link: Link | None


# a link not found keeps the commit it was last read at
_LOST_STATES = ("unresolved", "missing")


async def recheck_all(result: link_pass.PassResult) -> None:
    """Follow every code namespace's links from the head they were checked at to its
    indexed head, settle its pending names, then run the policy of every memory a change
    left due. A repository that fails is retried from the same head next pass, and so is
    one whose mirror is not on this host, which is no failure: the pass names it and why
    (`_no_mirror`). Nothing while the code registry has never been read: which
    repositories are configured is not known yet."""
    from server.code.domain.index.repos import registry_unread

    if registry_unread():
        return
    # a repository no longer configured keeps its links as last checked
    repositories = [(o, c) for o, c in await store.code_namespaces() if repo_for_namespace(o, c)]
    # each pass starts one repository further on: those last in line are not always last
    start = next(_passes) % max(1, len(repositories))
    repositories = repositories[start:] + repositories[:start]
    # an even share of the judgements left each; what one leaves goes to the next
    left = int(settings.memory_code_links_revise_per_pass)
    refused = await org_registry.work_refused()
    for i, (org, cns) in enumerate(repositories):
        rest = len(repositories) - i
        granted = (left + rest - 1) // rest
        budget = link_pass.Budget(judgements=granted)
        if not org_registry.takes_work(org, refused):
            continue  # its org is not active on this cell
        try:
            if await _no_mirror(org, cns, result):
                continue
            # sequential reads see a link another replica inserted under the lease
            with sequential_reads():
                async with link_pass.repository_locks.lease(link_pass.lock_name(org, cns)):
                    await _recheck_repository(org, cns, budget, result)
        except LeaseBusy:
            pass  # another pass is checking this repository
        except Exception as e:  # noqa: BLE001 — one repository's failure never stops the pass
            # its links stay at the head last checked
            result.failed(f"recheck {org}/{cns}: {e}", e, f"{cns}:recheck")
        left -= granted - budget.judgements


async def _no_mirror(org: str, cns: str, result: link_pass.PassResult) -> bool:
    """Whether this host has no mirror of the repository (`code.mirror_gap`): every step
    of its recheck reads the mirror, so none is run and no lease is taken. `result`
    names the repository and why; its links stay at the head last checked."""
    gap = await code.mirror_gap(org, cns)
    if gap:
        result.skip(f"recheck {org}/{cns}", gap)
    return bool(gap)


async def recheck_repository(org: str, cns: str) -> link_pass.PassResult | None:
    """Follow one configured repository's links to its indexed head now, for the caller
    that moved it: `recheck_all`'s work for that repository, with no judgement and no
    revised text, so a `revise` claim and a memory whose link followed a rename stay due
    for the link worker. None where that worker would recheck nothing: links are off,
    or no memory links to the repository. On a host without the repository's mirror
    nothing is rechecked, and the result names why. LeaseBusy while another pass checks
    it."""
    if not settings.memory_code_links_enabled or (org, cns) not in await store.code_namespaces():
        return None
    result = link_pass.PassResult()
    # the mirror check, each git read and file read asks for the entry, each moved link
    # for its trunk
    with derived_once():
        if await _no_mirror(org, cns, result):
            return result
        with sequential_reads():
            async with link_pass.repository_locks.lease(link_pass.lock_name(org, cns)):
                budget = link_pass.Budget(judgements=0, revises=False)
                await _recheck_repository(org, cns, budget, result)
    return result


async def _recheck_repository(
    org: str, cns: str, budget: link_pass.Budget, result: link_pass.PassResult
) -> None:
    """One repository's recheck, settled names and policies, under its lease."""
    files = link_pass.RepoReads(org, cns)
    head = await code.indexed_head(org, cns)
    checked = await code.checked_head(org, cns)
    await _recheck_pending(org, cns, head, files, result)
    await rehash.refingerprint(org, cns, files, result)
    await _retry_unparsed(org, cns, head, files, result)
    if head and head != checked:
        cut_at = (await _progress(org, cns).read()).get("head", "")
        if cut_at and cut_at != head and not await files.has(cut_at):
            # gone with a rewrite: what that pass already wrote is in no diff, so every
            # link is rechecked, as after a force-push
            await _progress(org, cns).clear()
            await code.set_checked_head(org, cns, "")  # a cut full recheck resumes as one
            checked = ""
        elif cut_at and cut_at != head:
            # a pass the deadline cut at another head finishes there first, so every
            # head is followed in turn and no move it made is left behind
            await _follow(org, cns, checked, cut_at, files, result)
            await code.set_checked_head(org, cns, cut_at)
            checked = cut_at
        await _follow(org, cns, checked, head, files, result)
        await code.set_checked_head(org, cns, head)
    if head:
        await _catch_up(org, cns, head, files, result)
    result.wide_ranges += files.wide_ranges
    await policy.apply_policies(org, cns, head, files, budget, result)


def _progress(org: str, cns: str) -> link_pass.Cursor[dict[str, str]]:
    """The cursor a repository's recheck records its head and last path done in."""
    return link_pass.Cursor(f"recheck/{org}/{cns}", {})


# paths rechecked between two writes: a pass the deadline cuts keeps what it did
_PATHS_PER_WRITE = 50


# days a lost link's name is looked for in other files
_LOST_SEARCHED_DAYS = 30


# files of namesakes a lost link is weighed against: past it, the answer is unsure; and
# files a range may change to be read whole for a definition renamed as it moved: past
# it, that one is looked for in the files that hold its lines, as many of them at most
_MAX_ELSEWHERE = 32


# versions of its file a lost link's code is looked for in: past it, likewise
_MAX_EDITS = 32


# (org, repository, start, path, name) -> (the commit that removed its code from its
# file, the last one it was in), the last 4,096 used
_anchors: TtlCache[tuple[str, ...], tuple[str, str]] = TtlCache(
    math.inf, name="memory.code_link_anchors", maxsize=4096, fresh_s=RECENT_USE_S
)


async def _follow(
    org: str,
    cns: str,
    checked: str,
    head: str,
    files: link_pass.RepoReads,
    result: link_pass.PassResult,
) -> None:
    """Recheck, path by path, the links `checked..head` may have changed (all of them
    without a range), writing every `_PATHS_PER_WRITE` paths and recording the last one
    done, so a cut pass resumes."""
    progress = _progress(org, cns)
    done = await progress.read()
    changed = await files.range(checked, head) if checked else None
    kept = changed.paths if changed is not None else None
    # old and new paths: a cut pass may have moved links to a new path already
    paths = None if kept is None else sorted(set(kept) | {p for p in kept.values() if p})
    if paths is None:
        rows = await store.in_code_namespace(org, cns)
    else:
        rows = await store.for_paths(org, [cns], paths)
    if kept is not None:
        rows += await _lost(org, cns, set(kept.values()) - {""})
        # made at a head the index reached first: this range need not show how their
        # files changed since
        made = [c for c in await code.commits_after(org, cns, checked, head) if c != head]
        if made:
            rows += await store.for_commits(org, [cns], made)
    unique = {(a["path"], a["qualified_name"], a["memory_id"]): a for a in rows}
    by_path: dict[str, list[LinkRow]] = defaultdict(list)
    for a in unique.values():
        if a["path"]:
            by_path[a["path"]].append(a)
    after = str(done.get("after", "")) if done.get("head") == head else ""
    paths = [p for p in sorted(by_path) if p > after]
    unparsed, failed = await _unparsed(org, cns), set[str]()
    for i in range(0, len(paths), _PATHS_PER_WRITE):
        part = paths[i : i + _PATHS_PER_WRITE]
        known = len(unparsed)
        moves = await _recheck_paths(
            org, cns, by_path, part, changed, head, files, unparsed, failed
        )
        await _write_moves(await _current_moves(org, moves), head)
        if changed is None:
            # no range (a rewind, a force-push): every link was checked at the head, so the
            # ones that did not move are covered at it, not left on a commit off its history
            moved = {id(m.row) for m in moves}
            skip = unparsed | failed
            await _write_covered(
                org,
                [a for p in part if p not in skip for a in by_path[p] if id(a) not in moved],
                head,
            )
        result.rechecked += len(moves)
        if len(unparsed) > known:  # owed before the cursor moves past them
            await _set_unparsed(org, cns, unparsed)
        await progress.write({"head": head, "after": part[-1]})
    await progress.clear()
    if failed:
        result.errors.append(f"recheck {org}/{cns}: did not parse: {', '.join(sorted(failed))}")


async def _recheck_paths(
    org: str,
    cns: str,
    by_path: dict[str, list[LinkRow]],
    paths: list[str],
    changed: link_pass.Range | None,
    head: str,
    files: link_pass.RepoReads,
    unparsed: set[str],
    failed: set[str],
) -> list[Move]:
    """The moves of the links on `paths`. A path whose own file does not parse keeps its
    links as they were and joins `unparsed`, to be retried; the file read joins `failed`.
    So does the path of a link the re-hash could not bring to these rules: no hash is
    compared with one made under other rules."""
    version = fingerprint_version()
    unparsed |= {p for p in paths for a in by_path[p] if a["fingerprint_version"] != version}
    ours = {p: [a for a in by_path[p] if a["fingerprint_version"] == version] for p in paths}
    rows = [a for p in paths for a in ours[p]]
    try:
        return await _recheck(org, cns, rows, changed, head, files)
    except code.ParseFailed:
        pass
    moves: list[Move] = []
    for p in paths:
        try:
            moves += await _recheck(org, cns, ours[p], changed, head, files)
        except code.ParseFailed as e:
            unparsed.add(p)
            failed.add(e.path)
    return moves


async def _retry_unparsed(
    org: str, cns: str, head: str, files: link_pass.RepoReads, result: link_pass.PassResult
) -> None:
    """Recheck the links on the paths a pass could not parse, each from the commit it was
    last checked at; a path that still does not parse is retried again next pass."""
    paths = await _unparsed(org, cns)
    if not paths or not head:
        return
    still, failed = await _recheck_rows(
        org, cns, head, files, result, await store.for_paths(org, [cns], sorted(paths))
    )
    if failed:
        result.errors.append(f"recheck {org}/{cns}: did not parse: {', '.join(sorted(failed))}")
    await _set_unparsed(org, cns, still)


async def _recheck_rows(
    org: str,
    cns: str,
    head: str,
    files: link_pass.RepoReads,
    result: link_pass.PassResult,
    links: list[LinkRow],
    *,
    cover: bool = False,
) -> tuple[set[str], set[str]]:
    """Recheck `links` at `head`, each from the commit it was last checked at; the paths
    that still do not parse, and those that failed this time. With `cover`, a link that
    did not move and whose file parsed is written covered."""
    by_commit: dict[str, list[LinkRow]] = defaultdict(list)
    for a in links:
        by_commit[a["checked_commit"]].append(a)
    still, failed = set[str](), set[str]()
    for commit, rows in by_commit.items():
        changed = await files.range(commit, head) if commit else None
        by_path: dict[str, list[LinkRow]] = defaultdict(list)
        for a in rows:
            by_path[a["path"]].append(a)
        paths_now = sorted(by_path)
        moves = await _recheck_paths(
            org, cns, by_path, paths_now, changed, head, files, still, failed
        )
        await _write_moves(await _current_moves(org, moves), head)
        if cover:
            moved = {id(m.row) for m in moves}
            await _write_covered(
                org,
                [a for a in rows if id(a) not in moved and a["path"] not in still | failed],
                head,
            )
        result.rechecked += len(moves)
    return still, failed


async def _write_covered(org: str, rows: list[LinkRow], head: str) -> None:
    """The links a pass found unchanged, written covered above the version read. A link the
    queue tombstoned, replaced or dropped since it was read stays as it is."""
    if not rows:
        return
    live = {
        (*store.key_of(a), a["version"])
        for a in await store.for_memories(org, sorted({a["memory_id"] for a in rows}))
    }
    await store.insert(
        [
            store.link_row(
                a,
                follows=a["version"],
                covered=1,
                checked_commit=_checked_at(a, a["state"], head),
                checked_at=naive_utc_now(),
            )
            for a in rows
            if (*store.key_of(a), a["version"]) in live
        ]
    )


async def _catch_up(
    org: str, cns: str, head: str, files: link_pass.RepoReads, result: link_pass.PassResult
) -> None:
    """Cover the links an older build inserted, which no lease ordered against a pass. A
    pass at an unchanged head follows nothing, so a link built at another commit would
    keep its state; guidance serves such a link only once it is covered. Each link not
    covered and not checked at `head` is rechecked from its own commit and written
    covered, a page of the batch size per pass in key order; a link whose file does not
    parse stays uncovered and is retried."""
    seen = link_pass.Cursor[dict[str, Any]](f"seen/{org}/{cns}", {})
    cursor = await seen.read()
    after = tuple(cursor["after"]) if cursor.get("after") else None
    links, nxt = await store.uncovered(
        org, cns, head, after=after, limit=int(settings.memory_code_links_batch)
    )
    still, failed = await _recheck_rows(org, cns, head, files, result, links, cover=True)
    await _set_unparsed(org, cns, await _unparsed(org, cns) | still)
    if failed:
        result.errors.append(f"recheck {org}/{cns}: did not parse: {', '.join(sorted(failed))}")
    if nxt:
        await seen.write({"after": list(nxt)})
    else:
        await seen.clear()


async def _unparsed(org: str, cns: str) -> set[str]:
    return set(await link_pass.Cursor[list[str]](f"unparsed/{org}/{cns}", []).read())


async def _set_unparsed(org: str, cns: str, paths: set[str]) -> None:
    await link_pass.Cursor[list[str]](f"unparsed/{org}/{cns}", []).write(sorted(paths))


async def _lost(org: str, cns: str, paths: set[str]) -> list[LinkRow]:
    """The links lost for at most `_LOST_SEARCHED_DAYS`: every unresolved one (a rival
    candidate may have gone anywhere), and the missing ones whose name the index places
    in one of `paths`. One lost longer is rechecked only when its own file changes."""
    lost = await store.lost(org, cns, days=_LOST_SEARCHED_DAYS)
    unresolved = [a for a in lost if a["state"] == "unresolved"]
    missing = [a for a in lost if a["state"] == "missing" and a["qualified_name"]]
    names = sorted({bare_name(a["qualified_name"]) for a in missing})
    if not names or not paths:
        return unresolved
    found = {d.name for d in await code.candidates(org, cns, names=names) if d.path in paths}
    return unresolved + [a for a in missing if bare_name(a["qualified_name"]) in found]


async def _recheck(
    org: str,
    cns: str,
    rows: list[LinkRow],
    changed: link_pass.Range | None,
    head: str,
    files: link_pass.RepoReads,
) -> list[Move]:
    """The moves of these links rechecked at `head`, each followed over `changed` or
    from its own commit."""
    found: list[_Read] = []
    lost: dict[str, str] = {}  # qualified name -> the path it was lost from
    for a in rows:
        checked, own = a["checked_commit"], changed
        if changed is not None and checked not in ("", changed.base):
            if not await files.is_ancestor(checked, changed.base):
                # checked after the range starts: followed from its own commit
                if await files.is_ancestor(head, checked):
                    continue  # checked at or after head: nothing to do
                own = await files.range(checked, head)
        before = link_pass.link_of(a)
        now = own.paths.get(before.path, before.path) if own else before.path
        here = await files.at(head, now) if now else None
        now, defs = (now, here.defs) if here is not None else ("", [])
        renamed, gone = Successor(None), False
        if before.qualified_name and locate(before, now, defs) is None:
            # a link already missing is not handed to a definition added since: only its
            # own name coming back, here or elsewhere, finds it again
            if defs and before.state != "missing":
                renamed = await _renamed(files, before, a, now, head)
            gone = renamed.definition is None
            if gone:
                lost[before.qualified_name] = before.read_path
        found.append(_Read(a, own, before, now, defs, renamed, gone))
    elsewhere = await _elsewhere(org, cns, lost)
    in_files = await links.file_links(org, cns, [(r.row, r.now) for r in found], head, files)
    moves: list[Move] = []
    for r, file in zip(found, in_files, strict=True):
        if file and file.replaced:
            # the file now defines what the memory names: the finer links replace it
            moves += [_anchored(r.row, d, head) for d in file.defined] or [Move(r.row, None)]
            continue
        renamed, far = r.renamed, []
        candidates: list[Definition] = []
        mirror_unsure = False
        if r.lost:
            # the index's namesakes, and the mirror's: the index may not hold the files a
            # commit past the ingest's per-commit cap changed, or still hold their old text
            mirror = await _in_mirror(files, r, head)
            # a mirror git cannot read, or a found definition it cannot fingerprint,
            # leaves the link unsure where the index's namesakes do not settle it
            mirror_unsure = mirror is None and r.before.state != "missing"
            both = [*elsewhere.get(r.before.qualified_name, []), *(mirror or [])]
            candidates = list({(d.path, d.qualified_name): d for d in both}.values())
        if candidates:
            new = await _namesakes(files, r.before, r.row, candidates, r.range, head)
            if new is None and r.before.state != "missing":
                renamed = Successor(None, uncertain=True)  # cannot tell: a live link is unsure
            far = new or []
        renamed = await _moved(files, r, renamed, far, mirror_unsure, head)
        after = recheck(
            r.before,
            path_now=r.now,
            here=r.defs,
            renamed=renamed.definition,
            renamed_exactly=renamed.exact,
            elsewhere=far,
            uncertain=renamed.uncertain or mirror_unsure,
            carried=renamed.carried,
            cited=file.cited if file else "",
            head=head,
        )
        if after != r.before:
            moves.append(Move(r.row, after))
    return moves


async def _moved(
    files: link_pass.RepoReads,
    r: _Read,
    renamed: Successor,
    far: list[Definition],
    mirror_unsure: bool,
    head: str,
) -> Successor:
    """What a link found under no name it had became where it may have moved; `renamed`
    as it is for any other link, and for one already missing: only its own name finds
    that one again. First with its tokens under another name, in any file or scope: the
    only one is it, whatever the searches of its own file and name left unsure, and
    several, or one another removed definition had too, leave it unsure: no edited
    definition outweighs its tokens. Then edited, unless the same-file search left it
    unsure for more than new definitions there that were each compared with it, none
    close: in another module under its name (`far`), or under another name. Not found
    there either, it is as unsure as any of the searches left it."""
    if (
        not r.lost
        or renamed.definition is not None
        or r.before.state == "missing"
        or locate(r.before, r.now, r.defs, elsewhere=far) is not None
    ):
        return renamed
    unsure, whole = renamed.uncertain, Successor(None)
    edits = not unsure or renamed.unmatched
    # its tokens alone, where the edited search does not look for them first: before a
    # namesake with an edit (`far`), and where the edited rules are withheld
    if not mirror_unsure and (far or not edits):
        whole = await _renamed_elsewhere(files, r, head, edited=False)
    if whole.definition is not None or whole.exact:
        return whole
    if edits:
        if far:
            renamed = await _moved_and_edited(files, r.before, r.row, far, head)
        if not mirror_unsure and renamed.definition is None:
            if not renamed.uncertain or renamed.unmatched:
                renamed = await _renamed_elsewhere(files, r, head, edited=True)
    if renamed.definition is not None:
        return renamed
    return replace(renamed, uncertain=unsure or whole.uncertain or renamed.uncertain)


async def _in_mirror(files: link_pass.RepoReads, r: _Read, head: str) -> list[Definition] | None:
    """The definitions of the lost link's name, inside their module, that the mirror holds
    at `head` in the files changed since `_searched_from`: what the index may not hold
    yet. It only adds to the index's namesakes; None when git cannot be read or a found
    definition cannot be fingerprinted: then a live link is unsure."""
    qn = r.before.qualified_name
    if r.before.state == "missing" and r.range is None:
        return []  # a full recheck of a link long gone: the index decides, as before
    base = _searched_from(r.before, r.row, r.range)
    limit = settings.memory_code_links_mirror_naming_files
    paths = await files.containing(base, head, unnumbered(bare_name(qn)), limit=limit)
    if paths is None:
        return None
    local, found = local_name(qn, r.before.read_path), []
    for path in paths:
        try:
            names = await files.names(head, path)
            # None only for a file missing at head, which `containing` never returns
            for name in names or ():
                if local_name(name, path) == local:
                    found += await files.defs(head, path, name)
        except code.ParseFailed:
            # its names were read, its fingerprints were not: the index holds the file's
            # definitions, so the mirror cannot tell, as on the index's path
            return None
    return found


async def _namesakes(
    files: link_pass.RepoReads,
    before: Link,
    a: LinkRow,
    candidates: list[Definition],
    changed: link_pass.Range | None,
    head: str,
) -> list[Definition] | None:
    """The namesakes in `candidates` (other files') that appeared after the lost link's
    code was last in its own file; None when that cannot be told (a file read does not
    parse), or when more than `_MAX_ELSEWHERE` files were touched since."""
    try:
        return await _new_namesakes(files, before, a, candidates, changed, head)
    except code.ParseFailed:
        return None


def _searched_from(before: Link, a: LinkRow, changed: link_pass.Range | None) -> str:
    """The commit a lost link's new place is looked for from: the range's start for a
    live link, the link's own check for one lost before."""
    live = changed is not None and before.state not in _LOST_STATES
    return changed.base if changed is not None and live else str(a["checked_commit"])


async def _new_namesakes(
    files: link_pass.RepoReads,
    before: Link,
    a: LinkRow,
    candidates: list[Definition],
    changed: link_pass.Range | None,
    head: str,
) -> list[Definition] | None:
    start = _searched_from(before, a, changed)
    local = local_name(before.qualified_name, before.read_path)
    anchor = await _last_in_place(files, before, start, head, local)
    touched = await files.touched(anchor, head) if anchor else None
    if anchor is None or touched is None:
        return None
    paths = {c.path for c in candidates if c.path in touched}
    if len(paths) > _MAX_ELSEWHERE:
        return None  # a name every test file defines, all of them edited: too many to weigh
    old_path = await files.renamed_from(anchor, head, sorted(paths)) if paths else {}
    if old_path is None:
        return None
    new = []
    for c in candidates:
        if c.path not in paths:
            continue
        origin = old_path.get(c.path, c.path)
        if origin != before.read_path and await _defines(files, anchor, origin, local):
            continue  # the name was there: another definition
        new += await files.defs(head, c.path, c.qualified_name)  # new, or its own file moved
    return new


async def _last_in_place(
    files: link_pass.RepoReads, before: Link, start: str, head: str, local: str
) -> str | None:
    """The last commit after `start` whose version of the link's file (followed through
    renames) still defines `local`: `head` when it still does; None when the history
    cannot tell."""
    key = (files.org, files.cns, start, before.read_path, local)
    if (known := _anchors.get(key)) is not None and await files.is_ancestor(known[0], head):
        return known[1]  # the commit that removed it is still in this history
    path, since = before.read_path, start
    while True:
        edits = await files.edits_of(since, head, path, local)
        if edits is None or len(edits) > _MAX_EDITS:
            return None  # too many versions to read: unsure
        for commit, parent in edits:
            if await _defines(files, commit, path, local):
                continue
            renamed = await files.range(parent, commit)
            moved_to = renamed.paths.get(path, "") if renamed else ""
            if moved_to and moved_to != path and await _defines(files, commit, moved_to, local):
                path, since = moved_to, commit  # the file renamed with it: follow it there
                break
            if not await _defines(files, parent, path, local):
                return None  # it went at a commit the filter missed: unsure
            _anchors.put(key, (commit, parent))
            return parent
        else:
            # no commit read lost it: it is there, or it went in a way the filter missed
            return head if await _defines(files, head, path, local) else None


async def _defines(files: link_pass.RepoReads, commit: str, path: str, local: str) -> bool:
    """`path` at `commit` defines a name that is `local` inside its module."""
    names = await files.names(commit, path)
    return names is not None and any(local_name(qn, path) == local for qn in names)


async def _moved_and_edited(
    files: link_pass.RepoReads, before: Link, a: LinkRow, new: list[Definition], head: str
) -> Successor:
    """The one definition with its name in another module among `new` (namesakes new
    since the link was in place), edited as it moved: followed as changed when its text
    is close to the old, else (with several) unsure."""
    local = local_name(before.qualified_name, before.read_path)
    namesakes = list(
        {d.path: d for d in new if local_name(d.qualified_name, d.path) == local}.values()
    )
    if len(namesakes) != 1:
        return Successor(None, uncertain=bool(namesakes))
    (d,) = namesakes
    checked = a["checked_commit"]
    key = ("elsewhere", checked, before.read_path, before.qualified_name, head, d.path)
    if (known := files.successors.get(key)) is not None:
        return known
    try:
        old, here = await files.at(checked, before.read_path), await files.at(head, d.path)
    except code.ParseFailed:
        return Successor(None, uncertain=True)
    was = [x for x in old.defs if x.qualified_name == before.qualified_name] if old else []
    if old is None or here is None or not was:
        return Successor(None, uncertain=True)
    then, now = Side(before.read_path, old.defs, old.lines), Side(d.path, here.defs, here.lines)
    close = await asyncio.to_thread(close_to, was[0], d, then, now)
    files.successors[key] = Successor(d) if close else Successor(None, uncertain=True)
    return files.successors[key]


async def _renamed_elsewhere(
    files: link_pass.RepoReads, r: _Read, head: str, *, edited: bool
) -> Successor:
    """What the lost link's definition became in another file or scope
    (`successor.elsewhere`), among the definitions new since `_searched_from` in the
    files changed since: the one with its tokens, also under a name its file had for
    another text (`successor.retaken`), or with `edited` one with a close text. A range
    of more than `_MAX_ELSEWHERE` files is read only where a line of the definition is
    held, in as many files at most. No successor when the range brought no definition
    in or cannot be read, or the link's last-read text cannot. A
    link already unresolved is unsure over a range not read whole, unless that read
    names its successor: its range starts at its own commit and only grows, and the
    candidates that left it unresolved may still be there, in a file that holds none of
    its lines as written."""
    checked, path = r.row["checked_commit"], r.before.read_path
    base = _searched_from(r.before, r.row, r.range)
    how = "edited" if edited else "whole"
    key = ("renamed", how, checked, path, r.before.qualified_name, base, head)
    if (known := files.successors.get(key)) is not None:
        return known
    turnover = await files.turnover(base, head, limit=_MAX_ELSEWHERE)
    try:
        old = await files.at(checked, path) if checked and await files.has(checked) else None
    except code.ParseFailed:
        old = None
    was = [d for d in old.defs if d.qualified_name == r.before.qualified_name] if old else []
    then = Side(path, old.defs, old.lines) if old else None
    # what a range not read whole leaves of a link already unresolved
    unread = Successor(None, uncertain=r.before.state == "unresolved")
    narrowed = turnover is None
    if narrowed and then is not None and was:
        # too wide to read whole: where its lines are
        turnover = await files.turnover_holding(
            base, head, own_lines(was[0], then), path, limit=_MAX_ELSEWHERE
        )
    if turnover is None:
        return unread
    if then is None or not was:
        return Successor(None)
    replaced = await files.replaced(base, head, retaken(was[0], then, turnover.kept))
    if not replaced and not any(side.defs for side in turnover.new):
        return unread if narrowed else Successor(None)
    # comparing texts is CPU work: off the loop, once per definition and pass
    found = await asyncio.to_thread(
        elsewhere,
        was[0],
        then,
        turnover.new,
        turnover.gone,
        turnover.kept,
        edited=edited,
        replaced=replaced,
    )
    if narrowed and found.definition is None and unread.uncertain:
        found = replace(found, uncertain=True)
    files.successors[key] = found
    return found


async def _renamed(
    files: link_pass.RepoReads, before: Link, a: LinkRow, now: str, head: str
) -> Successor:
    """What the linked definition became at `head` in `now` when its name is gone there
    (`successor.successor`): read against the file as the link was last checked."""
    checked = a["checked_commit"]
    key = ("here", checked, before.read_path, before.qualified_name, head, now)
    if (known := files.successors.get(key)) is not None:
        return known
    if checked and not await files.has(checked):
        return Successor(None, uncertain=True)  # its last-read code went with a rewrite
    old = await files.at(checked, before.read_path)
    here = await files.at(head, now) if now else None
    was = [d for d in old.defs if d.qualified_name == before.qualified_name] if old else []
    if old is None or here is None or not was:
        return Successor(None)
    # comparing texts is CPU work: off the loop, once per definition and pass
    then, at_head = Side(before.read_path, old.defs, old.lines), Side(now, here.defs, here.lines)
    found = await asyncio.to_thread(successor, was[0], then, at_head)
    files.successors[key] = found
    return found


async def _elsewhere(org: str, cns: str, lost: dict[str, str]) -> dict[str, list[Definition]]:
    """qualified name -> the index's definitions that may be it in another file: the
    same qualified name, or the same name inside its module (moved into another
    module)."""
    out: dict[str, list[Definition]] = defaultdict(list)
    if not lost:
        return out
    by_local: dict[str, list[str]] = defaultdict(list)
    for qn, path in lost.items():
        by_local[local_name(qn, path)].append(qn)
    found = await code.candidates(org, cns, qualified_names=list(lost))
    found += await code.candidates(org, cns, names=sorted({bare_name(qn) for qn in lost}))
    for c in {(c.path, c.qualified_name): c for c in found}.values():
        same = [c.qualified_name] if c.qualified_name in lost else []
        for qn in dict.fromkeys(same + by_local.get(local_name(c.qualified_name, c.path), [])):
            out[qn].append(c)
    return out


async def _recheck_pending(
    org: str, cns: str, head: str, files: link_pass.RepoReads, result: link_pass.PassResult
) -> None:
    cursor = link_pass.Cursor[dict[str, Any]](f"{link_pass.lock_name(org, cns)}/pending", {})
    state = await cursor.read()
    stored_after = state.get("after")
    after = (int(stored_after[0]), str(stored_after[1])) if stored_after else None
    before = int(state.get("before") or time_ns())
    rows, nxt = await store.pending(
        org,
        cns,
        days=int(settings.memory_code_links_pending_days),
        after=after,
        before=before,
        limit=int(settings.memory_code_links_batch),
    )
    moves = await _resolve_pending(org, cns, head, files, result, rows)
    moves = await _current_moves(org, moves)  # a drop beside a stale move must not outlive it
    moves += await _file_links_beside(org, cns, moves)
    await _write_moves(moves, head)
    result.rechecked += len(moves)
    if nxt != after:
        await cursor.write({"before": before, "after": list(nxt)} if nxt else {})


async def _file_links_beside(org: str, cns: str, moves: list[Move]) -> list[Move]:
    """The drops of the file links beside the definitions `moves` link: a memory's link
    to a file goes once it has one to a definition in that file."""
    at = {(m.row["memory_id"], m.link.path) for m in moves if m.link and m.link.qualified_name}
    if not at:
        return []
    rows = await store.for_memories(org, sorted({mid for mid, _ in at}))
    return [
        Move(a, None)
        for a in rows
        if a["code_namespace"] == cns
        and not a["qualified_name"]
        and (a["memory_id"], a["path"]) in at
    ]


def _pending_definitions(
    rows: list[PendingLink], defs: list[Definition], named: dict[str, list[str]]
) -> list[Definition | None]:
    by_name: dict[str, list[Definition]] = defaultdict(list)
    for definition in defs:
        by_name[definition.name].append(definition)

    @cache
    def choose(mention: str, files: tuple[str, ...]) -> Definition | None:
        return resolve(mention, by_name.get(bare_name(mention), []), files)

    return [choose(row["qualified_name"], tuple(named.get(row["memory_id"]) or ())) for row in rows]


async def _resolve_pending(
    org: str,
    cns: str,
    head: str,
    files: link_pass.RepoReads,
    result: link_pass.PassResult,
    rows: list[PendingLink],
) -> list[Move]:
    """Drop expired names and what waits for a raw tool observation, and resolve the
    rest whose definitions exist at the head. A name a fix record holds back
    (`fix_record.waiting_names`) resolves only once the head shows the record's change
    (`_shown`), and all of the record's names are settled then: a held-back name that
    names no one definition is dropped, as it is never linked for any other memory."""
    waiting: list[PendingLink] = []
    dropped: list[PendingLink] = []
    for r in rows:
        (dropped if r["expired"] or link_pass.is_observation(r) else waiting).append(r)
    await store.insert(store.tombstones(dropped))
    rows = waiting
    if not head or not rows:
        return []
    awaiting = [r for r in rows if r["qualified_name"] == links.AWAITING_INDEX]
    if awaiting:
        await _relink(org, cns, awaiting, files, result)

    names = [r for r in rows if r["qualified_name"] != links.AWAITING_INDEX]
    if not names:
        return []
    wanted = sorted({bare_name(r["qualified_name"]) for r in names})
    defs = await code.candidates(org, cns, names=wanted)
    # the files each memory names pick between namesakes, as when it was first linked
    heads = {
        h["mid"]: h for h in await store.memory_heads(org, sorted({r["memory_id"] for r in names}))
    }
    named = {mid: [str(f) for f in h.get("files") or []] for mid, h in heads.items()}
    held = {
        mid: fix_record.waiting_names(h.get("tags") or [], link_pass.text_of(h["value"]))
        for mid, h in heads.items()
    }
    # A common name can have thousands of definitions. Keep the pure matching
    # work off the event loop so lease renewal can run even during a large page.
    targets = await asyncio.to_thread(_pending_definitions, names, defs, named)
    read: list[tuple[PendingLink, Definition | None, bool]] = []
    for r, target in zip(names, targets, strict=True):
        try:
            here = await links.at_head(files, head, target) if target is not None else None
        except code.ParseFailed:
            continue  # Keep the row pending for the next scan.
        read.append((r, here, target is None))
    back = [(r, here) for r, here, _ in read if r["qualified_name"] in held.get(r["memory_id"], ())]
    before, now = await _shown(org, cns, head, files, back, heads, held)
    moves = []
    unnamed: list[PendingLink] = []
    for r, here, no_target in read:
        held_back = r["qualified_name"] in held.get(r["memory_id"], ())
        if held_back and r["memory_id"] not in before | now:
            continue  # trunk still has the code from before the record's change
        if here is not None:
            moves.append(_anchored(r, here, head))
        elif held_back and no_target and not _qualified(r["qualified_name"]):
            unnamed.append(r)
    await store.insert(store.tombstones(unnamed))
    return moves + await _clause_files(org, cns, head, files, [heads[m] for m in now], moves)


def _qualified(name: str) -> bool:
    """A name that says where it is defined: one trunk does not define yet waits."""
    return "::" in name or "." in name


async def _shown(
    org: str,
    cns: str,
    head: str,
    files: link_pass.RepoReads,
    back: list[tuple[PendingLink, Definition | None]],
    heads: dict[str, dict[str, Any]],
    held: dict[str, frozenset[str]],
) -> tuple[set[str], set[str]]:
    """The fix records, among those of the held-back names `back` (each with its
    definition at the head), whose change trunk has shown: (before this pass, at this
    head). Before: one of the record's names is linked already (`links.change_shown`).
    At this head: the text of one of its names is not the one it was first read against
    (`_as_first_read`), or the head holds the commit the record names
    (`links.holds_change`). The change is one event for the record: a name of it whose
    own text did not change, or that the session's commit did not touch, is linked at
    the same head, never at a later unrelated edit."""
    ids = sorted({r["memory_id"] for r, _ in back})
    existing: dict[str, list[LinkRow]] = defaultdict(list)
    for a in await store.for_memories(org, ids):
        if a["code_namespace"] == cns:
            existing[a["memory_id"]].append(a)
    before = {mid for mid in ids if links.change_shown(held[mid], existing[mid])}
    now: set[str] = set()
    for r, here in back:
        mid = r["memory_id"]
        if mid in before or mid in now or here is None:
            continue
        try:
            if not await _as_first_read(files, r, here):
                now.add(mid)
        except code.ParseFailed:
            continue  # the text it was first read against is not read: it waits on
    for mid in ids:
        if mid not in before | now and await links.holds_change(org, cns, head, heads[mid]):
            now.add(mid)
    return before, now


async def _clause_files(
    org: str,
    cns: str,
    head: str,
    files: link_pass.RepoReads,
    memories: list[dict[str, Any]],
    moves: list[Move],
) -> list[Move]:
    """The file links of the fix records whose change the head now shows (`memories`),
    anchored at the head: a link to a file was made when its record was first read, at
    the file's text from before the change, and the record states the file after it.
    Not a file `moves` links a definition in: that link is dropped for the finer one
    (`_file_links_beside`). Nor a link anchored at a commit that holds the commit its
    record names: it was read after the change already, and a record none of whose
    names is linked is shown by its commit at every later head."""
    if not memories:
        return []
    by_id = {m["mid"]: m for m in memories}
    finer = {(m.row["memory_id"], m.link.path) for m in moves if m.link}
    cited = await links.cited(org, sorted(by_id))
    out: list[Move] = []
    for a in await store.for_memories(org, sorted(by_id)):
        if a["code_namespace"] != cns or a["qualified_name"] or not a["path"]:
            continue
        if (a["memory_id"], a["path"]) in finer or a["anchored_commit"] == head:
            continue
        memory = by_id[a["memory_id"]]
        clause = fix_record.waiting_files(
            memory.get("tags") or [], link_pass.text_of(memory["value"])
        )
        if clause and not any(path_matches(a["path"], f) for f in clause):
            continue  # a file the cause names: it is stated as the session found it
        if await links.holds_change(org, cns, a["anchored_commit"], memory):
            continue
        try:
            here = await links.at_head(
                files, head, Definition(a["path"], "", ""), cited.get(a["memory_id"], [])
            )
        except code.ParseFailed:
            continue
        if here is not None:
            out.append(_anchored(a, here, head))
    return out


async def _as_first_read(files: link_pass.RepoReads, r: PendingLink, here: Definition) -> bool:
    """Whether `here` has the text it had at the head the waiting name `r` was made
    at: the change its fix record reports is not on trunk yet. Not when that head went
    with a rewrite: the name is then linked like any other."""
    made_at = r["anchored_commit"]
    if not made_at or not await files.has(made_at):
        return False
    was = await files.defs(made_at, here.path, here.qualified_name)
    return bool(was) and was[0].body_hash == here.body_hash


def _anchored(r: LinkRow, here: Definition, head: str) -> Move:
    """The move that links `r` (a pending name, or a file link) to `here`, a definition
    the head has: anchored where it is now."""
    anchored: LinkRow = {
        **r,
        "anchored_commit": head,
        "anchored_path": here.path,
        "anchored_hash": here.body_hash,
        "anchored_name": here.qualified_name,
        "baseline_commit": "",  # the baseline is the new anchor
        "fingerprint_version": fingerprint_version(),  # hashed just now
    }
    link = Link(
        path=here.path,
        qualified_name=here.qualified_name,
        body_hash=here.body_hash,
        start_line=here.start_line,
        end_line=here.end_line,
        checked_hash=here.body_hash,
    )
    return Move(anchored, link)


async def _relink(
    org: str,
    cns: str,
    markers: list[PendingLink],
    files: link_pass.RepoReads,
    result: link_pass.PassResult,
) -> None:
    """Link the memories waiting behind a `*` marker (written before the repository's
    first index, or while it could not be read), dropping the links of their earlier
    values; their markers go in the same insert. Every row follows its marker's version:
    a relink the queue wrote since the marker was read is newer and stays."""
    ids = [m["memory_id"] for m in markers]
    memories = await store.memory_heads(org, ids)
    served = [m for m in memories if m["status"] in SERVED and m.get("tombstoned_at") is None]
    for m in served:
        m["inputs"] = memory_inputs(m, cns)
    existing: dict[str, list[LinkRow]] = defaultdict(list)
    for a in await store.for_memories(org, ids):
        if a["code_namespace"] == cns and a["qualified_name"] != links.AWAITING_INDEX:
            existing[a["memory_id"]].append(a)
    rows, gone, unparsed = (
        await links.link_each(org, cns, served, existing, files) if served else ([], [], [])
    )
    waiting = {m["mid"] for m, _ in unparsed}  # their markers stay
    read = {m["memory_id"]: m["version"] for m in markers}
    for r in rows:
        r["version"] = read[r["memory_id"]] + 1
    done: list[LinkRow] = [m for m in markers if m["memory_id"] not in waiting]
    await store.insert(store.tombstones(done + gone) + rows)
    result.linked += len(rows)
    result.unlinked += len(gone)


async def _current_moves(org: str, moves: list[Move]) -> list[Move]:
    """The moves of links made from their memory as it is now, still served: a link the
    queue replaced or dropped since the recheck read it is not moved back in."""
    if not moves:
        return []
    heads = await store.memory_heads(org, [m.row["memory_id"] for m in moves])
    # A path can hold many links. Keep repository resolution off the lease's event loop.
    return await asyncio.to_thread(_moves_for_current_heads, org, moves, heads)


def _moves_for_current_heads(
    org: str, moves: list[Move], heads: list[dict[str, Any]]
) -> list[Move]:
    expected = {
        head["mid"]: code_link_reads.inputs_now(org, head)
        for head in heads
        if head["tombstoned_at"] is None and head["status"] in SERVED
    }
    return [m for m in moves if m.row["inputs_hash"] == expected.get(m.row["memory_id"])]


# the earlier identities a link keeps: a branch may still have any of them
_FORMER = 16


def _former(a: LinkRow, moved_from: bool) -> dict[str, list[Former]]:
    """The identities `a` had before, oldest first, with the one it leaves when it moves."""
    former = list(a["former"])
    if moved_from:
        commit, path, name = rehash.baseline_source(a)
        former.append(
            Former(
                path=a["path"],
                name=a["qualified_name"],
                hash=a["body_hash"],
                baseline_commit=commit,
                baseline_path=path,
                baseline_name=name,
            )
        )
    return {"former": former[-_FORMER:]}


def _baseline_moved(a: LinkRow, link: Link, head: str) -> dict[str, str]:
    """Where the moved link's baseline text is now: the renamed text at `head` when the
    move rebased the baseline onto it, else where it was."""
    if link.body_hash == a["body_hash"] or link.body_hash != link.checked_hash:
        return {}
    return {
        "baseline_commit": head,
        "baseline_path": link.path,
        "baseline_name": link.qualified_name,
    }


async def _write_moves(moves: list[Move], head: str) -> None:
    """One new version per moved link, above the one read (a newer write stays); a link
    whose key changed is replaced in the same insert."""
    rows: list[LinkRow] = []
    gone: dict[tuple[str, ...], LinkRow] = {}  # once each: a file link may become several
    revised = await policy.revised_namespaces([m.row for m in moves])
    for m in moves:
        a, link = m.row, m.link
        was = (a["path"], a["qualified_name"])
        relinked = link is None or (link.path, link.qualified_name) != was
        if relinked:
            gone[(a["namespace"], a["memory_id"], *was)] = a
        if link is None:
            continue
        # a file link leaves no former identity: a read matches one by its name
        moved_from = relinked and bool(a["path"]) and bool(a["qualified_name"])
        # a correction holds only for a changed method its class did not carry: the
        # method's text cannot show what changed around it
        corrected = link.state == "changed" and not link.carried
        rows.append(
            store.link_row(
                a,
                follows=a["version"],
                path=link.path,
                qualified_name=link.qualified_name,
                body_hash=link.body_hash,
                checked_hash=link.checked_hash,
                state=link.state,
                changed_since=link.changed_since,
                start_line=link.start_line,
                end_line=link.end_line,
                carried=int(link.carried),
                # code not found: keep the commit it was last read at, so a later pass
                # (or a re-hash) still has the text the link was checked against
                checked_commit=_checked_at(a, link.state, head),
                covered=1,
                checked_path=link.checked_path,
                checked_at=naive_utc_now(),
                **_former(a, moved_from),
                **_baseline_moved(a, link, head),
                suggestion=a["suggestion"] if corrected else "",
                judged_hash=a["judged_hash"] if corrected else "",
                # due for the judge (never a file link: `revise` judges definitions), or
                # for its memory's text to be brought up to where the link now is: a
                # `moved` link, and a definition's that lands elsewhere with its text
                # changed, which stays due until a pass that revises has read it
                policy_due=int(
                    link.state == "moved"
                    or (
                        link.state == "changed"
                        and bool(link.qualified_name)
                        and (
                            relinked
                            or bool(a["policy_due"])
                            or ((a["org"], a["namespace"]) in revised and _edited(a, link))
                        )
                    )
                ),
            )
        )
    await store.insert(store.tombstones(list(gone.values())) + rows)


def _checked_at(a: LinkRow, state: str, head: str) -> str:
    """The commit a link now in `state` is checked at: one not found keeps the commit it
    was last read at."""
    return a["checked_commit"] if state in _LOST_STATES and a["checked_commit"] else head


def _edited(a: LinkRow, link: Link) -> bool:
    """The link reads changed for an edit not yet judged: newly, or edited again. A move
    or a shift of its lines is no edit."""
    return a["state"] != "changed" or a["checked_hash"] != link.checked_hash
