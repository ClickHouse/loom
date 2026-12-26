"""A namespace of documents whose coded copy (`loom.chunk_ivf`) holds every chunk's
vector, for the tests of the reads that take a chunk's vector from the copy.

`write` stores each document's row and its one chunk, embedded by the served embedder,
with the digest of its embedding input, and fills the copy from the chunks with the copy
back-fill's own statement; `revise` writes a later version of some of them and retires
the version before. `serving` turns the reads' copy gate on or off for the test, and
`copies_written` has every write take its copy rows, as once every live replica runs the
copy's migration; the gate itself (a `ready` copy of the model, every replica past the
back-fill's migration) is read as it is where a test says so. `logged` names a table or
column as the query log does. The caller holds a connected `get_client()`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from server.core.past_time import record_bound_ns
from server.knowledge.app import vector_copy_fill
from server.knowledge.app.search import HybridSearchQuery

# The stamp the documents are written at, older than any time a test asks for.
VERSION = 10
NAMESPACE = "docs"
PLACES = ("north ridge", "salt marsh", "birch grove", "tidal flat", "chalk quarry", "fen")


@dataclass(frozen=True)
class Written:
    org: str
    model: str
    uris: tuple[str, ...]
    digests: tuple[str, ...]
    dim: int


def text(i: int, uri: str) -> str:
    return f"herons and otters at the {PLACES[i % len(PLACES)]} of {uri}"


async def _chunk(org: str, uri: str, content: str, version: int) -> tuple[str, int]:
    """The one chunk of `uri` at `version`, embedded by the served embedder: its embedding
    input's digest and its width."""
    from server.core.ch import get_client
    from server.embedding import get_embedder
    from server.knowledge.domain.chunking import embed_input_digest

    embedder = get_embedder()
    assert embedder.model_name.startswith("fake-"), "This fixture uses only fake embeddings"
    vector = await embedder.embed(content)
    digest = embed_input_digest(content)
    await get_client().insert(
        "loom.chunks",
        [
            {
                "org": org,
                "namespace": NAMESPACE,
                "source_uri": uri,
                "chunk_idx": 0,
                "content": content,
                "doc_version": version,
                "chunk_metadata": json.dumps(
                    {"revision": 0, "char_start": 0, "line_start": 1, "section_idx": 0}
                ),
                "embedding_model": embedder.model_name,
                "embedding_dim": len(vector),
                "embedding": vector,
                "embed_input_sha256": digest,
            }
        ],
    )
    return digest, len(vector)


async def write(org: str, count: int = 8, *, version: int = VERSION) -> Written:
    """`count` documents of one chunk each in `NAMESPACE` at `version`, and their copy
    rows."""
    from server.core import pg
    from server.core.ch import get_client
    from server.embedding import get_embedder
    from server.knowledge.store import pg_documents
    from server.knowledge.store import vector_copy as copy_repo

    model = get_embedder().model_name
    ch = get_client()
    uris = tuple(f"doc://{NAMESPACE}/{i}" for i in range(count))
    digests, dim = [], 0
    for i, uri in enumerate(uris):
        content = text(i, uri)
        digest, dim = await _chunk(org, uri, content, version)
        digests.append(digest)
        row = {
            "org": org,
            "namespace": NAMESPACE,
            "source_uri": uri,
            "doc_id": str(uuid4()),
            "content": content,
            "title": PLACES[i % len(PLACES)],
            "metadata": "{}",
            "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
            "tags": [],
            "version": version,
            "revision": 0,
            "superseded_at": None,
            "ingested_at": datetime.now(UTC).replace(microsecond=0),
        }
        await ch.insert("loom.documents", [row])
        if pg.enabled():
            await pg_documents.commit([row], over={}, targets={uri: 1}, chunked={uri})
    await copy_repo.fill_copy(org, NAMESPACE, model=model, uris=list(uris))
    assert await copy_repo.copy_rows(org, NAMESPACE, model=model) == count
    return Written(org, model, uris, tuple(digests), dim)


def revised(i: int, uri: str, version: int) -> str:
    return f"{text(i + 1, uri)}, revised at {version}"


async def revise(
    written: Written, picked: dict[int, int], *, version: int, retired_at: datetime
) -> None:
    """A version of each document `picked` names (its index, and the version live before)
    at `version`, with the text `revised` gives, the version before retired at
    `retired_at`; and their copy rows. Only the chunks change: a past time's read ranks
    them alone."""
    from server.core.ch import get_client
    from server.knowledge.store import vector_copy as copy_repo

    uris = [written.uris[i] for i in picked]
    for i, uri in zip(picked, uris, strict=True):
        await _chunk(written.org, uri, revised(i, uri, version), version)
    await get_client().insert(
        "loom.chunk_supersessions",
        [
            {
                "org": written.org,
                "namespace": NAMESPACE,
                "embedding_model": written.model,
                "source_uri": written.uris[i],
                "doc_version": before,
                "superseded_at": retired_at.replace(tzinfo=None),
            }
            for i, before in picked.items()
        ],
    )
    await copy_repo.fill_copy(written.org, NAMESPACE, model=written.model, uris=uris)


def logged(name: str) -> str:
    """`name`, a `loom.` table or column, as the query log names it: under the database
    this deployment configures for the schema."""
    from server.core import ch_names

    db, rest = name.split(".", 1)
    return f"{ch_names.physical(db)}.{rest}"


def copies_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every write takes its copy rows, as once every live replica runs the copy's
    migration: this process sends no heartbeat that would say so. The process's memory
    that it saw the gate open goes when the test ends, so a later test's writes are
    decided as before."""
    from server.knowledge.app import chunk_writes

    async def every_replica_at_copy() -> bool:
        return True

    monkeypatch.setattr(chunk_writes, "_replicas_at_copy", every_replica_at_copy)
    monkeypatch.setattr(chunk_writes, "_copy_seen_open", chunk_writes._copy_seen_open)


def serving(monkeypatch: pytest.MonkeyPatch, org: str) -> dict[str, bool]:
    """The reads' copy gate for `org`'s namespaces, as the returned flag says: off until
    the test turns it on. Every other org's reads take the chunks' vectors. The gate is
    `vector_copy_fill.read_copies`, which `copies_serve` asks too, so the reads that ask
    either take the copy alike: `fill_copy` writes no `copy/documents` row."""
    flag = {"on": False}

    async def read_copies(
        asked: str, namespaces: Iterable[str], *, model: str, values: object = None
    ) -> dict[str, int]:
        return dict.fromkeys(namespaces, 0) if flag["on"] and asked == org else {}

    monkeypatch.setattr(vector_copy_fill, "read_copies", read_copies)
    return flag


async def past_time_query(
    written: Written,
    query: str,
    *,
    top_k: int = 4,
    at: datetime | None = None,
    namespace: str = NAMESPACE,
    **fields: Any,
) -> HybridSearchQuery:
    """A search of `query` at the time `at`, by default one after every write, so it reads
    what is live now; `fields` are the query's other fields."""
    from server.embedding import get_embedder

    at = at or datetime.now(UTC) + timedelta(minutes=5)
    return HybridSearchQuery(
        org=written.org,
        namespaces=(namespace,),
        embedding_model=written.model,
        query_vec=await get_embedder().embed(query),
        top_k=top_k,
        record_ns=record_bound_ns(at),
        tokens=["herons"],
        idfs=[1.5],
        avgdl=8.0,
        **fields,
    )
