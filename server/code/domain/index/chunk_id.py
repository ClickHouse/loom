"""The id of a chunk under a namespace's id seed, for a caller that has the parts of a chunk
and not a `Chunk`: the store's publication recomputes the ids of a member numbered with its
own seed under the store's (`store_publish`).

This is the formula `extract.chunker.Chunk.chunk_id` computes. It lives here, outside the
extractor modules, because a change to `chunker.py` moves the chunk stage's extractor stamp
and re-chunks every namespace on a deployment; `tests/unit/test_code_chunk_id.py` keeps the
two the same.
"""

from __future__ import annotations

import uuid


def chunk_id_for(seed: str, path: str, scope: str, content_hash: str, ordinal: int = 0) -> str:
    """The id of a chunk under `seed` (a namespace's id seed): its path, enclosing scope, the
    first 16 hex digits of its content hash and, for a later identical chunk of the file,
    its ordinal. Nothing else is part of it: not the embedding model (each model's vector
    table is keyed by the id), not the lines or the commit."""
    key = f"loom://code/{seed}/{path}#{scope}@{content_hash[:16]}"
    if ordinal:
        key += f"#{ordinal}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))
