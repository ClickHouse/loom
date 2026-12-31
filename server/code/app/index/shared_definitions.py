"""The definition a file still holds when the file that owned its row let it go.

A `code_symbols` row is keyed by qualified name and symbol id, with no path, so files that
define one name with one signature share a row, which names the file written last. When that
file is deleted, refused or edited and loses the definition, the row is retired for all of
them, and nothing reads a file that did not change again.

`settled_changes` gives the dependents step its delta. It runs once the files have landed,
against the record written before them (`dependents.OWED_KEY`), which stays until the step
has run: a pass that dies in between restores the definition on the next one.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from itertools import batched
from typing import TYPE_CHECKING, Any, NamedTuple

from server.code.app.index.denylist import Denylist, indexes_symbols, takes_path
from server.code.app.index.gitrepo import BlobTooLarge
from server.code.app.index.ingest_headers import HEADER_EXTS
from server.code.app.index.ingest_parse import parse_with_outcome
from server.code.app.index.ingest_reconcile import symbol_row
from server.code.store.index.repair_evidence import RetiredRow
from server.code.store.index.rows import version_now
from server.core.ch import own_write_reads
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from server.code.app.index.ingest_stats import FileIngestStats

logger = logging.getLogger("loom.code_index.shared_definitions")

_BATCH = 500  # not a setting: the symbols one statement looks for, and the rows of one insert


class Scope(NamedTuple):
    """What the entry's index holds: its chunks' model, and the files its rules take."""

    embedding_model: str
    prefixes: tuple[str, ...]
    denylist: Denylist


async def settled_changes(
    repo: Any,
    org: str,
    ns: str,
    git_dir: str,
    sha: str,
    owed: Mapping[str, list[list[str]]],
    *,
    gitrepo: Any,
    load_scope: Callable[[], Awaitable[Scope]],
) -> list[FileIngestStats]:
    """What the writes since `owed` changed in the name table (`reconcile.changes_since`),
    after each definition they retired that a live chunk of another file tags has its row
    back. A failed git read or statement raises, and the record stays with the caller."""
    from server.code.app.index.reconcile import changes_since, symbol_keys

    with own_write_reads():  # the rows the writes left, not a lagging replica's
        now = await symbol_keys(repo, org, ns, list(owed))
        live = {sid for keys in now.values() for _name, sid in keys}
        lost: dict[str, set[str]] = {}  # id -> the paths whose row of it is gone
        for path in sorted(owed):
            for _name, sid in owed[path]:
                if sid not in live:
                    lost.setdefault(sid, set()).add(path)
        if not lost:
            return changes_since(owed, now)
        embedding_model, prefixes, denylist = await load_scope()
        stored = await repo.symbol_versions(org, ns, list(lost))
        held = {sid for sid, (_version, is_live) in stored.items() if is_live}
        read: dict[str, dict[str, Any] | None] = {}  # path -> the lost symbols it defines
        commit_of: dict[str, str] = {}  # path -> its file row's commit
        source_of: dict[str, str] = {}  # id -> the path whose row it gets
        unread: Counter[str] = Counter()  # path -> the symbols no other file gave a row
        for batch in batched([sid for sid in lost if sid not in held], _BATCH):
            tagged = await repo.paths_tagging_symbols(org, ns, list(batch), embedding_model)
            if not tagged:
                continue
            files = await repo.file_rows_for_paths(
                org, ns, sorted({path for paths in tagged.values() for path in paths})
            )
            # A file gets a row when the entry's rules take it and the index holds the bytes it
            # has at `sha`: one that is gone or changed there is for its own ingest to settle
            scoped = {p for p in files if takes_path(prefixes, denylist, p, declared=True)}
            blobs = (await gitrepo.blob_ids_at(git_dir, (sha,), scoped))[sha] if scoped else {}
            current = {p for p, blob in blobs.items() if blob == files[p]["blob_sha"]}
            commit_of.update({p: files[p]["indexed_commit"] for p in current})
            for sid, paths in tagged.items():
                holders = sorted(current & set(paths) - lost[sid], key=_last_written, reverse=True)
                for path in holders:
                    if path not in read:
                        symbols = await _symbols_of(gitrepo, git_dir, sha, path, denylist)
                        read[path] = symbols and {i: s for i, s in symbols.items() if i in lost}
                    if sid in (read[path] or {}):
                        source_of[sid] = path
                        break
                else:
                    unread.update(path for path in holders if read[path] is None)
        # What no chunk tags (a field, a constant), in the files read for what one does
        untagged: dict[str, str] = {}
        for path in sorted(read, key=_last_written, reverse=True):
            for sid in (read[path] or {}).keys() - held - source_of.keys():
                if path not in lost[sid]:
                    untagged.setdefault(sid, path)
        # The untagged first: a retry reads a file for the tagged symbols still without a row
        for some in batched([*untagged.items(), *source_of.items()], _BATCH):
            rows = [
                # The commit of the file's own row, as readers compare the two, and a version
                # above the tombstone's, also when a faster clock wrote it
                symbol_row(
                    org,
                    ns,
                    path,
                    (read[path] or {})[sid],
                    commit_of[path],
                    version=max(version_now(), stored.get(sid, (0, False))[0] + 1),
                )
                for sid, path in some
            ]
            await _write(repo, org, ns, sha, rows)
        held |= untagged.keys() | source_of.keys()
        for path, n in unread.items():
            logger.warning("code_ingest: %s could not be read: %d definitions lost", path, n)
    return changes_since(owed, now, held)


def _last_written(path: str) -> tuple[bool, str]:
    """Sorts the file a full index writes last, whose row stays, after the others."""
    return not path.endswith(HEADER_EXTS), path


async def _symbols_of(
    gitrepo: Any, git_dir: str, sha: str, path: str, denylist: Denylist
) -> dict[str, Any] | None:
    """The symbols ingest indexes of `path` at `sha`, by id. None when the file could not be
    read, or its parse could not run twice, which says nothing of what it defines."""
    try:
        source = await gitrepo.show_file(
            git_dir, sha, path, max_bytes=settings.code_ingest_max_file_bytes
        )
    except BlobTooLarge:
        return {}
    if source is None:
        return None
    if not indexes_symbols(denylist.refusal(path, source)):
        return {}
    for _attempt in range(2):
        try:
            pf, _error, ran = await asyncio.to_thread(parse_with_outcome, path, source)
        except Exception as e:  # noqa: BLE001 — raised, one file fails the step on every pass
            logger.warning("code_ingest: parse of %s failed: %s", path, e)
            return None
        if ran:
            # reversed: the first of a key is the one ingest writes
            return {s.id: s for s in reversed(pf.symbols)} if pf is not None else {}
    return None


async def _write(repo: Any, org: str, ns: str, sha: str, rows: list[dict[str, Any]]) -> None:
    """Insert the restored rows, each named in the repair record first: at the indexed head
    they are newer than its mark, and without a record the branch diff takes them for a
    publication in progress (`rows_after_head`), also when the pass dies after the insert."""
    key = ("qualified_name", "symbol_id", "version")
    evidence = {RetiredRow(r["path"], "code_symbols", "", *(r[c] for c in key)) for r in rows}
    await repo.set_repair_done(org, ns, sha, evidence)
    await repo.insert_rows("code_symbols", rows)
    logger.info("code_ingest: %s at %s: restored %d definitions", ns, sha[:12], len(rows))
