"""Which definition a review comment is about.

A comment's line counts in the file of the commit it was made on, so at ingest the
comment is placed on the innermost definition holding that line there, and the reads
match that definition at the indexed head, not the line. The comment keeps the
definition's qualified name and symbol id, and whether the file at that commit held the
name under more than one signature (overloads). At the head it is on the definition of
that id. Where that id is gone, it follows the name only if the name had one signature
at that commit and has one at the head: the same definition under a new signature.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from typing import Any

from server.code.app.index import gitrepo, mirrors
from server.code.app.index.pr_overlay import parse_symbols
from server.code.app.symbol.diff import DEFINITION_KINDS
from server.code.app.symbol.resolve import _innermost, definitions_at_lines
from server.code.store.pr_reviews_rows import ReviewComment
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger(__name__)

# the definitions code.impact places a changed line on, and the struct a line declares in
PLACED_KINDS = (*DEFINITION_KINDS, "struct")
# not a setting: the definition rows one read takes; a read cut there checks no comment
_ROWS_LIMIT = 20_000


async def place_comments(cfg: Any, comments: Mapping[int, Sequence[ReviewComment]]) -> None:
    """Set the `symbol`, `symbol_id` and `symbol_overloaded` of each comment (PR number
    -> its comments). A
    commit the mirror lacks is fetched with its pull request's head, once. A comment that
    stays unread (no mirror, a force-pushed branch, a git or parse failure) keeps '' and
    is one on the file."""
    wanted = [
        (n, c)
        for n, cs in comments.items()
        for c in cs
        if c.original_line and c.original_commit_id and c.path
    ]
    if not wanted:
        return
    try:
        await _place(cfg, wanted)
    except Exception as e:  # noqa: BLE001 — placement must not fail the ingest
        logger.warning("review placement failed for %s: %s", cfg.label, e)


async def _place(cfg: Any, wanted: list[tuple[int, ReviewComment]]) -> None:
    git_dir = await mirrors.dir_on_disk(cfg)
    if not git_dir:
        return
    await _fetch_missing(cfg, git_dir, wanted)
    files: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for _, c in wanted:
        key = (c.original_commit_id, c.path)
        if key not in files:
            files[key] = await _definitions_at(cfg, git_dir, *key)
        row = _innermost(files[key], c.original_line)
        if row:
            c.symbol, c.symbol_id = str(row["qualified_name"]), str(row["symbol_id"])
            c.symbol_overloaded = len(_ids_by_name(files[key])[c.symbol]) > 1


def _ids_by_name(rows: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Qualified name -> the symbol ids that one file's `rows` hold under it."""
    ids: dict[str, set[str]] = {}
    for r in rows:
        ids.setdefault(str(r["qualified_name"]), set()).add(str(r["symbol_id"]))
    return ids


def _tie_broken(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`rows` in the order that settles definitions on the same lines, at a comment's
    commit and at the head alike: the longer qualified name first, so a member comes
    before the type it is written in, then name and symbol id."""

    def key(row: dict[str, Any]) -> tuple[int, str, str]:
        name = str(row["qualified_name"])
        return -len(name), name, str(row["symbol_id"])

    return sorted(rows, key=key)


def _by_path(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    files: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        files.setdefault(str(r["path"]), []).append(r)
    return files


async def _fetch_missing(cfg: Any, git_dir: str, wanted: list[tuple[int, ReviewComment]]) -> None:
    missing = set(await gitrepo.missing_commits(git_dir, [c.original_commit_id for _, c in wanted]))
    if not missing or not (settings.code_git_fetch_pr_heads and cfg.git_fetch_pr_heads):
        return
    try:
        await gitrepo.fetch_pull_heads(
            git_dir,
            cfg.git_remote,
            [n for n, c in wanted if c.original_commit_id in missing],
            token=cfg.github_token,
            proxy_identity=cfg.git_proxy_identity,
            by_path=gitrepo.is_path_entry(cfg),
        )
    except gitrepo.GitError as e:
        logger.info("review placement: pr heads of %s not fetched: %s", cfg.label, e)


async def _definitions_at(cfg: Any, git_dir: str, sha: str, path: str) -> list[dict[str, Any]]:
    """The definitions of `path` at `sha`, parsed as the ingest parses it; none for a
    file or a commit the mirror cannot give."""
    try:
        source = await gitrepo.show_file(
            git_dir, sha, path, max_bytes=settings.code_ingest_max_file_bytes
        )
    except (gitrepo.BlobTooLarge, gitrepo.GitError) as e:
        logger.info("review placement: %s at %s not read: %s", path, sha[:12], e)
        return []
    if source is None:
        return []
    deadline = time.monotonic() + settings.code_pr_overlay_parse_window_s
    parsed = await parse_symbols(cfg.org, cfg.namespace, path, source, deadline)
    if parsed is None or parsed.degraded:
        return []
    return _tie_broken(
        [
            {
                "qualified_name": s.qualified_name,
                "symbol_id": s.id,
                "start_line": s.start_line,
                "end_line": s.end_line,
            }
            for s in parsed.symbols
            if s.kind in PLACED_KINDS
        ]
    )


async def at_head(
    repo: Any, org: str, ns: str, comments: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """`comments` as the indexed head reads them, in their order. One placed on a
    definition the head no longer holds, its file deleted included, is left out, as is
    every comment on a definition after its first. One whose file the index never held,
    or could not be read, names its path alone."""
    paths = list(dict.fromkeys(str(c["path"]) for c in comments if c.get("symbol")))
    if not paths:
        return comments
    try:
        indexed = await repo.paths_indexed(org, ns, paths)
        rows = await _definition_rows(repo, org, ns, [p for p in paths if indexed.get(p)])
    except Exception as e:  # noqa: BLE001 — an unread index drops no comment
        degradations.partial("code_index", "pr_reviews_unplaced", e)
        return [{**c, "symbol": ""} for c in comments]
    held = {path: _ids_by_name(defs) for path, defs in _by_path(rows).items()}
    out: list[dict[str, Any]] = []
    taken: set[tuple[str, str, str]] = set()
    for c in comments:
        path, symbol = str(c["path"]), str(c.get("symbol") or "")
        if not symbol:
            out.append(c)
            continue
        ids = held.get(path, {}).get(symbol, set())
        sid = str(c.get("symbol_id") or "")
        if sid not in ids:
            same = len(ids) == 1 and not c.get("symbol_overloaded")
            sid = next(iter(ids)) if same else ""
        if sid:
            if (path, symbol, sid) not in taken:
                taken.add((path, symbol, sid))
                out.append(c)
        elif path not in indexed:
            out.append({**c, "symbol": ""})
    return out


async def definitions_in_range(
    repo: Any, org: str, ns: str, paths: list[str], lines: tuple[int, int]
) -> list[tuple[str, str, str]]:
    """The keys of the comments on the innermost definition of each line in `lines` at
    the indexed head: (path, qualified name, symbol id), and (path, qualified name, '')
    where the file holds the name under one signature."""
    return _in_range(_by_path(await _definition_rows(repo, org, ns, paths)), lines)


async def definitions_in_range_at(
    cfg: Any, git_dir: str, sha: str, paths: list[str], lines: tuple[int, int]
) -> list[tuple[str, str, str]]:
    """`definitions_in_range` of the files as `sha` holds them; none for a file the
    mirror cannot give."""
    if not git_dir:
        return []
    by_path = {path: await _definitions_at(cfg, git_dir, sha, path) for path in paths}
    return _in_range(by_path, lines)


def _in_range(
    by_path: Mapping[str, list[dict[str, Any]]], lines: tuple[int, int]
) -> list[tuple[str, str, str]]:
    found: dict[tuple[str, str, str], None] = {}
    for path, rows in by_path.items():
        ids = _ids_by_name(rows)
        last = max((int(r.get("end_line") or 0) for r in rows), default=0)
        span = list(range(max(1, lines[0]), min(lines[1], last) + 1))
        for inside in definitions_at_lines(rows, span).values():
            if inside:
                name = str(inside[0]["qualified_name"])
                if len(ids[name]) == 1:
                    found[(path, name, "")] = None
                found[(path, name, str(inside[0]["symbol_id"]))] = None
    return list(found)


async def _definition_rows(repo: Any, org: str, ns: str, paths: list[str]) -> list[dict[str, Any]]:
    if not paths:
        return []
    rows = await repo.functions_for_paths(
        org, ns, paths, limit=_ROWS_LIMIT, kinds=PLACED_KINDS, source_only=True
    )
    if len(rows) >= _ROWS_LIMIT:
        raise RuntimeError(f"more than {_ROWS_LIMIT} definitions in {len(paths)} files")
    return _tie_broken(rows)
