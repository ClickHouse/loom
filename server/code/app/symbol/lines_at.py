"""`at_commit` on code.edit_context: the `path:line` and `path:symbol` names a caller read
at an older commit, such as a merged pull request's merge commit, as names at the indexed
head.

A file renamed since is read at its new path. A line moves by the lines the changes above
it added and removed. A line the head rewrote lands in what replaced it, and one it
removed on the line kept before the removal; both are flagged `line_changed_since_at`. One
`git diff --name-status` of the range places the files, and one `-U0` diff of each named
file that changed places its lines. A name of a file the head no longer holds resolves
nothing. A name of a file the commit does not hold at that path (one batch read at the
commit) is refused (422): with `at_commit` a name gives the file's full repository
path."""

from __future__ import annotations

import asyncio
from typing import Any

from server.code.api.models_symbol import EDIT_CONTEXT_MAX_NAMES
from server.code.app import at_commit
from server.code.app.index import gitrepo
from server.code.app.spans import code_span
from server.code.app.symbol.resolve import _parse_file_symbol, _parse_location
from server.code.domain.lines_since import Hunk, hunks, placed
from server.core.errors import ValidationError

_OP = "code.edit_context"
# deleted, or its type changed (a file became a submodule, or a regular file a symlink
# or back): no two texts to place lines between
_GONE = ("D", "T")
# The hunks of one file's diff read to place its lines; a cut list cannot place them.
# not a setting: a bound on one git read, not a tunable
_FILE_HUNKS = 100_000


def _path_of(name: str) -> tuple[str, str, int] | None:
    """(path, the symbol, the line) of a `path:symbol` (line 0) or a `path:line` (symbol
    '')."""
    loc = _parse_location(name)
    if loc:
        return loc[0], "", loc[1]
    file_symbol = _parse_file_symbol(name)
    return (*file_symbol, 0) if file_symbol else None


async def names_at_head(
    at: at_commit.AtCommit, names: list[str]
) -> tuple[list[str], list[dict[str, Any]]]:
    """(each of `names` as the head reads it, below the head every `path:symbol`
    anchored as `./path:symbol`, '' for a name of a file the head no longer holds or holds
    as another type, which resolves nothing; a row {name, at_head, line_changed_since_at} for
    each one that differs at the head). A name's path is the file's repository path: one
    the commit does not hold at that path is refused."""
    spelled = {name: parts for name in names if (parts := _path_of(name))}
    if not at.past or not spelled:
        return list(names), []
    with code_span("edit_context.at_lines", seeds=len(spelled)):
        # the files first: a name the commit cannot hold is refused before the range's diff
        paths = {path for path, _, _ in spelled.values()}
        absent = (await at_commit.files_at(at, paths, op=_OP)).absent
        if absent:
            listed = ", ".join(sorted(absent))
            raise ValidationError(
                f"{_OP}: at_commit {at.sha[:12]} holds no file at {listed} (none there, "
                "a directory or a submodule); with at_commit a name gives the file's full "
                "repository path"
            )
        try:
            records = await gitrepo.name_status_renamed(at.git_dir, at.sha, at.head)
        except gitrepo.GitError as e:
            raise at_commit.retry(_OP, f"git did not diff {at.sha[:12]}..{at.head[:12]}") from e
        since = {old: (status, new) for status, old, new in records}
        lined = list(
            dict.fromkeys(
                path
                for path, _, line in spelled.values()
                if line and path in since and since[path][0] not in _GONE
            )
        )
        gate = asyncio.Semaphore(EDIT_CONTEXT_MAX_NAMES)  # git processes at once

        async def diff_file(path: str) -> list[Hunk]:
            async with gate:
                return await _hunks(at, path, since[path][1])

        # a refused or failed file cancels the other files' diffs, which kill their git;
        # a refusal already raised is answered before a retry raised beside it
        try:
            async with asyncio.TaskGroup() as group:
                reads = [group.create_task(diff_file(path)) for path in lined]
        except ExceptionGroup as e:
            refused = [x for x in e.exceptions if isinstance(x, ValidationError)]
            first = (refused or e.exceptions)[0]
            raise first from first.__cause__  # its own cause (git's error), not the group
    hunks_by_path = {path: read.result() for path, read in zip(lined, reads, strict=True)}
    out: list[str] = []
    differs: list[dict[str, Any]] = []
    for name in names:
        parts = spelled.get(name)
        if parts is None or parts[0] not in since:
            # with at_commit a name gives the full path: a symbol's is looked up anchored
            out.append(f"./{parts[0]}:{parts[1]}" if parts and parts[1] else name)
            continue
        path, local, line = parts
        status, head_path = since[path]
        if status in _GONE:
            out.append("")
            differs.append({"name": name, "at_head": "", "line_changed_since_at": bool(line)})
            continue
        changed = False
        spelled_at = f"{path}:{local or line}"  # the name as the lookup reads it
        if line:
            line, changed = placed(hunks_by_path[path], line)
        at_head = f"{head_path}:{local or line}"
        # a symbol anchored: the head path is the file's own, not a suffix to place
        out.append(f"./{at_head}" if local else at_head)
        if at_head != spelled_at or changed:
            differs.append({"name": name, "at_head": at_head, "line_changed_since_at": changed})
    return out, differs


async def _hunks(at: at_commit.AtCommit, path: str, head_path: str) -> list[Hunk]:
    try:
        headers, cut = await gitrepo.file_hunk_headers(
            at.git_dir, at.sha, path, at.head, head_path, max_headers=_FILE_HUNKS
        )
    except gitrepo.GitError as e:
        raise at_commit.retry(_OP, f"git did not diff {path} since {at.sha[:12]}") from e
    if cut:
        raise ValidationError(
            f"{_OP}: the change to {path} since {at.sha[:12]} is too large to place"
        )
    return hunks("\n".join(headers))
