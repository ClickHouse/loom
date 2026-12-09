"""A mirrored copy of one source document, installed as a source's sync leaves it: an
active mirrored source of the namespace, its mirror with a current listing, and the
copy's row and chunk in the mirror under an access list. The caller holds a connected
`get_client()`."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

# The stamp the copy's row and chunk are written at: older than any time a test asks for.
_VERSION = 10


@dataclass
class MirroredCopy:
    """The copy: `public_uri` is the address a reader of `namespace` names, `uri` the
    address it is stored at in `mirror`."""

    org: str
    namespace: str
    mirror: str
    source: str
    content: str
    public_uri: str = "gdrive:mirrored-copy"
    row: dict[str, Any] = field(default_factory=dict)

    @property
    def uri(self) -> str:
        return f"{self.public_uri}#{self.source}"


async def install(org: str, namespace: str, content: str, access: Any) -> MirroredCopy:
    """Register the source and its mirror and write the copy under `access`, embedded
    as its own text so a search for that text finds it."""
    from server.core import pg
    from server.core.ch import get_client
    from server.core.naming import new_mirror_name
    from server.embedding import get_embedder
    from server.knowledge.domain.access_list import to_json
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import mirrors, pg_documents, sources

    embedder = get_embedder()
    assert embedder.model_name.startswith("fake-"), "This fixture uses only fake embeddings"
    copy = MirroredCopy(org, namespace, new_mirror_name(), str(uuid4()), content)
    now = datetime.now(UTC).replace(microsecond=0)
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace=namespace,
            name="mirrored",
            kind="gdrive",
            source_id=copy.source,
            created_at=now,
            items=[{"type": "file", "id": "synthetic-file"}],
            access="mirrored",
            active=True,
        )
    )
    await mirrors.add_mirror(org, namespace, copy.mirror)
    await mirrors.record_listing(org, copy.mirror, copy.source, "mirrored", now)
    tags = ["source-id:" + copy.source]
    copy.row = {
        "org": org,
        "namespace": copy.mirror,
        "source_uri": copy.uri,
        "doc_id": str(uuid4()),
        "content": content,
        "title": "Mirrored copy",
        "metadata": "{}",
        "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "tags": tags,
        "version": _VERSION,
        "revision": 0,
        "superseded_at": None,
        "ingested_at": now,
        "access_json": to_json(access),
    }
    ch = get_client()
    vector = await embedder.embed(content)
    await ch.insert("loom.documents", [copy.row])
    await ch.insert(
        "loom.chunks",
        [
            {
                "org": org,
                "namespace": copy.mirror,
                "source_uri": copy.uri,
                "chunk_idx": 0,
                "content": content,
                "doc_version": _VERSION,
                "chunk_metadata": json.dumps({"revision": 0}),
                "embedding_model": embedder.model_name,
                "embedding_dim": len(vector),
                "embedding": vector,
                "tags": tags,
            }
        ],
    )
    if pg.enabled():
        await pg_documents.commit([copy.row], over={}, targets={copy.uri: 1}, chunked={copy.uri})
    return copy


async def set_access(copy: MirroredCopy, access: Any) -> None:
    """Write the copy's row again under `access`, as a sync that read a changed list."""
    from server.core import pg
    from server.core.ch import get_client
    from server.knowledge.domain.access_list import to_json
    from server.knowledge.store import pg_documents

    before = copy.row
    copy.row = {**before, "version": before["version"] + 1, "access_json": to_json(access)}
    if pg.enabled():
        await pg_documents.commit(
            [copy.row], over={copy.uri: before["version"]}, targets={copy.uri: 1}
        )
    else:
        await get_client().insert("loom.documents", [copy.row])
