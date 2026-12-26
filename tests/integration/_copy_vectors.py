"""A namespace of documents whose coded copy (`loom.chunk_ivf`) holds every chunk's
vector, for the tests of the reads that take a chunk's vector from the copy.

`write` stores each document's row and its one chunk, embedded by the served embedder,
with the digest of its embedding input; `revise` writes a later version of some of them
and retires the version before. `stored` writes chunk rows as a write does, each copy
row first, and keeps the vector in the chunk too, as a build before the copy held it
alone did: a test compares the copy's answer with the chunks' own vectors. `logged`
names a table or column as the query log does. The caller holds a connected
`get_client()`.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from server.core.past_time import record_bound_ns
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
    """The one chunk of `uri` at `version`, embedded by the served embedder, and its copy
    row: its embedding input's digest and its width."""
    from server.embedding import get_embedder
    from server.knowledge.domain.chunking import embed_input_digest

    embedder = get_embedder()
    assert embedder.model_name.startswith("fake-"), "This fixture uses only fake embeddings"
    vector = await embedder.embed(content)
    digest = embed_input_digest(content)
    await stored(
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
        ]
    )
    return digest, len(vector)


async def stored(rows: list[dict[str, Any]]) -> None:
    """Store chunk rows as a write does, their copy rows first (`vector_copy.copy_rows`;
    a derived shadow's take none), each chunk keeping its vector. A column a row leaves
    out takes the chunk table's default."""
    from server.core.ch import get_client
    from server.knowledge.domain import vector_copy
    from server.knowledge.store import vector_copy as copy_repo

    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    full = [{"agent": "-", "user_id": "-", "session_id": "-", "created_at": now, **r} for r in rows]
    copies = vector_copy.copy_rows([r for r in full if vector_copy.holds(r["namespace"])])
    if copies:
        await copy_repo.insert_copy_rows(copies)
    await get_client().insert("loom.chunks", full)


async def write(org: str, count: int = 8, *, version: int = VERSION) -> Written:
    """`count` documents of one chunk each in `NAMESPACE` at `version`, and their copy
    rows."""
    from server.core import pg
    from server.core.ch import get_client
    from server.embedding import get_embedder
    from server.knowledge.store import pg_documents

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


# The copy rows of a namespace's chunk rows that carry a vector, of those whose key the
# copy does not hold, each in the fresh tier as a write takes it.
COPY_WRITTEN = (
    "INSERT INTO loom.chunk_ivf (org, namespace, embedding_model, set_id, cid, band, "
    "source_uri, chunk_idx, doc_version, hidden, agent, user_id, session_id, label_set_id, "
    "reach_removed, embed_input_sha256, embedding, created_at) "
    "SELECT org, namespace, embedding_model, 0, 0, 0, source_uri, chunk_idx, doc_version, "
    "hidden, agent, user_id, session_id, label_set_id, reach_removed, embed_input_sha256, "
    "embedding, created_at FROM loom.chunks "
    "WHERE org = {org:String} AND namespace = {ns:String} AND embedding_dim > 0 "
    "AND length(embedding) = embedding_dim "
    "AND (embedding_model, source_uri, chunk_idx, doc_version) NOT IN ("
    "SELECT embedding_model, source_uri, chunk_idx, doc_version "
    "FROM loom.chunk_ivf WHERE org = {org:String} AND namespace = {ns:String})"
)


async def copy_written(org: str, namespace: str, *, ch: Any = None) -> None:
    """The copy rows of the chunk rows of `namespace` a test wrote with a statement of
    its own (`COPY_WRITTEN`), as a write takes them, through `ch` or the connected
    client: the copy is where every read takes a chunk's vector from, and the chunks keep
    theirs, as a build's rows did before the copy held them alone."""
    from server.core.ch import get_client

    await (ch or get_client()).execute(COPY_WRITTEN, {"org": org, "ns": namespace})


def logged(name: str) -> str:
    """`name`, a `loom.` table or column, as the query log names it: under the database
    this deployment configures for the schema."""
    from server.core import ch_names

    db, rest = name.split(".", 1)
    return f"{ch_names.physical(db)}.{rest}"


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
