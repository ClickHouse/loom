"""Which definition a review comment is about.

A comment's line counts in the file of the commit it was made on, so at ingest the
comment is placed on the innermost definition holding that line there, and the reads
match that definition, not the line. The comment keeps the definition's qualified name and
symbol id, and whether the file at that commit held the name under more than one signature
(overloads). A range takes it through that id, or through the name where the name had one
signature at that commit and has one in the range's file: the same definition under a new
signature.

A file that holds one id more than once (the two branches of an `#ifdef` or an
`if`/`else`, `get()` beside `get() const`) cannot say which of them a line is on: a
comment there stays one on the file, and a range takes no comment through that id. The same
holds for an id the parser made from a number or a line (`TwinSymbol`: a Go `init`, a test
block without a readable title), which another definition takes over once the source moves.
Only a parsed file shows either, so a range is read in the file and never in the index.

The context pack reads the index, which keeps one symbol row for a name and id whatever
the file, so it sees such twins as one definition. It names a definition only where a row
or a chunk of the comment's own file still has its id, leaves a comment out only where
that file is deleted or its text no longer has the name, and otherwise names the path
alone: the comment of a deleted definition stays while the file still says its name, in a
call, a comment, `__all__` or another definition. A name ending in `#` and a number, like
`read#2`, may be the parser's number for a second `read`, so it names the path alone too.
"""

from __future__ import annotations

import logging
import re
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from typing import Any

from server.code.app.index import gitrepo, mirrors
from server.code.app.index.bootstrap import fetches_into
from server.code.app.index.mirror_locks import fetch_lock
from server.code.app.index.pr_overlay import parse_symbols
from server.code.app.symbol.diff import DEFINITION_KINDS
from server.code.app.symbol.resolve import _innermost, definitions_at_lines
from server.code.domain.anchor import unnumbered
from server.code.domain.extract.lane_tree import TwinSymbol
from server.code.domain.extract.py_notebooks import is_notebook_path
from server.code.store.pr_reviews_rows import ReviewComment
from server.core.ch import own_write_reads
from server.core.ch_params import chunks
from server.embedding.embedder import served_model_label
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
        degradations.partial("code_index", "pr_reviews_unplaced", e)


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
        if row and not row["ambiguous"]:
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
    commit and in a range's file alike: the longer qualified name first, so a member comes
    before the type it is written in, then name and symbol id."""

    def key(row: dict[str, Any]) -> tuple[int, str, str]:
        name = str(row["qualified_name"])
        return -len(name), name, str(row["symbol_id"])

    return sorted(rows, key=key)


async def _fetch_missing(cfg: Any, git_dir: str, wanted: list[tuple[int, ReviewComment]]) -> None:
    """Fetch the pull heads of the comments whose commit the mirror lacks, under the
    mirror's fetch lock, where this host may reach the remote."""
    shas = [c.original_commit_id for _, c in wanted]
    if not await gitrepo.missing_commits(git_dir, shas):
        return
    if not (settings.code_git_fetch_pr_heads and cfg.git_fetch_pr_heads and fetches_into(cfg)):
        return
    try:
        async with fetch_lock(git_dir):
            # another fetch may have brought them while this one waited
            missing = set(await gitrepo.missing_commits(git_dir, shas))
            if not missing:
                return
            await gitrepo.fetch_pull_heads(
                git_dir,
                cfg.git_remote,
                [n for n, c in wanted if c.original_commit_id in missing],
                token=cfg.github_token,
                proxy_identity=cfg.git_proxy_identity,
                by_path=gitrepo.is_path_entry(cfg),
            )
    except (gitrepo.GitError, OSError) as e:
        logger.info("review placement: pr heads of %s not fetched: %s", cfg.label, e)


async def _definitions_at(cfg: Any, git_dir: str, sha: str, path: str) -> list[dict[str, Any]]:
    """The definitions of `path` at `sha`, parsed as the ingest parses it; none for a
    file or a commit the mirror cannot give, nor for a notebook, whose parsed lines are not
    the file's. `ambiguous` marks a definition whose id the file holds more than once, and
    one whose id the parser made from the source's order or lines (`TwinSymbol`), which does
    not say which definition it is."""
    if is_notebook_path(path):
        return []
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
    held = Counter(s.id for s in parsed.symbols)
    return _tie_broken(
        [
            {
                "qualified_name": s.qualified_name,
                "symbol_id": s.id,
                "start_line": s.start_line,
                "end_line": s.end_line,
                "ambiguous": held[s.id] > 1 or isinstance(s, TwinSymbol),
            }
            for s in parsed.symbols
            if s.kind in PLACED_KINDS
        ]
    )


async def at_head(
    repo: Any, org: str, ns: str, comments: list[dict[str, Any]], *, after_ingest: bool = False
) -> tuple[list[dict[str, Any]], bool]:
    """`comments` as the indexed head reads them, in their order. One keeps its definition's name
    where a symbol row or a chunk of its file has that id, unless the name ends in `#` and a number,
    and a definition shows its first comment. Every comment of a deleted file is left out, and one
    whose definition's name the file's text no longer has. Any other names its path alone. The flag
    is False where the index could not be read for these comments: each then stands on its path.
    With `after_ingest` the caller has just written the index, and a replica behind that write still
    holds what it removed, so the file, symbol and chunk reads ask for sequential consistency (on a
    self-hosted cluster that waits for quorum inserts only)."""
    if not comments:
        return comments, True
    reads = own_write_reads if after_ingest else nullcontext
    placed = [c for c in comments if c.get("symbol")]
    try:
        with reads():
            indexed = await repo.paths_indexed(
                org, ns, list(dict.fromkeys(str(c["path"]) for c in comments))
            )
            live = [p for p in dict.fromkeys(str(c["path"]) for c in placed) if indexed.get(p)]
            rows = await _definition_rows(repo, org, ns, live)
            held = {(str(r["path"]), str(r["symbol_id"])) for r in rows}
            # the chunks are kept per path, which the rows are not
            missing = [
                c
                for c in placed
                if indexed.get(str(c["path"]))
                and (str(c["path"]), str(c.get("symbol_id") or "")) not in held
            ]
            chunks = (
                await repo.definitions_held(
                    org,
                    ns,
                    sorted({str(c["path"]) for c in missing}),
                    sorted({word for c in missing for word in _words(c)}),
                    served_model_label(settings.embedding_model),
                )
                if missing
                else {}
            )
    except Exception as e:  # noqa: BLE001 — an unread index drops no comment
        degradations.partial("code_index", "pr_reviews_unplaced", e)
        return [{**c, "symbol": ""} for c in comments], False
    out: list[dict[str, Any]] = []
    taken: set[tuple[str, str]] = set()
    for c in comments:
        path = str(c["path"])
        if indexed.get(path) is False:
            continue
        if not c.get("symbol"):
            out.append(c)
            continue
        sid, name = str(c.get("symbol_id") or ""), str(c["symbol"])
        tagged, said = chunks.get(path, (set(), set()))
        if (path, sid) in held or sid in tagged:
            # a method literally called `read#2` shares its id with a numbered second `read`,
            # which takes it over once the method is gone. The row of the plain `read` may be
            # another file's, so nothing read here can tell the two apart
            if unnumbered(name) != name:
                out.append({**c, "symbol": ""})
            elif (path, sid) not in taken:
                taken.add((path, sid))
                out.append(c)
        # a file with no chunk gives no text to prove the name gone from
        elif not (path in chunks and _words(c) - said):
            out.append({**c, "symbol": ""})
    return out, True


def _words(comment: Mapping[str, Any]) -> set[str]:
    """The identifiers a file's text must all hold to still define the comment's symbol: the
    last of its own name, and the last of that name without a number (`read` of `read#2`)."""
    name = str(comment["symbol"]).rpartition("::")[2]
    found = (re.findall(r"\w+", form) for form in (name, unnumbered(name)))
    return {words[-1] for words in found if words}


async def definitions_in_range_at(
    cfg: Any, git_dir: str, sha: str, paths: list[str], lines: tuple[int, int]
) -> list[tuple[str, str, str]]:
    """The keys of the comments on the innermost definition of each line in `lines` of the
    files as `sha` holds them: (path, qualified name, symbol id), and (path, qualified
    name, '') where the file holds the name under one signature. None for a file the
    mirror cannot give: the index keeps one row for a name and id, and cannot stand in."""
    if not git_dir:
        return []
    by_path = {path: await _definitions_at(cfg, git_dir, sha, path) for path in paths}
    found: dict[tuple[str, str, str], None] = {}
    for path, rows in by_path.items():
        ids = _ids_by_name(rows)
        last = max((int(r.get("end_line") or 0) for r in rows), default=0)
        span = list(range(max(1, lines[0]), min(lines[1], last) + 1))
        for inside in definitions_at_lines(rows, span).values():
            if inside and not inside[0]["ambiguous"]:
                name = str(inside[0]["qualified_name"])
                if len(ids[name]) == 1:
                    found[(path, name, "")] = None
                found[(path, name, str(inside[0]["symbol_id"]))] = None
    return list(found)


async def _definition_rows(repo: Any, org: str, ns: str, paths: list[str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for batch in chunks(paths):
        rows.extend(
            await repo.functions_for_paths(
                org, ns, batch, limit=_ROWS_LIMIT, kinds=PLACED_KINDS, source_only=True
            )
        )
        if len(rows) >= _ROWS_LIMIT:
            raise RuntimeError(f"more than {_ROWS_LIMIT} definitions in {len(paths)} files")
    return rows
