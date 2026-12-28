"""A content writer's reuse of stored vectors
(docs/architecture/content-shards.md#vectors-of-record): the chunks of a new version whose
embedding inputs the document's live version already embedded keep those vectors, so an
edited document keeps vector search for its unchanged chunks and only the others are
queued. The writer's batch calls `reuse` with the version's document keys it unwrapped.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from server.core import ch
from server.knowledge.domain.content_seal import DocumentKey, input_digest
from server.knowledge.domain.content_vectors import match
from server.knowledge.store import content_vectors as store


@dataclass(frozen=True)
class NewChunk:
    """A chunk of the new version: its number, its embedding input and its hidden flag and
    passage."""

    chunk: int
    embed_input: str
    hidden: bool = False
    hidden_passage: int = 0


@dataclass(frozen=True)
class Version:
    """A version of a document under the namespace's model, with its document key."""

    content_version: int
    key: DocumentKey


async def reuse(
    client: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    doc_key: bytes,
    model: str,
    *,
    live: Version | None,
    new: Version,
    chunks: Sequence[NewChunk],
) -> list[dict[str, Any] | None]:
    """For each of `chunks`, the `vectors` row of the new version that reuses the `live`
    version's vector embedded from the same input, its digest taken under the new
    version's key, or None for a chunk to embed. One read of the live version's vectors,
    by its key prefix, and none for a document with no live version: no other document's
    or version's vector is read."""
    if live is None or not chunks:
        return [None] * len(chunks)
    stored = await store.of_version(client, org_id, ns_id, doc_key, live.content_version, model)
    found = match(stored, [input_digest(live.key, c.embed_input) for c in chunks])
    return [
        None
        if s is None
        else store.vector_row(
            org_id,
            ns_id,
            doc_key,
            new.content_version,
            c.chunk,
            model,
            s.vector.values.tolist(),
            s.vector.scale,
            input_digest(new.key, c.embed_input),
            hidden=c.hidden,
            hidden_passage=c.hidden_passage,
        )
        for c, s in zip(chunks, found, strict=True)
    ]
