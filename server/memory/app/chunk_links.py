"""Chunk provenance: which memory keys and evidence turns each transcript chunk backs.

loom.memory_chunk_sources holds one row per chunk x parent memory key x overlapping
evidence turn. Every memory extracted from a session is a parent of every chunk of
that session, so the table grows as the cross product. Every writer of the links
and the export's read go through this module; the read shape is a module constant
for the analyzer test. The two other reads are of the turns a chunk whose row stores
no class copies, for memory.ask's probation (`store.lookups.held_by_copied_turns`), and
of the chunks that copy the turns a person erasure deletes with a fact stored apart
(`store.apart_turns`).
"""

from __future__ import annotations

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


def import_link_rows(chunks: list[tuple[dict[str, Any], list[str]]]) -> list[dict[str, Any]]:
    """Copy each written chunk's identity to every distinct key it backs."""
    rows: list[dict[str, Any]] = []
    for chunk, keys in chunks:
        for key in dict.fromkeys(k for k in keys if k):
            rows.append(
                {
                    "org": chunk["org"],
                    "namespace": chunk["namespace"],
                    "agent": chunk["agent"],
                    "session_id": chunk["session_id"],
                    "import_user_id": chunk["import_user_id"],
                    "chunk_index": chunk["chunk_index"],
                    "content_sha256": chunk["content_sha256"],
                    "memory_key": key,
                    "evidence_id": None,
                    "line_start": chunk["line_start"],
                    "line_end": chunk["line_end"],
                    "created_at": chunk["created_at"],
                    "tombstoned_at": None,
                }
            )
    return rows


# A user-bound import can name the same session and index as a capture or another import.
type ChunkAddress = tuple[str, int, str, str]


KEYS_SQL = f"""
SELECT session_id, chunk_index, import_user_id,
       if(empty(import_user_id), '', toString(content_sha256)) AS link_hash,
       groupUniqArray(memory_key) AS memory_keys
FROM {SOURCES_TABLE} FINAL
WHERE org = {{org:String}} AND namespace = {{ns:String}}
  AND session_id IN {{sessions:Array(String)}}
  AND tombstoned_at IS NULL AND memory_key != ''
GROUP BY session_id, chunk_index, import_user_id, link_hash
"""


async def chunk_memory_keys(
    ch: Any,
    *,
    org: str,
    namespace: str,
    chunks: list[ChunkAddress],
) -> dict[ChunkAddress, list[str]]:
    """Sorted memory keys by session, chunk index and bound importer."""
    if not chunks:
        return {}
    sessions = sorted({sid for sid, _, _, _ in chunks})
    rows = await ch.query_all(KEYS_SQL, params={"org": org, "ns": namespace, "sessions": sessions})
    return {
        (
            str(r["session_id"]),
            int(r["chunk_index"]),
            str(r["import_user_id"]),
            str(r["link_hash"]),
        ): sorted(str(k) for k in (r.get("memory_keys") or []))
        for r in rows
    }
