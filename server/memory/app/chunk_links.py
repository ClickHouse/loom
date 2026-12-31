"""Chunk provenance: which memory keys and evidence turns each transcript chunk backs.

loom.memory_chunk_sources holds one row per chunk x parent memory key x overlapping
evidence turn. Every memory extracted from a session is a parent of every chunk of
that session, so the table grows as the cross product. An imported chunk copies no turn:
the link of one with no user names its chunk in the turn's place (`chunk_link_id`). Every
writer of the links and the export's read go through this module; the read shape is a
module constant for the analyzer test. The two other reads are of the turns a chunk whose
row stores no class copies, for memory.ask's probation (`store.lookups.held_by_copied_turns`),
and of the chunks that copy the turns a person erasure deletes with a fact stored apart
(`store.apart_turns`).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

SOURCES_TABLE = "loom.memory_chunk_sources"

# (chunk_index, content_sha256, line_start, line_end)
ChunkSpan = tuple[int, str, int, int]
# (line_start, line_end, evidence_id) — `message_line_evidence_refs`
EvidenceRef = tuple[int, int, str]


def _overlapping(refs: list[EvidenceRef], line_start: int, line_end: int) -> list[str]:
    return [
        evidence_id
        for evidence_line_start, evidence_line_end, evidence_id in refs
        if evidence_line_start <= line_end and evidence_line_end >= line_start
    ]


def provenance_rows(
    *,
    org: str,
    namespace: str,
    agent: str,
    session_id: str,
    chunks: list[ChunkSpan],
    parent_keys: list[str],
    evidence_refs: list[EvidenceRef],
    now: datetime,
) -> list[dict[str, Any]]:
    """The link rows for a session's chunks. The extraction writer and the
    projection-failure retry both build from here, so a retry re-creates exactly
    what the write path would have."""
    base = {"org": org, "namespace": namespace, "agent": agent or "", "session_id": session_id}
    keys: list[str] = list(parent_keys) or [""]
    rows: list[dict[str, Any]] = []
    for chunk_index, content_sha256, line_start, line_end in chunks:
        hits = _overlapping(evidence_refs, line_start, line_end)
        overlapping: list[str | None] = list(hits) or [None]
        for memory_key in keys:
            for turn in overlapping:
                rows.append(
                    {
                        **base,
                        "chunk_index": int(chunk_index),
                        "content_sha256": content_sha256,
                        "memory_key": memory_key,
                        "evidence_id": turn,
                        "line_start": int(line_start),
                        "line_end": int(line_end),
                        "created_at": now,
                        "tombstoned_at": None,
                    }
                )
    return rows


def chunk_link_id(content_sha256: str) -> str:
    """What a link of an imported chunk with no user stores as its turn (`evidence_id`):
    the first half of the chunk's hash. The table's sort key holds the hash only for a
    bound importer, so without it FINAL keeps one link per position and key, carrying its
    last writer's hash, and a chunk at a position another chunk shares would lose the keys
    both link."""
    return str(uuid.UUID(content_sha256[:32]))


def import_link_rows(chunks: list[tuple[dict[str, Any], list[str]]]) -> list[dict[str, Any]]:
    """Copy each written chunk's identity to every distinct key it backs."""
    rows: list[dict[str, Any]] = []
    for chunk, keys in chunks:
        owner, sha = str(chunk["import_user_id"]), str(chunk["content_sha256"])
        for key in dict.fromkeys(k for k in keys if k):
            rows.append(
                {
                    "org": chunk["org"],
                    "namespace": chunk["namespace"],
                    "agent": chunk["agent"],
                    "session_id": chunk["session_id"],
                    "import_user_id": owner,
                    "chunk_index": chunk["chunk_index"],
                    "content_sha256": sha,
                    "memory_key": key,
                    "evidence_id": None if owner else chunk_link_id(sha),
                    "line_start": chunk["line_start"],
                    "line_end": chunk["line_end"],
                    "created_at": chunk["created_at"],
                    "tombstoned_at": None,
                }
            )
    return rows


# A chunk's place in an export's pages: its session, index, bound importer and hash, and
# 1 when it is stored in the derived shadow. A user-bound import can name the same session
# and index as a capture or another import, and the same text imported with and without a
# label is stored twice under those four, once in the target and once in the shadow. The
# last field tells the two apart without naming the shadow in the page's cursor.
type ChunkAddress = tuple[str, int, str, str, int]
# A chunk's address under the name it is stored in, its session, index, bound importer
# and hash: a labelled chunk and its links are stored in the derived shadow, where the
# target's chunk of the same address is not theirs. An empty hash addresses the links at
# the position that name no chunk: those with no turn, whose hash is their last writer's.
type LinkAddress = tuple[str, str, int, str, str]


KEYS_SQL = f"""
SELECT namespace, session_id, chunk_index, import_user_id,
       toString(content_sha256) AS link_hash, isNull(evidence_id) AS unnamed,
       groupUniqArray(memory_key) AS memory_keys
FROM {SOURCES_TABLE} FINAL
WHERE org = {{org:String}} AND namespace IN {{names:Array(String)}}
  AND session_id IN {{sessions:Array(String)}}
  AND tombstoned_at IS NULL AND memory_key != ''
GROUP BY namespace, session_id, chunk_index, import_user_id, link_hash, unnamed
"""


async def chunk_memory_keys(
    ch: Any,
    *,
    org: str,
    chunks: list[LinkAddress],
) -> dict[LinkAddress, list[str]]:
    """Sorted memory keys of each address of `chunks` that has links: those of its hash, or
    for an address with an empty hash, those of the links at its position that name no
    chunk (`LinkAddress`). Only the names `chunks` are stored in are read: a link row
    carries no label, and is served only beside the chunk at its address, which the read of
    the chunk's own label admitted."""
    if not chunks:
        return {}
    names = sorted({ns for ns, _, _, _, _ in chunks})
    sessions = sorted({sid for _, sid, _, _, _ in chunks})
    rows = await ch.query_all(KEYS_SQL, params={"org": org, "names": names, "sessions": sessions})
    found: dict[LinkAddress, set[str]] = {}
    for r in rows:
        at = (str(r["namespace"]), str(r["session_id"]), int(r["chunk_index"]))
        owner, keys = str(r["import_user_id"]), {str(k) for k in r.get("memory_keys") or []}
        found.setdefault((*at, owner, str(r["link_hash"])), set()).update(keys)
        if r.get("unnamed"):
            found.setdefault((*at, owner, ""), set()).update(keys)
    return {a: sorted(found[a]) for a in dict.fromkeys(chunks) if a in found}
