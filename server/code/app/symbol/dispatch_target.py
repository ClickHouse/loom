"""Check one short dispatch and one directly imported file within the graph read."""

from __future__ import annotations

import asyncio

from server.code.app.index import mirrors
from server.code.app.read import _verified_blob
from server.code.app.symbol.flow import _Read
from server.code.domain.anchor import bare_name
from server.code.domain.dispatch_selection import definition_line, imported
from server.code.domain.extract.treesitter import file_symbol_id
from server.code.domain.flow import Row
from server.code.domain.index.repos import repo_for_namespace
from server.observability import degradations

_MAX_BYTES = 16384  # not a setting: the proof reads at most two small modules
_MAX_LINES = 256  # not a setting: bound syntax work on short files
_LIMIT = 64  # not a setting: larger include sets cannot supply a unique match


async def _source(read: _Read, git_dir: str, path: str, file: Row) -> bytes:
    if (
        not read.allowed(path)
        or not path.endswith(".py")
        or not 0 < file.get("loc", 0) <= _MAX_LINES
        or not file.get("indexed_commit")
        or not file.get("blob_sha")
        or file.get("index_error")
        or not file.get("chunk_count")
        or file.get("lang") != "python"
        or read.blob_bytes_left < _MAX_BYTES
    ):
        return b""
    raw, spent = await _verified_blob(
        git_dir, path, file["indexed_commit"], file["blob_sha"], max_bytes=_MAX_BYTES
    )
    read.blob_bytes_left -= spent
    # Ingest counts the line after a final LF, including an empty one.
    if not raw or len(raw) > _MAX_BYTES or raw.count(b"\n") + 1 != file["loc"]:
        return b""
    return raw


async def _includes(read: _Read, path: str, target: str, revision: str) -> bool:
    origin = file_symbol_id(path)
    edges = await read.repo.edges_for_symbols(
        read.org,
        read.ns,
        [origin],
        direction="callees",
        edge_kinds=["includes"],
        limit=_LIMIT,
        with_revision=True,
    )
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
    directory = await mirrors.present_dir(repo_for_namespace(read.org, read.ns))
    if not directory or not (raw := await _source(read, directory, path, file)):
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
    line, paths = result
    paths = [p for p in paths if read.allowed(p)]
    if not paths:
        return None
    files = await read.repo.file_rows_for_paths(read.org, read.ns, paths)
    if len(files) != 1:
        return None
    target, record = next(iter(files.items()))
    if (
        target not in paths
        or target in read.files
        or not target.endswith(".py")
        or not await _includes(read, path, target, file["indexed_commit"])
    ):
        return None
    source = await _source(read, directory, target, record)
    if not source or not (start := await asyncio.to_thread(definition_line, target, source, name)):
        return None
    # The enclosing snapshot checks both file rows again before publishing.
    read.files[target] = record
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
