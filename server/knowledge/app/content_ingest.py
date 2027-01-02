"""An ingest run's publish on its namespace's content shard, under the Postgres authority
(docs/architecture/content-writers.md#knowledge-writes). Postgres mode only: ClickHouse-only
and Loom Lite never import this module, and no worker calls it yet.

Main's run inserts its chunks, then its document row (`ingest_run._publish`, and a hidden-text
recheck's `_publish_recheck`); on a shard the row and the run's cut go as one entry of the
namespace's writers, which build the segments and queue them to be embedded, with the
originals the row serves sealed beside them. A recheck that cuts the text again publishes
its cut (`publish`); one that keeps the live version's cut copies it with its new marks
(`recheck`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from server.knowledge.app import content_documents
from server.knowledge.app.content_documents import Carried, Text
from server.knowledge.domain import hidden_text, segments
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.domain.extract.structural import StructuralChunk
from server.knowledge.domain.hidden_text import ChunkMark, HiddenSpan
from server.knowledge.store import blobs, shard_segments
from server.knowledge.store.pg_documents import HeadMoved


def text_of(chunks: Sequence[Chunk | StructuralChunk], marks: Sequence[ChunkMark]) -> Text:
    """A run's cut as a shard write takes it: an extraction's structural chunks as blocks, a
    converted transcript's text chunks as chunks, each with its mark."""
    blocks = [c for c in chunks if isinstance(c, StructuralChunk)]
    if blocks and len(blocks) != len(chunks):
        raise ValueError("a run's text is cut into blocks or into chunks, not both")
    if blocks:
        return Text(blocks=blocks, marks=marks)
    return Text(chunks=[c for c in chunks if isinstance(c, Chunk)], marks=marks)


async def originals(row: Mapping[str, Any]) -> list[bytes]:
    """The originals `row` serves, as its namespace's store holds them: the upload or
    transcript (`blob_path`, '' when the screen dropped it) and the extraction's artifact
    (`artifact_sha256`, '' for a synced document). One whose bytes are gone is left out, as
    main publishes a row that names it."""
    org, namespace = str(row["org"]), str(row["namespace"])
    found = []
    for sha in dict.fromkeys(str(row.get(c) or "") for c in ("blob_path", "artifact_sha256")):
        stored = await blobs.locate(org, namespace, sha) if sha else None
        data = await blobs.read(org, namespace, sha, stored=stored) if stored is not None else None
        if data is not None:
            found.append(data)
    return found


async def publish(
    row: Mapping[str, Any],
    *,
    over: int,
    admission: DocumentAdmission,
    chunks: Sequence[Chunk | StructuralChunk],
    marks: Sequence[ChunkMark],
    carried: Carried | None = None,
) -> None:
    """Publish `row`, the document row an ingest run or a recheck built over the version
    `over` it read, with `chunks`, the run's cut of its text, each marked as `marks`
    (`ingest_run.chunk_marks`): a new content version with its segments, the originals it
    serves (`originals`, read once the write's checks passed) and the per-document rows
    `carried` names. Raises as `documents.insert_one` does: HeadMoved, DocumentErased,
    ErasureUnfinished, LegalHoldError, HoldsUnreadableError, QuotaExceededError, a 503 for a
    text `admission` does not name, and RateLimitedError for an org past the bytes it may
    write in an hour, which main does not limit."""
    await content_documents.insert_one(
        row,
        admission=admission,
        over=over,
        text=text_of(chunks, marks),
        carried=carried,
        originals_of=originals,
    )


async def recheck(
    row: Mapping[str, Any],
    *,
    over: int,
    admission: DocumentAdmission,
    spans: Sequence[HiddenSpan],
    visible: Collection[str],
    carried: Carried | None = None,
) -> None:
    """Publish `row`, a hidden-text recheck's row over the live version `over`, whose text
    it keeps, with that version's cut: each chunk marked by the passages the recheck found
    (`spans`), a passage a person shows to agents (`visible`) not hidden, as main copies the
    live chunks with their new marks (`ingest_run._rechunk_or_reflag`). A recheck that
    changes no mark writes its version all the same, so the originals its row names go with
    it, where main's row then commits no chunks. Raises as `publish` does, and HeadMoved
    when the namespace's shard holds no text of `over`."""
    org, namespace, uri = str(row["org"]), str(row["namespace"]), str(row["source_uri"])
    found = await shard_segments.versions_at(org, namespace, {uri: (over, False)})
    if uri not in found:
        raise HeadMoved(uri)
    stored = found[uri].segments
    windows = [segments.window_text(stored, i) for i in range(len(stored))]
    marks = hidden_text.chunk_marks(
        hidden_text.locate(str(row["content"]), windows), spans, visible
    )
    await content_documents.insert_one(
        row,
        admission=admission,
        over=over,
        text=Text(segments=stored, marks=marks),
        carried=carried,
        originals_of=originals,
    )


__all__ = ["originals", "publish", "recheck", "text_of"]
