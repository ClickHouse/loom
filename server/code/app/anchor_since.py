"""Which commit of a range changed or removed the code a link names: what `changed_since`
says, where a pass covers several commits. History is the first-parent log, so a merged
change is its merge's."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass

from server.code.app import memory_links as code
from server.code.app.anchor_reads import RepoReads
from server.code.app.index.gitrepo import CommitRef, GitError
from server.code.domain.anchor import local_name
from server.code.domain.anchor_rows import FollowRow, Move
from server.code.domain.successor import Side, successor
from server.core.ttl_cache import ENTRY_LIFE_MAX_S, TtlCache

# not a setting: versions one change is looked for in, one fewer than the commits
# `gitrepo.path_commits` keeps of a path, so a longer history is seen to be longer
_MAX_VERSIONS = 32
# not a setting: names a file is followed through over one range, to end the walk
_MAX_NAMES = 8


@dataclass(frozen=True, slots=True)
class Asked:
    """Code last read at `base` whose text at a later head is another, or gone."""

    paths: tuple[str, ...]  # the names its file had over the range (`file_names`)
    base: str
    # whether the known text is there at a commit; None when a version does not parse
    holds: Callable[[str], Awaitable[bool | None]]


@dataclass(frozen=True, slots=True)
class Found:
    commit: str
    parent: str  # the version before it, '' when unknown
    path: str = ""  # a removed definition's file at `parent`


async def change_commits(files: RepoReads, asked: Sequence[Asked], head: str) -> list[Found]:
    """For each of `asked`, the commit of `base..head` its code left the known text at for
    good: the only one that changed its files, else the oldest after the newest version
    that held the text. The newest commit when a version does not parse or there are more
    than a walk may read; `head` when the history cannot be read."""
    refs = await _commits(files, ((a.base, p) for a in asked for p in a.paths), head)
    return [await _left_at(files, a, refs.get(a.base, {}), head) for a in asked]


async def _left_at(
    files: RepoReads, a: Asked, refs: dict[str, list[CommitRef]], head: str
) -> Found:
    unique = {ref.sha: ref for p in a.paths for ref in refs.get(p, ())}
    mine = sorted(unique.values(), key=lambda ref: ref.rank)
    if not mine:
        return Found(head, "")
    if len(mine) == 1:
        return Found(mine[0].sha, a.base)
    if len(mine) > min(_MAX_VERSIONS, files.versions_left):
        files.since_capped += 1
        return Found(mine[0].sha, "")
    files.since_walks += 1
    left = mine[0].sha
    for ref in mine:
        files.versions_left -= 1
        try:
            held = await a.holds(ref.sha)
        except GitError:
            return Found(head, "")
        if held is None:
            return Found(mine[0].sha, "")
        if held:
            return Found(left, ref.sha)
        left = ref.sha
    return Found(left, a.base)


async def _commits(
    files: RepoReads, wanted: Iterable[tuple[str, str]], head: str
) -> dict[str, dict[str, list[CommitRef]]]:
    """base -> path -> the commits of `base..head` that changed it, for the (base, path)s
    `wanted`, each base's in one read; a base outside `head`'s history is absent."""
    paths: dict[str, set[str]] = defaultdict(set)
    for base, path in wanted:
        paths[base].add(path)
    return {
        base: await files.path_commits(base, head, sorted(some))
        for base, some in paths.items()
        if base and await files.is_ancestor(base, head)
    }


async def file_names(
    files: RepoReads, ends: Sequence[tuple[str, str, str]], head: str
) -> list[tuple[str, ...]]:
    """For each (base, a file's path there, its path at `head` or '') the names the file
    had over `base..head`, oldest first."""
    refs = await _commits(files, ((base, old) for base, old, now in ends if now != old), head)
    return [
        await _names(files, base, old, now, head) if now != old and base in refs else (old,)
        for base, old, now in ends
    ]


async def _names(files: RepoReads, base: str, old: str, now: str, head: str) -> tuple[str, ...]:
    """The newest commit on a name took it away, and says what the file became."""
    names = [old]
    while names[-1] != now and len(names) < _MAX_NAMES:
        path = names[-1]
        newest = (await files.path_commits(base, head, [path])).get(path)
        renamed = await files.range(newest[0].parent, newest[0].sha) if newest else None
        became = renamed.paths.get(path, "") if renamed else ""
        if not became or became in names:
            break
        names.append(became)
    return tuple(names if now in ("", names[-1]) else [*names, now])


# (org, repository, last commit it was in, its path there, name, the commit that removed
# it) -> whether that commit removed it plainly, the last 4,096 used. A key names a
# definition, so it lives no longer than the server caches' erasure bound.
_plain: TtlCache[tuple[str, ...], bool] = TtlCache(
    ENTRY_LIFE_MAX_S, name="memory.code_link_removals", maxsize=4096
)


async def side(files: RepoReads, commit: str, path: str) -> Side | None:
    """The file `path` at `commit`; None when it is not there."""
    file = await files.at(commit, path) if path else None
    return Side(path, file.defs, file.lines) if file is not None else None


async def removed_plainly(files: RepoReads, local: str, at: Found) -> bool:
    """The commit that removed the definition `local` (its name inside its module) left
    nothing in its file that is or could be its new form. False when that cannot be told."""
    if not at.commit or not at.parent:
        return False
    key = (files.org, files.cns, at.parent, at.path, local, at.commit)
    if (known := _plain.get(key)) is not None:
        return known
    changed = await files.range(at.parent, at.commit)
    if changed is None:
        return False
    try:
        before = await side(files, at.parent, at.path)
        # the commit may have renamed the file too: its new form is looked for there
        now = await side(files, at.commit, changed.paths.get(at.path, at.path))
    except (code.ParseFailed, GitError):
        return False
    was = (
        [d for d in before.defs if local_name(d.qualified_name, d.path) == local] if before else []
    )
    if before is None or not was:
        return False
    # comparing texts is CPU work: off the loop
    found = await asyncio.to_thread(successor, was[0], before, now or Side(at.path, [], []))
    _plain.put(key, plain := found.definition is None and not found.uncertain)
    return plain


async def told_commits[R: FollowRow](
    files: RepoReads, moves: Sequence[Move[R]], head: str
) -> list[CommitRef | None]:
    """The commit a reader of each move is told of: the one that put its code in the state
    it enters, else (a move, a return, a further edit) the newest since its last check
    that changed its file, under its new path or its old one. None when git cannot tell."""
    paths: dict[str, set[str]] = defaultdict(set)
    ends = []
    for m in moves:
        now, was = m.link.path if m.link else "", m.row["checked_path"] or m.row["path"]
        ends.append((now, was))
        paths[m.row["checked_commit"]] |= {now, was} - {""}
    refs = {b: await files.path_commits(b, head, sorted(some)) for b, some in paths.items()}
    out = []
    for m, (now, was) in zip(moves, ends, strict=True):
        known = refs[m.row["checked_commit"]]
        here, there = known.get(now, []), known.get(was, [])
        entered = m.link.changed_since if m.link and m.link.state != m.row["state"] else ""
        ref = next((c for c in (*here, *there) if c.sha == entered), None)
        if ref is None and entered not in ("", head):
            ref = CommitRef(entered, author="", time=0)  # it changed neither path: a name between
        out.append(ref or next(iter(here or there), None))
    return out
