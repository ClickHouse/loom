"""What a knowledge record's references point at, read as the caller would read it.

A reference is `<kind>:<identifier>`. A run is one of the namespace's runs, read as
`run.get` reads it. A reflection is the reflection memory at that key
(`reflection:<run_id>`), read under the record's identity tuple as `memory.get` would
serve it. A gap is in the namespace's latest gap build, and only its admins read one,
while `knowledge.gaps.list` shows them a build: a gap's samples are other people's
questions. A report is read by its filer and the namespace's admins, a memory as
`memory.get_by_id` would serve it in this namespace, and a document as the namespace's
own document at that address; a per-reader copy of a connected source is not a
reference. Nothing a reference points at is served or copied: a read answers the
revision, the content hash and the person the record belongs to.
"""

from __future__ import annotations

import asyncio
from typing import Any, NamedTuple

from server.knowledge.app import gaps
from server.knowledge.store import gaps as gaps_store
from server.knowledge.store import reports as reports_store


class RefRead(NamedTuple):
    """A reference as the caller read it: its version or revision (0 for a kind with
    none), its `content_sha256` ('' for a kind with none) and the person the record
    belongs to: a report's filer, the user of a memory row or reflection stored in one
    user's scope, else ''."""

    revision: int
    sha256: str
    person: str


async def read_each(
    scope: dict[str, Any], refs: list[str], *, admin: bool, person: str | None
) -> list[RefRead | None]:
    """One entry per reference in `refs`, in order: None for a record that is absent or
    that this caller may not read, never told apart. `scope` holds the org, the namespace
    and the identity tuple; `admin` is whether the caller administers the namespace;
    `person` is the caller's folded person, None when it matches no filer."""
    return list(
        await asyncio.gather(*(_read(scope, ref, admin=admin, person=person) for ref in refs))
    )


async def readable(
    row: dict[str, Any], refs: list[str], *, admin: bool, person: str | None = None
) -> list[str]:
    """The references in `refs` the caller reads now, in their order. `row` holds the
    record's org, namespace and identity tuple."""
    found = await read_each(row, refs, admin=admin, person=person)
    return [ref for ref, read in zip(refs, found, strict=True) if read is not None]


def _owner(user_id: str) -> str:
    """The user a memory row is stored for, '' for the shared scope."""
    return "" if user_id == "-" else user_id


async def _read(
    scope: dict[str, Any], ref: str, *, admin: bool, person: str | None
) -> RefRead | None:
    kind, _, ident = ref.partition(":")
    org, namespace = scope["org"], scope["namespace"]
    if kind == "run":
        from server.tasks.app.run import run_exists

        return RefRead(0, "", "") if await run_exists(org, namespace, ident) else None
    if kind == "reflection":
        from server.memory.api.models_crud import MemoryGetInput
        from server.memory.app.handlers import readable_version

        lookup = MemoryGetInput(
            org=org,
            namespace=namespace,
            agent=scope["agent"],
            user_id=scope["user_id"],
            session_id=scope["session_id"],
            memory_key=ref,
        )
        found = await readable_version(lookup)
        if found is None:
            return None
        return RefRead(found.version, found.content_sha256, _owner(found.user_id))
    if kind == "gap":
        listed = (
            admin
            and gaps.listed()
            and await gaps_store.gap_for_draft(org, namespace, ident) is not None
        )
        return RefRead(0, "", "") if listed else None
    if kind == "report":
        return await _read_report(org, namespace, ident, admin=admin, person=person)
    if kind == "memory":
        from server.memory.app.handlers import readable_by_id

        row = await readable_by_id(org, namespace, ident)
        if row is None:
            return None
        return RefRead(row.version, row.content_sha256, _owner(row.user_id))
    if kind == "document":
        from server.knowledge.app.document_reads import document_copy

        # The copy "" is the namespace's own document: a mirrored copy never stands in.
        read = await document_copy(org, namespace, ident, "", publish=False)
        return None if read is None else RefRead(read[0].revision, read[0].content_sha256, "")
    return None


async def _read_report(
    org: str, namespace: str, report_id: str, *, admin: bool, person: str | None
) -> RefRead | None:
    """A report for its filer or an admin, as `knowledge.reports.get` decides it. With
    auth off no token names a caller, so every caller is its filer."""
    row = await reports_store.latest(org, namespace, report_id)
    if row is None:
        return None
    mine = person is not None and (not person or row["reporter"] == person)
    if not (mine or admin):
        return None
    return RefRead(int(row["version"]), "", row["reporter"])
