"""I4 on content shards: no search reads a byte of a scanned table (`vector_codes`,
`vector_centres`) from object storage, and none loads a mark or a primary index, outside a
`Window` a case recorded, in which a search service may read a scanned part cold. Keyed
reads may miss: a source read of a keyed table's data file passes.

A local shard keeps its data on a local object store behind a filesystem cache, with the
cache log on (dev/clickhouse-shard/). `STATEMENTS` and `SOURCE_READS` read a shard's search
statements and their reads from the object store; `judge` is pure.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from scripts.gates.testsupport.fault_gate.oracle import Report

# The tables every search scans, which stay in each search service's cache.
SCANNED = ("vector_codes", "vector_centres")
# The operations whose statements are searches: the first word of a statement's
# `log_comment`, which Loom sets to "<op> <request id>".
SEARCH_OPS = ("knowledge.search",)
# A mark file (wide parts' `<column>.mrk2`, compact parts' `data.cmrk4`) and a primary index.
_MARKS = re.compile(r"\.c?mrk\d*$")
_PRIMARY = re.compile(r"^primary\.c?idx$")

# The search statements a shard finished, or failed, since `{since}` (a DateTime).
STATEMENTS = """
SELECT query_id,
       splitByChar(' ', log_comment)[1] AS op,
       toUnixTimestamp64Micro(query_start_time_microseconds) / 1e6 AS start,
       ProfileEvents['MarkCacheMisses'] AS mark_misses,
       ProfileEvents['LoadedPrimaryIndexFiles'] AS primary_loads
FROM system.query_log
WHERE type IN ('QueryFinish', 'ExceptionWhileProcessing')
  AND event_time >= {since:DateTime}
  AND op IN {ops:Array(String)}
"""
# Each object-store read of those statements: the table and file it read, and its bytes.
SOURCE_READS = """
SELECT log.query_id,
       any(tables.name) AS table,
       -- A file no table holds now keeps the object's path, so the violation can name it.
       if(paths.local_path = '', log.source_file_path, splitByChar('/', paths.local_path)[-1])
           AS file,
       sum(log.size) AS bytes
FROM system.filesystem_cache_log AS log
LEFT JOIN system.remote_data_paths AS paths ON paths.remote_path = log.source_file_path
LEFT JOIN system.tables AS tables
    ON toString(tables.uuid) = splitByChar('/', paths.local_path)[3]
WHERE log.event_time >= {since:DateTime}
  AND log.read_type IN ('READ_FROM_FS_AND_DOWNLOADED_TO_CACHE', 'READ_FROM_FS_BYPASSING_CACHE')
  AND log.query_id IN {query_ids:Array(String)}
GROUP BY log.query_id, file, paths.local_path
"""


@dataclass(frozen=True)
class Statement:
    shard: str
    query_id: str
    op: str
    start: float
    mark_misses: int
    primary_loads: int


@dataclass(frozen=True)
class SourceRead:
    """A read of one file from the object store. When the file left the disk before the
    cache log was read, `table` is empty and `file` is the object's path."""

    shard: str
    query_id: str
    table: str
    file: str
    bytes: int


@dataclass(frozen=True)
class Window:
    """A span in which a shard's search service may read a scanned part cold, and why."""

    shard: str
    kind: str
    start: float
    end: float

    def holds(self, s: Statement) -> bool:
        return s.shard == self.shard and self.start <= s.start <= self.end


def statement_ref(s: Statement) -> str:
    """How a violation names a statement: its shard, query id and operation."""
    return f"statement {s.query_id} on {s.shard} ({s.op})"


def cold(read: SourceRead) -> str:
    """Why a search's source read breaks I4, or '' when it may miss."""
    if _MARKS.search(read.file):
        return "loaded a mark"
    if _PRIMARY.search(read.file):
        return "loaded a primary index"
    if read.table in SCANNED:
        return "read a scanned table"
    if not read.table:
        return "read a file no table holds now"
    return ""


def judge(
    statements: Iterable[Statement],
    reads: Iterable[SourceRead],
    windows: Iterable[Window],
    report: Report,
) -> None:
    """I4 over one run's search statements on every shard."""
    by_query: dict[tuple[str, str], list[SourceRead]] = defaultdict(list)
    for read in reads:
        by_query[(read.shard, read.query_id)].append(read)
    windows = list(windows)
    for s in statements:
        if s.op not in SEARCH_OPS:
            continue
        found: list[str] = []
        for r in by_query.get((s.shard, s.query_id), []):
            why = cold(r)
            if why:
                where = f"{r.table}/{r.file}" if r.table else r.file
                found.append(f"{why}: {where} ({r.bytes} B)")
        if s.mark_misses:
            found.append(f"missed the mark cache {s.mark_misses} times")
        if s.primary_loads:
            found.append(f"loaded {s.primary_loads} primary index files")
        if not found:
            continue
        window = next((w for w in windows if w.holds(s)), None)
        if window is not None:
            report.notes.append(f"I4 {statement_ref(s)} in {window.kind}: {'; '.join(found)}")
            continue
        for detail in found:
            report.add("I4", statement_ref(s), detail)
