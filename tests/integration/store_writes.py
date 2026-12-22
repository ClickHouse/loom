"""A write of chunk rows, as a test makes it outside any operation: the stand-in for the copy
claim of a shared branch, routed by the registry snapshot the test set up. The code refuses
such a write without a claim (`content_store.NotGranted`)."""

from __future__ import annotations

from typing import Any

from server.code.domain.index import repos
from server.code.store.index import content_store


async def write_chunk_rows(repo: Any, org: str, ns: str, **rows: Any) -> None:
    with content_store.routed(org, ns, repos.content_store_of(org, ns)):
        await content_store.write_chunk_rows(repo, org, ns, **rows)


async def ingest_file(repo: Any, org: str, ns: str, **kwargs: Any) -> Any:
    from server.code.app.index import ingest

    with content_store.routed(org, ns, repos.content_store_of(org, ns)):
        return await ingest.ingest_file(repo, org, ns, **kwargs)


async def tombstone_file(repo: Any, org: str, ns: str, **kwargs: Any) -> Any:
    from server.code.app.index import ingest

    with content_store.routed(org, ns, repos.content_store_of(org, ns)):
        return await ingest.tombstone_file(repo, org, ns, **kwargs)
