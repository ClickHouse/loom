"""The store a repository's shared branches read their chunk content from.

A branch added to a repository without `pinned` shares one copy of its chunk content with the
repository's other shared branches: a namespace of `loom.code_chunks` named by the org and the
repository (`store_namespace`), in the reserved form `crs-<24 hex>` (`server.core.naming`).
`loom.code_repos.content_store` of a branch holds that name; it is empty for a branch with rows
of its own.
"""

from __future__ import annotations

import hashlib
from typing import Final

# A server below this migration does not read or write `loom.code_chunk_members`: a shared
# branch is added once every live server runs it (`machines.require_fleet`).
CONTENT_STORE_MIGRATION: Final = 317


def store_namespace(org: str, repo: str) -> str:
    """The store of `repo`'s shared branches in `org`."""
    return "crs-" + hashlib.sha256(f"{org}\0{repo}".encode()).hexdigest()[:24]
