"""Which definition a review comment is about.

A comment's line counts in the file of the commit it was made on, so at ingest the
comment is placed on the innermost definition holding that line there, and the reads
match that definition at the indexed head, not the line.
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
    """Set the `symbol` of each comment (PR number -> its comments). A commit the mirror
    lacks is fetched with its pull request's head, once. A comment that stays unread (no
    mirror, a force-pushed branch, a git or parse failure) keeps '' and is one on the
    file."""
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
        c.symbol = str(row["qualified_name"]) if row else ""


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
    return [
        {"qualified_name": s.qualified_name, "start_line": s.start_line, "end_line": s.end_line}
        for s in parsed.symbols
        if s.kind in PLACED_KINDS and getattr(s, "has_body", True)
    ]


async def at_head(
    repo: Any, org: str, ns: str, comments: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """`comments` as the indexed head reads them, in their order. One placed on a
    definition the head no longer holds, its file deleted included, is left out. One
    whose file the index never held, or could not be read, names its path alone."""
    paths = list(dict.fromkeys(str(c["path"]) for c in comments if c.get("symbol")))
    if not paths:
        return comments
    try:
        indexed = await repo.paths_indexed(org, ns, paths)
        rows = await _definition_rows(repo, org, ns, [p for p in paths if indexed.get(p)])
    except Exception as e:  # noqa: BLE001 — an unread index drops no comment
        degradations.partial("code_index", "pr_reviews_unplaced", e)
        return [{**c, "symbol": ""} for c in comments]
    held = {(str(r["path"]), str(r["qualified_name"])) for r in rows}
    out: list[dict[str, Any]] = []
    for c in comments:
        path = str(c["path"])
        if not c.get("symbol") or (path, str(c["symbol"])) in held:
            out.append(c)
        elif path not in indexed:
            out.append({**c, "symbol": ""})
    return out


async def definitions_in_range(
    repo: Any, org: str, ns: str, paths: list[str], lines: tuple[int, int]
) -> list[tuple[str, str]]:
    """(path, qualified name) of the innermost definition of each line in `lines` at the
    indexed head."""
    by_path: dict[str, list[dict[str, Any]]] = {}
    for r in await _definition_rows(repo, org, ns, paths):
        by_path.setdefault(str(r["path"]), []).append(r)
    found: dict[tuple[str, str], None] = {}
    for path, rows in by_path.items():
        last = max(int(r.get("end_line") or 0) for r in rows)
        span = list(range(max(1, lines[0]), min(lines[1], last) + 1))
        for inside in definitions_at_lines(rows, span).values():
            if inside:
                found[(path, str(inside[0]["qualified_name"]))] = None
    return list(found)


async def _definition_rows(repo: Any, org: str, ns: str, paths: list[str]) -> list[dict[str, Any]]:
    if not paths:
        return []
    rows = await repo.functions_for_paths(
        org, ns, paths, limit=_ROWS_LIMIT, kinds=PLACED_KINDS, source_only=True
    )
    if len(rows) >= _ROWS_LIMIT:
        raise RuntimeError(f"more than {_ROWS_LIMIT} definitions in {len(paths)} files")
    return list(rows)
