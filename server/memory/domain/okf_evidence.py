"""Raw chunks and session digests as OKF bundle files.

On a conversation namespace 72% of the top-10 hits a question retrieves are
raw conversation chunks (`loom.memory_chunks`) and session digests
(`loom.session_summaries`), so a namespace exported as `loom.memory` alone and
re-imported answers from a third of its evidence (bench/okf_roundtrip.py:
Jaccard@10 0.106 against the source). `loom export` writes these two
planes as files too:

    evidence/<session-slug>/<chunk_index>.md   type: Evidence, body = verbatim chunk
    digests/<session-slug>.md                  type: Digest,   body = digest text

The `loom:` frontmatter block carries the columns the importer needs
(session id, chunk index, hash, the memory keys the chunk supports, dates).
Embeddings do not travel: the importing server embeds with its own model so
the chunk leg (which filters on `embedding_model`) can see the rows. Bodies
round-trip byte-exact; `content_sha256` is recomputed on import and compared
with the exported hash so a hand-edited chunk is reported, not silently
re-hashed.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Protocol, runtime_checkable

import yaml

from server.core import ifc
from server.core.hashing import sha256_text
from server.memory.domain.okf_bundle import slugify, split_frontmatter
from server.memory.domain.provenance import OKF_TRACE_PREFIX, class_from_trace
from server.memory.domain.sensitivity import reads_high, value_reads_high

EVIDENCE_DIR = "evidence"
DIGEST_DIR = "digests"
EVIDENCE_DIRS = frozenset({EVIDENCE_DIR, DIGEST_DIR})
EVIDENCE_TYPE = "Evidence"
DIGEST_TYPE = "Digest"
# Chunks, and digests, per memory.import_evidence call. The CLI batches by it and keeps
# each session in one call, so a key cut between two chunks is found.
IMPORT_MAX_ITEMS = 256  # not a setting: wire bound


@dataclass
class ChunkRecord:
    session_id: str
    chunk_index: int
    content: str
    content_sha256: str = ""
    agent: str = ""
    user_id: str = "-"
    parent_memory_key: str = ""
    memory_keys: list[str] = field(default_factory=list)
    line_start: int = 0
    line_end: int = 0
    created_at: str = ""
    source_url: str = ""
    # `imported` when the text was copied from outside Loom, '' for Loom's own
    # (`evidence_class`); None when the export named no class. It tells a reader of the
    # bundle; an import does not send it.
    source_class: str | None = None
    # The bundle file the record was read from; empty for one an export builds.
    file: str = field(default="", compare=False)

    @property
    def path(self) -> str:
        return f"{EVIDENCE_DIR}/{slugify(self.session_id)}/{self.chunk_index:05d}.md"


@dataclass
class DigestRecord:
    session_id: str
    summary_text: str
    agent: str = ""
    user_id: str = "-"
    key_facts: list[str] = field(default_factory=list)
    derived_from: list[str] = field(default_factory=list)
    valid_at: str = ""
    created_at: str = ""
    # As `ChunkRecord.source_class`.
    source_class: str | None = None
    # The bundle file the record was read from; empty for one an export builds.
    file: str = field(default="", compare=False)

    @property
    def path(self) -> str:
        return f"{DIGEST_DIR}/{slugify(self.session_id)}.md"


class ChunkLike(Protocol):
    """A raw chunk: `ChunkRecord` here, or `EvidenceChunk` on the wire."""

    parent_memory_key: str
    memory_keys: list[str]
    content: str


@runtime_checkable
class DigestLike(Protocol):
    """A session digest: `DigestRecord` here, or `EvidenceDigest` on the wire."""

    summary_text: str
    key_facts: list[str]
    derived_from: list[str]


def evidence_keys(item: ChunkLike | DigestLike) -> list[str]:
    """The memory keys a chunk or digest is linked to."""
    if isinstance(item, DigestLike):
        return list(item.derived_from)
    return [item.parent_memory_key, *item.memory_keys]


# The class evidence names when what it rests on does not show its text Loom's own: the
# one `provenance.fenced_class` gives a row stored with no class.
COPIED_EVIDENCE: Final = "imported"


def evidence_class(item: ChunkLike | DigestLike, own_keys: Collection[str], trace: str = "") -> str:
    """The class of the text `item` holds, as a record names it so a reader fences copied
    text (`ifc.copied_class`): '' for Loom's own when it is linked to a key, every key it
    is linked to is one every version of which holds Loom's own class (`own_keys`,
    `evidence_marks`), and a chunk's source trace (`trace`, its `source_url`) implies no
    copied class; else `COPIED_EVIDENCE`. A digest row stores no class and a chunk row the
    class of its own write alone (none on a row written without one), and the text of
    either is cut from the rows it is linked to, so it is as copied as any of them."""
    keys = {k for k in evidence_keys(item) if k}
    if keys and keys <= set(own_keys) and not ifc.copied_class(class_from_trace(trace)):
        return ""
    return COPIED_EVIDENCE


def imported_trace(source_url: str) -> str:
    """The source an import stores on a chunk: `source_url` when it starts with
    `OKF_TRACE_PREFIX`, as `okf:<file>` does, else `source_url` behind it. An export
    reads a chunk's class from its source and the rows it is linked to (`evidence_class`),
    so the source is what names an imported chunk copied, whatever class the request
    names: `provenance.class_from_trace` reads the prefix as imported, and an own export
    (`loom export --own`) leaves a chunk that carries it home."""
    if source_url.startswith(OKF_TRACE_PREFIX):
        return source_url
    return f"{OKF_TRACE_PREFIX}{source_url}"


def evidence_is_high(item: ChunkLike | DigestLike, held_keys: set[str]) -> bool:
    """A chunk or digest stays home when it is linked to a key held home, or when its text
    reads as `high`: raw text has no sensitivity column, so the detector memory.set
    runs decides."""
    if isinstance(item, DigestLike):
        facts, text = item.key_facts, item.summary_text
    else:
        facts, text = [], item.content
    if set(evidence_keys(item)) & held_keys or reads_high(text):
        return True
    # each key fact on its own, as memory.digests and the outcome judge read them, decoded
    # first (an earlier build stored a structured fact as JSON)
    return any(value_reads_high(k) for k in facts)


def without_high(
    chunks: list[ChunkRecord], digests: list[DigestRecord], held_keys: set[str]
) -> tuple[list[ChunkRecord], list[DigestRecord], int]:
    """The evidence that may leave with the bundle, and how much stays home."""
    keep_c = [c for c in chunks if not evidence_is_high(c, held_keys)]
    keep_d = [d for d in digests if not evidence_is_high(d, held_keys)]
    return keep_c, keep_d, len(chunks) + len(digests) - len(keep_c) - len(keep_d)


def _one_line(text: str, limit: int = 140) -> str:
    s = " ".join(text.split())
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def _render(fm: dict[str, Any], body: str) -> str:
    head = yaml.safe_dump(
        fm, sort_keys=False, allow_unicode=True, default_flow_style=False, width=1000
    ).rstrip("\n")
    # Exactly one trailing newline; `parse_files` removes exactly one, so the
    # body round-trips byte for byte (a chunk ending in "\n" keeps it).
    return f"---\n{head}\n---\n{body}\n"


def _class_field(source_class: str | None) -> dict[str, str]:
    """The `loom:` block's class of the text: '' for Loom's own, and none when the record
    names none."""
    return {} if source_class is None else {"source_class": source_class}


def class_named(fields: Mapping[str, Any]) -> str | None:
    """The class an item's fields name (a `loom:` block, `_class_field`, or an exported
    item's JSON), None when they name none."""
    found = fields.get("source_class")
    return None if found is None else str(found)


def chunk_to_file(c: ChunkRecord) -> str:
    loom: dict[str, Any] = {
        "kind": "chunk",
        "session_id": c.session_id,
        "chunk_index": int(c.chunk_index),
        "content_sha256": c.content_sha256 or sha256_text(c.content),
        "agent": c.agent or "",
        "user_id": c.user_id or "-",
        "parent_memory_key": c.parent_memory_key or "",
        "memory_keys": sorted({k for k in c.memory_keys if k}),
        "line_start": int(c.line_start or 0),
        "line_end": int(c.line_end or 0),
        "created_at": c.created_at or "",
        "source_url": c.source_url or "",
        **_class_field(c.source_class),
    }
    fm = {
        "type": EVIDENCE_TYPE,
        "title": f"Session {c.session_id} · chunk {c.chunk_index}",
        "description": _one_line(c.content),
        "loom": loom,
    }
    return _render(fm, c.content)


def digest_to_file(d: DigestRecord, concept_paths: dict[str, str] | None = None) -> str:
    """A digest file. With `concept_paths` (memory_key → bundle path) the digest
    carries `relates_to: [{path, kind: derived_from}]` for every key in its
    `derived_from` that is in the bundle: the one evidence
    file that is a claim about concepts — it compressed them — and so the one
    that links. Raw chunks still link to nothing.

    `derived_from` keeps the order the digest holds its keys in: an import sends the
    keys as the file names them, and the importing server compares the row of each key
    with the key fact at the same position."""
    loom: dict[str, Any] = {
        "kind": "digest",
        "session_id": d.session_id,
        "agent": d.agent,
        "user_id": d.user_id or "-",
        "key_facts": list(d.key_facts or []),
        "derived_from": list(d.derived_from),
        "valid_at": d.valid_at or "",
        "created_at": d.created_at or "",
        **_class_field(d.source_class),
    }
    fm: dict[str, Any] = {
        "type": DIGEST_TYPE,
        "title": f"Session {d.session_id} · digest",
        "description": _one_line(d.summary_text),
    }
    edges = [
        {"path": concept_paths[k], "kind": "derived_from"}
        for k in loom["derived_from"]
        if concept_paths and k in concept_paths
    ]
    if edges:
        fm["relates_to"] = edges
    fm["loom"] = loom
    return _render(fm, d.summary_text)


def plan_files(
    chunks: list[ChunkRecord],
    digests: list[DigestRecord],
    concept_paths: dict[str, str] | None = None,
) -> dict[str, str]:
    """{relative_path: text} for the evidence and digest planes."""
    files: dict[str, str] = {}
    # Several writers can use the same session and index. Keep their ids in the files.
    copies: dict[str, int] = {}
    for c in chunks:
        path = c.path
        copies[path] = n = copies.get(path, 0) + 1
        if n > 1:
            path = f"{path.removesuffix('.md')}-{n}.md"
        files[path] = chunk_to_file(c)
    for d in digests:
        files[d.path] = digest_to_file(d, concept_paths)
    return files


def is_evidence_path(rel_path: str) -> bool:
    top = rel_path.replace("\\", "/").split("/", 1)[0]
    return top in EVIDENCE_DIRS


def _body_of(text: str) -> tuple[dict[str, Any], str]:
    fm_text, body, has_fm = split_frontmatter(text)
    fm = yaml.safe_load(fm_text) if has_fm else None
    if body.endswith("\n"):
        body = body[:-1]
    return (fm if isinstance(fm, dict) else {}), body


def parse_file(rel_path: str, text: str) -> ChunkRecord | DigestRecord | None:
    """One evidence or digest file back to its record; None for anything else
    (an index, a stray note). A chunk whose body no longer hashes to the
    exported `content_sha256` keeps the exported hash in `content_sha256` so
    the importer can report the edit; the body is what is imported."""
    fm, body = _body_of(text)
    raw_loom = fm.get("loom")
    loom: dict[str, Any] = raw_loom if isinstance(raw_loom, dict) else {}
    kind = str(loom.get("kind") or "").lower() or (
        "chunk"
        if str(fm.get("type") or "") == EVIDENCE_TYPE
        else "digest"
        if str(fm.get("type") or "") == DIGEST_TYPE
        else ""
    )
    if kind == "chunk":
        return ChunkRecord(
            session_id=str(loom.get("session_id") or ""),
            chunk_index=int(loom.get("chunk_index") or 0),
            content=body,
            content_sha256=str(loom.get("content_sha256") or ""),
            agent=str(loom.get("agent") or ""),
            user_id=str(loom.get("user_id") or "-"),
            parent_memory_key=str(loom.get("parent_memory_key") or ""),
            memory_keys=[str(k) for k in (loom.get("memory_keys") or []) if str(k)],
            line_start=int(loom.get("line_start") or 0),
            line_end=int(loom.get("line_end") or 0),
            created_at=str(loom.get("created_at") or ""),
            source_url=str(loom.get("source_url") or ""),
            source_class=class_named(loom),
            file=rel_path,
        )
    if kind == "digest":
        return DigestRecord(
            session_id=str(loom.get("session_id") or ""),
            summary_text=body,
            # '' for a file that names no agent, which an import sends under its own; a
            # file that names `-` holds the digest of rows written under `-`.
            agent=str(loom.get("agent") or ""),
            user_id=str(loom.get("user_id") or "-"),
            key_facts=[str(k) for k in (loom.get("key_facts") or [])],
            derived_from=[str(k) for k in (loom.get("derived_from") or []) if str(k)],
            valid_at=str(loom.get("valid_at") or ""),
            created_at=str(loom.get("created_at") or ""),
            source_class=class_named(loom),
            file=rel_path,
        )
    return None


def parse_files(files: dict[str, str]) -> tuple[list[ChunkRecord], list[DigestRecord]]:
    chunks: list[ChunkRecord] = []
    digests: list[DigestRecord] = []
    for rel, text in sorted(files.items()):
        if not is_evidence_path(rel):
            continue
        rec = parse_file(rel, text)
        if isinstance(rec, ChunkRecord) and rec.session_id:
            chunks.append(rec)
        elif isinstance(rec, DigestRecord) and rec.session_id:
            digests.append(rec)
    return chunks, digests


def edited_chunks(chunks: list[ChunkRecord]) -> list[ChunkRecord]:
    """Chunks whose body hash differs from the exported hash (hand-edited)."""
    return [c for c in chunks if c.content_sha256 and sha256_text(c.content) != c.content_sha256]
