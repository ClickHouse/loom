"""Check one short dispatch and one directly imported file within the graph read."""

from __future__ import annotations

import asyncio

from server.code.app.symbol.flow import _Read
from server.code.domain.anchor import bare_name
from server.code.domain.dispatch_selection import definition_line, imported
from server.code.domain.extract.lang_python import first_present_candidate, roots_for
from server.code.domain.extract.treesitter import file_symbol_id
from server.code.domain.flow import Row
from server.code.domain.git_blob import blob_sha
from server.code.domain.symbol_body import complete_source_span
from server.core import ch
from server.core.background import gather_pair_or_cancel
from server.embedding.embedder import served_model_label
from server.observability import degradations
from server.settings import settings

_MAX_BYTES = 16384  # not a setting: the proof reads at most two small modules
_MAX_LINES = 256  # not a setting: bound syntax work on short files
_MAX_CHUNKS = 16  # not a setting: refuse larger source reads even for short files
_LIMIT = 64  # not a setting: larger include sets cannot supply a unique match


async def _source(read: _Read, path: str, file: Row) -> bytes:
    if (
        not read.allowed(path)
        or not path.endswith(".py")
        or not 0 < file.get("loc", 0) <= _MAX_LINES
        or not file.get("indexed_commit")
        or not file.get("blob_sha")
        or file.get("index_error")
        or not 0 < file.get("chunk_count", 0) <= _MAX_CHUNKS
        or not settings.embedding_model
        or file.get("lang") != "python"
        or read.blob_bytes_left < _MAX_BYTES
    ):
        return b""
    rows = await read.repo.source_chunks_for_span(
        read.org,
        read.ns,
        path,
        1,
        file["loc"],
        served_model_label(settings.embedding_model),
        with_revision=True,
    )
    if (
        not rows
        or len(rows) > _MAX_CHUNKS
        or any(row.get("indexed_commit") != file["indexed_commit"] for row in rows)
    ):
        return b""
    spent = sum(len(row["content"].encode()) for row in rows)
    read.blob_bytes_left -= spent
    if spent > _MAX_BYTES:
        return b""
    # A retained final LF has no chunk for the following empty line.
    last = max(row["end_line"] for row in rows)
    if not 0 < last <= file["loc"]:
        return b""
    raw = complete_source_span(rows, 1, last, max_chars=_MAX_BYTES).encode()
    if not raw or raw.count(b"\n") + 1 != file["loc"] or blob_sha(raw) != file["blob_sha"]:
        return b""
    return raw


class _NoTarget(Exception):
    """Stop a pending edge read when the files cannot identify a target."""


async def _include_edges(read: _Read, path: str) -> list[Row]:
    return await read.repo.edges_for_symbols(
        read.org,
        read.ns,
        [file_symbol_id(path)],
        direction="callees",
        edge_kinds=["includes"],
        limit=_LIMIT,
        with_revision=True,
        with_sites=False,
    )


def _includes(edges: list[Row], path: str, target: str, revision: str) -> bool:
    origin = file_symbol_id(path)
    return len(edges) < _LIMIT and any(
        edge["edge_kind"] == "includes"
        and edge["tier"] == "treesitter"
        and edge["from_symbol_id"] == origin
        and edge["to_symbol_id"] == file_symbol_id(target)
        and edge["path"] == edge["from_qualified_name"] == path
        and edge["to_qualified_name"] == target
        and edge["indexed_commit"] == revision
        for edge in edges
    )


async def _target(read: _Read, site: Row) -> Row | None:
    path = site["path"]
    owner = site["owner"]
    node = read.nodes[owner]
    file = read.files[path]
    name = site["selection"]["name"]
    if node["tier"] != "treesitter" or file.get("loc", 0) > _MAX_LINES:
        return None
    if not (raw := await _source(read, path, file)):
        return None
    first, last = node["start_line"], node["end_line"]
    body = "".join(read.facts[owner].lines.values())
    if raw.split(b"\n")[first - 1 : last] != body.encode().removesuffix(b"\n").split(b"\n"):
        return None
    result = await asyncio.to_thread(
        imported, path, raw, bare_name(node["qualified_name"]), first, last, name
    )
    if not result:
        return None
    line, spec, paths = result
    paths = [p for p in paths if read.allowed(p)]
    # A file edge might come from a different import. Python does not
    # resolve an absolute name relative to the importing package.
    markers = (
        []
        if spec.startswith(".")
        else [
            f"{root}/__init__.py"
            for root in roots_for(path)
            if root and path.startswith(root + "/")
        ]
    )
    wanted = list(dict.fromkeys([*paths, *markers]))
    if (
        len(wanted) > _LIMIT
        or not all(map(read.allowed, markers))
        or not any(p.endswith(".py") and p not in read.files for p in paths)
    ):
        return None

    async def resolve() -> tuple[str, dict[str, Row]]:
        files = await read.repo.file_rows_for_paths(read.org, read.ns, wanted)
        target = first_present_candidate(path, spec, set(files))
        if (
            target not in paths
            or len(set(files).intersection(paths)) != 1
            or target in read.files
            or not target.endswith(".py")
            or any(p in read.files and read.files[p] != files.get(p) for p in wanted)
        ):
            raise _NoTarget
        return target, files

    # The dispatching file alone identifies its include edges.
    try:
        if ch.pool_has_room(2):
            (target, files), edges = await gather_pair_or_cancel(
                resolve(), _include_edges(read, path)
            )
        else:
            target, files = await resolve()
            edges = await _include_edges(read, path)
    except _NoTarget:
        return None
    if not _includes(edges, path, target, file["indexed_commit"]):
        return None
    source = await _source(read, target, files[target])
    if not source or not (start := await asyncio.to_thread(definition_line, target, source, name)):
        return None
    # A new competing module or package marker can change the import.
    read.files.update(files)
    read.absent_files.update(set(wanted).difference(files))
    return dict(path=target, line=start, import_line=line)


async def locate(read: _Read, sites: list[Row], deadline: float) -> None:
    """Keep the original site if a read or parse fails or runs out of time."""
    if len(sites) != 1 or not sites[0].get("selection"):
        return
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        return
    try:
        async with asyncio.timeout(remaining / 2):
            if candidate := await _target(read, sites[0]):
                sites[0]["selection"]["candidate"] = candidate
    except Exception as err:  # noqa: BLE001 — an optional import lookup must preserve the original site
        degradations.partial("code_index", "dispatch_target_unread", err)
