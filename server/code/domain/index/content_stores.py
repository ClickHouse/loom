"""The store a repository's shared branches read their chunk content from.

A branch added to a repository without `pinned` shares one copy of its chunk content with the
repository's other shared branches: a namespace of `loom.code_chunks` named by the org and the
repository (`store_namespace`), in the reserved form `crs-<24 hex>` (`server.core.naming`).
`loom.code_repos.content_store` of a branch holds that name; it is empty for a branch with rows
of its own.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Final

# A server below this migration does not read or write `loom.code_chunk_members`: a shared
# branch is added once every live server runs it (`machines.require_fleet`).
CONTENT_STORE_MIGRATION: Final = 344

# The `loom.code_index_state` key of an index's copy into its store: the newest chunk row
# version copied (`store_fill`), reset when the index's member rows are freed (`store_sweep`).
COPY_MARKER_KEY: Final = "store_copy_version"


def store_namespace(org: str, repo: str) -> str:
    """The store of `repo`'s shared branches in `org`."""
    return "crs-" + hashlib.sha256(f"{org}\0{repo}".encode()).hexdigest()[:24]


def chunk_id_in(namespace: str, path: str, scope: str, content_hash: str, ordinal: int = 0) -> str:
    """The id of a chunk under `namespace`, as `Chunk.chunk_id` makes it from the chunk's text:
    here from the hash of the text, which a chunk row holds. It lives outside the extractor,
    whose code stamps every index's rows."""
    key = f"loom://code/{namespace}/{path}#{scope}@{content_hash[:16]}"
    if ordinal:
        key += f"#{ordinal}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))
