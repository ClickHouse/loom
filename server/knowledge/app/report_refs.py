"""What a knowledge report's references point at, checked as the caller would read it.

A run is one of the namespace's runs, read as `run.get` reads it. A reflection is the
reflection memory at that key (`reflection:<run_id>`), read under the report's identity
tuple as `memory.get` would serve it. A gap is in the namespace's latest gap build, and
only its admins read one, while `knowledge.gaps.list` shows them a build: a gap's samples
are other people's questions. Nothing a reference points at is served or copied.
"""

from __future__ import annotations

import asyncio
from typing import Any

from server.knowledge.app import gaps
from server.knowledge.store import gaps as gaps_store


async def readable(row: dict[str, Any], refs: list[str], *, admin: bool) -> list[str]:
    """The references in `refs` the caller reads now, in their order. `row` holds the
    report's org, namespace and identity tuple."""
    found = await asyncio.gather(*(_readable(row, ref, admin=admin) for ref in refs))
    return [ref for ref, ok in zip(refs, found, strict=True) if ok]


async def _readable(row: dict[str, Any], ref: str, *, admin: bool) -> bool:
    kind, _, ident = ref.partition(":")
    org, namespace = row["org"], row["namespace"]
    if kind == "run":
        from server.tasks.app.run import run_exists

        return await run_exists(org, namespace, ident)
    if kind == "reflection":
        from server.memory.api.models_crud import MemoryGetInput
        from server.memory.app.handlers import readable_version

        lookup = MemoryGetInput(
            org=org,
            namespace=namespace,
            agent=row["agent"],
            user_id=row["user_id"],
            session_id=row["session_id"],
            memory_key=ref,
        )
        return await readable_version(lookup) is not None
    if kind == "gap":
        return (
            admin
            and gaps.listed()
            and await gaps_store.gap_for_draft(org, namespace, ident) is not None
        )
    return False
